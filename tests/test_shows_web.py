"""The Shows, People and Fix pages, their forms, and /feed.xml, through the real HTTP server."""
import base64
import threading
import urllib.error
import urllib.parse
import urllib.request

import pytest
from conftest import FakeSearch, FakeTVmaze, make_video

from plex_filer import feed as feed_mod
from plex_filer import fix as fix_mod
from plex_filer import web_shows
from plex_filer.web import serve

ITEMS = [{"title": f"Slow.Horses.S01E0{n}.720p", "hash": f"{n:040x}"} for n in range(1, 4)]
EPS = [(1, n, f"2020-01-0{n}") for n in range(1, 4)]


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def fetch(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    try:
        with urllib.request.build_opener(NoRedirect).open(req, timeout=10) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


@pytest.fixture
def site(cfg, store, monkeypatch):
    real = feed_mod.Feed

    def fake_feed(c, s, search=None, tvmaze=None, now=None):
        return real(c, s, FakeSearch(ITEMS), FakeTVmaze(EPS))
    monkeypatch.setattr(web_shows, "Feed", fake_feed)
    monkeypatch.setattr(fix_mod, "Feed", fake_feed)
    monkeypatch.setenv("FEED_KEY", "k3y")
    srv = serve(cfg, "127.0.0.1", 0, "pw")
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{srv.server_address[1]}"
    auth = {"Authorization": "Basic " + base64.b64encode(b"u:pw").decode()}

    def get(path):
        return fetch(base + path, headers=auth)

    def post(path, **form):
        data = urllib.parse.urlencode(form, doseq=True).encode()
        return fetch(base + path, data, {**auth, "Origin": base})
    yield get, post, base
    srv.shutdown()
    srv.server_close()


def test_add_show_turn_on_feed_and_backfill(site, cfg, store):
    get, post, _ = site
    make_video(cfg.tv_library / "Slow Horses (2022)" / "Season 1" / "Slow Horses (2022) - S01E01.mkv")
    status, body, _ = get("/shows")
    assert status == 200 and "Slow Horses (2022)" in body and "not set up" in body

    status, _, h = post("/shows", action="add", name="Slow Horses (2022)")
    show = store.show_by_name("Slow Horses (2022)")
    assert status == 303 and h["Location"].startswith(f"/shows/{show.id}")

    status, _, h = post("/shows", action="save", id=show.id, feed_enabled="1", backfill="1")
    assert "msg=" in h["Location"], h["Location"]
    show = store.show(show.id)
    assert show.start == (1, 2) and show.tvmaze_id == 42 and not show.tvmaze_confirmed

    post("/shows", action="tvmaze_confirm", id=show.id)
    assert len(store.episodes(show.id)) == 3
    status, _, h = post("/shows", action="search", id=show.id)
    assert "Search+done" in h["Location"] or "Search%20done" in h["Location"]
    assert {(g.season, g.episode) for g in store.grabs(show.id)} == {(1, 2), (1, 3)}

    status, body, _ = get(f"/shows/{show.id}")
    assert status == 200 and "S01E03" in body and "downloading" in body and "have 1 / 3 aired" in body
    assert get("/shows/999")[0] == 404


def test_feed_needs_a_start_when_library_is_empty(site, store):
    get, post, _ = site
    show = store.add_show("Severance")
    _, _, h = post("/shows", action="save", id=show.id, feed_enabled="1")
    assert "err=" in h["Location"] and not store.show(show.id).feed_enabled
    _, _, h = post("/shows", action="save", id=show.id, feed_enabled="1", from_season="2", from_episode="1")
    assert store.show(show.id).start == (2, 1)


def test_fix_page_and_action(site, cfg, store):
    get, post, _ = site
    show = store.update_show(store.add_show("Slow Horses (2022)").id, feed_enabled=1, from_season=1, from_episode=1)
    post("/shows", action="search", id=show.id)
    lib = make_video(cfg.tv_library / show.name / "Season 1" / f"{show.name} - S01E01.mkv")
    status, body, _ = get(f"/shows/{show.id}/fix?s=1&e=1")
    assert status == 200 and "Slow.Horses.S01E01.720p" in body and "current" in body

    _, _, h = post("/fix", action="redownload", id=show.id, s=1, e=1)
    assert h["Location"].startswith(f"/shows/{show.id}/fix?s=1&e=1&msg=")
    assert not lib.exists() and "#retry1" in store.active_grab(show.id, 1, 1).guid


def test_people_follow_shows(site, cfg, store):
    get, post, _ = site
    (cfg.tv_library / "Severance").mkdir()
    post("/people", action="add", name="Ann", email="ann@example.com")
    (p,) = store.people()
    s = store.add_show("Slow Horses (2022)")
    _, _, h = post("/people", action="save", id=p.id, name="Ann", email="ann@example.com", active="1",
                   follow=[f"id:{s.id}", "name:Severance"])
    assert "follows+2" in h["Location"] or "follows%202" in h["Location"]
    names = {store.show(i).name for i in store.follows_of(p.id)}
    assert names == {"Slow Horses (2022)", "Severance"}
    status, body, _ = get("/people")
    assert status == 200 and "ann@example.com" in body
    _, _, h = post("/people", action="add", name="X", email="nope")
    assert "err=" in h["Location"]


def test_feed_xml_skips_the_login(site, store):
    get, post, base = site
    show = store.update_show(store.add_show("Slow Horses (2022)").id, feed_enabled=1, from_season=1, from_episode=1)
    post("/shows", action="search", id=show.id)
    status, body, h = fetch(base + "/feed.xml?key=k3y")  # no Authorization header
    assert status == 200 and h["Content-Type"].startswith("application/rss+xml") and body.count("<item>") == 3
    assert fetch(base + "/feed.xml?key=bad")[0] == 403
    assert fetch(base + "/shows")[0] == 401  # everything else still needs the login


def test_overview_and_run_page_show_feed_bits(site, store):
    get, _, _ = site
    store.update_show(store.add_show("Severance").id, feed_enabled=1)
    status, body, _ = get("/")
    assert status == 200 and "Show feed" in body
