"""Armazenamento em **banco de dados** do app de produção.

Este módulo implementa o mesmo contrato de :class:`ProducaoStorage` (planilha /
arquivo local), mas com PostgreSQL de verdade: transação, chave única e
consulta. As telas, o login por PIN e o PWA não sabem a diferença — o que muda
é a infraestrutura por baixo.

Decisões que valem registro:

* **Datas no banco, texto na tela.** O banco guarda ``TIMESTAMP``/``DATE``; as
  telas já falam ``dd/mm/aaaa hh:mm:ss`` e o resto do sistema depende disso.
  A conversão fica aqui, na borda, para o resto do código não mudar.
* **Nada de dado fictício.** O banco sobe vazio; quem não existir, não existe.
  A migração da planilha é opcional e explícita (``scripts/migrar_planilha_para_banco.py``).
* **Transação por operação.** Mudar o status de um setor grava a linha do setor,
  o histórico e o carimbo de conclusão da OP na mesma transação: ou tudo entra,
  ou nada entra. A planilha não oferecia isso.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any, Iterable, Mapping

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.engine import Engine
from sqlalchemy.exc import IntegrityError

from appmodules.producao_web import setores as fluxo
from appmodules.producao_web.db import (
    acessos as t_acessos,
)
from appmodules.producao_web.db import (
    criar_engine,
    e_sqlite,
    garantir_schema,
    historico as t_historico,
    proximo_numero_op,
)
from appmodules.producao_web.db import (
    op_setores as t_setores,
)
from appmodules.producao_web.db import (
    ops as t_ops,
)
from appmodules.producao_web.storage import (
    ProducaoStorage,
    _int,
    _texto,
)

logger = logging.getLogger(__name__)

FORMATOS_DATA = ("%d/%m/%Y", "%d/%m/%Y %H:%M:%S", "%d/%m/%Y %H:%M")


# ──────────────────────────────────────────────────────────────────────────────
# Conversão texto (telas) <-> data (banco)
# ──────────────────────────────────────────────────────────────────────────────
def para_data(valor: Any) -> date | None:
    """``dd/mm/aaaa`` (ou ``date``) → ``date``; qualquer outra coisa → ``None``."""

    if isinstance(valor, datetime):
        return valor.date()
    if isinstance(valor, date):
        return valor
    texto = _texto(valor)
    if not texto:
        return None
    for formato in FORMATOS_DATA:
        try:
            return datetime.strptime(texto, formato).date()
        except ValueError:
            continue
    return None


def para_datetime(valor: Any) -> datetime | None:
    if isinstance(valor, datetime):
        return valor.replace(microsecond=0)
    if isinstance(valor, date):
        return datetime(valor.year, valor.month, valor.day)
    texto = _texto(valor)
    if not texto:
        return None
    for formato in FORMATOS_DATA:
        try:
            return datetime.strptime(texto, formato)
        except ValueError:
            continue
    return None


def texto_data(valor: Any) -> str:
    """Data do banco → ``dd/mm/aaaa`` (o formato que as telas esperam)."""

    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y")
    if isinstance(valor, date):
        return valor.strftime("%d/%m/%Y")
    return _texto(valor)


def texto_data_hora(valor: Any) -> str:
    """Data/hora do banco → ``dd/mm/aaaa hh:mm:ss`` (o formato do sistema)."""

    if isinstance(valor, datetime):
        return valor.strftime("%d/%m/%Y %H:%M:%S")
    if isinstance(valor, date):
        return valor.strftime("%d/%m/%Y 00:00:00")
    return _texto(valor)


def agora() -> datetime:
    """Horário local da fábrica, sem microssegundos."""

    return datetime.now().replace(microsecond=0)


def _dados_op(linha: Mapping[str, Any]) -> dict[str, Any]:
    """Linha da tabela ``ops`` → dicionário no formato das telas."""

    return {
        "id": _texto(linha["id"]),
        "criado_em": texto_data_hora(linha["criado_em"]),
        "nome_item": _texto(linha["nome_item"]),
        "codigo": _texto(linha["codigo"]),
        "mtc": _texto(linha["mtc"]),
        "quantidade": _int(linha["quantidade"], 0),
        "cliente": _texto(linha["cliente"]),
        "prazo": texto_data(linha["prazo"]),
        "material": _texto(linha["material"]),
        "observacao": _texto(linha["observacao"]),
        "criado_por": _texto(linha["criado_por"]),
        "concluida_em": texto_data_hora(linha["concluida_em"]),
    }


def _dados_setor(linha: Mapping[str, Any]) -> dict[str, Any]:
    """Linha de ``op_setores`` → dicionário no formato das telas."""

    return {
        "op_id": _texto(linha["op_id"]),
        "setor": _texto(linha["setor"]),
        "status": fluxo.normalizar_status(linha["status"]),
        "iniciado_em": texto_data_hora(linha["iniciado_em"]),
        "concluido_em": texto_data_hora(linha["concluido_em"]),
        "atualizado_em": texto_data_hora(linha["atualizado_em"]),
        "atualizado_por": _texto(linha["atualizado_por"]),
        "observacao": _texto(linha["observacao"]),
    }


def _dados_historico(linha: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "op_id": _texto(linha["op_id"]),
        "setor": _texto(linha["setor"]),
        "status_anterior": _texto(linha["status_anterior"]),
        "status_novo": _texto(linha["status_novo"]),
        "data_hora": texto_data_hora(linha["data_hora"]),
        "quem": _texto(linha["quem"]),
        "observacao": _texto(linha["observacao"]),
    }


def _dados_acesso(linha: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "chave": _texto(linha["chave"]),
        "papel": _texto(linha["papel"]) or fluxo.PAPEL_SETOR,
        "nome": _texto(linha["nome"]),
        "pin_hash": _texto(linha["pin_hash"]),
        "ativo": bool(linha["ativo"]),
        "criado_em": texto_data_hora(linha["criado_em"]),
    }


# ──────────────────────────────────────────────────────────────────────────────
# Backend
# ──────────────────────────────────────────────────────────────────────────────
class BancoStorage(ProducaoStorage):
    """OPs, setores, histórico e acessos em tabelas relacionais."""

    nome = "banco"

    def __init__(self, url: str, engine: Engine | None = None):
        self.url = str(url or "").strip()
        self.engine = engine or criar_engine(self.url)
        self.nome = "postgresql" if not e_sqlite(self.url) and self.url else "sqlite"
        garantir_schema(self.engine)

    # ── infraestrutura ──────────────────────────────────────────────────────
    def disponivel(self) -> tuple[bool, str | None]:
        from sqlalchemy import text

        try:
            with self.engine.connect() as conexao:
                conexao.execute(text("SELECT 1"))
            return True, None
        except Exception as erro:  # banco fora, senha errada, sem rede…
            logger.error("Banco de dados indisponível: %s", erro)
            return False, str(erro)

    def proximo_id(self, conexao=None) -> str:
        """Reserva o próximo ``OP-0001`` no contador do banco.

        O número vem do contador (``UPDATE … valor + 1 RETURNING``), sempre
        dentro de uma transação: dois pedidos simultâneos recebem números
        diferentes, sem depender de reprocessar colisão de chave primária.
        """

        if conexao is not None:
            return f"OP-{proximo_numero_op(conexao):04d}"
        with self.engine.begin() as propria:
            return f"OP-{proximo_numero_op(propria):04d}"

    # ── leitura ─────────────────────────────────────────────────────────────
    def listar_ops(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conexao:
            linhas = conexao.execute(
                select(t_ops).order_by(t_ops.c.criado_em.desc(), t_ops.c.id.desc())
            ).mappings().all()
        return [_dados_op(linha) for linha in linhas]

    def listar_setores(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conexao:
            linhas = conexao.execute(
                select(t_setores).order_by(t_setores.c.op_id, t_setores.c.id)
            ).mappings().all()
        return [_dados_setor(linha) for linha in linhas]

    def obter_op(self, op_id: str) -> dict[str, Any] | None:
        with self.engine.connect() as conexao:
            linha = conexao.execute(
                t_ops.select().where(t_ops.c.id == _texto(op_id))
            ).mappings().first()
        return _dados_op(linha) if linha else None

    def setores_da_op(self, op_id: str) -> list[dict[str, Any]]:
        with self.engine.connect() as conexao:
            linhas = conexao.execute(
                t_setores.select()
                .where(t_setores.c.op_id == _texto(op_id))
                .order_by(t_setores.c.id)
            ).mappings().all()
        return [_dados_setor(linha) for linha in linhas]

    def listar_historico(self, op_id: str | None = None) -> list[dict[str, Any]]:
        consulta = select(t_historico).order_by(
            t_historico.c.data_hora.desc(), t_historico.c.id.desc()
        )
        if op_id:
            consulta = consulta.where(t_historico.c.op_id == _texto(op_id))
        with self.engine.connect() as conexao:
            linhas = conexao.execute(consulta).mappings().all()
        return [_dados_historico(linha) for linha in linhas]

    def listar_acessos(self) -> list[dict[str, Any]]:
        with self.engine.connect() as conexao:
            linhas = conexao.execute(
                select(t_acessos).order_by(t_acessos.c.chave)
            ).mappings().all()
        return [_dados_acesso(linha) for linha in linhas]

    # ── escrita ─────────────────────────────────────────────────────────────
    def _inserir_setores(self, conexao, op_id: str, status: str = fluxo.NAO_INICIADO) -> int:
        """Cria as linhas de setor que faltam para a OP (idempotente)."""

        existentes = set(
            conexao.execute(
                select(t_setores.c.setor).where(t_setores.c.op_id == op_id)
            ).scalars()
        )
        faltantes = [setor for setor in fluxo.SETORES if setor.nome not in existentes]
        if faltantes:
            conexao.execute(
                insert(t_setores),
                [
                    {
                        "op_id": op_id,
                        "setor": setor.nome,
                        "status": status,
                        "observacao": "",
                        "atualizado_por": "",
                    }
                    for setor in faltantes
                ],
            )
        return len(faltantes)

    def criar_op(self, dados: Mapping[str, Any], criador: str) -> dict[str, Any]:
        # OP + as 13 linhas de setor na mesma transação: nunca existe OP pela
        # metade, sem as etapas do fluxo.
        with self.engine.begin() as conexao:
            novo_id = self.proximo_id(conexao)
            conexao.execute(
                insert(t_ops).values(
                    id=novo_id,
                    criado_em=agora(),
                    nome_item=_texto(dados.get("nome_item")),
                    codigo=_texto(dados.get("codigo")),
                    mtc=_texto(dados.get("mtc")),
                    quantidade=_int(dados.get("quantidade"), 0),
                    cliente=_texto(dados.get("cliente")),
                    prazo=para_data(dados.get("prazo")),
                    material=_texto(dados.get("material")),
                    observacao=_texto(dados.get("observacao")),
                    criado_por=_texto(criador),
                )
            )
            self._inserir_setores(conexao, novo_id)

        logger.info("[banco] OP %s criada por %s", novo_id, criador)
        return self.obter_op(novo_id) or {}

    def atualizar_op(self, op_id: str, dados: Mapping[str, Any]) -> bool:
        valores: dict[str, Any] = {}
        for campo in ("nome_item", "codigo", "mtc", "cliente", "material", "observacao"):
            if campo in dados:
                valores[campo] = _texto(dados.get(campo))
        if "quantidade" in dados:
            valores["quantidade"] = _int(dados.get("quantidade"), 0)
        if "prazo" in dados:
            valores["prazo"] = para_data(dados.get("prazo"))
        if not valores:
            return self.obter_op(op_id) is not None

        with self.engine.begin() as conexao:
            resultado = conexao.execute(
                update(t_ops).where(t_ops.c.id == _texto(op_id)).values(**valores)
            )
        return bool(resultado.rowcount)

    def excluir_op(self, op_id: str) -> bool:
        alvo = _texto(op_id)
        with self.engine.begin() as conexao:
            # Apaga os filhos antes — o CASCADE cobre, mas assim funciona igual
            # no SQLite sem depender do PRAGMA estar ligado.
            conexao.execute(delete(t_historico).where(t_historico.c.op_id == alvo))
            conexao.execute(delete(t_setores).where(t_setores.c.op_id == alvo))
            resultado = conexao.execute(delete(t_ops).where(t_ops.c.id == alvo))
        return bool(resultado.rowcount)

    def atualizar_status_setor(
        self,
        op_id: str,
        setor: str,
        status: str,
        quem: str,
        observacao: str = "",
    ) -> bool:
        status = fluxo.normalizar_status(status)
        alvo_setor = fluxo.por_nome(setor)
        if not alvo_setor:
            logger.warning("Setor desconhecido: %s", setor)
            return False

        alvo_op = _texto(op_id)
        momento = agora()

        with self.engine.begin() as conexao:
            op_existe = conexao.execute(
                select(t_ops.c.id).where(t_ops.c.id == alvo_op)
            ).first()
            if not op_existe:
                return False

            # OP antiga (migrada) sem o setor novo: cria a linha que falta.
            self._inserir_setores(conexao, alvo_op)

            atual = conexao.execute(
                select(t_setores).where(
                    t_setores.c.op_id == alvo_op, t_setores.c.setor == alvo_setor.nome
                )
            ).mappings().first()
            if not atual:
                return False

            anterior = fluxo.normalizar_status(atual["status"])
            iniciado = atual["iniciado_em"]
            concluido = atual["concluido_em"]
            if status == fluxo.EM_ANDAMENTO and not iniciado:
                iniciado = momento
            if status == fluxo.CONCLUIDO:
                iniciado = iniciado or momento
                concluido = momento
            if status in (fluxo.NAO_INICIADO, fluxo.NAO_SE_APLICA):
                iniciado = None
                concluido = None

            valores: dict[str, Any] = {
                "status": status,
                "iniciado_em": iniciado,
                "concluido_em": concluido,
                "atualizado_em": momento,
                "atualizado_por": _texto(quem),
            }
            if observacao:
                valores["observacao"] = _texto(observacao)
            conexao.execute(
                update(t_setores)
                .where(t_setores.c.id == atual["id"])
                .values(**valores)
            )

            if anterior != status:
                conexao.execute(
                    insert(t_historico).values(
                        op_id=alvo_op,
                        setor=alvo_setor.nome,
                        status_anterior=anterior,
                        status_novo=status,
                        data_hora=momento,
                        quem=_texto(quem),
                        observacao=_texto(observacao),
                    )
                )

            # Recalcula a conclusão da OP inteira dentro da mesma transação.
            statuses = conexao.execute(
                select(t_setores.c.setor, t_setores.c.status).where(
                    t_setores.c.op_id == alvo_op
                )
            ).all()
            resumo = {nome: valor for nome, valor in statuses}
            concluida = fluxo.status_da_op(resumo) == fluxo.OP_CONCLUIDA
            conexao.execute(
                update(t_ops)
                .where(t_ops.c.id == alvo_op)
                .values(concluida_em=momento if concluida else None)
            )

        return True

    def criar_linhas_setor(self, linhas: Iterable[Mapping[str, Any]]) -> int:
        criadas = 0
        with self.engine.begin() as conexao:
            existentes = {
                (_texto(op_id), _texto(setor))
                for op_id, setor in conexao.execute(
                    select(t_setores.c.op_id, t_setores.c.setor)
                ).all()
            }
            novas: list[dict[str, Any]] = []
            for linha in linhas:
                chave = (_texto(linha.get("op_id")), _texto(linha.get("setor")))
                if not all(chave) or chave in existentes:
                    continue
                existentes.add(chave)
                novas.append(
                    {
                        "op_id": chave[0],
                        "setor": chave[1],
                        "status": fluxo.normalizar_status(
                            _texto(linha.get("status")) or fluxo.NAO_INICIADO
                        ),
                        "observacao": "",
                        "atualizado_por": "",
                    }
                )
            if novas:
                conexao.execute(insert(t_setores), novas)
                criadas = len(novas)
        return criadas

    def salvar_acesso(
        self,
        chave: str,
        papel: str,
        nome: str,
        pin_hash: str,
        ativo: bool = True,
    ) -> bool:
        alvo = _texto(chave).casefold()
        momento = agora()
        with self.engine.begin() as conexao:
            resultado = conexao.execute(
                update(t_acessos)
                .where(t_acessos.c.chave == alvo)
                .values(
                    papel=papel, nome=nome, pin_hash=pin_hash, ativo=ativo,
                    atualizado_em=momento,
                )
            )
            if resultado.rowcount:
                return True
            try:
                conexao.execute(
                    insert(t_acessos).values(
                        chave=alvo,
                        papel=papel,
                        nome=nome,
                        pin_hash=pin_hash,
                        ativo=ativo,
                        criado_em=momento,
                    )
                )
            except IntegrityError:  # corrida: outra requisição inseriu antes
                conexao.execute(
                    update(t_acessos)
                    .where(t_acessos.c.chave == alvo)
                    .values(
                        papel=papel, nome=nome, pin_hash=pin_hash, ativo=ativo,
                        atualizado_em=momento,
                    )
                )
        return True

    # ── extras que só o banco permite ───────────────────────────────────────
    def resumo_por_setor(self, dias: int = 30) -> list[dict[str, Any]]:
        """Quanto cada setor concluiu nos últimos ``dias`` e o tempo médio.

        O tempo médio é a diferença entre ``concluido_em`` e ``iniciado_em`` da
        etapa — dado que a planilha tinha, mas ninguém conseguia agregar.
        """

        desde = agora()
        from datetime import timedelta

        desde = desde - timedelta(days=max(1, int(dias)))
        with self.engine.connect() as conexao:
            linhas = conexao.execute(
                select(
                    t_setores.c.setor,
                    func.count().label("concluidas"),
                    func.min(t_setores.c.concluido_em).label("primeira"),
                    func.max(t_setores.c.concluido_em).label("ultima"),
                )
                .where(
                    t_setores.c.status == fluxo.CONCLUIDO,
                    t_setores.c.concluido_em.is_not(None),
                    t_setores.c.concluido_em >= desde,
                )
                .group_by(t_setores.c.setor)
            ).mappings().all()

            tempos = conexao.execute(
                select(
                    t_setores.c.setor,
                    t_setores.c.iniciado_em,
                    t_setores.c.concluido_em,
                ).where(
                    t_setores.c.status == fluxo.CONCLUIDO,
                    t_setores.c.iniciado_em.is_not(None),
                    t_setores.c.concluido_em.is_not(None),
                    t_setores.c.concluido_em >= desde,
                )
            ).mappings().all()

        medias: dict[str, list[float]] = {}
        for linha in tempos:
            segundos = (linha["concluido_em"] - linha["iniciado_em"]).total_seconds()
            if segundos >= 0:
                medias.setdefault(linha["setor"], []).append(segundos)

        por_nome = {linha["setor"]: linha for linha in linhas}
        resumo: list[dict[str, Any]] = []
        for setor in fluxo.SETORES:
            linha = por_nome.get(setor.nome)
            valores = medias.get(setor.nome, [])
            media_horas = (sum(valores) / len(valores)) / 3600 if valores else None
            resumo.append(
                {
                    "setor": setor,
                    "concluidas": int(linha["concluidas"]) if linha else 0,
                    "media_horas": round(media_horas, 1) if media_horas is not None else None,
                    "ultima": texto_data_hora(linha["ultima"]) if linha and linha["ultima"] else "",
                }
            )
        return resumo

    def ops_concluidas(self, dias: int = 30) -> list[dict[str, Any]]:
        """OPs concluídas no período — base do indicador de prazo cumprido."""

        from datetime import timedelta

        dias = max(0, int(dias))
        if dias == 0:
            return []
        desde = agora() - timedelta(days=dias)
        with self.engine.connect() as conexao:
            linhas = conexao.execute(
                select(t_ops)
                .where(t_ops.c.concluida_em.is_not(None), t_ops.c.concluida_em >= desde)
                .order_by(t_ops.c.concluida_em.desc())
            ).mappings().all()
        return [_dados_op(linha) for linha in linhas]


__all__ = [
    "BancoStorage",
    "agora",
    "para_data",
    "para_datetime",
    "texto_data",
    "texto_data_hora",
]
