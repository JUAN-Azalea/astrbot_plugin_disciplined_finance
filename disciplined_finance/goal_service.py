from __future__ import annotations

from datetime import date
from typing import Any

from .domain import FinanceError, parse_amount
from .storage import Storage


class GoalService:
    def __init__(self, storage: Storage):
        self.storage = storage

    def list(self, ledger_id: int) -> list[dict[str, Any]]:
        return self.storage.list_goals(ledger_id)

    def create(self, ledger_id: int, name: str, target_amount: str, deadline: str | None = None, priority: int = 0) -> dict[str, Any]:
        if not name.strip():
            raise FinanceError("目标名称不能为空。")
        if deadline:
            try:
                date.fromisoformat(deadline)
            except ValueError as exc:
                raise FinanceError("截止日期必须是 YYYY-MM-DD。") from exc
        precision = int(self.storage.get_ledger(ledger_id)["currency_precision"])
        return self.storage.create_goal(ledger_id, name, parse_amount(target_amount, precision), deadline, int(priority))

    def edit(self, ledger_id: int, goal_id: int, **fields: Any) -> dict[str, Any]:
        if "target_amount" in fields:
            precision = int(self.storage.get_ledger(ledger_id)["currency_precision"])
            fields["target_amount_minor"] = parse_amount(fields.pop("target_amount"), precision)
        return self.storage.update_goal(ledger_id, goal_id, **fields)

    def archive(self, ledger_id: int, goal_id: int) -> dict[str, Any]:
        return self.storage.update_goal(ledger_id, goal_id, archived=1)
