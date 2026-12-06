"""Shows, the people who follow them, and what the show feed has picked for qBittorrent.

Lives in the same SQLite file as the ledger and run history (WAL mode).

- shows:    a show by its library folder name ("The Boys (2019)"), with its feed and backfill settings.
- people:   who gets follower emails. `token` is for future self-serve and unsubscribe links.
- follows:  person <-> show.
- grabs:    torrents the feed has picked; the RSS feed serves the active ones. Only one active pick per
            episode. Bad picks are kept (status 'bad') so they are never picked again.
- episodes: a show's episode list from TVmaze; drives backfill and its progress.
- blocked:  releases marked bad, by infohash; searches skip them.
- meta:     small key/value state (the follower mailer's place in the run history, last feed run).
"""
from __future__ import annotations

import re
import secrets
import sqlite3
import time
from dataclasses import dataclass, fields
from pathlib import Path

from .naming import norm

SCHEMA = """
CREATE TABLE IF NOT EXISTS shows (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL UNIQUE,              -- library folder name
    feed_enabled INTEGER NOT NULL DEFAULT 0,
    query TEXT NOT NULL DEFAULT '',         -- search terms; '' = the name without its year
    quality TEXT NOT NULL DEFAULT '',       -- '' = feed_quality from the config
    exclude TEXT NOT NULL DEFAULT '',       -- comma separated, on top of feed_exclude
    from_season INTEGER,                    -- the feed picks episodes from here on
    from_episode INTEGER,
    backfill INTEGER NOT NULL DEFAULT 0,    -- fill in episodes before from_*, a few at a time
    tvmaze_id INTEGER,
    tvmaze_name TEXT,
    tvmaze_premiered TEXT,
    tvmaze_confirmed INTEGER NOT NULL DEFAULT 0,
    episodes_refreshed REAL,
    added REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS people (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    token TEXT NOT NULL UNIQUE,
    active INTEGER NOT NULL DEFAULT 1,
    added REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS follows (
    person_id INTEGER NOT NULL,
    show_id INTEGER NOT NULL,
    PRIMARY KEY (person_id, show_id)
);
CREATE TABLE IF NOT EXISTS grabs (
    id INTEGER PRIMARY KEY,
    show_id INTEGER NOT NULL,
    season INTEGER NOT NULL,
    episode INTEGER NOT NULL,
    episode_end INTEGER,
    title TEXT NOT NULL,                    -- release name
    link TEXT NOT NULL,                     -- magnet or .torrent URL
    infohash TEXT,
    guid TEXT NOT NULL UNIQUE,              -- what qBittorrent remembers; changed to redownload
    size INTEGER,
    seeders INTEGER,
    indexer TEXT,
    kind TEXT NOT NULL DEFAULT 'new',       -- new | backfill
    status TEXT NOT NULL DEFAULT 'active',  -- active | bad | replaced
    found REAL NOT NULL,
    filed_ts REAL                           -- when the episode was seen in the library
);
CREATE UNIQUE INDEX IF NOT EXISTS grabs_one_active ON grabs(show_id, season, episode) WHERE status = 'active';
CREATE TABLE IF NOT EXISTS episodes (
    show_id INTEGER NOT NULL,
    season INTEGER NOT NULL,
    episode INTEGER NOT NULL,
    airdate TEXT,
    title TEXT,
    state TEXT NOT NULL DEFAULT 'wanted',   -- have | wanted | grabbed | not_found
    tries INTEGER NOT NULL DEFAULT 0,
    next_try REAL,
    PRIMARY KEY (show_id, season, episode)
);
CREATE TABLE IF NOT EXISTS blocked (
    infohash TEXT PRIMARY KEY,
    title TEXT,
    ts REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""

_EMAIL = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
_TRAILING_YEAR = re.compile(r"\s*\(\d{4}\)\s*$")


class StoreError(Exception):
    """Bad input from the dashboard; the message is shown to the user."""


@dataclass
class Show:
    id: int
    name: str
    feed_enabled: bool
    query: str
    quality: str
    exclude: str
    from_season: int | None
    from_episode: int | None
    backfill: bool
    tvmaze_id: int | None
    tvmaze_name: str | None
    tvmaze_premiered: str | None
    tvmaze_confirmed: bool
    episodes_refreshed: float | None
    added: float

    @property
    def search_query(self) -> str:
        return self.query.strip() or _TRAILING_YEAR.sub("", self.name)

    @property
    def start(self) -> tuple[int, int] | None:
        if self.from_season is None or self.from_episode is None:
            return None
        return self.from_season, self.from_episode

    def quality_for(self, default: str) -> str:
        return (self.quality.strip() or default).lower()

    def exclude_for(self, default: tuple[str, ...]) -> tuple[str, ...]:
        own = tuple(t.strip().lower() for t in self.exclude.split(",") if t.strip())
        return tuple(default) + own


@dataclass
class Person:
    id: int
    name: str
    email: str
    token: str
    active: bool
    added: float


@dataclass
class Grab:
    id: int
    show_id: int
    season: int
    episode: int
    episode_end: int | None
    title: str
    link: str
    infohash: str | None
    guid: str
    size: int | None
    seeders: int | None
    indexer: str | None
    kind: str
    status: str
    found: float
    filed_ts: float | None


@dataclass
class Episode:
    show_id: int
    season: int
    episode: int
    airdate: str | None
    title: str | None
    state: str
    tries: int
    next_try: float | None


def _row(cls, row: sqlite3.Row):
    names = {f.name for f in fields(cls)}
    return cls(**{k: row[k] for k in row.keys() if k in names})


class ShowStore:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        self.db.commit()

    def close(self) -> None:
        self.db.close()

    def _x(self, sql: str, args: tuple = ()) -> sqlite3.Cursor:
        cur = self.db.execute(sql, args)
        self.db.commit()
        return cur

    # ------------------------------------------------------------------ meta
    def get_meta(self, key: str) -> str | None:
        row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        self._x("INSERT OR REPLACE INTO meta(key, value) VALUES(?, ?)", (key, value))

    # ----------------------------------------------------------------- shows
    def shows(self) -> list[Show]:
        return [_row(Show, r) for r in self.db.execute("SELECT * FROM shows ORDER BY name COLLATE NOCASE")]

    def show(self, show_id: int) -> Show | None:
        r = self.db.execute("SELECT * FROM shows WHERE id=?", (show_id,)).fetchone()
        return _row(Show, r) if r else None

    def show_by_name(self, name: str) -> Show | None:
        """Exact folder name first, then the same title ignoring case, punctuation and year."""
        r = self.db.execute("SELECT * FROM shows WHERE name=?", (name,)).fetchone()
        if r:
            return _row(Show, r)
        key = norm(name)
        matches = [s for s in self.shows() if norm(s.name) == key]
        return matches[0] if len(matches) == 1 else None

    def add_show(self, name: str) -> Show:
        name = name.strip()
        if not name or "/" in name or "\\" in name or name in (".", ".."):
            raise StoreError("Enter the show's name as its library folder is (or will be) named, e.g. 'The Boys (2019)'")
        existing = self.show_by_name(name)
        if existing:
            return existing
        cur = self._x("INSERT INTO shows(name, added) VALUES(?, ?)", (name, time.time()))
        return self.show(cur.lastrowid)

    def update_show(self, show_id: int, **values) -> Show:
        allowed = {f.name for f in fields(Show)} - {"id", "added"}
        bad = set(values) - allowed
        if bad:
            raise ValueError(f"unknown show fields {sorted(bad)}")
        if values:
            sets = ", ".join(f"{k}=?" for k in values)
            self._x(f"UPDATE shows SET {sets} WHERE id=?", (*values.values(), show_id))
        return self.show(show_id)

    def delete_show(self, show_id: int) -> None:
        for table in ("follows", "episodes"):
            self.db.execute(f"DELETE FROM {table} WHERE show_id=?", (show_id,))
        self.db.execute("UPDATE grabs SET status='replaced' WHERE show_id=? AND status='active'", (show_id,))
        self.db.execute("DELETE FROM shows WHERE id=?", (show_id,))
        self.db.commit()

    # ---------------------------------------------------------------- people
    def people(self, active_only: bool = False) -> list[Person]:
        sql = "SELECT * FROM people" + (" WHERE active=1" if active_only else "") + " ORDER BY name COLLATE NOCASE"
        return [_row(Person, r) for r in self.db.execute(sql)]

    def person(self, person_id: int) -> Person | None:
        r = self.db.execute("SELECT * FROM people WHERE id=?", (person_id,)).fetchone()
        return _row(Person, r) if r else None

    @staticmethod
    def _check_person(name: str, email: str) -> tuple[str, str]:
        name, email = name.strip(), email.strip()
        if not name:
            raise StoreError("Enter a name")
        if not _EMAIL.match(email):
            raise StoreError(f"{email!r} doesn't look like an email address")
        return name, email

    def add_person(self, name: str, email: str) -> Person:
        name, email = self._check_person(name, email)
        try:
            cur = self._x("INSERT INTO people(name, email, token, added) VALUES(?, ?, ?, ?)",
                          (name, email, secrets.token_urlsafe(18), time.time()))
        except sqlite3.IntegrityError:
            raise StoreError(f"{email} is already on the list") from None
        return self.person(cur.lastrowid)

    def update_person(self, person_id: int, name: str, email: str, active: bool) -> Person:
        name, email = self._check_person(name, email)
        try:
            self._x("UPDATE people SET name=?, email=?, active=? WHERE id=?",
                    (name, email, int(active), person_id))
        except sqlite3.IntegrityError:
            raise StoreError(f"{email} is already on the list") from None
        return self.person(person_id)

    def delete_person(self, person_id: int) -> None:
        self.db.execute("DELETE FROM follows WHERE person_id=?", (person_id,))
        self.db.execute("DELETE FROM people WHERE id=?", (person_id,))
        self.db.commit()

    # --------------------------------------------------------------- follows
    def set_follows(self, person_id: int, show_ids: list[int]) -> None:
        self.db.execute("DELETE FROM follows WHERE person_id=?", (person_id,))
        self.db.executemany("INSERT OR IGNORE INTO follows(person_id, show_id) VALUES(?, ?)",
                            [(person_id, s) for s in show_ids])
        self.db.commit()

    def follows_of(self, person_id: int) -> set[int]:
        return {r[0] for r in self.db.execute("SELECT show_id FROM follows WHERE person_id=?", (person_id,))}

    def followers(self, show_id: int, active_only: bool = True) -> list[Person]:
        sql = ("SELECT p.* FROM people p JOIN follows f ON f.person_id = p.id WHERE f.show_id=?"
               + (" AND p.active=1" if active_only else "") + " ORDER BY p.name COLLATE NOCASE")
        return [_row(Person, r) for r in self.db.execute(sql, (show_id,))]

    def follower_counts(self) -> dict[int, int]:
        return dict(self.db.execute("SELECT show_id, COUNT(*) FROM follows GROUP BY show_id").fetchall())

    # ----------------------------------------------------------------- grabs
    def add_grab(self, show_id: int, season: int, episode: int, episode_end: int | None, title: str,
                 link: str, infohash: str | None, guid: str, size: int | None, seeders: int | None,
                 indexer: str | None, kind: str = "new") -> Grab:
        """Make this the episode's active pick. Any previous active pick becomes 'replaced'."""
        if self.db.execute("SELECT 1 FROM grabs WHERE guid=?", (guid,)).fetchone():
            guid = f"{guid}#{secrets.token_hex(4)}"  # the same release picked again (e.g. after a fix)
        self.db.execute("UPDATE grabs SET status='replaced' WHERE show_id=? AND season=? AND episode=? "
                        "AND status='active'", (show_id, season, episode))
        cur = self.db.execute(
            "INSERT INTO grabs(show_id, season, episode, episode_end, title, link, infohash, guid, size, "
            "seeders, indexer, kind, found) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (show_id, season, episode, episode_end, title, link, (infohash or "").lower() or None, guid,
             size, seeders, indexer, kind, time.time()))
        self.db.commit()
        return self.grab(cur.lastrowid)

    def grab(self, grab_id: int) -> Grab | None:
        r = self.db.execute("SELECT * FROM grabs WHERE id=?", (grab_id,)).fetchone()
        return _row(Grab, r) if r else None

    def active_grab(self, show_id: int, season: int, episode: int) -> Grab | None:
        r = self.db.execute("SELECT * FROM grabs WHERE show_id=? AND season=? AND episode=? AND status='active'",
                            (show_id, season, episode)).fetchone()
        return _row(Grab, r) if r else None

    def grabs(self, show_id: int | None = None, status: str | None = "active", limit: int = 500) -> list[Grab]:
        sql, args = "SELECT * FROM grabs WHERE 1=1", []
        if show_id is not None:
            sql += " AND show_id=?"
            args.append(show_id)
        if status is not None:
            sql += " AND status=?"
            args.append(status)
        sql += " ORDER BY found DESC, id DESC LIMIT ?"
        return [_row(Grab, r) for r in self.db.execute(sql, (*args, limit))]

    def feed_grabs(self, days: int) -> list[Grab]:
        """What the RSS feed lists: active picks from the last `days` days, newest first."""
        return [_row(Grab, r) for r in self.db.execute(
            "SELECT * FROM grabs WHERE status='active' AND found > ? ORDER BY found DESC, id DESC",
            (time.time() - days * 86400,))]

    def grabs_since(self, ts: float) -> int:
        return self.db.execute("SELECT COUNT(*) FROM grabs WHERE found > ?", (ts,)).fetchone()[0]

    def set_grab(self, grab_id: int, **values) -> None:
        allowed = {"status", "guid", "filed_ts", "found"}
        if set(values) - allowed:
            raise ValueError(f"unknown grab fields {sorted(set(values) - allowed)}")
        sets = ", ".join(f"{k}=?" for k in values)
        self._x(f"UPDATE grabs SET {sets} WHERE id=?", (*values.values(), grab_id))

    def in_flight(self, show_id: int, kind: str, stall_after: float) -> list[Grab]:
        """Active picks of this kind not filed yet and newer than stall_after (a timestamp)."""
        return [_row(Grab, r) for r in self.db.execute(
            "SELECT * FROM grabs WHERE show_id=? AND kind=? AND status='active' AND filed_ts IS NULL "
            "AND found > ? ORDER BY found", (show_id, kind, stall_after))]

    def is_backfill(self, show_id: int, season: int, episode: int) -> bool:
        """True if the episode's latest pick (any status) came from backfill."""
        r = self.db.execute("SELECT kind FROM grabs WHERE show_id=? AND season=? AND episode=? "
                            "ORDER BY id DESC LIMIT 1", (show_id, season, episode)).fetchone()
        return bool(r and r[0] == "backfill")

    # --------------------------------------------------------------- blocked
    def block(self, infohash: str | None, title: str) -> None:
        if infohash:
            self._x("INSERT OR REPLACE INTO blocked(infohash, title, ts) VALUES(?, ?, ?)",
                    (infohash.lower(), title, time.time()))

    def blocked(self) -> set[str]:
        return {r[0] for r in self.db.execute("SELECT infohash FROM blocked")}

    # -------------------------------------------------------------- episodes
    def episodes(self, show_id: int) -> list[Episode]:
        return [_row(Episode, r) for r in self.db.execute(
            "SELECT * FROM episodes WHERE show_id=? ORDER BY season, episode", (show_id,))]

    def replace_episode_list(self, show_id: int, eps: list[tuple[int, int, str | None, str | None]]) -> None:
        """Merge TVmaze's (season, episode, airdate, title) list, keeping each known episode's state."""
        self.db.executemany(
            "INSERT INTO episodes(show_id, season, episode, airdate, title) VALUES(?,?,?,?,?) "
            "ON CONFLICT(show_id, season, episode) DO UPDATE SET airdate=excluded.airdate, title=excluded.title",
            [(show_id, s, e, a, t) for s, e, a, t in eps])
        self.db.execute("UPDATE shows SET episodes_refreshed=? WHERE id=?", (time.time(), show_id))
        self.db.commit()

    def clear_episodes(self, show_id: int) -> None:
        self._x("DELETE FROM episodes WHERE show_id=?", (show_id,))

    def set_episode(self, show_id: int, season: int, episode: int, **values) -> None:
        allowed = {"state", "tries", "next_try"}
        if set(values) - allowed:
            raise ValueError(f"unknown episode fields {sorted(set(values) - allowed)}")
        sets = ", ".join(f"{k}=?" for k in values)
        self._x(f"UPDATE episodes SET {sets} WHERE show_id=? AND season=? AND episode=?",
                (*values.values(), show_id, season, episode))
