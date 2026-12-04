"""SQLite record of source files already handled.

The TV source dir is never drained (it doubles as the seeding dir), so without
this every run would re-offer the whole thing. The movie source is drained
(delete_movie_source); there the ledger also lets a failed delete be retried. A file is keyed on
size + mtime + relative path: re-downloading or repacking changes the key and
re-queues it; `touch`ing a file in the source re-queues it by hand.
"""
from __future__ import annotations

import sqlite3
import time
from pathlib import Path


def like_pattern(text: str) -> str:
    """A LIKE pattern matching text anywhere, for use with ESCAPE '!'."""
    return "%" + text.replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30)
        self.db.execute("PRAGMA journal_mode=WAL")  # the web dashboard reads while a run writes
        self.db.execute(
            """CREATE TABLE IF NOT EXISTS handled (
                 key TEXT PRIMARY KEY,
                 status TEXT NOT NULL,   -- filed | duplicate | junk | review | retried (from the dashboard)
                 dest TEXT,
                 ts REAL NOT NULL)"""
        )
        self.db.commit()

    @staticmethod
    def key(kind: str, rel: str, size: int, mtime: float) -> str:
        return f"{kind}:{size}:{int(mtime)}:{rel}"

    def seen(self, key: str) -> bool:
        return self.db.execute("SELECT 1 FROM handled WHERE key=?", (key,)).fetchone() is not None

    def get(self, key: str) -> tuple[str, str | None] | None:
        """(status, dest) for a handled file, or None."""
        return self.db.execute("SELECT status, dest FROM handled WHERE key=?", (key,)).fetchone()

    def record(self, key: str, status: str, dest: str | None = None) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO handled(key,status,dest,ts) VALUES(?,?,?,?)",
            (key, status, dest, time.time()),
        )
        self.db.commit()

    def redirect(self, old_dest: str, status: str, new_dest: str | None) -> int:
        """Re-point rows whose copy was moved (or deleted) by hand. Returns rows changed."""
        cur = self.db.execute("UPDATE handled SET status=?, dest=?, ts=? WHERE dest=?",
                              (status, new_dest, time.time(), old_dest))
        self.db.commit()
        return cur.rowcount

    def kind_of_dest(self, dest: str) -> str | None:
        """'tv' or 'movie' for the source a handled file came from, by its recorded dest."""
        row = self.db.execute("SELECT key FROM handled WHERE dest=? ORDER BY ts DESC LIMIT 1",
                              (dest,)).fetchone()
        return row[0].split(":", 1)[0] if row else None

    def search(self, text: str, limit: int = 200) -> list[dict]:
        """Handled files whose relative path contains text (case-insensitive), newest first."""
        rows = self.db.execute(
            "SELECT key, status, dest, ts FROM handled WHERE key LIKE ? ESCAPE '!' "
            "ORDER BY ts DESC LIMIT ?", (like_pattern(text), limit)).fetchall()
        out = []
        for key, status, dest, ts in rows:
            kind, size, mtime, rel = key.split(":", 3)
            out.append({"mode": kind, "size": int(size), "mtime": int(mtime), "rel": rel,
                        "status": status, "dest": dest, "ts": ts})
        return out

    def close(self) -> None:
        self.db.close()
