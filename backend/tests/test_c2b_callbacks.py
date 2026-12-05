import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, Mock, patch

from starlette.requests import Request

os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "unit-test-service-role-key")
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import main


def make_request(raw_body: bytes):
    sent = False

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.disconnect"}

    return Request({
        "type": "http", "http_version": "1.1", "method": "POST",
        "scheme": "https", "path": "/api/public/c2b/confirmation",
        "raw_path": b"/api/public/c2b/confirmation", "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "client": ("127.0.0.1", 12345), "server": ("testserver", 443),
    }, receive)


class C2BConfirmationContractTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_json_returns_retryable_result(self):
        with (
            patch.object(main, "supabase", object()),
            patch.object(main, "is_ip_allowed", return_value=True),
        ):
            result = await main.mpesa_c2b_confirmation(make_request(b"{bad json"))
        self.assertEqual(result["ResultCode"], 1)

    async def test_non_object_json_returns_retryable_result(self):
        with (
            patch.object(main, "supabase", object()),
            patch.object(main, "is_ip_allowed", return_value=True),
        ):
            result = await main.mpesa_c2b_confirmation(make_request(b'["not", "an object"]'))
        self.assertEqual(result["ResultCode"], 1)

    async def test_valid_object_is_forwarded_to_payment_handler(self):
        expected = {"ResultCode": 0, "ResultDesc": "Accepted"}
        handler = AsyncMock(return_value=expected)
        with (
            patch.object(main, "supabase", object()),
            patch.object(main, "is_ip_allowed", return_value=True),
            patch.object(main, "_record_paybill_payment", handler),
        ):
            result = await main.mpesa_c2b_confirmation(
                make_request(json.dumps({"TransID": "TEST123"}).encode())
            )
        self.assertEqual(result, expected)
        handler.assert_awaited_once_with({"TransID": "TEST123"})


class PaybillReconciliationTests(unittest.TestCase):
    def test_runs_both_database_reconciliation_routines(self):
        execute_ledger = Mock()
        execute_renewals = Mock()
        rpc = Mock(side_effect=[
            Mock(execute=execute_ledger),
            Mock(execute=execute_renewals),
        ])
        with patch.object(main, "supabase", Mock(rpc=rpc)):
            main._reconcile_paybill_credit("member-test")
        self.assertEqual(rpc.call_args_list, [
            unittest.mock.call("rebuild_member_payment_ledger", {"p_member": "member-test"}),
            unittest.mock.call("reconcile_renewal_payments", {}),
        ])
        execute_ledger.assert_called_once_with()
        execute_renewals.assert_called_once_with()

    def test_does_not_swallow_reconciliation_failure(self):
        rpc = Mock()
        rpc.return_value.execute.side_effect = RuntimeError("database failure")
        with patch.object(main, "supabase", Mock(rpc=rpc)):
            with self.assertRaisesRegex(RuntimeError, "database failure"):
                main._reconcile_paybill_credit("member-test")

    def test_missing_member_is_a_noop(self):
        with patch.object(main, "supabase", None):
            main._reconcile_paybill_credit("")


if __name__ == "__main__":
    unittest.main()
