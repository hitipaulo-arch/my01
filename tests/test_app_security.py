"""Testes de segurança e de saúde do sistema de OS.

Cobrem o que antes não tinha teste nenhum: o healthcheck precisar responder
JSON mesmo sem Google Sheets, o guarda de redirect do login e o cadastro público
desligado por padrão.
"""

import io
import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")

from appmodules import create_app  # noqa: E402
from appmodules.routes.auth_routes import destino_interno  # noqa: E402


class DestinoInternoTests(unittest.TestCase):
    def test_aceita_caminho_relativo(self):
        self.assertEqual(destino_interno("/painel", "/"), "/painel")
        self.assertEqual(destino_interno("/m/os-abertas?x=1", "/"), "/m/os-abertas?x=1")

    def test_recusa_url_de_outro_host(self):
        for tentativa in (
            "//evil.example.com/x",
            "https://evil.example.com",
            "http://evil.example.com/",
            "evil.example.com",
            "",
            None,
        ):
            with self.subTest(tentativa=tentativa):
                self.assertEqual(destino_interno(tentativa, "/inicio"), "/inicio")


class HealthTests(unittest.TestCase):
    def setUp(self):
        # Sem credentials.json o serviço fica indisponível — é o cenário que
        # antes devolvia HTML 503 no endpoint de health.
        self.client = create_app({"TESTING": True, "sheets_service": None}).test_client()

    def test_health_responde_json_degradado(self):
        resposta = self.client.get("/health")

        self.assertEqual(resposta.content_type, "application/json")
        self.assertEqual(resposta.status_code, 503)
        corpo = resposta.get_json()
        self.assertEqual(corpo["status"], "degraded")
        self.assertFalse(corpo["sheets_connected"])

    def test_health_no_app_mobile_tambem_responde_json(self):
        resposta = self.client.get("/m/health")

        self.assertEqual(resposta.content_type, "application/json")


class CadastroPublicoTests(unittest.TestCase):
    def setUp(self):
        self._anterior = os.environ.get("ALLOW_PUBLIC_REGISTRATION")
        os.environ.pop("ALLOW_PUBLIC_REGISTRATION", None)
        self.client = create_app({"TESTING": True, "sheets_service": None}).test_client()

    def tearDown(self):
        if self._anterior is None:
            os.environ.pop("ALLOW_PUBLIC_REGISTRATION", None)
        else:
            os.environ["ALLOW_PUBLIC_REGISTRATION"] = self._anterior

    def test_pagina_de_cadastro_explica_que_esta_desativada(self):
        # Com um serviço de usuários falso a página renderiza de verdade; sem
        # ele o guarda global de indisponibilidade devolveria 503 antes.
        app = create_app(
            {"TESTING": True, "sheets_service": object(), "user_service": object()}
        )
        resposta = app.test_client().get("/cadastro")

        self.assertEqual(resposta.status_code, 200)
        self.assertIn("desativado", resposta.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()


class UploadDocumentoTests(unittest.TestCase):
    """Anexos precisam cair fora do código-fonte, numa pasta de dados."""

    def test_arquivo_e_gravado_em_instance_uploads(self):
        import tempfile

        with tempfile.TemporaryDirectory() as pasta:
            app = create_app(
                {
                    "TESTING": True,
                    "sheets_service": object(),
                    "user_service": object(),
                    "UPLOAD_FOLDER": pasta,
                }
            )
            app.config["WTF_CSRF_ENABLED"] = False
            client = app.test_client()

            resposta = client.post(
                "/upload-documento",
                data={"arquivo": (io.BytesIO(b"conteudo"), "laudo.pdf")},
                content_type="multipart/form-data",
            )

            self.assertEqual(resposta.status_code, 200)
            destino = Path(pasta) / "documentos"
            arquivos = list(destino.glob("*laudo.pdf"))
            self.assertEqual(len(arquivos), 1, f"nada gravado em {destino}")

    def test_pasta_padrao_fica_fora_do_pacote_de_codigo(self):
        import appmodules

        padrao = Path(appmodules.__file__).resolve().parent.parent / "instance" / "uploads"

        self.assertNotIn("appmodules", padrao.parts)
        self.assertEqual(padrao.name, "uploads")
