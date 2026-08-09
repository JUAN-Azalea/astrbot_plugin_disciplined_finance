from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime

from .domain import iso_utc, next_recurring_datetime, parse_time, tzinfo, utc_now
from .ledger_service import LedgerService
from .report_service import ReportService
from .storage import Storage

logger = logging.getLogger(__name__)

ReportSender = Callable[[dict, str], Awaitable[None]]


class FinanceScheduler:
    def __init__(
        self,
        storage: Storage,
        ledger_service: LedgerService,
        report_service: ReportService,
        *,
        interval_seconds: int = 5,
        report_sender: ReportSender | None = None,
    ):
        self.storage = storage
        self.ledger_service = ledger_service
        self.report_service = report_service
        self.interval_seconds = max(1, int(interval_seconds))
        self.report_sender = report_sender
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
        # Import lazily so this scheduler remains easy to unit-test with a fake service.
        from .recurring_service import RecurringService

        RecurringService(self.storage, self.ledger_service).execute_due(limit=100)

    async def _send_due_reports(self) -> None:
        if not self.report_sender:
            return
        for subscription in self.storage.list_due_reports(iso_utc(utc_now())):
            ledger = self.storage.get_ledger(int(subscription["ledger_id"]))
            report = self.report_service.build(int(ledger["id"]), subscription["frequency"])
            text = self.report_service.render(report)
            await self.report_sender(subscription, text)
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
