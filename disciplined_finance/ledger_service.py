from __future__ import annotations

from datetime import datetime
from typing import Any

from .domain import FinanceError, format_amount, iso_utc, parse_amount, parse_datetime
from .storage import Storage


class LedgerService:
    def __init__(self, storage: Storage):
        self.storage = storage

    def ledger(self, platform: str, user_id: str) -> dict[str, Any]:
        return self.storage.get_or_create_ledger(platform, str(user_id))

    def record(
        self,
        platform: str,
        user_id: str,
        *,
        flow_type: str,
        amount: str,
        category: str = "其他",
        note: str = "",
        occurred_at: str | None = None,
        source: str = "command",
        idempotency_key: str | None = None,
        message_key: str | None = None,
        recurring_rule_id: int | None = None,
    ) -> dict[str, Any]:
        ledger = self.ledger(platform, user_id)
        amount_minor = parse_amount(amount, int(ledger["currency_precision"]))
        if flow_type not in {"income", "expense", "opening", "adjustment"}:
            raise FinanceError("流水方向必须是 income、expense、opening 或 adjustment。")
        category_id, created_category = self.storage.category(
            int(ledger["id"]), category, "income" if flow_type == "income" else "expense", "ai" if source == "ai" else "user"
        )
        category_row = next(
            (item for item in self.storage.list_categories(int(ledger["id"]), include_archived=True) if int(item["id"]) == category_id),
            None,
        )
        spendable = self.storage.bucket(int(ledger["id"]))
        if flow_type == "income" or flow_type == "opening":
            source_bucket, target_bucket = None, spendable
        else:
            source_bucket, target_bucket = spendable, None
        row, created = self.storage.create_transaction(
            int(ledger["id"]),
            amount_minor=amount_minor,
            source_bucket_id=source_bucket,
            target_bucket_id=target_bucket,
            flow_type=flow_type,
            category_id=category_id,
            note=note,
            occurred_at=iso_utc(parse_datetime(occurred_at, ledger["timezone"])),
            source=source,
            idempotency_key=idempotency_key,
            message_key=message_key,
            recurring_rule_id=recurring_rule_id,
        )
        row["category_name"] = category_row["name"] if category_row else category.strip()
        row["created_category"] = created_category
        row["created"] = created
        row["balance_minor"] = self.storage.balance(int(ledger["id"]))
        row["currency_precision"] = ledger["currency_precision"]
        return row

    def balance(self, platform: str, user_id: str) -> dict[str, Any]:
        ledger = self.ledger(platform, user_id)
        return {
            "ledger": ledger,
            "balance_minor": self.storage.balance(int(ledger["id"])),
            "transactions": len(self.storage.list_transactions(int(ledger["id"]), limit=1)),
        }

    def search(self, platform: str, user_id: str, **filters: Any) -> list[dict[str, Any]]:
        ledger = self.ledger(platform, user_id)
        return self.storage.list_transactions(int(ledger["id"]), **filters)

    def prepare_reversal(self, platform: str, user_id: str, transaction_id: int = 0, text: str = "") -> dict[str, Any]:
        ledger = self.ledger(platform, user_id)
        row = (
            self.storage.transaction_by_id(int(ledger["id"]), int(transaction_id))
            if transaction_id
            else self.storage.find_reversal_candidate(int(ledger["id"]), text)
        )
        if self.storage.reversal_for(int(ledger["id"]), int(transaction_id)):
            raise FinanceError("这笔流水已经撤销过。")
        if row["reversal_of"]:
            raise FinanceError("冲销流水不能再次撤销。")
        return row

    def reverse(self, platform: str, user_id: str, transaction_id: int) -> dict[str, Any]:
        ledger = self.ledger(platform, user_id)
        original = self.prepare_reversal(platform, user_id, transaction_id)
        row, _ = self.storage.create_transaction(
            int(ledger["id"]),
            amount_minor=int(original["amount_minor"]),
            source_bucket_id=original["target_bucket_id"],
            target_bucket_id=original["source_bucket_id"],
            flow_type="reversal",
            category_id=original["category_id"],
            note=f"撤销流水 #{original['id']}",
            occurred_at=iso_utc(datetime.now().astimezone()),
            source="reversal",
            reversal_of=int(original["id"]),
            idempotency_key=f"reversal:{ledger['id']}:{original['id']}",
        )
        row["balance_minor"] = self.storage.balance(int(ledger["id"]))
        row["currency_precision"] = ledger["currency_precision"]
        return row

    def transfer_to_goal(
        self,
        platform: str,
        user_id: str,
        goal_id: int,
        amount: str,
        *,
        direction: str = "deposit",
        note: str = "",
    ) -> dict[str, Any]:
        ledger = self.ledger(platform, user_id)
        goals = {int(row["id"]): row for row in self.storage.list_goals(int(ledger["id"]), include_archived=True)}
        goal = goals.get(int(goal_id))
        if not goal or goal["archived"]:
            raise FinanceError("攒钱目标不存在或已归档。")
        amount_minor = parse_amount(amount, int(ledger["currency_precision"]))
        spendable = self.storage.bucket(int(ledger["id"]))
        if direction == "deposit":
            source_bucket, target_bucket = spendable, int(goal["bucket_id"])
            flow_type = "goal_deposit"
        elif direction == "withdraw":
            source_bucket, target_bucket = int(goal["bucket_id"]), spendable
            flow_type = "goal_withdraw"
        else:
            raise FinanceError("目标转账方向必须是 deposit 或 withdraw。")
        row, _ = self.storage.create_transaction(
            int(ledger["id"]),
            amount_minor=amount_minor,
            source_bucket_id=source_bucket,
            target_bucket_id=target_bucket,
            flow_type=flow_type,
            category_id=None,
            note=note,
            occurred_at=iso_utc(datetime.now().astimezone()),
            source="goal",
        )
        row["balance_minor"] = self.storage.balance(int(ledger["id"]))
        row["goal_balance_minor"] = self.storage.goal_balance(int(ledger["id"]), int(goal["bucket_id"]))
        row["currency_precision"] = ledger["currency_precision"]
        return row

    def render_transaction(self, row: dict[str, Any]) -> str:
        amount = format_amount(int(row["amount_minor"]), int(row.get("currency_precision", 2)))
        direction = {
            "income": "收入",
            "expense": "支出",
            "opening": "期初金额",
            "reversal": "撤销",
            "goal_deposit": "存入目标",
            "goal_withdraw": "取回目标",
        }.get(row["flow_type"], row["flow_type"])
        category = row.get("category_name") or row.get("category") or "其他"
        balance = format_amount(int(row.get("balance_minor", 0)), int(row.get("currency_precision", 2)))
        extra = "（新建分类）" if row.get("created_category") else ""
        warning = " ⚠️ 当前可花余额为负。" if int(row.get("balance_minor", 0)) < 0 else ""
        return f"已记录 #{row['id']}：{direction} {amount}，分类：{category}{extra}，备注：{row.get('note') or '无'}。当前可花余额：{balance}。{warning}"
