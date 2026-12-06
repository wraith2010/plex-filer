"""Torznab parsing, picking, the new-episode feed, backfill, and the RSS output."""
import time
import xml.etree.ElementTree as ET

import pytest
from conftest import FakeSearch, FakeTVmaze, make_video, torznab_xml

from plex_filer.feed import Feed
from plex_filer.torznab import SearchError, matches_show, parse_feed, parse_release_name, pick


# ------------------------------------------------------------------ parsing
@pytest.mark.parametrize("name,want", [
    ("Slow.Horses.S04E03.720p.WEB.h264-GRP", ("Slow.Horses", 4, 3, None)),
    ("Slow Horses S04E03E04 720p", ("Slow Horses", 4, 3, 4)),
    ("Slow.Horses.2022.S01E10-E11.720p", ("Slow.Horses.2022", 1, 10, 11)),
    ("slow_horses_s1e2_720p", ("slow_horses", 1, 2, None)),
])
def test_parse_release_name(name, want):
    assert parse_release_name(name) == want


def test_season_packs_are_not_releases():
    assert parse_release_name("Slow.Horses.S04.720p.WEB") is None


@pytest.mark.parametrize("part,ok", [
    ("Slow.Horses", True), ("Slow.Horses.2022", True), ("slow horses (2022)", True),
    ("Slow.Horses.Revisited", False), ("", False),
])
def test_matches_show(part, ok):
    assert matches_show(part, "Slow Horses") is ok


def test_parse_feed_reads_torznab_attrs():
    (r,) = parse_feed(torznab_xml([{"title": "Slow.Horses.S01E01.720p", "seeders": 33, "size": 123,
                                    "hash": "ab" * 20}]))
    assert (r.season, r.episode, r.seeders, r.size, r.infohash) == (1, 1, 33, 123, "ab" * 20)
    assert r.link.startswith("magnet:")


def test_parse_feed_indexer_error():
    with pytest.raises(SearchError):
        parse_feed(b'<error code="100" description="Invalid API Key"/>')


def test_pick_filters_and_prefers_seeders():
    rels = parse_feed(torznab_xml([
        {"title": "Slow.Horses.S01E01.1080p", "seeders": 99, "hash": "1" * 40},
        {"title": "Slow.Horses.S01E01.720p.x265", "seeders": 80, "hash": "2" * 40},
        {"title": "Slow.Horses.S01E01.720p", "seeders": 5, "hash": "3" * 40},
        {"title": "Slow.Horses.S01E01.720p.AMZN", "seeders": 20, "hash": "4" * 40},
        {"title": "Slow.Horses.Revisited.S01E01.720p", "seeders": 500, "hash": "5" * 40},
        {"title": "Slow.Horses.S01E02.720p", "seeders": 0, "hash": "6" * 40},
    ]))
    best = pick(rels, "Slow Horses", "720p", ("x265",), 1, blocked={"4" * 40})
    assert best[(1, 1)].infohash == "3" * 40  # 1080p, x265, blocked and lookalike all lose
    assert (1, 2) not in best  # no seeders


# --------------------------------------------------------------------- feed
def setup_show(store, name="Slow Horses (2022)", **kw):
    show = store.add_show(name)
    return store.update_show(show.id, **({"feed_enabled": 1} | kw))


def test_new_episodes_from_start_not_in_library(cfg, store):
    show = setup_show(store, from_season=1, from_episode=2)
    make_video(cfg.tv_library / show.name / "Season 1" / f"{show.name} - S01E03.mkv")
    search = FakeSearch([{"title": f"Slow.Horses.S01E0{n}.720p"} for n in (1, 2, 3, 4)])
    res = Feed(cfg, store, search, FakeTVmaze()).run()

    assert sorted(res.picked) == ["Slow.Horses.S01E02.720p", "Slow.Horses.S01E04.720p"]
    assert {(g.season, g.episode) for g in store.grabs(show.id)} == {(1, 2), (1, 4)}
    assert Feed(cfg, store, search, FakeTVmaze()).run().picked == []  # nothing twice


def test_show_without_start_is_reported(cfg, store):
    setup_show(store)
    res = Feed(cfg, store, FakeSearch([]), FakeTVmaze()).run()
    assert res.errors and "start episode" in res.errors[0]


def test_default_start(cfg, store):
    show = setup_show(store)
    feed = Feed(cfg, store, FakeSearch(), FakeTVmaze([(1, 1, "2020-01-01"), (1, 2, "2020-01-08"),
                                                      (1, 3, "2999-01-01")]))
    assert feed.default_start(show) is None
    show = store.update_show(show.id, tvmaze_id=42)
    assert feed.default_start(show) == (1, 2)  # newest aired
    make_video(cfg.tv_library / show.name / "Season 1" / "x - S01E05.mkv")
    assert feed.default_start(show) == (1, 6)  # after the library's newest


def test_filed_picks_get_filed_ts(cfg, store):
    show = setup_show(store, from_season=1, from_episode=1)
    feed = Feed(cfg, store, FakeSearch([{"title": "Slow.Horses.S01E01.720p"}]), FakeTVmaze())
    feed.run()
    make_video(cfg.tv_library / show.name / "Season 1" / f"{show.name} - S01E01.mkv")
    feed.run()
    (g,) = store.grabs(show.id)
    assert g.filed_ts


# ----------------------------------------------------------------- backfill
EPS = [(1, n, f"2020-01-{n:02d}") for n in range(1, 7)] + [(2, 1, "2999-01-01")]


def backfill_setup(cfg, store, items=None):
    show = setup_show(store, feed_enabled=0, backfill=1, tvmaze_id=42, tvmaze_confirmed=1)
    items = items if items is not None else [{"title": f"Slow.Horses.S01E0{n}.720p", "hash": f"{n:040x}"}
                                             for n in range(1, 7)]
    return show, Feed(cfg, store, FakeSearch(items), FakeTVmaze(EPS))


def test_backfill_is_paced_by_the_filer(cfg, store):
    show, feed = backfill_setup(cfg, store)
    assert feed.run().backfill == ["Slow.Horses.S01E01.720p", "Slow.Horses.S01E02.720p"]  # oldest first, cap 2
    assert feed.run().backfill == []  # still 2 in flight

    make_video(cfg.tv_library / show.name / "Season 1" / f"{show.name} - S01E01.mkv")  # one gets filed
    assert feed.run().backfill == ["Slow.Horses.S01E03.720p"]
    states = {(x.season, x.episode): x.state for x in store.episodes(show.id)}
    assert states[(1, 1)] == "have" and states[(1, 3)] == "grabbed" and states[(1, 4)] == "wanted"
    assert all(g.kind == "backfill" for g in store.grabs(show.id))


def test_backfill_waits_for_tvmaze_confirmation(cfg, store):
    show, feed = backfill_setup(cfg, store)
    store.update_show(show.id, tvmaze_confirmed=0)
    assert feed.run().backfill == []


def test_backfill_skips_missing_episodes_and_backs_off(cfg, store):
    items = [{"title": f"Slow.Horses.S01E0{n}.720p", "hash": f"{n:040x}"} for n in (2, 3)]
    show, feed = backfill_setup(cfg, store, items)
    res = feed.run()
    assert res.not_found == ["Slow Horses (2022) S01E01"]
    assert res.backfill == ["Slow.Horses.S01E02.720p", "Slow.Horses.S01E03.720p"]
    ep = next(x for x in store.episodes(show.id) if x.episode == 1)
    assert ep.state == "not_found" and ep.tries == 1 and ep.next_try > time.time() + 86000

    feed.search.calls.clear()
    make_video(cfg.tv_library / show.name / "Season 1" / f"{show.name} - S01E02.mkv")
    feed.run()
    assert ("Slow Horses", 1, 1) not in feed.search.calls  # backing off


def test_backfill_ignores_unaired_and_episodes_from_the_start(cfg, store):
    show, feed = backfill_setup(cfg, store)
    store.update_show(show.id, from_season=1, from_episode=2)
    assert feed.run().backfill == ["Slow.Horses.S01E01.720p"]  # S01E02+ belong to the new-episode feed


def test_stalled_backfill_stops_counting(cfg, store):
    show, feed = backfill_setup(cfg, store)
    feed.run()
    store.db.execute("UPDATE grabs SET found = found - 49 * 3600")
    store.db.commit()
    assert len(feed.run().backfill) == 2  # both stalled: two more go out


# ---------------------------------------------------------------------- rss
def test_feed_xml(cfg, store, monkeypatch):
    from plex_filer.web import App
    from plex_filer.web_shows import ShowPages
    show = setup_show(store, from_season=1, from_episode=1)
    Feed(cfg, store, FakeSearch([{"title": "Slow.Horses.S01E01.720p"}, {"title": "Slow.Horses.S01E02.720p"}]),
         FakeTVmaze()).run()
    pages = ShowPages(App(cfg))

    monkeypatch.delenv("FEED_KEY", raising=False)
    assert pages.feed_xml("x")[0] == 404
    monkeypatch.setenv("FEED_KEY", "k3y")
    assert pages.feed_xml("nope")[0] == 403
    status, body = pages.feed_xml("k3y")
    assert status == 200
    items = ET.fromstring(body).findall("./channel/item")
    assert len(items) == 2
    guids = [i.findtext("guid") for i in items]
    assert len(set(guids)) == 2
    assert items[0].find("enclosure").get("url").startswith("magnet:")
    assert show.name in items[0].findtext("description")


def test_example_config_loads():
    from pathlib import Path

    from plex_filer.config import load_config
    c = load_config(Path(__file__).parent.parent / "config.example.toml")
    assert c.delete_movie_source is True and isinstance(c.tv_source, Path)
    assert c.feed_quality == "720p" and c.torznab_categories == (5000, 5030, 5040)
