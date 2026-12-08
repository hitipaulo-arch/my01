"""Prepara o banco de dados do app de produção e migra a planilha, se houver.

O banco sobe **vazio**: este script cria as tabelas e, só quando pedido, copia
para dentro delas o que já existe na planilha da produção (OPs, setores,
histórico e PINs). Nenhum dado de exemplo é inventado.

Uso::

    # só cria as tabelas do banco vazio
    PRODUCAO_DATABASE_URL=postgresql://... python scripts/init_db_producao.py

    # cria as tabelas e copia a planilha para dentro do banco
    PRODUCAO_DATABASE_URL=postgresql://... \
    PRODUCAO_SPREADSHEET_ID=<id da planilha> \
    python scripts/init_db_producao.py --migrar-planilha

    # ensaio: mostra o que seria copiado, sem gravar nada
    python scripts/init_db_producao.py --migrar-planilha --dry-run

A migração é **idempotente**: rodar de novo não duplica OP, setor, histórico nem
acesso. O que já existe no banco é mantido; só o que falta entra.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

BASE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(BASE))

from sqlalchemy import func, insert, select  # noqa: E402

from appmodules.producao_web.db import (  # noqa: E402
    acessos as t_acessos,
)
from appmodules.producao_web.db import (  # noqa: E402
    _sincronizar_contador,
    criar_engine,
    descrever_schema,
    e_sqlite,
    garantir_schema,
    historico as t_historico,
)
from appmodules.producao_web.db import (  # noqa: E402
    op_setores as t_setores,
)
from appmodules.producao_web.db import (  # noqa: E402
    ops as t_ops,
)
from appmodules.producao_web.storage import GoogleSheetsStorage  # noqa: E402
from appmodules.producao_web.storage_db import (  # noqa: E402
    para_data,
    para_datetime,
)


def _url(args) -> str:
    url = args.banco or os.getenv("PRODUCAO_DATABASE_URL", "") or os.getenv("DATABASE_URL", "")
    if not url.strip():
        raise SystemExit(
            "✗ Informe o banco em PRODUCAO_DATABASE_URL (ou passe --banco).\n"
            "  Ex.: postgresql://usuario:senha@localhost:5432/producao"
        )
    return url.strip()


def _contar(engine, tabela) -> int:
    with engine.connect() as conexao:
        return int(conexao.execute(select(func.count()).select_from(tabela)).scalar() or 0)


def migrar(
    engine,
    planilha: GoogleSheetsStorage,
    *,
    dry_run: bool = False,
    sobrescrever: bool = False,
) -> dict[str, int]:
    """Copia planilha → banco. Devolve quantas linhas entraram em cada tabela."""

    resultado = {"ops": 0, "op_setores": 0, "historico": 0, "acessos": 0}

    ops = planilha.listar_ops()
    setores = planilha.listar_setores()
    historico = planilha.listar_historico()
    acessos = planilha.listar_acessos()

    with engine.begin() as conexao:
        ids_no_banco = set(conexao.execute(select(t_ops.c.id)).scalars())
        for op in ops:
            if op["id"] in ids_no_banco:
                continue
            conexao.execute(
                insert(t_ops).values(
                    id=op["id"],
                    criado_em=para_datetime(op.get("criado_em")) or para_datetime("01/01/2000"),
                    nome_item=op.get("nome_item", ""),
                    codigo=op.get("codigo", ""),
                    mtc=op.get("mtc", ""),
                    quantidade=int(op.get("quantidade") or 0),
                    cliente=op.get("cliente", ""),
                    prazo=para_data(op.get("prazo")),
                    material=op.get("material", ""),
                    observacao=op.get("observacao", ""),
                    criado_por=op.get("criado_por", ""),
                    concluida_em=para_datetime(op.get("concluida_em")),
                )
            )
            resultado["ops"] += 1

        pares_no_banco = {
            (op_id, setor)
            for op_id, setor in conexao.execute(
                select(t_setores.c.op_id, t_setores.c.setor)
            ).all()
        }
        for linha in setores:
            chave = (linha["op_id"], linha["setor"])
            if chave in pares_no_banco:
                continue
            conexao.execute(
                insert(t_setores).values(
                    op_id=linha["op_id"],
                    setor=linha["setor"],
                    status=linha.get("status") or "Não iniciado",
                    iniciado_em=para_datetime(linha.get("iniciado_em")),
                    concluido_em=para_datetime(linha.get("concluido_em")),
                    atualizado_em=para_datetime(linha.get("atualizado_em")),
                    atualizado_por=linha.get("atualizado_por", ""),
                    observacao=linha.get("observacao", ""),
                )
            )
            resultado["op_setores"] += 1

        # Histórico não tem chave natural: a planilha não guarda um ID por linha.
        # Para não duplicar numa segunda execução, só migra quando o banco está
        # sem histórico para aquela OP.
        ops_com_historico = set(
            conexao.execute(select(t_historico.c.op_id).distinct()).scalars()
        )
        for registro in historico:
            if registro["op_id"] in ops_com_historico:
                continue
            conexao.execute(
                insert(t_historico).values(
                    op_id=registro["op_id"],
                    setor=registro.get("setor", ""),
                    status_anterior=registro.get("status_anterior", ""),
                    status_novo=registro.get("status_novo", ""),
                    data_hora=para_datetime(registro.get("data_hora")) or para_datetime("01/01/2000"),
                    quem=registro.get("quem", ""),
                    observacao=registro.get("observacao", ""),
                )
            )
            resultado["historico"] += 1

        chaves_no_banco = set(conexao.execute(select(t_acessos.c.chave)).scalars())
        for acesso in acessos:
            if acesso["chave"] in chaves_no_banco:
                continue
            conexao.execute(
                insert(t_acessos).values(
                    chave=acesso["chave"],
                    papel=acesso.get("papel") or "setor",
                    nome=acesso.get("nome", ""),
                    pin_hash=acesso.get("pin_hash", ""),
                    ativo=bool(acesso.get("ativo", True)),
                    criado_em=para_datetime(acesso.get("criado_em")) or para_datetime("01/01/2000"),
                )
            )
            resultado["acessos"] += 1

        if dry_run:
            conexao.rollback()
        else:
            # Depois de copiar, o contador de IDs parte do maior número migrado.
            _sincronizar_contador(conexao)

    return resultado


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Cria o esquema do banco da produção e (opcional) migra a planilha."
    )
    parser.add_argument("--banco", default=None, help="URL do banco (padrão: PRODUCAO_DATABASE_URL)")
    parser.add_argument(
        "--migrar-planilha",
        action="store_true",
        help="Copia a planilha da produção (PRODUCAO_SPREADSHEET_ID) para o banco",
    )
    parser.add_argument("--planilha", default=None, help="ID ou URL da planilha da produção")
    parser.add_argument(
        "--credenciais", default=str(BASE / "credentials.json"), help="Caminho do credentials.json"
    )
    parser.add_argument("--dry-run", action="store_true", help="Não grava nada; só mostra o plano")
    args = parser.parse_args()

    url = _url(args)
    engine = criar_engine(url)

    print(f"Banco: {'SQLite' if e_sqlite(url) else 'PostgreSQL'}")
    if args.dry_run:
        # Sem DDL no dry-run: não se cria tabela só para ensaiar.
        print("(ensaio — nenhuma alteração será gravada)")
    else:
        garantir_schema(engine)
        print("✓ Esquema criado/atualizado (idempotente):")
        for linha in descrever_schema():
            print(f"   {linha}")

    if not args.migrar_planilha:
        if not args.dry_run:
            print("\nBanco vazio e pronto.")
            print("Para copiar a planilha existente, rode com --migrar-planilha.")
        return 0

    planilha_id = args.planilha or os.getenv("PRODUCAO_SPREADSHEET_ID", "").strip()
    if not planilha_id:
        print("✗ Informe PRODUCAO_SPREADSHEET_ID (ou --planilha) para migrar.")
        return 1

    origem = GoogleSheetsStorage(spreadsheet_id=planilha_id, credenciais=args.credenciais)
    disponivel, erro = origem.disponivel()
    if not disponivel:
        print(f"✗ Planilha indisponível: {erro}")
        return 1

    print(f"\nLendo planilha {planilha_id}…")
    totais = migrar(engine, origem, dry_run=args.dry_run)

    if args.dry_run:
        print("\nSeriam copiados:")
    else:
        print("\nCopiado para o banco:")
    print(f"   OPs.........: {totais['ops']}")
    print(f"   Setores.....: {totais['op_setores']}")
    print(f"   Histórico...: {totais['historico']}")
    print(f"   Acessos.....: {totais['acessos']}")

    if not args.dry_run:
        print("\nConferência no banco:")
        print(f"   OPs.........: {_contar(engine, t_ops)}")
        print(f"   Setores.....: {_contar(engine, t_setores)}")
        print(f"   Histórico...: {_contar(engine, t_historico)}")
        print(f"   Acessos.....: {_contar(engine, t_acessos)}")
        print("\nPronto. Configure PRODUCAO_STORAGE=banco e PRODUCAO_DATABASE_URL no app.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
