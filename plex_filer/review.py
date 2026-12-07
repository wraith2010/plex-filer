"""The review queue: what is held in review_dir, and the fixes the dashboard can apply.

Every fix takes the filer's lock, so it never races a filing run (or a deploy).
Retried files get an mtime just past age_minutes, so the next run picks them up.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .filer import acquire_lock, copy_atomic, suggest_dest
from .history import History
from .identify import Identity
from .ledger import Ledger
from .naming import LibraryIndex, sanitize
from .notify import (LOW_CONFIDENCE, NO_ANSWER, NO_EPISODE, UNSAFE_DEST, WRONG_KIND,
                     Notifier, ReviewItem)

log = logging.getLogger("plex-filer")


class ActionError(Exception):
    """A fix that could not be applied; the message is shown to the user."""


@dataclass
class Held:
    id: str  # path relative to review_dir: the handle the dashboard uses
    path: Path
    item: ReviewItem
    problem: str
    commands: list[tuple[str, str]]  # the email's shell equivalents
    suggested: Path | None
    size: int
    mtime: float
    has_sidecar: bool
    mode_known: bool  # False: an old item whose source dir had to be guessed


def _code_from_reason(reason: str) -> str:
    """Reason code for sidecars written before the code was stored."""
    if reason.startswith("no answer"):
        return NO_ANSWER
    if reason.startswith("low confidence"):
        return LOW_CONFIDENCE
    if reason.startswith("identified as"):
        return WRONG_KIND
    if reason.startswith("missing season"):
        return NO_EPISODE
    return UNSAFE_DEST


def _ident(raw: dict | None) -> Identity | None:
    if not raw:
        return None
    try:
        return Identity.from_raw({"id": 0, **raw})
    except (KeyError, ValueError, TypeError):
        return None


def _int(v: str | int | None, name: str, lo: int = 0, hi: int = 9999) -> int | None:
    if v is None or str(v).strip() == "":
        return None
    try:
        n = int(str(v).strip())
    except ValueError:
        raise ActionError(f"{name} must be a number") from None
    if not lo <= n <= hi:
        raise ActionError(f"{name} must be between {lo} and {hi}")
    return n


def _inside(path: Path, root: Path) -> bool:
    return root.resolve() in path.resolve().parents


@contextmanager
def filer_lock(cfg: Config) -> Iterator[None]:
    """Hold the filer's lock for a dashboard action; ActionError if a run (or deploy) has it."""
    try:
        import fcntl  # noqa: F401  POSIX only; elsewhere (development) run unlocked
    except ImportError:
        yield
        return
    lock = acquire_lock(cfg.lock_path)
    if lock is None:
        raise ActionError("The filer is running right now (or a deploy is). Try again in a minute.")
    try:
        yield
    finally:
        lock.close()


def _move(src: Path, dest: Path) -> None:
    """Rename when on the same filesystem, else copy (verified) and delete."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.rename(src, dest)
    except OSError as e:
        if e.errno != errno.EXDEV:
            raise
        copy_atomic(src, dest)
        src.unlink()


class ReviewQueue:
    def __init__(self, cfg: Config, ledger: Ledger, history: History | None = None):
        self.cfg = cfg
        self.ledger = ledger
        self.history = history
        self._notifier = Notifier(cfg)  # for its problem text and shell commands
        self._tv_index: LibraryIndex | None = None

    # ------------------------------------------------------------------ read
    @property
    def tv_index(self) -> LibraryIndex:
        if self._tv_index is None:
            self._tv_index = LibraryIndex.from_dir(self.cfg.tv_library)
        return self._tv_index

    def items(self) -> list[Held]:
        root = self.cfg.review_dir
        if not root.is_dir():
            return []
        out = []
        for p in sorted(root.rglob("*")):
            if p.is_file() and p.suffix != ".json" and not p.name.startswith("."):
                out.append(self._load(p))
        return out

    def get(self, item_id: str) -> Held:
        root = self.cfg.review_dir
        p = root / item_id
        if (not item_id or not _inside(p, root) or not p.is_file()
                or p.suffix == ".json" or p.name.startswith(".")):
            raise ActionError("That file is no longer in the review folder (already fixed?)")
        return self._load(p)

    def _load(self, p: Path) -> Held:
        sidecar = p.with_name(p.name + ".json")
        meta: dict = {}
        if sidecar.is_file():
            try:
                meta = json.loads(sidecar.read_text())
            except (OSError, ValueError):
                meta = {}
        ident = _ident(meta.get("claude"))
        mode = meta.get("mode") or self.ledger.kind_of_dest(str(p))
        mode_known = mode in ("tv", "movie")
        if not mode_known:
            mode = "tv" if ident and ident.kind == "episode" else "movie"
        reason = meta.get("reason") or "no details (no .json next to the file)"
        code = meta.get("code") or _code_from_reason(reason)
        suggested = suggest_dest(self.cfg, ident, p.suffix, self.tv_index)
        item = ReviewItem(mode=mode, source=meta.get("source") or p.name, code=code, reason=reason,
                          held=p.as_posix(), ident=ident,
                          suggested=suggested.as_posix() if suggested else "")
        problem, commands = self._notifier.review_fixes(item)
        st = p.stat()
        return Held(id=p.relative_to(self.cfg.review_dir).as_posix(), path=p, item=item,
                    problem=problem, commands=commands, suggested=suggested,
                    size=st.st_size, mtime=st.st_mtime, has_sidecar=sidecar.is_file(),
                    mode_known=mode_known)

    # --------------------------------------------------------------- helpers
    def _locked(self):
        return filer_lock(self.cfg)

    def _done(self, h: Held, outcome: str, dest: Path | None, detail: str) -> None:
        h.path.with_name(h.path.name + ".json").unlink(missing_ok=True)
        try:
            h.path.parent.rmdir()  # the dated batch folder, once empty
        except OSError:
            pass
        if self.history is not None:
            self.history.event(h.item.mode, h.item.source, outcome,
                               str(dest) if dest else None, detail, h.item.ident)
        log.info("Review fix (%s): %s -> %s", outcome, h.id, dest or "-")

    def _backdate(self, path: Path) -> None:
        """Make the next run treat the file as finished downloading, and as new to the ledger."""
        t = time.time() - (self.cfg.age_minutes + 1) * 60
        os.utime(path, (t, t))

    def _ident_from_form(self, kind: str, title: str, year, season, episode, episode_end) -> Identity:
        if kind not in ("movie", "episode"):
            raise ActionError("Pick movie or episode")
        title = (title or "").strip()
        if not sanitize(title):
            raise ActionError("Enter a title")
        ident = Identity(id=0, kind=kind, title=title, year=_int(year, "Year", 1880, 2100),
                         season=None, episode=None, episode_end=None, confidence=1.0,
                         notes="named by hand on the dashboard")
        if kind == "episode":
            ident.season = _int(season, "Season", 0, 999)
            ident.episode = _int(episode, "Episode", 0, 9999)
            ident.episode_end = _int(episode_end, "Last episode", 0, 9999)
            if ident.season is None or ident.episode is None:
                raise ActionError("An episode needs a season and an episode number")
            if ident.episode_end is not None and ident.episode_end <= ident.episode:
                ident.episode_end = None
        return ident

    # --------------------------------------------------------------- actions
    def preview(self, item_id: str, kind: str, title: str, year=None, season=None,
                episode=None, episode_end=None) -> Path:
        """Where file_as would put the file."""
        h = self.get(item_id)
        ident = self._ident_from_form(kind, title, year, season, episode, episode_end)
        dest = suggest_dest(self.cfg, ident, h.path.suffix, self.tv_index)
        if dest is None:
            raise ActionError("That name would not land inside the library")
        return dest

    def file_suggested(self, item_id: str) -> str:
        h = self.get(item_id)
        if h.suggested is None:
            raise ActionError("Claude made no usable guess for this file; use 'File as' instead")
        return self._file_to(h, h.suggested, "web:filed", "filed at Claude's suggestion")

    def file_as(self, item_id: str, kind: str, title: str, year=None, season=None,
                episode=None, episode_end=None) -> str:
        dest = self.preview(item_id, kind, title, year, season, episode, episode_end)
        return self._file_to(self.get(item_id), dest, "web:filed", "filed under a name typed by hand")

    def _file_to(self, h: Held, dest: Path, outcome: str, detail: str) -> str:
        if not (_inside(dest, self.cfg.tv_library) or _inside(dest, self.cfg.movie_library)):
            raise ActionError("Destination is outside the libraries")
        with self._locked():
            if dest.exists():
                raise ActionError(f"{dest} already exists. If that copy is good, delete this one.")
            try:
                _move(h.path, dest)
            except OSError as e:
                raise ActionError(f"Could not move the file: {e}") from e
            self.ledger.redirect(str(h.path), "filed", str(dest))
            self._done(h, outcome, dest, detail)
        return f"Filed {h.path.name} as {dest}"

    def retry(self, item_id: str, as_movie: bool = False, new_name: str = "") -> str:
        """Send the file through the filer again on its next run.

        TV with its seeding original still in place: re-queue the original and drop the held copy.
        Otherwise the held copy goes back into a source dir (movies; or as_movie: the movie source),
        optionally renamed to new_name ("Title (Year)")."""
        h = self.get(item_id)
        mode = "movie" if as_movie else h.item.mode
        with self._locked():
            if mode == "tv":
                orig = self.cfg.tv_source / h.item.source
                if _inside(orig, self.cfg.tv_source) and orig.is_file():
                    try:
                        self._backdate(orig)
                        h.path.unlink()
                    except OSError as e:
                        raise ActionError(f"Could not re-queue the original: {e}") from e
                    self.ledger.redirect(str(h.path), "retried", None)
                    self._done(h, "web:retry", orig, "original re-queued, held copy deleted")
                    return f"Re-queued {h.item.source}; it will be retried on the next run"
            source = self.cfg.movie_source if mode == "movie" else self.cfg.tv_source
            name = h.path.name
            if new_name.strip():
                stem = sanitize(new_name)
                if not stem:
                    raise ActionError("That name has no usable characters")
                name = stem + h.path.suffix.lower()
            dest = source / name
            if not _inside(dest, source):
                raise ActionError("Bad name")
            if dest.exists():
                raise ActionError(f"{dest} already exists in the source folder")
            try:
                _move(h.path, dest)
                self._backdate(dest)
            except OSError as e:
                raise ActionError(f"Could not move the file back: {e}") from e
            self.ledger.redirect(str(h.path), "retried", None)
            self._done(h, "web:retry", dest, f"moved back to the {mode} source for the next run")
        return f"Moved to {dest}; it will be retried on the next run"

    def delete(self, item_id: str) -> str:
        h = self.get(item_id)
        with self._locked():
            try:
                h.path.unlink()
            except OSError as e:
                raise ActionError(f"Could not delete: {e}") from e
            # 'junk' lets a drained source copy, if one is somehow left, be cleaned up too
            self.ledger.redirect(str(h.path), "junk", None)
            self._done(h, "web:deleted", None, "deleted from the review folder")
        return f"Deleted {h.path.name}"
