"""Follower emails: tell people when episodes of the shows they follow land in Plex.

Driven by the run history, not by hooks in the filer: after each run, every TV episode filed
since the last time we looked (by a run, or from the dashboard's review page) is matched to
its show, and each follower of those shows gets one email. A place in the history (the last
event id handled) is kept in the show store, so nothing is sent twice. Episodes that arrived
through backfill are not announced: followers hear about new episodes, not a back catalogue.

Never raises into the filer: a mail problem is logged and the run carries on.
"""
from __future__ import annotations

import logging
import socket
import textwrap
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from .config import Config
from .history import History
from .naming import episode_tag, parse_episode_tag
from .notify import smtp_configured, smtp_send
from .shows import Person, ShowStore

log = logging.getLogger("plex-filer")

MARK = "followers_last_event"
FILED_OUTCOMES = ("filed", "web:filed")
SUBJECT_MAX = 110


@dataclass
class NewEpisode:
    show_id: int
    show: str
    season: int
    episode: int
    episode_end: int | None
    summary: str  # Claude's summary, if it described this very episode

    @property
    def code(self) -> str:
        return episode_tag(self.season, self.episode, self.episode_end)


def _show_folder(cfg: Config, dest: str) -> str | None:
    """The library folder a filed episode went into, or None if it isn't under tv_library."""
    lib = PurePosixPath(cfg.tv_library.as_posix())
    p = PurePosixPath(Path(dest).as_posix())
    try:
        rel = p.relative_to(lib)
    except ValueError:
        return None
    return rel.parts[0] if len(rel.parts) >= 2 else None


def collect(cfg: Config, store: ShowStore, history: History, after_id: int) -> tuple[list[NewEpisode], int]:
    """New followed-show episodes filed in events after `after_id`, and the last event id seen."""
    rows = history.db.execute(
        f"SELECT * FROM events WHERE id > ? AND outcome IN ({','.join('?' * len(FILED_OUTCOMES))}) "
        "ORDER BY id", (after_id, *FILED_OUTCOMES)).fetchall()
    last = history.db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
    out: list[NewEpisode] = []
    seen: set[tuple[int, int, int]] = set()
    for r in rows:
        ev = History._event(r)
        if not ev["dest"]:
            continue
        folder = _show_folder(cfg, ev["dest"])
        tag = parse_episode_tag(PurePosixPath(Path(ev["dest"]).as_posix()).name)
        if not folder or not tag:
            continue  # a movie, or not a recognisable episode file
        show = store.show_by_name(folder)
        if show is None:
            continue
        s, e, end = tag
        if (show.id, s, e) in seen or store.is_backfill(show.id, s, e):
            continue
        seen.add((show.id, s, e))
        ident = ev["ident"] or {}
        # The summary is Claude's; use it only if Claude described this very episode.
        same = ident.get("season") == s and ident.get("episode") == e
        out.append(NewEpisode(show.id, show.name, s, e, end, (ident.get("summary") or "") if same else ""))
    return out, last


def compose(person: Person, eps: list[NewEpisode]) -> tuple[str, str]:
    eps = sorted(eps, key=lambda x: (x.show.lower(), x.season, x.episode))
    shows: dict[str, list[NewEpisode]] = {}
    for x in eps:
        shows.setdefault(x.show, []).append(x)

    parts = []
    for name, items in shows.items():
        codes = ", ".join(x.code for x in items)
        parts.append(f"{name} {codes}")
    subject = "New in Plex: "
    shown: list[str] = []
    for i, p in enumerate(parts):
        rest = len(parts) - i
        if shown and len(subject + ", ".join(shown + [p])) > SUBJECT_MAX:
            subject += ", ".join(shown) + f" +{rest} more"
            break
        shown.append(p)
    else:
        subject += ", ".join(shown)

    lines = [f"Hi {person.name},", "",
             f"{'A new episode' if len(eps) == 1 else 'New episodes'} of shows you follow "
             f"{'is' if len(eps) == 1 else 'are'} ready to watch in Plex:"]
    for name, items in shows.items():
        lines += ["", f"  {name}"]
        for x in items:
            lines.append(f"    {x.code}")
            if x.summary:
                lines.append(textwrap.fill(x.summary, 76, initial_indent=" " * 6, subsequent_indent=" " * 6))
    lines += ["", "You get this email because you follow these shows. To change which shows,",
              "or to stop these emails, reply and say so.", "",
              f"-- plex-filer on {socket.gethostname()}"]
    return subject, "\n".join(lines)


def notify_followers(cfg: Config) -> int:
    """Email each follower about newly filed episodes. Returns the number of emails sent."""
    store, history = ShowStore(cfg.db_path), History(cfg.db_path)
    try:
        mark = store.get_meta(MARK)
        if mark is None:  # first run: start from now, don't announce the whole history
            last = history.db.execute("SELECT COALESCE(MAX(id), 0) FROM events").fetchone()[0]
            store.set_meta(MARK, str(last))
            return 0
        eps, last = collect(cfg, store, history, int(mark))
        sent = 0
        if eps and cfg.follower_mail_enabled and cfg.notify_enabled:
            if not smtp_configured():
                log.warning("Follower emails not sent: SMTP_USER / SMTP_PASSWORD not set")
            else:
                by_show: dict[int, list[NewEpisode]] = {}
                for x in eps:
                    by_show.setdefault(x.show_id, []).append(x)
                by_person: dict[int, tuple[Person, list[NewEpisode]]] = {}
                for show_id, items in by_show.items():
                    for p in store.followers(show_id):
                        by_person.setdefault(p.id, (p, []))[1].extend(items)
                for person, items in by_person.values():
                    subject, body = compose(person, items)
                    if smtp_send(cfg, person.email, subject, body):
                        sent += 1
        # Move on even if a mail failed: a retry would re-send to everyone else too.
        store.set_meta(MARK, str(last))
        if sent:
            log.info("Follower emails sent: %d", sent)
        return sent
    finally:
        store.close()
        history.close()


def send_test(cfg: Config, person: Person) -> bool:
    return smtp_send(cfg, person.email, "Plex: test email",
                     f"Hi {person.name},\n\nThis is a test from plex-filer. When new episodes of the shows "
                     "you follow land in Plex, you'll get an email like this one.\n")
