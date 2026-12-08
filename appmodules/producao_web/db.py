"""Banco de dados do app de produção (PostgreSQL, com SQLite para teste local).

O app de produção nasceu em cima de planilha. Com o banco, o mesmo fluxo dos 13
setores passa a ter chaves, índices e transações — e o histórico vira consulta,
não varredura de aba.

Backends suportados pela mesma camada (SQLAlchemy Core):

* **PostgreSQL** — o banco de produção. URL ``postgresql://usuario:senha@host:5432/banco``
  (aceita ``postgres://``, como o Railway e o Heroku entregam);
* **SQLite** — só para desenvolvimento e testes: ``sqlite:///instance/producao.db``.

O esquema abaixo é o contrato: as tabelas são criadas de forma **idempotente**
(``CREATE TABLE IF NOT EXISTS``) e nenhum dado de exemplo é inserido.

::

    ops           1 linha por ordem de produção (a peça/produto)
    op_setores    1 linha por OP **por setor** — status e data/hora da etapa
    historico     cada mudança de status, com quem alterou (auditoria)
    acessos       PIN de cada setor/gestão que pode entrar no app

As datas são gravadas como ``TIMESTAMP`` **sem fuso**, no horário local da
fábrica, exatamente como o resto do sistema já escreve (``datetime.now()``). A
conversão para o texto exibido (``dd/mm/aaaa hh:mm:ss``) fica em
:mod:`appmodules.producao_web.storage_db`, para que as telas existentes
continuem funcionando sem mudança.
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import (
    Boolean,
    Column,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    MetaData,
    String,
    Table,
    Text,
    UniqueConstraint,
    create_engine,
)
from sqlalchemy.engine import Engine
from sqlalchemy.pool import StaticPool

logger = logging.getLogger(__name__)

#: Versão do esquema — gravada em ``meta`` para futuras migrações.
VERSAO_ESQUEMA = 1

metadata = MetaData()

# ──────────────────────────────────────────────────────────────────────────────
# Tabelas
# ──────────────────────────────────────────────────────────────────────────────
ops = Table(
    "ops",
    metadata,
    Column("id", String(16), primary_key=True),
    Column("criado_em", DateTime, nullable=False),
    Column("nome_item", Text, nullable=False),
    Column("codigo", String(64), nullable=False),
    Column("mtc", String(16), nullable=False, server_default=""),
    Column("quantidade", Integer, nullable=False, server_default="0"),
    Column("cliente", Text, nullable=False, server_default=""),
    Column("prazo", Date, nullable=True),
    Column("material", Text, nullable=False, server_default=""),
    Column("observacao", Text, nullable=False, server_default=""),
    Column("criado_por", String(120), nullable=False, server_default=""),
    Column("concluida_em", DateTime, nullable=True),
    Index("ix_ops_criado_em", "criado_em"),
    Index("ix_ops_prazo", "prazo"),
    Index("ix_ops_concluida_em", "concluida_em"),
)

op_setores = Table(
    "op_setores",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "op_id",
        String(16),
        ForeignKey("ops.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("setor", String(64), nullable=False),
    Column("status", String(32), nullable=False),
    Column("iniciado_em", DateTime, nullable=True),
    Column("concluido_em", DateTime, nullable=True),
    Column("atualizado_em", DateTime, nullable=True),
    Column("atualizado_por", String(120), nullable=False, server_default=""),
    Column("observacao", Text, nullable=False, server_default=""),
    # Uma OP tem exatamente uma linha por setor: o banco impede duplicata,
    # coisa que a planilha aceitava em silêncio.
    UniqueConstraint("op_id", "setor", name="uq_op_setores_op_setor"),
    Index("ix_op_setores_setor_status", "setor", "status"),
    Index("ix_op_setores_op", "op_id"),
)

historico = Table(
    "historico",
    metadata,
    Column("id", Integer, primary_key=True, autoincrement=True),
    Column(
        "op_id",
        String(16),
        ForeignKey("ops.id", ondelete="CASCADE"),
        nullable=False,
    ),
    Column("setor", String(64), nullable=False, server_default=""),
    Column("status_anterior", String(32), nullable=False, server_default=""),
    Column("status_novo", String(32), nullable=False, server_default=""),
    Column("data_hora", DateTime, nullable=False),
    Column("quem", String(120), nullable=False, server_default=""),
    Column("observacao", Text, nullable=False, server_default=""),
    Index("ix_historico_op_data", "op_id", "data_hora"),
    Index("ix_historico_data", "data_hora"),
)

acessos = Table(
    "acessos",
    metadata,
    Column("chave", String(64), primary_key=True),
    Column("papel", String(16), nullable=False),
    Column("nome", String(120), nullable=False),
    Column("pin_hash", Text, nullable=False),
    Column("ativo", Boolean, nullable=False, server_default="1"),
    Column("criado_em", DateTime, nullable=False),
    Column("atualizado_em", DateTime, nullable=True),
)

meta = Table(
    "meta",
    metadata,
    Column("chave", String(64), primary_key=True),
    Column("valor", Text, nullable=False),
)

#: Contador atômico dos IDs de OP (``OP-0001``, ``OP-0002``…).
#:
#: O número **não** é derivado de ``MAX(id)``: dois pedidos simultâneos leriam o
#: mesmo máximo e tentariam gravar o mesmo ID. O ``UPDATE … valor + 1`` com
#: ``RETURNING`` dentro da transação serializa isso no próprio banco (no
#: PostgreSQL, o ``UPDATE`` trava a linha; no SQLite, trava o banco).
contadores = Table(
    "contadores",
    metadata,
    Column("nome", String(64), primary_key=True),
    Column("valor", Integer, nullable=False, server_default="0"),
)


# ──────────────────────────────────────────────────────────────────────────────
# Conexão
# ──────────────────────────────────────────────────────────────────────────────
def normalizar_url(url: str) -> str:
    """Ajusta a URL para o driver que está instalado.

    * ``postgres://…`` / ``postgresql://…`` → ``postgresql+psycopg://…``;
    * ``sqlite:///…`` fica como está.

    Serviços de hospedagem (Railway, Render, Supabase) entregam a URL em
    ``postgres://``, formato que o SQLAlchemy não reconhece sem o driver.
    """

    texto = str(url or "").strip()
    if texto.startswith("postgres://"):
        return "postgresql+psycopg://" + texto[len("postgres://") :]
    if texto.startswith("postgresql://"):
        return "postgresql+psycopg://" + texto[len("postgresql://") :]
    return texto


def e_sqlite(url: str) -> bool:
    return str(url or "").strip().startswith("sqlite")


def tipo_do_banco(url: str) -> str:
    """Nome curto do backend, para logs e para o ``/healthz``."""

    if not str(url or "").strip():
        return "postgres"
    if e_sqlite(url):
        if ":memory:" in url:
            return "sqlite-memoria"
        return "sqlite"
    return "postgres"


def criar_engine(url: str) -> Engine:
    """Cria o engine a partir da URL.

    Em SQLite liga ``foreign_keys`` (necessário para o ``ON DELETE CASCADE``) e
    usa uma única conexão compartilhada quando é ``:memory:``.

    Atenção: ``sqlite:///:memory:`` serve para **um** fluxo de requisições por
    vez (é o banco dos testes). Para exercitar concorrência de verdade use um
    arquivo SQLite ou, melhor, o PostgreSQL.
    """

    ajustada = normalizar_url(url)
    if not ajustada:
        raise ValueError(
            "Banco de dados não configurado: defina PRODUCAO_DATABASE_URL "
            "(ex.: postgresql://usuario:senha@localhost:5432/producao)."
        )

    if e_sqlite(ajustada):
        opcoes: dict[str, Any] = {
            "connect_args": {"check_same_thread": False, "timeout": 30},
            "future": True,
        }
        if ":memory:" in ajustada:
            opcoes["poolclass"] = StaticPool
        engine = create_engine(ajustada, **opcoes)

        from sqlalchemy import event, text

        @event.listens_for(engine, "connect")
        def _sqlite_por_conexao(conexao, _registro):  # pragma: no cover - driver
            cursor = conexao.cursor()
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.close()

        with engine.begin() as conexao:
            conexao.execute(text("PRAGMA foreign_keys=ON"))
        return engine

    return create_engine(
        ajustada,
        pool_pre_ping=True,  # o Postgres derruba conexão ociosa; isto a recria
        pool_size=5,
        max_overflow=10,
        pool_recycle=1800,
        future=True,
    )


def garantir_schema(engine: Engine) -> None:
    """Cria as tabelas que ainda não existem (idempotente).

    Também sincroniza o contador de IDs com o maior número existente — é o que
    permite rodar a migração da planilha e continuar de onde ela parou.
    """

    metadata.create_all(engine)
    from sqlalchemy import insert, update

    with engine.begin() as conexao:
        linha = conexao.execute(
            meta.select().where(meta.c.chave == "versao_esquema")
        ).first()
        if linha is None:
            conexao.execute(
                insert(meta).values(chave="versao_esquema", valor=str(VERSAO_ESQUEMA))
            )
        elif str(linha.valor) != str(VERSAO_ESQUEMA):
            conexao.execute(
                update(meta)
                .where(meta.c.chave == "versao_esquema")
                .values(valor=str(VERSAO_ESQUEMA))
            )
        _sincronizar_contador(conexao)


def _sincronizar_contador(conexao) -> None:
    """Deixa o contador em ``max(maior ID existente, valor atual)``."""

    from sqlalchemy import func, insert, update

    maior = int(
        conexao.execute(
            func.max(func.cast(func.substring(ops.c.id, 4), Integer))
        ).scalar()
        or 0
    )
    atual = conexao.execute(
        contadores.select().where(contadores.c.nome == "op")
    ).first()
    if atual is None:
        conexao.execute(insert(contadores).values(nome="op", valor=maior))
    elif int(atual.valor) < maior:
        conexao.execute(
            update(contadores).where(contadores.c.nome == "op").values(valor=maior)
        )


def proximo_numero_op(conexao) -> int:
    """Reserva o próximo número de OP **dentro da transação**.

    O ``UPDATE … RETURNING`` é o que garante unicidade sob concorrência: a
    segunda transação espera a primeira e recebe o número seguinte.
    """

    from sqlalchemy import insert, update

    resultado = conexao.execute(
        update(contadores)
        .where(contadores.c.nome == "op")
        .values(valor=contadores.c.valor + 1)
        .returning(contadores.c.valor)
    ).scalar()
    if resultado is None:  # banco antigo, sem a linha do contador
        conexao.execute(insert(contadores).values(nome="op", valor=1))
        return 1
    return int(resultado)


def descrever_schema() -> list[str]:
    """Lista ``tabela: colunas`` — usado pelo script de inicialização."""

    return [
        f"{tabela.name}: " + ", ".join(coluna.name for coluna in tabela.columns)
        for tabela in metadata.sorted_tables
    ]


__all__ = [
    "VERSAO_ESQUEMA",
    "acessos",
    "contadores",
    "criar_engine",
    "descrever_schema",
    "e_sqlite",
    "garantir_schema",
    "historico",
    "metadata",
    "meta",
    "normalizar_url",
    "op_setores",
    "ops",
    "proximo_numero_op",
    "tipo_do_banco",
]
