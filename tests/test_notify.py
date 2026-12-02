"""Summary email: subject line counts and per-item content summaries."""
from plex_filer.config import Config
from plex_filer.identify import Identity
from plex_filer.notify import (LOW_CONFIDENCE, NO_ANSWER, SUBJECT_MAX, WRONG_KIND, Notifier,
                               ReviewItem)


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
    n.add_review(ReviewItem("tv", "a.mkv", NO_ANSWER, "no answer"))
    assert n.build()[0] == "Plex: 1 episode filed | ATTENTION: 1 error, 1 for review"

    only = notifier()
    only.add_review(ReviewItem("tv", "a.mkv", NO_ANSWER, "no answer"))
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


HELD = "/data/stage/review/2026-12-01/Some.Film.1080p.mkv"


def test_review_low_confidence_movie_explains_guess_and_fixes():
    n = notifier()
    guess = Identity(id=0, kind="movie", title="Some Film", year=2019, season=None, episode=None,
                     episode_end=None, confidence=0.55, notes="Two films share this title.")
    n.add_review(ReviewItem("movie", "Some.Film.1080p/Some.Film.1080p.mkv", LOW_CONFIDENCE,
                            "low confidence 0.55", HELD, guess,
                            "/mnt/plex/movies/Some Film (2019).mkv"))
    body = n.build()[1]
    assert "? Some.Film.1080p/Some.Film.1080p.mkv" in body
    assert "only 0.55 sure" in body and "0.80" in body
    assert 'movie "Some Film (2019)", confidence 0.55' in body
    assert '"Two films share this title."' in body
    assert f"Now at:  {HELD}" in body
    assert f"mv {HELD} '/mnt/plex/movies/Some Film (2019).mkv'" in body
    assert "/data/stage/movies/Correct Title (Year).mkv" in body  # rename-and-retry option
    assert f"rm {HELD}" in body


def test_review_tv_retry_touches_original_in_seeding_dir():
    n = notifier()
    n.add_review(ReviewItem("tv", "Show.S01E02/Show.S01E02.mkv", NO_ANSWER, "no answer",
                            "/data/stage/review/2026-12-01/Show.S01E02.mkv"))
    body = n.build()[1]
    assert "Claude:  no result" in body
    assert ("touch /data/stage/tvshows/Show.S01E02/Show.S01E02.mkv"
            " && rm /data/stage/review/2026-12-01/Show.S01E02.mkv") in body


def test_review_movie_in_tv_folder_offers_movie_filer():
    n = notifier()
    guess = Identity(id=0, kind="movie", title="Heat", year=1995, season=None, episode=None,
                     episode_end=None, confidence=0.95, notes="A film.")
    n.add_review(ReviewItem("tv", "Heat.1995.mkv", WRONG_KIND, "identified as 'movie'",
                            "/data/stage/review/d/Heat.1995.mkv", guess,
                            "/mnt/plex/movies/Heat (1995).mkv"))
    body = n.build()[1]
    assert "thinks this is a movie" in body
    assert "mv /data/stage/review/d/Heat.1995.mkv /data/stage/movies/Heat.1995.mkv" in body
