from __future__ import annotations

from datetime import date, datetime, time
from decimal import Decimal
from typing import Any

from .domain import (
    FinanceError,
    iso_utc,
    next_recurring_datetime,
    normalize_integral,
    parse_amount,
    parse_time,
    tzinfo,
    utc_now,
)
from .ledger_service import LedgerService
from .storage import Storage


class RecurringService:
    def __init__(self, storage: Storage, ledger_service: LedgerService):
        self.storage = storage
        self.ledger_service = ledger_service

    def create(
        self,
        ledger_id: int,
        *,
        flow_type: str,
        amount: str,
        category_id: int | None,
        note: str,
        frequency: str,
        time_local: str,
        timezone_name: str,
        weekday: int | None = None,
        day_of_month: int | None = None,
        month: int | None = None,
        day: int | None = None,
        start_date: str | None = None,
        end_date: str | None = None,
    ) -> dict[str, Any]:
        if flow_type not in {"income", "expense"}:
            raise FinanceError("固定收支只能是 income 或 expense。")
        if frequency not in {"daily", "weekly", "monthly", "yearly"}:
            raise FinanceError("频率必须是 daily、weekly、monthly 或 yearly。")
        weekday = normalize_integral(weekday, name="weekday", minimum=0, maximum=6, optional=True)
        day_of_month = normalize_integral(
            day_of_month, name="day_of_month", minimum=1, maximum=31, optional=True
        )
        month = normalize_integral(month, name="month", minimum=1, maximum=12, optional=True)
        day = normalize_integral(day, name="day", minimum=1, maximum=31, optional=True)
        if frequency == "weekly" and weekday is None:
            raise FinanceError("每周固定收支必须提供 weekday。")
        if frequency == "monthly" and day_of_month is None:
            raise FinanceError("每月固定收支必须提供 day_of_month。")
        if frequency == "yearly" and (month is None or day is None):
            raise FinanceError("每年固定收支必须同时提供 month 和 day。")
        local_zone = tzinfo(timezone_name)
        now_local = utc_now().astimezone(local_zone)
        run_time = parse_time(time_local)
        if start_date:
            try:
                start = date.fromisoformat(start_date)
            except ValueError as exc:
                raise FinanceError("固定收支开始日期必须是 YYYY-MM-DD。") from exc
            now_local = datetime.combine(start - date.resolution, time.min, local_zone)
        if end_date:
            try:
                date.fromisoformat(end_date)
            except ValueError as exc:
                raise FinanceError("固定收支结束日期必须是 YYYY-MM-DD。") from exc
        next_local = next_recurring_datetime(
            now_local, frequency, run_time, weekday=weekday, day_of_month=day_of_month, month=month, day=day
        )
        values = {
            "flow_type": flow_type,
            "amount_minor": parse_amount(amount, int(self.storage.get_ledger(ledger_id)["currency_precision"])),
            "category_id": category_id,
            "note": note,
            "frequency": frequency,
            "weekday": weekday,
            "day_of_month": day_of_month,
            "month": month,
            "day": day,
            "time_local": time_local,
            "timezone": timezone_name,
            "start_date": start_date,
            "end_date": end_date,
            "next_run_at": iso_utc(next_local),
            "enabled": 1,
            "created_at": iso_utc(utc_now()),
            "updated_at": iso_utc(utc_now()),
        }
        return self.storage.create_recurring(ledger_id, values)

    def execute_due(self, limit: int = 100) -> list[dict[str, Any]]:
        now = iso_utc(utc_now())
        results: list[dict[str, Any]] = []
        for rule in self.storage.due_recurring(now, limit):
            run_at = datetime.fromisoformat(rule["next_run_at"])
            local_run_at = run_at.astimezone(tzinfo(rule["timezone"]))
            if rule.get("start_date") and local_run_at.date().isoformat() < rule["start_date"]:
                next_local = next_recurring_datetime(
                    datetime.combine(date.fromisoformat(rule["start_date"]) - date.resolution, time.min, local_run_at.tzinfo),
                    rule["frequency"],
                    parse_time(rule["time_local"]),
                    weekday=rule["weekday"],
                    day_of_month=rule["day_of_month"],
                    month=rule["month"],
                    day=rule["day"],
                )
                self.storage.update_recurring(int(rule["ledger_id"]), int(rule["id"]), next_run_at=iso_utc(next_local))
                continue
            if rule.get("end_date") and local_run_at.date().isoformat() > rule["end_date"]:
                self.storage.update_recurring(int(rule["ledger_id"]), int(rule["id"]), enabled=0)
                continue
            key = f"recurring:{rule['id']}:{rule['next_run_at']}"
            ledger = self.storage.get_ledger(int(rule["ledger_id"]))
            category_name = "其他"
            if rule.get("category_id"):
                categories = self.storage.list_categories(int(rule["ledger_id"]), include_archived=True)
                category_name = next((item["name"] for item in categories if item["id"] == rule["category_id"]), "其他")
            row = self.ledger_service.record(
                ledger["platform"],
                ledger["user_id"],
                flow_type=rule["flow_type"],
                amount=format(
                    Decimal(int(rule["amount_minor"]))
                    / Decimal(10 ** int(ledger["currency_precision"])),
                    "f",
                ),
                category=category_name,
                note=rule["note"],
                occurred_at=rule["next_run_at"],
                source="recurring",
                idempotency_key=key,
                recurring_rule_id=int(rule["id"]),
            )
            results.append(row)
            local_after = run_at.astimezone(tzinfo(rule["timezone"]))
            next_local = next_recurring_datetime(
                local_after,
                rule["frequency"],
                parse_time(rule["time_local"]),
                weekday=rule["weekday"],
                day_of_month=rule["day_of_month"],
                month=rule["month"],
                day=rule["day"],
            )
            self.storage.update_recurring(int(rule["ledger_id"]), int(rule["id"]), next_run_at=iso_utc(next_local))
        return results
