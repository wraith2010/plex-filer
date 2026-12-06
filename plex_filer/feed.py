"""The show feed: find torrents for subscribed shows and queue them for qBittorrent.

    python -m plex_filer.feed -c /etc/plex-filer/config.toml [--show NAME] [-v]

For each show with the feed on, searches Torznab (Prowlarr/Jackett) and picks the best release
of every episode from the show's start episode on that isn't in the library yet. Picks become
items of the dashboard's RSS feed (/feed.xml), which qBittorrent downloads into tv_source; the
filer then files them as usual.

Backfill (per show) fills in the episodes before the start episode, oldest first, a few at a
time: at most backfill_in_flight are downloading at once, and the next is picked only when one
has been filed. The episode list comes from TVmaze. An episode no indexer has is retried
after 1, then 3, then 7 days, and backfill moves on meanwhile.

No Claude here: release names carry SxxEyy, and the show name is checked against the search.
"""
from __future__ import annotations

import argparse
import json
import logging
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config, load_config
from .naming import episodes_on_disk
from .shows import Show, ShowStore
from .torznab import Release, SearchError, Torznab, pick
from .tvmaze import TVmaze, TVmazeError

log = logging.getLogger("plex-filer")

BACKOFF_DAYS = (1, 3, 7)
REFRESH_EPISODES = 86400  # TVmaze episode lists are refreshed daily
LAST_RUN = "feed_last_run"


@dataclass
class FeedResult:
    picked: list[str] = field(default_factory=list)      # release names
    backfill: list[str] = field(default_factory=list)
    not_found: list[str] = field(default_factory=list)   # "Show S01E02"
    errors: list[str] = field(default_factory=list)

    def merge(self, other: FeedResult) -> None:
        for k in ("picked", "backfill", "not_found", "errors"):
            getattr(self, k).extend(getattr(other, k))

    def summary(self) -> str:
        return (f"{len(self.picked)} new, {len(self.backfill)} backfill, "
                f"{len(self.not_found)} not found, {len(self.errors)} errors")


def today() -> str:
    return time.strftime("%Y-%m-%d")


class Feed:
    def __init__(self, cfg: Config, store: ShowStore, search: Torznab | None = None,
                 tvmaze: TVmaze | None = None, now=time.time):
        self.cfg = cfg
        self.store = store
        self.search = search or Torznab(cfg.torznab_urls, cfg.torznab_categories)
        self.tvmaze = tvmaze or TVmaze()
        self.now = now

    # ---------------------------------------------------------------- helpers
    def show_dir(self, show: Show) -> Path:
        return self.cfg.tv_library / show.name

    def have(self, show: Show) -> dict[tuple[int, int], list[Path]]:
        return episodes_on_disk(self.show_dir(show), self.cfg.video_extensions)

    def pick_for(self, show: Show, releases: list[Release]) -> dict[tuple[int, int], Release]:
        return pick(releases, show.search_query, show.quality_for(self.cfg.feed_quality),
                    show.exclude_for(self.cfg.feed_exclude), self.cfg.feed_min_seeders, self.store.blocked())

    def add(self, show: Show, r: Release, kind: str) -> bool:
        try:
            self.store.add_grab(show.id, r.season, r.episode, r.episode_end, r.title, r.link, r.infohash,
                                r.guid, r.size, r.seeders, r.indexer, kind)
        except sqlite3.IntegrityError:  # picked meanwhile (e.g. "Search now" during a timer run)
            return False
        self.store.set_episode(show.id, r.season, r.episode, state="grabbed", tries=0, next_try=None)
        log.info("[feed] %s %s S%02dE%02d: %s (%s seeders)", kind, show.name, r.season, r.episode,
                 r.title, r.seeders)
        return True

    def default_start(self, show: Show) -> tuple[int, int] | None:
        """Where the feed should start for a show: after the newest episode in the library, else
        the newest aired episode TVmaze knows (older ones are backfill's), else None."""
        have = self.have(show)
        if have:
            s, e = max(have)
            return s, e + 1
        if show.tvmaze_id:
            try:
                eps = self.tvmaze.episodes(show.tvmaze_id)
            except TVmazeError:
                return None
            aired = [(x.season, x.episode) for x in eps if x.airdate and x.airdate <= today()]
            if aired:
                return max(aired)
            if eps:
                return min((x.season, x.episode) for x in eps)
        return None

    # ------------------------------------------------------------------- state
    def sync(self, show: Show) -> dict[tuple[int, int], list[Path]]:
        """Note what has reached the library: picks get filed_ts, episodes their state."""
        have = self.have(show)
        now = self.now()
        active = {(g.season, g.episode): g for g in self.store.grabs(show.id, status="active")}
        for k, g in active.items():
            if k in have and g.filed_ts is None:
                self.store.set_grab(g.id, filed_ts=now)
        for ep in self.store.episodes(show.id):
            k = (ep.season, ep.episode)
            state = ("have" if k in have else "grabbed" if k in active else
                     "wanted" if ep.state in ("have", "grabbed") else ep.state)
            if state != ep.state:
                self.store.set_episode(show.id, ep.season, ep.episode, state=state)
        return have

    def refresh_episodes(self, show: Show, force: bool = False) -> None:
        if not show.tvmaze_id:
            return
        if not force and show.episodes_refreshed and self.now() - show.episodes_refreshed < REFRESH_EPISODES:
            return
        eps = self.tvmaze.episodes(show.tvmaze_id)
        self.store.replace_episode_list(show.id, [(x.season, x.episode, x.airdate, x.title) for x in eps])

    # -------------------------------------------------------------------- run
    def run(self, only: str | None = None) -> FeedResult:
        total = FeedResult()
        shows = [s for s in self.store.shows() if s.feed_enabled or s.backfill]
        if only:
            shows = [s for s in shows if s.name.lower() == only.lower()]
        if shows and not self.search.configured:
            total.errors.append("No Torznab URL configured: set torznab_urls in the [feed] section")
            log.error("[feed] %s", total.errors[-1])
            return total
        for show in shows:
            total.merge(self.run_show(show))
        for e in total.errors:
            log.error("[feed] %s", e)
        log.info("[feed] %s", total.summary())
        self.store.set_meta(LAST_RUN, json.dumps({"ts": self.now(), "picked": len(total.picked),
                                                  "backfill": len(total.backfill),
                                                  "not_found": len(total.not_found),
                                                  "errors": total.errors}))
        return total

    def run_show(self, show: Show) -> FeedResult:
        res = FeedResult()
        if not self.cfg.tv_library.is_dir():
            res.errors.append(f"TV library missing or unmounted: {self.cfg.tv_library}")
            return res
        try:
            if show.backfill and show.tvmaze_confirmed:
                self.refresh_episodes(show)
        except TVmazeError as e:
            res.errors.append(f"{show.name}: {e}")
        have = self.sync(show)
        try:
            if show.feed_enabled:
                self._new(show, have, res)
            if show.backfill:
                self._backfill(show, have, res)
        except SearchError as e:
            res.errors.append(f"{show.name}: search failed: {e}")
        return res

    def _new(self, show: Show, have: dict, res: FeedResult) -> None:
        start = show.start
        if start is None:
            res.errors.append(f"{show.name}: no start episode set, so nothing is picked "
                              "(set one on the show's page)")
            return
        best = self.pick_for(show, self.search.search(show.search_query))
        for k in sorted(best):
            r = best[k]
            if k < start or k in have or self.store.active_grab(show.id, *k):
                continue
            if self.add(show, r, "new"):
                res.picked.append(r.title)

    def _backfill(self, show: Show, have: dict, res: FeedResult) -> None:
        if not (show.tvmaze_id and show.tvmaze_confirmed):
            return  # waits for the TVmaze match to be confirmed on the show's page
        now = self.now()
        stall_after = now - self.cfg.backfill_stall_hours * 3600
        slots = self.cfg.backfill_in_flight - len(self.store.in_flight(show.id, "backfill", stall_after))
        if slots <= 0:
            return
        start, day = show.start, today()
        wanted = [ep for ep in self.store.episodes(show.id)
                  if ep.state in ("wanted", "not_found") and ep.airdate and ep.airdate <= day
                  and (start is None or (ep.season, ep.episode) < start)
                  and (ep.next_try is None or ep.next_try <= now)]
        searches = 0
        for ep in wanted:
            if slots <= 0 or searches >= self.cfg.backfill_in_flight + 4:  # be gentle with indexers
                break
            k = (ep.season, ep.episode)
            if k in have or self.store.active_grab(show.id, *k):
                continue
            searches += 1
            r = self.pick_for(show, self.search.search(show.search_query, ep.season, ep.episode)).get(k)
            if r and self.add(show, r, "backfill"):
                res.backfill.append(r.title)
                slots -= 1
            elif not r:
                tries = ep.tries + 1
                wait = BACKOFF_DAYS[min(tries, len(BACKOFF_DAYS)) - 1] * 86400
                self.store.set_episode(show.id, ep.season, ep.episode, state="not_found", tries=tries,
                                       next_try=now + wait)
                res.not_found.append(f"{show.name} S{ep.season:02d}E{ep.episode:02d}")
                log.info("[feed] backfill: nothing acceptable for %s S%02dE%02d; next try in %d day(s)",
                         show.name, ep.season, ep.episode, wait // 86400)


def last_run(store: ShowStore) -> dict | None:
    raw = store.get_meta(LAST_RUN)
    try:
        return json.loads(raw) if raw else None
    except ValueError:
        return None


def main() -> int:
    ap = argparse.ArgumentParser(prog="plex-filer-feed", description="search for new episodes of subscribed shows")
    ap.add_argument("-c", "--config", type=Path, default=Path("/etc/plex-filer/config.toml"))
    ap.add_argument("--show", help="only this show (its library folder name)")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s [%(levelname)s] %(message)s", stream=sys.stdout)
    cfg = load_config(args.config if args.config.exists() else None)
    store = ShowStore(cfg.db_path)
    try:
        res = Feed(cfg, store).run(args.show)
    finally:
        store.close()
    return 1 if res.errors else 0


if __name__ == "__main__":
    sys.exit(main())
