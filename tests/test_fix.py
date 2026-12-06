"""Fixing a bad download: same torrent again, a chosen one, or the next best."""
import pytest
from conftest import FakeSearch, FakeTVmaze, make_video

from plex_filer import fix as fix_mod
from plex_filer.feed import Feed
from plex_filer.fix import Fixer
from plex_filer.history import History
from plex_filer.ledger import Ledger
from plex_filer.review import ActionError

H1, H2, H3 = "1" * 40, "2" * 40, "3" * 40
ITEMS = [{"title": "Slow.Horses.S01E01.720p.A", "seeders": 50, "hash": H1},
         {"title": "Slow.Horses.S01E01.720p.B", "seeders": 30, "hash": H2},
         {"title": "Slow.Horses.S01E01.1080p", "seeders": 90, "hash": H3}]


class FakeQBit:
    def __init__(self):
        self.deleted = []

    def delete(self, infohash, delete_files=True):
        self.deleted.append((infohash, delete_files))


@pytest.fixture
def setup(cfg, store):
    show = store.add_show("Slow Horses (2022)")
    show = store.update_show(show.id, feed_enabled=1, from_season=1, from_episode=1)
    feed = Feed(cfg, store, FakeSearch(ITEMS), FakeTVmaze())
    feed.run()
    lib = make_video(cfg.tv_library / show.name / "Season 1" / f"{show.name} - S01E01.mkv")
    ledger = Ledger(cfg.db_path)
    ledger.record(Ledger.key("tv", "Slow.Horses.S01E01.720p.A.mkv", 1, 1), "filed", str(lib))
    history = History(cfg.db_path)
    qbit = FakeQBit()
    yield show, Fixer(cfg, store, ledger, history, feed, qbit), lib, qbit, ledger
    ledger.close()
    history.close()


def test_view_lists_candidates(setup):
    show, fx, lib, _, _ = setup
    v = fx.view(show.id, 1, 1)
    assert v.files == [lib] and v.grab.infohash == H1
    assert [c.release.infohash for c in v.candidates] == [H1, H2, H3]
    assert v.candidates[0].current and v.candidates[2].why_not == "not 720p"


def test_next_best_blocks_the_bad_one_and_cleans_up(setup, store, cfg):
    show, fx, lib, qbit, ledger = setup
    msg = fx.next_best(show.id, 1, 1)
    assert "Slow.Horses.S01E01.720p.B" in msg
    assert not lib.exists()  # so the new download is filed, not skipped as a duplicate
    assert qbit.deleted == [(H1, True)]
    assert store.active_grab(show.id, 1, 1).infohash == H2
    assert H1 in store.blocked()
    assert ledger.search("720p.A")[0]["status"] == "replaced"

    Feed(cfg, store, FakeSearch(ITEMS), FakeTVmaze()).run()  # the timer won't bring the bad one back
    assert store.active_grab(show.id, 1, 1).infohash == H2

    with pytest.raises(ActionError):  # nothing acceptable left
        fx.next_best(show.id, 1, 1)


def test_redownload_changes_the_guid(setup, store):
    show, fx, lib, qbit, _ = setup
    before = store.active_grab(show.id, 1, 1)
    fx.redownload(show.id, 1, 1)
    after = store.active_grab(show.id, 1, 1)
    assert after.id == before.id and after.guid != before.guid and "#retry1" in after.guid
    assert not lib.exists() and qbit.deleted == [(H1, True)]
    fx.redownload(show.id, 1, 1)
    assert "#retry2" in store.active_grab(show.id, 1, 1).guid


def test_use_a_chosen_release(setup, store):
    show, fx, _, _, _ = setup
    v = fx.view(show.id, 1, 1)
    r = v.candidates[2].release  # the 1080p one, picked by hand anyway
    fx.use(show.id, 1, 1, {"title": r.title, "link": r.link, "guid": r.guid, "infohash": r.infohash})
    assert store.active_grab(show.id, 1, 1).infohash == H3


def test_without_qbittorrent_the_user_is_told(setup, store, cfg):
    show, _, _, _, ledger = setup
    fx = Fixer(cfg, store, ledger, None, Feed(cfg, store, FakeSearch(ITEMS), FakeTVmaze()), qbit=None)
    fx.qbit = None
    assert "qBittorrent" in fx.redownload(show.id, 1, 1)


def test_episode_not_from_the_feed_cannot_be_redownloaded(cfg, store):
    show = store.add_show("Severance")
    fx = Fixer(cfg, store, Ledger(cfg.db_path), None, Feed(cfg, store, FakeSearch([]), FakeTVmaze()), FakeQBit())
    with pytest.raises(ActionError):
        fx.redownload(show.id, 1, 1)


def test_refused_while_the_filer_runs(setup, monkeypatch):
    show, fx, lib, _, _ = setup

    def busy(cfg):
        raise ActionError("The filer is running right now")
    monkeypatch.setattr(fix_mod, "filer_lock", busy)
    with pytest.raises(ActionError):
        fx.next_best(show.id, 1, 1)
    assert lib.exists()
