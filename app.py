"""Ponto de entrada principal da aplicação Flask.

Este arquivo é só a "cola" entre a factory (:mod:`appmodules.app_factory`) e o
servidor: cria o ``app`` que o gunicorn importa e registra os ganchos que
dependem do módulo (Provedor de IA). Regra de negócio mora em ``appmodules``.
"""

import logging
import os

from appmodules import create_app
from appmodules.services.ai_service import (
    build_admin_ai_context as _build_admin_ai_context,
    get_ai_model_candidates as _get_ai_model_candidates,
    get_ai_model_name as _get_ai_model_name,
    get_nvidia_ai_client as _get_nvidia_ai_client,
)
from config import Config

try:
    from openai import OpenAI
except ImportError:  # pragma: no cover
    OpenAI = None

logging.basicConfig(
    level=getattr(logging, Config.LOGGING.LEVEL.upper(), logging.INFO),
    format=Config.LOGGING.FORMAT,
)
logger = logging.getLogger(__name__)


def get_nvidia_ai_client():
    """Wrapper compatível que permite monkeypatch de ``app.OpenAI``."""

    return _get_nvidia_ai_client(openai_cls=OpenAI)


get_ai_model_candidates = _get_ai_model_candidates
get_ai_model_name = _get_ai_model_name
build_admin_ai_context = _build_admin_ai_context


app = create_app()


def _modelos_disponiveis() -> list[str]:
    """Modelo preferido primeiro, sem repetir candidatos."""

    preferido = get_ai_model_name()
    return [preferido, *[m for m in get_ai_model_candidates() if m != preferido]]


# Injeção dos provedores de IA via config: mantém a rota /admin/ia testável sem
# importar este módulo (os testes trocam esses valores por fakes).
app.config.update(
    {
        "get_nvidia_ai_client": lambda: get_nvidia_ai_client(),
        "get_ai_model_candidates": _modelos_disponiveis,
        "get_ai_model_name": lambda: get_ai_model_name(),
        "build_admin_ai_context": lambda: build_admin_ai_context(),
    }
)


@app.route("/favicon.ico")
def favicon():
    return "", 204


if __name__ == "__main__":
    app.run(
        host=os.getenv("HOST", "127.0.0.1"),
        port=int(os.getenv("PORT", Config.FLASK.PORT)),
        debug=os.getenv("FLASK_DEBUG", str(Config.FLASK.DEBUG)).lower()
        in ("true", "1"),
    )
