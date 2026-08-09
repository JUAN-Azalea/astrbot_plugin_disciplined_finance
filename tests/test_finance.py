from __future__ import annotations

import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from disciplined_finance.domain import (
    FinanceError,
    format_amount,
    next_recurring_datetime,
    parse_amount,
    parse_time,
    tzinfo,
)
from disciplined_finance.ledger_service import LedgerService
from disciplined_finance.report_service import ReportService
from disciplined_finance.storage import Storage


class FinanceCoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.storage = Storage(Path(self.tempdir.name) / "ledger.sqlite3")
        self.ledger = LedgerService(self.storage)
        self.platform, self.user = "aiocqhttp", "10001"

    def tearDown(self):
        self.storage.close()
        self.tempdir.cleanup()

    def test_amount_precision(self):
        self.assertEqual(parse_amount("35.50"), 3550)
        self.assertEqual(format_amount(3550), "¥35.50")
        with self.assertRaises(FinanceError):
            parse_amount("-1")
        with self.assertRaises(FinanceError):
            parse_amount("1.001")

    def test_income_expense_balance_and_idempotency(self):
        income = self.ledger.record(
            self.platform, self.user, flow_type="income", amount="1000",
            category="工资", note="salary", idempotency_key="message:1",
        )
        duplicate = self.ledger.record(
            self.platform, self.user, flow_type="income", amount="1000",
            category="工资", note="salary", idempotency_key="message:1",
        )
        self.assertEqual(income["id"], duplicate["id"])
        self.ledger.record(self.platform, self.user, flow_type="expense", amount="35", category="餐饮", note="午饭")
        self.assertEqual(self.ledger.balance(self.platform, self.user)["balance_minor"], 96500)

    def test_user_isolation_and_reversal(self):
        row = self.ledger.record(self.platform, self.user, flow_type="expense", amount="35", category="餐饮")
        self.assertEqual(self.ledger.balance(self.platform, "10002")["balance_minor"], 0)
        with self.assertRaises(FinanceError):
            self.ledger.reverse(self.platform, "10002", row["id"])
        reversed_row = self.ledger.reverse(self.platform, self.user, row["id"])
        self.assertEqual(reversed_row["balance_minor"], 0)
        with self.assertRaises(FinanceError):
            self.ledger.reverse(self.platform, self.user, row["id"])

    def test_goal_transfer_is_internal_and_report_is_deterministic(self):
        ledger_row = self.ledger.ledger(self.platform, self.user)
        goal = self.storage.create_goal(int(ledger_row["id"]), "电脑", 2000000, "2027-06-01", 1)
        self.ledger.record(self.platform, self.user, flow_type="income", amount="1000", category="工资")
        transfer = self.ledger.transfer_to_goal(self.platform, self.user, goal["id"], "100", direction="deposit")
        self.assertEqual(transfer["balance_minor"], 90000)
        self.assertEqual(transfer["goal_balance_minor"], 10000)
        report = ReportService(self.storage).build(int(ledger_row["id"]), "month", datetime.now(timezone.utc))
        self.assertEqual(report["income_minor"], 100000)
        self.assertEqual(report["goal_deposit_minor"], 10000)

    def test_month_end_and_leap_year_schedule(self):
        zone = tzinfo("Asia/Shanghai")
        monthly = next_recurring_datetime(
            datetime(2026, 1, 31, 23, 0, tzinfo=zone), "monthly", parse_time("10:00"), day_of_month=31
        )
        self.assertEqual(monthly.date().isoformat(), "2026-02-28")
        yearly = next_recurring_datetime(
            datetime(2027, 1, 1, tzinfo=zone), "yearly", parse_time("10:00"), month=2, day=29
        )
        self.assertEqual(yearly.date().isoformat(), "2027-02-28")

    def test_pending_confirmation_lifecycle(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        token = self.storage.pending(ledger_id, "demo", {"value": 1})
        action_type, payload = self.storage.consume_pending(ledger_id, token)
        self.assertEqual((action_type, payload), ("demo", {"value": 1}))
        with self.assertRaises(FinanceError):
            self.storage.consume_pending(ledger_id, token)

        cancelled = self.storage.pending(ledger_id, "cancel", {})
        self.storage.cancel_pending(ledger_id, cancelled)
        with self.assertRaises(FinanceError):
            self.storage.consume_pending(ledger_id, cancelled)

        expired = self.storage.pending(ledger_id, "expired", {}, ttl_minutes=0)
        with self.assertRaises(FinanceError):
            self.storage.consume_pending(ledger_id, expired)


if __name__ == "__main__":
    unittest.main()
