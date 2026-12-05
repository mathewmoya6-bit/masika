import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "unit-test-service-role-key")
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import main


class FakeMpesaResponse:
    status_code = 200

    @staticmethod
    def json():
        return {
            "ResponseCode": "0",
            "CheckoutRequestID": "ws_CO_TEST",
            "MerchantRequestID": "mr_TEST",
        }


class StkAccountReferenceTests(unittest.IsolatedAsyncioTestCase):
    async def test_member_number_is_sent_as_paybill_account_reference(self):
        request = AsyncMock(return_value=FakeMpesaResponse())
        with (
            patch.object(main, "mpesa_http_client", object()),
            patch.object(main, "get_mpesa_access_token", new=AsyncMock(return_value="test-token")),
            patch.object(main, "_mpesa_request_with_retry", new=request),
            patch.object(main, "MPESA_SHORTCODE", "123456"),
            patch.object(main, "MPESA_PASSKEY", "test-passkey"),
            patch.object(main, "MPESA_CALLBACK_URL", "https://example.test/callback"),
            patch.object(main, "MPESA_STK_PUSH_URL", "https://example.test/stk"),
        ):
            result = await main.initiate_mpesa_stk_push(
                "254703738707", 1, "TXN-20261205-ABC12345",
                "Masika Payment", account_reference="MSK000001",
            )

        self.assertTrue(result["success"])
        payload = request.await_args.kwargs["json"]
        self.assertEqual(payload["AccountReference"], "MSK000001")
        self.assertNotEqual(payload["AccountReference"], "TXN-20261205")


if __name__ == "__main__":
    unittest.main()
