"""Run history, the review queue's fixes, and the web dashboard."""
import base64
import json
import logging
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import pytest

from plex_filer import filer as filer_mod
from plex_filer.config import Config
from plex_filer.history import History
from plex_filer.identify import Identity
from plex_filer.ledger import Ledger
from plex_filer.review import ActionError, ReviewQueue
from plex_filer.web import serve

MB = 1024 * 1024
OLD = time.time() - 3 * 3600


def make(path: Path, size: int = 60 * MB) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "wb") as f:
        f.truncate(size)
    os.utime(path, (OLD, OLD))
    return path


class FakeIdentifier:
    def __init__(self, answers):
        self.answers = answers

    def identify(self, mode, paths, known):
        out = {}
        for i, p in enumerate(paths):
            a = self.answers.get(Path(p).name)
            if a:
                out[i] = Identity(**({"id": i, "season": None, "episode": None,
                                      "episode_end": None, "notes": "test"} | a))
        return out


@pytest.fixture
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(filer_mod, "Identifier", lambda *a: None)
    cfg = Config(
        tv_source=tmp_path / "stage/tv", tv_library=tmp_path / "plex/tv",
        movie_source=tmp_path / "stage/movies", movie_library=tmp_path / "plex/movies",
        review_dir=tmp_path / "stage/review", state_dir=tmp_path / "state",
    )
    for d in (cfg.tv_source, cfg.tv_library, cfg.movie_source, cfg.movie_library):
        d.mkdir(parents=True)

    def run(answers, dry_run=False):
        f = filer_mod.Filer(cfg, dry_run=dry_run)
        f.ident = FakeIdentifier(answers)
        try:
            f.run()
        finally:
            f.close()
        return f

    return cfg, run


def movie(title, year=2010, conf=0.95):
    return {"kind": "movie", "title": title, "year": year, "confidence": conf}


def episode(title, s, e, conf=0.95, year=None):
    return {"kind": "episode", "title": title, "year": year, "season": s, "episode": e, "confidence": conf}


def queue(cfg):
    ledger = Ledger(cfg.db_path)
    return ReviewQueue(cfg, ledger, History(cfg.db_path)), ledger


# ------------------------------------------------------------------ history
def test_run_is_recorded_with_events_and_log(env, caplog):
    caplog.set_level(logging.INFO)  # as __main__ configures it
    cfg, run = env
    make(cfg.movie_source / "Inception.2010.mkv")
    make(cfg.movie_source / "Mystery.mkv")
    run({"Inception.2010.mkv": movie("Inception"), "Mystery.mkv": movie("Mystery", conf=0.2)})

    h = History(cfg.db_path)
    (r,) = h.runs()
    assert r["finished"] and r["stats"]["filed"] == 1 and r["stats"]["review"] == 1
    outcomes = {(e["source"], e["outcome"]) for e in h.events(r["id"])}
    assert ("Inception.2010.mkv", "filed") in outcomes
    assert ("Mystery.mkv", "review") in outcomes
    assert ("Inception.2010.mkv", "source_deleted") in outcomes
    filed = next(e for e in h.events(r["id"]) if e["outcome"] == "filed")
    assert filed["ident"]["title"] == "Inception" and filed["mode"] == "movie"
    assert any("Inception" in x["msg"] for x in h.logs(r["id"]))
    assert h.search_events("incep")[0]["source"] == "Inception.2010.mkv"


def test_quiet_runs_are_hidden_and_dry_runs_not_recorded(env):
    cfg, run = env
    run({})
    make(cfg.movie_source / "Up.2009.mkv")
    run({"Up.2009.mkv": movie("Up", 2009)}, dry_run=True)
    h = History(cfg.db_path)
    assert h.runs() == [] and len(h.runs(include_quiet=True)) == 1


def test_old_runs_are_pruned(env):
    cfg, run = env
    h = History(cfg.db_path)
    h.begin_run(90)
    h.event("movie", "x.mkv", "filed")
    h.db.execute("UPDATE runs SET started = started - 100 * 86400")
    h.db.commit()
    h.begin_run(90)
    assert [r["id"] for r in h.runs(include_quiet=True)] == [h.run_id]
    assert h.search_events("x.mkv") == []


# ------------------------------------------------------------- review queue
def test_file_as_suggested_moves_into_library_and_updates_ledger(env):
    cfg, run = env
    make(cfg.movie_source / "Heat.mkv")
    run({"Heat.mkv": movie("Heat", 1995, conf=0.5)})

    rq, ledger = queue(cfg)
    (h,) = rq.items()
    assert h.item.mode == "movie" and h.item.code == "low_confidence"
    assert h.suggested == cfg.movie_library / "Heat (1995).mkv"

    rq.file_suggested(h.id)
    assert (cfg.movie_library / "Heat (1995).mkv").stat().st_size == 60 * MB
    assert rq.items() == [] and not list(cfg.review_dir.rglob("*.json"))
    assert ledger.search("Heat.mkv")[0]["status"] == "filed"
    assert ledger.search("Heat.mkv")[0]["dest"] == str(cfg.movie_library / "Heat (1995).mkv")
    assert History(cfg.db_path).recent_events(1)[0]["outcome"] == "web:filed"


def test_file_as_episode_joins_existing_show_folder(env):
    cfg, run = env
    (cfg.tv_library / "The Boys (2019)").mkdir()
    make(cfg.tv_source / "boys.s01e01.mkv")
    run({})  # no answer from Claude: review

    rq, _ = queue(cfg)
    (h,) = rq.items()
    assert h.item.mode == "tv" and h.suggested is None
    with pytest.raises(ActionError):
        rq.file_suggested(h.id)
    dest = rq.preview(h.id, "episode", "The Boys", "", "1", "1")
    assert dest == cfg.tv_library / "The Boys (2019)" / "Season 1" / "The Boys (2019) - S01E01.mkv"
    rq.file_as(h.id, "episode", "The Boys", "", "1", "1")
    assert dest.exists()
    assert (cfg.tv_source / "boys.s01e01.mkv").exists()  # seeding copy untouched


@pytest.mark.parametrize("fields,msg", [
    (("episode", "Show", "", "1", ""), "season and an episode"),
    (("movie", "  ", "", "", ""), "title"),
    (("movie", "X", "abc", "", ""), "Year"),
    (("other", "X", "", "", ""), "movie or episode"),
])
def test_file_as_validates(env, fields, msg):
    cfg, run = env
    make(cfg.movie_source / "Odd.mkv")
    run({})
    rq, _ = queue(cfg)
    (h,) = rq.items()
    with pytest.raises(ActionError, match=msg):
        rq.preview(h.id, *fields)


def test_existing_destination_is_not_overwritten(env):
    cfg, run = env
    make(cfg.movie_source / "Heat.mkv")
    run({"Heat.mkv": movie("Heat", 1995, conf=0.5)})
    make(cfg.movie_library / "Heat (1995).mkv", 1 * MB)
    rq, _ = queue(cfg)
    (h,) = rq.items()
    with pytest.raises(ActionError, match="already exists"):
        rq.file_suggested(h.id)
    assert h.path.exists() and (cfg.movie_library / "Heat (1995).mkv").stat().st_size == 1 * MB


def test_item_ids_cannot_escape_review_dir(env):
    cfg, _ = env
    make(cfg.movie_library / "Keep (2000).mkv")
    rq, _ = queue(cfg)
    for bad in ("../../plex/movies/Keep (2000).mkv", "", "/etc/passwd"):
        with pytest.raises(ActionError):
            rq.delete(bad)
    assert (cfg.movie_library / "Keep (2000).mkv").exists()


def test_retry_tv_requeues_the_original(env):
    cfg, run = env
    orig = make(cfg.tv_source / "Show" / "show.s01e02.mkv")
    run({})
    rq, _ = queue(cfg)
    (h,) = rq.items()
    rq.retry(h.id)
    assert not h.path.exists() and orig.exists()

    f = run({"show.s01e02.mkv": episode("Show", 1, 2)})  # picked up again on the next run
    assert f.stats["filed"] == 1
    assert (cfg.tv_library / "Show" / "Season 1" / "Show - S01E02.mkv").exists()


def test_retry_movie_with_new_name(env):
    cfg, run = env
    make(cfg.movie_source / "garbled-xyz.mkv")
    run({"garbled-xyz.mkv": movie("???", conf=0.1)})
    rq, _ = queue(cfg)
    (h,) = rq.items()
    rq.retry(h.id, new_name="Up (2009)")
    back = cfg.movie_source / "Up (2009).mkv"
    assert back.exists() and not h.path.exists()

    f = run({"Up (2009).mkv": movie("Up", 2009)})
    assert f.stats["filed"] == 1 and (cfg.movie_library / "Up (2009).mkv").exists()


def test_retry_tv_file_as_movie(env):
    cfg, run = env
    make(cfg.tv_source / "Heat.1995.mkv")
    run({"Heat.1995.mkv": movie("Heat", 1995)})
    rq, _ = queue(cfg)
    (h,) = rq.items()
    assert h.item.code == "wrong_kind"
    rq.retry(h.id, as_movie=True)
    assert (cfg.movie_source / "Heat.1995.mkv").exists()


def test_delete(env):
    cfg, run = env
    make(cfg.movie_source / "Junk.mkv")
    run({})
    rq, ledger = queue(cfg)
    (h,) = rq.items()
    rq.delete(h.id)
    assert rq.items() == [] and not cfg.review_dir.joinpath(h.id).exists()
    assert ledger.search("Junk.mkv")[0]["status"] == "junk"


def test_old_sidecar_without_mode_uses_ledger(env):
    cfg, run = env
    make(cfg.tv_source / "x.s01e01.mkv")
    run({})
    (sidecar,) = cfg.review_dir.rglob("*.json")
    meta = json.loads(sidecar.read_text())
    del meta["mode"], meta["code"]
    sidecar.write_text(json.dumps(meta))
    rq, _ = queue(cfg)
    (h,) = rq.items()
    assert h.item.mode == "tv" and h.mode_known and h.item.code == "no_answer"


# --------------------------------------------------------------------- web
@pytest.fixture
def web(env):
    cfg, run = env
    servers = []

    def start(password=None):
        srv = serve(cfg, "127.0.0.1", 0, password)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    yield cfg, run, start
    for s in servers:
        s.shutdown()
        s.server_close()


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None


def fetch(url, data=None, headers=None):
    req = urllib.request.Request(url, data=data, headers=headers or {})
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(req, timeout=10) as r:
            return r.status, r.read().decode(), dict(r.headers)
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), dict(e.headers)


def test_pages_render(web):
    cfg, run, start = web
    make(cfg.movie_source / "Heat.mkv")
    make(cfg.movie_source / "Inception.2010.mkv")
    make(cfg.tv_source / "new.s01e01.mkv")
    run({"Heat.mkv": movie("Heat", 1995, conf=0.5), "Inception.2010.mkv": movie("Inception")})
    make(cfg.tv_source / "waiting.s01e02.mkv")
    base = start()

    for path, needle in [("/", "Needs review"), ("/review", "Heat.mkv"), ("/runs", "Started"),
                         ("/runs/1", "Inception.2010.mkv"), ("/pending", "waiting.s01e02.mkv"),
                         ("/search?q=incep", "Inception (2010).mkv")]:
        status, body, _ = fetch(base + path)
        assert status == 200, path
        assert needle in body, path
    status, body, _ = fetch(base + "/runs/999")
    assert status == 404


def test_preview_api(web):
    cfg, run, start = web
    make(cfg.movie_source / "Heat.mkv")
    run({})
    base = start()
    (h,) = ReviewQueue(cfg, Ledger(cfg.db_path)).items()
    q = urllib.parse.urlencode({"id": h.id, "kind": "movie", "title": "Heat", "year": "1995"})
    _, body, _ = fetch(f"{base}/api/preview?{q}")
    assert json.loads(body)["dest"].endswith("Heat (1995).mkv")


def test_post_actions_need_same_origin(web):
    cfg, run, start = web
    make(cfg.movie_source / "Heat.mkv")
    run({"Heat.mkv": movie("Heat", 1995, conf=0.5)})
    base = start()
    (h,) = ReviewQueue(cfg, Ledger(cfg.db_path)).items()
    form = urllib.parse.urlencode({"id": h.id, "action": "file_suggested"}).encode()

    status, _, _ = fetch(base + "/review", form)  # no Origin: refused
    assert status == 403
    status, _, _ = fetch(base + "/review", form, {"Origin": "http://evil.example"})
    assert status == 403
    assert h.path.exists()

    host = base.split("//")[1]
    status, _, headers = fetch(base + "/review", form, {"Origin": f"http://{host}"})
    assert status == 303 and headers["Location"].startswith("/review?msg=")
    assert (cfg.movie_library / "Heat (1995).mkv").exists()

    status, _, headers = fetch(base + "/review", form, {"Origin": f"http://{host}"})  # already done
    assert status == 303 and "err=" in headers["Location"]


def test_password(web):
    cfg, run, start = web
    base = start(password="s3cret")
    assert fetch(base + "/")[0] == 401
    bad = base64.b64encode(b"x:nope").decode()
    assert fetch(base + "/", headers={"Authorization": f"Basic {bad}"})[0] == 401
    good = base64.b64encode(b"anyone:s3cret").decode()
    assert fetch(base + "/", headers={"Authorization": f"Basic {good}"})[0] == 200


def test_async_actions_answer_in_json(web):
    cfg, run, start = web
    make(cfg.movie_source / "Heat.mkv")
    run({"Heat.mkv": movie("Heat", 1995, conf=0.5)})
    base = start()
    (h,) = ReviewQueue(cfg, Ledger(cfg.db_path)).items()
    host = base.split("//")[1]
    hdrs = {"Origin": f"http://{host}", "Accept": "application/json"}
    form = urllib.parse.urlencode({"id": h.id, "action": "file_suggested"}).encode()

    status, body, _ = fetch(base + "/review", form, hdrs)
    r = json.loads(body)
    assert status == 200 and r["ok"] and "Heat (1995).mkv" in r["msg"]
    r = json.loads(fetch(base + "/review", form, hdrs)[1])  # already filed
    assert not r["ok"] and r["err"]


def test_status_api(web):
    cfg, run, start = web
    make(cfg.movie_source / "Odd.mkv")
    run({})
    base = start()
    s = json.loads(fetch(base + "/api/status")[1])
    assert s["review"] == 1 and s["last"]["id"] == 1 and s["last"]["finished"]
    assert s["running"] is False


def test_favicon(web):
    cfg, run, start = web
    base = start()
    status, body, headers = fetch(base + "/favicon.svg")
    assert status == 200 and headers["Content-Type"] == "image/svg+xml" and body.startswith("<svg")
    assert 'href="/favicon.svg"' in fetch(base + "/")[1]
