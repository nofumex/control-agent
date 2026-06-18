from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Any


class Store:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path)
        self.conn.row_factory = sqlite3.Row
        self.migrate()

    def migrate(self) -> None:
        self.conn.executescript(
            """
            create table if not exists managers (
                tg_id integer primary key,
                label text not null default '',
                created_at integer not null
            );
            create table if not exists employees (
                amo_user_id integer primary key,
                display_name text not null default '',
                is_active integer not null default 1,
                created_at integer not null
            );
            create table if not exists settings (
                key text primary key,
                value text not null
            );
            create table if not exists call_note_cache (
                note_key text primary key,
                duration integer,
                payload_json text not null,
                fetched_at integer not null
            );
            create table if not exists report_snapshots (
                report_date text primary key,
                timezone text not null,
                text text not null,
                raw_json text not null,
                built_at integer not null
            );
            create table if not exists report_send_log (
                report_date text not null,
                tg_id integer not null,
                sent_at integer not null,
                primary key (report_date, tg_id)
            );
            create table if not exists pending_manager_usernames (
                username text primary key,
                label text not null default '',
                created_at integer not null
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def add_manager(self, tg_id: int, label: str = "") -> None:
        self.conn.execute(
            "insert into managers(tg_id, label, created_at) values(?,?,?) "
            "on conflict(tg_id) do update set label=excluded.label",
            (tg_id, label, int(time.time())),
        )
        self.conn.commit()

    def remove_manager(self, tg_id: int) -> None:
        self.conn.execute("delete from managers where tg_id=?", (tg_id,))
        self.conn.commit()

    def managers(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.conn.execute("select * from managers order by tg_id")]

    def is_manager(self, tg_id: int) -> bool:
        row = self.conn.execute("select 1 from managers where tg_id=?", (tg_id,)).fetchone()
        return row is not None

    def add_pending_manager_username(self, username: str, label: str = "") -> None:
        normalized = username.strip().lstrip("@").lower()
        self.conn.execute(
            "insert into pending_manager_usernames(username, label, created_at) values(?,?,?) "
            "on conflict(username) do update set label=excluded.label",
            (normalized, label, int(time.time())),
        )
        self.conn.commit()

    def pending_manager_usernames(self) -> list[dict[str, Any]]:
        return [dict(row) for row in self.conn.execute("select * from pending_manager_usernames order by username")]

    def pending_manager_username(self, username: str) -> dict[str, Any] | None:
        normalized = username.strip().lstrip("@").lower()
        row = self.conn.execute("select * from pending_manager_usernames where username=?", (normalized,)).fetchone()
        return dict(row) if row else None

    def remove_pending_manager_username(self, username: str) -> None:
        normalized = username.strip().lstrip("@").lower()
        self.conn.execute("delete from pending_manager_usernames where username=?", (normalized,))
        self.conn.commit()

    def add_employee(self, amo_user_id: int, display_name: str = "") -> None:
        self.conn.execute(
            "insert into employees(amo_user_id, display_name, is_active, created_at) values(?,?,1,?) "
            "on conflict(amo_user_id) do update set display_name=excluded.display_name, is_active=1",
            (amo_user_id, display_name, int(time.time())),
        )
        self.conn.commit()

    def remove_employee(self, amo_user_id: int) -> None:
        self.conn.execute("update employees set is_active=0 where amo_user_id=?", (amo_user_id,))
        self.conn.commit()

    def employees(self, active_only: bool = True) -> list[dict[str, Any]]:
        query = "select * from employees"
        if active_only:
            query += " where is_active=1"
        query += " order by display_name, amo_user_id"
        return [dict(row) for row in self.conn.execute(query)]

    def employee(self, amo_user_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("select * from employees where amo_user_id=?", (amo_user_id,)).fetchone()
        return dict(row) if row else None

    def set_setting(self, key: str, value: str) -> None:
        self.conn.execute(
            "insert into settings(key, value) values(?,?) on conflict(key) do update set value=excluded.value",
            (key, value),
        )
        self.conn.commit()

    def get_setting(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute("select value from settings where key=?", (key,)).fetchone()
        return row["value"] if row else default

    def cached_call_note(self, note_key: str) -> dict[str, Any] | None:
        row = self.conn.execute("select payload_json from call_note_cache where note_key=?", (note_key,)).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def put_call_note(self, note_key: str, payload: dict[str, Any]) -> None:
        duration = int((payload.get("params") or {}).get("duration") or 0)
        self.conn.execute(
            "insert into call_note_cache(note_key, duration, payload_json, fetched_at) values(?,?,?,?) "
            "on conflict(note_key) do update set duration=excluded.duration, payload_json=excluded.payload_json, fetched_at=excluded.fetched_at",
            (note_key, duration, json.dumps(payload, ensure_ascii=False), int(time.time())),
        )
        self.conn.commit()

    def save_report(self, report_date: str, timezone: str, text: str, raw: dict[str, Any]) -> None:
        self.conn.execute(
            "insert into report_snapshots(report_date, timezone, text, raw_json, built_at) values(?,?,?,?,?) "
            "on conflict(report_date) do update set timezone=excluded.timezone, text=excluded.text, raw_json=excluded.raw_json, built_at=excluded.built_at",
            (report_date, timezone, text, json.dumps(raw, ensure_ascii=False), int(time.time())),
        )
        self.conn.commit()

    def report(self, report_date: str) -> dict[str, Any] | None:
        row = self.conn.execute("select * from report_snapshots where report_date=?", (report_date,)).fetchone()
        return dict(row) if row else None

    def report_raw(self, report_date: str) -> dict[str, Any] | None:
        row = self.report(report_date)
        return json.loads(row["raw_json"]) if row else None

    def latest_report(self) -> dict[str, Any] | None:
        row = self.conn.execute("select * from report_snapshots order by built_at desc limit 1").fetchone()
        return dict(row) if row else None

    def mark_sent(self, report_date: str, tg_id: int) -> None:
        self.conn.execute(
            "insert or ignore into report_send_log(report_date, tg_id, sent_at) values(?,?,?)",
            (report_date, tg_id, int(time.time())),
        )
        self.conn.commit()

    def was_sent(self, report_date: str, tg_id: int) -> bool:
        row = self.conn.execute(
            "select 1 from report_send_log where report_date=? and tg_id=?",
            (report_date, tg_id),
        ).fetchone()
        return row is not None
