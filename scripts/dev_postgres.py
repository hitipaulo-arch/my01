"""Sobe um PostgreSQL local (embarcado) para rodar o app de produção.

Por que existe: em máquina de desenvolvimento nem sempre há PostgreSQL
instalado, e em ambientes sem apt/Docker (como o sandbox do Arena) não há como
instalar o servidor pelo sistema. O pacote ``pgserver`` traz binários do
PostgreSQL prontos para o Python atual — sem Docker, sem root.

O cluster fica em ``instance/pgdata`` (fora do Git) e os dados **persistem**
entre reinícios do processo, enquanto o sandbox existir.

Uso::

    python scripts/dev_postgres.py start    # sobe (se já estiver de pé, não faz nada)
    python scripts/dev_postgres.py url      # imprime a URL para PRODUCAO_DATABASE_URL
    python scripts/dev_postgres.py psql     # abre o psql interativo
    python scripts/dev_postgres.py stop     # desliga

Depois do ``start``, aponte o app::

    export PRODUCAO_STORAGE=banco
    export PRODUCAO_DATABASE_URL="$(python scripts/dev_postgres.py url)"

Em produção (Railway/Render/Supabase) nada disso é usado: lá a URL vem da
hospedagem. Veja ``BANCO_DE_DADOS.md``.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
PGDATA = BASE / "instance" / "pgdata"
BANCO = "producao"


def _pgserver():
    try:
        import pgserver
    except ImportError:  # pragma: no cover - depende do ambiente
        print(
            "✗ Pacote 'pgserver' não instalado.\n"
            "  Instale com: pip install pgserver\n"
            "  (em produção use o PostgreSQL da hospedagem — isto é só para dev)",
            file=sys.stderr,
        )
        raise SystemExit(2)
    return pgserver


def servidor(limpar: bool = False):
    """Abre/sobe o servidor. ``limpar`` apaga o cluster (só quando pedido)."""

    pgserver = _pgserver()
    if limpar and PGDATA.exists():
        import shutil

        shutil.rmtree(PGDATA)
    PGDATA.parent.mkdir(parents=True, exist_ok=True)
    PGDATA.mkdir(parents=True, exist_ok=True)
    srv = pgserver.get_server(str(PGDATA), cleanup_mode=None)
    srv.ensure_postgres_running()
    return srv


def url(srv) -> str:
    """URL do banco ``producao`` (socket Unix dentro de ``instance/pgdata``)."""

    return f"postgresql://postgres:@/{BANCO}?host={PGDATA}"


def _banco_existe(srv) -> bool:
    saida = srv.psql("SELECT 1 FROM pg_database WHERE datname='producao';")
    return "(1 row)" in saida or "1 row" in saida


def cmd_start(args) -> int:
    srv = servidor(limpar=args.reset)
    if not _banco_existe(srv):
        srv.psql(f"CREATE DATABASE {BANCO};")
        print(f"✓ Banco '{BANCO}' criado")
    print("✓ PostgreSQL de desenvolvimento no ar")
    print(f"  dados: {PGDATA}")
    print(f"  url:   {url(srv)}")
    return 0


def cmd_url(args) -> int:
    print(url(servidor()))
    return 0


def cmd_psql(args) -> int:
    """"psql" no banco do app (sem argumento, abre o prompt interativo)."""

    srv = servidor()
    if not _banco_existe(srv):
        srv.psql(f"CREATE DATABASE {BANCO};")
    # ``PostgresServer.psql`` é o **método** que executa SQL; o binário fica em
    # ``pgserver/pginstall/bin`` (caminho documentado pelo módulo ``_commands``).
    binario = str(
        Path(sys.modules["pgserver"].__file__).parent / "pginstall" / "bin" / "psql"
    )
    comando = [binario, "-h", str(PGDATA), "-U", "postgres", "-d", BANCO]
    if args.comando:
        comando += ["-c", args.comando]
    return subprocess.call(comando)


def cmd_stop(args) -> int:
    pgserver = _pgserver()
    if not (PGDATA / "postmaster.pid").exists():
        print("já está parado")
        return 0
    pgserver.pg_ctl(str(PGDATA), "-D", str(PGDATA), "stop", "-m", "fast")
    print("✓ PostgreSQL parado")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="PostgreSQL local para o app de produção")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_start = sub.add_parser("start", help="sobe o servidor e garante o banco 'producao'")
    p_start.add_argument("--reset", action="store_true", help="apaga o cluster antes de subir")
    p_start.set_defaults(func=cmd_start)

    p_url = sub.add_parser("url", help="imprime a URL de conexão")
    p_url.set_defaults(func=cmd_url)

    p_psql = sub.add_parser("psql", help="abre o psql (ou roda um comando com --comando)")
    p_psql.add_argument("--comando", default=None)
    p_psql.set_defaults(func=cmd_psql)

    p_stop = sub.add_parser("stop", help="desliga o servidor")
    p_stop.set_defaults(func=cmd_stop)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
