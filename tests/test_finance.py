from __future__ import annotations

import json
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from disciplined_finance.domain import (
    FinanceError,
    format_amount,
    iso_utc,
    next_recurring_datetime,
    normalize_integral,
    parse_amount,
    parse_time,
    tzinfo,
)
from disciplined_finance.ledger_service import LedgerService
from disciplined_finance.recurring_service import RecurringService
from disciplined_finance.reply_spec import (
    AWAITING_INPUT,
    PENDING_CONFIRM,
    awaiting_reply,
    envelope,
    missing_fields,
    pending_reply,
)
from disciplined_finance.report_service import ReportService
from disciplined_finance.storage import Storage


class FinanceCoreTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.database_path = Path(self.tempdir.name) / "ledger.sqlite3"
        self.storage = Storage(self.database_path)
        self.ledger = LedgerService(self.storage)
        self.recurring = RecurringService(self.storage, self.ledger)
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

    def test_normalize_integral_accepts_integer_like_values(self):
        for value in (25, 25.0, "25.0", Decimal("25.0")):
            with self.subTest(value=value):
                result = normalize_integral(value, name="day", minimum=1, maximum=31)
                self.assertEqual(result, 25)
                self.assertIs(type(result), int)

    def test_normalize_integral_rejects_fractional_nonfinite_and_invalid_values(self):
        invalid_values = (25.5, True, float("nan"), float("inf"), float("-inf"), "25x")
        for value in invalid_values:
            with self.subTest(value=value), self.assertRaises(FinanceError):
                normalize_integral(value, name="day", minimum=1, maximum=31)

    def test_normalize_integral_enforces_range(self):
        for value in (0, 32):
            with self.subTest(value=value), self.assertRaises(FinanceError):
                normalize_integral(value, name="day", minimum=1, maximum=31)
        self.assertEqual(normalize_integral(1, name="day", minimum=1, maximum=31), 1)
        self.assertEqual(normalize_integral(31, name="day", minimum=1, maximum=31), 31)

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

    def test_recurring_create_normalizes_integral_day_without_partial_insert(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        category_id, _ = self.storage.category(ledger_id, "餐饮", "expense")
        common = {
            "flow_type": "expense",
            "amount": "25",
            "category_id": category_id,
            "note": "月度测试",
            "frequency": "monthly",
            "time_local": "10:00",
            "timezone_name": "Asia/Shanghai",
            "start_date": "2026-01-01",
        }

        row = self.recurring.create(ledger_id, day_of_month=25.0, **common)
        self.assertEqual(row["day_of_month"], 25)
        self.assertIs(type(row["day_of_month"]), int)

        count_before = len(self.storage.list_recurring(ledger_id))
        with self.assertRaises(FinanceError):
            self.recurring.create(ledger_id, day_of_month=25.5, **common)
        self.assertEqual(len(self.storage.list_recurring(ledger_id)), count_before)

    def test_pending_create_list_claim_and_complete_result(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        origin = "private:session-a"
        row = self.storage.pending(
            ledger_id,
            "demo",
            {"value": 1},
            session_origin=origin,
            summary="确认演示操作",
        )

        self.assertGreater(int(row["id"]), 0)
        self.assertEqual(row["action_type"], "demo")
        self.assertEqual(json.loads(row["payload_json"]), {"value": 1})
        self.assertEqual(row["session_origin"], origin)
        self.assertEqual(row["summary"], "确认演示操作")
        self.assertEqual(row["status"], "pending")
        self.assertEqual([item["id"] for item in self.storage.list_pending(ledger_id, origin)], [row["id"]])

        claimed = self.storage.claim_pending(int(row["id"]), ledger_id, origin)
        self.assertEqual(claimed["status"], "executing")
        self.storage.complete_pending(int(row["id"]), "操作完成")

        completed = self.storage.get_pending(int(row["id"]), ledger_id, origin)
        self.assertEqual(completed["status"], "confirmed")
        self.assertEqual(completed["result_text"], "操作完成")
        self.assertEqual(self.storage.list_pending(ledger_id, origin), [])
        replay = self.storage.claim_pending(int(row["id"]), ledger_id, origin)
        self.assertEqual(replay["status"], "confirmed")
        self.assertEqual(replay["result_text"], "操作完成")

    def test_pending_update_revision_and_cancel_by_id(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        origin = "private:session-a"
        row = self.storage.pending(
            ledger_id, "editable", {"amount": "10"}, session_origin=origin, summary="金额 10"
        )

        updated = self.storage.update_pending(
            int(row["id"]), ledger_id, origin, {"amount": "20", "note": "updated"}, "金额 20"
        )
        self.assertEqual(updated["revision"], 1)
        self.assertEqual(json.loads(updated["payload_json"]), {"amount": "20", "note": "updated"})
        self.assertEqual(updated["summary"], "金额 20")

        self.storage.cancel_pending_by_id(int(row["id"]), ledger_id, origin)
        cancelled = self.storage.get_pending(int(row["id"]), ledger_id, origin)
        self.assertEqual(cancelled["status"], "cancelled")
        self.assertEqual(self.storage.list_pending(ledger_id, origin), [])
        with self.assertRaises(FinanceError):
            self.storage.cancel_pending_by_id(int(row["id"]), ledger_id, origin)

    def test_pending_expiry_uses_bound_update_and_excludes_expired_row(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        origin = "private:session-a"
        row = self.storage.pending(ledger_id, "expires", {}, session_origin=origin, summary="即将过期")
        with self.storage.transaction() as db:
            db.execute(
                "UPDATE pending_actions SET expires_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", int(row["id"])),
            )

        self.assertEqual(self.storage.list_pending(ledger_id, origin), [])
        expired = self.storage.get_pending(int(row["id"]), ledger_id, origin)
        self.assertEqual(expired["status"], "expired")
        with self.assertRaisesRegex(FinanceError, "过期"):
            self.storage.claim_pending(int(row["id"]), ledger_id, origin)

    def test_pending_session_isolation_and_multiple_pending_order(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        first = self.storage.pending(
            ledger_id, "first", {"order": 1}, session_origin="session-a", summary="第一项"
        )
        second = self.storage.pending(
            ledger_id, "second", {"order": 2}, session_origin="session-a", summary="第二项"
        )
        other = self.storage.pending(
            ledger_id, "other", {"order": 3}, session_origin="session-b", summary="其他会话"
        )

        rows_a = self.storage.list_pending(ledger_id, "session-a")
        rows_b = self.storage.list_pending(ledger_id, "session-b")
        self.assertEqual([row["id"] for row in rows_a], [second["id"], first["id"]])
        self.assertEqual([row["id"] for row in rows_b], [other["id"]])
        with self.assertRaises(FinanceError):
            self.storage.get_pending(int(first["id"]), ledger_id, "session-b")
        with self.assertRaises(FinanceError):
            self.storage.claim_pending(int(second["id"]), ledger_id, "session-b")
        with self.assertRaises(FinanceError):
            self.storage.cancel_pending_by_id(int(other["id"]), ledger_id, "session-a")

    def test_pending_claim_is_exactly_once_across_competing_connections(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        origin = "private:claim-race"
        pending = self.storage.pending(
            ledger_id, "race", {"value": 1}, session_origin=origin, summary="竞争确认"
        )
        contenders = [Storage(self.database_path), Storage(self.database_path)]
        barrier = threading.Barrier(3)

        def claim(storage: Storage):
            barrier.wait(timeout=5)
            try:
                return "claimed", storage.claim_pending(int(pending["id"]), ledger_id, origin)
            except FinanceError as exc:
                return "rejected", str(exc)

        try:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = [executor.submit(claim, contender) for contender in contenders]
                barrier.wait(timeout=5)
                results = [future.result(timeout=10) for future in futures]
        finally:
            for contender in contenders:
                contender.close()

        self.assertEqual([status for status, _ in results].count("claimed"), 1)
        self.assertEqual([status for status, _ in results].count("rejected"), 1)
        claimed = next(value for status, value in results if status == "claimed")
        self.assertEqual(claimed["status"], "executing")
        current = self.storage.get_pending(int(pending["id"]), ledger_id, origin)
        self.assertEqual(current["status"], "executing")

    def test_reply_spec_missing_fields_per_action(self):
        cases = [
            ("recurring_create", {"flow_type": "expense", "amount": "30", "frequency": "monthly"}, ["day_of_month"]),
            ("recurring_create", {"flow_type": "expense", "amount": "30", "frequency": "weekly"}, ["weekday"]),
            ("recurring_create", {"flow_type": "expense", "amount": "30", "frequency": "yearly"}, ["month", "day"]),
            ("recurring_create", {"flow_type": "expense", "amount": "30", "frequency": "monthly", "day_of_month": "25"}, []),
            ("goal_create", {"name": "电脑"}, ["target_amount"]),
            ("goal_transfer", {"goal_id": 1, "direction": "deposit"}, ["amount"]),
            ("category_change", {"action": "rename", "category_id": 3}, ["name"]),
            ("category_change", {"action": "archive", "category_id": 3}, []),
            ("settings_change", {}, ["currency", "timezone"]),
            ("settings_change", {"currency": "CNY"}, []),
            ("report_subscription", {"action": "subscribe"}, ["frequency"]),
            ("goal_change", {"action": "edit", "goal_id": 1}, ["fields"]),
            ("recurring_change", {"action": "edit", "rule_id": 2}, ["fields"]),
            ("recurring_change", {"action": "pause", "rule_id": 2}, []),
            ("reversal", {"transaction_id": 0, "text": ""}, ["transaction_id"]),
            ("reversal", {"transaction_id": 0, "text": "刚才那笔午饭"}, []),
        ]
        for action_type, payload, expected in cases:
            with self.subTest(action_type=action_type):
                self.assertCountEqual(missing_fields(action_type, payload), expected)

    def test_reply_spec_envelope_and_status_line(self):
        reply = envelope("待确认", [("操作", "创建固定收支规则")], PENDING_CONFIRM)
        self.assertTrue(reply.startswith("【账本】待确认"))
        self.assertIn("状态：PENDING_CONFIRM", reply)
        self.assertIn("操作：创建固定收支规则", reply)
        awaiting = awaiting_reply("recurring_create", {"flow_type": "expense", "amount": "30", "frequency": "monthly"})
        self.assertIn("状态：AWAITING_INPUT", awaiting)
        self.assertIn("缺失", awaiting)
        self.assertIn("每月日期", awaiting)
        self.assertEqual(missing_fields("recurring_create", {"flow_type": "expense", "amount": "30", "frequency": "monthly"}), ["day_of_month"])
        self.assertEqual(AWAITING_INPUT, "AWAITING_INPUT")
        self.assertIn("确认", pending_reply("recurring_create", "创建固定收支规则"))

    def test_awaiting_input_status_lifecycle(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        origin = "private:session-a"
        row = self.storage.pending(
            ledger_id,
            "recurring_create",
            {"flow_type": "expense", "amount": "30", "frequency": "monthly"},
            session_origin=origin,
            summary="待补充参数：创建固定收支规则",
            status="awaiting_input",
        )
        self.assertEqual(row["status"], "awaiting_input")
        self.assertEqual([item["status"] for item in self.storage.list_pending(ledger_id, origin)], ["awaiting_input"])

        with self.assertRaises(FinanceError):
            self.storage.claim_pending(int(row["id"]), ledger_id, origin)

        payload = {"flow_type": "expense", "amount": "30", "frequency": "monthly", "day_of_month": "25"}
        updated = self.storage.update_pending(
            int(row["id"]), ledger_id, origin, payload, "创建固定收支规则", status="pending"
        )
        self.assertEqual(updated["status"], "pending")
        self.assertEqual(updated["revision"], 1)
        claimed = self.storage.claim_pending(int(row["id"]), ledger_id, origin)
        self.assertEqual(claimed["status"], "executing")
        self.storage.complete_pending(int(row["id"]), "已创建")
        self.assertEqual(self.storage.get_pending(int(row["id"]), ledger_id, origin)["status"], "confirmed")

    def test_awaiting_input_cancel_and_expiry(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        origin = "private:session-b"
        row = self.storage.pending(
            ledger_id, "goal_create", {"name": "电脑"}, session_origin=origin, summary="待补充参数", status="awaiting_input"
        )
        self.storage.cancel_pending_by_id(int(row["id"]), ledger_id, origin)
        self.assertEqual(self.storage.get_pending(int(row["id"]), ledger_id, origin)["status"], "cancelled")
        self.assertEqual(self.storage.list_pending(ledger_id, origin), [])

        expired = self.storage.pending(
            ledger_id, "goal_transfer", {}, session_origin=origin, summary="待补充参数", status="awaiting_input"
        )
        with self.storage.transaction() as db:
            db.execute(
                "UPDATE pending_actions SET expires_at=? WHERE id=?",
                ("2000-01-01T00:00:00+00:00", int(expired["id"])),
            )
        self.assertEqual(self.storage.list_pending(ledger_id, origin), [])
        self.assertEqual(self.storage.get_pending(int(expired["id"]), ledger_id, origin)["status"], "expired")

    def test_recurring_execution_writes_transaction_with_rule_id(self):
        ledger_id = int(self.ledger.ledger(self.platform, self.user)["id"])
        rule = self.recurring.create(
            ledger_id,
            flow_type="expense",
            amount="30",
            category_id=1,
            note="月卡",
            frequency="monthly",
            time_local="09:00",
            timezone_name="Asia/Shanghai",
            day_of_month=25,
        )
        transactions_before = len(self.storage.list_transactions(ledger_id, limit=200))
        due_at = iso_utc(datetime.now(timezone.utc) - timedelta(minutes=1))
        with self.storage.transaction() as db:
            db.execute(
                "UPDATE recurring_rules SET next_run_at=? WHERE id=?",
                (due_at, int(rule["id"])),
            )
        executed = self.recurring.execute_due()
        self.assertEqual(len(executed), 1)
        rows = self.storage.list_transactions(ledger_id, limit=200)
        self.assertEqual(len(rows), transactions_before + 1)
        created = rows[0]
        self.assertEqual(int(created["recurring_rule_id"]), int(rule["id"]))
        self.assertEqual(created["source"], "recurring")
        self.assertEqual(int(created["amount_minor"]), 3000)

        # Re-running the exact same due time must not duplicate that transaction.
        with self.storage.transaction() as db:
            db.execute(
                "UPDATE recurring_rules SET next_run_at=? WHERE id=?",
                (due_at, int(rule["id"])),
            )
        self.recurring.execute_due()
        self.assertEqual(len(self.storage.list_transactions(ledger_id, limit=200)), transactions_before + 1)
        report = ReportService(self.storage).build(ledger_id, "month", datetime.now(timezone.utc))
        self.assertEqual(int(report["fixed_expense_minor"]), 3000)
        self.assertEqual(int(report["expense_minor"]), 3000)


if __name__ == "__main__":
    unittest.main()
