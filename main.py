from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import re
import shlex
from datetime import date
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, register
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.category_service import (
    CategoryService,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.domain import (
    FinanceError,
    format_amount,
    iso_utc,
    next_recurring_datetime,
    normalize_integral,
    parse_amount,
    parse_time,
    tzinfo,
    utc_now,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.goal_service import (
    GoalService,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.ledger_service import (
    LedgerService,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.recurring_service import (
    RecurringService,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.reply_spec import (
    ACTION_LABELS,
    awaiting_reply,
    envelope,
    missing_fields,
    pending_reply,
    query_prefix,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.report_service import (
    ReportService,
    _period_bounds,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.scheduler import (
    FinanceScheduler,
)
from data.plugins.astrbot_plugin_disciplined_finance.disciplined_finance.storage import (
    Storage,
)

PLUGIN_NAME = "astrbot_plugin_disciplined_finance"


@register(
    PLUGIN_NAME,
    "LiuJuan",
    "私聊记账、固定收支、攒钱目标与定时报告。",
    "0.1.0",
)
class DisciplinedFinancePlugin(Star):
    def __init__(self, context: Context):
        super().__init__(context)
        self.context = context
        self.storage: Storage | None = None
        self.ledger_service: LedgerService | None = None
        self.category_service: CategoryService | None = None
        self.goal_service: GoalService | None = None
        self.recurring_service: RecurringService | None = None
        self.report_service: ReportService | None = None
        self.scheduler: FinanceScheduler | None = None
        self.config: dict[str, Any] = {}
        self.ai_timeout_seconds = 10
        self.ai_batch_size = 20
        self.chart_enabled = True
        self.query_limit = 200
        self.pending_action_ttl_minutes = 10

    async def initialize(self):
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        config = self.context.get_config() or {}
        self.config = dict(config)
        self.ai_timeout_seconds = max(1, int(config.get("ai_timeout_seconds", 10)))
        self.ai_batch_size = max(1, min(int(config.get("ai_batch_size", 20)), 100))
        self.chart_enabled = bool(config.get("chart_enabled", True))
        self.query_limit = max(20, min(int(config.get("query_limit", 200)), 2000))
        ttl_value = config.get("pending_action_ttl_minutes", config.get("confirmation_ttl_minutes", 10))
        self.pending_action_ttl_minutes = int(
            normalize_integral(ttl_value, name="待确认有效期", minimum=1) or 10
        )
        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        self.storage = Storage(data_dir / "ledger.sqlite3")
        self.ledger_service = LedgerService(self.storage)
        self.category_service = CategoryService(self.storage)
        self.goal_service = GoalService(self.storage)
        self.recurring_service = RecurringService(self.storage, self.ledger_service)
        self.report_service = ReportService(self.storage, query_limit=self.query_limit)
        self.scheduler = FinanceScheduler(
            self.storage,
            self.ledger_service,
            self.report_service,
            interval_seconds=int(config.get("scheduler_interval_seconds", 5)),
            report_sender=self._send_scheduled_report,
            report_analyzer=self._ai_report_analysis,
            chart_renderer=self._render_report_chart,
        )
        self.scheduler.start()
        logger.info("Disciplined finance plugin initialized at %s", data_dir)

    async def terminate(self):
        if self.scheduler:
            await self.scheduler.stop()
        if self.storage:
            self.storage.close()
        self.scheduler = None
        self.storage = None

    def _services(self) -> tuple[Storage, LedgerService, CategoryService, GoalService, RecurringService, ReportService]:
        if not all((self.storage, self.ledger_service, self.category_service, self.goal_service, self.recurring_service, self.report_service)):
            raise FinanceError("插件尚未初始化。")
        return (
            self.storage,
            self.ledger_service,
            self.category_service,
            self.goal_service,
            self.recurring_service,
            self.report_service,
        )

    @staticmethod
    def _is_private(event: AstrMessageEvent) -> bool:
        try:
            group_id = event.get_group_id()
            if group_id:
                return False
        except (AttributeError, TypeError, ValueError):
            pass
        message_obj = getattr(event, "message_obj", None)
        message_type = getattr(message_obj, "message_type", None)
        return message_type in {None, "private"}

    def _identity(self, event: AstrMessageEvent) -> tuple[str, str]:
        platform = "unknown"
        for method_name in ("get_platform_name", "get_platform_id"):
            method = getattr(event, method_name, None)
            if method:
                try:
                    platform = str(method())
                    break
                except (AttributeError, TypeError, ValueError):
                    pass
        sender = str(event.get_sender_id())
        return platform, sender

    def _message_idempotency_key(self, event: AstrMessageEvent, operation: dict[str, Any]) -> str | None:
        message_obj = getattr(event, "message_obj", None)
        message_id = getattr(message_obj, "message_id", None)
        if message_id in (None, ""):
            return None
        platform, sender = self._identity(event)
        normalized = json.dumps(operation, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:16]
        return f"message:{platform}:{sender}:{message_id}:{digest}"

    def _private_error(self) -> str:
        return "账本功能只允许私聊使用，群聊请求不会读取账本。"

    def _ensure_private(self, event: AstrMessageEvent) -> None:
        if not self._is_private(event):
            raise FinanceError(self._private_error())

    @staticmethod
    def _fields(parts: list[str]) -> dict[str, str]:
        fields: dict[str, str] = {}
        for part in parts:
            part = part.replace("＝", "=").replace("：", ":")
            if "=" in part:
                key, value = part.split("=", 1)
            elif ":" in part:
                key, value = part.split(":", 1)
            else:
                continue
            key, value = key.strip().lower(), value.strip()
            if key in fields:
                raise FinanceError(f"重复参数：{key}")
            fields[key] = value
        return fields

    def _ledger_id(self, event: AstrMessageEvent) -> int:
        _storage, ledger_service, *_ = self._services()
        platform, sender = self._identity(event)
        return int(ledger_service.ledger(platform, sender)["id"])

    def _session_origin(self, event: AstrMessageEvent) -> str:
        origin = getattr(event, "unified_msg_origin", None)
        if origin:
            return str(origin)
        platform, sender = self._identity(event)
        return f"{platform}:{sender}"

    @staticmethod
    def _integral(
        value: object,
        name: str,
        *,
        minimum: int | None = None,
        maximum: int | None = None,
        optional: bool = False,
        sentinel: int | None = None,
    ) -> int | None:
        return normalize_integral(
            value,
            name=name,
            minimum=minimum,
            maximum=maximum,
            optional=optional,
            sentinel=sentinel,
        )

    def _pending_summary(self, action_type: str, payload: dict[str, Any]) -> str:
        details: list[str] = []
        for key in ("transaction_id", "goal_id", "rule_id", "category_id"):
            if payload.get(key) not in (None, ""):
                details.append(f"{key}={payload[key]}")
        for key, label in (("direction", "方向"), ("action", "动作"), ("amount", "金额"), ("target_amount", "目标金额"), ("name", "名称"), ("flow_type", "类型"), ("frequency", "频率"), ("time_local", "时间"), ("weekday", "星期"), ("day_of_month", "每月日期"), ("month", "月份"), ("day", "日期"), ("currency", "币种"), ("timezone", "时区")):
            if payload.get(key) not in (None, ""):
                details.append(f"{label}={payload[key]}")
        changed_fields = payload.get("fields")
        if isinstance(changed_fields, dict):
            rendered = "，".join(
                f"{key}={value}"
                for key, value in changed_fields.items()
                if value not in (None, "")
            )
            if rendered:
                details.append(f"变更={rendered}")
        summary = ACTION_LABELS.get(action_type, action_type)
        return summary + ("（" + "，".join(details) + "）" if details else "")

    def _pending_reply(self, action_type: str, payload: dict[str, Any]) -> str:
        return pending_reply(action_type, self._pending_summary(action_type, payload))

    def _awaiting_reply(self, action_type: str, payload: dict[str, Any]) -> str:
        return envelope(
            "待补充参数",
            [("操作", ACTION_LABELS.get(action_type, action_type)), ("说明", "参数未齐全，请继续补充")],
            "AWAITING_INPUT",
        ) + "\n缺失：" + "、".join(missing_fields(action_type, payload))

    def _ensure_awaiting(
        self,
        event: AstrMessageEvent,
        action_type: str,
        payload: dict[str, Any],
        *,
        request_key: str | None = None,
    ) -> str | None:
        """Suspend as awaiting_input when required fields are missing; None if complete."""
        if not missing_fields(action_type, payload):
            return None
        storage, *_ = self._services()
        storage.pending(
            self._ledger_id(event),
            action_type,
            payload,
            self.pending_action_ttl_minutes,
            session_origin=self._session_origin(event),
            summary=f"待补充参数：{self._pending_summary(action_type, payload)}",
            request_key=request_key,
            status="awaiting_input",
        )
        return awaiting_reply(action_type, payload)

    def _rejected(self, action_label: str, reason: str) -> str:
        return envelope("操作失败", [("操作", action_label), ("原因", reason)], "REJECTED")

    def _error_reply(self) -> str:
        return envelope("操作失败", [("原因", "内部错误，请稍后重试；详细信息已记录到日志。")], "ERROR")

    def _create_pending(
        self,
        event: AstrMessageEvent,
        action_type: str,
        payload: dict[str, Any],
        *,
        summary: str = "",
        request_key: str | None = None,
    ) -> dict[str, Any]:
        storage, *_ = self._services()
        return storage.pending(
            self._ledger_id(event),
            action_type,
            payload,
            self.pending_action_ttl_minutes,
            session_origin=self._session_origin(event),
            summary=summary or self._pending_summary(action_type, payload),
            request_key=request_key,
        )

    def _pending_list_text(self, rows: list[dict[str, Any]]) -> str:
        return "\n".join(
            f"{index}. {row.get('summary') or self._pending_summary(row['action_type'], json.loads(row['payload_json']))}"
            for index, row in enumerate(rows, 1)
        )

    def _resolve_pending(
        self,
        event: AstrMessageEvent,
        target: object = None,
        *,
        include_confirmed: bool = False,
    ) -> dict[str, Any]:
        storage, *_ = self._services()
        ledger_id = self._ledger_id(event)
        session_origin = self._session_origin(event)
        rows = storage.list_pending(ledger_id, session_origin)
        confirmed_only = False
        if not rows and include_confirmed:
            rows = [
                {key: row[key] for key in row}
                for row in storage.connection.execute(
                    """SELECT * FROM pending_actions
                       WHERE ledger_id=? AND session_origin=? AND status='confirmed' AND result_text IS NOT NULL
                       ORDER BY id DESC LIMIT 20""",
                    (ledger_id, session_origin),
                ).fetchall()
            ]
            confirmed_only = True
        if not rows:
            raise FinanceError("当前会话没有待确认操作。")
        if target is None or (isinstance(target, str) and not target.strip()):
            if len(rows) == 1 or confirmed_only:
                return rows[0]
            raise FinanceError("当前会话有多项待确认操作，请发送序号或动作关键词选择：\n" + self._pending_list_text(rows))
        text = str(target).strip()
        try:
            index = self._integral(text, "选择序号", minimum=1, maximum=len(rows))
        except FinanceError:
            index = None
        if index is not None:
            return rows[index - 1]
        matches = [
            row
            for row in rows
            if row["action_type"].casefold() == text.casefold()
            or text.casefold() in str(row.get("summary", "")).casefold()
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            raise FinanceError("动作关键词匹配到多项操作，请改用序号：\n" + self._pending_list_text(matches))
        raise FinanceError("没有匹配的待确认操作，请发送序号或动作关键词。\n" + self._pending_list_text(rows))

    @staticmethod
    def _looks_like_legacy_reference(value: object) -> bool:
        text = str(value or "").strip()
        if not text or text.casefold() in {
            "reversal", "settings_change", "report_subscription", "category_change",
            "goal_create", "goal_transfer", "goal_change", "recurring_create", "recurring_change",
        }:
            return False
        if len(text) < 12 or len(text) > 64:
            return False
        return bool(re.fullmatch(r"[A-Za-z0-9_-]+", text)) and not text.isdigit()

    def _pending_reply(self, action_type: str, payload: dict[str, Any]) -> str:
        return f"待确认：{self._pending_summary(action_type, payload)}。回复确认/取消/修改。"

    @staticmethod
    def _validate_date(value: object, name: str = "日期") -> str | None:
        if value in (None, ""):
            return None
        text = str(value).strip()
        try:
            date.fromisoformat(text)
        except ValueError as exc:
            raise FinanceError(f"{name}必须是 YYYY-MM-DD。") from exc
        return text

    def _validate_recurring_payload(self, ledger_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        storage, *_ = self._services()
        ledger = storage.get_ledger(ledger_id)
        result = dict(payload)
        frequency = str(result.get("frequency", "")).lower()
        if frequency not in {"daily", "weekly", "monthly", "yearly"}:
            raise FinanceError("frequency 必须是 daily、weekly、monthly 或 yearly。")
        result["frequency"] = frequency
        if result.get("flow_type") not in {"income", "expense"}:
            raise FinanceError("固定收支方向必须是 income 或 expense。")
        parse_amount(str(result.get("amount", "")), int(ledger["currency_precision"]))
        if result.get("category_id") not in (None, ""):
            result["category_id"] = self._integral(result.get("category_id"), "category_id", minimum=1)
        else:
            result["category"] = str(result.get("category") or "其他")
        result["time_local"] = str(result.get("time_local") or "22:00")
        parse_time(result["time_local"])
        for key, minimum, maximum in (
            ("weekday", 0, 6),
            ("day_of_month", 1, 31),
            ("month", 1, 12),
            ("day", 1, 31),
        ):
            result[key] = self._integral(
                result.get(key), key, minimum=minimum, maximum=maximum, optional=True
            )
        if frequency == "weekly" and result["weekday"] is None:
            raise FinanceError("每周固定收支必须提供 weekday。")
        if frequency == "monthly" and result["day_of_month"] is None:
            raise FinanceError("每月固定收支必须提供 day_of_month。")
        if frequency == "yearly" and (result["month"] is None or result["day"] is None):
            raise FinanceError("每年固定收支必须同时提供 month 和 day。")
        result["timezone_name"] = str(result.get("timezone_name") or ledger["timezone"])
        tzinfo(result["timezone_name"])
        result["start_date"] = self._validate_date(result.get("start_date"), "开始日期")
        result["end_date"] = self._validate_date(result.get("end_date"), "结束日期")
        return result

    def _report_subscription_payload(
        self,
        event: AstrMessageEvent,
        frequency: str,
        action: str,
        time_local: object = "",
        weekday: object = "",
    ) -> dict[str, Any]:
        if frequency not in {"day", "week", "month"}:
            raise FinanceError("报告频率必须是 day、week 或 month。")
        if action not in {"subscribe", "update", "unsubscribe"}:
            raise FinanceError("报告动作必须是 subscribe、update 或 unsubscribe。")
        storage, *_ = self._services()
        ledger_id = self._ledger_id(event)
        existing_row = storage.connection.execute(
            "SELECT * FROM report_subscriptions WHERE ledger_id=? AND frequency=?",
            (ledger_id, frequency),
        ).fetchone()
        existing = (
            {key: existing_row[key] for key in existing_row}
            if existing_row
            else None
        )
        if action == "update" and (not existing or not existing.get("enabled")):
            raise FinanceError("该频率尚未订阅，不能修改；请先订阅。")
        if action == "unsubscribe":
            return {
                "frequency": frequency,
                "action": action,
                "time_local": str(existing.get("time_local") if existing else "22:00"),
                "weekday": existing.get("weekday") if existing else 6,
                "unified_msg_origin": self._session_origin(event),
            }
        effective_time = str(time_local or (existing.get("time_local") if action == "update" and existing else "22:00"))
        parse_time(effective_time)
        raw_weekday = weekday
        if raw_weekday in (None, ""):
            raw_weekday = existing.get("weekday") if action == "update" and existing else 6
        normalized_weekday = self._integral(raw_weekday, "weekday", minimum=0, maximum=6)
        return {
            "frequency": frequency,
            "action": action,
            "time_local": effective_time,
            "weekday": normalized_weekday,
            "unified_msg_origin": self._session_origin(event),
        }

    def _format(self, ledger_id: int, minor: int) -> str:
        storage, *_ = self._services()
        ledger = storage.get_ledger(ledger_id)
        return format_amount(minor, int(ledger["currency_precision"]))

    async def _send_scheduled_report(self, subscription: dict[str, Any], text: str, chart: str | None = None) -> None:
        try:
            from astrbot.api.event import MessageChain

            chain = MessageChain().message(text)
            if chart:
                if chart.startswith(("http://", "https://")):
                    chain.url_image(chart)
                else:
                    chain.file_image(chart)
            await self.context.send_message(subscription["unified_msg_origin"], chain)
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send scheduled finance report")

    async def _ai_report_analysis(self, report: dict[str, Any]) -> str | None:
        """Use the configured AstrBot provider for explanation only; all facts remain plugin-calculated."""
        try:
            umo = str(report.get("unified_msg_origin") or "")
            if not umo:
                return None
            provider_id = await self.context.get_current_chat_provider_id(umo=umo)
            transactions = report.get("transactions", [])
            chunks = [transactions[index:index + self.ai_batch_size] for index in range(0, len(transactions), self.ai_batch_size)] or [[]]
            analyses: list[str] = []
            for chunk in chunks:
                prompt = (
                    "你是个人现金流分析助手。只根据下方插件已经计算的事实给出简短中文建议，"
                    "不要重新计算金额，不提供投资、证券、税务、借贷建议。\n"
                    f"报告事实：{json.dumps({k: v for k, v in report.items() if k not in {'transactions', 'previous'}}, ensure_ascii=False)}\n"
                    f"流水明细批次：{json.dumps(chunk, ensure_ascii=False)}"
                )
                response = await asyncio.wait_for(
                    self.context.llm_generate(chat_provider_id=provider_id, prompt=prompt),
                    timeout=self.ai_timeout_seconds,
                )
                text = str(getattr(response, "completion_text", "") or "").strip()
                if text:
                    analyses.append(text)
            if len(analyses) <= 1:
                return analyses[0] if analyses else None
            synthesis_prompt = (
                "请把以下分批现金流分析合并成一段简短中文建议，只谈消费习惯、现金流和储蓄节奏，"
                "不要新增金额或提供投资、税务、借贷建议：\n" + "\n---\n".join(analyses)
            )
            response = await asyncio.wait_for(
                self.context.llm_generate(chat_provider_id=provider_id, prompt=synthesis_prompt),
                timeout=self.ai_timeout_seconds,
            )
            return str(getattr(response, "completion_text", "") or "").strip() or None
        except Exception as exc:  # noqa: BLE001
            logger.warning("Finance AI report analysis unavailable: %s", exc)
            return None

    async def _render_report_chart(self, report: dict[str, Any]) -> str | None:
        if not self.chart_enabled:
            return None
        template = """
        <div style="font-family:system-ui;padding:28px;color:#223;background:#fff;width:760px">
          <h1>账本报告｜{{ label }}</h1>
          <p>收入 {{ income }} · 支出 {{ expense }} · 净现金流 {{ net }}</p>
          <h2>支出分类</h2>
          {% for item in categories %}<div style="margin:8px 0"><span style="display:inline-block;width:90px">{{ item.name }}</span><b style="display:inline-block;background:#4f8cff;color:white;padding:5px;width:{{ item.width }}%">{{ item.percent }}%</b></div>{% endfor %}
          <h2>每日净现金流</h2>
          {% for item in daily_trend %}<div style="margin:4px 0;font-size:12px">{{ item.date }}：{{ item.net_minor }}</div>{% endfor %}
        </div>
        """
        maximum = max((int(item["amount_minor"]) for item in report.get("categories", [])), default=1)
        categories = [
            {**item, "width": max(2, int(int(item["amount_minor"]) / maximum * 100))}
            for item in report.get("categories", [])[:10]
        ]
        data = {
            "label": report["label"],
            "income": format_amount(int(report["income_minor"]), int(report["precision"])),
            "expense": format_amount(int(report["expense_minor"]), int(report["precision"])),
            "net": format_amount(int(report["net_cashflow_minor"]), int(report["precision"])),
            "categories": categories,
            "daily_trend": report.get("daily_trend", [])[:31],
        }
        return str(await self.html_render(template, data, options={"type": "png", "full_page": True}))

    async def _render_report(self, event: AstrMessageEvent, report: dict[str, Any]) -> tuple[str, str | None]:
        report["unified_msg_origin"] = event.unified_msg_origin
        analysis = await self._ai_report_analysis(report)
        if not analysis:
            report["ai_unavailable"] = True
        text = query_prefix(self.report_service.render(report, analysis))
        if not analysis:
            text += "\nAI 分析暂不可用，以上为确定性账本统计。"
        try:
            chart = await asyncio.wait_for(self._render_report_chart(report), timeout=min(10, self.ai_timeout_seconds))
        except Exception as exc:  # noqa: BLE001
            logger.warning("Finance report chart unavailable: %s", exc)
            chart = None
        return text, chart

    @filter.command("finance", alias={"账本"})
    @filter.event_message_type(filter.EventMessageType.PRIVATE_MESSAGE)
    async def finance_command(self, event: AstrMessageEvent):
        """账本确定性命令入口。支持记账、余额、查询、撤销、目标、固定收支、报告和导出。"""
        try:
            self._ensure_private(event)
            text = event.message_str.strip()
            tokens = shlex.split(text.replace("／", "/"))
            if tokens and tokens[0].lstrip("/").lower() in {"finance", "账本"}:
                tokens = tokens[1:]
            reply = await self._command(event, tokens)
        except FinanceError as exc:
            reply = self._rejected("账本操作", str(exc))
        except Exception:  # noqa: BLE001
            logger.exception("Finance command failed")
            reply = self._error_reply()
        if isinstance(reply, tuple):
            text, chart = reply
            yield event.plain_result(text)
            if chart:
                yield event.image_result(chart)
        else:
            yield event.plain_result(reply)

    async def _command(self, event: AstrMessageEvent, tokens: list[str]) -> str | tuple[str, str | None]:
        if not tokens or tokens[0] in {"help", "帮助"}:
            return query_prefix(
                "用法：/finance add income|expense 金额 category=分类 note=备注；"
                "/finance balance；/finance list period=month；/finance undo 流水ID；"
                "/finance goal list|add|deposit|withdraw|edit|archive；"
                "/finance recurring list|add|edit|pause|resume|remove；"
                "/finance category list|rename|merge|archive；/finance report now|subscribe|update|unsubscribe；"
                "/finance settings currency|timezone；/finance pending；"
                "/finance confirm [序号或动作关键词]；/finance cancel [序号或动作关键词]；"
                "/finance modify [序号或动作关键词] field=value；/finance export csv|json。"
                "生命周期回复采用【账本】结构化信封（含状态行）；参数缺失时先追问补全再确认。"
            )
        action = tokens[0].lower()
        storage, ledger_service, category_service, _goal_service, _recurring_service, report_service = self._services()
        platform, sender = self._identity(event)
        if action == "balance":
            result = ledger_service.balance(platform, sender)
            return query_prefix(f"当前可花余额：{self._format(int(result['ledger']['id']), result['balance_minor'])}。")
        if action == "add":
            if len(tokens) < 3 or tokens[1].lower() not in {"income", "expense", "opening", "adjustment"}:
                raise FinanceError("用法：/finance add income|expense|opening|adjustment 金额 category=分类 note=备注")
            fields = self._fields(tokens[3:])
            row = ledger_service.record(
                platform, sender, flow_type=tokens[1].lower(), amount=tokens[2],
                category=fields.get("category", "其他"), note=fields.get("note", ""),
                occurred_at=fields.get("time"), source="command",
                idempotency_key=self._message_idempotency_key(
                    event,
                    {"action": "record", "flow_type": tokens[1].lower(), "amount": tokens[2], "fields": fields},
                ),
            )
            return envelope("已入账", [("详情", ledger_service.render_transaction(row))], "CONFIRMED")
        if action == "list":
            fields = self._fields(tokens[1:])
            ledger = storage.get_ledger(self._ledger_id(event))
            period = fields.get("period")
            if period:
                start, end, _ = _period_bounds(period, utc_now(), ledger["timezone"])
                fields["start_at"], fields["end_at"] = iso_utc(start), iso_utc(end)
            precision = int(ledger["currency_precision"])
            rows = ledger_service.search(
                platform,
                sender,
                start_at=fields.get("start_at"),
                end_at=fields.get("end_at"),
                text=fields.get("text") or fields.get("note") or fields.get("category"),
                flow_type=fields.get("flow_type"),
                transaction_id=self._integral(fields.get("id"), "流水ID", minimum=1, optional=True),
                min_amount_minor=parse_amount(fields["min_amount"], precision) if fields.get("min_amount") else None,
                max_amount_minor=parse_amount(fields["max_amount"], precision) if fields.get("max_amount") else None,
                limit=int(self._integral(fields.get("limit", 20), "limit", minimum=1, maximum=200)),
            )
            if not rows:
                return query_prefix("没有找到流水。")
            return query_prefix("\n".join(
                f"#{row['id']} {row['occurred_at'][:16]} {row['flow_type']} {self._format(self._ledger_id(event), row['amount_minor'])} {row.get('category_name') or '其他'} {row['note']}"
                for row in rows
            ))
        if action == "undo":
            if len(tokens) < 2:
                awaiting = self._ensure_awaiting(
                    event,
                    "reversal",
                    {"transaction_id": 0, "text": ""},
                    request_key=self._message_idempotency_key(event, {"action": "reversal", "no_id": True}),
                )
                return awaiting or self._rejected("撤销流水", "请提供流水ID；缺失参数时应先追问。")
            transaction_id = int(self._integral(tokens[1], "流水ID", minimum=1))
            row = ledger_service.prepare_reversal(platform, sender, transaction_id)
            self._create_pending(
                event,
                "reversal",
                {"transaction_id": transaction_id},
                summary=f"撤销流水 #{row['id']}（{row['flow_type']}，{self._format(self._ledger_id(event), int(row['amount_minor']))}）",
                request_key=self._message_idempotency_key(event, {"action": "reversal", "transaction_id": transaction_id}),
            )
            return self._pending_reply("reversal", {"transaction_id": transaction_id})
        if action == "pending":
            rows = storage.list_pending(self._ledger_id(event), self._session_origin(event))
            return query_prefix("当前会话没有待确认操作。" if not rows else "当前会话待确认操作：\n" + self._pending_list_text(rows))
        if action == "confirm":
            if len(tokens) > 1 and self._looks_like_legacy_reference(tokens[1]):
                return "旧版确认参数已停用。请直接发送 /finance confirm；有多项时使用列表中的序号或动作关键词。"
            return self._confirm(event, tokens[1] if len(tokens) > 1 else None)
        if action == "cancel":
            if len(tokens) > 1 and self._looks_like_legacy_reference(tokens[1]):
                return "旧版取消参数已停用。请直接发送 /finance cancel；有多项时使用列表中的序号或动作关键词。"
            return self._cancel_pending(event, tokens[1] if len(tokens) > 1 else None)
        if action == "modify":
            arguments = tokens[1:]
            target: str | None = None
            if arguments and "=" not in arguments[0] and ":" not in arguments[0]:
                if self._looks_like_legacy_reference(arguments[0]):
                    return "旧版操作参数已停用。请直接发送 /finance modify；有多项时使用列表中的序号或动作关键词。"
                target = arguments.pop(0)
            if not arguments:
                raise FinanceError("请提供要修改的字段，例如 amount=100。")
            return self._modify_pending(event, target, " ".join(arguments))
        if action == "goal":
            return self._goal_command(event, tokens[1:])
        if action == "recurring":
            return self._recurring_command(event, tokens[1:])
        if action == "settings":
            key = tokens[1].lower() if len(tokens) > 1 and tokens[1].lower() in {"currency", "timezone"} else ""
            value = tokens[2] if len(tokens) > 2 else ""
            if not key:
                raise FinanceError("用法：/finance settings currency CNY 或 /finance settings timezone Asia/Shanghai")
            if key == "currency" and value:
                if len(value) != 3 or not value.isalpha():
                    raise FinanceError("币种必须是 3 位字母代码，例如 CNY。")
                value = value.upper()
            if key == "timezone" and value:
                tzinfo(value)
            payload = {key: value or ""}
            if missing_fields("settings_change", payload):
                return self._ensure_awaiting(
                    event,
                    "settings_change",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "settings_change", "key": key}),
                )
            self._create_pending(event, "settings_change", payload)
            return self._pending_reply("settings_change", payload)
        if action == "report":
            subaction = tokens[1].lower() if len(tokens) > 1 else "now"
            if subaction in {"now", "day", "week", "month", "year", "daily", "weekly", "monthly", "yearly"}:
                period = "month" if subaction == "now" else subaction
                report = report_service.build(self._ledger_id(event), period)
                return await self._render_report(event, report)
            if subaction in {"subscribe", "update", "unsubscribe"}:
                fields = self._fields(tokens[2:])
                frequency = fields.get("frequency", "day")
                payload = self._report_subscription_payload(
                    event,
                    frequency,
                    subaction,
                    fields.get("time", fields.get("time_local", "")),
                    fields.get("weekday", ""),
                )
                self._create_pending(event, "report_subscription", payload)
                return self._pending_reply("report_subscription", payload)
            raise FinanceError("报告子命令必须是 now、subscribe、update 或 unsubscribe。")
        if action == "category":
            subaction = tokens[1].lower() if len(tokens) > 1 else "list"
            ledger_id = self._ledger_id(event)
            if subaction == "list":
                rows = category_service.list(ledger_id)
                return "分类：" + "、".join(f"{row['id']}:{row['name']}" for row in rows)
            fields = self._fields(tokens[2:])
            positional_id = tokens[2] if len(tokens) > 2 and "=" not in tokens[2] and ":" not in tokens[2] else None
            category_id = int(self._integral(fields.get("id", positional_id), "category_id", minimum=1))
            if subaction == "rename":
                name = fields.get("name") or fields.get("to") or ""
                payload = {"action": "rename", "category_id": category_id, "target_id": 0, "name": name}
            elif subaction == "merge":
                target_id = int(self._integral(fields.get("target", fields.get("target_id")), "target_id", minimum=1))
                payload = {"action": "merge", "category_id": category_id, "target_id": target_id, "name": ""}
            elif subaction == "archive":
                payload = {"action": "archive", "category_id": category_id, "target_id": 0, "name": ""}
            else:
                raise FinanceError("分类子命令必须是 list、rename、merge 或 archive。")
            if not any(int(row["id"]) == category_id for row in category_service.list(ledger_id)):
                raise FinanceError("分类不存在或已归档。")
            if subaction == "merge" and not any(int(row["id"]) == payload["target_id"] for row in category_service.list(ledger_id)):
                raise FinanceError("合并目标分类不存在或已归档。")
            if missing_fields("category_change", payload):
                return self._ensure_awaiting(
                    event,
                    "category_change",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "category_change", "category_id": category_id, "subaction": subaction}),
                )
            self._create_pending(event, "category_change", payload)
            return self._pending_reply("category_change", payload)
        if action == "export":
            rows = storage.list_transactions(self._ledger_id(event), limit=200)
            if len(tokens) > 1 and tokens[1].lower() == "json":
                return json.dumps(rows, ensure_ascii=False, indent=2)[:4000]
            output = io.StringIO()
            writer = csv.writer(output)
            writer.writerow(["id", "occurred_at", "flow_type", "amount_minor", "category", "note"])
            for row in rows:
                writer.writerow([row["id"], row["occurred_at"], row["flow_type"], row["amount_minor"], row.get("category_name", ""), row["note"]])
            return output.getvalue()[:4000]
        raise FinanceError(f"未知子命令：{action}。发送 /finance help 查看帮助。")

    def _goal_command(self, event: AstrMessageEvent, tokens: list[str]) -> str:
        ledger_id = self._ledger_id(event)
        storage, _ledger_service, _category_service, goal_service, _recurring_service, _report_service = self._services()
        if not tokens or tokens[0] == "list":
            rows = goal_service.list(ledger_id)
            if not rows:
                return query_prefix("还没有攒钱目标。")
            return query_prefix("\n".join(
                f"#{row['id']} {row['name']}：{self._format(self._ledger_id(event), row['balance_minor'])}/{self._format(self._ledger_id(event), row['target_amount_minor'])}"
                for row in rows
            ))
        if tokens[0] == "add":
            fields = self._fields(tokens[3:])
            name = tokens[1] if len(tokens) > 1 else ""
            target_amount = tokens[2] if len(tokens) > 2 else ""
            if name and target_amount:
                precision = int(storage.get_ledger(ledger_id)["currency_precision"])
                parse_amount(target_amount, precision)
            payload = {
                "name": name,
                "target_amount": target_amount,
                "deadline": self._validate_date(fields.get("deadline"), "截止日期"),
                "priority": self._integral(fields.get("priority", 0), "priority"),
            }
            if missing_fields("goal_create", payload):
                return self._ensure_awaiting(
                    event,
                    "goal_create",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "goal_create"}),
                )
            self._create_pending(event, "goal_create", payload)
            return self._pending_reply("goal_create", payload)
        subaction = tokens[0]
        if subaction in {"deposit", "withdraw"}:
            goal_id = self._integral(tokens[1], "goal_id", minimum=1, optional=True)
            amount = tokens[2] if len(tokens) > 2 else ""
            if goal_id is not None and amount:
                goal = next((row for row in storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == goal_id), None)
                if not goal or goal["archived"]:
                    raise FinanceError("攒钱目标不存在或已归档。")
                parse_amount(amount, int(storage.get_ledger(ledger_id)["currency_precision"]))
            fields = self._fields(tokens[3:])
            payload = {"goal_id": goal_id, "amount": amount, "direction": subaction, "note": fields.get("note", "")}
            if missing_fields("goal_transfer", payload):
                return self._ensure_awaiting(
                    event,
                    "goal_transfer",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "goal_transfer", "direction": subaction}),
                )
            self._create_pending(event, "goal_transfer", payload)
            return self._pending_reply("goal_transfer", payload)
        if subaction in {"edit", "archive"}:
            goal_id = self._integral(tokens[1], "goal_id", minimum=1, optional=True)
            fields = self._fields(tokens[2:])
            payload: dict[str, Any] = {"goal_id": goal_id, "action": subaction}
            if goal_id is not None:
                goal = next((row for row in storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == goal_id), None)
                if not goal or (goal["archived"] and subaction != "archive"):
                    raise FinanceError("攒钱目标不存在或已归档。")
            for key in ("name", "target_amount", "deadline", "priority"):
                if key in fields:
                    payload[key] = fields[key]
            if payload.get("target_amount"):
                parse_amount(payload["target_amount"], int(storage.get_ledger(ledger_id)["currency_precision"]))
            if payload.get("deadline"):
                payload["deadline"] = self._validate_date(payload["deadline"], "截止日期")
            if "priority" in payload and payload["priority"] not in (None, ""):
                payload["priority"] = self._integral(payload["priority"], "priority")
            if missing_fields("goal_change", payload):
                return self._ensure_awaiting(
                    event,
                    "goal_change",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "goal_change", "subaction": subaction}),
                )
            self._create_pending(event, "goal_change", payload)
            return self._pending_reply("goal_change", payload)
        raise FinanceError("用法：/finance goal list|add|deposit|withdraw|edit|archive")

    def _recurring_command(self, event: AstrMessageEvent, tokens: list[str]) -> str:
        storage, _ledger_service, _category_service, _goal_service, _recurring_service, _report_service = self._services()
        ledger_id = self._ledger_id(event)
        if not tokens or tokens[0] == "list":
            rows = storage.list_recurring(ledger_id)
            if not rows:
                return query_prefix("还没有固定收支规则。")
            return query_prefix("\n".join(
                f"#{row['id']} {row['flow_type']} {row['amount_minor']} {row['frequency']} {row['time_local']} {'启用' if row['enabled'] else '暂停'}"
                for row in rows
            ))
        subaction = tokens[0]
        if subaction == "add":
            fields = self._fields(tokens[3:])
            flow_type = tokens[1].lower() if len(tokens) > 1 else ""
            amount = tokens[2] if len(tokens) > 2 else ""
            frequency = fields.get("frequency", "monthly")
            time_local = fields.get("time", fields.get("time_local", "22:00"))
            payload = self._recurring_payload(flow_type, amount, frequency, time_local, fields.get("category", "其他"), fields, source="user")
            if missing_fields("recurring_create", payload):
                return self._ensure_awaiting(
                    event,
                    "recurring_create",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "recurring_create", "flow_type": flow_type, "amount": amount, "frequency": frequency}),
                )
            payload = self._validate_recurring_payload(ledger_id, payload)
            self._create_pending(event, "recurring_create", payload)
            return self._pending_reply("recurring_create", payload)
        if subaction in {"edit", "pause", "resume", "remove"}:
            rule_id = self._integral(tokens[1], "rule_id", minimum=1, optional=True)
            if rule_id is not None:
                storage.recurring(ledger_id, rule_id)
            fields = self._fields(tokens[2:])
            action_name = "archive" if subaction == "remove" else subaction
            payload = {"rule_id": rule_id, "action": action_name, "fields": fields}
            if missing_fields("recurring_change", payload):
                return self._ensure_awaiting(
                    event,
                    "recurring_change",
                    payload,
                    request_key=self._message_idempotency_key(event, {"action": "recurring_change", "subaction": subaction}),
                )
            if action_name == "edit":
                self._validate_recurring_change(ledger_id, payload)
            self._create_pending(event, "recurring_change", payload)
            return self._pending_reply("recurring_change", payload)
        raise FinanceError("用法：/finance recurring list|add|edit|pause|resume|remove")

    def _recurring_payload(
        self,
        flow_type: str,
        amount: str,
        frequency: str,
        time_local: str,
        category: str,
        fields: dict[str, str],
        *,
        source: str = "user",
    ) -> dict[str, Any]:
        flow_type = flow_type.lower()
        frequency = frequency.lower()
        if flow_type and flow_type not in {"income", "expense"}:
            raise FinanceError("固定收支方向必须是 income 或 expense。")
        monthly_day = fields.get("day_of_month")
        yearly_day = fields.get("year_day")
        if frequency == "monthly" and monthly_day is None:
            monthly_day = fields.get("day")
        if frequency == "yearly" and yearly_day is None:
            yearly_day = fields.get("day")
        return {
            "flow_type": flow_type,
            "amount": amount,
            "category": category,
            "category_source": source,
            "note": fields.get("note", ""),
            "frequency": frequency,
            "time_local": time_local,
            "timezone_name": fields.get("timezone") or None,
            "weekday": self._integral(fields.get("weekday"), "weekday", minimum=0, maximum=6, optional=True),
            "day_of_month": self._integral(monthly_day, "day_of_month", minimum=1, maximum=31, optional=True),
            "month": self._integral(fields.get("month"), "month", minimum=1, maximum=12, optional=True),
            "day": self._integral(yearly_day, "day", minimum=1, maximum=31, optional=True),
            "start_date": fields.get("start_date"),
            "end_date": fields.get("end_date"),
        }

    @staticmethod
    def _amount_from_minor(minor: int, precision: int) -> str:
        base = 10**precision
        whole, fraction = divmod(int(minor), base)
        return str(whole) if precision == 0 else f"{whole}.{fraction:0{precision}d}"

    def _validate_recurring_change(self, ledger_id: int, payload: dict[str, Any]) -> dict[str, Any]:
        storage, *_ = self._services()
        rule_id = int(self._integral(payload.get("rule_id"), "rule_id", minimum=1))
        rule = storage.recurring(ledger_id, rule_id)
        fields = dict(payload.get("fields") or {})
        if "time" in fields and "time_local" not in fields:
            fields["time_local"] = fields.pop("time")
        allowed = {"amount", "category", "time_local", "note", "frequency", "weekday", "day_of_month", "month", "day", "start_date", "end_date"}
        unknown = set(fields) - allowed
        if unknown:
            raise FinanceError("不支持修改字段：" + "、".join(sorted(unknown)))
        fields = {key: value for key, value in fields.items() if key in allowed and value not in (None, "")}
        if not fields:
            raise FinanceError("没有可修改的固定收支字段。")
        ledger = storage.get_ledger(ledger_id)
        if "amount" in fields:
            parse_amount(str(fields["amount"]), int(ledger["currency_precision"]))
        if "category" in fields and not str(fields["category"]).strip():
            raise FinanceError("分类不能为空。")
        if "time_local" in fields:
            parse_time(str(fields["time_local"]))
        if "frequency" in fields:
            fields["frequency"] = str(fields["frequency"]).lower()
            if fields["frequency"] not in {"daily", "weekly", "monthly", "yearly"}:
                raise FinanceError("frequency 必须是 daily、weekly、monthly 或 yearly。")
        for key, minimum, maximum in (("weekday", 0, 6), ("day_of_month", 1, 31), ("month", 1, 12), ("day", 1, 31)):
            if key in fields:
                fields[key] = self._integral(fields[key], key, minimum=minimum, maximum=maximum)
        for key, label in (("start_date", "开始日期"), ("end_date", "结束日期")):
            if key in fields:
                fields[key] = self._validate_date(fields[key], label)
        frequency = fields.get("frequency", rule["frequency"])
        weekday = fields.get("weekday", rule.get("weekday"))
        day_of_month = fields.get("day_of_month", rule.get("day_of_month"))
        month = fields.get("month", rule.get("month"))
        day = fields.get("day", rule.get("day"))
        if frequency == "weekly" and weekday is None:
            raise FinanceError("每周固定收支必须提供 weekday。")
        if frequency == "monthly" and day_of_month is None:
            raise FinanceError("每月固定收支必须提供 day_of_month。")
        if frequency == "yearly" and (month is None or day is None):
            raise FinanceError("每年固定收支必须同时提供 month 和 day。")
        payload["rule_id"] = rule_id
        payload["fields"] = fields
        return payload

    def _execute_pending_payload(self, event: AstrMessageEvent, action_type: str, payload: dict[str, Any]) -> str:
        storage, ledger_service, category_service, goal_service, recurring_service, _ = self._services()
        ledger_id = self._ledger_id(event)
        platform, sender = self._identity(event)
        if action_type == "reversal":
            transaction_id = int(self._integral(payload.get("transaction_id"), "transaction_id", minimum=1))
            row = ledger_service.reverse(platform, sender, transaction_id)
            return f"已撤销流水 #{transaction_id}，当前可花余额：{self._format(ledger_id, row['balance_minor'])}。"
        if action_type == "goal_create":
            payload = dict(payload)
            payload["priority"] = int(self._integral(payload.get("priority", 0), "priority"))
            payload["deadline"] = self._validate_date(payload.get("deadline"), "截止日期")
            goal = goal_service.create(ledger_id, **payload)
            return f"已创建攒钱目标 #{goal['id']}：{goal['name']}。"
        if action_type == "goal_transfer":
            goal_id = int(self._integral(payload.get("goal_id"), "goal_id", minimum=1))
            row = ledger_service.transfer_to_goal(platform, sender, goal_id, payload["amount"], direction=payload["direction"], note=payload.get("note", ""))
            return f"目标转账完成，流水 #{row['id']}，当前可花余额：{self._format(ledger_id, row['balance_minor'])}。"
        if action_type == "recurring_create":
            validated = self._validate_recurring_payload(ledger_id, payload)
            category_name = str(validated.pop("category", None) or "其他")
            category_source = str(validated.pop("category_source", None) or "user")
            validated["category_id"], _ = storage.category(
                ledger_id,
                category_name,
                validated["flow_type"],
                category_source,
            )
            rule = recurring_service.create(ledger_id, **validated)
            return f"已创建固定收支规则 #{rule['id']}，下一次执行：{rule['next_run_at']}。"
        if action_type == "recurring_change":
            rule_id = int(self._integral(payload.get("rule_id"), "rule_id", minimum=1))
            rule = storage.recurring(ledger_id, rule_id)
            action = payload["action"]
            if action == "pause":
                storage.update_recurring(ledger_id, rule_id, enabled=0)
                return f"固定收支规则 #{rule_id} 已暂停。"
            if action == "resume":
                storage.update_recurring(ledger_id, rule_id, enabled=1)
                return f"固定收支规则 #{rule_id} 已恢复。"
            if action == "archive":
                storage.update_recurring(ledger_id, rule_id, enabled=0)
                return f"固定收支规则 #{rule_id} 已归档。"
            if action != "edit":
                raise FinanceError("固定收支变更动作无效。")
            validated = self._validate_recurring_change(ledger_id, dict(payload))
            fields = validated["fields"]
            updates: dict[str, Any] = {}
            if "amount" in fields:
                updates["amount_minor"] = parse_amount(str(fields["amount"]), int(storage.get_ledger(ledger_id)["currency_precision"]))
            if "note" in fields:
                updates["note"] = str(fields["note"])
            if "category" in fields:
                updates["category_id"], _ = storage.category(ledger_id, str(fields["category"]), rule["flow_type"], "user")
            for key in ("frequency", "weekday", "day_of_month", "month", "day", "time_local", "start_date", "end_date"):
                if key in fields:
                    updates[key] = fields[key]
            schedule = {key: updates.get(key, rule.get(key)) for key in ("frequency", "weekday", "day_of_month", "month", "day", "time_local")}
            zone = tzinfo(rule["timezone"])
            next_local = next_recurring_datetime(
                utc_now().astimezone(zone), schedule["frequency"], parse_time(schedule["time_local"]),
                weekday=schedule["weekday"], day_of_month=schedule["day_of_month"], month=schedule["month"], day=schedule["day"],
            )
            updates["next_run_at"] = iso_utc(next_local)
            updated = storage.update_recurring(ledger_id, rule_id, **updates)
            return f"固定收支规则 #{updated['id']} 已更新。"
        if action_type == "goal_change":
            goal_id = int(self._integral(payload.get("goal_id"), "goal_id", minimum=1))
            if payload["action"] == "archive":
                goal_service.archive(ledger_id, goal_id)
                return f"攒钱目标 #{goal_id} 已归档。"
            fields: dict[str, Any] = {}
            for key in ("name", "target_amount", "deadline", "priority"):
                if key in payload:
                    fields[key] = payload[key]
            if "priority" in fields:
                fields["priority"] = self._integral(fields["priority"], "priority")
            if "deadline" in fields:
                fields["deadline"] = self._validate_date(fields["deadline"], "截止日期")
            goal_service.edit(ledger_id, goal_id, **fields)
            return f"攒钱目标 #{goal_id} 已更新。"
        if action_type == "category_change":
            action = payload["action"]
            category_id = int(self._integral(payload.get("category_id"), "category_id", minimum=1))
            if action == "rename":
                category_service.rename(ledger_id, category_id, payload["name"])
                return "分类已重命名。"
            if action == "merge":
                target_id = int(self._integral(payload.get("target_id"), "target_id", minimum=1))
                category_service.merge(ledger_id, category_id, target_id)
                return "分类已合并，历史流水已指向保留分类。"
            category_service.archive(ledger_id, category_id)
            return "分类已归档。"
        if action_type == "report_subscription":
            frequency = payload["frequency"]
            action = payload["action"]
            if action == "unsubscribe":
                storage.delete_subscription(ledger_id, frequency)
                return f"{frequency}报告订阅已取消。"
            existing = storage.connection.execute(
                "SELECT id FROM report_subscriptions WHERE ledger_id=? AND frequency=? AND enabled=1",
                (ledger_id, frequency),
            ).fetchone()
            if action == "update" and not existing:
                raise FinanceError("该频率尚未订阅，不能修改；请先订阅。")
            ledger = storage.get_ledger(ledger_id)
            now_local = utc_now().astimezone(tzinfo(ledger["timezone"]))
            next_local = next_recurring_datetime(
                now_local, {"day": "daily", "week": "weekly", "month": "monthly"}[frequency],
                parse_time(payload["time_local"]), weekday=payload.get("weekday"), day_of_month=now_local.day,
            )
            subscription = storage.create_or_update_subscription(ledger_id, {
                "frequency": frequency, "unified_msg_origin": payload["unified_msg_origin"],
                "time_local": payload["time_local"], "weekday": payload.get("weekday"),
                "timezone": ledger["timezone"], "next_run_at": iso_utc(next_local), "enabled": 1,
            })
            verb = "已修改" if action == "update" else "已订阅"
            return f"{frequency}报告{verb}，下一次发送：{subscription['next_run_at']}。"
        if action_type == "settings_change":
            storage.update_ledger_settings(ledger_id, currency=payload.get("currency"), timezone_name=payload.get("timezone"))
            return "账本设置已更新。"
        raise FinanceError("待确认操作类型未知。")

    def _result_title(self, action_type: str) -> str:
        return {
            "reversal": "撤销流水",
            "goal_create": "创建攒钱目标",
            "goal_transfer": "目标资金转账",
            "recurring_create": "创建固定收支规则",
            "recurring_change": "修改固定收支规则",
            "category_change": "修改分类",
            "report_subscription": "修改定时报告",
            "settings_change": "修改账本设置",
        }.get(action_type, "账本操作") + "已确认"

    def _confirmed_reply(self, action_type: str, detail: str) -> str:
        return envelope(self._result_title(action_type), [("结果", detail)], "CONFIRMED")

    def _confirm(self, event: AstrMessageEvent, target: object = None) -> str:
        storage, *_ = self._services()
        pending = self._resolve_pending(event, target, include_confirmed=True)
        if pending.get("status") == "confirmed" and pending.get("result_text"):
            return self._confirmed_reply(str(pending.get("action_type") or "pending"), str(pending["result_text"]))
        if pending.get("status") == "awaiting_input":
            payload = json.loads(pending["payload_json"])
            return awaiting_reply(pending["action_type"], payload)
        claimed = storage.claim_pending(int(pending["id"]), self._ledger_id(event), self._session_origin(event))
        if claimed.get("status") == "confirmed" and claimed.get("result_text"):
            return self._confirmed_reply(str(claimed["action_type"]), str(claimed["result_text"]))
        try:
            payload = json.loads(claimed["payload_json"])
            result = self._execute_pending_payload(event, claimed["action_type"], payload)
        except Exception as exc:  # noqa: BLE001
            storage.fail_pending(int(claimed["id"]), str(exc))
            return self._rejected(ACTION_LABELS.get(claimed["action_type"], claimed["action_type"]), str(exc))
        storage.complete_pending(int(claimed["id"]), result)
        return self._confirmed_reply(claimed["action_type"], result)

    def _cancel_pending(self, event: AstrMessageEvent, target: object = None) -> str:
        storage, *_ = self._services()
        pending = self._resolve_pending(event, target)
        storage.cancel_pending_by_id(int(pending["id"]), self._ledger_id(event), self._session_origin(event))
        return envelope("已取消", [("操作", pending.get("summary") or self._pending_summary(pending["action_type"], json.loads(pending["payload_json"])))], "CANCELLED")

    def _modify_pending(self, event: AstrMessageEvent, target: object = None, instruction: str = "", **changes: object) -> str:
        storage, *_ = self._services()
        pending = self._resolve_pending(event, target)
        payload = json.loads(pending["payload_json"])
        supplied = {key: value for key, value in changes.items() if value not in (None, "")}
        if instruction.strip():
            supplied.update(self._fields(shlex.split(instruction)))
        if not supplied:
            raise FinanceError("没有提供要修改的字段。")
        action_type = pending["action_type"]
        allowed_by_action = {
            "recurring_create": {"flow_type", "amount", "category", "time_local", "note", "frequency", "weekday", "day_of_month", "month", "day", "start_date", "end_date"},
            "goal_create": {"name", "target_amount", "deadline", "priority"},
            "goal_transfer": {"amount", "note", "direction"},
            "goal_change": {"action", "name", "target_amount", "deadline", "priority"},
            "recurring_change": {"rule_id", "amount", "category", "time_local", "note", "frequency", "weekday", "day_of_month", "month", "day", "start_date", "end_date"},
            "settings_change": {"currency", "timezone"},
            "category_change": {"action", "name", "target_id"},
            "reversal": {"transaction_id", "text"},
            "report_subscription": {"frequency", "action", "time_local", "weekday"},
        }
        if action_type not in allowed_by_action:
            raise FinanceError("这类待确认操作暂不支持修改，请取消后重新发起。")
        unknown = set(supplied) - allowed_by_action[action_type]
        if unknown:
            raise FinanceError("不支持修改字段：" + "、".join(sorted(unknown)))
        ledger_id = self._ledger_id(event)
        precision = int(storage.get_ledger(ledger_id)["currency_precision"])
        if action_type == "recurring_create":
            for key in ("flow_type", "amount", "time_local", "note", "frequency", "weekday", "day_of_month", "month", "day", "start_date", "end_date"):
                if key in supplied:
                    payload[key] = supplied[key]
            if "category" in supplied:
                payload["category"] = str(supplied["category"])
            if not missing_fields(action_type, payload):
                payload = self._validate_recurring_payload(ledger_id, payload)
        elif action_type == "goal_create":
            for key in ("name", "target_amount", "deadline", "priority"):
                if key in supplied:
                    payload[key] = supplied[key]
            if not missing_fields(action_type, payload):
                if not str(payload.get("name", "")).strip():
                    raise FinanceError("目标名称不能为空。")
                parse_amount(str(payload.get("target_amount", "")), precision)
                payload["deadline"] = self._validate_date(payload.get("deadline"), "截止日期")
                payload["priority"] = self._integral(payload.get("priority", 0), "priority")
        elif action_type == "goal_transfer":
            for key in ("amount", "note", "direction"):
                if key in supplied:
                    payload[key] = supplied[key]
            if "amount" in supplied and payload.get("amount"):
                parse_amount(str(payload["amount"]), precision)
        elif action_type == "goal_change":
            for key in ("action", "name", "target_amount", "deadline", "priority"):
                if key in supplied:
                    payload[key] = supplied[key]
            if payload.get("target_amount"):
                parse_amount(str(payload["target_amount"]), precision)
            if payload.get("deadline"):
                payload["deadline"] = self._validate_date(payload["deadline"], "截止日期")
            if payload.get("priority") not in (None, ""):
                payload["priority"] = self._integral(payload["priority"], "priority")
        elif action_type == "recurring_change":
            if "rule_id" in supplied:
                payload["rule_id"] = self._integral(supplied["rule_id"], "rule_id", minimum=1)
            if payload.get("action") != "edit":
                raise FinanceError("暂停、恢复或归档操作不能修改字段，请取消后重新发起。")
            fields = dict(payload.get("fields") or {})
            for key in ("amount", "category", "time_local", "note", "frequency", "weekday", "day_of_month", "month", "day", "start_date", "end_date"):
                if key in supplied:
                    fields[key] = supplied[key]
            payload["fields"] = fields
            if not missing_fields(action_type, payload):
                payload = self._validate_recurring_change(ledger_id, payload)
        elif action_type == "settings_change":
            for key in ("currency", "timezone"):
                if key in supplied:
                    payload[key] = supplied[key]
            if payload.get("currency") and (len(str(payload["currency"])) != 3 or not str(payload["currency"]).isalpha()):
                raise FinanceError("币种必须是 3 位字母代码，例如 CNY。")
            if payload.get("timezone"):
                tzinfo(str(payload["timezone"]))
        elif action_type == "category_change":
            for key in ("action", "name", "target_id"):
                if key in supplied:
                    payload[key] = supplied[key]
            if payload.get("name") in (None, "") and payload.get("action") in {"rename", None} and not supplied.get("name"):
                payload["action"] = payload.get("action") or "rename"
        elif action_type == "reversal":
            for key in ("transaction_id", "text"):
                if key in supplied:
                    payload[key] = supplied[key]
            if "transaction_id" in supplied and payload.get("transaction_id"):
                payload["transaction_id"] = self._integral(payload["transaction_id"], "transaction_id", minimum=1)
        elif action_type == "report_subscription":
            for key in ("frequency", "action", "time_local", "weekday"):
                if key in supplied:
                    payload[key] = supplied[key]
            if payload.get("frequency") not in (None, "") and str(payload["frequency"]) not in {"day", "week", "month"}:
                raise FinanceError("报告频率必须是 day、week 或 month。")
            if payload.get("action") not in (None, "") and str(payload["action"]) not in {"subscribe", "update", "unsubscribe"}:
                raise FinanceError("报告动作必须是 subscribe、update 或 unsubscribe。")
        if pending["status"] == "awaiting_input" and missing_fields(action_type, payload):
            summary = f"待补充参数：{self._pending_summary(action_type, payload)}"
            storage.update_pending(int(pending["id"]), ledger_id, self._session_origin(event), payload, summary)
            return awaiting_reply(action_type, payload)
        summary = self._pending_summary(action_type, payload)
        storage.update_pending(int(pending["id"]), ledger_id, self._session_origin(event), payload, summary, status="pending")
        return pending_reply(action_type, summary)

    async def _tool_guard(self, event: AstrMessageEvent) -> tuple[str, str]:
        self._ensure_private(event)
        return self._identity(event)

    @filter.llm_tool(name="finance_record")
    async def finance_record(self, event: AstrMessageEvent, flow_type: str = "", amount: str = "", category: str = "其他", note: str = "", occurred_at: str = "") -> MessageEventResult:
        """记录一笔收入或支出。

        Args:
            flow_type(string): income 表示收入，expense 表示支出。
            amount(string): 金额，例如 35 或 35.50。
            category(string): 分类名称。
            note(string): 备注。
            occurred_at(string): 发生时间，可为空或使用 ISO 时间。
        """
        try:
            platform, sender = await self._tool_guard(event)
            if flow_type not in {"income", "expense"} or not str(amount).strip():
                raise FinanceError("缺少流水方向或金额；请提供 income/expense 和金额。")
            row = self.ledger_service.record(
                platform,
                sender,
                flow_type=flow_type,
                amount=amount,
                category=category,
                note=note,
                occurred_at=occurred_at or None,
                source="ai",
                idempotency_key=self._message_idempotency_key(
                    event,
                    {
                        "action": "record",
                        "flow_type": flow_type,
                        "amount": amount,
                        "category": category,
                        "note": note,
                        "occurred_at": occurred_at,
                    },
                ),
            )  # type: ignore[union-attr]
            yield event.plain_result(envelope("已入账", [("详情", self.ledger_service.render_transaction(row))], "CONFIRMED"))  # type: ignore[union-attr]
        except FinanceError as exc:
            yield event.plain_result(self._rejected("记录流水", str(exc)))

    @filter.llm_tool(name="finance_search")
    async def finance_search(self, event: AstrMessageEvent, text: str = "", flow_type: str = "", category: str = "", period: str = "", transaction_id: str = "", min_amount: str = "", max_amount: str = "", limit: str = "20") -> MessageEventResult:
        """查询账本流水。

        Args:
            text(string): 在备注或分类中搜索的文字。
            flow_type(string): 可选 income、expense、reversal 或 goal_deposit。
            category(string): 分类名称或分类关键词。
            period(string): day、week、month 或 year。
            transaction_id(string): 精确流水 ID，可选。
            min_amount(string): 最小金额，可选。
            max_amount(string): 最大金额，可选。
            limit(string): 返回条数，最多 200。
        """
        try:
            platform, sender = await self._tool_guard(event)
            ledger = self.storage.get_ledger(self._ledger_id(event))
            normalized_limit = int(self._integral(limit, "limit", minimum=1, maximum=200))
            normalized_transaction_id = self._integral(transaction_id, "transaction_id", minimum=1, optional=True, sentinel=0)
            filters: dict[str, Any] = {"text": text or category or None, "flow_type": flow_type or None, "limit": normalized_limit}
            if normalized_transaction_id is not None:
                filters["transaction_id"] = normalized_transaction_id
            if min_amount:
                filters["min_amount_minor"] = parse_amount(min_amount, int(ledger["currency_precision"]))
            if max_amount:
                filters["max_amount_minor"] = parse_amount(max_amount, int(ledger["currency_precision"]))
            if period:
                start, end, _ = _period_bounds(period, utc_now(), ledger["timezone"])
                filters["start_at"], filters["end_at"] = iso_utc(start), iso_utc(end)
            rows = self.ledger_service.search(platform, sender, **filters)  # type: ignore[union-attr]
            yield event.plain_result(query_prefix("没有找到流水。" if not rows else "\n".join(f"#{row['id']} {row['occurred_at'][:16]} {row['flow_type']} {row['amount_minor']} {row.get('category_name') or '其他'} {row['note']}" for row in rows)))
        except FinanceError as exc:
            yield event.plain_result(self._rejected("查询流水", str(exc)))

    @filter.llm_tool(name="finance_prepare_reversal")
    async def finance_prepare_reversal(self, event: AstrMessageEvent, transaction_id: str = "", text: str = "") -> MessageEventResult:
        """查找流水并生成撤销待确认操作。回复确认、取消或修改即可继续。

        Args:
            transaction_id(string): 要撤销的流水 ID，可为空并由文字描述定位。
            text(string): 流水描述，例如“刚才那笔午饭”。
        """
        try:
            platform, sender = await self._tool_guard(event)
            normalized_id = self._integral(transaction_id, "transaction_id", minimum=1, optional=True, sentinel=0)
            if not normalized_id and not str(text or "").strip():
                result = self._ensure_awaiting(
                    event,
                    "reversal",
                    {"transaction_id": 0, "text": ""},
                    request_key=self._message_idempotency_key(event, {"action": "reversal", "no_id": True}),
                )
                if result:
                    yield event.plain_result(result)
                    return
            row = self.ledger_service.prepare_reversal(platform, sender, normalized_id or 0, text)  # type: ignore[union-attr]
            payload = {"transaction_id": int(row["id"])}
            self._create_pending(
                event,
                "reversal",
                payload,
                summary=f"撤销流水 #{row['id']}（{row['flow_type']}，{self._format(self._ledger_id(event), int(row['amount_minor']))}）",
                request_key=self._message_idempotency_key(event, {"action": "reversal", **payload}),
            )
            yield event.plain_result(self._pending_reply("reversal", payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected("撤销流水", str(exc)))

    @filter.llm_tool(name="finance_recurring_create")
    async def finance_recurring_create(self, event: AstrMessageEvent, flow_type: str = "", amount: str = "", frequency: str = "", time_local: str = "22:00", category: str = "其他", note: str = "", weekday: str = "", day_of_month: str = "", month: str = "", day: str = "") -> MessageEventResult:
        """创建固定收支规则；参数不全时先追问，齐全后生成待确认操作。

        Args:
            flow_type(string): income 或 expense。
            amount(string): 金额，例如 30 或 30.50。
            frequency(string): daily、weekly、monthly 或 yearly。
            time_local(string): 发生时间 HH:MM。
            category(string): 分类名称。
            note(string): 备注。
            weekday(string): 每周星期几，周一为 0。
            day_of_month(string): 每月几号。
            month(string): 每年几月。
            day(string): 每年几号。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            ledger = self.storage.get_ledger(ledger_id)
            fields = {"weekday": weekday, "day_of_month": day_of_month, "month": month, "day": day}
            payload = self._recurring_payload(
                flow_type, amount, frequency, time_local, category,
                {**fields, "note": note, "timezone": ledger["timezone"]},
                source="ai",
            )
            result = self._ensure_awaiting(
                event,
                "recurring_create",
                payload,
                request_key=self._message_idempotency_key(event, {"action": "recurring_create", "flow_type": flow_type, "amount": amount, "frequency": frequency}),
            )
            if result:
                yield event.plain_result(result)
                return
            payload = self._validate_recurring_payload(ledger_id, payload)
            self._create_pending(event, "recurring_create", payload)
            yield event.plain_result(self._pending_reply("recurring_create", payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected(ACTION_LABELS["recurring_create"], str(exc)))

    @filter.llm_tool(name="finance_recurring_change")
    async def finance_recurring_change(self, event: AstrMessageEvent, rule_id: str = "", action: str = "", amount: str = "", category: str = "", time_local: str = "", note: str = "", end_date: str = "", frequency: str = "", weekday: str = "", day_of_month: str = "", month: str = "", day: str = "") -> MessageEventResult:
        """暂停、恢复、编辑或归档固定收支规则；参数不全时先追问。

        Args:
            rule_id(string): 规则编号。
            action(string): pause、resume、archive 或 edit。
            amount(string): 新金额。
            category(string): 新分类。
            time_local(string): 新时间。
            note(string): 新备注。
            end_date(string): 新结束日期。
            frequency(string): 新频率。
            weekday(string): 新星期，周一为 0。
            day_of_month(string): 新月内日期。
            month(string): 新月份。
            day(string): 新日期。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            normalized_rule_id = self._integral(rule_id, "rule_id", minimum=1, optional=True)
            if action not in {"", "pause", "resume", "archive", "edit"}:
                raise FinanceError("action 必须是 pause、resume、archive 或 edit。")
            if normalized_rule_id is not None:
                self.storage.recurring(ledger_id, normalized_rule_id)
            fields = {"amount": amount, "category": category, "time_local": time_local, "note": note, "end_date": end_date, "frequency": frequency, "weekday": weekday, "day_of_month": day_of_month, "month": month, "day": day}
            payload = {"rule_id": normalized_rule_id, "action": action, "fields": {key: value for key, value in fields.items() if value not in (None, "")}}
            result = self._ensure_awaiting(
                event,
                "recurring_change",
                payload,
                request_key=self._message_idempotency_key(event, {"action": "recurring_change", "rule_id": str(normalized_rule_id)}),
            )
            if result:
                yield event.plain_result(result)
                return
            if action == "edit":
                payload = self._validate_recurring_change(ledger_id, payload)
            self._create_pending(event, "recurring_change", payload)
            yield event.plain_result(self._pending_reply("recurring_change", payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected(ACTION_LABELS["recurring_change"], str(exc)))

    @filter.llm_tool(name="finance_recurring_list")
    async def finance_recurring_list(self, event: AstrMessageEvent) -> MessageEventResult:
        """查询固定收支规则和下一次执行时间。"""
        try:
            await self._tool_guard(event)
            rows = self.storage.list_recurring(self._ledger_id(event))  # type: ignore[union-attr]
            yield event.plain_result(query_prefix("没有固定收支规则。" if not rows else "\n".join(f"#{row['id']} {row['flow_type']} {row['amount_minor']} {row['frequency']} {row['time_local']} {row['next_run_at']}" for row in rows)))
        except FinanceError as exc:
            yield event.plain_result(self._rejected("查询固定收支", str(exc)))

    @filter.llm_tool(name="finance_goal_manage")
    async def finance_goal_manage(self, event: AstrMessageEvent, action: str = "", name: str = "", target_amount: str = "", deadline: str = "", priority: str = "", goal_id: str = "") -> MessageEventResult:
        """创建、编辑、查询或归档攒钱目标；创建和变更需要确认。

        Args:
            action(string): create、list、edit 或 archive。
            name(string): 目标名称。
            target_amount(string): 目标金额。
            deadline(string): 截止日期 YYYY-MM-DD。
            priority(string): 优先级整数。
            goal_id(string): 目标编号。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            if action == "list":
                rows = self.goal_service.list(ledger_id)  # type: ignore[union-attr]
                yield event.plain_result(query_prefix("没有攒钱目标。" if not rows else "\n".join(f"#{row['id']} {row['name']} {row['balance_minor']}/{row['target_amount_minor']}" for row in rows)))
                return
            precision = int(self.storage.get_ledger(ledger_id)["currency_precision"])
            if action in {"", "create"}:
                payload = {
                    "name": name,
                    "target_amount": target_amount,
                    "deadline": self._validate_date(deadline, "截止日期"),
                    "priority": self._integral(priority or "0", "priority"),
                }
                if target_amount:
                    parse_amount(target_amount, precision)
                intent = "goal_create"
            elif action in {"edit", "archive"}:
                normalized_goal_id = self._integral(goal_id, "goal_id", minimum=1, optional=True)
                payload = {"goal_id": normalized_goal_id, "action": action}
                if action == "edit":
                    if name:
                        payload["name"] = name
                    if target_amount:
                        parse_amount(target_amount, precision)
                        payload["target_amount"] = target_amount
                    if deadline:
                        payload["deadline"] = self._validate_date(deadline, "截止日期")
                    if priority:
                        payload["priority"] = self._integral(priority, "priority")
                intent = "goal_change"
            else:
                raise FinanceError("action 必须是 create、list、edit 或 archive。")
            result = self._ensure_awaiting(
                event,
                intent,
                payload,
                request_key=self._message_idempotency_key(event, {"action": intent, "goal_id": goal_id}),
            )
            if result:
                yield event.plain_result(result)
                return
            self._create_pending(event, intent, payload)
            yield event.plain_result(self._pending_reply(intent, payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected(ACTION_LABELS.get(action or "", "攒钱目标"), str(exc)))

    @filter.llm_tool(name="finance_goal_transfer")
    async def finance_goal_transfer(self, event: AstrMessageEvent, goal_id: str = "", amount: str = "", direction: str = "deposit", note: str = "") -> MessageEventResult:
        """向攒钱目标存钱或从目标取回；参数不全时先追问。

        Args:
            goal_id(string): 目标编号。
            amount(string): 金额。
            direction(string): deposit 或 withdraw。
            note(string): 备注。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            normalized_goal_id = self._integral(goal_id, "goal_id", minimum=1, optional=True)
            if direction not in {"deposit", "withdraw"}:
                raise FinanceError("direction 必须是 deposit 或 withdraw。")
            if normalized_goal_id is not None and amount:
                goal = next((row for row in self.storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == normalized_goal_id), None)
                if not goal or goal["archived"]:
                    raise FinanceError("攒钱目标不存在或已归档。")
                parse_amount(amount, int(self.storage.get_ledger(ledger_id)["currency_precision"]))
            payload = {"goal_id": normalized_goal_id, "amount": amount, "direction": direction, "note": note}
            result = self._ensure_awaiting(
                event,
                "goal_transfer",
                payload,
                request_key=self._message_idempotency_key(event, {"action": "goal_transfer", "goal_id": goal_id}),
            )
            if result:
                yield event.plain_result(result)
                return
            self._create_pending(event, "goal_transfer", payload)
            yield event.plain_result(self._pending_reply("goal_transfer", payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected(ACTION_LABELS["goal_transfer"], str(exc)))

    @filter.llm_tool(name="finance_category_manage")
    async def finance_category_manage(self, event: AstrMessageEvent, action: str = "list", category_id: str = "", target_id: str = "", name: str = "") -> MessageEventResult:
        """查询、重命名、合并或归档分类；变更需要确认。

        Args:
            action(string): list、rename、merge 或 archive。
            category_id(string): 操作分类编号。
            target_id(string): 合并目标分类编号。
            name(string): 新分类名称。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            categories = self.category_service.list(ledger_id)  # type: ignore[union-attr]
            if action == "list":
                yield event.plain_result(query_prefix("分类：" + "、".join(f"{row['id']}:{row['name']}" for row in categories)))
                return
            if action not in {"rename", "merge", "archive"}:
                raise FinanceError("action 必须是 list、rename、merge 或 archive。")
            normalized_category_id = self._integral(category_id, "category_id", minimum=1, optional=True)
            if normalized_category_id is not None and not any(int(row["id"]) == normalized_category_id for row in categories):
                raise FinanceError("分类不存在或已归档。")
            payload: dict[str, Any] = {"action": action, "category_id": normalized_category_id, "target_id": 0, "name": ""}
            if action == "rename":
                payload["name"] = name
            if action == "merge":
                normalized_target_id = self._integral(target_id, "target_id", minimum=1, optional=True)
                if normalized_target_id is not None and not any(int(row["id"]) == normalized_target_id for row in categories):
                    raise FinanceError("合并目标分类不存在或已归档。")
                payload["target_id"] = normalized_target_id
            result = self._ensure_awaiting(
                event,
                "category_change",
                payload,
                request_key=self._message_idempotency_key(event, {"action": "category_change", "case": action, "category_id": category_id}),
            )
            if result:
                yield event.plain_result(result)
                return
            self._create_pending(event, "category_change", payload)
            yield event.plain_result(self._pending_reply("category_change", payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected(ACTION_LABELS["category_change"], str(exc)))

    @filter.llm_tool(name="finance_report")
    async def finance_report(self, event: AstrMessageEvent, period: str = "month") -> MessageEventResult:
        """生成指定周期的确定性账本报告和现金流建议。

        Args:
            period(string): day、week、month 或 year。
        """
        try:
            await self._tool_guard(event)
            report = self.report_service.build(self._ledger_id(event), period)  # type: ignore[union-attr]
            text, chart = await self._render_report(event, report)
            yield event.plain_result(text)
            if chart:
                yield event.image_result(chart)
        except FinanceError as exc:
            yield event.plain_result(self._rejected("生成报告", str(exc)))

    @filter.llm_tool(name="finance_report_subscribe")
    async def finance_report_subscribe(self, event: AstrMessageEvent, frequency: str = "", time_local: str = "", action: str = "subscribe", weekday: str = "") -> MessageEventResult:
        """订阅、修改或取消日报、周报或月报；参数不全时先追问。

        Args:
            frequency(string): day、week 或 month。
            time_local(string): 本地发送时间 HH:MM。
            action(string): subscribe、update 或 unsubscribe。
            weekday(string): 周报星期几，周一为 0。
        """
        try:
            await self._tool_guard(event)
            payload = {"frequency": frequency, "action": action, "time_local": time_local, "weekday": weekday}
            result = self._ensure_awaiting(
                event,
                "report_subscription",
                payload,
                request_key=self._message_idempotency_key(event, {"action": "report_subscription", "frequency": frequency, "case": action}),
            )
            if result:
                yield event.plain_result(result)
                return
            payload = self._report_subscription_payload(event, frequency, action, time_local, weekday)
            self._create_pending(event, "report_subscription", payload)
            yield event.plain_result(self._pending_reply("report_subscription", payload))
        except FinanceError as exc:
            yield event.plain_result(self._rejected(ACTION_LABELS["report_subscription"], str(exc)))

    @filter.llm_tool(name="finance_confirm_action")
    async def finance_confirm_action(self, event: AstrMessageEvent, target: str = "", instruction: str = "") -> MessageEventResult:
        """确认当前会话中的待确认操作；没有目标时仅有一项即可直接确认。

        Args:
            target(string): 可选序号或动作关键词。
            instruction(string): 用户的自然语言确认意图。
        """
        try:
            self._ensure_private(event)
            if target and self._looks_like_legacy_reference(target):
                yield event.plain_result("旧版操作参数已停用。请直接发送确认；有多项时使用序号或动作关键词。")
                return
            raw_selector = target.strip() or instruction.strip()
            selector = None if raw_selector.casefold() in {"确认", "确定", "好", "可以", "执行", "是"} else raw_selector or None
            yield event.plain_result(self._confirm(event, selector))
        except FinanceError as exc:
            yield event.plain_result(self._rejected("确认待确认操作", str(exc)))

    @filter.llm_tool(name="finance_cancel_action")
    async def finance_cancel_action(self, event: AstrMessageEvent, target: str = "", instruction: str = "") -> MessageEventResult:
        """取消当前会话中的待确认操作；没有目标时仅有一项即可直接取消。

        Args:
            target(string): 可选序号或动作关键词。
            instruction(string): 用户的自然语言取消意图。
        """
        try:
            await self._tool_guard(event)
            if target and self._looks_like_legacy_reference(target):
                yield event.plain_result("旧版操作参数已停用。请直接发送取消；有多项时使用序号或动作关键词。")
                return
            raw_selector = target.strip() or instruction.strip()
            selector = None if raw_selector.casefold() in {"取消", "算了", "不要了", "不要", "否"} else raw_selector or None
            yield event.plain_result(self._cancel_pending(event, selector))
        except FinanceError as exc:
            yield event.plain_result(self._rejected("取消待确认操作", str(exc)))

    @filter.llm_tool(name="finance_modify_action")
    async def finance_modify_action(
        self,
        event: AstrMessageEvent,
        target: str = "",
        instruction: str = "",
        flow_type: str = "",
        amount: str = "",
        category: str = "",
        time_local: str = "",
        note: str = "",
        name: str = "",
        target_amount: str = "",
        deadline: str = "",
        priority: str = "",
        weekday: str = "",
        day_of_month: str = "",
        month: str = "",
        day: str = "",
        frequency: str = "",
    ) -> MessageEventResult:
        """修改当前会话中的待确认操作，空字段保持原值。

        Args:
            target(string): 可选序号或动作关键词。
            instruction(string): 自然语言字段修改，例如 amount=35 或 day_of_month=25。
            flow_type(string): 新方向 income 或 expense。
            amount(string): 新金额。
            category(string): 新分类。
            time_local(string): 新时间。
            note(string): 新备注。
            name(string): 新目标名称。
            target_amount(string): 新目标金额。
            deadline(string): 新截止日期。
            priority(string): 新优先级。
            weekday(string): 新星期，周一为 0。
            day_of_month(string): 新月内日期。
            month(string): 新月份。
            day(string): 新日。
            frequency(string): 新周期。
        """
        try:
            await self._tool_guard(event)
            if target and self._looks_like_legacy_reference(target):
                yield event.plain_result("旧版操作参数已停用。请直接发送修改；有多项时使用序号或动作关键词。")
                return
            changes = {
                "flow_type": flow_type, "amount": amount, "category": category, "time_local": time_local,
                "note": note, "name": name, "target_amount": target_amount, "deadline": deadline,
                "priority": priority, "weekday": weekday, "day_of_month": day_of_month,
                "month": month, "day": day, "frequency": frequency,
            }
            selector = target.strip() or None
            yield event.plain_result(self._modify_pending(event, selector, instruction, **changes))
        except FinanceError as exc:
            yield event.plain_result(self._rejected("修改待确认操作", str(exc)))
