"""Testes do app de produção com **banco de dados** (PostgreSQL / SQLite).

Os testes rodam em SQLite — o mesmo SQL que o PostgreSQL executa — sem exigir
servidor. Cobrem:

* o esquema (criação idempotente, banco começa vazio, unicidade por setor);
* a paridade de comportamento com os outros backends (OP, status, histórico,
  conclusão da OP, exclusão em cascata, PIN de acesso);
* as agregações que só o banco responde (tempo médio por etapa, concluídas);
* a migração da planilha para o banco (idempotente, sem inventar dado);
* as telas novas (relatórios e CSV) e o ``/healthz``.
"""

from __future__ import annotations

import os
import sys
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")
os.environ.setdefault("PRODUCAO_SECRET_KEY", "test-producao-secret")

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.exc import IntegrityError  # noqa: E402

from appmodules.producao_web import criar_para_testes  # noqa: E402
from appmodules.producao_web import setores as fluxo  # noqa: E402
from appmodules.producao_web.db import (  # noqa: E402
    criar_engine,
    descrever_schema,
    garantir_schema,
    normalizar_url,
    op_setores,
    ops,
    tipo_do_banco,
)
from appmodules.producao_web.storage import LocalStorage  # noqa: E402
from appmodules.producao_web.storage_db import (  # noqa: E402
    BancoStorage,
    para_data,
    para_datetime,
    texto_data,
    texto_data_hora,
)


#: Onde os testes rodam. Padrão: SQLite em memória (rápido, sem servidor).
#:
#: Para validar o SQL no PostgreSQL de verdade — é o banco de produção —, suba um
#: servidor e aponte a suíte para ele::
#:
#:     python scripts/dev_postgres.py start      # PostgreSQL local embarcado
#:     PRODUCAO_TESTE_DATABASE_URL="$(python scripts/dev_postgres.py url)" \
#:         python -m pytest tests/test_producao_db.py
#:
#: O banco indicado é **limpo** no início da suíte (tabelas recriadas).
URL_TESTE = os.getenv("PRODUCAO_TESTE_DATABASE_URL", "").strip()
EM_POSTGRES = bool(URL_TESTE) and not URL_TESTE.startswith("sqlite")


def banco(url: str | None = None) -> BancoStorage:
    """Banco de teste, já com o esquema criado."""

    return BancoStorage(url or URL_TESTE or "sqlite:///:memory:")


def _limpar_dados(storage: BancoStorage) -> None:
    """Esvazia as tabelas de domínio (no SQLite cada teste já nasce limpo)."""

    if not EM_POSTGRES:
        return
    from appmodules.producao_web.db import acessos, contadores, historico, op_setores, ops

    with storage.engine.begin() as conexao:
        for tabela in (historico, op_setores, ops, acessos):
            conexao.execute(tabela.delete())
        conexao.execute(contadores.update().values(valor=0))


def _preparar_banco_compartilhado() -> None:
    """No PostgreSQL o esquema é único para a suíte: recria as tabelas."""

    if not EM_POSTGRES:
        return
    from appmodules.producao_web.db import metadata

    engine = criar_engine(URL_TESTE)
    metadata.drop_all(engine)
    garantir_schema(engine)
    engine.dispose()


_preparar_banco_compartilhado()


class SchemaTests(unittest.TestCase):
    def test_banco_comeca_vazio(self):
        storage = banco()
        self.assertEqual(storage.listar_ops(), [])
        self.assertEqual(storage.listar_setores(), [])
        self.assertEqual(storage.listar_historico(), [])
        self.assertEqual(storage.listar_acessos(), [])

    def test_criacao_do_esquema_e_idempotente(self):
        engine = criar_engine("sqlite:///:memory:")
        garantir_schema(engine)
        garantir_schema(engine)  # segunda vez não pode explodir
        tabelas = {linha.split(":")[0] for linha in descrever_schema()}
        # meta/contadores são de controle interno, não de domínio
        self.assertTrue({"ops", "op_setores", "historico", "acessos"} <= tabelas)

    def test_disponivel_responde(self):
        disponivel, erro = banco().disponivel()
        self.assertTrue(disponivel)
        self.assertIsNone(erro)

    def test_url_de_hospedagem_e_normalizada(self):
        self.assertEqual(
            normalizar_url("postgres://u:s@host:5432/db"),
            "postgresql+psycopg://u:s@host:5432/db",
        )
        self.assertEqual(
            normalizar_url("postgresql://u:s@host/db"),
            "postgresql+psycopg://u:s@host/db",
        )
        self.assertEqual(normalizar_url("sqlite:///x.db"), "sqlite:///x.db")

    def test_tipo_do_banco(self):
        self.assertEqual(tipo_do_banco("postgresql://u@h/d"), "postgres")
        self.assertEqual(tipo_do_banco("sqlite:///x.db"), "sqlite")
        self.assertEqual(tipo_do_banco(""), "postgres")

    def test_nome_do_backend_aparece_no_healthz(self):
        app = criar_para_testes({"STORAGE": "banco", "DATABASE_URL": "sqlite:///:memory:"})
        resposta = app.test_client().get("/healthz")
        self.assertEqual(resposta.status_code, 200)
        dados = resposta.get_json()
        self.assertTrue(dados["ok"])
        self.assertEqual(dados["storage"], "sqlite")


class ConversaoTests(unittest.TestCase):
    def test_datas_convertem_entre_tela_e_banco(self):
        self.assertEqual(para_data("31/12/2026").isoformat(), "2026-12-31")
        self.assertIsNone(para_data("31/12"))
        self.assertIsNone(para_data(""))
        self.assertEqual(texto_data(para_data("05/03/2026")), "05/03/2026")
        self.assertEqual(
            texto_data_hora(para_datetime("05/03/2026 14:07:09")), "05/03/2026 14:07:09"
        )
        self.assertEqual(texto_data_hora(None), "")
        self.assertEqual(texto_data(None), "")


class BancoStorageTests(unittest.TestCase):
    def setUp(self):
        self.storage = banco()
        _limpar_dados(self.storage)

    def _criar(self, **extra):
        dados = {
            "nome_item": "Porta de alumínio",
            "codigo": "01-02-00003",
            "quantidade": "2",
            "cliente": "OS 101",
            "prazo": "31/12/2026",
            "material": "Inox 304",
            "observacao": "Conferir medida",
        }
        dados.update(extra)
        return self.storage.criar_op(dados, "Gestão")

    def test_criar_op_gera_linhas_para_todos_os_setores(self):
        op = self._criar()
        self.assertEqual(op["id"], "OP-0001")
        self.assertEqual(op["prazo"], "31/12/2026")
        registros = self.storage.setores_da_op(op["id"])
        self.assertEqual(len(registros), len(fluxo.SETORES))
        self.assertEqual({linha["setor"] for linha in registros}, set(fluxo.nomes()))
        self.assertTrue(all(linha["status"] == fluxo.NAO_INICIADO for linha in registros))

    def test_ids_sao_sequenciais(self):
        self.assertEqual(self._criar()["id"], "OP-0001")
        self.assertEqual(self._criar()["id"], "OP-0002")
        self.assertEqual(self._criar()["id"], "OP-0003")

    def test_prazo_invalido_e_aceito_como_vazio(self):
        op = self._criar(prazo="sem prazo")
        self.assertEqual(op["prazo"], "")

    def test_dois_processos_nao_repetem_o_id(self):
        """O banco é a fonte da sequência: criação simultânea não duplica ID.

        Usa arquivo (e não ``:memory:``) porque o SQLite em memória é uma única
        conexão compartilhada — concorrência de verdade precisa de um arquivo ou
        do PostgreSQL.
        """

        import tempfile

        pasta = Path(tempfile.mkdtemp(prefix="concorrencia-banco-"))
        storage = BancoStorage(f"sqlite:///{pasta / 'producao.db'}")
        erros: list[Exception] = []

        def criar():
            try:
                storage.criar_op({"nome_item": "Peça", "codigo": "1"}, "Teste")
            except Exception as erro:  # pragma: no cover - só se falhar
                erros.append(erro)

        threads = [threading.Thread(target=criar) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        self.assertEqual(erros, [])
        ids = [op["id"] for op in storage.listar_ops()]
        self.assertEqual(len(ids), 5)
        self.assertEqual(len(set(ids)), 5, "nenhum ID repetido")

    def test_banco_recusa_setor_repetido_na_mesma_op(self):
        op = self._criar()
        with self.storage.engine.begin() as conexao:
            with self.assertRaises(IntegrityError):
                conexao.execute(
                    op_setores.insert().values(
                        op_id=op["id"], setor="Corte", status=fluxo.NAO_INICIADO
                    )
                )

    def test_banco_recusa_setor_de_op_inexistente(self):
        with self.storage.engine.begin() as conexao:
            with self.assertRaises(IntegrityError):
                conexao.execute(
                    op_setores.insert().values(
                        op_id="OP-9999", setor="Corte", status=fluxo.NAO_INICIADO
                    )
                )

    def test_status_grava_data_hora_e_responsavel(self):
        op = self._criar()
        self.assertTrue(
            self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.EM_ANDAMENTO, "João")
        )
        registro = [
            linha for linha in self.storage.setores_da_op(op["id"]) if linha["setor"] == "Corte"
        ][0]
        self.assertEqual(registro["status"], fluxo.EM_ANDAMENTO)
        self.assertTrue(registro["iniciado_em"])
        self.assertEqual(registro["atualizado_por"], "João")

    def test_voltar_para_nao_iniciado_limpa_os_carimbos(self):
        op = self._criar()
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.CONCLUIDO, "João")
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.NAO_INICIADO, "João")
        registro = [
            linha for linha in self.storage.setores_da_op(op["id"]) if linha["setor"] == "Corte"
        ][0]
        self.assertEqual(registro["iniciado_em"], "")
        self.assertEqual(registro["concluido_em"], "")

    def test_historico_so_registra_mudanca_real(self):
        op = self._criar()
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.EM_ANDAMENTO, "João")
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.EM_ANDAMENTO, "Maria")
        historico = self.storage.listar_historico(op["id"])
        self.assertEqual(len(historico), 1)
        self.assertEqual(historico[0]["status_novo"], fluxo.EM_ANDAMENTO)

    def test_setor_desconhecido_e_recusado(self):
        op = self._criar()
        self.assertFalse(
            self.storage.atualizar_status_setor(op["id"], "Pintura", fluxo.CONCLUIDO, "João")
        )

    def test_op_inexistente_e_recusada(self):
        self.assertFalse(
            self.storage.atualizar_status_setor("OP-9999", "Corte", fluxo.CONCLUIDO, "João")
        )

    def test_concluir_todos_os_setores_marca_a_op(self):
        op = self._criar()
        for setor in fluxo.SETORES:
            self.storage.atualizar_status_setor(op["id"], setor.nome, fluxo.CONCLUIDO, "Gestão")
        atual = self.storage.obter_op(op["id"])
        self.assertTrue(atual["concluida_em"])
        fluida = self.storage.ops_com_fluxo()[0]
        self.assertEqual(fluida["status_geral"], fluxo.OP_CONCLUIDA)
        self.assertEqual(fluida["progresso"], 100)

    def test_nao_se_aplica_conta_como_resolvido(self):
        op = self._criar()
        for setor in fluxo.SETORES[:-1]:
            self.storage.atualizar_status_setor(op["id"], setor.nome, fluxo.CONCLUIDO, "Gestão")
        ultimo = fluxo.SETORES[-1]
        self.storage.atualizar_status_setor(
            op["id"], ultimo.nome, fluxo.NAO_SE_APLICA, "Gestão"
        )
        self.assertEqual(self.storage.ops_com_fluxo()[0]["status_geral"], fluxo.OP_CONCLUIDA)

    def test_editar_op_mantem_id_e_historico(self):
        op = self._criar()
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.CONCLUIDO, "João")
        self.assertTrue(
            self.storage.atualizar_op(op["id"], {"nome_item": "Porta nova", "quantidade": "7"})
        )
        atual = self.storage.obter_op(op["id"])
        self.assertEqual(atual["nome_item"], "Porta nova")
        self.assertEqual(atual["quantidade"], 7)
        self.assertEqual(len(self.storage.listar_historico(op["id"])), 1)

    def test_excluir_op_remove_setores_e_historico(self):
        op = self._criar()
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.CONCLUIDO, "João")
        self.assertTrue(self.storage.excluir_op(op["id"]))
        self.assertIsNone(self.storage.obter_op(op["id"]))
        self.assertEqual(self.storage.setores_da_op(op["id"]), [])
        self.assertEqual(self.storage.listar_historico(op["id"]), [])
        self.assertFalse(self.storage.excluir_op(op["id"]))

    def test_setores_faltantes_sao_criados_sem_duplicar(self):
        op = self._criar()
        with self.storage.engine.begin() as conexao:
            conexao.execute(
                op_setores.delete().where(
                    op_setores.c.op_id == op["id"], op_setores.c.setor.in_(["Vidros", "Portas"])
                )
            )
        self.assertEqual(len(self.storage.setores_faltantes()), 2)
        self.assertEqual(self.storage.garantir_setores()["linhas_criadas"], 2)
        self.assertEqual(len(self.storage.setores_faltantes()), 0)
        self.assertEqual(len(self.storage.setores_da_op(op["id"])), len(fluxo.SETORES))

    def test_pin_e_gravado_e_atualizado(self):
        self.assertTrue(self.storage.salvar_acesso("corte", "setor", "Corte", "hash-1", True))
        self.assertEqual(self.storage.obter_acesso("CORTE")["pin_hash"], "hash-1")
        self.assertTrue(self.storage.salvar_acesso("corte", "setor", "Corte", "hash-2", False))
        acessos = self.storage.listar_acessos()
        self.assertEqual(len(acessos), 1, "não pode duplicar o acesso")
        self.assertEqual(acessos[0]["pin_hash"], "hash-2")
        self.assertFalse(acessos[0]["ativo"])

    def test_agregacao_por_setor_calcula_tempo_medio(self):
        op = self._criar()
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.EM_ANDAMENTO, "João")
        self.storage.atualizar_status_setor(op["id"], "Corte", fluxo.CONCLUIDO, "João")
        resumo = self.storage.resumo_por_setor(30)
        corte = [linha for linha in resumo if linha["setor"].nome == "Corte"][0]
        self.assertEqual(corte["concluidas"], 1)
        self.assertIsNotNone(corte["media_horas"])
        self.assertGreaterEqual(corte["media_horas"], 0.0)
        vidros = [linha for linha in resumo if linha["setor"].nome == "Vidros"][0]
        self.assertEqual(vidros["concluidas"], 0)
        self.assertIsNone(vidros["media_horas"])

    def test_ops_concluidas_no_periodo(self):
        op = self._criar()
        self.assertEqual(self.storage.ops_concluidas(30), [])
        for setor in fluxo.SETORES:
            self.storage.atualizar_status_setor(op["id"], setor.nome, fluxo.CONCLUIDO, "Gestão")
        self.assertEqual(len(self.storage.ops_concluidas(30)), 1)
        self.assertEqual(self.storage.ops_concluidas(0), [], "nenhum dia = nada no período")

    def test_contagem_no_banco_confere_com_a_leitura(self):
        self._criar()
        self._criar()
        with self.storage.engine.connect() as conexao:
            total = conexao.execute(select(func.count()).select_from(ops)).scalar()
        self.assertEqual(int(total), len(self.storage.listar_ops()))


class TelasTests(unittest.TestCase):
    def setUp(self):
        self.app = criar_para_testes(
            {
                "STORAGE": "banco",
                "DATABASE_URL": URL_TESTE or "sqlite:///:memory:",
                "ADMIN_PIN": "1234",
                "WTF_CSRF_ENABLED": False,
            }
        )
        # No PostgreSQL o esquema é compartilhado: sem limpar, o acesso "gestao"
        # gravado por outro teste sobrescreveria o PIN do ambiente.
        _limpar_dados(self.app.config["producao_storage"])
        self.client = self.app.test_client()

    def _entrar_gestao(self):
        return self.client.post(
            "/login", data={"perfil": "gestao", "pin": "1234"}, follow_redirects=True
        )

    def _criar_op(self):
        return self.client.post(
            "/op/nova",
            data={
                "nome_item": "Porta de alumínio",
                "codigo": "010200003",
                "quantidade": "3",
                "prazo": "31/12/2026",
                "cliente": "OS 101",
            },
            follow_redirects=True,
        )

    def test_relatorios_exigem_login(self):
        resposta = self.client.get("/relatorios")
        self.assertEqual(resposta.status_code, 302)
        self.assertIn("/login", resposta.headers["Location"])

    def test_relatorios_mostram_indicadores(self):
        self._entrar_gestao()
        self._criar_op()
        self.client.post("/op/OP-0001/setor/corte", data={"status": "Concluído"})
        resposta = self.client.get("/relatorios")
        corpo = resposta.get_data(as_text=True)
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("Desempenho por setor", corpo)
        self.assertIn("Concluídas no período", corpo)
        self.assertIn("Corte", corpo)

    def test_periodo_invalido_cai_para_trinta_dias(self):
        self._entrar_gestao()
        resposta = self.client.get("/relatorios?dias=abc")
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("Últimos 30 dias", resposta.get_data(as_text=True))

    def test_csv_exporta_as_ops(self):
        self._entrar_gestao()
        self._criar_op()
        resposta = self.client.get("/relatorios/ops.csv")
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("text/csv", resposta.headers["Content-Type"])
        corpo = resposta.data.decode("utf-8-sig")
        self.assertIn("id;criado_em;nome_item", corpo)
        self.assertIn("OP-0001", corpo)

    def test_setor_nao_abre_relatorios_da_gestao(self):
        storage = self.app.config["producao_storage"]
        storage.salvar_acesso("gestao", "gestao", "Gestão", "hash", True)
        from werkzeug.security import generate_password_hash

        storage.salvar_acesso("corte", "setor", "Corte", generate_password_hash("4321"), True)
        client = self.app.test_client()
        client.post("/login", data={"perfil": "corte", "pin": "4321"}, follow_redirects=True)
        resposta = client.get("/relatorios", follow_redirects=False)
        self.assertEqual(resposta.status_code, 302)
        self.assertIn("/painel", resposta.headers["Location"])


class RelatorioSemBancoTests(unittest.TestCase):
    """No modo local a tela abre, mas avisa que não agrega — em vez de quebrar."""

    def test_modo_local_avisa_que_relatorio_precisa_de_banco(self):
        app = criar_para_testes({"STORAGE": "local", "ADMIN_PIN": "1234", "WTF_CSRF_ENABLED": False})
        client = app.test_client()
        client.post("/login", data={"perfil": "gestao", "pin": "1234"}, follow_redirects=True)
        resposta = client.get("/relatorios")
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("só com banco de dados", resposta.get_data(as_text=True))

    def test_periodo_livre_dentro_do_limite(self):
        app = criar_para_testes(
            {
                "STORAGE": "banco",
                "DATABASE_URL": URL_TESTE or "sqlite:///:memory:",
                "ADMIN_PIN": "1234",
                "WTF_CSRF_ENABLED": False,
            }
        )
        _limpar_dados(app.config["producao_storage"])
        client = app.test_client()
        client.post("/login", data={"perfil": "gestao", "pin": "1234"}, follow_redirects=True)
        resposta = client.get("/relatorios?dias=180")
        self.assertEqual(resposta.status_code, 200)
        self.assertIn("Últimos 180 dias", resposta.get_data(as_text=True))
        # fora do limite volta para o padrão
        resposta = client.get("/relatorios?dias=9999")
        self.assertIn("Últimos 30 dias", resposta.get_data(as_text=True))


class MigracaoTests(unittest.TestCase):
    """Planilha → banco: copia o que existe, não inventa nada, roda duas vezes."""

    def setUp(self):
        import tempfile

        self.pasta = Path(tempfile.mkdtemp(prefix="migracao-banco-"))
        self.origem = LocalStorage(self.pasta / "planilha.json")
        self.destino = BancoStorage(f"sqlite:///{self.pasta / 'producao.db'}")

    def _popular_origem(self):
        op = self.origem.criar_op(
            {
                "nome_item": "Porta de alumínio",
                "codigo": "01-02-00003",
                "quantidade": "2",
                "cliente": "OS 101",
                "prazo": "31/12/2026",
            },
            "Paulo",
        )
        self.origem.atualizar_status_setor(op["id"], "Corte", fluxo.CONCLUIDO, "João")
        self.origem.salvar_acesso("corte", "setor", "Corte", "hash-corte", True)
        return op

    def test_migra_ops_setores_historico_e_acessos(self):
        from scripts.init_db_producao import migrar

        op = self._popular_origem()
        totais = migrar(self.destino.engine, self.origem)
        self.assertEqual(totais["ops"], 1)
        self.assertEqual(totais["op_setores"], len(fluxo.SETORES))
        self.assertEqual(totais["historico"], 1)
        self.assertEqual(totais["acessos"], 1)

        migrada = self.destino.obter_op(op["id"])
        self.assertEqual(migrada["nome_item"], "Porta de alumínio")
        self.assertEqual(migrada["prazo"], "31/12/2026")
        registros = self.destino.setores_da_op(op["id"])
        corte = [linha for linha in registros if linha["setor"] == "Corte"][0]
        self.assertEqual(corte["status"], fluxo.CONCLUIDO)
        self.assertTrue(corte["concluido_em"])
        self.assertEqual(self.destino.obter_acesso("corte")["pin_hash"], "hash-corte")

    def test_migracao_e_idempotente(self):
        from scripts.init_db_producao import migrar

        self._popular_origem()
        migrar(self.destino.engine, self.origem)
        segunda = migrar(self.destino.engine, self.origem)
        self.assertEqual(segunda, {"ops": 0, "op_setores": 0, "historico": 0, "acessos": 0})
        self.assertEqual(len(self.destino.listar_ops()), 1)
        self.assertEqual(len(self.destino.listar_setores()), len(fluxo.SETORES))
        self.assertEqual(len(self.destino.listar_historico()), 1)
        self.assertEqual(len(self.destino.listar_acessos()), 1)

    def test_dry_run_nao_grava(self):
        from scripts.init_db_producao import migrar

        self._popular_origem()
        totais = migrar(self.destino.engine, self.origem, dry_run=True)
        self.assertEqual(totais["ops"], 1)  # conta o que faria
        self.assertEqual(self.destino.listar_ops(), [])  # mas não gravou

    def test_planilha_vazia_nao_cria_dado(self):
        from scripts.init_db_producao import migrar

        totais = migrar(self.destino.engine, self.origem)
        self.assertEqual(totais, {"ops": 0, "op_setores": 0, "historico": 0, "acessos": 0})
        self.assertEqual(self.destino.listar_ops(), [])


class ConfiguracaoTests(unittest.TestCase):
    def test_sem_url_o_erro_diz_o_que_falta(self):
        """Banco sem URL não pode falhar com erro de driver sem explicação."""

        with self.assertRaises(ValueError) as contexto:
            criar_para_testes({"STORAGE": "banco", "DATABASE_URL": ""})
        self.assertIn("PRODUCAO_DATABASE_URL", str(contexto.exception))

    def test_banco_em_memoria_atende_o_modo_banco(self):
        app = criar_para_testes({"STORAGE": "banco", "DATABASE_URL": "sqlite:///:memory:"})
        self.assertEqual(app.config["producao_storage"].nome, "sqlite")

    def test_modo_local_continua_funcionando(self):
        app = criar_para_testes({"STORAGE": "local"})
        self.assertEqual(app.config["producao_storage"].nome, "local")


if __name__ == "__main__":
    unittest.main()
