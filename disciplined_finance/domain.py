from __future__ import annotations

import calendar
import re
import unicodedata
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from zoneinfo import ZoneInfo

DEFAULT_CURRENCY = "CNY"
DEFAULT_TIMEZONE = "Asia/Shanghai"
MAX_AMOUNT_MINOR = 10**14


class FinanceError(ValueError):
    """Expected user-facing validation or business-rule error."""


def normalize_integral(
    value: object,
    *,
    name: str,
    minimum: int | None = None,
    maximum: int | None = None,
    optional: bool = False,
    sentinel: int | None = None,
) -> int | None:
    """Normalize integer-like tool input without silently truncating values."""
    if value is None or (isinstance(value, str) and not value.strip()):
        if optional:
            return None
        raise FinanceError(f"{name}必须是整数。")
    if isinstance(value, bool):
        raise FinanceError(f"{name}必须是整数。")
    try:
        parsed = Decimal(str(value).strip() if isinstance(value, str) else str(value))
    except (InvalidOperation, ValueError) as exc:
        raise FinanceError(f"{name}必须是整数。") from exc
    if not parsed.is_finite() or parsed != parsed.to_integral_value():
        raise FinanceError(f"{name}必须是整数。")
    result = int(parsed)
    if sentinel is not None and result == sentinel:
        return None
    if minimum is not None and result < minimum:
        raise FinanceError(f"{name}不能小于 {minimum}。")
    if maximum is not None and result > maximum:
        raise FinanceError(f"{name}不能大于 {maximum}。")
    return result


def normalize_text(value: str) -> str:
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = re.sub(r"[\s\u3000]+", " ", value).strip().casefold()
    return value


def parse_amount(value: str | int | Decimal, precision: int = 2) -> int:
    """Parse a decimal amount into integer minor units without float arithmetic."""
    raw = str(value).strip()
    if not raw or raw.startswith("-"):
        raise FinanceError("金额必须是非负数。")
    try:
        decimal_value = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise FinanceError("金额格式无效，请使用例如 35 或 35.50。") from exc
    if not decimal_value.is_finite() or decimal_value < 0:
        raise FinanceError("金额必须是有限的非负数。")
    quantum = Decimal(1).scaleb(-precision)
    rounded = decimal_value.quantize(quantum, rounding=ROUND_HALF_UP)
    if rounded != decimal_value:
        raise FinanceError(f"金额最多只能有 {precision} 位小数。")
    minor = int(rounded * (10**precision))
    if minor > MAX_AMOUNT_MINOR:
        raise FinanceError("金额超过允许上限。")
    return minor


def format_amount(minor: int, precision: int = 2, symbol: str = "¥") -> str:
    sign = "-" if minor < 0 else ""
    absolute = abs(int(minor))
    if precision == 0:
        return f"{sign}{symbol}{absolute}"
    base = 10**precision
    whole, fraction = divmod(absolute, base)
    return f"{sign}{symbol}{whole}.{fraction:0{precision}d}"


def tzinfo(name: str | None) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except Exception as exc:
        raise FinanceError(f"不支持的时区：{name}") from exc


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_utc(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat(timespec="seconds")


def parse_datetime(value: str | None, timezone_name: str = DEFAULT_TIMEZONE) -> datetime:
    if not value:
        return utc_now()
    text = unicodedata.normalize("NFKC", value.strip())
    if text in {"现在", "刚才", "now"}:
        return utc_now()
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise FinanceError("时间格式无效，请使用 YYYY-MM-DD 或 ISO 时间。") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tzinfo(timezone_name))
    return parsed.astimezone(timezone.utc)


def local_date(value: datetime, timezone_name: str = DEFAULT_TIMEZONE) -> date:
    return value.astimezone(tzinfo(timezone_name)).date()


def parse_time(value: str) -> time:
    try:
        hour, minute = value.strip().split(":", 1)
        result = time(int(hour), int(minute))
    except (ValueError, TypeError) as exc:
        raise FinanceError("时间必须是 HH:MM 格式。") from exc
    return result


def clamp_month_day(year: int, month: int, day: int) -> date:
    return date(year, month, min(day, calendar.monthrange(year, month)[1]))


def next_recurring_datetime(
    after_local: datetime,
    frequency: str,
    run_time: time,
    *,
    weekday: int | None = None,
    day_of_month: int | None = None,
    month: int | None = None,
    day: int | None = None,
) -> datetime:
    """Return the next local scheduled instant after the given local instant."""
    frequency = frequency.lower()
    if frequency == "weekly" and weekday is not None:
        weekday = normalize_integral(weekday, name="weekday", minimum=0, maximum=6)
    if frequency == "monthly" and day_of_month is not None:
        day_of_month = normalize_integral(day_of_month, name="day_of_month", minimum=1, maximum=31)
    if frequency == "yearly":
        if month is not None:
            month = normalize_integral(month, name="month", minimum=1, maximum=12)
        if day is not None:
            day = normalize_integral(day, name="day", minimum=1, maximum=31)
    candidate_date: date
    if frequency == "daily":
        candidate_date = after_local.date()
        candidate = datetime.combine(candidate_date, run_time, after_local.tzinfo)
        if candidate <= after_local:
            candidate += timedelta(days=1)
        return candidate
    if frequency == "weekly":
        target = weekday if weekday is not None else after_local.weekday()
        delta = (target - after_local.weekday()) % 7
        candidate_date = after_local.date() + timedelta(days=delta)
        candidate = datetime.combine(candidate_date, run_time, after_local.tzinfo)
        if candidate <= after_local:
            candidate += timedelta(days=7)
        return candidate
    if frequency == "monthly":
        target_day = day_of_month or after_local.day
        year, month_value = after_local.year, after_local.month
        for _ in range(24):
            candidate_date = clamp_month_day(year, month_value, target_day)
            candidate = datetime.combine(candidate_date, run_time, after_local.tzinfo)
            if candidate > after_local:
                return candidate
            month_value += 1
            if month_value == 13:
                year, month_value = year + 1, 1
        raise FinanceError("无法计算下一次月度执行时间。")
    if frequency == "yearly":
        target_month, target_day = month or after_local.month, day or after_local.day
        for year in range(after_local.year, after_local.year + 8):
            candidate_date = clamp_month_day(year, target_month, target_day)
            candidate = datetime.combine(candidate_date, run_time, after_local.tzinfo)
            if candidate > after_local:
                return candidate
        raise FinanceError("无法计算下一次年度执行时间。")
    raise FinanceError("频率必须是 daily、weekly、monthly 或 yearly。")

