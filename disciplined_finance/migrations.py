from __future__ import annotations

import sqlite3

SCHEMA_VERSION = 2


def apply_migrations(connection: sqlite3.Connection) -> None:
    connection.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations (version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
    )
    current = int(connection.execute("PRAGMA user_version").fetchone()[0])
    if current < 1:
        connection.executescript(
            """
            CREATE TABLE IF NOT EXISTS ledgers (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                platform TEXT NOT NULL,
                user_id TEXT NOT NULL,
                currency TEXT NOT NULL DEFAULT 'CNY',
                currency_precision INTEGER NOT NULL DEFAULT 2,
                timezone TEXT NOT NULL DEFAULT 'Asia/Shanghai',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(platform, user_id)
            );
            CREATE TABLE IF NOT EXISTS buckets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                kind TEXT NOT NULL,
                name TEXT NOT NULL,
                UNIQUE(ledger_id, kind, name)
            );
            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                direction TEXT NOT NULL DEFAULT 'both',
                source TEXT NOT NULL DEFAULT 'system',
                archived INTEGER NOT NULL DEFAULT 0,
                merged_into INTEGER REFERENCES categories(id),
                created_at TEXT NOT NULL,
                UNIQUE(ledger_id, normalized_name)
            );
            CREATE TABLE IF NOT EXISTS recurring_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                flow_type TEXT NOT NULL,
                amount_minor INTEGER NOT NULL,
                category_id INTEGER REFERENCES categories(id),
                note TEXT NOT NULL DEFAULT '',
                frequency TEXT NOT NULL,
                weekday INTEGER,
                day_of_month INTEGER,
                month INTEGER,
                day INTEGER,
                time_local TEXT NOT NULL,
                timezone TEXT NOT NULL,
                start_date TEXT,
                end_date TEXT,
                next_run_at TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS savings_goals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                name TEXT NOT NULL,
                normalized_name TEXT NOT NULL,
                target_amount_minor INTEGER NOT NULL,
                deadline TEXT,
                priority INTEGER NOT NULL DEFAULT 0,
                bucket_id INTEGER NOT NULL REFERENCES buckets(id),
                archived INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                UNIQUE(ledger_id, normalized_name)
            );
            CREATE TABLE IF NOT EXISTS transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                amount_minor INTEGER NOT NULL CHECK(amount_minor > 0),
                source_bucket_id INTEGER REFERENCES buckets(id),
                target_bucket_id INTEGER REFERENCES buckets(id),
                flow_type TEXT NOT NULL,
                category_id INTEGER REFERENCES categories(id),
                note TEXT NOT NULL DEFAULT '',
                occurred_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'command',
                recurring_rule_id INTEGER REFERENCES recurring_rules(id),
                reversal_of INTEGER REFERENCES transactions(id),
                idempotency_key TEXT UNIQUE,
                message_key TEXT
            );
            CREATE TABLE IF NOT EXISTS pending_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                token TEXT NOT NULL UNIQUE,
                action_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                expires_at TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                created_at TEXT NOT NULL,
                consumed_at TEXT
            );
            CREATE TABLE IF NOT EXISTS report_subscriptions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ledger_id INTEGER NOT NULL REFERENCES ledgers(id) ON DELETE CASCADE,
                frequency TEXT NOT NULL,
                unified_msg_origin TEXT NOT NULL,
                time_local TEXT NOT NULL,
                weekday INTEGER,
                timezone TEXT NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                next_run_at TEXT NOT NULL,
                last_period_end TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS job_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                job_key TEXT NOT NULL UNIQUE,
                executed_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_transactions_ledger_time
                ON transactions(ledger_id, occurred_at);
            CREATE INDEX IF NOT EXISTS idx_transactions_ledger_category
                ON transactions(ledger_id, category_id);
            CREATE INDEX IF NOT EXISTS idx_recurring_due
                ON recurring_rules(enabled, next_run_at);
            CREATE INDEX IF NOT EXISTS idx_reports_due
                ON report_subscriptions(enabled, next_run_at);
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(1, datetime('now'))"
        )
        connection.execute("PRAGMA user_version = 1")
        current = 1
    if current < 2:
        existing_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(pending_actions)").fetchall()
        }
        if "session_origin" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN session_origin TEXT")
        if "request_key" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN request_key TEXT")
        if "summary" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN summary TEXT NOT NULL DEFAULT ''")
        if "payload_version" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN payload_version INTEGER NOT NULL DEFAULT 1")
        if "revision" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
        if "result_text" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN result_text TEXT")
        if "error_text" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN error_text TEXT")
        if "updated_at" not in existing_columns:
            connection.execute("ALTER TABLE pending_actions ADD COLUMN updated_at TEXT")
        connection.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_pending_session_status
                ON pending_actions(session_origin, status, expires_at, id);
            CREATE INDEX IF NOT EXISTS idx_pending_ledger_status
                ON pending_actions(ledger_id, status, expires_at, id);
            CREATE INDEX IF NOT EXISTS idx_pending_request
                ON pending_actions(session_origin, request_key, status);
            """
        )
        connection.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES(2, datetime('now'))"
        )
        connection.execute("PRAGMA user_version = 2")

