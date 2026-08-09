from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta

from .domain import iso_utc, next_recurring_datetime, parse_time, tzinfo, utc_now
from .ledger_service import LedgerService
from .report_service import ReportService, _period_bounds
from .storage import Storage

logger = logging.getLogger(__name__)

ReportSender = Callable[[dict, str, str | None], Awaitable[None]]
ReportAnalyzer = Callable[[dict], Awaitable[str | None]]
ChartRenderer = Callable[[dict], Awaitable[str | None]]


class FinanceScheduler:
    def __init__(
        self,
        storage: Storage,
        ledger_service: LedgerService,
        report_service: ReportService,
        *,
        interval_seconds: int = 5,
        report_sender: ReportSender | None = None,
        report_analyzer: ReportAnalyzer | None = None,
        chart_renderer: ChartRenderer | None = None,
    ):
        self.storage = storage
        self.ledger_service = ledger_service
        self.report_service = report_service
        self.interval_seconds = max(1, int(interval_seconds))
        self.report_sender = report_sender
        self.report_analyzer = report_analyzer
        self.chart_renderer = chart_renderer
        self._task: asyncio.Task | None = None
        self._stopping = asyncio.Event()

    def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="disciplined-finance-scheduler")

    async def stop(self) -> None:
        self._stopping.set()
        if self._task:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while not self._stopping.is_set():
            try:
                self.storage.connection.execute("SELECT 1")
                self._execute_recurring()
                await self._send_due_reports()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Finance scheduler tick failed")
            try:
                await asyncio.wait_for(self._stopping.wait(), timeout=self.interval_seconds)
            except asyncio.TimeoutError:
                continue

    def _execute_recurring(self) -> None:
        from .recurring_service import RecurringService

        RecurringService(self.storage, self.ledger_service).execute_due(limit=100)

    def _subscription_window(self, subscription: dict, ledger: dict) -> tuple[datetime, datetime, str]:
        zone = tzinfo(subscription["timezone"])
        end = datetime.fromisoformat(subscription["next_run_at"])
        if subscription.get("last_period_end"):
            start = datetime.fromisoformat(subscription["last_period_end"])
            label = f"{start.astimezone(zone).date().isoformat()} 至 {(end.astimezone(zone).date() - timedelta(days=1)).isoformat()}"
            return start, end, label
        start, _unused_end, label = _period_bounds(
            subscription["frequency"], end - timedelta(seconds=1), ledger["timezone"]
        )
        return start, end, label

    async def _send_due_reports(self) -> None:
        if not self.report_sender:
            return
        for subscription in self.storage.list_due_reports(iso_utc(utc_now())):
            ledger = self.storage.get_ledger(int(subscription["ledger_id"]))
            start, end, label = self._subscription_window(subscription, ledger)
            report = self.report_service.build_window(
                int(ledger["id"]), start, end, label, subscription["frequency"]
            )
            report["unified_msg_origin"] = subscription["unified_msg_origin"]
            if subscription.get("last_period_end"):
                report["late_adjustments"] = [
                    row for row in report["transactions"]
                    if row["created_at"] > subscription["last_period_end"]
                    and row["occurred_at"] < subscription["last_period_end"]
                ]
            text = self.report_service.render(report)
            if self.report_analyzer:
                try:
                    analysis = await self.report_analyzer(report)
                    text = self.report_service.render(report, analysis)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Finance scheduled AI analysis unavailable: %s", exc)
            chart = None
            if self.chart_renderer:
                try:
                    chart = await asyncio.wait_for(self.chart_renderer(report), timeout=10)
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Finance scheduled chart rendering unavailable: %s", exc)
            await self.report_sender(subscription, text, chart)
            self.storage.mark_job_run(f"report:{subscription['id']}:{subscription['next_run_at']}")
            run_at = datetime.fromisoformat(subscription["next_run_at"])
            zone = tzinfo(subscription["timezone"])
            local_after = run_at.astimezone(zone)
            next_local = next_recurring_datetime(
                local_after,
                {"day": "daily", "week": "weekly", "month": "monthly"}.get(subscription["frequency"], "monthly"),
                parse_time(subscription["time_local"]),
                weekday=subscription["weekday"],
                day_of_month=local_after.day,
            )
            self.storage.update_subscription(
                int(subscription["id"]),
                next_run_at=iso_utc(next_local),
                last_period_end=subscription["next_run_at"],
            )
