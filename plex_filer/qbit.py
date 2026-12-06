"""Just enough of the qBittorrent Web API to remove a bad torrent and its files."""
from __future__ import annotations

import http.cookiejar
import os
import urllib.error
import urllib.parse
import urllib.request

from .config import Config


class QBitError(Exception):
    pass


class QBit:
    def __init__(self, url: str, user: str, password: str, timeout: float = 15):
        self.url = url.rstrip("/")
        self.user, self.password = user, password
        self.timeout = timeout
        self.opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self._logged_in = False

    @classmethod
    def from_config(cls, cfg: Config) -> QBit | None:
        if not cfg.qbit_url:
            return None
        return cls(cfg.qbit_url, os.environ.get("QBIT_USER", ""), os.environ.get("QBIT_PASSWORD", ""))

    def _post(self, path: str, form: dict) -> str:
        req = urllib.request.Request(
            self.url + path, data=urllib.parse.urlencode(form).encode(),
            headers={"Referer": self.url, "Origin": self.url, "User-Agent": "plex-filer"})  # qBittorrent's CSRF check
        try:
            with self.opener.open(req, timeout=self.timeout) as r:
                return r.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            raise QBitError(f"qBittorrent answered {e.code} to {path}") from e
        except OSError as e:
            raise QBitError(f"qBittorrent unreachable at {self.url}: {e}") from e

    def login(self) -> None:
        if self._logged_in:
            return
        if self._post("/api/v2/auth/login", {"username": self.user, "password": self.password}).strip() != "Ok.":
            raise QBitError("qBittorrent refused the login (check QBIT_USER / QBIT_PASSWORD)")
        self._logged_in = True

    def delete(self, infohash: str, delete_files: bool = True) -> None:
        """Remove a torrent (and its downloaded files). Removing one that isn't there is not an error."""
        self.login()
        self._post("/api/v2/torrents/delete",
                   {"hashes": infohash.lower(), "deleteFiles": "true" if delete_files else "false"})
