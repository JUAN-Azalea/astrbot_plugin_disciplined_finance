from __future__ import annotations

import json
import secrets
import sqlite3
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from .domain import (
    DEFAULT_CURRENCY,
    DEFAULT_TIMEZONE,
    FinanceError,
    iso_utc,
    normalize_text,
    utc_now,
)
from .migrations import apply_migrations

DEFAULT_CATEGORIES = (
    ("餐饮", "expense"),
    ("交通", "expense"),
    ("住房", "expense"),
    ("购物", "expense"),
    ("医疗", "expense"),
    ("教育", "expense"),
    ("娱乐", "expense"),
    ("通讯", "expense"),
    ("订阅", "expense"),
    ("人情", "expense"),
    ("工资", "income"),
    ("奖金", "income"),
    ("退款", "income"),
    ("其他", "both"),
)

CATEGORY_ALIASES = {
    "吃饭": "餐饮",
    "吃东西": "餐饮",
    "饭钱": "餐饮",
    "咖啡": "餐饮",
    "打车": "交通",
    "公交": "交通",
    "地铁": "交通",
    "房租": "住房",
    "日用品": "购物",
    "网购": "购物",
    "药品": "医疗",
    "看病": "医疗",
    "学费": "教育",
    "游戏": "娱乐",
    "话费": "通讯",
    "会员": "订阅",
    "工资": "工资",
    "奖金": "奖金",
    "退货": "退款",
}


class Storage:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(self.path, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.connection.execute("PRAGMA foreign_keys = ON")
        self.connection.execute("PRAGMA journal_mode = WAL")
        self.connection.execute("PRAGMA busy_timeout = 5000")
        with self.transaction():
            apply_migrations(self.connection)

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                self.connection.execute("BEGIN IMMEDIATE")
                yield self.connection
                self.connection.commit()
            except Exception:
                self.connection.rollback()
                raise

    def close(self) -> None:
        with self._lock:
            self.connection.close()

    def _row(self, cursor: sqlite3.Cursor) -> dict[str, Any] | None:
        row = cursor.fetchone()
        return dict(row) if row else None

    def _rows(self, cursor: sqlite3.Cursor) -> list[dict[str, Any]]:
        return [dict(row) for row in cursor.fetchall()]

    def get_or_create_ledger(
        self,
        platform: str,
        user_id: str,
        currency: str = DEFAULT_CURRENCY,
        currency_precision: int = 2,
        timezone_name: str = DEFAULT_TIMEZONE,
    ) -> dict[str, Any]:
        now = iso_utc(utc_now())
        with self.transaction() as db:
            row = self._row(
                db.execute(
                    "SELECT * FROM ledgers WHERE platform=? AND user_id=?",
                    (platform, str(user_id)),
                )
            )
            if row:
                return row
            db.execute(
                """INSERT INTO ledgers(platform,user_id,currency,currency_precision,timezone,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?)""",
                (platform, str(user_id), currency, currency_precision, timezone_name, now, now),
            )
            ledger = self._row(db.execute("SELECT * FROM ledgers WHERE id=last_insert_rowid()"))
            assert ledger is not None
            db.execute(
                "INSERT INTO buckets(ledger_id,kind,name) VALUES(?,?,?)",
                (ledger["id"], "spendable", "可花资金"),
            )
            for name, direction in DEFAULT_CATEGORIES:
                db.execute(
                    """INSERT OR IGNORE INTO categories
                       (ledger_id,name,normalized_name,direction,source,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (ledger["id"], name, normalize_text(name), direction, "system", now),
                )
            return ledger

    def get_ledger(self, ledger_id: int) -> dict[str, Any]:
        row = self._row(self.connection.execute("SELECT * FROM ledgers WHERE id=?", (ledger_id,)))
        if not row:
            raise FinanceError("账本不存在。")
        return row

    def update_ledger_settings(self, ledger_id: int, *, currency: str | None = None, timezone_name: str | None = None) -> None:
        ledger = self.get_ledger(ledger_id)
        if currency:
            currency = currency.strip().upper()
            if len(currency) != 3 or not currency.isalpha():
                raise FinanceError("币种必须是 3 位字母代码，例如 CNY。")
            if currency != ledger["currency"]:
                count = self.connection.execute(
                    "SELECT COUNT(*) FROM transactions WHERE ledger_id=?", (ledger_id,)
                ).fetchone()[0]
                if count:
                    raise FinanceError("已有流水后不能切换币种。")
        fields, values = [], []
        if currency:
            fields.append("currency=?")
            values.append(currency.upper())
        if timezone_name:
            from .domain import tzinfo

            tzinfo(timezone_name)
            fields.append("timezone=?")
            values.append(timezone_name)
        if fields:
            values.extend([iso_utc(utc_now()), ledger_id])
            with self.transaction() as db:
                db.execute(f"UPDATE ledgers SET {', '.join(fields)}, updated_at=? WHERE id=?", values)

    def bucket(self, ledger_id: int, kind: str = "spendable", name: str = "可花资金") -> int:
        row = self._row(
            self.connection.execute(
                "SELECT id FROM buckets WHERE ledger_id=? AND kind=? AND name=?",
                (ledger_id, kind, name),
            )
        )
        if not row:
            with self.transaction() as db:
                db.execute("INSERT INTO buckets(ledger_id,kind,name) VALUES(?,?,?)", (ledger_id, kind, name))
                return int(db.execute("SELECT last_insert_rowid()").fetchone()[0])
        return int(row["id"])

    def category(
        self,
        ledger_id: int,
        name: str,
        direction: str = "both",
        source: str = "user",
        create: bool = True,
    ) -> tuple[int, bool]:
        normalized = normalize_text(name)
        alias_name = CATEGORY_ALIASES.get(normalized)
        if alias_name:
            normalized = normalize_text(alias_name)
        row = self._row(
            self.connection.execute(
                """SELECT id,name,archived FROM categories
                   WHERE ledger_id=? AND normalized_name=? AND merged_into IS NULL""",
                (ledger_id, normalized),
            )
        )
        if row:
            if row["archived"]:
                raise FinanceError(f"分类“{row['name']}”已归档。")
            return int(row["id"]), False
        candidates = self._rows(
            self.connection.execute(
                "SELECT id,name,normalized_name,archived FROM categories WHERE ledger_id=? AND archived=0 AND merged_into IS NULL",
                (ledger_id,),
            )
        )
        closest = max(
            candidates,
            key=lambda item: SequenceMatcher(None, normalized, item["normalized_name"]).ratio(),
            default=None,
        )
        if closest and SequenceMatcher(None, normalized, closest["normalized_name"]).ratio() >= 0.88:
            return int(closest["id"]), False
        if not create:
            raise FinanceError(f"分类不存在：{name}")
        now = iso_utc(utc_now())
        with self.transaction() as db:
            try:
                db.execute(
                    """INSERT INTO categories(ledger_id,name,normalized_name,direction,source,created_at)
                       VALUES(?,?,?,?,?,?)""",
                    (ledger_id, name.strip(), normalized, direction, source, now),
                )
            except sqlite3.IntegrityError as exc:
                existing = db.execute(
                    "SELECT id FROM categories WHERE ledger_id=? AND normalized_name=?",
                    (ledger_id, normalized),
                ).fetchone()
                if existing:
                    return int(existing[0]), False
                raise FinanceError("无法创建分类。") from exc
            return int(db.execute("SELECT last_insert_rowid()").fetchone()[0]), True

    def list_categories(self, ledger_id: int, include_archived: bool = False) -> list[dict[str, Any]]:
        where = "" if include_archived else "AND archived=0"
        return self._rows(
            self.connection.execute(
                f"SELECT * FROM categories WHERE ledger_id=? {where} ORDER BY archived, name",
                (ledger_id,),
            )
        )

    def rename_category(self, ledger_id: int, category_id: int, name: str) -> None:
        normalized = normalize_text(name)
        with self.transaction() as db:
            if not db.execute(
                "SELECT 1 FROM categories WHERE id=? AND ledger_id=?", (category_id, ledger_id)
            ).fetchone():
                raise FinanceError("分类不存在。")
            try:
                db.execute(
                    "UPDATE categories SET name=?,normalized_name=? WHERE id=? AND ledger_id=?",
                    (name.strip(), normalized, category_id, ledger_id),
                )
            except sqlite3.IntegrityError as exc:
                raise FinanceError("已经存在同名分类。") from exc

    def merge_categories(self, ledger_id: int, source_id: int, target_id: int) -> None:
        if source_id == target_id:
            raise FinanceError("不能把分类合并到自身。")
        with self.transaction() as db:
            source = db.execute(
                "SELECT id FROM categories WHERE id=? AND ledger_id=? AND archived=0",
                (source_id, ledger_id),
            ).fetchone()
            target = db.execute(
                "SELECT id FROM categories WHERE id=? AND ledger_id=? AND archived=0",
                (target_id, ledger_id),
            ).fetchone()
            if not source or not target:
                raise FinanceError("源分类或目标分类不存在。")
            db.execute("UPDATE transactions SET category_id=? WHERE category_id=?", (target_id, source_id))
            db.execute(
                "UPDATE categories SET archived=1, merged_into=? WHERE id=? AND ledger_id=?",
                (target_id, source_id, ledger_id),
            )

    def archive_category(self, ledger_id: int, category_id: int) -> None:
        with self.transaction() as db:
            db.execute(
                "UPDATE categories SET archived=1 WHERE id=? AND ledger_id=?",
                (category_id, ledger_id),
            )

    def create_transaction(
        self,
        ledger_id: int,
        *,
        amount_minor: int,
        source_bucket_id: int | None,
        target_bucket_id: int | None,
        flow_type: str,
        category_id: int | None,
        note: str,
        occurred_at: str,
        source: str,
        recurring_rule_id: int | None = None,
        reversal_of: int | None = None,
        idempotency_key: str | None = None,
        message_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        if amount_minor <= 0:
            raise FinanceError("流水金额必须大于 0。")
        if source_bucket_id is None and target_bucket_id is None:
            raise FinanceError("流水必须至少有一个资金流向。")
        with self.transaction() as db:
            if idempotency_key:
                existing = self._row(
                    db.execute("SELECT * FROM transactions WHERE idempotency_key=?", (idempotency_key,))
                )
                if existing:
                    return existing, False
            now = iso_utc(utc_now())
            db.execute(
                """INSERT INTO transactions
                   (ledger_id,amount_minor,source_bucket_id,target_bucket_id,flow_type,category_id,note,
                    occurred_at,created_at,source,recurring_rule_id,reversal_of,idempotency_key,message_key)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ledger_id,
                    amount_minor,
                    source_bucket_id,
                    target_bucket_id,
                    flow_type,
                    category_id,
                    note[:500],
                    occurred_at,
                    now,
                    source,
                    recurring_rule_id,
                    reversal_of,
                    idempotency_key,
                    message_key,
                ),
            )
            row = self._row(db.execute("SELECT * FROM transactions WHERE id=last_insert_rowid()"))
            assert row is not None
            return row, True

    def transaction_by_id(self, ledger_id: int, transaction_id: int) -> dict[str, Any]:
        row = self._row(
            self.connection.execute(
                "SELECT * FROM transactions WHERE id=? AND ledger_id=?", (transaction_id, ledger_id)
            )
        )
        if not row:
            raise FinanceError("流水不存在。")
        return row

    def find_reversal_candidate(self, ledger_id: int, text: str = "") -> dict[str, Any]:
        rows = self.list_transactions(ledger_id, text=text or None, limit=50)
        rows = [
            row for row in rows
            if row["flow_type"] in {"income", "expense", "opening", "adjustment"}
            and not self.reversal_for(ledger_id, int(row["id"]))
        ]
        if not rows and text:
            rows = self.list_transactions(ledger_id, limit=50)
            rows = [
                row for row in rows
                if row["flow_type"] in {"income", "expense", "opening", "adjustment"}
                and not self.reversal_for(ledger_id, int(row["id"]))
            ]
        if not rows:
            raise FinanceError("找不到可撤销的流水。")
        if len(rows) > 1 and text and not any(word in text for word in ("刚才", "最近", "上一笔", "那笔")):
            raise FinanceError("匹配到多笔流水，请提供流水 ID 或更具体的备注。")
        return rows[0]

    def reversal_for(self, ledger_id: int, transaction_id: int) -> dict[str, Any] | None:
        return self._row(
            self.connection.execute(
                "SELECT * FROM transactions WHERE ledger_id=? AND reversal_of=?",
                (ledger_id, transaction_id),
            )
        )

    def list_transactions(
        self,
        ledger_id: int,
        *,
        start_at: str | None = None,
        end_at: str | None = None,
        category_id: int | None = None,
        flow_type: str | None = None,
        text: str | None = None,
        transaction_id: int | None = None,
        min_amount_minor: int | None = None,
        max_amount_minor: int | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses = ["t.ledger_id=?"]
        params: list[Any] = [ledger_id]
        if start_at:
            clauses.append("t.occurred_at>=?")
            params.append(start_at)
        if end_at:
            clauses.append("t.occurred_at<?")
            params.append(end_at)
        if category_id:
            clauses.append("t.category_id=?")
            params.append(category_id)
        if flow_type:
            clauses.append("t.flow_type=?")
            params.append(flow_type)
        if transaction_id:
            clauses.append("t.id=?")
            params.append(int(transaction_id))
        if min_amount_minor is not None:
            clauses.append("t.amount_minor>=?")
            params.append(int(min_amount_minor))
        if max_amount_minor is not None:
            clauses.append("t.amount_minor<=?")
            params.append(int(max_amount_minor))
        if text:
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            clauses.append("(t.note LIKE ? ESCAPE '\\' OR c.name LIKE ? ESCAPE '\\')")
            params.extend([f"%{escaped}%", f"%{escaped}%"])
        params.append(max(1, min(int(limit), 200)))
        return self._rows(
            self.connection.execute(
                f"""SELECT t.*, c.name AS category_name
                    FROM transactions t LEFT JOIN categories c ON c.id=t.category_id
                    WHERE {' AND '.join(clauses)}
                    ORDER BY t.occurred_at DESC, t.id DESC LIMIT ?""",
                params,
            )
        )

    def balance(self, ledger_id: int) -> int:
        spendable = self.bucket(ledger_id)
        incoming = self.connection.execute(
            "SELECT COALESCE(SUM(amount_minor),0) FROM transactions WHERE ledger_id=? AND target_bucket_id=?",
            (ledger_id, spendable),
        ).fetchone()[0]
        outgoing = self.connection.execute(
            "SELECT COALESCE(SUM(amount_minor),0) FROM transactions WHERE ledger_id=? AND source_bucket_id=?",
            (ledger_id, spendable),
        ).fetchone()[0]
        return int(incoming) - int(outgoing)

    def balance_at(self, ledger_id: int, before_at: str) -> int:
        spendable = self.bucket(ledger_id)
        incoming = self.connection.execute(
            "SELECT COALESCE(SUM(amount_minor),0) FROM transactions WHERE ledger_id=? AND target_bucket_id=? AND occurred_at<?",
            (ledger_id, spendable, before_at),
        ).fetchone()[0]
        outgoing = self.connection.execute(
            "SELECT COALESCE(SUM(amount_minor),0) FROM transactions WHERE ledger_id=? AND source_bucket_id=? AND occurred_at<?",
            (ledger_id, spendable, before_at),
        ).fetchone()[0]
        return int(incoming) - int(outgoing)

    def goal_balance(self, ledger_id: int, bucket_id: int) -> int:
        incoming = self.connection.execute(
            "SELECT COALESCE(SUM(amount_minor),0) FROM transactions WHERE ledger_id=? AND target_bucket_id=?",
            (ledger_id, bucket_id),
        ).fetchone()[0]
        outgoing = self.connection.execute(
            "SELECT COALESCE(SUM(amount_minor),0) FROM transactions WHERE ledger_id=? AND source_bucket_id=?",
            (ledger_id, bucket_id),
        ).fetchone()[0]
        return int(incoming) - int(outgoing)

    def list_goals(self, ledger_id: int, include_archived: bool = False) -> list[dict[str, Any]]:
        where = "" if include_archived else "AND g.archived=0"
        rows = self._rows(
            self.connection.execute(
                f"""SELECT g.*, b.name AS bucket_name
                    FROM savings_goals g JOIN buckets b ON b.id=g.bucket_id
                    WHERE g.ledger_id=? {where} ORDER BY g.priority DESC,g.deadline,g.id""",
                (ledger_id,),
            )
        )
        for row in rows:
            row["balance_minor"] = self.goal_balance(ledger_id, int(row["bucket_id"]))
        return rows

    def create_goal(self, ledger_id: int, name: str, target_amount_minor: int, deadline: str | None, priority: int) -> dict[str, Any]:
        normalized = normalize_text(name)
        with self.transaction() as db:
            if db.execute(
                "SELECT 1 FROM savings_goals WHERE ledger_id=? AND normalized_name=? AND archived=0",
                (ledger_id, normalized),
            ).fetchone():
                raise FinanceError("已经存在同名攒钱目标。")
            db.execute(
                "INSERT INTO buckets(ledger_id,kind,name) VALUES(?,?,?)",
                (ledger_id, "goal", name.strip()),
            )
            bucket_id = int(db.execute("SELECT last_insert_rowid()").fetchone()[0])
            db.execute(
                """INSERT INTO savings_goals
                   (ledger_id,name,normalized_name,target_amount_minor,deadline,priority,bucket_id,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    ledger_id, name.strip(), normalized, target_amount_minor, deadline, priority,
                    bucket_id, iso_utc(utc_now()), iso_utc(utc_now()),
                ),
            )
            return self._row(db.execute("SELECT * FROM savings_goals WHERE id=last_insert_rowid()")) or {}

    def update_goal(self, ledger_id: int, goal_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {"name", "target_amount_minor", "deadline", "priority", "archived"}
        fields = {key: value for key, value in fields.items() if key in allowed and value is not None}
        if not fields:
            return self._row(self.connection.execute("SELECT * FROM savings_goals WHERE id=?", (goal_id,))) or {}
        if "name" in fields:
            fields["normalized_name"] = normalize_text(fields["name"])
        assignments = ", ".join(f"{key}=?" for key in fields)
        values = list(fields.values()) + [iso_utc(utc_now()), goal_id, ledger_id]
        with self.transaction() as db:
            try:
                db.execute(
                    f"UPDATE savings_goals SET {assignments}, updated_at=? WHERE id=? AND ledger_id=?",
                    values,
                )
            except sqlite3.IntegrityError as exc:
                raise FinanceError("已经存在同名攒钱目标。") from exc
            row = self._row(db.execute("SELECT * FROM savings_goals WHERE id=? AND ledger_id=?", (goal_id, ledger_id)))
            if not row:
                raise FinanceError("攒钱目标不存在。")
            return row

    def recurring(self, ledger_id: int, rule_id: int) -> dict[str, Any]:
        row = self._row(
            self.connection.execute(
                "SELECT * FROM recurring_rules WHERE id=? AND ledger_id=?", (rule_id, ledger_id)
            )
        )
        if not row:
            raise FinanceError("固定收支规则不存在。")
        return row

    def list_recurring(self, ledger_id: int, include_disabled: bool = True) -> list[dict[str, Any]]:
        where = "" if include_disabled else "AND enabled=1"
        return self._rows(
            self.connection.execute(
                f"SELECT r.*, c.name AS category_name FROM recurring_rules r LEFT JOIN categories c ON c.id=r.category_id WHERE r.ledger_id=? {where} ORDER BY enabled DESC,next_run_at",
                (ledger_id,),
            )
        )

    def create_recurring(self, ledger_id: int, values: dict[str, Any]) -> dict[str, Any]:
        columns = (
            "flow_type", "amount_minor", "category_id", "note", "frequency", "weekday",
            "day_of_month", "month", "day", "time_local", "timezone", "start_date",
            "end_date", "next_run_at", "enabled", "created_at", "updated_at",
        )
        payload = [values.get(column) for column in columns]
        with self.transaction() as db:
            db.execute(
                f"INSERT INTO recurring_rules(ledger_id,{','.join(columns)}) VALUES(?,{','.join('?' for _ in columns)})",
                [ledger_id, *payload],
            )
            return self._row(db.execute("SELECT * FROM recurring_rules WHERE id=last_insert_rowid()")) or {}

    def update_recurring(self, ledger_id: int, rule_id: int, **fields: Any) -> dict[str, Any]:
        allowed = {
            "amount_minor", "category_id", "note", "frequency", "weekday", "day_of_month",
            "month", "day", "time_local", "timezone", "start_date", "next_run_at", "enabled", "end_date",
        }
        fields = {key: value for key, value in fields.items() if key in allowed and value is not None}
        fields["updated_at"] = iso_utc(utc_now())
        with self.transaction() as db:
            db.execute(
                f"UPDATE recurring_rules SET {', '.join(f'{key}=?' for key in fields)} WHERE id=? AND ledger_id=?",
                [*fields.values(), rule_id, ledger_id],
            )
            row = self._row(db.execute("SELECT * FROM recurring_rules WHERE id=? AND ledger_id=?", (rule_id, ledger_id)))
            if not row:
                raise FinanceError("固定收支规则不存在。")
            return row

    def due_recurring(self, now_at: str, limit: int = 100) -> list[dict[str, Any]]:
        return self._rows(
            self.connection.execute(
                "SELECT * FROM recurring_rules WHERE enabled=1 AND next_run_at<=? ORDER BY next_run_at LIMIT ?",
                (now_at, limit),
            )
        )

    def pending(
        self,
        ledger_id: int,
        action_type: str,
        payload: dict[str, Any],
        ttl_minutes: int = 10,
        *,
        session_origin: str = "",
        summary: str = "",
        request_key: str | None = None,
        status: str = "pending",
    ) -> dict[str, Any]:
        """Create a session-bound pending action without exposing its internal key."""
        if status not in {"pending", "awaiting_input"}:
            raise FinanceError("不支持的待确认状态。")
        now = utc_now()
        expires_at = iso_utc(now + timedelta(minutes=max(1, int(ttl_minutes))))
        created_at = iso_utc(now)
        encoded_payload = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        with self.transaction() as db:
            if request_key and session_origin:
                existing = self._row(
                    db.execute(
                        """SELECT * FROM pending_actions
                           WHERE session_origin=? AND request_key=? AND status IN ('pending','awaiting_input')
                           ORDER BY id DESC LIMIT 1""",
                        (session_origin, request_key),
                    )
                )
                if existing:
                    return existing
            db.execute(
                """INSERT INTO pending_actions
                   (ledger_id,token,action_type,payload_json,expires_at,status,created_at,
                    session_origin,request_key,summary,payload_version,revision,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,1,0,?)""",
                (
                    ledger_id,
                    secrets.token_urlsafe(16),
                    action_type,
                    encoded_payload,
                    expires_at,
                    status,
                    created_at,
                    session_origin or None,
                    request_key,
                    summary,
                    created_at,
                ),
            )
            return self._row(db.execute("SELECT * FROM pending_actions WHERE id=last_insert_rowid()")) or {}

    def _expire_pending(self, db: sqlite3.Connection, *, ledger_id: int, session_origin: str) -> None:
        now = iso_utc(utc_now())
        db.execute(
            """UPDATE pending_actions SET status='expired', updated_at=?
               WHERE ledger_id=? AND session_origin=? AND status IN ('pending','awaiting_input') AND expires_at<?""",
            (now, ledger_id, session_origin, now),
        )

    def list_pending(self, ledger_id: int, session_origin: str) -> list[dict[str, Any]]:
        with self.transaction() as db:
            self._expire_pending(db, ledger_id=ledger_id, session_origin=session_origin)
            return self._rows(
                db.execute(
                    """SELECT * FROM pending_actions
                       WHERE ledger_id=? AND session_origin=? AND status IN ('pending','awaiting_input')
                       ORDER BY id DESC""",
                    (ledger_id, session_origin),
                )
            )

    def get_pending(self, pending_id: int, ledger_id: int, session_origin: str) -> dict[str, Any]:
        with self.transaction() as db:
            self._expire_pending(db, ledger_id=ledger_id, session_origin=session_origin)
            row = self._row(
                db.execute(
                    """SELECT * FROM pending_actions
                       WHERE id=? AND ledger_id=? AND session_origin=?""",
                    (pending_id, ledger_id, session_origin),
                )
            )
            if not row:
                raise FinanceError("待确认操作不存在。")
            return row

    def claim_pending(self, pending_id: int, ledger_id: int, session_origin: str) -> dict[str, Any]:
        now = iso_utc(utc_now())
        with self.transaction() as db:
            self._expire_pending(db, ledger_id=ledger_id, session_origin=session_origin)
            updated = db.execute(
                """UPDATE pending_actions SET status='executing', consumed_at=?, updated_at=?
                   WHERE id=? AND ledger_id=? AND session_origin=? AND status='pending' AND expires_at>=?""",
                (now, now, pending_id, ledger_id, session_origin, now),
            ).rowcount
            if updated != 1:
                row = self._row(
                    db.execute(
                        """SELECT * FROM pending_actions
                           WHERE id=? AND ledger_id=? AND session_origin=?""",
                        (pending_id, ledger_id, session_origin),
                    )
                )
                if row and row.get("status") == "confirmed" and row.get("result_text"):
                    return row
                if row and row.get("status") == "expired":
                    raise FinanceError("待确认操作已过期。")
                raise FinanceError("待确认操作已经处理或不存在。")
            row = self._row(db.execute("SELECT * FROM pending_actions WHERE id=?", (pending_id,)))
            assert row is not None
            return row

    def complete_pending(self, pending_id: int, result_text: str) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as db:
            db.execute(
                """UPDATE pending_actions SET status='confirmed', result_text=?, error_text=NULL, updated_at=?
                   WHERE id=? AND status='executing'""",
                (result_text, now, pending_id),
            )

    def fail_pending(self, pending_id: int, error_text: str) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as db:
            db.execute(
                """UPDATE pending_actions SET status='pending', error_text=?, updated_at=?
                   WHERE id=? AND status='executing'""",
                (error_text, now, pending_id),
            )

    def cancel_pending_by_id(self, pending_id: int, ledger_id: int, session_origin: str) -> None:
        now = iso_utc(utc_now())
        with self.transaction() as db:
            self._expire_pending(db, ledger_id=ledger_id, session_origin=session_origin)
            updated = db.execute(
                """UPDATE pending_actions SET status='cancelled', consumed_at=?, updated_at=?
                   WHERE id=? AND ledger_id=? AND session_origin=? AND status IN ('pending','awaiting_input')""",
                (now, now, pending_id, ledger_id, session_origin),
            ).rowcount
            if updated != 1:
                raise FinanceError("待确认操作已经处理、过期或不存在。")

    def update_pending(
        self,
        pending_id: int,
        ledger_id: int,
        session_origin: str,
        payload: dict[str, Any],
        summary: str,
        status: str | None = None,
    ) -> dict[str, Any]:
        now = iso_utc(utc_now())
        with self.transaction() as db:
            self._expire_pending(db, ledger_id=ledger_id, session_origin=session_origin)
            row = self._row(
                db.execute(
                    """SELECT * FROM pending_actions
                       WHERE id=? AND ledger_id=? AND session_origin=? AND status IN ('pending','awaiting_input')""",
                    (pending_id, ledger_id, session_origin),
                )
            )
            if not row:
                raise FinanceError("待确认操作已经处理、过期或不存在。")
            new_status = status or row["status"]
            if new_status not in {"pending", "awaiting_input"}:
                raise FinanceError("不支持的待确认状态。")
            db.execute(
                """UPDATE pending_actions
                   SET payload_json=?, summary=?, status=?, revision=revision+1, error_text=NULL, updated_at=?
                   WHERE id=? AND status IN ('pending','awaiting_input')""",
                (json.dumps(payload, ensure_ascii=False, sort_keys=True), summary, new_status, now, pending_id),
            )
            return self._row(db.execute("SELECT * FROM pending_actions WHERE id=?", (pending_id,))) or {}

    def list_due_reports(self, now_at: str) -> list[dict[str, Any]]:
        return self._rows(
            self.connection.execute(
                "SELECT * FROM report_subscriptions WHERE enabled=1 AND next_run_at<=? ORDER BY next_run_at",
                (now_at,),
            )
        )

    def create_or_update_subscription(self, ledger_id: int, values: dict[str, Any]) -> dict[str, Any]:
        existing = self._row(
            self.connection.execute(
                "SELECT * FROM report_subscriptions WHERE ledger_id=? AND frequency=?",
                (ledger_id, values["frequency"]),
            )
        )
        now = iso_utc(utc_now())
        with self.transaction() as db:
            if existing:
                db.execute(
                    """UPDATE report_subscriptions SET unified_msg_origin=?,time_local=?,weekday=?,
                       timezone=?,enabled=?,next_run_at=?,updated_at=? WHERE id=?""",
                    (
                        values["unified_msg_origin"], values["time_local"], values.get("weekday"),
                        values["timezone"], values.get("enabled", 1), values["next_run_at"], now, existing["id"],
                    ),
                )
                subscription_id = existing["id"]
            else:
                db.execute(
                    """INSERT INTO report_subscriptions
                       (ledger_id,frequency,unified_msg_origin,time_local,weekday,timezone,enabled,next_run_at,created_at,updated_at)
                       VALUES(?,?,?,?,?,?,?,?,?,?)""",
                    (
                        ledger_id, values["frequency"], values["unified_msg_origin"], values["time_local"],
                        values.get("weekday"), values["timezone"], values.get("enabled", 1),
                        values["next_run_at"], now, now,
                    ),
                )
                subscription_id = db.execute("SELECT last_insert_rowid()").fetchone()[0]
            return self._row(db.execute("SELECT * FROM report_subscriptions WHERE id=?", (subscription_id,))) or {}

    def delete_subscription(self, ledger_id: int, frequency: str) -> None:
        with self.transaction() as db:
            db.execute(
                "UPDATE report_subscriptions SET enabled=0,updated_at=? WHERE ledger_id=? AND frequency=?",
                (iso_utc(utc_now()), ledger_id, frequency),
            )

    def update_subscription(self, subscription_id: int, **fields: Any) -> None:
        allowed = {"next_run_at", "last_period_end", "enabled"}
        fields = {key: value for key, value in fields.items() if key in allowed}
        if not fields:
            return
        fields["updated_at"] = iso_utc(utc_now())
        with self.transaction() as db:
            db.execute(
                f"UPDATE report_subscriptions SET {', '.join(f'{key}=?' for key in fields)} WHERE id=?",
                [*fields.values(), subscription_id],
            )

    def mark_job_run(self, job_key: str) -> bool:
        with self.transaction() as db:
            try:
                db.execute("INSERT INTO job_runs(job_key,executed_at) VALUES(?,?)", (job_key, iso_utc(utc_now())))
            except sqlite3.IntegrityError:
                return False
            return True
