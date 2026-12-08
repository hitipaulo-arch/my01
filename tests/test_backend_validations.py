"""Testes dos validadores compartilhados de backend.

A validação vive em ``appmodules.utils.validators`` (fonte única). Antes deste
teste, os casos cobriam cópias locais de ``app.py`` que divergiram da versão
realmente usada pelas rotas.
"""

import os
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("SECRET_KEY", "test-secret")

from appmodules.utils.validators import (  # noqa: E402
    parse_int_field,
    validate_item_form_data,
    validate_user_payload,
)


class ItemValidationTests(unittest.TestCase):
    def test_accumulates_every_error_in_one_message(self):
        ok, message = validate_item_form_data(
            nome_item="A",
            codigo_item="",
            quantidade_raw=2_000_000,
            observacao="x" * 600,
        )

        self.assertFalse(ok)
        self.assertIn("Nome do item", message)
        self.assertIn("Código do item", message)
        self.assertIn("Quantidade", message)
        self.assertIn("Observação", message)

    def test_accepts_valid_item(self):
        ok, message = validate_item_form_data("Porta", "11-22-333", 10, "")

        self.assertTrue(ok, message)
        self.assertEqual(message, "")

    def test_negative_quantity_is_rejected(self):
        ok, message = validate_item_form_data("Porta", "11-22-333", -1, "")

        self.assertFalse(ok)
        self.assertIn("negativa", message)


class UserValidationTests(unittest.TestCase):
    def test_rejects_short_credentials(self):
        ok, message = validate_user_payload("ab", "123", "admin")

        self.assertFalse(ok)
        self.assertIn("Username", message)
        self.assertIn("Senha", message)

    def test_rejects_unknown_role(self):
        ok, message = validate_user_payload("fulano", "senha-bem-longa-123", "root")

        self.assertFalse(ok)
        self.assertIn("Role inválida", message)

    def test_accepts_valid_user(self):
        ok, message = validate_user_payload("fulano", "senha-bem-longa-123", "operador")

        self.assertTrue(ok, message)


class ParseIntFieldTests(unittest.TestCase):
    def test_reads_brazilian_number_formats(self):
        self.assertEqual(parse_int_field("1.234"), 1234)
        self.assertEqual(parse_int_field("1,5"), 1)
        self.assertEqual(parse_int_field("", default=7), 7)
        self.assertEqual(parse_int_field("abc", default=3), 3)


if __name__ == "__main__":
    unittest.main()
