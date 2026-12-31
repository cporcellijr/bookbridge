"""Tests for the live playback estimate (src/services/playback_tracker.py).

Two kinds. The replays feed what a real phone sent (Absorb 1.16 on iOS, captured on a home
network) by each road the reports can arrive on, and check a follower would have been in the
right state throughout. The simulation runs a made-up player against the estimator's general
rules many times over and checks how far the estimate strays from the truth.
"""
import random

import pytest

from src.services.playback_tracker import AbsorbReportSorter, Playback, PlaybackEstimator, on_absorb_mark


class Rig:
    """One followed book. roads: which of "socket" (live announcements) and "poll" (looks at
    the stored progress while something plays) carry the reports."""

    def __init__(self, roads=("socket", "poll"), rate=1.0, start=1000.0):
        self.roads = roads
        self.now = 50000.0
        self.pb = Playback(rate=rate, rate_known=True)
        self.pb.seed(start, self.now - 600.0)
        self.stored = None           # (position, time): what a look at the server shows
        self.polled = None

    def _poll(self):
        if "poll" in self.roads and self.pb.estimator.moving and self.stored and self.stored[1] != self.polled:
            self.polled = self.stored[1]
            self.pb.report(self.stored[0], self.now)

    def wait(self, seconds):
        end = self.now + seconds
        while self.now < end - 1e-9:
            self.now = min(end, self.now + 0.5)
            self._poll()
            self.pb.tick(self.now)

    def send(self, cur, socket=True, socket_delay=0.03):
        """The app reports a position. socket=False: the server does not announce it (pauses)."""
        self.stored = (cur, self.now)
        if "socket" in self.roads and socket:
            self.wait(socket_delay)
            self.pb.report(cur, self.now)

    def playing(self):
        return self.pb.playing(self.now)

    def position(self):
        return self.pb.snapshot(self.now)["position"]


def play_through(r, pos, n, every, rate=1.0, sample=True):
    """n timed reports `every` seconds apart; the follower must be moving the whole time."""
    for _ in range(n):
        for _ in range(int(every / 5)):
            r.wait(5)
            pos += 5 * rate
            if sample:
                assert r.playing()
                assert r.position() == pytest.approx(pos, abs=2.5)
        r.send(pos)
    return pos


def test_on_absorb_mark():
    assert on_absorb_mark(90155.0) and on_absorb_mark(0.0)
    assert not on_absorb_mark(90664.0) and not on_absorb_mark(1063.4)


def test_steady_play_then_a_pause_off_the_marks():
    r = Rig()
    r.send(1000.0)
    pos = play_through(r, 1000.0, 6, 20)
    r.wait(8)
    r.send(pos + 8.0, socket=False)          # a pause is not announced on the socket
    r.wait(1.5)
    assert not r.playing()
    assert r.position() == pytest.approx(pos + 8, abs=0.1)
    r.wait(120)
    assert not r.playing()
    assert r.position() == pytest.approx(pos + 8, abs=0.1)


def test_rounded_copy_of_a_pause_does_not_restart():
    r = Rig(start=1060.0)
    r.send(1060.0)
    pos = play_through(r, 1060.0, 2, 20)
    r.wait(3.4)
    r.send(pos + 3.4, socket=False)
    r.wait(0.6)
    r.send(pos, socket=True)                 # the rounded twin, even if the socket says it
    r.wait(10)
    assert not r.playing()
    assert r.position() == pytest.approx(pos + 3.4, abs=0.1)


def test_late_socket_copy_is_not_a_pause():
    r = Rig(start=2000.0)
    r.send(2000.0)
    pos = play_through(r, 2000.0, 2, 20)
    r.wait(20)
    pos += 20
    t0 = r.now
    r.send(pos, socket_delay=5.3)            # seen first by a look, then late on the socket
    r.wait(10)
    assert r.playing()
    assert r.position() == pytest.approx(pos + r.now - t0, abs=2.5)


@pytest.mark.parametrize("roads", [("socket", "poll"), ("socket",)])
def test_mobile_data_interval_is_learned_and_unlearned(roads):
    r = Rig(roads=roads, start=3000.0)
    r.send(3000.0)
    pos = play_through(r, 3000.0, 2, 60, sample=False)     # one miss while it learns
    assert r.pb.sorter.every == 60.0
    pos = play_through(r, pos, 4, 60)
    pos = play_through(r, pos, 1, 20, sample=False)        # back on Wi-Fi
    assert r.pb.sorter.every == 20.0
    play_through(r, pos, 4, 20)


def test_late_half_of_a_timed_report_is_not_a_pause():
    # captured: timed report at 91215, then 6 s later a lone request with 91220 (1.25x)
    r = Rig(rate=1.25, start=2500.0)
    r.send(2500.0)
    pos = 2500.0
    for _ in range(3):
        r.wait(24)
        pos += 30
        r.send(pos)
    r.wait(6.1)
    r.send(pos + 5.0, socket=False)
    r.wait(8)
    assert r.playing()
    assert r.position() == pytest.approx(pos + 14.1 * 1.25, abs=2.5)


def test_skip_back_shows_at_the_next_report():
    r = Rig(start=4000.0)
    r.send(4000.0)
    pos = play_through(r, 4000.0, 3, 20)
    r.wait(20)
    pos = pos + 20 - 30
    r.send(pos)
    r.wait(2)
    assert r.playing()
    assert r.position() == pytest.approx(pos + 2, abs=1.5)


def test_faster_speed_is_learned():
    r = Rig(start=5000.0)
    r.send(5000.0)
    pos = play_through(r, 5000.0, 3, 20)
    for _ in range(4):
        r.wait(20)
        pos += 30
        r.send(pos)
    r.wait(10)
    assert r.playing()
    assert r.pb.snapshot(r.now)["rate"] == pytest.approx(1.5, abs=0.01)
    assert r.position() == pytest.approx(pos + 15, abs=2.5)


def test_timed_report_soon_after_a_pause_means_playing():
    # paused, resumed a few seconds later (nothing is sent on play), next 5 s mark reported
    r = Rig(start=8000.0)
    r.send(8000.0)
    pos = play_through(r, 8000.0, 2, 20)
    r.wait(6)
    r.send(pos + 6.0, socket=False)
    r.wait(16)
    r.send(pos + 15.0)
    r.wait(3)
    assert r.playing()
    assert r.position() == pytest.approx(pos + 18, abs=2.0)


def test_rev_changes_only_when_the_answer_does():
    r = Rig(start=1000.0)
    r.send(1000.0)
    play_through(r, 1000.0, 3, 20)
    rev = r.pb.rev
    r.pb.report(1060.0, r.now + 0.5)         # the same report by a second road
    assert r.pb.rev == rev
    r.wait(4.4)
    r.send(1064.0, socket=False)
    r.wait(1.5)
    assert r.pb.rev == rev + 1


def test_sorter_drops_the_other_half_of_a_report():
    s = AbsorbReportSorter()
    assert s.report(100.0, 1000.0) == "timed"
    assert s.report(100.0, 1000.02) is None
    assert s.report(120.0, 1020.0) == "timed"
    assert s.report(123.0, 1023.0) == "pause"


# ---- the estimator's general rules against a simulated player (untimed reports)

class Sim:
    def __init__(self, seed, rate, rate_known, report_on_play=True):
        self.rng = random.Random(seed)
        self.now = 1000.0 + self.rng.random() * 10
        self.pos = 5000.0 + self.rng.random() * 100
        self.rate, self.playing = rate, False
        self.report_on_play = report_on_play
        self.tr = PlaybackEstimator(rate=rate if rate_known else 1.0, rate_known=rate_known)
        self.pending, self.next_rep, self.err = [], None, []
        self.tr.seed(float(int(self.pos)), self.now - 600)

    def _send(self):
        self.pending.append((self.now + self.rng.uniform(0.05, 0.4), float(int(self.pos))))

    def play(self):
        self.playing = True
        if self.report_on_play:
            self._send()
        self.next_rep = self.now + 5.0 * self.rng.randint(4, 5)

    def pause(self):
        self.playing = False
        self._send()
        self.next_rep = None

    def seek(self, d):
        self.pos += d
        self._send()

    def run(self, seconds, dt=0.1):
        for _ in range(int(seconds / dt)):
            self.now += dt
            if self.playing:
                self.pos += dt * self.rate
                if self.next_rep and self.now >= self.next_rep:
                    self._send()
                    self.next_rep = self.now + 5.0 * self.rng.randint(4, 5)
            for p in [p for p in self.pending if p[0] <= self.now]:
                self.pending.remove(p)
                self.tr.feed(p[1], p[0])
            self.tr.expire(self.now)
            self.err.append(abs(self.tr.position(self.now) - self.pos) / self.rate)


def _scenario(name, s):
    j = lambda base: base + s.rng.uniform(-8, 8)
    if name == "steady":
        s.play(); s.run(300)
    elif name == "pause_resume":
        s.play(); s.run(j(90)); s.pause(); s.run(j(40)); s.play(); s.run(j(90)); s.pause(); s.run(30)
    elif name == "skips":
        s.play(); s.run(j(70)); s.seek(-30); s.run(j(60)); s.seek(30); s.run(j(60)); s.seek(-10); s.run(40)
    elif name == "pause_seek_play":
        s.play(); s.run(j(70)); s.pause(); s.run(j(12)); s.seek(-60); s.run(j(10)); s.play(); s.run(80)


@pytest.mark.parametrize("name,rate_known,floor", [
    ("steady", True, 99.0), ("skips", True, 97.0), ("pause_resume", True, 85.0),
    ("pause_seek_play", True, 90.0), ("steady", False, 91.0),
])
def test_general_rules_stay_close_to_the_truth(name, rate_known, floor):
    errs = []
    for seed in range(60):
        rate = random.Random(seed).choice([1.0, 1.1, 1.25, 1.5, 1.75, 2.0])
        s = Sim(seed, rate, rate_known)
        _scenario(name, s)
        errs += s.err
    within_a_second = 100.0 * sum(e <= 1.0 for e in errs) / len(errs)
    assert within_a_second >= floor


def test_without_a_sorter_the_estimator_decides():
    """A player whose habits are not known: no Absorb rules, the general ones only."""
    playback = Playback(sorter=None)
    now, pos = 5000.0, 300.0
    playback.seed(pos, now - 600)
    for _ in range(5):                    # reports every 30 s at positions off any 5 s mark
        now += 30.0
        pos += 30.0
        playback.report(pos + 0.7, now)
    assert playback.playing(now + 5)
    assert playback.snapshot(now + 10)["position"] == pytest.approx(pos + 10.7, abs=2.0)
