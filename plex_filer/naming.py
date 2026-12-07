"""Deterministic path building and library-folder matching. No Claude here."""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

_ILLEGAL = re.compile(r'[<>"/\\|?*\x00-\x1f]')
_YEAR_SUFFIX = re.compile(r"\s*\((\d{4})\)\s*$")


def sanitize(name: str) -> str:
    """Make a string safe as a single path component on Linux/SMB/NTFS shares."""
    name = name.replace(":", " -")
    name = _ILLEGAL.sub("", name)
    name = re.sub(r"\s+", " ", name).strip()
    return name.rstrip(". ")  # trailing dots/spaces break SMB


def with_year(title: str, year: int | None) -> str:
    title = sanitize(title)
    if year and not _YEAR_SUFFIX.search(title):
        return f"{title} ({year})"
    return title


def norm(title: str) -> str:
    """Comparison key: lowercase alphanumerics only, trailing '(year)' removed."""
    t = _YEAR_SUFFIX.sub("", title)
    t = t.lower().replace("&", "and")
    t = re.sub(r"^the\s+", "", t)
    return re.sub(r"[^a-z0-9]", "", t)


@dataclass
class LibraryIndex:
    """Existing folder names in a library, so new files join them instead of
    spawning near-duplicate folders ('Invincible' vs 'Invincible (2021)')."""

    names: list[str]

    @classmethod
    def from_dir(cls, root: Path) -> "LibraryIndex":
        if not root.is_dir():
            return cls([])
        return cls(sorted(p.name for p in root.iterdir() if p.is_dir()))

    def resolve(self, title: str, year: int | None) -> str:
        """Return the folder name to use for (title, year)."""
        key = norm(title)
        matches = [n for n in self.names if norm(n) == key]
        if matches:
            if year:
                for n in matches:  # same-title remakes: prefer the matching year
                    m = _YEAR_SUFFIX.search(n)
                    if m and int(m.group(1)) == year:
                        return n
                # no year match: only reuse a yearless folder, else a new remake folder
                plain = [n for n in matches if not _YEAR_SUFFIX.search(n)]
                if plain:
                    return plain[0]
                return with_year(title, year)
            return matches[0]
        return with_year(title, year)


def episode_tag(season: int, episode: int, episode_end: int | None) -> str:
    tag = f"S{season:02d}E{episode:02d}"
    if episode_end and episode_end > episode:
        tag += f"-E{episode_end:02d}"
    return tag


def tv_dest(library: Path, folder: str, season: int, episode: int,
            episode_end: int | None, ext: str, pad_season: bool) -> Path:
    season_dir = f"Season {season:02d}" if pad_season else f"Season {season}"
    fname = f"{folder} - {episode_tag(season, episode, episode_end)}{ext.lower()}"
    return library / folder / season_dir / fname


_EP_IN_NAME = re.compile(r"S(\d{1,3})E(\d{1,4})(?:-?E(\d{1,4}))?", re.IGNORECASE)


def parse_episode_tag(name: str) -> tuple[int, int, int | None] | None:
    """(season, episode, episode_end) from the first SxxEyy in a name, or None."""
    m = _EP_IN_NAME.search(name)
    if not m:
        return None
    end = int(m.group(3)) if m.group(3) else None
    return int(m.group(1)), int(m.group(2)), end if end and end > int(m.group(2)) else None


def episodes_on_disk(show_dir: Path, video_extensions: tuple[str, ...]) -> dict[tuple[int, int], list[Path]]:
    """{(season, episode): [files]} for the videos under a show's library folder.
    A double episode (S01E01-E02) counts for each episode it covers."""
    out: dict[tuple[int, int], list[Path]] = {}
    if not show_dir.is_dir():
        return out
    for p in show_dir.rglob("*"):
        if p.name.startswith(".") or p.suffix.lower() not in video_extensions or not p.is_file():
            continue
        tag = parse_episode_tag(p.name)
        if not tag:
            continue
        s, e, end = tag
        for n in range(e, (end or e) + 1):
            out.setdefault((s, n), []).append(p)
    return out


def movie_dest(library: Path, title: str, year: int | None, ext: str) -> Path:
    """Movies are flat in the library: 'Title (Year).ext', no subfolder."""
    return library / f"{with_year(title, year)}{ext.lower()}"
