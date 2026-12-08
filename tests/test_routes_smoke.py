"""Smoke test de todas as rotas GET com serviços falsos.

Garante que nenhuma tela quebra (5xx) e que as rotas protegidas continuam
redirecionando quem não está logado. Não toca no Google Sheets.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")

from appmodules import create_app  # noqa: E402
from appmodules.models.usuario import Role, Usuario  # noqa: E402


class _Sheets:
    """Dublê mínimo do SheetsService para as telas lerem dados vazios."""

    def is_available(self):
        return True, None

    def get_all_os(self, **kwargs):
        return []

    def get_all_producao(self, **kwargs):
        return []

    def get_time_records(self):
        return []

    def get_usuarios_raw(self):
        return []

    def get_os_by_id(self, _id):
        return None

    def get_os_by_row_id(self, _row):
        return None

    def get_producao_by_row_id(self, _row):
        return None

    def marcar_origem_padrao_producao(self, _origem="produção"):
        return 0


class _Usuarios:
    last_error = None

    def __init__(self):
        # Usuario de verdade: as telas chamam to_dict()/role.
        self.admin = Usuario(username="admin", senha_hash="", role=Role.ADMIN.value)

    def get_usuario(self, username):
        return self.admin if username == "admin" else None

    def get_todos_usuarios(self):
        return [self.admin]

    def criar_usuario(self, *args, **kwargs):
        return True

    def deletar_usuario(self, _username):
        return True


def _app():
    app = create_app(
        {"TESTING": True, "sheets_service": _Sheets(), "user_service": _Usuarios()}
    )
    app.config["WTF_CSRF_ENABLED"] = False
    return app


class RotasPublicasTests(unittest.TestCase):
    """Nenhuma tela pública pode devolver erro de servidor."""

    ROTAS = (
        "/",
        "/login",
        "/cadastro",
        "/consultar",
        "/os-abertas",
        "/upload-documento",
        "/instalar",
        "/mais",
        "/nova-os",
        "/offline",
        "/manifest.webmanifest",
        "/service-worker.js",
        "/qr-formulario.png",
        "/qr-app.png",
        "/producao-setor/login",
        "/producao-setor/instalar",
        "/producao-setor/offline",
        "/producao-setor/manifest.webmanifest",
        "/producao-setor/service-worker.js",
    )

    def setUp(self):
        self.client = _app().test_client()

    def test_telas_publicas_respondem_sem_erro_de_servidor(self):
        for rota in self.ROTAS:
            with self.subTest(rota=rota):
                resposta = self.client.get(rota)
                self.assertLess(
                    resposta.status_code, 500, f"{rota} devolveu {resposta.status_code}"
                )

    def test_health_responde_json(self):
        resposta = self.client.get("/health")

        self.assertEqual(resposta.content_type, "application/json")
        self.assertIn("status", resposta.get_json())


class RotasProtegidasTests(unittest.TestCase):
    """Sem sessão, as telas de gestão mandam para o login."""

    ROTAS = (
        "/gerenciar",
        "/usuarios",
        "/relatorios",
        "/tempo-por-funcionario",
        "/centrais",
        "/ferramentas",
        "/ferramentas/historico",
        "/admin/ia",
        "/producao",
        "/producao/dados",
        "/itens/2/editar",
    )

    def test_sem_login_redireciona(self):
        client = _app().test_client()

        for rota in self.ROTAS:
            with self.subTest(rota=rota):
                resposta = client.get(rota)
                self.assertIn(
                    resposta.status_code,
                    (302, 401, 403),
                    f"{rota} devolveu {resposta.status_code} sem sessão",
                )


class RotasComAdminTests(unittest.TestCase):
    """Com administrador logado, as telas renderizam (sem 5xx)."""

    ROTAS = (
        "/gerenciar",
        "/usuarios",
        "/relatorios",
        "/auditoria",
        "/tempo-por-funcionario",
        "/centrais",
        "/ferramentas",
        "/ferramentas/historico",
        "/admin/ia",
        "/producao",
        "/producao-abertas",
        "/itens",
        "/compras",
        "/dashboard-producao",
    )

    def setUp(self):
        app = _app()
        self.client = app.test_client()
        with self.client.session_transaction() as sessao:
            sessao["usuario"] = "admin"
            sessao["role"] = "admin"

    def test_telas_de_gestao_renderizam(self):
        for rota in self.ROTAS:
            with self.subTest(rota=rota):
                resposta = self.client.get(rota)
                self.assertLess(
                    resposta.status_code, 500, f"{rota} devolveu {resposta.status_code}"
                )


class RotaInexistenteTests(unittest.TestCase):
    def test_404_usa_a_pagina_de_erro(self):
        resposta = _app().test_client().get("/nao-existe")

        self.assertEqual(resposta.status_code, 404)
        self.assertIn("não encontrada", resposta.get_data(as_text=True).lower())


if __name__ == "__main__":
    unittest.main()
