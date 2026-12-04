import os
import sys
import unittest
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone, timedelta
from starlette.requests import Request

os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "unit-test-service-role-key")
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import main


class FakeResult:
    def __init__(self, data):
        self.data = data


class FakeQuery:
    def __init__(self, db):
        self.db = db
        self.mode = "select"
        self.payload = None
        self.filters = []
        self.max_rows = None
        self.returning = False
        self.negate_next = False

    @property
    def not_(self):
        self.negate_next = True
        return self

    def select(self, *_args, **_kwargs):
        self.returning = True
        return self

    def update(self, payload):
        self.mode = "update"
        self.payload = payload
        return self

    def eq(self, key, value):
        self.filters.append(lambda row, k=key, v=value: row.get(k) == v)
        return self

    def is_(self, key, value):
        if value == "null":
            if self.negate_next:
                self.filters.append(lambda row, k=key: row.get(k) is not None)
            else:
                self.filters.append(lambda row, k=key: row.get(k) is None)
        self.negate_next = False
        return self

    def lte(self, key, value):
        self.filters.append(lambda row, k=key, v=value: str(row.get(k) or "") <= str(v))
        return self

    def limit(self, count):
        self.max_rows = count
        return self

    def execute(self):
        rows = [r for r in self.db.payments if all(f(r) for f in self.filters)]
        if self.max_rows is not None:
            rows = rows[:self.max_rows]
        if self.mode == "update":
            for row in rows:
                row.update(self.payload)
            return FakeResult([{"id": r["id"]} for r in rows] if self.returning else [])
        return FakeResult([dict(r) for r in rows])


class FakeDB:
    def __init__(self, payments):
        self.payments = payments

    def table(self, _name):
        return FakeQuery(self)


def make_request(payload=None, headers=None):
    import json
    body = json.dumps(payload or {}).encode()
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    raw_headers = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    return Request({
        "type": "http", "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": "/api/public/payment/callback",
        "raw_path": b"/api/public/payment/callback", "query_string": b"",
        "headers": raw_headers, "client": ("127.0.0.1", 12345),
        "server": ("testserver", 443),
    }, receive)


def pending_payment(**overrides):
    row = {
        "id": "payment-1", "checkout_request_id": "ws_CO_123",
        "payment_status": "PENDING", "status": "pending",
        "amount": 300, "expected_amount": None, "member_id": None,
        "payment_type": "monthly", "created_at": "2026-01-01T00:00:00+00:00",
        "counts_toward_membership": False, "mpesa_receipt_number": None,
    }
    row.update(overrides)
    return row


def success_callback(amount=300, receipt="RCP123"):
    return {"Body": {"stkCallback": {
        "CheckoutRequestID": "ws_CO_123", "ResultCode": 0,
        "ResultDesc": "The service request is processed successfully.",
        "CallbackMetadata": {"Item": [
            {"Name": "Amount", "Value": amount},
            {"Name": "MpesaReceiptNumber", "Value": receipt},
        ]},
    }}}


class CallbackIpAllowlistTests(unittest.TestCase):
    def test_production_callbacks_remain_available_while_official_allowlist_is_deferred(self):
        with patch.object(main, "MPESA_CALLBACK_IP_WHITELIST", []), patch.object(main, "MPESA_ENVIRONMENT", "production"):
            self.assertTrue(main.is_ip_allowed("196.201.214.200"))

    def test_nonproduction_callbacks_remain_available_without_allowlist(self):
        with patch.object(main, "MPESA_CALLBACK_IP_WHITELIST", []), patch.object(main, "MPESA_ENVIRONMENT", "sandbox"):
            self.assertTrue(main.is_ip_allowed("127.0.0.1"))


class PaymentCallbackTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.payment = pending_payment()
        self.db = FakeDB([self.payment])
        self.patcher_db = patch.object(main, "supabase", self.db)
        self.patcher_ip = patch.object(main, "is_ip_allowed", return_value=True)
        self.patcher_activation = patch.object(main, "activate_registration", new_callable=AsyncMock)
        self.patcher_validation = patch.object(main, "calculate_member_payment_validation")
        self.patcher_db.start()
        self.patcher_ip.start()
        self.activation = self.patcher_activation.start()
        self.patcher_validation.start()

    async def asyncTearDown(self):
        patch.stopall()

    async def test_success_callback_sets_verified_fields_without_changing_amount(self):
        response = await main.payment_callback(make_request(success_callback()))
        self.assertEqual(response["ResultCode"], 0)
        self.assertEqual(self.payment["payment_status"], "SUCCESSFUL")
        self.assertEqual(self.payment["status"], "completed")
        self.assertEqual(self.payment["amount"], 300)
        self.assertEqual(self.payment["mpesa_receipt_number"], "RCP123")
        self.assertTrue(self.payment["counts_toward_membership"])
        self.assertIsNotNone(self.payment["verified_at"])
        self.activation.assert_awaited_once()

    async def test_success_without_receipt_does_not_credit_payment(self):
        await main.payment_callback(make_request(success_callback(receipt="")))
        self.assertEqual(self.payment["payment_status"], "PENDING")
        self.assertIsNone(self.payment["mpesa_receipt_number"])
        self.assertFalse(self.payment["counts_toward_membership"])
        self.activation.assert_not_awaited()

    async def test_amount_mismatch_does_not_credit_or_overwrite(self):
        await main.payment_callback(make_request(success_callback(amount=301)))
        self.assertEqual(self.payment["payment_status"], "PENDING")
        self.assertEqual(self.payment["amount"], 300)
        self.assertIsNone(self.payment["mpesa_receipt_number"])

    async def test_failed_callback_marks_payment_failed_and_not_credit_eligible(self):
        payload = {"Body": {"stkCallback": {
            "CheckoutRequestID": "ws_CO_123", "ResultCode": 1032,
            "ResultDesc": "Request cancelled by user",
        }}}
        await main.payment_callback(make_request(payload))
        self.assertEqual(self.payment["payment_status"], "FAILED")
        self.assertEqual(self.payment["status"], "failed")
        self.assertFalse(self.payment["counts_toward_membership"])

    async def test_duplicate_callback_does_not_reprocess_terminal_payment(self):
        self.payment.update(payment_status="SUCCESSFUL", status="completed",
                            mpesa_receipt_number="RCP123", counts_toward_membership=True)
        response = await main.payment_callback(make_request(success_callback()))
        self.assertEqual(response["ResultDesc"], "Already processed")
        self.activation.assert_not_awaited()


class ReconciliationTests(unittest.IsolatedAsyncioTestCase):
    async def test_success_failure_and_pending_cases(self):
        rows = [
            pending_payment(id="success", checkout_request_id="co-success"),
            pending_payment(id="failure", checkout_request_id="co-failure"),
            pending_payment(id="pending", checkout_request_id="co-pending"),
        ]
        db = FakeDB(rows)
        query_result = {
            "co-success": {"success": True, "receipt": "RCP-SUCCESS"},
            "co-failure": {"success": False, "failed": True, "reason": "Cancelled"},
            "co-pending": {"success": False, "pending": True},
        }

        async def status_query(checkout_id):
            return query_result[checkout_id]

        with patch.object(main, "supabase", db), \
             patch.object(main, "RECONCILE_SECRET", "test-reconcile-secret"), \
             patch.object(main, "query_mpesa_transaction_status", new=AsyncMock(side_effect=status_query)), \
             patch.object(main, "activate_registration", new=AsyncMock()):
            request = make_request(headers={"X-Reconcile-Key": "test-reconcile-secret"})
            result = await main.reconcile_pending_payments(request, older_than_minutes=1, limit=10)

        self.assertEqual(result["checked"], 3)
        self.assertEqual(rows[0]["payment_status"], "SUCCESSFUL")
        self.assertEqual(rows[0]["mpesa_receipt_number"], "RCP-SUCCESS")
        self.assertTrue(rows[0]["counts_toward_membership"])
        self.assertEqual(rows[1]["payment_status"], "FAILED")
        self.assertFalse(rows[1]["counts_toward_membership"])
        self.assertEqual(rows[2]["payment_status"], "PENDING")
        self.assertEqual(len(result["still_pending"]), 1)


class MemberAccountNormalizationTests(unittest.TestCase):
    def test_preserves_zero_padded_member_numbers(self):
        self.assertEqual(main._normalise_member_account("MSK000001"), "MSK000001")
        self.assertEqual(main._normalise_member_account("msk-000001"), "MSK000001")

    def test_removes_formatting_without_changing_numeric_suffix(self):
        self.assertEqual(main._normalise_member_account(" msk 082249 "), "MSK082249")
        self.assertEqual(main._normalise_member_account("MSK82249"), "MSK82249")


if __name__ == "__main__":
    unittest.main()
