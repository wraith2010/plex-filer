"""Shared helpers for the show feed tests."""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from plex_filer.config import Config
from plex_filer.shows import ShowStore
from plex_filer.torznab import parse_feed
from plex_filer.tvmaze import TVEpisode, TVShow

OLD = time.time() - 3 * 3600


def torznab_xml(items: list[dict]) -> bytes:
    """A Torznab answer. Each item: title, seeders, size, hash (or link)."""
    out = []
    for i, it in enumerate(items):
        h = it.get("hash", f"{i:040x}")
        link = it.get("link", f"magnet:?xt=urn:btih:{h}&dn=x")
        out.append(
            f"<item><title>{it['title']}</title><guid>guid-{h}</guid><link>{link.replace('&', '&amp;')}</link>"
            f"<pubDate>Mon, 01 Dec 2026 10:00:00 +0000</pubDate>"
            f'<torznab:attr name="seeders" value="{it.get("seeders", 10)}"/>'
            f'<torznab:attr name="size" value="{it.get("size", 500_000_000)}"/>'
            f'<torznab:attr name="infohash" value="{h}"/></item>')
    return ('<?xml version="1.0"?><rss version="2.0" xmlns:torznab="http://torznab.com/schemas/2015/feed">'
            f'<channel>{"".join(out)}</channel></rss>').encode()


class FakeSearch:
    """Stands in for Torznab: returns the given items, filtered like an indexer would."""
    configured = True

    def __init__(self, items: list[dict] | None = None):
        self.items = items or []
        self.calls: list[tuple] = []

    def search(self, query, season=None, episode=None):
        self.calls.append((query, season, episode))
        rels = parse_feed(torznab_xml(self.items), "fake")
        if season is not None:
            rels = [r for r in rels if r.season == season and (episode is None or r.episode == episode)]
        return rels


class FakeTVmaze:
    def __init__(self, eps: list[tuple[int, int, str]] | None = None, show=None):
        self.eps = eps or []
        self._show = show or TVShow(42, "Slow Horses", "2022-04-01", None)

    def find(self, name):
        return self._show

    def show(self, show_id):
        return self._show if show_id == self._show.id else None

    def episodes(self, show_id):
        return [TVEpisode(s, e, a, f"Episode {e}") for s, e, a in self.eps]


def make_video(path: Path, size: int = 60 * 1024 * 1024) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
    os.utime(path, (OLD, OLD))
    return path


@pytest.fixture
def cfg(tmp_path) -> Config:
    c = Config(tv_source=tmp_path / "stage/tv", tv_library=tmp_path / "plex/tv",
               movie_source=tmp_path / "stage/movies", movie_library=tmp_path / "plex/movies",
               review_dir=tmp_path / "stage/review", state_dir=tmp_path / "state",
               torznab_urls=("http://prowlarr/1/api",))
    for d in (c.tv_source, c.tv_library, c.movie_source, c.movie_library):
        d.mkdir(parents=True)
    return c


@pytest.fixture
def store(cfg):
    s = ShowStore(cfg.db_path)
    yield s
    s.close()
