"""Tests for the live playback service (src/services/playback_service.py).

The clock and the stored progress are fakes, and the follow worker's pass is
driven by hand (``step``), so nothing here sleeps or touches a network.
"""
import threading

import pytest

from src.services.playback_service import PlaybackService


class World:
    def __init__(self):
        self.now = 80000.0
        self.stored = {}                 # item id -> (currentTime, lastUpdate)
        self.fetches = 0
        self.service = PlaybackService(clock=lambda: self.now)
        self.service._ensure_worker = lambda: None      # passes are driven by step()
        self.service.register_source(None, self.fetch)

    def fetch(self, item_id):
        self.fetches += 1
        return self.stored.get(item_id)

    def wait(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now = min(end, self.now + 0.5)
            self.service.step()

    def player(self, cur, announced=True):
        """The player reports a position; pauses are stored but not announced."""
        self.stored["item"] = (cur, self.now)
        if announced:
            self.service.on_progress_event(None, "book", "item", cur, own_write=False)

    def bookbridge_writes(self, cur):
        self.stored["item"] = (cur, self.now)
        self.service.on_progress_event(None, "book", "item", cur, own_write=True)

    def get(self, **kw):
        return self.service.get(None, "book", item_id="item", **kw)


def test_no_listener_means_no_answer():
    service = PlaybackService()
    assert service.get(7, "book") is None


def test_starts_paused_at_the_stored_position():
    w = World()
    w.stored["item"] = (1234.0, w.now - 3600)
    state = w.get()
    assert state["playing"] is False
    assert state["position"] == 1234.0
    assert state["server_time"] == w.now


def test_follows_timed_reports_and_sees_a_pause_by_looking():
    w = World()
    w.stored["item"] = (1000.0, w.now - 600)
    w.get()
    pos = 1000.0
    w.player(pos)
    for _ in range(4):
        w.wait(20)
        pos += 20
        w.player(pos)
        w.get()                                   # the device keeps asking
    w.wait(5)
    state = w.get()
    assert state["playing"] is True
    assert state["position"] == pytest.approx(pos + 5, abs=1.5)

    w.wait(2)
    w.player(pos + 7.0, announced=False)          # pause: stored, not announced
    w.wait(2)
    state = w.get()
    assert state["playing"] is False
    assert state["position"] == pytest.approx(pos + 7, abs=0.1)


def test_does_not_fetch_when_nobody_follows():
    w = World()
    pos = 1000.0
    w.player(pos)
    for _ in range(4):
        w.wait(20)
        pos += 20
        w.player(pos)
    assert w.fetches == 0


def test_bookbridge_write_while_paused_is_not_the_player():
    w = World()
    w.stored["item"] = (1000.0, w.now - 600)
    w.get()
    w.player(1000.0)
    w.wait(20)
    w.player(1020.0)
    w.wait(3)
    w.player(1023.0, announced=False)
    w.wait(3)
    w.bookbridge_writes(1500.0)
    w.wait(60)
    state = w.get()
    assert state["playing"] is False
    assert state["position"] == pytest.approx(1023.0, abs=0.1)


def test_bookbridge_write_while_playing_is_not_the_player():
    w = World()
    w.stored["item"] = (1000.0, w.now - 600)
    w.get()
    pos = 1000.0
    w.player(pos)
    for _ in range(2):
        w.wait(20)
        pos += 20
        w.player(pos)
        w.get()
    w.wait(5)
    w.bookbridge_writes(pos + 400.0)
    w.wait(5)
    state = w.get()
    assert state["playing"] is True
    assert state["position"] == pytest.approx(pos + 10, abs=1.5)


def test_starts_from_the_players_last_report_when_bookbridge_wrote_since():
    w = World()
    w.player(2000.0)                              # heard before anyone followed
    w.wait(60)
    w.bookbridge_writes(2400.0)
    w.wait(60)
    state = w.get()
    assert state["position"] == 2000.0


def test_long_poll_returns_when_the_answer_changes():
    w = World()
    w.stored["item"] = (1000.0, w.now - 600)
    first = w.get()
    w.service._clock = __import__("time").time    # real time for the wait itself
    got = {}
    t = threading.Thread(target=lambda: got.update(w.service.get(None, "book", rev=first["rev"], wait=5)))
    t.start()
    w.service.on_progress_event(None, "book", "item", 1000.0, own_write=False)
    t.join(3)
    assert not t.is_alive()
    assert got["rev"] != first["rev"]


def test_long_poll_times_out_with_the_same_answer():
    w = World()
    w.stored["item"] = (1000.0, w.now - 600)
    first = w.get()
    w.service._clock = __import__("time").time
    again = w.service.get(None, "book", rev=first["rev"], wait=0.2)
    assert again["rev"] == first["rev"]


def test_a_first_read_that_fails_is_tried_again():
    w = World()
    state = w.get()                       # nothing stored yet (Audiobookshelf down, say)
    assert state["position"] is None
    w.stored["item"] = (1234.0, w.now)
    assert w.get()["position"] is None    # not hammered: tried again after a few seconds
    w.now += 6
    assert w.get()["position"] == 1234.0


def test_rev_is_not_comparable_across_restarts():
    first, second = World(), World()
    first.stored["item"] = second.stored["item"] = (10.0, first.now)
    assert first.get()["rev"] != second.get()["rev"]
    # a rev from another process never holds the request
    state = second.get(rev=first.get()["rev"], wait=20)
    assert state["position"] == 10.0


def test_a_stopping_listener_cannot_remove_its_replacement():
    w = World()
    replacement = lambda item_id: (5.0, 1.0)      # noqa: E731
    w.service.register_source(None, replacement)
    w.service.unregister_source(None, w.fetch)    # the old listener, stopping late
    assert w.service.has_source(None)
    w.service.unregister_source(None, replacement)
    assert not w.service.has_source(None)


def test_a_write_that_leaves_the_audio_position_alone_is_not_the_player():
    """BookBridge storing ebook progress or the finished flag: the position comes
    back unchanged, on the socket and in the stored progress."""
    w = World()
    w.stored["item"] = (1000.0, w.now - 600)
    w.get()
    w.player(1000.0)
    w.wait(20)
    w.player(1020.0)
    w.wait(3)
    w.player(1023.0, announced=False)             # paused
    w.wait(40)
    before = w.get()
    assert before["playing"] is False
    w.stored["item"] = (1023.0, w.now)            # our write: same position, new timestamp
    w.service.on_progress_event(None, "book", "item", 1023.0, own_write=False, recent_own_write=True)
    w.wait(10)
    state = w.get()
    assert state["playing"] is False
    assert state["position"] == pytest.approx(1023.0, abs=0.1)
    assert state["rev"] == before["rev"]          # nothing changed for a follower


def test_only_a_few_requests_are_held_per_account():
    from src.services import playback_service

    w = World()
    w.stored["item"] = (10.0, w.now)
    rev = w.get()["rev"]
    w.service._waiters[None] = playback_service.MAX_WAITERS_PER_SCOPE
    assert w.get(rev=rev, wait=20)["rev"] == rev  # answered at once, not held


def test_idle_books_are_forgotten():
    from src.services import playback_service

    w = World()
    for n in range(playback_service.MAX_ENTRIES + 20):
        w.service.on_progress_event(None, "book-%d" % n, "item-%d" % n, 5.0, own_write=False)
    assert len(w.service._entries) <= playback_service.MAX_ENTRIES
