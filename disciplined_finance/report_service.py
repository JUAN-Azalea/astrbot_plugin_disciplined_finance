from __future__ import annotations

import math
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from statistics import median
from typing import Any

from .domain import FinanceError, format_amount, iso_utc, tzinfo, utc_now
from .storage import Storage


def _period_bounds(period: str, now: datetime, timezone_name: str) -> tuple[datetime, datetime, str]:
    zone = tzinfo(timezone_name)
    local = now.astimezone(zone)
    period = period.lower()
    if period in {"day", "daily", "today"}:
        start_date = local.date()
        end_date = start_date + timedelta(days=1)
        label = start_date.isoformat()
    elif period in {"week", "weekly"}:
        start_date = local.date() - timedelta(days=local.weekday())
        end_date = start_date + timedelta(days=7)
        label = f"{start_date.isoformat()} 至 {(end_date - timedelta(days=1)).isoformat()}"
    elif period in {"month", "monthly", "this_month"}:
        start_date = local.date().replace(day=1)
        end_date = date(
            start_date.year + (1 if start_date.month == 12 else 0),
            1 if start_date.month == 12 else start_date.month + 1,
            1,
        )
        label = f"{start_date.year}-{start_date.month:02d}"
    elif period in {"year", "yearly"}:
        start_date = date(local.year, 1, 1)
        end_date = date(local.year + 1, 1, 1)
        label = str(local.year)
    else:
        raise FinanceError("周期必须是 day、week、month 或 year。")
    return (
        datetime.combine(start_date, datetime.min.time(), zone),
        datetime.combine(end_date, datetime.min.time(), zone),
        label,
    )


def _minor_ceil(value: float) -> int:
    return max(0, math.ceil(value))


class ReportService:
    def __init__(self, storage: Storage, query_limit: int = 200):
        self.storage = storage
        self.query_limit = max(20, min(int(query_limit), 2000))

    def _window_rows(self, ledger_id: int, start: datetime, end: datetime) -> list[dict[str, Any]]:
        return self.storage.list_transactions(
            ledger_id,
            start_at=iso_utc(start.astimezone(timezone.utc)),
            end_at=iso_utc(end.astimezone(timezone.utc)),
            limit=self.query_limit,
        )

    def _facts(self, ledger: dict[str, Any], rows: list[dict[str, Any]], start: datetime, end: datetime, label: str, period: str) -> dict[str, Any]:
        precision = int(ledger["currency_precision"])
        income_rows = [row for row in rows if row["flow_type"] in {"income", "opening"}]
        expense_rows = [row for row in rows if row["flow_type"] == "expense"]
        income = sum(int(row["amount_minor"]) for row in income_rows)
        expense = sum(int(row["amount_minor"]) for row in expense_rows)
        deposits = sum(int(row["amount_minor"]) for row in rows if row["flow_type"] == "goal_deposit")
        withdrawals = sum(int(row["amount_minor"]) for row in rows if row["flow_type"] == "goal_withdraw")
        fixed_income = sum(int(row["amount_minor"]) for row in income_rows if row.get("recurring_rule_id"))
        fixed_expense = sum(int(row["amount_minor"]) for row in expense_rows if row.get("recurring_rule_id"))
        categories: dict[str, int] = defaultdict(int)
        for row in expense_rows:
            categories[row.get("category_name") or "其他"] += int(row["amount_minor"])
        category_items = [
            {
                "rank": index,
                "name": name,
                "amount_minor": amount,
                "percent": round(amount * 100 / expense, 1) if expense else 0,
            }
            for index, (name, amount) in enumerate(sorted(categories.items(), key=lambda item: item[1], reverse=True), 1)
        ]
        amounts = [int(row["amount_minor"]) for row in expense_rows]
        average_expense = sum(amounts) / len(amounts) if amounts else 0
        median_expense = median(amounts) if amounts else 0
        anomaly_threshold = max(100 * (10 ** precision), average_expense * 2, median_expense * 3)
        anomalies = [
            row for row in expense_rows if int(row["amount_minor"]) >= anomaly_threshold
        ]
        zone = tzinfo(ledger["timezone"])
        daily: dict[str, dict[str, int]] = defaultdict(lambda: {"income_minor": 0, "expense_minor": 0})
        for row in rows:
            day = datetime.fromisoformat(row["occurred_at"]).astimezone(zone).date().isoformat()
            if row["flow_type"] in {"income", "opening"}:
                daily[day]["income_minor"] += int(row["amount_minor"])
            elif row["flow_type"] == "expense":
                daily[day]["expense_minor"] += int(row["amount_minor"])
        daily_trend = [
            {"date": day, **values, "net_minor": values["income_minor"] - values["expense_minor"]}
            for day, values in sorted(daily.items())
        ]
        goals = self.storage.list_goals(int(ledger["id"]))
        now = utc_now()
        for goal in goals:
            target = int(goal["target_amount_minor"])
            current = int(goal["balance_minor"])
            goal["completion_percent"] = round(current * 100 / target, 1) if target else 0
            if goal.get("deadline"):
                try:
                    days = max(1, (date.fromisoformat(goal["deadline"]) - now.astimezone(zone).date()).days)
                    remaining = max(0, target - current)
                    goal["recommended_weekly_minor"] = _minor_ceil(remaining / (days / 7))
                    goal["recommended_monthly_minor"] = _minor_ceil(remaining / (days / 30.4375))
                except ValueError:
                    goal["recommended_weekly_minor"] = 0
                    goal["recommended_monthly_minor"] = 0
            else:
                goal["recommended_weekly_minor"] = 0
                goal["recommended_monthly_minor"] = 0
        spendable = self.storage.balance(int(ledger["id"]))
        end_at = iso_utc(end.astimezone(timezone.utc))
        closing_balance = (
            self.storage.balance_at(int(ledger["id"]), end_at)
            if end.astimezone(timezone.utc) <= utc_now()
            else spendable
        )
        goal_total = sum(int(goal["balance_minor"]) for goal in goals)
        return {
            "period": period,
            "label": label,
            "start_at": iso_utc(start.astimezone(timezone.utc)),
            "end_at": end_at,
            "currency": ledger["currency"],
            "precision": precision,
            "opening_balance_minor": self.storage.balance_at(int(ledger["id"]), iso_utc(start.astimezone(timezone.utc))),
            "balance_minor": spendable,
            "closing_balance_minor": closing_balance,
            "total_net_assets_minor": spendable + goal_total,
            "income_minor": income,
            "expense_minor": expense,
            "net_cashflow_minor": income - expense,
            "fixed_income_minor": fixed_income,
            "non_fixed_income_minor": income - fixed_income,
            "fixed_expense_minor": fixed_expense,
            "non_fixed_expense_minor": expense - fixed_expense,
            "goal_deposit_minor": deposits,
            "goal_withdraw_minor": withdrawals,
            "transaction_count": len(rows),
            "categories": category_items,
            "daily_trend": daily_trend,
            "large_expenses": anomalies,
            "anomaly_threshold_minor": int(anomaly_threshold),
            "goals": goals,
            "transactions": rows,
        }

    def build_window(
        self,
        ledger_id: int,
        start: datetime,
        end: datetime,
        label: str,
        period: str = "custom",
    ) -> dict[str, Any]:
        ledger = self.storage.get_ledger(ledger_id)
        rows = self._window_rows(ledger_id, start, end)
        report = self._facts(ledger, rows, start, end, label, period)
        duration = end - start
        previous_start = start - duration
        previous_rows = self._window_rows(ledger_id, previous_start, start)
        previous = self._facts(
            ledger,
            previous_rows,
            previous_start,
            start,
            f"上个{period}",
            f"previous_{period}",
        )
        report["previous"] = {
            "income_minor": previous["income_minor"],
            "expense_minor": previous["expense_minor"],
            "net_cashflow_minor": previous["net_cashflow_minor"],
        }
        report["change"] = {
            key: report[key] - previous[key]
            for key in ("income_minor", "expense_minor", "net_cashflow_minor")
        }
        report["late_adjustments"] = [
            row for row in report["transactions"] if row["created_at"] > report["end_at"]
        ]
        report["cashflow_risk"] = "negative_balance" if report["balance_minor"] < 0 else (
            "expense_exceeds_income" if report["expense_minor"] > report["income_minor"] else "normal"
        )
        return report

    def build(self, ledger_id: int, period: str = "month", now: datetime | None = None) -> dict[str, Any]:
        ledger = self.storage.get_ledger(ledger_id)
        now = now or utc_now()
        start, end, label = _period_bounds(period, now, ledger["timezone"])
        return self.build_window(ledger_id, start, end, label, period)

    def render(self, report: dict[str, Any], ai_analysis: str | None = None) -> str:
        precision = int(report["precision"])
        money = lambda value: format_amount(int(value), precision)
        lines = [
            f"📒 账本报告｜{report['label']}",
            f"流水：{report['transaction_count']} 笔",
            f"期初可花余额：{money(report['opening_balance_minor'])}",
            f"收入：{money(report['income_minor'])}（固定 {money(report['fixed_income_minor'])}）",
            f"支出：{money(report['expense_minor'])}（固定 {money(report['fixed_expense_minor'])}）",
            f"净现金流：{money(report['net_cashflow_minor'])}",
            f"期末可花余额：{money(report['closing_balance_minor'])}",
        ]
        if report["closing_balance_minor"] != report["balance_minor"]:
            lines.append(f"当前可花余额：{money(report['balance_minor'])}")
        lines.extend([
            f"总净资产：{money(report['total_net_assets_minor'])}",
        ])
        if report["categories"]:
            lines.append("支出分类排名：")
            for item in report["categories"][:8]:
                lines.append(f"{item['rank']}. {item['name']}：{money(item['amount_minor'])}（{item['percent']:.1f}%）")
        if report["large_expenses"]:
            lines.append("大额/异常支出：")
            for row in report["large_expenses"][:5]:
                lines.append(f"- #{row['id']} {money(row['amount_minor'])} {row.get('category_name') or '其他'} {row.get('note') or ''}")
        if report["goals"]:
            lines.append("攒钱目标：")
            for goal in report["goals"]:
                target = int(goal["target_amount_minor"])
                current = int(goal["balance_minor"])
                lines.append(
                    f"- {goal['name']}：{money(current)}/{money(target)}（{goal['completion_percent']:.1f}%）"
                    + (f"，建议每周 {money(goal['recommended_weekly_minor'])}" if goal.get("recommended_weekly_minor") else "")
                )
        if report["change"]["expense_minor"] > 0:
            lines.append(f"相比上一周期，支出增加 {money(report['change']['expense_minor'])}。")
        if report["cashflow_risk"] == "negative_balance":
            lines.append("⚠️ 当前可花余额为负，请优先检查现金流。")
        elif report["cashflow_risk"] == "expense_exceeds_income":
            lines.append("⚠️ 本周期支出超过收入，建议优先压缩非固定支出。")
        else:
            lines.append("建议：继续保持记录，并按分类排名调整下一周期预算。")
        if report["late_adjustments"]:
            lines.append(f"补录调整：{len(report['late_adjustments'])} 笔流水将在后续周期继续体现。")
        if ai_analysis:
            lines.extend(["", "🤖 AI 分析：", ai_analysis.strip()])
        return "\n".join(lines)
