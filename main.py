from __future__ import annotations

import csv
import hashlib
import io
import json
import shlex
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
    parse_time,
    tzinfo,
    utc_now,
)
from .disciplined_finance.goal_service import GoalService
from .disciplined_finance.ledger_service import LedgerService
from .disciplined_finance.recurring_service import RecurringService
from .disciplined_finance.report_service import ReportService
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

    async def initialize(self):
        from astrbot.core.utils.astrbot_path import get_astrbot_data_path

        config = self.context.get_config() or {}
        data_dir = Path(get_astrbot_data_path()) / "plugin_data" / PLUGIN_NAME
        self.storage = Storage(data_dir / "ledger.sqlite3")
        self.ledger_service = LedgerService(self.storage)
        self.category_service = CategoryService(self.storage)
        self.goal_service = GoalService(self.storage)
        self.recurring_service = RecurringService(self.storage, self.ledger_service)
        self.report_service = ReportService(self.storage)
        self.scheduler = FinanceScheduler(
            self.storage,
            self.ledger_service,
            self.report_service,
            interval_seconds=int(config.get("scheduler_interval_seconds", 5)),
            report_sender=self._send_scheduled_report,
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

    async def _send_scheduled_report(self, subscription: dict[str, Any], text: str) -> None:
        try:
            from astrbot.api.event import MessageChain

            await self.context.send_message(subscription["unified_msg_origin"], MessageChain().message(text))
        except Exception:  # noqa: BLE001
            logger.exception("Failed to send scheduled finance report")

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
        yield event.plain_result(reply)

    async def _command(self, event: AstrMessageEvent, tokens: list[str]) -> str:
        if not tokens or tokens[0] in {"help", "帮助"}:
            return (
                "用法：/finance add income|expense 金额 category=分类 note=备注；"
                "/finance balance；/finance list；/finance undo 流水ID；"
                "/finance goal list|add；/finance recurring list；/finance report now；"
                "/finance confirm 令牌；/finance cancel 令牌；/finance export csv|json"
            )
        action = tokens[0].lower()
        storage, ledger_service, category_service, _goal_service, _recurring_service, report_service = self._services()
        platform, sender = self._identity(event)
        if action == "balance":
            result = ledger_service.balance(platform, sender)
            return f"当前可花余额：{self._format(int(result['ledger']['id']), result['balance_minor'])}。"
        if action == "add":
            if len(tokens) < 3 or tokens[1].lower() not in {"income", "expense"}:
                raise FinanceError("用法：/finance add income|expense 金额 category=分类 note=备注")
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
            rows = ledger_service.search(platform, sender, text=fields.get("text"), flow_type=fields.get("flow_type"), limit=int(fields.get("limit", 20)))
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
            token = storage.pending(self._ledger_id(event), "reversal", {"transaction_id": int(tokens[1])})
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
        if action == "report":
            period = tokens[1] if len(tokens) > 1 else "month"
            report = report_service.build(self._ledger_id(event), period)
            return report_service.render(report)
        if action == "category":
            rows = category_service.list(self._ledger_id(event))
            return "分类：" + "、".join(row["name"] for row in rows)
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
        if not tokens or tokens[0] == "list":
            rows = self.goal_service.list(self._ledger_id(event))  # type: ignore[union-attr]
            if not rows:
                return "还没有攒钱目标。"
            return "\n".join(
                f"#{row['id']} {row['name']}：{self._format(self._ledger_id(event), row['balance_minor'])}/{self._format(self._ledger_id(event), row['target_amount_minor'])}"
                for row in rows
            )
        if tokens[0] == "add" and len(tokens) >= 3:
            fields = self._fields(tokens[3:])
            token = self.storage.pending(
                self._ledger_id(event), "goal_create",
                {"name": tokens[1], "target_amount": tokens[2], "deadline": fields.get("deadline"), "priority": int(fields.get("priority", 0))},
            )  # type: ignore[union-attr]
            return f"请发送 /finance confirm {token} 确认创建攒钱目标。"
        raise FinanceError("用法：/finance goal list 或 /finance goal add 名称 目标金额 deadline=YYYY-MM-DD")

    def _recurring_command(self, event: AstrMessageEvent, tokens: list[str]) -> str:
        if not tokens or tokens[0] == "list":
            rows = self.recurring_service.storage.list_recurring(self._ledger_id(event))  # type: ignore[union-attr]
            if not rows:
                return "还没有固定收支规则。"
            return "\n".join(
                f"#{row['id']} {row['flow_type']} {row['amount_minor']} {row['frequency']} {row['time_local']} {'启用' if row['enabled'] else '暂停'}"
                for row in rows
            )
        raise FinanceError("固定收支变更请使用自然语言或 LLM Tool；命令查询使用 /finance recurring list。")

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
            zone = tzinfo(DEFAULT_TIMEZONE)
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
                    "timezone": DEFAULT_TIMEZONE,
                    "next_run_at": iso_utc(next_local),
                },
            )
            return f"{frequency}报告已订阅，下一次发送：{subscription['next_run_at']}。"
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
    async def finance_search(self, event: AstrMessageEvent, text: str = "", flow_type: str = "", limit: int = 20) -> MessageEventResult:
        """查询账本流水。

        Args:
            text(string): 在备注或分类中搜索的文字。
            flow_type(string): 可选 income、expense、reversal 或 goal_deposit。
            limit(number): 返回条数，最多 200。
        """
        try:
            platform, sender = await self._tool_guard(event)
            rows = self.ledger_service.search(platform, sender, text=text or None, flow_type=flow_type or None, limit=limit)  # type: ignore[union-attr]
            yield event.plain_result("没有找到流水。" if not rows else "\n".join(f"#{row['id']} {row['occurred_at'][:16]} {row['flow_type']} {row['amount_minor']} {row.get('category_name') or '其他'} {row['note']}" for row in rows))
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_prepare_reversal")
    async def finance_prepare_reversal(self, event: AstrMessageEvent, transaction_id: int) -> MessageEventResult:
        """查找流水并生成撤销待确认令牌。

        Args:
            transaction_id(number): 要撤销的流水 ID。
        """
        try:
            platform, sender = await self._tool_guard(event)
            row = self.ledger_service.prepare_reversal(platform, sender, transaction_id)  # type: ignore[union-attr]
            token = self.storage.pending(self._ledger_id(event), "reversal", {"transaction_id": transaction_id})  # type: ignore[union-attr]
            yield event.plain_result(f"准备撤销流水 #{row['id']}，请确认令牌：{token}。令牌 10 分钟内有效。")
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
            category_id, _ = self.storage.category(self._ledger_id(event), category, "income" if flow_type == "income" else "expense", "ai")  # type: ignore[union-attr]
            payload = {"flow_type": flow_type, "amount": amount, "category_id": category_id, "note": note, "frequency": frequency, "time_local": time_local, "timezone_name": DEFAULT_TIMEZONE, "weekday": None if weekday < 0 else weekday, "day_of_month": None if day_of_month < 0 else day_of_month, "month": None if month < 0 else month, "day": None if day < 0 else day}
            token = self.storage.pending(self._ledger_id(event), "recurring_create", payload)  # type: ignore[union-attr]
            yield event.plain_result(f"固定收支规则待确认，令牌：{token}。确认后才会生效。")
        except FinanceError as exc:
            yield event.plain_result(f"操作未完成：{exc}")

    @filter.llm_tool(name="finance_recurring_change")
    async def finance_recurring_change(self, event: AstrMessageEvent, rule_id: int, action: str) -> MessageEventResult:
        """暂停、恢复或归档固定收支规则，必须确认。

        Args:
            rule_id(number): 固定收支规则 ID。
            action(string): pause、resume 或 archive。
        """
        try:
            await self._tool_guard(event)
            if action not in {"pause", "resume", "archive"}:
                raise FinanceError("action 必须是 pause、resume 或 archive。")
            token = self.storage.pending(self._ledger_id(event), "recurring_change", {"rule_id": rule_id, "action": action})  # type: ignore[union-attr]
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
                token = self.storage.pending(ledger_id, "goal_create", {"name": name, "target_amount": target_amount, "deadline": deadline or None, "priority": priority})  # type: ignore[union-attr]
                yield event.plain_result(f"创建目标待确认，令牌：{token}。")
                return
            token = self.storage.pending(ledger_id, "goal_change", {"goal_id": goal_id, "action": action, "name": name, "target_amount": target_amount, "deadline": deadline, "priority": priority})  # type: ignore[union-attr]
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
            token = self.storage.pending(self._ledger_id(event), "goal_transfer", {"goal_id": goal_id, "amount": amount, "direction": direction, "note": note})  # type: ignore[union-attr]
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
            token = self.storage.pending(ledger_id, "category_change", {"action": action, "category_id": category_id, "target_id": target_id, "name": name})  # type: ignore[union-attr]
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
            yield event.plain_result(self.report_service.render(report))  # type: ignore[union-attr]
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
            token = self.storage.pending(self._ledger_id(event), "report_subscription", {"frequency": frequency, "time_local": time_local, "action": action, "weekday": weekday, "unified_msg_origin": event.unified_msg_origin})  # type: ignore[union-attr]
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
