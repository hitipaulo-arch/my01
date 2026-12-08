"""
WhatsApp Webhook Service - Receber e processar mensagens
Integração para receber mensagens do WhatsApp e processar comandos
"""

import os
import logging
import re
from typing import Optional, Dict, Any

logger = logging.getLogger(__name__)


class WhatsAppWebhookService:
    """
    Serviço para receber e processar mensagens WhatsApp.
    Suporta parsing de comandos e validação de remetente.
    """

    # Comandos suportados.
    #
    # As expressões são **ancoradas** de propósito: antes, ``re.search`` casava
    # em qualquer posição e uma frase como "não consegui concluir OS-12" era
    # lida como o comando "concluir". Agora o comando precisa ser a mensagem.
    COMANDOS = {
        "status": r"^status\s+(\S+)$",
        "concluir": r"^(?:concluir|conclu[íi]do|done|finalizar)\s+(\S+)$",
        "chegada": r"^(?:cheguei|chegada|arrived)\s+(\S+)$",
        "pausa": r"^(?:pausa|pause)\s+(\S+)$",
        "retomar": r"^(?:retomar|resume)\s+(\S+)$",
        "ajuda": r"^(?:ajuda|help|\?)$",
    }

    def __init__(self, sheets_service=None, whatsapp_phone: str = None):
        """
        Inicializa o serviço de webhook.

        Args:
            sheets_service: Serviço do Google Sheets para atualizar dados
            whatsapp_phone: Número de WhatsApp autorizado para receber (formato 55XXXXXXXXXXX)
        """
        self.sheets_service = sheets_service
        self.whatsapp_phone = whatsapp_phone or os.getenv("WHATSAPP_WEBHOOK_FROM")

        # Validar token obrigatório - não usar padrão inseguro
        self.webhook_token = os.getenv("WHATSAPP_WEBHOOK_TOKEN", "").strip()

        if not self.webhook_token:
            logger.warning(
                "⚠️  WHATSAPP_WEBHOOK_TOKEN não configurado. "
                "Webhook WhatsApp será DESABILITADO por questões de segurança. "
                "Gere um token seguro: python -c 'import secrets; print(secrets.token_urlsafe(32))'"
            )

        self.enabled = os.getenv(
            "WHATSAPP_WEBHOOK_ENABLED", "false"
        ).lower() == "true" and bool(self.webhook_token)

    def validar_token(self, token: str) -> bool:
        """Valida token do webhook para segurança"""
        return token == self.webhook_token and self.enabled

    def extrair_numero_whatsapp(self, telefone: str) -> str:
        """Extrai apenas dígitos do número de WhatsApp"""
        return "".join(filter(str.isdigit, telefone))

    def validar_remetente(self, telefone_remetente: str) -> bool:
        """Valida se o remetente é autorizado.

        Sem ``WHATSAPP_WEBHOOK_FROM`` ninguém é autorizado: aceitar qualquer
        remetente (comportamento antigo) era uma porta aberta para qualquer
        pessoa que descobrisse o número do WhatsApp da empresa.
        """

        if not self.whatsapp_phone:
            logger.warning(
                "WHATSAPP_WEBHOOK_FROM não configurado: mensagens serão recusadas."
            )
            return False

        remetente_digitos = self.extrair_numero_whatsapp(telefone_remetente)
        phone_digitos = self.extrair_numero_whatsapp(self.whatsapp_phone)

        autorizado = bool(remetente_digitos) and remetente_digitos == phone_digitos

        if not autorizado:
            logger.warning("Remetente não autorizado: %s", remetente_digitos)

        return autorizado

    def extrair_comando(self, mensagem: str) -> Optional[Dict[str, Any]]:
        """
        Extrai comando e parâmetros da mensagem.

        Returns:
            Dict com {'tipo': str, 'numero_os': str} ou None se não encontrar
        """
        # Remove pontuação/acento de cauda para "Concluir OS-12." continuar valendo.
        mensagem = " ".join(mensagem.strip().lower().rstrip(".! ").split())

        for tipo_comando, padrao in self.COMANDOS.items():
            match = re.match(padrao, mensagem)
            if match:
                if tipo_comando == "ajuda":
                    return {"tipo": "ajuda", "numero_os": None}

                numero_os = match.group(1).upper() if match.groups() else None
                return {"tipo": tipo_comando, "numero_os": numero_os}

        return None

    def _gerar_mensagem_ajuda(self) -> str:
        """Gera a mensagem de ajuda com os comandos disponíveis."""
        return (
            "📋 Comandos disponíveis:\n"
            "  • status OS-123 → Ver status da OS\n"
            "  • cheguei OS-123 → Notificar chegada\n"
            "  • concluir OS-123 → Finalizar OS\n"
            "  • pausa OS-123 → Pausar OS\n"
            "  • retomar OS-123 → Retomar OS\n"
            "  • ajuda → Mostrar esta mensagem"
        )

    def processar_mensagem(self, dados: Dict[str, Any]) -> Dict[str, Any]:
        """
        Processa uma mensagem WhatsApp recebida.

        Args:
            dados: Dict com 'from', 'text', 'timestamp'

        Returns:
            Dict com resultado do processamento
        """
        resultado = {
            "sucesso": False,
            "tipo": None,
            "numero_os": None,
            "resposta": "Erro ao processar mensagem",
        }

        try:
            telefone = dados.get("from", "")
            texto = dados.get("text", "").strip()

            # Validar remetente
            if not self.validar_remetente(telefone):
                resultado["resposta"] = "❌ Você não está autorizado a enviar comandos"
                return resultado

            # Extrair comando
            comando = self.extrair_comando(texto)

            if not comando:
                # Mensagem livre: responder com ajuda e marcar como processada
                resultado["sucesso"] = True
                resultado["tipo"] = "mensagem_livre"
                resultado["resposta"] = self._gerar_mensagem_ajuda()
                return resultado

            resultado["tipo"] = comando["tipo"]
            resultado["numero_os"] = comando["numero_os"]

            if comando["tipo"] == "ajuda":
                resultado["sucesso"] = True
                resultado["resposta"] = self._gerar_mensagem_ajuda()
                return resultado

            # Os comandos ainda não executam nada na planilha. Responder
            # "✅ Marcando ... como concluída" dava a impressão de que a OS tinha
            # sido alterada. Até o SheetsService ser ligado aqui, a resposta é
            # honesta e o comando não é reportado como aplicado.
            logger.info(
                "Comando '%s' para %s recebido, mas ainda não executado "
                "(integração com o SheetsService não implementada).",
                comando["tipo"],
                comando["numero_os"],
            )
            resultado["sucesso"] = False
            resultado["resposta"] = (
                f"ℹ️ Comando '{comando['tipo']}' para {comando['numero_os']} "
                "recebido, mas a execução automática ainda não está habilitada. "
                "Use o sistema web para alterar a OS."
            )

        except Exception as e:
            logger.error(f"Erro ao processar mensagem webhook: {e}")
            resultado["resposta"] = f"❌ Erro: {str(e)}"

        return resultado
