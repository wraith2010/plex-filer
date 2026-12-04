"""Run history for the web dashboard: every run, what happened to each file, and its log.

Lives in the same SQLite file as the ledger (WAL mode, so the dashboard can read
while a run writes). Dry runs record nothing. Old runs are pruned after
history_days.
"""
from __future__ import annotations

import json
import logging
import socket
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .ledger import like_pattern

SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY,
    started REAL NOT NULL,
    finished REAL,
    quiet INTEGER NOT NULL DEFAULT 1,   -- 1 = nothing found, filed or failed
    stats TEXT,                          -- JSON of Filer.stats
    errors TEXT,                         -- JSON list of error messages
    host TEXT
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY,
    run_id INTEGER,                      -- NULL for fixes made from the dashboard
    ts REAL NOT NULL,
    mode TEXT,                           -- tv | movie
    source TEXT,                         -- path relative to the source dir
    outcome TEXT NOT NULL,               -- filed | duplicate | junk | review | error | source_deleted | web:*
    dest TEXT,
    detail TEXT,
    ident TEXT                           -- JSON of Claude's answer, if any
);
CREATE INDEX IF NOT EXISTS events_run ON events(run_id);
CREATE TABLE IF NOT EXISTS log (
    id INTEGER PRIMARY KEY,
    run_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    level TEXT NOT NULL,
    msg TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS log_run ON log(run_id);
"""


class History:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        # The log handler may be called from another thread (HTTP client internals).
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()
        self.run_id: int | None = None
        self._lock = threading.Lock()

    # ----------------------------------------------------------------- write
    def _write(self, sql: str, args: tuple) -> int | None:
        with self._lock:
            cur = self.db.execute(sql, args)
            self.db.commit()
            return cur.lastrowid

    def begin_run(self, keep_days: int) -> int:
        self.prune(keep_days)
        self.run_id = self._write("INSERT INTO runs(started, host) VALUES(?, ?)",
                                  (time.time(), socket.gethostname()))
        return self.run_id

    def end_run(self, stats: dict[str, int], errors: list[str]) -> None:
        if self.run_id is None:
            return
        quiet = int(not any(stats.values()) and not errors)
        self._write("UPDATE runs SET finished=?, quiet=?, stats=?, errors=? WHERE id=?",
                    (time.time(), quiet, json.dumps(stats), json.dumps(errors), self.run_id))

    def event(self, mode: str | None, source: str | None, outcome: str, dest: str | None = None,
              detail: str = "", ident: Any = None) -> None:
        if ident is not None and not isinstance(ident, dict):
            ident = ident.__dict__
        self._write(
            "INSERT INTO events(run_id, ts, mode, source, outcome, dest, detail, ident) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (self.run_id, time.time(), mode, source, outcome, dest, detail,
             json.dumps(ident) if ident is not None else None))

    def log(self, ts: float, level: str, msg: str) -> None:
        if self.run_id is not None:
            self._write("INSERT INTO log(run_id, ts, level, msg) VALUES(?,?,?,?)",
                        (self.run_id, ts, level, msg))

    def prune(self, keep_days: int) -> None:
        cutoff = time.time() - keep_days * 86400
        with self._lock:
            old = "SELECT id FROM runs WHERE started < ?"
            self.db.execute(f"DELETE FROM log WHERE run_id IN ({old})", (cutoff,))
            self.db.execute(f"DELETE FROM events WHERE run_id IN ({old})", (cutoff,))
            self.db.execute("DELETE FROM events WHERE run_id IS NULL AND ts < ?", (cutoff,))
            self.db.execute("DELETE FROM runs WHERE started < ?", (cutoff,))
            self.db.commit()

    # ------------------------------------------------------------------ read
    @staticmethod
    def _run(row: sqlite3.Row) -> dict:
        r = dict(row)
        r["stats"] = json.loads(r["stats"]) if r["stats"] else {}
        r["errors"] = json.loads(r["errors"]) if r["errors"] else []
        return r

    @staticmethod
    def _event(row: sqlite3.Row) -> dict:
        e = dict(row)
        e["ident"] = json.loads(e["ident"]) if e["ident"] else None
        return e

    def runs(self, limit: int = 50, before: int | None = None, include_quiet: bool = False) -> list[dict]:
        sql, args = "SELECT * FROM runs WHERE 1=1", []
        if before is not None:
            sql += " AND id < ?"
            args.append(before)
        if not include_quiet:  # always show an unfinished run: it may be running or have died
            sql += " AND (quiet = 0 OR finished IS NULL)"
        sql += " ORDER BY id DESC LIMIT ?"
        args.append(limit)
        return [self._run(r) for r in self.db.execute(sql, args)]

    def last_run(self) -> dict | None:
        row = self.db.execute("SELECT * FROM runs ORDER BY id DESC LIMIT 1").fetchone()
        return self._run(row) if row else None

    def run(self, run_id: int) -> dict | None:
        row = self.db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        return self._run(row) if row else None

    def events(self, run_id: int) -> list[dict]:
        return [self._event(r) for r in
                self.db.execute("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,))]

    def logs(self, run_id: int) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT * FROM log WHERE run_id=? ORDER BY id", (run_id,))]

    def recent_events(self, limit: int = 50, outcomes: tuple[str, ...] | None = None) -> list[dict]:
        sql, args = "SELECT * FROM events", []
        if outcomes:
            sql += f" WHERE outcome IN ({','.join('?' * len(outcomes))})"
            args += outcomes
        sql += " ORDER BY id DESC LIMIT ?"
        return [self._event(r) for r in self.db.execute(sql, [*args, limit])]

    def search_events(self, text: str, limit: int = 200) -> list[dict]:
        like = like_pattern(text)
        return [self._event(r) for r in self.db.execute(
            "SELECT * FROM events WHERE source LIKE ? ESCAPE '!' OR dest LIKE ? ESCAPE '!' "
            "OR detail LIKE ? ESCAPE '!' ORDER BY id DESC LIMIT ?", (like, like, like, limit))]

    def totals(self, days: int = 7) -> dict[str, int]:
        """Filer.stats summed over the runs of the last `days` days, plus 'runs'."""
        out: dict[str, int] = {"runs": 0}
        for (stats,) in self.db.execute("SELECT stats FROM runs WHERE started > ? AND stats IS NOT NULL",
                                        (time.time() - days * 86400,)):
            out["runs"] += 1
            for k, v in json.loads(stats).items():
                out[k] = out.get(k, 0) + int(v)
        return out

    def recent_errors(self, days: int = 7) -> list[dict]:
        """Error messages from recent runs, newest first: [{run_id, ts, msg}]."""
        out = []
        for r in self.db.execute(
                "SELECT id, started, errors FROM runs WHERE started > ? AND errors NOT IN ('[]', '') "
                "ORDER BY id DESC", (time.time() - days * 86400,)):
            for msg in json.loads(r["errors"] or "[]"):
                out.append({"run_id": r["id"], "ts": r["started"], "msg": msg})
        return out

    def close(self) -> None:
        self.db.close()


class HistoryLogHandler(logging.Handler):
    """Copies a run's log lines into the history: the app's INFO and up, anyone's WARNING and up."""

    def __init__(self, history: History):
        super().__init__(logging.INFO)
        self.history = history
        self.setFormatter(logging.Formatter("%(message)s"))

    def filter(self, record: logging.LogRecord) -> bool:
        return record.levelno >= logging.WARNING or record.name in ("plex-filer", "root")

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.history.log(record.created, record.levelname, self.format(record))
        except Exception:
            self.handleError(record)
