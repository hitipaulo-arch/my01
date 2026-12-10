"""App de produção — ponto de entrada.

Roda **separado** do sistema de OS, em outra porta:

    # desenvolvimento
    python producao_app.py

    # produção (servidor)
    PRODUCAO_STORAGE=banco \
    PRODUCAO_DATABASE_URL=postgresql://usuario:senha@host:5432/producao \
    PRODUCAO_SECRET_KEY=<chave> \
    PRODUCAO_ADMIN_PIN=123456 \
    gunicorn -w 2 --threads 4 -b 0.0.0.0:5001 producao_app:app

O armazenamento é escolhido por ``PRODUCAO_STORAGE``:

* ``banco`` (recomendado) — PostgreSQL em ``PRODUCAO_DATABASE_URL``; crie as
  tabelas uma vez com ``python scripts/init_db_producao.py``;
* ``local`` — arquivo JSON, para desenvolvimento (começa vazio);
* ``sheets`` — planilha própria em ``PRODUCAO_SPREADSHEET_ID`` (modo original).

Detalhes em ``BANCO_DE_DADOS.md``.
"""

from __future__ import annotations

import os

from appmodules.producao_web import create_app

app = create_app()


if __name__ == "__main__":
    porta = int(os.getenv("PRODUCAO_PORT", app.config.get("PORT", 5001)))
    app.run(
        host="0.0.0.0",
        port=porta,
        debug=bool(app.config.get("DEBUG")),
    )
