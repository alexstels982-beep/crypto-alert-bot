"""Алерты пользователей в SQLite."""
from __future__ import annotations

import sqlite3
from datetime import datetime

from conditions import Alert

SCHEMA = """
CREATE TABLE IF NOT EXISTS alerts (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id    INTEGER NOT NULL,
    symbol     TEXT NOT NULL,
    kind       TEXT NOT NULL,
    threshold  REAL NOT NULL,
    direction  TEXT NOT NULL,
    period     TEXT NOT NULL DEFAULT '',
    repeat     INTEGER NOT NULL DEFAULT 0,
    cooldown   INTEGER NOT NULL DEFAULT 60,
    active    INTEGER NOT NULL DEFAULT 1,
    last_fired TEXT,
    fired      INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""
COLS = "id, user_id, symbol, kind, threshold, direction, period, repeat, cooldown"


def _alert(row) -> Alert:
    return Alert(id=row[0], user_id=row[1], symbol=row[2], kind=row[3], threshold=row[4],
                 direction=row[5], period=row[6], repeat=bool(row[7]), cooldown=row[8])


class Storage:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.executescript(SCHEMA)
        columns = {r[1] for r in self.conn.execute("PRAGMA table_info(alerts)")}
        if "cooldown" not in columns:  # база от старой версии
            self.conn.execute("ALTER TABLE alerts ADD COLUMN cooldown INTEGER NOT NULL DEFAULT 60")
            self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def add(self, *, user_id: int, symbol: str, kind: str, threshold: float, direction: str,
            period: str, repeat: bool, now: datetime, cooldown: int = 60) -> int:
        with self.conn:
            cur = self.conn.execute(
                "INSERT INTO alerts (user_id, symbol, kind, threshold, direction, period, repeat, "
                "cooldown, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (user_id, symbol, kind, threshold, direction, period, int(repeat), cooldown,
                 now.isoformat()))
        return cur.lastrowid

    def count(self, user_id: int) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM alerts WHERE user_id = ? AND active = 1", (user_id,)).fetchone()[0]

    def user_alerts(self, user_id: int) -> list[Alert]:
        rows = self.conn.execute(
            f"SELECT {COLS} FROM alerts WHERE user_id = ? AND active = 1 ORDER BY id", (user_id,))
        return [_alert(r) for r in rows]

    def active(self) -> list[Alert]:
        return [_alert(r) for r in self.conn.execute(f"SELECT {COLS} FROM alerts WHERE active = 1")]

    def last_fired(self, alert_id: int) -> datetime | None:
        row = self.conn.execute("SELECT last_fired FROM alerts WHERE id = ?", (alert_id,)).fetchone()
        return datetime.fromisoformat(row[0]) if row and row[0] else None

    def fired(self, alert: Alert, now: datetime) -> None:
        with self.conn:
            self.conn.execute(
                "UPDATE alerts SET last_fired = ?, fired = fired + 1, active = ? WHERE id = ?",
                (now.isoformat(), int(alert.repeat), alert.id))

    def delete(self, alert_id: int, user_id: int) -> bool:
        with self.conn:
            cur = self.conn.execute(
                "UPDATE alerts SET active = 0 WHERE id = ? AND user_id = ? AND active = 1",
                (alert_id, user_id))
        return cur.rowcount == 1
