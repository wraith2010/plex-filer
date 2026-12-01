"""One summary email per run. Never lets a mail problem affect filing."""
from __future__ import annotations

import logging
import os
import smtplib
import socket
import textwrap
from dataclasses import dataclass, field
from email.message import EmailMessage

from .config import Config
from .identify import Identity

log = logging.getLogger("plex-filer")


SUBJECT_MAX = 110  # characters; keep the subject readable in an inbox list
WRAP = 76


@dataclass
class FiledItem:
    mode: str  # "tv" | "movie"
    title: str
    year: int | None
    season: int | None
    episode: int | None
    episode_end: int | None
    summary: str
    dest: str  # path relative to the library

    @property
    def episode_code(self) -> str:
        code = f"S{self.season or 0:02d}E{self.episode or 0:02d}"
        if self.episode_end:
            code += f"-E{self.episode_end:02d}"
        return code

    @property
    def display_title(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _wrap(text: str, indent: str) -> str:
    return textwrap.fill(text, WRAP, initial_indent=indent, subsequent_indent=indent)


@dataclass
class Notifier:
    cfg: Config
    filed: list[FiledItem] = field(default_factory=list)
    review: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ collection
    def add_filed(self, mode: str, ident: Identity, dest: str) -> None:
        self.filed.append(FiledItem(
            mode=mode, title=ident.title or dest, year=ident.year,
            season=ident.season, episode=ident.episode, episode_end=ident.episode_end,
            summary=ident.summary, dest=dest,
        ))

    def add_review(self, rel: str, reason: str) -> None:
        self.review.append(f"{rel}  ({reason})")

    def add_error(self, msg: str) -> None:
        self.errors.append(msg)

    # ---------------------------------------------------------------- compose
    @property
    def has_content(self) -> bool:
        return bool(self.filed or self.review or self.errors)

    @property
    def episodes(self) -> list[FiledItem]:
        return sorted((f for f in self.filed if f.mode == "tv"),
                      key=lambda f: (f.title.lower(), f.season or 0, f.episode or 0))

    @property
    def movies(self) -> list[FiledItem]:
        return sorted((f for f in self.filed if f.mode == "movie"), key=lambda f: f.title.lower())

    def _counts(self) -> str:
        eps, movies = len(self.episodes), len(self.movies)
        parts = []
        if eps:
            parts.append(_plural(eps, "episode"))
        if movies:
            parts.append(_plural(movies, "movie"))
        return " + ".join(parts)

    def _titles(self) -> list[str]:
        """Distinct shows then movies, in first-seen order, for the subject."""
        seen: dict[str, None] = {}
        for f in self.episodes:
            seen.setdefault(f.title)
        for f in self.movies:
            seen.setdefault(f.title)
        return list(seen)

    def subject(self) -> str:
        problems = []
        if self.errors:
            problems.append(_plural(len(self.errors), "error"))
        if self.review:
            problems.append(f"{len(self.review)} for review")

        if not self.filed:
            return "Plex: ATTENTION - " + ", ".join(problems)
        head = f"Plex: {self._counts()} filed"
        if problems:
            return f"{head} | ATTENTION: {', '.join(problems)}"

        # Nothing wrong: name what arrived, as many titles as fit.
        titles = self._titles()
        shown: list[str] = []
        for i, t in enumerate(titles):
            rest = len(titles) - i - 1
            more = f" +{rest} more" if rest else ""
            if len(f"{head} - {', '.join(shown + [t])}{more}") > SUBJECT_MAX and shown:
                return f"{head} - {', '.join(shown)} +{len(titles) - len(shown)} more"
            shown.append(t)
        return f"{head} - {', '.join(shown)}"

    def build(self) -> tuple[str, str]:
        parts: list[str] = []
        if self.filed:
            parts.append(f"New in Plex: {self._counts()}.")
        if self.errors:
            parts.append(f"ERRORS ({len(self.errors)})\n"
                         + "\n".join(f"  ! {e}" for e in self.errors))
        if self.review:
            parts.append(f"NEEDS REVIEW ({len(self.review)}, in {self.cfg.review_dir})\n"
                         + "\n".join(f"  ? {r}" for r in self.review))

        if eps := self.episodes:
            lines = [f"TV EPISODES ({len(eps)})"]
            show = None
            for f in eps:
                if f.title != show:
                    show = f.title
                    lines.append(f"\n  {f.display_title}")
                lines.append(f"    {f.episode_code}")
                if f.summary:
                    lines.append(_wrap(f.summary, " " * 6))
            parts.append("\n".join(lines))

        if movies := self.movies:
            lines = [f"MOVIES ({len(movies)})"]
            for f in movies:
                lines.append(f"\n  {f.display_title}")
                if f.summary:
                    lines.append(_wrap(f.summary, " " * 4))
            parts.append("\n".join(lines))

        parts.append(f"-- plex-filer on {socket.gethostname()}")
        return self.subject(), "\n\n".join(parts)

    # ------------------------------------------------------------------ send
    def send(self, force_subject: str | None = None, force_body: str | None = None) -> bool:
        """Returns True if a mail was sent. Swallows and logs all failures."""
        cfg = self.cfg
        if not cfg.notify_enabled:
            return False
        if force_subject is None and not self.has_content:
            return False  # quiet runs stay quiet

        subject, body = (force_subject, force_body) if force_subject else self.build()
        user = os.environ.get("SMTP_USER")
        password = os.environ.get("SMTP_PASSWORD")
        if not (user and password):
            log.warning("Email not configured (SMTP_USER / SMTP_PASSWORD not set); not sent")
            return False

        msg = EmailMessage()
        msg["Subject"] = subject
        msg["From"] = cfg.mail_from or user
        msg["To"] = cfg.mail_to or user
        msg.set_content(body)
        try:
            with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as s:
                s.starttls()
                s.login(user, password)
                s.send_message(msg)
        except (OSError, smtplib.SMTPException) as e:
            log.error("Could not send notification email: %s", e)
            return False
        log.info("Notification email sent: %s", subject)
        return True
