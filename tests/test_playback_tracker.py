"""Follow Mode's playback tracker, measured against simulated players (tests/playback_simulator.py).

The bounds are what the simulation measured, with a little room. They describe what a
reader sees: how much of the time the highlight is within a second of the narrator, and
how long it takes to notice what the listener did.
"""
import dataclasses

import pytest

from src.services.playback_tracker import PAUSED, PLAYING, WAITING, PlaybackTracker
from tests.playback_simulator import PROFILES, START, simulate

SEEDS = range(1, 9)
FAST = ["bookorbit_web", "abs_web", "abs_phone", "absorb"]
# Longest wait for the player's next report, in seconds.
REPORT_WAIT = {"bookorbit_web": 6, "abs_web": 21, "abs_phone": 17, "absorb": 27, "slow_app": 107}


@pytest.mark.parametrize("name", PROFILES)
@pytest.mark.parametrize("rate", [0.75, 1.0, 1.25, 1.5, 2.0, 3.0])
def test_steady_playback_is_tracked_at_every_speed(name, rate):
    warm_up = 300 if name == "slow_app" else 60
    for seed in SEEDS:
        run = simulate(PROFILES[name], [], warm_up + 600, rate=rate, seed=seed)
        # A first report right after the start is too short a stretch to show the speed.
        assert run.settled_after(0) <= 2 * REPORT_WAIT[name]
        assert run.share_within(1.0, warm_up, warm_up + 600) >= (0.8 if name == "slow_app" else 1.0)
        assert run.worst_moving_error(warm_up, warm_up + 600) < 0.5


@pytest.mark.parametrize("name", PROFILES)
def test_nothing_moves_before_the_player_shows_it_is_playing(name):
    run = simulate(PROFILES[name], [], 300, playing=False, seed=3)
    assert {sample.state for sample in run.samples} == {WAITING}
    assert run.samples[-1].position == 1000.0


@pytest.mark.parametrize("name", FAST)
def test_a_pause_stops_the_estimate_and_resuming_starts_it_again(name):
    for seed in SEEDS:
        run = simulate(PROFILES[name], [(200, "pause", 0), (300, "play", 0)], 400, seed=seed)
        assert all(sample.state != PLAYING for sample in run.between(200 + 45, 300))
        assert run.settled_after(300) <= REPORT_WAIT[name]


def test_a_reported_pause_stops_the_estimate_at_once():
    quick = [simulate(PROFILES["bookorbit_web"], [(200, "pause", 0)], 230, seed=seed).settled_after(200, hold=5)
             for seed in range(60)]
    assert sorted(quick)[len(quick) // 2] <= 1.5
    # Only one that comes just before a regular report cannot be told from it.
    assert sum(seconds > 3 for seconds in quick) / len(quick) <= 0.2


@pytest.mark.parametrize("name, longest", [("bookorbit_web", 11), ("abs_web", 18), ("abs_phone", 26), ("absorb", 41)])
def test_a_pause_nobody_reported_is_noticed_from_the_silence(name, longest):
    for seed in SEEDS:
        run = simulate(PROFILES[name], [(200, "lost_pause", 0)], 400, seed=seed)
        still = run.between(200 + longest, 400)
        assert {sample.state for sample in still} <= {WAITING, PAUSED}
        # It goes back to the last place the player confirmed, which cannot be ahead of the narrator.
        assert all(sample.error <= 0.01 for sample in still)


@pytest.mark.parametrize("name", FAST)
@pytest.mark.parametrize("new_rate", [0.75, 1.2, 1.5, 2.0])
def test_a_new_speed_is_learned_within_three_reports(name, new_rate):
    for seed in SEEDS:
        run = simulate(PROFILES[name], [(200, "speed", new_rate)], 400, seed=seed)
        assert run.settled_after(200) <= 2 * REPORT_WAIT[name] + 5
        assert run.share_within(1.0, 300, 400) >= 0.95


@pytest.mark.parametrize("name", FAST)
@pytest.mark.parametrize("jump", [-3000, -30, -10, 10, 30, 3000])
def test_a_seek_is_followed_from_the_next_report(name, jump):
    for seed in SEEDS:
        run = simulate(PROFILES[name], [(200, "seek", jump)], 300, position=9000, seed=seed)
        assert run.settled_after(200) <= REPORT_WAIT[name] + 1


@pytest.mark.parametrize("name", FAST)
def test_quick_pausing_and_resuming_settles_again(name):
    taps = [(200, "pause", 0), (202, "play", 0), (205, "pause", 0), (206, "play", 0), (209, "pause", 0), (212, "play", 0)]
    for seed in SEEDS:
        assert simulate(PROFILES[name], taps, 400, seed=seed).settled_after(212) <= 3 * REPORT_WAIT[name]


@pytest.mark.parametrize("name", ["bookorbit_web", "abs_phone", "absorb"])
def test_losing_the_connection_stops_the_estimate_until_it_is_back(name):
    for seed in SEEDS:
        run = simulate(PROFILES[name], [], 500, outage=(200, 300), seed=seed)
        assert all(sample.state != PLAYING for sample in run.between(245, 300))
        assert run.settled_after(300) <= REPORT_WAIT[name] + 1


@pytest.mark.parametrize("name", FAST)
@pytest.mark.parametrize("change", [
    {"clock_error": 8.0}, {"clock_error": -8.0}, {"clock_error": 3600.0}, {"whole_seconds": True}, {"delay": (0.2, 1.5)},
])
def test_wrong_clocks_rounding_and_slow_uploads_are_absorbed(name, change):
    for seed in SEEDS:
        run = simulate(dataclasses.replace(PROFILES[name], **change), [], 660, rate=1.3, seed=seed)
        assert run.share_within(1.5, 120, 660) >= 0.98


def test_two_devices_playing_the_same_book_apart_end_in_waiting():
    """Their reports take turns, so no line fits them; guessing would jump back and forth."""
    tracker = PlaybackTracker()
    states = []
    for second in range(0, 120, 5):
        position = (1000.0 if second % 10 else 9000.0) + second
        tracker.observe(position, START + second, START + second + 0.2)
        states.append(tracker.estimate(START + second + 0.3).state)
    assert PLAYING not in states[-8:]


def test_a_position_bookbridge_wrote_never_starts_the_estimate():
    tracker = PlaybackTracker()
    tracker.observe(1000.0, START, START + 0.5)
    tracker.observe(1012.0, START + 15, START + 15.5, ours=True)
    assert tracker.estimate(START + 20).state == PAUSED
    assert tracker.estimate(START + 20).position == 1012.0


def test_a_skip_forward_after_a_long_pause_does_not_look_like_playing():
    tracker = PlaybackTracker()
    tracker.observe(1000.0, START, START + 0.5)
    tracker.observe(1600.0, START + 3600, START + 3600.5)
    assert tracker.estimate(START + 3601).state != PLAYING


def test_a_player_without_timestamps_is_followed_from_when_its_reports_were_seen():
    tracker = PlaybackTracker()
    for second in range(0, 61):
        tracker.observe(1000.0 + second // 10 * 10, None, START + second)
    estimate = tracker.estimate(START + 60)
    assert estimate.state == PLAYING
    assert abs(estimate.position - 1060.0) <= 1.0
