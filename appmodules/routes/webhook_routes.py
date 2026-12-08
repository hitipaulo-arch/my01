"""Webhook HTTP do WhatsApp.

A rota é **isenta de CSRF** (o chamador é o provedor, não um navegador) e a
autenticidade é garantida pela assinatura HMAC-SHA256 do corpo cru, calculada
com ``WHATSAPP_WEBHOOK_SECRET``. Sem o segredo configurado o webhook responde
503 em vez de aceitar qualquer requisição: falhar fechado é melhor do que
aceitar comandos não autenticados.
"""

import hashlib
import hmac
import logging
import os
from datetime import datetime, timezone
from typing import Any

from flask import Blueprint, current_app, jsonify, request

webhook_bp = Blueprint("webhook", __name__)
logger = logging.getLogger(__name__)

ASSINATURA_HEADER = "X-Hub-Signature-256"


def _segredo() -> str:
    return os.getenv("WHATSAPP_WEBHOOK_SECRET", "").strip()


def assinatura_valida(corpo: bytes, cabecalho: str | None) -> bool:
    """Confere ``sha256=<hex>`` contra o HMAC do corpo cru.

    Retorna ``False`` para cabeçalho ausente, formato desconhecido ou segredo
    vazio — neste último caso não existe assinatura possível de validar.
    """

    segredo = _segredo()
    if not segredo or not cabecalho:
        return False
    if not cabecalho.startswith("sha256="):
        return False
    recebida = cabecalho.split("=", 1)[1].strip()
    esperada = hmac.new(segredo.encode(), corpo, hashlib.sha256).hexdigest()
    return hmac.compare_digest(esperada, recebida)


def _primeira_mensagem(dados: dict[str, Any]) -> dict[str, Any] | None:
    """Primeira mensagem de texto do payload do WhatsApp Cloud API."""

    for entrada in dados.get("entry") or []:
        for mudanca in entrada.get("changes") or []:
            for mensagem in (mudanca.get("value") or {}).get("messages") or []:
                if mensagem.get("type", "unknown") == "text":
                    return mensagem
    return None


@webhook_bp.route("/webhook/whatsapp", methods=["GET", "POST"])
def webhook_whatsapp():
    """Valida e processa o webhook do WhatsApp."""

    service = current_app.config.get("webhook_service")
    if not service:
        return jsonify({"erro": "Serviço indisponível"}), 503
    if not service.enabled:
        return jsonify({"erro": "Webhook desabilitado"}), 403

    # Handshake de verificação (GET) usado pelo provedor ao cadastrar a URL.
    if request.method == "GET":
        if service.validar_token(request.args.get("hub.verify_token", "")):
            return request.args.get("hub.challenge", ""), 200
        return jsonify({"erro": "Token inválido"}), 403

    if not _segredo():
        logger.error(
            "Webhook recebido, mas WHATSAPP_WEBHOOK_SECRET não está configurado; "
            "a requisição foi recusada."
        )
        return jsonify({"erro": "Webhook não configurado"}), 503

    try:
        max_bytes = int(os.getenv("WHATSAPP_MAX_PAYLOAD_BYTES", 1024 * 1024))
    except ValueError:
        max_bytes = 1024 * 1024
    if request.content_length and request.content_length > max_bytes:
        return jsonify({"erro": "Payload muito grande"}), 413

    corpo = request.get_data() or b""
    if not assinatura_valida(corpo, request.headers.get(ASSINATURA_HEADER)):
        logger.warning("Webhook com assinatura ausente ou inválida recusado.")
        return jsonify({"erro": "Assinatura inválida"}), 403

    if len(corpo) > max_bytes:
        return jsonify({"erro": "Payload muito grande"}), 413

    dados = request.get_json(silent=True) or {}
    mensagem = _primeira_mensagem(dados)
    if mensagem is None:
        # Notificações de status/entrega não são comandos: apenas confirme.
        return jsonify({"OK": True}), 200

    try:
        resultado = service.processar_mensagem(
            {
                "from": mensagem.get("from", ""),
                "text": (mensagem.get("text") or {}).get("body", ""),
                "timestamp": _timestamp_iso(mensagem.get("timestamp")),
            }
        )
    except Exception:  # pragma: no cover - depende do provedor
        logger.exception("Erro ao processar mensagem do webhook")
        return jsonify({"erro": "Erro interno no servidor"}), 500

    return jsonify({"OK": True, "resultado": resultado}), 200


def _timestamp_iso(valor: Any) -> str:
    try:
        segundos = int(valor or 0)
    except (TypeError, ValueError):
        segundos = 0
    momento = (
        datetime.fromtimestamp(segundos, tz=timezone.utc)
        if segundos
        else datetime.now(timezone.utc)
    )
    return momento.isoformat()


__all__ = [
    "assinatura_valida",
    "webhook_bp",
    "webhook_whatsapp",
]
