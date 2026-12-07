"""Follower emails: who gets what, once, and never about backfill."""
import smtplib

import pytest
from conftest import make_video

from plex_filer import followers
from plex_filer.followers import notify_followers
from plex_filer.history import History


class FakeSMTP:
    sent: list = []
    fail = False

    def __init__(self, host, port, timeout=None):
        if FakeSMTP.fail:
            raise OSError("connection refused")

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def starttls(self):
        pass

    def login(self, user, password):
        pass

    def send_message(self, msg):
        FakeSMTP.sent.append(msg)


@pytest.fixture
def smtp(monkeypatch):
    FakeSMTP.sent, FakeSMTP.fail = [], False
    monkeypatch.setattr(smtplib, "SMTP", FakeSMTP)
    monkeypatch.setenv("SMTP_USER", "me@example.com")
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    return FakeSMTP


def filed(cfg, show: str, s: int, e: int, outcome: str = "filed", summary: str = ""):
    dest = cfg.tv_library / show / f"Season {s}" / f"{show} - S{s:02d}E{e:02d}.mkv"
    make_video(dest)
    h = History(cfg.db_path)
    h.event("tv", f"x.s{s:02d}e{e:02d}.mkv", outcome, str(dest), "",
            {"kind": "episode", "title": show, "season": s, "episode": e, "summary": summary})
    h.close()


def test_one_email_per_follower_with_only_their_shows(cfg, store, smtp):
    a, b = store.add_show("Slow Horses (2022)"), store.add_show("Severance")
    ann, bob = store.add_person("Ann", "ann@example.com"), store.add_person("Bob", "bob@example.com")
    store.set_follows(ann.id, [a.id, b.id])
    store.set_follows(bob.id, [b.id])
    assert notify_followers(cfg) == 0  # first run only sets the starting point

    filed(cfg, "Slow Horses (2022)", 4, 3, summary="Lamb chases a lead.")
    filed(cfg, "Severance", 2, 1, outcome="web:filed")
    filed(cfg, "Some Other Show", 1, 1)
    assert notify_followers(cfg) == 2

    by = {m["To"]: m for m in smtp.sent}
    assert set(by) == {"ann@example.com", "bob@example.com"}
    ann_body = by["ann@example.com"].get_content()
    assert "Slow Horses (2022)" in ann_body and "S04E03" in ann_body and "Lamb chases a lead." in ann_body
    assert "Severance" in by["bob@example.com"]["Subject"] and "Slow" not in by["bob@example.com"].get_content()

    assert notify_followers(cfg) == 0  # nothing twice


def test_backfill_episodes_are_not_announced(cfg, store, smtp):
    show = store.add_show("Slow Horses (2022)")
    p = store.add_person("Ann", "ann@example.com")
    store.set_follows(p.id, [show.id])
    notify_followers(cfg)
    store.add_grab(show.id, 1, 1, None, "Slow.Horses.S01E01.720p", "magnet:?x", "a" * 40, "g1", 1, 1, "x",
                   kind="backfill")
    filed(cfg, show.name, 1, 1)
    assert notify_followers(cfg) == 0 and smtp.sent == []


def test_inactive_people_and_mail_failures(cfg, store, smtp):
    show = store.add_show("Severance")
    p = store.add_person("Ann", "ann@example.com")
    store.set_follows(p.id, [show.id])
    notify_followers(cfg)
    store.update_person(p.id, "Ann", "ann@example.com", active=False)
    filed(cfg, show.name, 1, 1)
    assert notify_followers(cfg) == 0

    store.update_person(p.id, "Ann", "ann@example.com", active=True)
    smtp.fail = True
    filed(cfg, show.name, 1, 2)
    assert notify_followers(cfg) == 0  # logged, not raised; and not retried forever
    smtp.fail = False
    assert notify_followers(cfg) == 0


def test_compose_subject_is_bounded(store):
    eps = [followers.NewEpisode(i, f"A Show With A Long Name {i}", 1, 1, None, "") for i in range(20)]
    subject, body = followers.compose(store.add_person("Ann", "a@b.co"), eps)
    assert len(subject) <= followers.SUBJECT_MAX + 12 and "more" in subject


def test_person_validation(store):
    from plex_filer.shows import StoreError
    with pytest.raises(StoreError):
        store.add_person("Ann", "not-an-email")
    store.add_person("Ann", "ann@example.com")
    with pytest.raises(StoreError):
        store.add_person("Ann again", "ANN@example.com")
