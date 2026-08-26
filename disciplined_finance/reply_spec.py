"""Structured business reply envelope and missing-field specification.

Pure logic with no AstrBot imports so it can be unit-tested on the host.

Envelope format::

    【账本】<事件>
    字段：值
    ...
    状态：<STATUS>

Lifecycle replies (awaiting input, pending confirm, confirmed, cancelled,
rejected) use the full envelope with a machine-readable status line.  Query
replies only carry the header prefix so business text stays distinguishable
from casual chat while remaining compact.
"""

from __future__ import annotations

from typing import Any

HEADER = "【账本】"

# Machine-readable lifecycle states.
AWAITING_INPUT = "AWAITING_INPUT"
PENDING_CONFIRM = "PENDING_CONFIRM"
CONFIRMED = "CONFIRMED"
CANCELLED = "CANCELLED"
REJECTED = "REJECTED"
ERROR = "ERROR"

ACTION_LABELS: dict[str, str] = {
    "reversal": "撤销流水",
    "settings_change": "修改账本设置",
    "report_subscription": "修改定时报告",
    "category_change": "修改分类",
    "goal_create": "创建攒钱目标",
    "goal_transfer": "目标资金转账",
    "goal_change": "修改攒钱目标",
    "recurring_create": "创建固定收支规则",
    "recurring_change": "修改固定收支规则",
}

FIELD_LABELS: dict[str, str] = {
    "transaction_id": "流水ID",
    "goal_id": "目标编号",
    "rule_id": "规则编号",
    "category_id": "分类编号",
    "target_id": "合并目标分类",
    "direction": "转账方向",
    "action": "动作",
    "amount": "金额",
    "target_amount": "目标金额",
    "name": "名称",
    "flow_type": "类型",
    "frequency": "频率",
    "time_local": "时间",
    "weekday": "星期",
    "day_of_month": "每月日期",
    "month": "月份",
    "day": "日期",
    "category": "分类",
    "note": "备注",
    "currency": "币种",
    "timezone": "时区",
    "deadline": "截止日期",
    "priority": "优先级",
    "start_date": "开始日期",
    "end_date": "结束日期",
    "fields": "修改项",
    "text": "流水描述",
}

# Question asked for each missing field.  (label, question)
FIELD_PROMPTS: dict[str, tuple[str, str]] = {
    "flow_type": ("方向", "收入还是支出？回复“收入”或“支出”"),
    "amount": ("金额", "金额是多少？例如 30 或 30.50"),
    "frequency": ("频率", "周期是每天、每周、每月还是每年？回复“每天/每周/每月/每年”"),
    "weekday": ("星期", "每周星期几发生？周一为 0，例如回复“每月…”或“weekday=0”"),
    "day_of_month": ("每月日期", "每月几号发生？例如回复“25号”或“day_of_month=25”"),
    "month": ("月份", "每年几月发生？例如回复“3”或“month=3”"),
    "day": ("日期", "每年几号发生？例如回复“1”或“day=1”"),
    "name": ("名称", "名称是什么？例如“电脑”"),
    "target_amount": ("目标金额", "目标金额是多少？例如 2000"),
    "goal_id": ("目标编号", "目标编号是多少？例如“goal_id=1”"),
    "direction": ("转账方向", "存入还是取回？回复“deposit/存入”或“withdraw/取回”"),
    "category_id": ("分类编号", "分类编号是多少？例如“category_id=3”"),
    "target_id": ("合并目标分类", "合并到哪个分类？例如“target_id=2”"),
    "currency": ("币种", "币种代码是什么？例如 CNY 或 USD"),
    "timezone": ("时区", "时区是什么？例如 Asia/Shanghai"),
    "report_frequency": ("报告频率", "报告频率是 day、week 还是 month？"),
    "action": ("动作", "动作是什么？例如 subscribe、update、unsubscribe"),
    "fields": ("修改项", "要修改哪些字段？例如“amount=30”或“day_of_month=25”"),
    "transaction_id": ("流水", "要操作哪笔流水？提供流水ID或描述（如“刚才那笔午饭”）"),
}

INTERNAL_FIELDS = {"missing", "fields", "unified_msg_origin", "request_key", "action_type"}


def _present(payload: dict[str, Any], field: str) -> bool:
    value = payload.get(field)
    if value is None:
        return False
    return not (isinstance(value, str) and not value.strip())


def envelope(title: str, items: list[tuple[str, str]], status: str, example: str = "") -> str:
    """Build a structured 【账本】 reply with a machine-readable status line."""
    lines = [f"{HEADER}{title}"]
    for key, value in items:
        lines.append(f"{key}：{value}")
    if example:
        lines.append(f"示例：{example}")
    lines.append(f"状态：{status}")
    return "\n".join(lines)


def missing_fields(action_type: str, payload: dict[str, Any]) -> list[str]:
    """Return field names that are required for this action but still missing."""
    missing: list[str] = []

    def need(field: str) -> None:
        if not _present(payload, field):
            missing.append(field)

    if action_type == "recurring_create":
        need("flow_type")
        need("amount")
        need("frequency")
        frequency = str(payload.get("frequency") or "").lower()
        if frequency:
            if frequency == "weekly":
                need("weekday")
            elif frequency == "monthly":
                need("day_of_month")
            elif frequency == "yearly":
                need("month")
                need("day")
    elif action_type == "recurring_change":
        need("rule_id")
        action = str(payload.get("action") or "")
        if action == "edit":
            need("fields")
    elif action_type == "goal_create":
        need("name")
        need("target_amount")
    elif action_type == "goal_transfer":
        need("goal_id")
        need("amount")
        need("direction")
    elif action_type == "goal_change":
        need("goal_id")
        if str(payload.get("action") or "") == "edit":
            changed = {
                field
                for field in ("name", "target_amount", "deadline", "priority", "fields")
                if payload.get(field) not in (None, "")
            }
            if not changed:
                missing.append("fields")
    elif action_type == "category_change":
        need("category_id")
        action = str(payload.get("action") or "")
        if action == "rename":
            need("name")
        elif action == "merge":
            need("target_id")
    elif action_type == "settings_change":
        if not _present(payload, "currency") and not _present(payload, "timezone"):
            missing.append("currency")
            missing.append("timezone")
    elif action_type == "report_subscription":
        need("frequency")
        need("action")
    elif action_type == "reversal":
        if not payload.get("transaction_id") and not str(payload.get("text") or "").strip():
            missing.append("transaction_id")
    return missing


def _field_prompt(action_type: str, field: str) -> tuple[str, str]:
    if action_type == "report_subscription" and field == "frequency":
        return FIELD_PROMPTS["report_frequency"]
    if action_type == "reversal" and field == "transaction_id":
        return FIELD_PROMPTS["transaction_id"]
    return FIELD_PROMPTS.get(field, (FIELD_LABELS.get(field, field), f"请提供 {field}"))


def awaiting_reply(action_type: str, payload: dict[str, Any]) -> str:
    """Structured question listing every missing required field."""
    missing = missing_fields(action_type, payload)
    if not missing:
        raise ValueError("awaiting_reply called with no missing fields")
    items = [("操作", ACTION_LABELS.get(action_type, action_type))]
    for key in ("flow_type", "amount", "frequency", "time_local", "category", "name",
                "target_amount", "goal_id", "rule_id", "category_id", "direction",
                "currency", "timezone", "action"):
        value = payload.get(key)
        if key not in missing and value not in (None, ""):
            items.append((FIELD_LABELS.get(key, key), str(value)))
    missing_text = "、".join(
        f"{field}（{_field_prompt(action_type, field)[0]}）" for field in missing
    )
    questions = "；".join(_field_prompt(action_type, field)[1] for field in missing)
    items.append(("缺失", missing_text))
    items.append(("说明", f"请补充：{questions}"))
    return envelope(
        "待补充参数",
        items,
        AWAITING_INPUT,
        example="直接回复数值，或使用 /finance modify 字段=值 补充；回复“取消”放弃本次操作",
    )


def pending_reply(action_type: str, summary: str, hint: str = "") -> str:
    """Structured pending-confirmation reply after parameters are complete."""
    items = [("操作", summary)]
    if hint:
        items.append(("提示", hint))
    else:
        items.append(("提示", "回复“确认/取消/修改”；有多项待确认时请用序号或动作关键词"))
    return envelope("待确认", items, PENDING_CONFIRM)


def confirmed_reply(title: str, detail: str) -> str:
    """Structured confirmation of an executed action."""
    return envelope(title, [("详情", detail)], CONFIRMED)


def cancelled_reply(summary: str) -> str:
    """Structured cancellation notice."""
    return envelope("已取消", [("操作", summary)], CANCELLED)


def rejected_reply(action_label: str, reason: str) -> str:
    """Structured rejection for invalid input that changed nothing."""
    return envelope("操作失败", [("操作", action_label), ("原因", reason)], REJECTED)


def query_prefix(text: str) -> str:
    """Prefix a compact query reply with the business header."""
    return f"{HEADER}{text}"