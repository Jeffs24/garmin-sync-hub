"""SQLite state: detected pairs and what happened to them."""
from __future__ import annotations

import sqlite3
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .. import retry

SCHEMA = """
CREATE TABLE IF NOT EXISTS pairs (
    target_id    INTEGER PRIMARY KEY,   -- watch activity (original id)
    source_id    INTEGER NOT NULL,      -- Zwift activity
    target_name  TEXT,
    source_name  TEXT,
    start_utc    TEXT,
    overlap      REAL,
    status       TEXT NOT NULL,         -- detected | simulated | merged | failed | ignored | restored
    message      TEXT,
    new_id       INTEGER,               -- merged activity id on Garmin
    position_ratio REAL,
    source_file  TEXT,                  -- uploaded Zwift FIT (source_id = 0)
    updated_at   TEXT NOT NULL,
    attempts     INTEGER NOT NULL DEFAULT 0,  -- failed merges in a row
    retry_at     TEXT,                  -- next automatic retry (auto-merge), UTC
    garmin_name  TEXT                   -- name given to the merged activity (1.6.2+)
);
CREATE TABLE IF NOT EXISTS zwift_seen (
    zwift_id     TEXT PRIMARY KEY,
    name         TEXT,
    start_utc    TEXT,
    target_id    INTEGER,              -- watch activity it was paired with, if any
    result       TEXT,
    updated_at   TEXT NOT NULL
);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            columns = {r["name"] for r in self._db.execute("PRAGMA table_info(pairs)")}
            if "attempts" not in columns:  # databases from before 0.4.0
                self._db.execute("ALTER TABLE pairs ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
                self._db.execute("ALTER TABLE pairs ADD COLUMN retry_at TEXT")
                self._db.commit()
            if "garmin_name" not in columns:  # databases from before 1.6.3
                self._db.execute("ALTER TABLE pairs ADD COLUMN garmin_name TEXT")
                self._db.commit()

    def upsert_detected(self, target_id: int, source_id: int, target_name: str, source_name: str,
                        start_utc: str, overlap: float, source_file: str | None = None) -> bool:
        """Record a pair; return False when the watch activity is already handled."""
        with self._lock, self._db:
            cur = self._db.execute(
                """INSERT INTO pairs (target_id, source_id, target_name, source_name, start_utc,
                                      overlap, status, source_file, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, 'detected', ?, ?)
                   ON CONFLICT(target_id) DO UPDATE SET
                     source_id=excluded.source_id, overlap=excluded.overlap,
                     target_name=excluded.target_name, source_name=excluded.source_name,
                     source_file=excluded.source_file,
                     status=CASE WHEN excluded.source_file IS NOT NULL THEN 'detected' ELSE pairs.status END,
                     message=CASE WHEN excluded.source_file IS NOT NULL THEN NULL ELSE pairs.message END
                   WHERE (pairs.status IN ('detected', 'simulated')
                          AND (pairs.source_file IS NULL OR excluded.source_file IS NOT NULL))
                      OR (pairs.status = 'failed' AND excluded.source_file IS NOT NULL)""",
                (target_id, source_id, target_name, source_name, start_utc, overlap,
                 source_file, _now()),
            )
            return cur.rowcount > 0

    def add_pair(self, target_id: int, source_id: int, target_name: str, source_name: str, start_utc: str,
                 overlap: float, *, status: str, message: str | None = None,
                 source_file: str | None = None) -> None:
        """Insert or replace a pair with a given status (used after a restore)."""
        with self._lock, self._db:
            self._db.execute(
                """INSERT OR REPLACE INTO pairs (target_id, source_id, target_name, source_name, start_utc,
                                                 overlap, status, message, source_file, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (target_id, source_id, target_name, source_name, start_utc, overlap, status, message,
                 source_file, _now()),
            )

    def set_status(self, target_id: int, status: str, message: str | None = None,
                   new_id: int | None = None, position_ratio: float | None = None) -> None:
        with self._lock, self._db:
            # A pair that is merged, ignored or found again starts over with no failures.
            self._db.execute(
                """UPDATE pairs SET status=?, message=?,
                     new_id=COALESCE(?, new_id), position_ratio=COALESCE(?, position_ratio),
                     attempts=CASE WHEN ? IN ('running', 'queued', 'failed') THEN attempts ELSE 0 END,
                     retry_at=CASE WHEN ? IN ('running', 'queued', 'failed') THEN retry_at ELSE NULL END,
                     updated_at=? WHERE target_id=?""",
                (status, message, new_id, position_ratio, status, status, _now(), target_id),
            )

    def set_garmin_name(self, target_id: int, name: str | None) -> None:
        with self._lock, self._db:
            self._db.execute("UPDATE pairs SET garmin_name=?, updated_at=? WHERE target_id=?",
                             (name, _now(), target_id))

    def mark_failed(self, target_id: int, message: str) -> None:
        """Record a failed merge and when auto-merge may try it again."""
        with self._lock, self._db:
            row = self._db.execute("SELECT attempts FROM pairs WHERE target_id=?", (target_id,)).fetchone()
            attempts = (row["attempts"] if row else 0) + 1
            self._db.execute(
                "UPDATE pairs SET status='failed', message=?, attempts=?, retry_at=?, updated_at=? WHERE target_id=?",
                (message, attempts, retry.to_text(retry.next_retry(attempts)), _now(), target_id),
            )

    def due_retries(self, now: datetime | None = None) -> list[int]:
        """Failed pairs whose automatic retry is due."""
        now = now or datetime.now(timezone.utc)
        with self._lock:
            rows = self._db.execute(
                "SELECT target_id, retry_at FROM pairs WHERE status='failed' AND retry_at IS NOT NULL"
            ).fetchall()
        return [r["target_id"] for r in rows if retry.parse(r["retry_at"]) <= now]

    def get(self, target_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM pairs WHERE target_id=?", (target_id,)).fetchone()
        return dict(row) if row else None

    def all(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT * FROM pairs ORDER BY start_utc DESC").fetchall()
        return [dict(r) for r in rows]

    def zwift_seen(self, zwift_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM zwift_seen WHERE zwift_id=?", (zwift_id,)).fetchone()
        return dict(row) if row else None

    def mark_zwift_seen(self, zwift_id: str, name: str, start_utc: str | None,
                        target_id: int | None, result: str) -> None:
        with self._lock, self._db:
            self._db.execute(
                """INSERT INTO zwift_seen (zwift_id, name, start_utc, target_id, result, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?)
                   ON CONFLICT(zwift_id) DO UPDATE SET target_id=excluded.target_id,
                     result=excluded.result, updated_at=excluded.updated_at""",
                (zwift_id, name, start_utc, target_id, result, _now()),
            )

    def handled_ids(self) -> set[int]:
        """Activity ids that must not be paired again (merged, ignored, or produced by us)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT target_id, source_id, new_id FROM pairs WHERE status IN ('merged', 'ignored', 'restored')"
            ).fetchall()
        ids: set[int] = set()
        for r in rows:
            ids.update(v for v in (r["target_id"], r["source_id"], r["new_id"]) if v)
        return ids
