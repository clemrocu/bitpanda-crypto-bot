"""Tests des helpers live (purs : aucune clé, aucun réseau requis).

Exécution : python -m unittest discover -s tests -v  (depuis la racine du repo)
"""
import unittest

from worker.live import (
    DEFAULT_CAPITAL_EUR,
    available_balance,
    floor_quantity,
    order_journal,
    parse_capital,
    quantity_precision,
)


class TestParseCapital(unittest.TestCase):
    def test_default_when_absent(self):
        self.assertEqual(parse_capital(None), DEFAULT_CAPITAL_EUR)
        self.assertEqual(parse_capital(""), DEFAULT_CAPITAL_EUR)
        self.assertEqual(parse_capital("   "), DEFAULT_CAPITAL_EUR)

    def test_valid_values(self):
        self.assertEqual(parse_capital("100"), 100.0)
        self.assertEqual(parse_capital("250.5"), 250.5)

    def test_invalid_raises(self):
        for bad in ("0", "-5", "abc", "1e12", "nan"):
            with self.assertRaises(ValueError):
                parse_capital(bad)


class TestAvailableBalance(unittest.TestCase):
    def test_documented_shape(self):
        payload = [{"symbol": "BTC", "available": "1.57593193", "locked": "0.1"}]
        self.assertAlmostEqual(available_balance(payload, "BTC"), 1.57593193)

    def test_missing_symbol_is_zero(self):
        self.assertEqual(available_balance([], "EUR"), 0.0)
        self.assertEqual(available_balance([{"symbol": "BTC", "available": "1"}], "EUR"), 0.0)

    def test_dict_wrapper(self):
        payload = {"balances": [{"symbol": "EUR", "available": 120.0, "locked": "0"}]}
        self.assertEqual(available_balance(payload, "EUR"), 120.0)

    def test_unreadable_value_is_zero(self):
        payload = [{"symbol": "BTC", "available": "n/a"}]
        self.assertEqual(available_balance(payload, "BTC"), 0.0)


class TestFloorQuantity(unittest.TestCase):
    def test_floors_never_rounds_up(self):
        self.assertAlmostEqual(floor_quantity(0.123456789, 8), 0.12345678)

    def test_precision_two(self):
        self.assertAlmostEqual(floor_quantity(1.999, 2), 1.99)

    def test_zero_stays_zero(self):
        self.assertEqual(floor_quantity(0.0, 8), 0.0)

    def test_default_precision(self):
        self.assertAlmostEqual(floor_quantity(0.000000009), 0.0)

    def test_exact_satoshi_not_eaten_by_float_noise(self):
        # 1.57593193 BTC arrondi au-dessous à 8 décimales ne doit pas être amputé
        self.assertAlmostEqual(floor_quantity(1.57593193, 8), 1.57593193)


class TestQuantityPrecision(unittest.TestCase):
    def test_precision_field(self):
        self.assertEqual(quantity_precision({"quantityPrecision": 8}), 8)

    def test_increment_field(self):
        self.assertEqual(quantity_precision({"quantityIncrement": "0.00000001"}), 8)

    def test_defaults(self):
        self.assertEqual(quantity_precision(None), 8)
        self.assertEqual(quantity_precision({}), 8)
        self.assertEqual(quantity_precision({"tickSize": "0.01"}), 8)


class TestOrderJournal(unittest.TestCase):
    def test_normalizes_documented_fields(self):
        order = {"id": "ord-123", "status": "FILLED", "side": "Buy", "type": "Market",
                 "amount": 100, "averagePrice": "43901.2",
                 "filledQuantity": "0.00227771", "fee": "0.25"}
        j = order_journal(order)
        self.assertEqual(j["order_id"], "ord-123")
        self.assertEqual(j["status"], "FILLED")
        self.assertEqual(j["avg_price"], "43901.2")
        self.assertEqual(j["raw"], order)

    def test_missing_fields_are_none(self):
        j = order_journal({})
        self.assertIsNone(j["order_id"])
        self.assertIsNone(j["fee"])

    def test_non_dict(self):
        self.assertEqual(order_journal(["x"]), {"raw": ["x"]})


if __name__ == "__main__":
    unittest.main()
