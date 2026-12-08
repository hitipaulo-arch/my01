"""Testes do webhook do WhatsApp e do serviço de comandos.

Cobrem os dois problemas que deixavam a integração muda ou insegura:

* o POST era barrado pelo CSRF global (400) antes de chegar na rota;
* sem ``WHATSAPP_WEBHOOK_FROM`` o serviço aceitava qualquer remetente.
"""

import hashlib
import hmac
import json
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")

from appmodules import create_app  # noqa: E402
from appmodules.routes.webhook_routes import assinatura_valida  # noqa: E402
from appmodules.services.whatsapp_webhook_service import WhatsAppWebhookService  # noqa: E402

SEGREDO = "segredo-de-teste"


def _payload(texto: str = "status OS-123", remetente: str = "5511999998888") -> bytes:
    return json.dumps(
        {
            "entry": [
                {
                    "changes": [
                        {
                            "value": {
                                "messages": [
                                    {
                                        "from": remetente,
                                        "type": "text",
                                        "text": {"body": texto},
                                        "timestamp": "1700000000",
                                    }
                                ]
                            }
                        }
                    ]
                }
            ]
        }
    ).encode()


def _assinar(corpo: bytes, segredo: str = SEGREDO) -> str:
    return "sha256=" + hmac.new(segredo.encode(), corpo, hashlib.sha256).hexdigest()


class WebhookRoutesTests(unittest.TestCase):
    def setUp(self):
        self._ambiente = {
            chave: os.environ.get(chave)
            for chave in (
                "WHATSAPP_WEBHOOK_ENABLED",
                "WHATSAPP_WEBHOOK_TOKEN",
                "WHATSAPP_WEBHOOK_SECRET",
                "WHATSAPP_WEBHOOK_FROM",
            )
        }
        os.environ.update(
            {
                "WHATSAPP_WEBHOOK_ENABLED": "true",
                "WHATSAPP_WEBHOOK_TOKEN": "token-de-verificacao",
                "WHATSAPP_WEBHOOK_SECRET": SEGREDO,
                "WHATSAPP_WEBHOOK_FROM": "5511999998888",
            }
        )
        self.app = create_app({"TESTING": True})
        self.client = self.app.test_client()

    def tearDown(self):
        for chave, valor in self._ambiente.items():
            if valor is None:
                os.environ.pop(chave, None)
            else:
                os.environ[chave] = valor

    def test_get_com_token_correto_ecoa_o_desafio(self):
        resposta = self.client.get(
            "/webhook/whatsapp",
            query_string={
                "hub.verify_token": "token-de-verificacao",
                "hub.challenge": "desafio-123",
            },
        )

        self.assertEqual(resposta.status_code, 200)
        self.assertEqual(resposta.get_data(as_text=True), "desafio-123")

    def test_get_com_token_errado_e_recusado(self):
        resposta = self.client.get(
            "/webhook/whatsapp", query_string={"hub.verify_token": "errado"}
        )

        self.assertEqual(resposta.status_code, 403)

    def test_post_assinado_nao_e_barrado_pelo_csrf(self):
        """Regressão: o CSRF global devolvia 400 antes de chegar na rota."""

        corpo = _payload("status OS-123")
        resposta = self.client.post(
            "/webhook/whatsapp",
            data=corpo,
            content_type="application/json",
            headers={"X-Hub-Signature-256": _assinar(corpo)},
        )

        self.assertEqual(resposta.status_code, 200, resposta.get_data(as_text=True))
        self.assertTrue(resposta.get_json()["OK"])

    def test_post_sem_assinatura_e_recusado(self):
        resposta = self.client.post(
            "/webhook/whatsapp",
            data=_payload(),
            content_type="application/json",
        )

        self.assertEqual(resposta.status_code, 403)

    def test_post_com_assinatura_errada_e_recusado(self):
        corpo = _payload()
        resposta = self.client.post(
            "/webhook/whatsapp",
            data=corpo,
            content_type="application/json",
            headers={"X-Hub-Signature-256": _assinar(corpo, "outro-segredo")},
        )

        self.assertEqual(resposta.status_code, 403)

    def test_sem_segredo_configurado_recusa_em_vez_de_aceitar(self):
        os.environ["WHATSAPP_WEBHOOK_SECRET"] = ""
        corpo = _payload()

        resposta = self.client.post(
            "/webhook/whatsapp",
            data=corpo,
            content_type="application/json",
            headers={"X-Hub-Signature-256": _assinar(corpo, "")},
        )

        self.assertEqual(resposta.status_code, 503)

    def test_payload_sem_mensagem_de_texto_responde_ok(self):
        corpo = b'{"entry": [{"changes": [{"value": {"statuses": []}}]}]}'

        resposta = self.client.post(
            "/webhook/whatsapp",
            data=corpo,
            content_type="application/json",
            headers={"X-Hub-Signature-256": _assinar(corpo)},
        )

        self.assertEqual(resposta.status_code, 200)
        self.assertTrue(resposta.get_json()["OK"])


class AssinaturaTests(unittest.TestCase):
    def test_assinatura_valida(self):
        corpo = b"conteudo"
        os.environ["WHATSAPP_WEBHOOK_SECRET"] = SEGREDO

        self.assertTrue(assinatura_valida(corpo, _assinar(corpo)))
        self.assertFalse(assinatura_valida(corpo, _assinar(corpo, "outro")))
        self.assertFalse(assinatura_valida(corpo, None))
        self.assertFalse(assinatura_valida(corpo, "sha1=abc"))


class ComandosTests(unittest.TestCase):
    def setUp(self):
        os.environ["WHATSAPP_WEBHOOK_FROM"] = "5511999998888"
        self.service = WhatsAppWebhookService()

    def test_comando_no_inicio_da_mensagem_e_reconhecido(self):
        self.assertEqual(
            self.service.extrair_comando("status OS-123"),
            {"tipo": "status", "numero_os": "OS-123"},
        )
        self.assertEqual(
            self.service.extrair_comando("Concluir OS-12."),
            {"tipo": "concluir", "numero_os": "OS-12"},
        )

    def test_frase_comum_nao_vira_comando(self):
        """Antes, ``re.search`` casava 'concluir' no meio da frase."""

        self.assertIsNone(
            self.service.extrair_comando("não consegui concluir OS-12 ainda")
        )

    def test_remetente_desconhecido_e_recusado(self):
        self.assertTrue(self.service.validar_remetente("+55 11 99999-8888"))
        self.assertFalse(self.service.validar_remetente("5511900000000"))

    def test_sem_numero_autorizado_ninguem_entra(self):
        os.environ.pop("WHATSAPP_WEBHOOK_FROM", None)
        service = WhatsAppWebhookService()

        self.assertFalse(service.validar_remetente("5511999998888"))

    def test_comando_recebido_nao_e_reportado_como_executado(self):
        resultado = self.service.processar_mensagem(
            {"from": "5511999998888", "text": "concluir OS-123", "timestamp": ""}
        )

        self.assertFalse(resultado["sucesso"])
        self.assertIn("ainda não está habilitada", resultado["resposta"])


if __name__ == "__main__":
    unittest.main()
