from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .domain import format_amount, iso_utc, tzinfo, utc_now
from .storage import Storage


def _period_bounds(period: str, now: datetime, timezone_name: str) -> tuple[datetime, datetime, str]:
    zone = tzinfo(timezone_name)
    local = now.astimezone(zone)
    if period in {"day", "daily", "today"}:
        start_date = local.date()
        label = start_date.isoformat()
        end_date = start_date + timedelta(days=1)
    elif period in {"week", "weekly"}:
        start_date = local.date() - timedelta(days=local.weekday())
        label = f"{start_date.isoformat()} 至 {(start_date + timedelta(days=6)).isoformat()}"
        end_date = start_date + timedelta(days=7)
    elif period in {"month", "monthly", "this_month"}:
        start_date = local.date().replace(day=1)
        label = f"{start_date.year}-{start_date.month:02d}"
        end_date = date(
            start_date.year + (1 if start_date.month == 12 else 0),
            1 if start_date.month == 12 else start_date.month + 1,
            1,
        )
    elif period in {"year", "yearly"}:
        start_date = date(local.year, 1, 1)
        label = str(local.year)
        end_date = date(local.year + 1, 1, 1)
    else:
        raise ValueError("周期必须是 day、week、month 或 year。")
    return (
        datetime.combine(start_date, datetime.min.time(), zone),
        datetime.combine(end_date, datetime.min.time(), zone),
        label,
    )


class ReportService:
    def __init__(self, storage: Storage):
        self.storage = storage

    def build(self, ledger_id: int, period: str = "month", now: datetime | None = None) -> dict[str, Any]:
        ledger = self.storage.get_ledger(ledger_id)
        now = now or utc_now()
        start_local, end_local, label = _period_bounds(period, now, ledger["timezone"])
        start_utc, end_utc = start_local.astimezone(timezone.utc), end_local.astimezone(timezone.utc)
        rows = self.storage.list_transactions(
            ledger_id,
            start_at=iso_utc(start_utc),
            end_at=iso_utc(end_utc),
            limit=200,
        )
        income = sum(int(row["amount_minor"]) for row in rows if row["flow_type"] in {"income", "opening"})
        expense = sum(int(row["amount_minor"]) for row in rows if row["flow_type"] == "expense")
        deposits = sum(int(row["amount_minor"]) for row in rows if row["flow_type"] == "goal_deposit")
        withdrawals = sum(int(row["amount_minor"]) for row in rows if row["flow_type"] == "goal_withdraw")
        categories: dict[str, int] = defaultdict(int)
        for row in rows:
            if row["flow_type"] == "expense":
                categories[row.get("category_name") or "其他"] += int(row["amount_minor"])
        goals = self.storage.list_goals(ledger_id)
        balance = self.storage.balance(ledger_id)
        return {
            "period": period,
            "label": label,
            "start_at": iso_utc(start_utc),
            "end_at": iso_utc(end_utc),
            "currency": ledger["currency"],
            "precision": ledger["currency_precision"],
            "balance_minor": balance,
            "income_minor": income,
            "expense_minor": expense,
            "net_cashflow_minor": income - expense,
            "goal_deposit_minor": deposits,
            "goal_withdraw_minor": withdrawals,
            "transaction_count": len(rows),
            "categories": sorted(
                [{"name": name, "amount_minor": amount} for name, amount in categories.items()],
                key=lambda item: item["amount_minor"],
                reverse=True,
            ),
            "goals": goals,
            "transactions": rows,
        }

    def render(self, report: dict[str, Any]) -> str:
        precision = int(report["precision"])
        money = lambda value: format_amount(int(value), precision)
        lines = [
            f"📒 账本报告｜{report['label']}",
            f"流水：{report['transaction_count']} 笔",
            f"收入：{money(report['income_minor'])}",
            f"支出：{money(report['expense_minor'])}",
            f"净现金流：{money(report['net_cashflow_minor'])}",
            f"当前可花余额：{money(report['balance_minor'])}",
        ]
        if report["categories"]:
            lines.append("支出分类：")
            for item in report["categories"][:8]:
                lines.append(f"- {item['name']}：{money(item['amount_minor'])}")
        if report["goals"]:
            lines.append("攒钱目标：")
            for goal in report["goals"]:
                target = int(goal["target_amount_minor"])
                current = int(goal["balance_minor"])
                percent = 0 if target <= 0 else min(100, current * 100 / target)
                lines.append(f"- {goal['name']}：{money(current)}/{money(target)}（{percent:.1f}%）")
        if report["balance_minor"] < 0:
            lines.append("⚠️ 当前可花余额为负，请优先检查现金流。")
        if report["expense_minor"] > report["income_minor"] and report["transaction_count"]:
            lines.append("建议：本周期支出超过收入，先控制非固定支出并为固定账单留出余额。")
        else:
            lines.append("建议：继续保持记录，月底根据分类排名调整下一周期预算。")
        return "\n".join(lines)

