"""Search Torznab indexers (Prowlarr, Jackett) for TV releases. Standard library only."""
from __future__ import annotations

import logging
import os
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from email.utils import parsedate_to_datetime

from .naming import norm

log = logging.getLogger("plex-filer")

TORZNAB_NS = "{http://torznab.com/schemas/2015/feed}"
# Show part, then SxxEyy, optionally a second episode: S01E02E03 / S01E02-E03 / S01E02-03
_RELEASE = re.compile(r"^(?P<show>.*?)[\s._\-\[\(]*S(?P<s>\d{1,3})[\s._]?E(?P<e>\d{1,4})"
                      r"(?:(?:-?E|-)(?P<e2>\d{1,4}))?(?![\d])", re.IGNORECASE)
_YEAR_TAIL = re.compile(r"[\s._\-\(\[]*(?:19|20)\d{2}[\)\]]?$")
_BTIH = re.compile(r"urn:btih:([0-9a-zA-Z]{32,40})")


class SearchError(Exception):
    """No indexer could be searched; the message is shown to the user."""


@dataclass
class Release:
    title: str
    link: str  # magnet or .torrent URL
    guid: str
    infohash: str | None
    size: int | None
    seeders: int | None
    indexer: str | None
    published: float | None
    season: int
    episode: int
    episode_end: int | None
    show_part: str


def parse_release_name(title: str) -> tuple[str, int, int, int | None] | None:
    """(show part, season, episode, episode_end) of a single-episode release name; None for a
    season pack or anything without SxxEyy."""
    m = _RELEASE.search(title)
    if not m:
        return None
    s, e = int(m.group("s")), int(m.group("e"))
    e2 = int(m.group("e2")) if m.group("e2") else None
    return m.group("show"), s, e, e2 if e2 and e2 > e else None


def matches_show(show_part: str, query: str) -> bool:
    """True when the release's show part is the show we searched for: equal once punctuation,
    a leading 'The' and a trailing year are ignored. Stops 'Severance' matching 'Severance Pay'."""
    a = norm(_YEAR_TAIL.sub("", show_part.strip()))
    b = norm(_YEAR_TAIL.sub("", query.strip()))
    return bool(a) and a == b


def _infohash_from(link: str) -> str | None:
    m = _BTIH.search(link or "")
    return m.group(1).lower() if m else None


def parse_feed(data: bytes, indexer: str | None = None) -> list[Release]:
    """Every single-episode release in a Torznab RSS answer."""
    root = ET.fromstring(data)
    err = root if root.tag == "error" else None
    if err is not None:
        raise SearchError(f"indexer error {err.get('code')}: {err.get('description')}")
    out: list[Release] = []
    for item in root.iter("item"):
        title = (item.findtext("title") or "").strip()
        parsed = parse_release_name(title)
        if not parsed:
            continue
        attrs = {a.get("name"): a.get("value") for a in item.findall(f"{TORZNAB_NS}attr")}
        enclosure = item.find("enclosure")
        link = (attrs.get("magneturl") or (enclosure.get("url") if enclosure is not None else None)
                or (item.findtext("link") or "").strip())
        if not link:
            continue

        def num(v):
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return None
        size = num(attrs.get("size")) or num(item.findtext("size")) or (
            num(enclosure.get("length")) if enclosure is not None else None)
        published = None
        if item.findtext("pubDate"):
            try:
                published = parsedate_to_datetime(item.findtext("pubDate")).timestamp()
            except (TypeError, ValueError):
                published = None
        show, s, e, e2 = parsed
        out.append(Release(
            title=title, link=link, guid=(item.findtext("guid") or link).strip(),
            infohash=(attrs.get("infohash") or "").lower() or _infohash_from(link),
            size=size, seeders=num(attrs.get("seeders")),
            indexer=(item.findtext("jackettindexer") or item.findtext("prowlarrindexer") or indexer),
            published=published, season=s, episode=e, episode_end=e2, show_part=show))
    return out


class Torznab:
    def __init__(self, urls: tuple[str, ...], categories: tuple[int, ...], api_key: str | None = None,
                 timeout: float = 30):
        self.urls = urls
        self.categories = categories
        self.api_key = api_key if api_key is not None else os.environ.get("TORZNAB_API_KEY", "")
        self.timeout = timeout

    @property
    def configured(self) -> bool:
        return bool(self.urls)

    def _url(self, base: str, params: dict) -> str:
        q = dict(params)
        if self.api_key and "apikey=" not in base:
            q["apikey"] = self.api_key
        if self.categories:
            q["cat"] = ",".join(str(c) for c in self.categories)
        return base + ("&" if "?" in base else "?") + urllib.parse.urlencode(q)

    def _fetch(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": "plex-filer"})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:
            return r.read()

    def search(self, query: str, season: int | None = None, episode: int | None = None) -> list[Release]:
        """Releases of `query` from every configured indexer. Raises SearchError only if every
        indexer failed; one failing indexer is logged and skipped."""
        if not self.urls:
            raise SearchError("No Torznab URL configured (torznab_urls in the config)")
        params: dict = {"t": "tvsearch", "q": query}
        if season is not None:
            params["season"] = season
            if episode is not None:
                params["ep"] = episode
        out: list[Release] = []
        errors = []
        for base in self.urls:
            label = urllib.parse.urlsplit(base).path.strip("/").split("/")[0] or urllib.parse.urlsplit(base).netloc
            try:
                out += parse_feed(self._fetch(self._url(base, params)), label)
            except (OSError, ET.ParseError, SearchError) as e:
                safe = base.split("?")[0]
                log.warning("Torznab search failed on %s: %s", safe, e)
                errors.append(f"{safe}: {e}")
        if errors and len(errors) == len(self.urls):
            raise SearchError("; ".join(errors))
        return out


def pick(releases: list[Release], query: str, quality: str, exclude: tuple[str, ...], min_seeders: int,
         blocked: set[str]) -> dict[tuple[int, int], Release]:
    """The best acceptable release per (season, episode): right show, quality, no excluded
    terms, enough seeders, not blocked. Best = most seeders, then smallest."""
    best: dict[tuple[int, int], Release] = {}
    for r in acceptable(releases, query, quality, exclude, min_seeders, blocked):
        k = (r.season, r.episode)
        cur = best.get(k)
        if cur is None or _rank(r) > _rank(cur):
            best[k] = r
    return best


def _rank(r: Release) -> tuple:
    return (r.seeders or 0, -(r.size or 0))


def rejection(r: Release, query: str, quality: str, exclude: tuple[str, ...], min_seeders: int,
              blocked: set[str]) -> str:
    """Why a release would not be picked ('' = acceptable)."""
    name = r.title.lower()
    if not matches_show(r.show_part, query):
        return "different show"
    if r.infohash and r.infohash in blocked:
        return "marked bad"
    if quality and quality not in name:
        return f"not {quality}"
    for term in exclude:
        if term and term in name:
            return f"contains {term!r}"
    if (r.seeders or 0) < min_seeders:
        return "too few seeders"
    return ""


def acceptable(releases: list[Release], query: str, quality: str, exclude: tuple[str, ...], min_seeders: int,
               blocked: set[str]) -> list[Release]:
    return [r for r in releases if not rejection(r, query, quality, exclude, min_seeders, blocked)]
