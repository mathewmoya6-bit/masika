"""Pure validation helpers for M-Pesa payment callback safety."""
from decimal import Decimal, InvalidOperation


def validate_stk_callback_success(payment, receipt, callback_amount):
    """Require a provider receipt and exact amount match before crediting an STK payment."""
    receipt_value = str(receipt or "").strip()
    if not receipt_value:
        return False, "missing M-Pesa receipt number"
    if callback_amount is None:
        return False, "missing callback amount"
    try:
        actual = Decimal(str(callback_amount))
        expected_value = payment.get("expected_amount")
        if expected_value is None:
            expected_value = payment.get("amount")
        expected = Decimal(str(expected_value))
    except (InvalidOperation, TypeError, ValueError):
        return False, "invalid payment amount"
    if not actual.is_finite() or not expected.is_finite() or actual <= 0 or expected <= 0:
        return False, "payment amount must be positive and finite"
    if actual != expected:
        return False, "callback amount does not match stored payment amount"
    return True, "verified"
