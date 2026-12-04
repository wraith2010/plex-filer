from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .history import History, HistoryLogHandler
from .identify import Identifier, Identity
from .ledger import Ledger
from .naming import LibraryIndex, movie_dest, norm, sanitize, tv_dest
from .notify import (LOW_CONFIDENCE, NO_ANSWER, NO_EPISODE, UNSAFE_DEST, WRONG_KIND,
                     Notifier, ReviewItem)

log = logging.getLogger("plex-filer")

_YEAR_IN_PATH = re.compile(r"(?<!\d)(?:19|20)\d{2}(?!\d)")


def path_confirms_movie(rel: str, ident: Identity) -> bool:
    """True when the release path itself spells out Claude's title and year.

    Claude's self-reported confidence runs low on movies even for paths like
    'Heat.1995.1080p.BluRay.mkv'. When the path already contains both the title
    and the exact year, a wrong identification is unlikely, so the low score is
    not worth a trip to review."""
    if ident.kind != "movie" or not ident.title or not ident.year:
        return False
    if ident.year not in {int(y) for y in _YEAR_IN_PATH.findall(rel)}:
        return False
    key = norm(ident.title)
    return len(key) >= 2 and key in norm(rel)


def copy_atomic(src: Path, dest: Path) -> None:
    """Copy via a hidden .partial file, verify the size, then rename into place."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.partial"  # dotfiles are ignored by Plex scans
    try:
        shutil.copyfile(src, tmp)
        if tmp.stat().st_size != src.stat().st_size:
            raise OSError("size mismatch after copy")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def suggest_dest(cfg: Config, ident: Identity | None, ext: str,
                 tv_index: LibraryIndex | None = None) -> Path | None:
    """Where a file belongs if ident is right (None if it can't say, or it would leave the library).

    tv_index: the TV library's folders, if already loaded."""
    if ident is None or not ident.title or not sanitize(ident.title):
        return None
    if ident.kind == "movie":
        library = cfg.movie_library
        dest = movie_dest(library, ident.title, ident.year, ext)
    elif ident.kind == "episode" and ident.season is not None and ident.episode is not None:
        library = cfg.tv_library
        if tv_index is None:
            tv_index = LibraryIndex.from_dir(library)
        folder = tv_index.resolve(ident.title, ident.year)
        dest = tv_dest(library, folder, ident.season, ident.episode, ident.episode_end,
                       ext, cfg.pad_season_folder)
    else:
        return None
    if library.resolve() not in dest.resolve().parents:
        return None
    return dest


@dataclass
class Candidate:
    path: Path
    rel: str
    size: int
    key: str


class Filer:
    def __init__(self, cfg: Config, dry_run: bool = False):
        self.cfg = cfg
        self.dry_run = dry_run
        self.ledger = Ledger(cfg.db_path)
        self.ident = Identifier(cfg.model, cfg.api_key_env)  # dry-run still calls Claude
        self.stats = {"filed": 0, "duplicate": 0, "junk": 0, "review": 0, "error": 0,
                      "source_deleted": 0}
        self.notifier = Notifier(cfg)
        self._drain = False  # set per mode in _process: delete sources once handled
        self._mode: str | None = None  # the mode being processed, for history events
        # Run history for the dashboard. A dry run writes nothing.
        self.history: History | None = None
        self._log_handler: HistoryLogHandler | None = None
        if not dry_run:
            self.history = History(cfg.db_path)
            self.history.begin_run(cfg.history_days)
            self._log_handler = HistoryLogHandler(self.history)
            logging.getLogger().addHandler(self._log_handler)

    def _event(self, rel: str | None, outcome: str, dest: Path | str | None = None,
               detail: str = "", ident: Identity | None = None) -> None:
        if self.history is None:
            return
        try:
            self.history.event(self._mode, rel, outcome, str(dest) if dest else None, detail, ident)
        except Exception as e:  # history is for diagnosis; it must never stop filing
            log.warning("could not record history event: %s", e)

    def _error(self, msg: str, count: int = 1, rel: str | None = None) -> None:
        log.error(msg)
        self.stats["error"] += count
        self.notifier.add_error(msg)
        self._event(rel, "error", detail=msg)

    # ------------------------------------------------------------------ scan
    def scan(self, mode: str, source: Path) -> list[Candidate]:
        if not source.is_dir():
            self._error(f"[{mode}] source missing or unmounted: {source}")
            return []
        cutoff = time.time() - self.cfg.age_minutes * 60
        min_bytes = self.cfg.min_video_mb * 1024 * 1024
        found: list[Candidate] = []
        for p in source.rglob("*"):
            if not p.is_file() or p.suffix.lower() not in self.cfg.video_extensions:
                continue
            st = p.stat()
            if st.st_mtime > cutoff:
                continue  # still downloading, or too fresh
            rel = p.relative_to(source).as_posix()
            key = Ledger.key(mode, rel, st.st_size, st.st_mtime)
            if self.ledger.seen(key):
                if self._drain:  # handled on an earlier run but still here: retry the delete
                    self._drain_handled(p, rel, key)
                continue
            if any(m in p.name.lower() for m in self.cfg.sample_markers) or st.st_size < min_bytes:
                log.info("Not an episode/movie, skipping: %s (%d MB)", rel, st.st_size >> 20)
                self._record(key, "junk")
                self._event(rel, "junk", detail=f"sample or under {self.cfg.min_video_mb} MB "
                                                  f"({st.st_size >> 20} MB)")
                self._delete_source(p, rel)
                continue
            found.append(Candidate(p, rel, st.st_size, key))
        return sorted(found, key=lambda c: c.rel)

    # ------------------------------------------------------------------- run
    def run(self) -> None:
        self._process("tv", self.cfg.tv_source, self.cfg.tv_library)
        self._process("movie", self.cfg.movie_source, self.cfg.movie_library)
        log.info("Summary: %s", self.stats)
        self._report_review_backlog()

    def _process(self, mode: str, source: Path, library: Path) -> None:
        self._drain = mode == "movie" and self.cfg.delete_movie_source
        self._mode = mode
        try:
            self._process_files(mode, source, library)
        finally:
            if self._drain and not self.dry_run:
                self._prune_source(source)
            self._drain = False
            self._mode = None

    def _process_files(self, mode: str, source: Path, library: Path) -> None:
        cands = self.scan(mode, source)
        if not cands:
            log.info("[%s] nothing new", mode)
            return
        if not library.is_dir():
            self._error(f"[{mode}] library missing or unmounted, {len(cands)} file(s) not processed: {library}")
            return
        log.info("[%s] %d new file(s)", mode, len(cands))

        index = LibraryIndex.from_dir(library) if mode == "tv" else LibraryIndex([])
        known = index.names
        n = self.cfg.batch_size
        for i in range(0, len(cands), n):
            batch = cands[i : i + n]
            try:
                results = self.ident.identify(mode, [c.rel for c in batch], known)
            except Exception as e:  # API down, rate limited, etc: retry next run
                self._error(f"[{mode}] Claude call failed, {len(batch)} file(s) will retry next run: {e}")
                for c in batch:
                    self._event(c.rel, "retry_later", detail=f"Claude call failed: {e}")
                continue
            for idx, cand in enumerate(batch):
                ident = results.get(idx)
                self._handle(mode, cand, ident, library, index)

    # ---------------------------------------------------------------- handle
    def _handle(self, mode: str, c: Candidate, ident: Identity | None,
                library: Path, index: LibraryIndex) -> None:
        if ident is None:
            return self._review(mode, c, ident, NO_ANSWER, "no answer from Claude")
        if ident.kind == "junk":
            log.info("Junk per Claude (%s): %s", ident.notes, c.rel)
            self._record(c.key, "junk")
            self._event(c.rel, "junk", detail=f"Claude: {ident.notes}", ident=ident)
            return self._delete_source(c.path, c.rel)
        if ident.confidence < self.cfg.min_confidence:
            if (mode == "movie" and ident.confidence >= self.cfg.movie_path_match_confidence
                    and path_confirms_movie(c.rel, ident)):
                log.info("Confidence %.2f below %.2f, but the path names %s (%s): filing %s",
                         ident.confidence, self.cfg.min_confidence, ident.title, ident.year, c.rel)
            else:
                return self._review(mode, c, ident, LOW_CONFIDENCE,
                                    f"low confidence {ident.confidence:.2f}", index)

        want = "episode" if mode == "tv" else "movie"
        if ident.kind != want or not ident.title:
            return self._review(mode, c, ident, WRONG_KIND,
                                f"identified as {ident.kind!r}, expected {want!r}", index)

        ext = c.path.suffix
        if mode == "tv":
            if ident.season is None or ident.episode is None:
                return self._review(mode, c, ident, NO_EPISODE, "missing season/episode")
            folder = index.resolve(ident.title, ident.year)
            dest = tv_dest(library, folder, ident.season, ident.episode, ident.episode_end,
                           ext, self.cfg.pad_season_folder)
            if folder not in index.names:
                index.names.append(folder)  # later items in this run join the same folder
        else:
            dest = movie_dest(library, ident.title, ident.year, ext)

        # Keep the destination inside the library no matter what Claude returned.
        if library.resolve() not in dest.resolve().parents:
            return self._review(mode, c, ident, UNSAFE_DEST, "destination escaped library")

        if dest.exists():
            log.info("Already in library (%s): %s", dest.name, c.rel)
            self._record(c.key, "duplicate", str(dest))
            self._event(c.rel, "duplicate", dest, "already in the library", ident)
            return self._delete_source(c.path, c.rel)

        log.info("%s%s -> %s  (%.2f, %s)", "[dry-run] " if self.dry_run else "",
                 c.rel, dest.relative_to(library), ident.confidence, ident.notes)
        if self.dry_run:
            return self._delete_source(c.path, c.rel)  # logs only
        try:
            self._copy_atomic(c.path, dest)
        except OSError as e:
            self._error(f"copy failed for {c.rel}: {e} (will retry next run)", rel=c.rel)
            return
        self._record(c.key, "filed", str(dest))
        self._event(c.rel, "filed", dest, f"confidence {ident.confidence:.2f}: {ident.notes}", ident)
        self.notifier.add_filed(mode, ident, str(dest.relative_to(library)))
        self._delete_source(c.path, c.rel)  # only reached once the copy is verified

    # --------------------------------------------------------------- helpers
    def _copy_atomic(self, src: Path, dest: Path) -> None:
        copy_atomic(src, dest)

    def _suggest(self, mode: str, ident: Identity | None, ext: str,
                 index: LibraryIndex | None) -> str:
        """Where the file would go if Claude's guess is right, for the review email."""
        dest = suggest_dest(self.cfg, ident, ext, index if mode == "tv" else None)
        return dest.as_posix() if dest else ""

    def _review(self, mode: str, c: Candidate, ident: Identity | None, code: str,
                reason: str, index: LibraryIndex | None = None) -> None:
        log.warning("Review (%s): %s", reason, c.rel)
        if self.dry_run:
            return self._delete_source(c.path, c.rel)  # logs only
        batch = self.cfg.review_dir / time.strftime("%Y-%m-%d")
        batch.mkdir(parents=True, exist_ok=True)
        dest = batch / c.path.name
        n = 2  # a different file of the same name is already queued: don't clobber it
        while dest.exists() and dest.stat().st_size != c.size:
            dest = batch / f"{c.path.stem} ({n}){c.path.suffix}"
            n += 1
        try:
            if not dest.exists():
                self._copy_atomic(c.path, dest)
            (batch / f"{dest.name}.json").write_text(json.dumps({
                "source": c.rel, "reason": reason, "mode": mode, "code": code,
                "claude": ident.__dict__ if ident else None,
            }, indent=2))
        except OSError as e:
            self._error(f"could not quarantine {c.rel}: {e} (will retry next run)", rel=c.rel)
            return
        self._record(c.key, "review", str(dest))
        self._event(c.rel, "review", dest, reason, ident)
        self.notifier.add_review(ReviewItem(
            mode=mode, source=c.rel, code=code, reason=reason, held=dest.as_posix(),
            ident=ident, suggested=self._suggest(mode, ident, c.path.suffix, index)))
        self._delete_source(c.path, c.rel)  # the review copy is now the only one

    # ------------------------------------------------------------- draining
    def _delete_source(self, path: Path, rel: str) -> None:
        """Delete a handled source file when this mode drains its source."""
        if not self._drain:
            return
        if self.dry_run:
            log.info("[dry-run] would delete source: %s", rel)
            return
        try:
            path.unlink()
        except FileNotFoundError:
            return
        except OSError as e:
            self._error(f"could not delete source {rel}: {e} (will retry next run)", rel=rel)
            return
        log.info("Deleted source: %s", rel)
        self._event(rel, "source_deleted")
        self.stats["source_deleted"] += 1

    def _drain_handled(self, path: Path, rel: str, key: str) -> None:
        """A file the ledger already handled is still in a drained source."""
        row = self.ledger.get(key)
        status, dest = row if row else (None, None)
        if status in ("filed", "duplicate", "review") and not (dest and Path(dest).exists()):
            # The copy we recorded is gone: the source may be the only copy left.
            self._error(f"{rel} was {status} to {dest} but that file is missing; "
                        f"source kept (touch it to re-queue)", rel=rel)
            return
        self._delete_source(path, rel)

    def _prune_source(self, source: Path) -> None:
        """Remove release folders (and stray files) left holding only clutter.

        Anything still fresh, any video, and any file type not in
        leftover_extensions (e.g. .rar parts) keeps its folder.
        """
        if not source.is_dir():
            return
        cutoff = time.time() - self.cfg.age_minutes * 60

        def clutter(f: Path) -> bool:
            try:
                return (f.suffix.lower() in self.cfg.leftover_extensions
                        and f.lstat().st_mtime <= cutoff)
            except OSError:
                return False

        for dirpath, dirnames, filenames in os.walk(source, topdown=False):
            d = Path(dirpath)
            files = [d / f for f in filenames]
            if d == source:  # never remove the source itself, only stray clutter in it
                for f in filter(clutter, files):
                    try:
                        f.unlink()
                        log.info("Deleted leftover: %s", f.name)
                    except OSError as e:
                        self._error(f"could not delete leftover {f.name}: {e}")
                continue
            rel = d.relative_to(source).as_posix()
            if any((d / s).exists() or (d / s).is_symlink() for s in dirnames):
                continue  # a subfolder survived (bottom-up walk)
            if not all(clutter(f) for f in files):
                log.debug("Keeping source folder: %s", rel)
                continue
            try:
                for f in files:
                    f.unlink()
                d.rmdir()
            except OSError as e:
                self._error(f"could not remove source folder {rel}: {e}")
                continue
            log.info("Removed emptied source folder: %s", rel)

    def _record(self, key: str, status: str, dest: str | None = None) -> None:
        if not self.dry_run:
            self.ledger.record(key, status, dest)
        self.stats[status] += 1

    def _report_review_backlog(self) -> None:
        d = self.cfg.review_dir
        if d.is_dir():
            n = sum(1 for p in d.rglob("*") if p.is_file() and p.suffix != ".json")
            if n:
                log.warning("%d file(s) awaiting review in %s", n, d)

    def close(self) -> None:
        self.ledger.close()
        if self.history is not None:
            logging.getLogger().removeHandler(self._log_handler)
            try:
                self.history.end_run(self.stats, self.notifier.errors)
            except Exception as e:
                log.warning("could not record run history: %s", e)
            self.history.close()
            self.history = None


def acquire_lock(path: Path):
    """Single-instance guard. flock is released by the kernel if we crash."""
    import fcntl  # POSIX only; imported here so the module still loads for tests

    path.parent.mkdir(parents=True, exist_ok=True)
    f = open(path, "w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return None
    return f
