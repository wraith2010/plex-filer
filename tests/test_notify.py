"""Summary email: subject line counts and per-item content summaries."""
from plex_filer.config import Config
from plex_filer.identify import Identity
from plex_filer.notify import SUBJECT_MAX, Notifier


def ident(title, year=None, season=None, episode=None, episode_end=None, summary="", kind="episode"):
    return Identity(id=0, kind=kind, title=title, year=year, season=season, episode=episode,
                    episode_end=episode_end, confidence=1.0, notes="", summary=summary)


def notifier():
    return Notifier(Config())


def test_subject_counts_episodes_and_movies_and_names_titles():
    n = notifier()
    n.add_filed("tv", ident("The Boys", 2019, 4, 1), "x")
    n.add_filed("tv", ident("The Boys", 2019, 4, 2), "x")
    n.add_filed("tv", ident("Severance", 2022, 2, 3), "x")
    n.add_filed("movie", ident("Dune Part Two", 2024, kind="movie"), "x")
    subject, _ = n.build()
    assert subject == "Plex: 3 episodes + 1 movie filed - Severance, The Boys, Dune Part Two"


def test_subject_singular_and_movie_only():
    n = notifier()
    n.add_filed("movie", ident("Heat", 1995, kind="movie"), "x")
    assert n.build()[0] == "Plex: 1 movie filed - Heat"


def test_subject_truncates_long_title_lists():
    n = notifier()
    for i in range(30):
        n.add_filed("tv", ident(f"Some Fairly Long Show Name {i:02d}", None, 1, 1), "x")
    subject = n.build()[0]
    assert subject.startswith("Plex: 30 episodes filed - Some Fairly Long Show Name 00")
    assert subject.endswith(" more")
    assert len(subject) <= SUBJECT_MAX


def test_subject_flags_problems():
    n = notifier()
    n.add_filed("tv", ident("The Boys", 2019, 4, 1), "x")
    n.add_error("boom")
    n.add_review("a.mkv", "low confidence 0.50")
    assert n.build()[0] == "Plex: 1 episode filed | ATTENTION: 1 error, 1 for review"

    only = notifier()
    only.add_review("a.mkv", "low confidence 0.50")
    assert only.build()[0] == "Plex: ATTENTION - 1 for review"


def test_body_groups_episodes_by_show_with_summaries():
    n = notifier()
    n.add_filed("tv", ident("The Boys", 2019, 4, 2, summary="Second one."), "x")
    n.add_filed("tv", ident("The Boys", 2019, 4, 1, 2, summary="Double opener."), "x")
    n.add_filed("movie", ident("Heat", 1995, summary="Cops and robbers in LA.", kind="movie"), "x")
    _, body = n.build()
    assert "New in Plex: 2 episodes + 1 movie." in body
    assert body.count("The Boys (2019)") == 1
    assert body.index("S04E01-E02") < body.index("S04E02")
    assert "      Double opener." in body
    assert "MOVIES (1)" in body and "Heat (1995)" in body and "Cops and robbers in LA." in body


def test_summary_parsed_from_claude_output():
    raw = {"id": 0, "kind": "movie", "title": "Heat", "confidence": 0.9, "notes": "n",
           "summary": "  A heist thriller.  "}
    assert Identity.from_raw(raw).summary == "A heist thriller."
    del raw["summary"]
    assert Identity.from_raw(raw).summary == ""
