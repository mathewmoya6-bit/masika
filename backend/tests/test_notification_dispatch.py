import os
import sys
import unittest
import asyncio
from unittest.mock import AsyncMock, patch
from datetime import datetime, timezone, timedelta

os.environ.setdefault("SUPABASE_SERVICE_ROLE_KEY", "unit-test-service-role-key")
os.environ.setdefault("SECRET_KEY", "unit-test-secret-key")
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

import main


class Result:
    def __init__(self, data):
        self.data = data


class Query:
    def __init__(self, db, table):
        self.db = db
        self.table_name = table
        self.filters = []
        self.payload = None
        self.returning = False
        self.limit_count = None

    def select(self, *_args, **_kwargs):
        self.returning = True
        return self

    def update(self, payload):
        self.payload = payload
        return self

    def eq(self, key, value):
        predicate = lambda row, k=key, v=value: row.get(k) == v
        predicate._filter_key = key
        self.filters.append(predicate)
        return self

    def gte(self, key, value):
        self.filters.append(lambda row, k=key, v=value: str(row.get(k) or "") >= str(v))
        return self

    def limit(self, count):
        self.limit_count = count
        return self

    def execute(self):
        rows = [row for row in self.db.tables[self.table_name] if all(test(row) for test in self.filters)]
        if (self.table_name == "notifications" and self.payload is None
                and self.db.stale_pending_snapshot
                and any(getattr(test, "_filter_key", None) == "status" for test in self.filters)):
            rows = [dict(row) for row in self.db.initial_notifications if row.get("status") == "PENDING"]
        if self.limit_count is not None:
            rows = rows[:self.limit_count]
        if self.payload is not None:
            for row in rows:
                row.update(self.payload)
            return Result([{"id": row["id"]} for row in rows] if self.returning else [])
        return Result([dict(row) for row in rows])


class DB:
    def __init__(self, notifications, members):
        self.tables = {"notifications": notifications, "members": members}
        self.initial_notifications = [dict(row) for row in notifications]
        self.stale_pending_snapshot = False

    def table(self, name):
        return Query(self, name)

    def rpc(self, name, params):
        if name != "claim_pending_notification":
            raise AssertionError(f"Unexpected RPC: {name}")
        notification_id = params["p_notification_id"]

        class RpcQuery:
            def execute(_self):
                for row in self.tables["notifications"]:
                    if (row.get("id") == notification_id
                            and row.get("channel") == "SMS"
                            and row.get("status") == "PENDING"):
                        row.update({
                            "status": "PROCESSING",
                            "updated_at": datetime.now(timezone.utc).isoformat(),
                            "failure_reason": "Dispatch claimed; provider outcome pending.",
                        })
                        return Result(True)
                return Result(False)

        return RpcQuery()


def pending_notification(**overrides):
    row = {
        "id": "notification-1",
        "member_id": "member-1",
        "message": "Masika test notice",
        "notification_type": "TEST",
        "channel": "SMS",
        "status": "PENDING",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "updated_at": None,
        "failure_reason": None,
        "sent_at": None,
    }
    row.update(overrides)
    return row


class NotificationDispatchTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.notification = pending_notification()
        self.db = DB(
            [self.notification],
            [{"id": "member-1", "member_number": "MSK000001", "first_name": "Test", "last_name": "Member", "phone": "254700000001"}],
        )
        self.db_patch = patch.object(main, "supabase", self.db)
        self.key_patch = patch.object(main, "NOTIFICATION_PROCESS_KEY", "unit-test-key")
        self.db_patch.start()
        self.key_patch.start()

    async def asyncTearDown(self):
        patch.stopall()

    async def test_only_one_dispatch_occurs_for_a_pending_notification(self):
        sender = AsyncMock(return_value=(True, "sent"))
        with patch.object(main, "_send_sms", sender):
            first = await main.process_pending_notifications("unit-test-key")
            second = await main.process_pending_notifications("unit-test-key")

        self.assertEqual(first["claimed"], 1)
        self.assertEqual(first["sent"], 1)
        self.assertEqual(second["selected"], 0)
        self.assertEqual(sender.await_count, 1)
        self.assertEqual(self.notification["status"], "SENT")

    async def test_overlapping_workers_only_one_wins_atomic_claim(self):
        self.db.stale_pending_snapshot = True

        async def delayed_sender(**_kwargs):
            await asyncio.sleep(0.02)
            return True, "sent"

        sender = AsyncMock(side_effect=delayed_sender)
        with patch.object(main, "_send_sms", sender):
            first, second = await asyncio.gather(
                main.process_pending_notifications("unit-test-key"),
                main.process_pending_notifications("unit-test-key"),
            )

        self.assertEqual(first["claimed"] + second["claimed"], 1)
        self.assertEqual(first["sent"] + second["sent"], 1)
        self.assertEqual(first["skipped"] + second["skipped"], 1)
        self.assertEqual(sender.await_count, 1)
        self.assertEqual(self.notification["status"], "SENT")

    async def test_ambiguous_provider_outcome_is_not_retried(self):
        sender = AsyncMock(return_value=(False, "TextSMS request error: read timeout"))
        with patch.object(main, "_send_sms", sender):
            first = await main.process_pending_notifications("unit-test-key")
            second = await main.process_pending_notifications("unit-test-key")

        self.assertEqual(first["ambiguous"], 1)
        self.assertEqual(self.notification["status"], "PROCESSING")
        self.assertIn("manual reconciliation required", self.notification["failure_reason"])
        self.assertEqual(second["selected"], 0)
        self.assertEqual(sender.await_count, 1)

    async def test_invalid_notification_is_claimed_then_failed_without_sending(self):
        self.notification["member_id"] = None
        sender = AsyncMock()
        with patch.object(main, "_send_sms", sender):
            result = await main.process_pending_notifications("unit-test-key")

        self.assertEqual(result["failed"], 1)
        self.assertEqual(self.notification["status"], "FAILED")
        sender.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
