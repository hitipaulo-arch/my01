"""Testes do SheetsService que não precisam do Google: só a montagem da linha.

O caso principal é uma regressão real: o formulário de produção montava 12
campos numa aba de 13 colunas, então ``Criado por`` ficava vazio e a filtragem
"cada usuário vê o que cadastrou" nunca funcionava.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")

from appmodules.services.sheets_service import SheetsService  # noqa: E402


def _servico() -> SheetsService:
    """SheetsService sem conexão (não abre planilha nenhuma)."""

    return SheetsService.__new__(SheetsService)


class AlinhamentoLinhaProducaoTests(unittest.TestCase):
    def test_linha_de_12_campos_ganha_a_coluna_criado_por(self):
        servico = _servico()
        linha_form = [
            "1700000000000",
            "01/01/2026 10:00:00",
            "Porta",
            "12-34-567",
            "42",
            "10",
            "20",
            "Em andamento",
            "",
            "",
            "",
            "produção",
        ]

        linha = servico._align_producao_row(linha_form)

        self.assertEqual(len(linha), len(SheetsService.PRODUCAO_HEADERS))
        indice_criador = SheetsService.PRODUCAO_HEADERS.index("Criado por")
        self.assertEqual(linha[indice_criador], "")
        # Os valores existentes mantêm a posição (nada é deslocado).
        self.assertEqual(linha[: len(linha_form)], linha_form)

    def test_linha_completa_nao_muda(self):
        servico = _servico()
        linha = ["x"] * len(SheetsService.PRODUCAO_HEADERS)

        self.assertEqual(servico._align_producao_row(linha), linha)

    def test_linha_maior_que_o_cabecalho_e_preservada(self):
        servico = _servico()
        linha = ["x"] * (len(SheetsService.PRODUCAO_HEADERS) + 2)

        self.assertEqual(servico._align_producao_row(linha), linha)

    def test_none_vira_string_vazia(self):
        servico = _servico()
        linha = servico._align_producao_row(["1", None, "Item"])

        self.assertEqual(linha[1], "")
        self.assertEqual(len(linha), len(SheetsService.PRODUCAO_HEADERS))


if __name__ == "__main__":
    unittest.main()
