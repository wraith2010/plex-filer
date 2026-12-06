"""Fix a bad download: get the same torrent again, or a different one, for one episode.

Every fix takes the filer's lock, then clears the way for the new download:
- the bad copy is deleted from the Plex library (the filer skips an episode whose file already
  exists, so otherwise the new download would never be filed), and its ledger rows are marked;
- the old torrent is removed from qBittorrent with its files, when qbit_url is set. qBittorrent
  refuses a torrent it already has, so for "redownload" that removal is needed either way.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config
from .feed import Feed
from .history import History
from .ledger import Ledger
from .qbit import QBit, QBitError
from .review import ActionError, filer_lock
from .shows import Grab, Show, ShowStore
from .torznab import Release, SearchError, matches_show, rejection

log = logging.getLogger("plex-filer")


@dataclass
class Candidate:
    release: Release
    why_not: str  # '' = acceptable
    current: bool  # the episode's active pick


@dataclass
class FixView:
    show: Show
    season: int
    episode: int
    grab: Grab | None  # the active pick, if any
    history: list[Grab]  # every pick for this episode, newest first
    files: list[Path]
    candidates: list[Candidate] = field(default_factory=list)
    search_error: str = ""


class Fixer:
    def __init__(self, cfg: Config, store: ShowStore, ledger: Ledger, history: History | None = None,
                 feed: Feed | None = None, qbit: QBit | None = None):
        self.cfg = cfg
        self.store = store
        self.ledger = ledger
        self.history = history
        self.feed = feed or Feed(cfg, store)
        self.qbit = qbit if qbit is not None else QBit.from_config(cfg)

    def _show(self, show_id: int) -> Show:
        show = self.store.show(show_id)
        if show is None:
            raise ActionError("No such show")
        return show

    def _picks(self, show_id: int, s: int, e: int) -> list[Grab]:
        return [g for g in self.store.grabs(show_id, status=None, limit=10000) if (g.season, g.episode) == (s, e)]

    # ------------------------------------------------------------------- view
    def view(self, show_id: int, s: int, e: int, search: bool = True) -> FixView:
        show = self._show(show_id)
        v = FixView(show, s, e, self.store.active_grab(show_id, s, e), self._picks(show_id, s, e),
                    self.feed.have(show).get((s, e), []))
        if not search:
            return v
        try:
            found = self.feed.search.search(show.search_query, s, e)
        except SearchError as ex:
            v.search_error = str(ex)
            return v
        blocked = self.store.blocked()
        quality = show.quality_for(self.cfg.feed_quality)
        exclude = show.exclude_for(self.cfg.feed_exclude)
        current = v.grab.infohash if v.grab else None
        seen: set[str] = set()
        for r in found:
            if (r.season, r.episode) != (s, e) or not matches_show(r.show_part, show.search_query):
                continue
            key = r.infohash or r.link
            if key in seen:  # the same torrent from two indexers
                continue
            seen.add(key)
            v.candidates.append(Candidate(r, rejection(r, show.search_query, quality, exclude,
                                                       self.cfg.feed_min_seeders, blocked),
                                          bool(current and r.infohash == current)))
        v.candidates.sort(key=lambda c: (bool(c.why_not), -(c.release.seeders or 0)))
        return v

    # ---------------------------------------------------------------- actions
    def redownload(self, show_id: int, s: int, e: int) -> str:
        show = self._show(show_id)
        picks = self._picks(show_id, s, e)
        if not picks:
            raise ActionError("This episode didn't come from the feed, so there is nothing to redownload. "
                              "Pick a torrent below instead.")
        g = picks[0]
        with filer_lock(self.cfg):
            notes = self._clear(show, s, e, g)
            n = sum(1 for p in picks if "#retry" in p.guid) + 1
            if g.status != "active":
                cur = self.store.active_grab(show_id, s, e)
                if cur:
                    self.store.set_grab(cur.id, status="replaced")
            self.store.set_grab(g.id, status="active", guid=f"{g.guid.split('#retry')[0]}#retry{n}",
                                found=time.time(), filed_ts=None)
            self.store.set_episode(show_id, s, e, state="grabbed")
            self._event(show, s, e, g.title, "redownload of the same torrent")
        if not self.qbit or not g.infohash:
            notes.append("Remove the old torrent from qBittorrent (with its files) if you haven't: "
                         "qBittorrent won't add a torrent it already has.")
        return f"Requeued {g.title}. " + " ".join(notes)

    def use(self, show_id: int, s: int, e: int, release: dict) -> str:
        show = self._show(show_id)
        title, link = (release.get("title") or "").strip(), (release.get("link") or "").strip()
        if not title or not link.startswith(("magnet:", "http://", "https://")):
            raise ActionError("That torrent's details are missing; search again")
        r = Release(title=title, link=link, guid=release.get("guid") or link,
                    infohash=(release.get("infohash") or "").lower() or None,
                    size=_int(release.get("size")), seeders=_int(release.get("seeders")),
                    indexer=release.get("indexer") or None, published=None,
                    season=s, episode=e, episode_end=_int(release.get("episode_end")), show_part="")
        return self._replace(show, s, e, r)

    def next_best(self, show_id: int, s: int, e: int) -> str:
        v = self.view(show_id, s, e)
        if v.search_error:
            raise ActionError(f"Search failed: {v.search_error}")
        bad = {g.infohash for g in v.history if g.infohash}
        for c in v.candidates:
            if not c.why_not and not c.current and c.release.infohash not in bad:
                return self._replace(v.show, s, e, c.release)
        raise ActionError("No other acceptable torrent found for this episode. "
                          "Try again later, or pick one of the rejected ones by hand.")

    # --------------------------------------------------------------- helpers
    def _replace(self, show: Show, s: int, e: int, r: Release) -> str:
        old = self.store.active_grab(show.id, s, e) or next(iter(self._picks(show.id, s, e)), None)
        with filer_lock(self.cfg):
            notes = self._clear(show, s, e, old)
            if old:
                self.store.set_grab(old.id, status="bad")
                if old.infohash and old.infohash != r.infohash:
                    self.store.block(old.infohash, old.title)
            kind = old.kind if old else ("backfill" if show.backfill and show.start and (s, e) < show.start
                                         else "new")
            self.store.add_grab(show.id, s, e, r.episode_end, r.title, r.link, r.infohash, r.guid,
                                r.size, r.seeders, r.indexer, kind)
            self.store.set_episode(show.id, s, e, state="grabbed", tries=0, next_try=None)
            self._event(show, s, e, r.title, f"replaced {old.title}" if old else "picked by hand")
        if old and (not self.qbit or not old.infohash):
            notes.append("Remove the old torrent from qBittorrent (with its files).")
        return f"Queued {r.title}. " + " ".join(notes)

    def _clear(self, show: Show, s: int, e: int, old: Grab | None) -> list[str]:
        """Delete the episode's library copy and the old torrent. Returns notes for the user."""
        notes = []
        show_dir = (self.cfg.tv_library / show.name).resolve()
        for f in self.feed.have(show).get((s, e), []):
            if show_dir not in f.resolve().parents:
                continue
            try:
                f.unlink()
            except OSError as ex:
                raise ActionError(f"Could not delete {f.name} from the library: {ex}") from ex
            self.ledger.redirect(str(f), "replaced", None)
            notes.append(f"Deleted {f.name} from the library.")
            log.info("Fix: deleted %s", f)
        if old and old.infohash and self.qbit:
            try:
                self.qbit.delete(old.infohash, delete_files=True)
                notes.append("Removed the old torrent from qBittorrent.")
            except QBitError as ex:
                notes.append(f"Could not remove the old torrent from qBittorrent ({ex}): remove it by hand.")
        return notes

    def _event(self, show: Show, s: int, e: int, title: str, detail: str) -> None:
        if self.history is not None:
            self.history.event("tv", title, "web:refetch", None,
                               f"{show.name} S{s:02d}E{e:02d}: {detail}")


def _int(v) -> int | None:
    try:
        return int(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None
