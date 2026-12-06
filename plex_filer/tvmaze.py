"""Episode lists from TVmaze (api.tvmaze.com: free, no key). Used by backfill."""
from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

API = "https://api.tvmaze.com"


class TVmazeError(Exception):
    pass


@dataclass
class TVShow:
    id: int
    name: str
    premiered: str | None
    url: str | None


@dataclass
class TVEpisode:
    season: int
    episode: int
    airdate: str | None  # YYYY-MM-DD
    title: str | None


class TVmaze:
    def __init__(self, base: str = API, timeout: float = 20):
        self.base = base
        self.timeout = timeout

    def _get(self, path: str):
        req = urllib.request.Request(self.base + path, headers={"User-Agent": "plex-filer"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            raise TVmazeError(f"TVmaze answered {e.code}") from e
        except (OSError, ValueError) as e:
            raise TVmazeError(f"TVmaze unreachable: {e}") from e

    @staticmethod
    def _show(d: dict) -> TVShow:
        return TVShow(id=int(d["id"]), name=d.get("name") or "", premiered=d.get("premiered"), url=d.get("url"))

    def find(self, name: str) -> TVShow | None:
        """TVmaze's best match for a show name, or None."""
        d = self._get("/singlesearch/shows?" + urllib.parse.urlencode({"q": name}))
        return self._show(d) if d else None

    def show(self, show_id: int) -> TVShow | None:
        d = self._get(f"/shows/{int(show_id)}")
        return self._show(d) if d else None

    def episodes(self, show_id: int) -> list[TVEpisode]:
        """Regular episodes (no specials), in order."""
        data = self._get(f"/shows/{int(show_id)}/episodes") or []
        out = []
        for d in data:
            if d.get("number") is None or not d.get("season"):
                continue
            out.append(TVEpisode(int(d["season"]), int(d["number"]), d.get("airdate") or None, d.get("name")))
        return out
