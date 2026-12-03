import os
import sys
import unittest
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
from payment_safety import validate_stk_callback_success


class StkCallbackValidationTests(unittest.TestCase):
    def setUp(self):
        self.payment = {"amount": 300, "expected_amount": None}

    def test_accepts_matching_amount_and_receipt(self):
        self.assertEqual(
            validate_stk_callback_success(self.payment, "ABC123XYZ", 300),
            (True, "verified"),
        )

    def test_rejects_missing_receipt(self):
        valid, reason = validate_stk_callback_success(self.payment, "", 300)
        self.assertFalse(valid)
        self.assertIn("receipt", reason)

    def test_rejects_missing_amount(self):
        valid, reason = validate_stk_callback_success(self.payment, "ABC123XYZ", None)
        self.assertFalse(valid)
        self.assertIn("amount", reason)

    def test_rejects_amount_mismatch(self):
        valid, reason = validate_stk_callback_success(self.payment, "ABC123XYZ", 301)
        self.assertFalse(valid)
        self.assertIn("does not match", reason)

    def test_expected_amount_takes_precedence(self):
        payment = {"amount": 300, "expected_amount": 500}
        self.assertEqual(
            validate_stk_callback_success(payment, "ABC123XYZ", 500),
            (True, "verified"),
        )
        self.assertFalse(validate_stk_callback_success(payment, "ABC123XYZ", 300)[0])

    def test_rejects_non_positive_and_non_finite_amounts(self):
        for amount in (0, -1, "NaN", "Infinity"):
            with self.subTest(amount=amount):
                self.assertFalse(
                    validate_stk_callback_success(self.payment, "ABC123XYZ", amount)[0]
                )


if __name__ == "__main__":
    unittest.main()
