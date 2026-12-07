"""One summary email per run. Never lets a mail problem affect filing."""
from __future__ import annotations

import logging
import os
import posixpath
import shlex
import smtplib
import socket
import textwrap
from dataclasses import dataclass, field
from email.message import EmailMessage

from .config import Config
from .identify import Identity
from .naming import episode_tag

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


# Why a file went to review. The filer passes one of these; the email turns it
# into a concrete "what to do" for that file.
NO_ANSWER = "no_answer"
LOW_CONFIDENCE = "low_confidence"
WRONG_KIND = "wrong_kind"
NO_EPISODE = "no_episode"
UNSAFE_DEST = "unsafe_dest"


@dataclass
class ReviewItem:
    mode: str  # "tv" | "movie": which source the file came from
    source: str  # path relative to that source dir
    code: str  # one of the reason codes above
    reason: str  # short human text, e.g. "low confidence 0.55"
    held: str = ""  # where the copy now sits in the review dir
    ident: Identity | None = None
    suggested: str = ""  # library path if Claude's guess is right ("" = none)


def _q(path: str) -> str:
    return shlex.quote(path)


def _plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def _wrap(text: str, indent: str) -> str:
    return textwrap.fill(text, WRAP, initial_indent=indent, subsequent_indent=indent)


@dataclass
class Notifier:
    cfg: Config
    filed: list[FiledItem] = field(default_factory=list)
    review: list[ReviewItem] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    # ------------------------------------------------------------ collection
    def add_filed(self, mode: str, ident: Identity, dest: str) -> None:
        self.filed.append(FiledItem(
            mode=mode, title=ident.title or dest, year=ident.year,
            season=ident.season, episode=ident.episode, episode_end=ident.episode_end,
            summary=ident.summary, dest=dest,
        ))

    def add_review(self, item: ReviewItem) -> None:
        self.review.append(item)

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

    # ----------------------------------------------------------------- review
    @staticmethod
    def _guess(ident: Identity | None) -> str:
        if ident is None:
            return "no result"
        if ident.kind in ("episode", "movie") and ident.title:
            name = f"{ident.title} ({ident.year})" if ident.year else ident.title
            if ident.kind == "episode" and ident.season is not None and ident.episode is not None:
                name += " " + episode_tag(ident.season, ident.episode, ident.episode_end)
            guess = f'{ident.kind} "{name}"'
        else:
            guess = ident.kind
        return f"{guess}, confidence {ident.confidence:.2f}"

    def _hand_file(self, r: ReviewItem, kind: str) -> str:
        """Command to move the held copy into the library under a name the user fills in."""
        ext = posixpath.splitext(r.held)[1].lower()
        if kind == "episode":
            lib = self.cfg.tv_library.as_posix()
            d = posixpath.join(lib, "Show (Year)", "Season N")
            return f"mkdir -p {_q(d)} && mv {_q(r.held)} {_q(d + f'/Show (Year) - S01E02{ext}')}"
        lib = self.cfg.movie_library.as_posix()
        return f"mv {_q(r.held)} {_q(posixpath.join(lib, f'Title (Year){ext}'))}"

    def _retry(self, r: ReviewItem, rename: bool) -> tuple[str, str]:
        """(label, command) to send the file through the filer again."""
        age = self.cfg.age_minutes
        if r.mode == "tv":  # TV source is the seeding dir: the original is still there
            orig = posixpath.join(self.cfg.tv_source.as_posix(), r.source)
            return (f"Retry (picked up after {age} min; the held copy is then not needed):",
                    f"touch {_q(orig)} && rm {_q(r.held)}")
        src = self.cfg.movie_source.as_posix()
        if rename:
            ext = posixpath.splitext(r.held)[1].lower()
            dest = posixpath.join(src, f"Correct Title (Year){ext}")
            label = f"Rename it with the right title and year and retry (picked up after {age} min):"
        else:
            dest = posixpath.join(src, posixpath.basename(r.held))
            label = f"Retry (picked up after {age} min):"
        return label, f"mv {_q(r.held)} {_q(dest)} && touch {_q(dest)}"

    def review_fixes(self, r: ReviewItem) -> tuple[str, list[tuple[str, str]]]:
        """(problem explanation, [(option label, shell command)])."""
        ident = r.ident
        fixes: list[tuple[str, str]] = []
        wanted = "episode" if r.mode == "tv" else "movie"

        def file_suggested(label: str) -> None:
            if r.suggested:
                d = posixpath.dirname(r.suggested)
                cmd = f"mv {_q(r.held)} {_q(r.suggested)}"
                if r.mode == "tv" or (ident and ident.kind == "episode"):
                    cmd = f"mkdir -p {_q(d)} && {cmd}"
                fixes.append((label, cmd))

        if r.code == NO_ANSWER:
            problem = ("Claude returned no result for this file. This is usually a "
                       "temporary glitch; retrying normally fixes it.")
            fixes.append(self._retry(r, rename=False))
        elif r.code == LOW_CONFIDENCE:
            problem = (f"Claude made a guess but was only {ident.confidence:.2f} sure; "
                       f"files need {self.cfg.min_confidence:.2f} to be filed automatically. "
                       "Check whether the guess is right.")
            file_suggested("Guess is right - file it:")
            if r.mode == "movie":
                fixes.append(self._retry(r, rename=True))
            else:
                fixes.append(("Guess is wrong - file it by hand (fill in the real name):",
                              self._hand_file(r, "episode")))
        elif r.code == WRONG_KIND and ident and ident.kind == "movie" and r.mode == "tv":
            problem = "Claude thinks this is a movie, but it was in the TV download folder."
            file_suggested("It is a movie - file it:")
            dest = posixpath.join(self.cfg.movie_source.as_posix(), posixpath.basename(r.held))
            fixes.append(("Or let the movie filer handle it:",
                          f"mv {_q(r.held)} {_q(dest)} && touch {_q(dest)}"))
        elif r.code == WRONG_KIND and ident and ident.kind == "episode" and r.mode == "movie":
            problem = "Claude thinks this is a TV episode, but it was in the movie download folder."
            file_suggested("It is an episode - file it:")
            if not r.suggested:
                fixes.append(("File it by hand (fill in the real name):",
                              self._hand_file(r, "episode")))
        elif r.code == WRONG_KIND:
            problem = (f"Claude could not tell what this {wanted} is from its name "
                       f"(answer: {ident.kind if ident else 'none'}).")
            if r.mode == "movie":
                fixes.append(self._retry(r, rename=True))
            fixes.append(("File it by hand (fill in the real name):", self._hand_file(r, wanted)))
        elif r.code == NO_EPISODE:
            problem = ("Claude recognised the show but found no season/episode number "
                       "(date-based shows also land here).")
            fixes.append(("File it by hand (fill in the real name and episode):",
                          self._hand_file(r, "episode")))
        else:  # UNSAFE_DEST or anything new
            problem = (f"{r.reason}: Claude's answer would have produced an unsafe "
                       "library path, so nothing was filed.")
            fixes.append(("File it by hand (fill in the real name):", self._hand_file(r, wanted)))

        fixes.append(("Not wanted - delete it:", f"rm {_q(r.held)}"))
        return problem, fixes

    def _review_entry(self, r: ReviewItem) -> str:
        problem, fixes = self.review_fixes(r)
        pad = " " * 15
        from_dir = self.cfg.tv_source if r.mode == "tv" else self.cfg.movie_source
        lines = [f"  ? {r.source}",
                 f"      From:    {from_dir.as_posix()}",
                 _wrap(problem, pad).replace(pad, "      Problem: ", 1)]
        lines.append(f"      Claude:  {self._guess(r.ident)}")
        if r.ident and r.ident.notes:
            lines.append(_wrap(f'"{r.ident.notes}"', pad))
        lines.append(f"      Now at:  {r.held}")
        lines.append("      Fix (pick one):")
        for label, cmd in fixes:
            lines.append(f"        - {label}")
            lines.append(f"            {cmd}")
        return "\n".join(lines)

    # ------------------------------------------------------------------ body
    def build(self) -> tuple[str, str]:
        parts: list[str] = []
        if self.filed:
            parts.append(f"New in Plex: {self._counts()}.")
        if self.errors:
            parts.append(f"ERRORS ({len(self.errors)})\n"
                         + "\n".join(f"  ! {e}" for e in self.errors))
        if self.review:
            parts.append(f"NEEDS REVIEW ({len(self.review)})\n"
                         "Each file below was copied to the review folder instead of the\n"
                         "library. Do one of the fixes listed under it.\n\n"
                         + "\n\n".join(self._review_entry(r) for r in self.review))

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
        return smtp_send(cfg, cfg.mail_to, subject, body)


def smtp_configured() -> bool:
    return bool(os.environ.get("SMTP_USER") and os.environ.get("SMTP_PASSWORD"))


def smtp_send(cfg: Config, to: str, subject: str, body: str) -> bool:
    """Send one plain-text mail ("" to = SMTP_USER). Returns True if sent; logs, never raises."""
    user = os.environ.get("SMTP_USER")
    password = os.environ.get("SMTP_PASSWORD")
    if not (user and password):
        log.warning("Email not configured (SMTP_USER / SMTP_PASSWORD not set); not sent")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = cfg.mail_from or user
    msg["To"] = to or user
    msg.set_content(body)
    try:
        with smtplib.SMTP(cfg.smtp_host, cfg.smtp_port, timeout=15) as s:
            s.starttls()
            s.login(user, password)
            s.send_message(msg)
    except (OSError, smtplib.SMTPException) as e:
        log.error("Could not send email to %s: %s", msg["To"], e)
        return False
    log.info("Email sent to %s: %s", msg["To"], subject)
    return True
