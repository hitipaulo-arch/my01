"""Configuração comum dos testes.

* deixa o ``pytest`` rodar da raiz sem precisar ``PYTHONPATH``;
* garante ``SECRET_KEY`` de teste, que o ``config.py`` exige para importar —
  era por isso que ``from appmodules...`` explodia em coleta limpa;
* mantém os scripts manuais fora da coleta automática.
"""

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("PRODUCAO_SECRET_KEY", "test-producao-secret")

# Scripts que dependem de servidor vivo (não são testes automatizados).
collect_ignore = ["e2e_live_smoke.py"]
