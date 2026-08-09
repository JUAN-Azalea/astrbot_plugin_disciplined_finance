from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import json
import shlex
from datetime import date
from pathlib import Path
from typing import Any

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent, MessageEventResult, filter
from astrbot.api.star import Context, Star, register

from .disciplined_finance.category_service import CategoryService
from .disciplined_finance.domain import (
    DEFAULT_TIMEZONE,
    FinanceError,
    format_amount,
    iso_utc,
    next_recurring_datetime,
    parse_amount,
    parse_time,
    tzinfo,
    utc_now,
)
from .disciplined_finance.goal_service import GoalService
from .disciplined_finance.ledger_service import LedgerService
from .disciplined_finance.recurring_service import RecurringService
from .disciplined_finance.report_service import ReportService, _period_bounds
from .disciplined_finance.scheduler import FinanceScheduler
from .disciplined_finance.storage import Storage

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
        self.confirmation_ttl_minutes = 10

    async def initialize(self):
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        config = self.context.get_config() or {}
        self.config = dict(config)
        self.ai_timeout_seconds = max(1, int(config.get("ai_timeout_seconds", 10)))
        self.ai_batch_size = max(1, min(int(config.get("ai_batch_size", 20)), 100))
        self.chart_enabled = bool(config.get("chart_enabled", True))
        self.query_limit = max(20, min(int(config.get("query_limit", 200)), 2000))
        self.confirmation_ttl_minutes = max(1, int(config.get("confirmation_ttl_minutes", 10)))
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
    def _fields(tokens: list[str]) -> dict[str, str]:
        fields: dict[str, str] = {}
        for token in tokens:
            token = token.replace("＝", "=").replace("：", ":")
            if "=" in token:
                key, value = token.split("=", 1)
            elif ":" in token:
                key, value = token.split(":", 1)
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
        text = self.report_service.render(report, analysis)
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
            reply = f"操作未完成：{exc}"
        except Exception:  # noqa: BLE001
            logger.exception("Finance command failed")
            reply = "操作失败，请稍后重试；详细信息已记录到日志。"
        if isinstance(reply, tuple):
            text, chart = reply
            yield event.plain_result(text)
            if chart:
                yield event.image_result(chart)
        else:
            yield event.plain_result(reply)

    async def _command(self, event: AstrMessageEvent, tokens: list[str]) -> str | tuple[str, str | None]:
        if not tokens or tokens[0] in {"help", "帮助"}:
            return (
                "用法：/finance add income|expense 金额 category=分类 note=备注；"
                "/finance balance；/finance list period=month；/finance undo 流水ID；"
                "/finance goal list|add|deposit|withdraw|edit|archive；"
                "/finance recurring list|add|edit|pause|resume|remove；"
                "/finance category list|rename|merge|archive；/finance report now|subscribe|unsubscribe；"
                "/finance settings currency|timezone；/finance confirm 令牌；/finance cancel 令牌；"
                "/finance export csv|json"
            )
        action = tokens[0].lower()
        storage, ledger_service, category_service, _goal_service, _recurring_service, report_service = self._services()
        platform, sender = self._identity(event)
        if action == "balance":
            result = ledger_service.balance(platform, sender)
            return f"当前可花余额：{self._format(int(result['ledger']['id']), result['balance_minor'])}。"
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
            return ledger_service.render_transaction(row)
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
                transaction_id=int(fields["id"]) if fields.get("id") else None,
                min_amount_minor=parse_amount(fields["min_amount"], precision) if fields.get("min_amount") else None,
                max_amount_minor=parse_amount(fields["max_amount"], precision) if fields.get("max_amount") else None,
                limit=int(fields.get("limit", 20)),
            )
            if not rows:
                return "没有找到流水。"
            return "\n".join(
                f"#{row['id']} {row['occurred_at'][:16]} {row['flow_type']} {self._format(self._ledger_id(event), row['amount_minor'])} {row.get('category_name') or '其他'} {row['note']}"
                for row in rows
            )
        if action == "undo":
            if len(tokens) < 2:
                raise FinanceError("用法：/finance undo 流水ID")
            row = ledger_service.prepare_reversal(platform, sender, int(tokens[1]))
            token = storage.pending(self._ledger_id(event), "reversal", {"transaction_id": int(tokens[1])}, self.confirmation_ttl_minutes)
            return f"请在 10 分钟内发送 /finance confirm {token} 确认撤销流水 #{row['id']}。"
        if action == "confirm":
            if len(tokens) < 2:
                raise FinanceError("缺少确认令牌。")
            return self._confirm(event, tokens[1])
        if action == "cancel":
            if len(tokens) < 2:
                raise FinanceError("缺少确认令牌。")
            storage.cancel_pending(self._ledger_id(event), tokens[1])
            return "已取消待确认操作。"
        if action == "goal":
            return self._goal_command(event, tokens[1:])
        if action == "recurring":
            return self._recurring_command(event, tokens[1:])
        if action == "settings":
            if len(tokens) < 3 or tokens[1].lower() not in {"currency", "timezone"}:
                raise FinanceError("用法：/finance settings currency CNY 或 /finance settings timezone Asia/Shanghai")
            key, value = tokens[1].lower(), tokens[2]
            if key == "currency":
                if len(value) != 3 or not value.isalpha():
                    raise FinanceError("币种必须是 3 位字母代码，例如 CNY。")
                value = value.upper()
            else:
                tzinfo(value)
            token = storage.pending(self._ledger_id(event), "settings_change", {key: value}, self.confirmation_ttl_minutes)
            return f"设置变更待确认，令牌：{token}。"
        if action == "report":
            subaction = tokens[1].lower() if len(tokens) > 1 else "now"
            if subaction in {"now", "day", "week", "month", "year", "daily", "weekly", "monthly", "yearly"}:
                period = "month" if subaction == "now" else subaction
                report = report_service.build(self._ledger_id(event), period)
                return await self._render_report(event, report)
            if subaction in {"subscribe", "unsubscribe"}:
                fields = self._fields(tokens[2:])
                frequency = fields.get("frequency", "day")
                if frequency not in {"day", "week", "month"}:
                    raise FinanceError("报告频率必须是 day、week 或 month。")
                time_local = fields.get("time", fields.get("time_local", "22:00"))
                parse_time(time_local)
                weekday = int(fields.get("weekday", 6))
                if not 0 <= weekday <= 6:
                    raise FinanceError("weekday 必须是 0 到 6。")
                payload = {
                    "frequency": frequency,
                    "time_local": time_local,
                    "action": "subscribe" if subaction == "subscribe" else "unsubscribe",
                    "weekday": weekday,
                    "unified_msg_origin": event.unified_msg_origin,
                }
                token = storage.pending(self._ledger_id(event), "report_subscription", payload, self.confirmation_ttl_minutes)
                return f"定时报告变更待确认，令牌：{token}。"
            raise FinanceError("报告子命令必须是 now、subscribe 或 unsubscribe。")
        if action == "category":
            subaction = tokens[1].lower() if len(tokens) > 1 else "list"
            ledger_id = self._ledger_id(event)
            if subaction == "list":
                rows = category_service.list(ledger_id)
                return "分类：" + "、".join(f"{row['id']}:{row['name']}" for row in rows)
            fields = self._fields(tokens[2:])
            category_id = int(fields.get("id", tokens[2] if len(tokens) > 2 and tokens[2].isdigit() else 0))
            if subaction == "rename":
                name = fields.get("name") or fields.get("to")
                if not name:
                    raise FinanceError("用法：/finance category rename 分类ID name=新名称")
                payload = {"action": "rename", "category_id": category_id, "target_id": 0, "name": name}
            elif subaction == "merge":
                target_id = int(fields.get("target", fields.get("target_id", 0)))
                payload = {"action": "merge", "category_id": category_id, "target_id": target_id, "name": ""}
            elif subaction == "archive":
                payload = {"action": "archive", "category_id": category_id, "target_id": 0, "name": ""}
            else:
                raise FinanceError("分类子命令必须是 list、rename、merge 或 archive。")
            if not any(int(row["id"]) == category_id for row in category_service.list(ledger_id)):
                raise FinanceError("分类不存在或已归档。")
            token = storage.pending(ledger_id, "category_change", payload, self.confirmation_ttl_minutes)
            return f"分类变更待确认，令牌：{token}。"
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
                return "还没有攒钱目标。"
            return "\n".join(
                f"#{row['id']} {row['name']}：{self._format(self._ledger_id(event), row['balance_minor'])}/{self._format(self._ledger_id(event), row['target_amount_minor'])}"
                for row in rows
            )
        if tokens[0] == "add" and len(tokens) >= 3:
            fields = self._fields(tokens[3:])
            parse_amount(tokens[2], int(storage.get_ledger(ledger_id)["currency_precision"]))
            if fields.get("deadline"):
                try:
                    date.fromisoformat(fields["deadline"])
                except ValueError as exc:
                    raise FinanceError("截止日期必须是 YYYY-MM-DD。") from exc
            token = storage.pending(
                ledger_id, "goal_create",
                {"name": tokens[1], "target_amount": tokens[2], "deadline": fields.get("deadline"), "priority": int(fields.get("priority", 0))},
                self.confirmation_ttl_minutes,
            )  # type: ignore[union-attr]
            return f"请发送 /finance confirm {token} 确认创建攒钱目标。"
        subaction = tokens[0]
        if subaction in {"deposit", "withdraw"} and len(tokens) >= 3:
            goal_id, amount = int(tokens[1]), tokens[2]
            goal = next((row for row in storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == goal_id), None)
            if not goal or goal["archived"]:
                raise FinanceError("攒钱目标不存在或已归档。")
            parse_amount(amount, int(storage.get_ledger(ledger_id)["currency_precision"]))
            token = storage.pending(ledger_id, "goal_transfer", {"goal_id": goal_id, "amount": amount, "direction": subaction, "note": ""}, self.confirmation_ttl_minutes)
            return f"目标转账待确认，令牌：{token}。"
        if subaction in {"edit", "archive"} and len(tokens) >= 2:
            goal_id = int(tokens[1])
            goal = next((row for row in storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == goal_id), None)
            if not goal or (goal["archived"] and subaction != "archive"):
                raise FinanceError("攒钱目标不存在或已归档。")
            fields = self._fields(tokens[2:])
            token = storage.pending(ledger_id, "goal_change", {"goal_id": goal_id, "action": subaction, "name": fields.get("name", ""), "target_amount": fields.get("target_amount", ""), "deadline": fields.get("deadline", ""), "priority": int(fields.get("priority", 0))}, self.confirmation_ttl_minutes)
            return f"目标变更待确认，令牌：{token}。"
        raise FinanceError("用法：/finance goal list|add|deposit|withdraw|edit|archive")

    def _recurring_command(self, event: AstrMessageEvent, tokens: list[str]) -> str:
        storage, _ledger_service, _category_service, _goal_service, _recurring_service, _report_service = self._services()
        ledger_id = self._ledger_id(event)
        if not tokens or tokens[0] == "list":
            rows = storage.list_recurring(ledger_id)
            if not rows:
                return "还没有固定收支规则。"
            return "\n".join(
                f"#{row['id']} {row['flow_type']} {row['amount_minor']} {row['frequency']} {row['time_local']} {'启用' if row['enabled'] else '暂停'}"
                for row in rows
            )
        subaction = tokens[0]
        if subaction == "add" and len(tokens) >= 3:
            fields = self._fields(tokens[3:])
            flow_type, amount = tokens[1], tokens[2]
            frequency = fields.get("frequency", "monthly")
            if frequency not in {"daily", "weekly", "monthly", "yearly"}:
                raise FinanceError("frequency 必须是 daily、weekly、monthly 或 yearly。")
            time_local = fields.get("time", fields.get("time_local", "22:00"))
            parse_time(time_local)
            category_id, _ = storage.category(ledger_id, fields.get("category", "其他"), flow_type, "user")
            payload = self._recurring_payload(flow_type, amount, frequency, time_local, category_id, fields)
            token = storage.pending(ledger_id, "recurring_create", payload, self.confirmation_ttl_minutes)
            return f"固定收支规则待确认，令牌：{token}。"
        if subaction in {"edit", "pause", "resume", "remove"} and len(tokens) >= 2:
            rule_id = int(tokens[1])
            storage.recurring(ledger_id, rule_id)
            fields = self._fields(tokens[2:])
            action_name = "archive" if subaction == "remove" else subaction
            payload = {"rule_id": rule_id, "action": action_name, "fields": fields}
            token = storage.pending(ledger_id, "recurring_change", payload, self.confirmation_ttl_minutes)
            return f"固定收支变更待确认，令牌：{token}。"
        raise FinanceError("用法：/finance recurring list|add|edit|pause|resume|remove")

    def _recurring_payload(self, flow_type: str, amount: str, frequency: str, time_local: str, category_id: int, fields: dict[str, str]) -> dict[str, Any]:
        if flow_type not in {"income", "expense"}:
            raise FinanceError("固定收支方向必须是 income 或 expense。")
        return {
            "flow_type": flow_type,
            "amount": amount,
            "category_id": category_id,
            "note": fields.get("note", ""),
            "frequency": frequency,
            "time_local": time_local,
            "timezone_name": fields.get("timezone", DEFAULT_TIMEZONE),
            "weekday": int(fields["weekday"]) if fields.get("weekday") else None,
            "day_of_month": int(fields["day"]) if fields.get("day") else None,
            "month": int(fields["month"]) if fields.get("month") else None,
            "day": int(fields["year_day"]) if fields.get("year_day") else None,
            "start_date": fields.get("start_date"),
            "end_date": fields.get("end_date"),
        }

    def _confirm(self, event: AstrMessageEvent, token: str) -> str:
        storage, ledger_service, category_service, goal_service, recurring_service, _ = self._services()
        action_type, payload = storage.consume_pending(self._ledger_id(event), token)
        platform, sender = self._identity(event)
        if action_type == "reversal":
            row = ledger_service.reverse(platform, sender, int(payload["transaction_id"]))
            return f"已撤销流水 #{payload['transaction_id']}，当前可花余额：{self._format(self._ledger_id(event), row['balance_minor'])}。"
        if action_type == "goal_create":
            goal = goal_service.create(self._ledger_id(event), **payload)
            return f"已创建攒钱目标 #{goal['id']}：{goal['name']}。"
        if action_type == "goal_transfer":
            row = ledger_service.transfer_to_goal(platform, sender, int(payload["goal_id"]), payload["amount"], direction=payload["direction"], note=payload.get("note", ""))
            return f"目标转账完成，流水 #{row['id']}，当前可花余额：{self._format(self._ledger_id(event), row['balance_minor'])}。"
        if action_type == "recurring_create":
            rule = recurring_service.create(self._ledger_id(event), **payload)
            return f"已创建固定收支规则 #{rule['id']}，下一次执行：{rule['next_run_at']}。"
        if action_type == "recurring_change":
            rule = storage.recurring(self._ledger_id(event), int(payload["rule_id"]))
            action = payload["action"]
            if action == "pause":
                storage.update_recurring(self._ledger_id(event), int(rule["id"]), enabled=0)
                return f"固定收支规则 #{rule['id']} 已暂停。"
            if action == "resume":
                storage.update_recurring(self._ledger_id(event), int(rule["id"]), enabled=1)
                return f"固定收支规则 #{rule['id']} 已恢复。"
            if action == "edit":
                fields = payload.get("fields", {})
                ledger_id = self._ledger_id(event)
                updates: dict[str, Any] = {}
                if fields.get("amount"):
                    updates["amount_minor"] = parse_amount(fields["amount"], int(storage.get_ledger(ledger_id)["currency_precision"]))
                if fields.get("note") is not None:
                    updates["note"] = fields["note"]
                if fields.get("category"):
                    updates["category_id"], _ = storage.category(ledger_id, fields["category"], rule["flow_type"], "user")
                if fields.get("time") or fields.get("time_local"):
                    updates["time_local"] = fields.get("time") or fields.get("time_local")
                    parse_time(updates["time_local"])
                if fields.get("end_date"):
                    date.fromisoformat(fields["end_date"])
                    updates["end_date"] = fields["end_date"]
                if not updates:
                    raise FinanceError("没有可修改的固定收支字段。")
                updated = storage.update_recurring(ledger_id, int(rule["id"]), **updates)
                return f"固定收支规则 #{updated['id']} 已更新。"
            storage.update_recurring(self._ledger_id(event), int(rule["id"]), enabled=0)
            return f"固定收支规则 #{rule['id']} 已归档。"
        if action_type == "goal_change":
            action = payload["action"]
            if action == "archive":
                goal_service.archive(self._ledger_id(event), int(payload["goal_id"]))
                return f"攒钱目标 #{payload['goal_id']} 已归档。"
            goal_service.edit(
                self._ledger_id(event),
                int(payload["goal_id"]),
                name=payload.get("name") or None,
                target_amount=payload.get("target_amount") or None,
                deadline=payload.get("deadline") or None,
                priority=payload.get("priority"),
            )
            return f"攒钱目标 #{payload['goal_id']} 已更新。"
        if action_type == "category_change":
            action = payload["action"]
            ledger_id = self._ledger_id(event)
            if action == "rename":
                category_service.rename(ledger_id, int(payload["category_id"]), payload["name"])
                return "分类已重命名。"
            if action == "merge":
                category_service.merge(ledger_id, int(payload["category_id"]), int(payload["target_id"]))
                return "分类已合并，历史流水已指向保留分类。"
            category_service.archive(ledger_id, int(payload["category_id"]))
            return "分类已归档。"
        if action_type == "report_subscription":
            ledger_id = self._ledger_id(event)
            if payload["action"] == "unsubscribe":
                storage.delete_subscription(ledger_id, payload["frequency"])
                return f"{payload['frequency']}报告订阅已取消。"
            ledger = storage.get_ledger(ledger_id)
            zone = tzinfo(ledger["timezone"])
            now_local = utc_now().astimezone(zone)
            frequency = payload["frequency"]
            mapped = {"day": "daily", "week": "weekly", "month": "monthly"}
            next_local = next_recurring_datetime(
                now_local,
                mapped[frequency],
                parse_time(payload["time_local"]),
                weekday=payload.get("weekday"),
                day_of_month=now_local.day,
            )
            subscription = storage.create_or_update_subscription(
                ledger_id,
                {
                    "frequency": frequency,
                    "unified_msg_origin": payload["unified_msg_origin"],
                    "time_local": payload["time_local"],
                    "weekday": payload.get("weekday"),
                    "timezone": ledger["timezone"],
                    "next_run_at": iso_utc(next_local),
                },
            )
            return f"{frequency}报告已订阅，下一次发送：{subscription['next_run_at']}。"
        if action_type == "settings_change":
            ledger_id = self._ledger_id(event)
            storage.update_ledger_settings(
                ledger_id,
                currency=payload.get("currency"),
                timezone_name=payload.get("timezone"),
            )
            return "账本设置已更新。"
        raise FinanceError("待确认操作类型未知。")

    async def _tool_guard(self, event: AstrMessageEvent) -> tuple[str, str]:
        self._ensure_private(event)
        return self._identity(event)

    @filter.llm_tool(name="finance_record")
    async def finance_record(self, event: AstrMessageEvent, flow_type: str, amount: str, category: str = "其他", note: str = "", occurred_at: str = "") -> MessageEventResult:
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
            yield event.plain_result(self.ledger_service.render_transaction(row))  # type: ignore[union-attr]
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_search")
    async def finance_search(self, event: AstrMessageEvent, text: str = "", flow_type: str = "", category: str = "", period: str = "", transaction_id: int = 0, min_amount: str = "", max_amount: str = "", limit: int = 20) -> MessageEventResult:
        """查询账本流水。

        Args:
            text(string): 在备注或分类中搜索的文字。
            flow_type(string): 可选 income、expense、reversal 或 goal_deposit。
            category(string): 分类名称或分类关键词。
            period(string): day、week、month 或 year。
            transaction_id(number): 精确流水 ID，可选。
            min_amount(string): 最小金额，可选。
            max_amount(string): 最大金额，可选。
            limit(number): 返回条数，最多 200。
        """
        try:
            platform, sender = await self._tool_guard(event)
            ledger = self.storage.get_ledger(self._ledger_id(event))
            filters: dict[str, Any] = {"text": text or category or None, "flow_type": flow_type or None, "limit": limit}
            if transaction_id:
                filters["transaction_id"] = transaction_id
            if min_amount:
                filters["min_amount_minor"] = parse_amount(min_amount, int(ledger["currency_precision"]))
            if max_amount:
                filters["max_amount_minor"] = parse_amount(max_amount, int(ledger["currency_precision"]))
            if period:
                start, end, _ = _period_bounds(period, utc_now(), ledger["timezone"])
                filters["start_at"], filters["end_at"] = iso_utc(start), iso_utc(end)
            rows = self.ledger_service.search(platform, sender, **filters)  # type: ignore[union-attr]
            yield event.plain_result("没有找到流水。" if not rows else "\n".join(f"#{row['id']} {row['occurred_at'][:16]} {row['flow_type']} {row['amount_minor']} {row.get('category_name') or '其他'} {row['note']}" for row in rows))
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_prepare_reversal")
    async def finance_prepare_reversal(self, event: AstrMessageEvent, transaction_id: int = 0, text: str = "") -> MessageEventResult:
        """查找流水并生成撤销待确认令牌。

        Args:
            transaction_id(number): 要撤销的流水 ID。
            text(string): 备注或自然语言描述；没有 ID 时用于定位最近一笔可撤销流水。
        """
        try:
            platform, sender = await self._tool_guard(event)
            row = self.ledger_service.prepare_reversal(platform, sender, transaction_id, text)  # type: ignore[union-attr]
            token = self.storage.pending(self._ledger_id(event), "reversal", {"transaction_id": int(row["id"])}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"准备撤销流水 #{row['id']}，请确认令牌：{token}。令牌 {self.confirmation_ttl_minutes} 分钟内有效。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_recurring_create")
    async def finance_recurring_create(self, event: AstrMessageEvent, flow_type: str, amount: str, frequency: str, time_local: str = "22:00", category: str = "其他", note: str = "", weekday: int = -1, day_of_month: int = -1, month: int = -1, day: int = -1) -> MessageEventResult:
        """创建每天、每周、每月或每年的固定收支，必须确认。

        Args:
            flow_type(string): income 或 expense。
            amount(string): 每次金额。
            frequency(string): daily、weekly、monthly 或 yearly。
            time_local(string): 当地执行时间 HH:MM。
            category(string): 分类名称。
            note(string): 备注。
            weekday(number): 每周星期，周一为 0；不使用时传 -1。
            day_of_month(number): 每月日期；不使用时传 -1。
            month(number): 每年月份；不使用时传 -1。
            day(number): 每年日期；不使用时传 -1。
        """
        try:
            await self._tool_guard(event)
            if flow_type not in {"income", "expense"} or frequency not in {"daily", "weekly", "monthly", "yearly"}:
                raise FinanceError("固定收支方向或频率无效。")
            parse_time(time_local)
            ledger_id = self._ledger_id(event)
            ledger = self.storage.get_ledger(ledger_id)
            parse_amount(amount, int(ledger["currency_precision"]))
            category_id, _ = self.storage.category(ledger_id, category, flow_type, "ai")  # type: ignore[union-attr]
            payload = {"flow_type": flow_type, "amount": amount, "category_id": category_id, "note": note, "frequency": frequency, "time_local": time_local, "timezone_name": ledger["timezone"], "weekday": None if weekday < 0 else weekday, "day_of_month": None if day_of_month < 0 else day_of_month, "month": None if month < 0 else month, "day": None if day < 0 else day}
            token = self.storage.pending(ledger_id, "recurring_create", payload, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"固定收支规则待确认，令牌：{token}。确认后才会生效。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_recurring_change")
    async def finance_recurring_change(self, event: AstrMessageEvent, rule_id: int, action: str, amount: str = "", category: str = "", time_local: str = "", note: str = "", end_date: str = "") -> MessageEventResult:
        """暂停、恢复或归档固定收支规则，必须确认。

        Args:
            rule_id(number): 固定收支规则 ID。
            action(string): pause、resume 或 archive。
            amount(string): edit 时的新金额。
            category(string): edit 时的新分类。
            time_local(string): edit 时的新执行时间。
            note(string): edit 时的新备注。
            end_date(string): edit 时的新结束日期。
        """
        try:
            await self._tool_guard(event)
            if action not in {"pause", "resume", "archive", "edit"}:
                raise FinanceError("action 必须是 pause、resume、archive 或 edit。")
            ledger_id = self._ledger_id(event)
            self.storage.recurring(ledger_id, rule_id)
            fields = {"amount": amount, "category": category, "time_local": time_local, "note": note, "end_date": end_date}
            if action == "edit" and not any(fields.values()):
                raise FinanceError("edit 至少需要提供一个修改字段。")
            if amount:
                parse_amount(amount, int(self.storage.get_ledger(ledger_id)["currency_precision"]))
            if time_local:
                parse_time(time_local)
            if end_date:
                date.fromisoformat(end_date)
            token = self.storage.pending(ledger_id, "recurring_change", {"rule_id": rule_id, "action": action, "fields": fields}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"已生成固定收支变更待确认操作，令牌：{token}。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_recurring_list")
    async def finance_recurring_list(self, event: AstrMessageEvent) -> MessageEventResult:
        """查询固定收支规则和下一次执行时间。"""
        try:
            await self._tool_guard(event)
            rows = self.storage.list_recurring(self._ledger_id(event))  # type: ignore[union-attr]
            yield event.plain_result("没有固定收支规则。" if not rows else "\n".join(f"#{row['id']} {row['flow_type']} {row['amount_minor']} {row['frequency']} {row['time_local']} {row['next_run_at']}" for row in rows))
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_goal_manage")
    async def finance_goal_manage(self, event: AstrMessageEvent, action: str, name: str = "", target_amount: str = "", deadline: str = "", priority: int = 0, goal_id: int = 0) -> MessageEventResult:
        """创建、编辑、查询或归档攒钱目标。

        Args:
            action(string): create、list、edit 或 archive。
            name(string): 目标名称。
            target_amount(string): 目标金额。
            deadline(string): 截止日期 YYYY-MM-DD。
            priority(number): 优先级。
            goal_id(number): 编辑或归档时的目标 ID。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            if action == "list":
                rows = self.goal_service.list(ledger_id)  # type: ignore[union-attr]
                yield event.plain_result("没有攒钱目标。" if not rows else "\n".join(f"#{row['id']} {row['name']} {row['balance_minor']}/{row['target_amount_minor']}" for row in rows))
                return
            if action == "create":
                parse_amount(target_amount, int(self.storage.get_ledger(ledger_id)["currency_precision"]))
                if deadline:
                    date.fromisoformat(deadline)
                token = self.storage.pending(ledger_id, "goal_create", {"name": name, "target_amount": target_amount, "deadline": deadline or None, "priority": priority}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
                yield event.plain_result(f"创建目标待确认，令牌：{token}。")
                return
            if action not in {"edit", "archive"}:
                raise FinanceError("action 必须是 create、list、edit 或 archive。")
            goal = next((row for row in self.storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == goal_id), None)
            if not goal or goal["archived"]:
                raise FinanceError("攒钱目标不存在或已归档。")
            if target_amount:
                parse_amount(target_amount, int(self.storage.get_ledger(ledger_id)["currency_precision"]))
            if deadline:
                date.fromisoformat(deadline)
            token = self.storage.pending(ledger_id, "goal_change", {"goal_id": goal_id, "action": action, "name": name, "target_amount": target_amount, "deadline": deadline, "priority": priority}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"目标变更待确认，令牌：{token}。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_goal_transfer")
    async def finance_goal_transfer(self, event: AstrMessageEvent, goal_id: int, amount: str, direction: str = "deposit", note: str = "") -> MessageEventResult:
        """向攒钱目标存钱或从目标取回，生成确认操作。

        Args:
            goal_id(number): 攒钱目标 ID。
            amount(string): 转账金额。
            direction(string): deposit 存入或 withdraw 取回。
            note(string): 备注。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            if direction not in {"deposit", "withdraw"}:
                raise FinanceError("direction 必须是 deposit 或 withdraw。")
            goal = next((row for row in self.storage.list_goals(ledger_id, include_archived=True) if int(row["id"]) == goal_id), None)
            if not goal or goal["archived"]:
                raise FinanceError("攒钱目标不存在或已归档。")
            parse_amount(amount, int(self.storage.get_ledger(ledger_id)["currency_precision"]))
            token = self.storage.pending(ledger_id, "goal_transfer", {"goal_id": goal_id, "amount": amount, "direction": direction, "note": note}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"目标转账待确认，令牌：{token}。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_category_manage")
    async def finance_category_manage(self, event: AstrMessageEvent, action: str = "list", category_id: int = 0, target_id: int = 0, name: str = "") -> MessageEventResult:
        """查询、重命名、合并或归档分类。

        Args:
            action(string): list、rename、merge 或 archive。
            category_id(number): 分类 ID。
            target_id(number): 合并目标分类 ID。
            name(string): 重命名后的分类名称。
        """
        try:
            await self._tool_guard(event)
            ledger_id = self._ledger_id(event)
            if action == "list":
                rows = self.category_service.list(ledger_id)  # type: ignore[union-attr]
                yield event.plain_result("分类：" + "、".join(row["name"] for row in rows))
                return
            if action not in {"rename", "merge", "archive"}:
                raise FinanceError("action 必须是 list、rename、merge 或 archive。")
            if not any(int(row["id"]) == category_id for row in self.category_service.list(ledger_id)):  # type: ignore[union-attr]
                raise FinanceError("分类不存在或已归档。")
            if action == "rename" and not name.strip():
                raise FinanceError("重命名必须提供新名称。")
            if action == "merge" and not any(int(row["id"]) == target_id for row in self.category_service.list(ledger_id)):  # type: ignore[union-attr]
                raise FinanceError("合并目标分类不存在或已归档。")
            token = self.storage.pending(ledger_id, "category_change", {"action": action, "category_id": category_id, "target_id": target_id, "name": name}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"分类变更待确认，令牌：{token}。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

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
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_report_subscribe")
    async def finance_report_subscribe(self, event: AstrMessageEvent, frequency: str, time_local: str = "22:00", action: str = "subscribe", weekday: int = 6) -> MessageEventResult:
        """订阅、修改或取消日报、周报或月报，必须确认。

        Args:
            frequency(string): day、week 或 month。
            time_local(string): 当地发送时间 HH:MM。
            action(string): subscribe、update 或 unsubscribe。
            weekday(number): 周报发送星期，周一为 0。
        """
        try:
            await self._tool_guard(event)
            if frequency not in {"day", "week", "month"} or action not in {"subscribe", "update", "unsubscribe"}:
                raise FinanceError("报告频率或动作无效。")
            parse_time(time_local)
            if not 0 <= weekday <= 6:
                raise FinanceError("weekday 必须是 0 到 6。")
            token = self.storage.pending(self._ledger_id(event), "report_subscription", {"frequency": frequency, "time_local": time_local, "action": action, "weekday": weekday, "unified_msg_origin": event.unified_msg_origin}, self.confirmation_ttl_minutes)  # type: ignore[union-attr]
            yield event.plain_result(f"定时报告变更待确认，令牌：{token}。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_confirm_action")
    async def finance_confirm_action(self, event: AstrMessageEvent, token: str) -> MessageEventResult:
        """执行之前生成的待确认操作。

        Args:
            token(string): 待确认操作令牌。
        """
        try:
            self._ensure_private(event)
            yield event.plain_result(self._confirm(event, token))
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_cancel_action")
    async def finance_cancel_action(self, event: AstrMessageEvent, token: str) -> MessageEventResult:
        """取消之前生成的待确认操作。

        Args:
            token(string): 待取消操作令牌。
        """
        try:
            await self._tool_guard(event)
            self.storage.cancel_pending(self._ledger_id(event), token)  # type: ignore[union-attr]
            yield event.plain_result("已取消待确认操作。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")
