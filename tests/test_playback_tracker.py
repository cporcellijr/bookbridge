"""Follow Mode's playback tracker, measured against simulated players (tests/playback_simulator.py).

The bounds are what the simulation measured, with a little room. They describe what a
reader sees: how much of the time the highlight is within a second of the narrator, and
how long it takes to notice what the listener did.
"""
import dataclasses

import pytest

from src.services.playback_tracker import PAUSED, PLAYING, WAITING, Estimate, PlaybackTracker
from tests.playback_simulator import PROFILES, START, simulate

SEEDS = range(1, 9)
FAST = ["bookorbit_web", "abs_web", "abs_phone", "absorb", "apogee"]
# Longest wait for the player's next report, in seconds.
REPORT_WAIT = {"bookorbit_web": 6, "abs_web": 21, "abs_phone": 17, "absorb": 27, "apogee": 9, "slow_app": 107}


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


@pytest.mark.parametrize("name, missed", [("bookorbit_web", 0.2), ("apogee", 0.35)])
def test_a_reported_pause_stops_the_estimate_at_once(name, missed):
    quick = [simulate(PROFILES[name], [(200, "pause", 0)], 230, seed=seed).settled_after(200, hold=5)
             for seed in range(60)]
    assert sorted(quick)[len(quick) // 2] <= 1.5
    # Only one that comes just before a regular report cannot be told from it.
    assert sum(seconds > 3 for seconds in quick) / len(quick) <= missed


def test_a_pause_half_a_minute_after_pressing_play_stops_the_estimate_at_once():
    """Apogee on 2026-12-30: reports after 7, 7 and 3 seconds, the last one the pause. Only two
    gaps were known by then, and the mark ran on for another 13 seconds."""
    tracker, position = PlaybackTracker(), 7488.05
    reports = [(0.0, 7461.55), (7.33, 7472.55), (14.66, 7483.55), (17.7, position)]
    for second in range(19):
        at, held = [report for report in reports if report[0] <= second][-1]
        tracker.observe(held, START + at, START + second)
    assert tracker.estimate(START + 18.5) == Estimate(PAUSED, position, pytest.approx(1.5, abs=0.02))


@pytest.mark.parametrize("name, longest", [("bookorbit_web", 11), ("abs_web", 18), ("abs_phone", 23), ("absorb", 35), ("apogee", 12)])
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
    assert tracker.estimate(START + 20).state == WAITING
    assert tracker.estimate(START + 20).position == 1012.0


def _played(seconds=115, every=5):
    """A tracker that heard a player from 100 s on, up to START + ``seconds`` - 100."""
    tracker = PlaybackTracker()
    for t in range(0, seconds - 99, every):
        tracker.observe(100.0 + t, START + t, START + t + 0.2)
    assert tracker.estimate(START + seconds - 100 + 0.5).state == PLAYING
    return tracker


@pytest.mark.parametrize("after", [2, 60])
def test_a_position_bookbridge_wrote_ends_playback_until_the_player_reports(after):
    """Whether playback had expired (60 s) or not (2 s): the write says nothing about the player."""
    tracker = _played()
    at = START + 15 + after
    tracker.observe(300.0, at, at + 0.5, ours=True)
    assert tracker.estimate(at + 1.5) == Estimate(WAITING, 300.0, tracker.rate)
    tracker.observe(305.0, at + 5, at + 5.2)
    assert tracker.estimate(at + 5.5).state == PLAYING


def test_a_position_bookbridge_wrote_during_a_pause_is_no_jump_by_the_listener():
    tracker = _played()
    tracker.observe(115.0, START + 17, START + 17.2)
    assert tracker.estimate(START + 18).state == PAUSED
    tracker.observe(900.0, START + 40, START + 40.5, ours=True)
    assert tracker.estimate(START + 41) == Estimate(WAITING, 900.0, tracker.rate)


def test_a_position_bookbridge_wrote_says_nothing_about_a_wrong_player_clock():
    tracker, slow = PlaybackTracker(), 90.0
    for t in range(0, 60, 5):
        tracker.observe(100.0 + t, START + t - slow, START + t + 0.2)
    tracker.observe(160.0, START + 60, START + 60.5, ours=True)
    for t in range(65, 90, 5):
        tracker.observe(100.0 + t, START + t - slow, START + t + 0.2)
        estimate = tracker.estimate(START + t + 1)
        assert estimate.state == PLAYING and abs(estimate.position - (101.0 + t)) < 5


def test_a_rewind_after_playback_expired_does_not_look_like_playing():
    tracker = _played()
    assert tracker.estimate(START + 60).state == WAITING
    tracker.observe(20.0, START + 60, START + 60.2)
    assert tracker.estimate(START + 61).state != PLAYING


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


@pytest.mark.parametrize("paused_first, skip", [(False, 30), (True, 30), (True, 15)])
@pytest.mark.parametrize("silence", [15, 30, 60])
def test_a_skip_while_paused_is_not_playing_for_a_player_heard_every_few_seconds(paused_first, skip, silence):
    """30 seconds further after 30 seconds of silence: playing would have been heard in between."""
    tracker = _played()
    at = START + 15
    if paused_first:
        at += 2
        tracker.observe(115.0, at, at + 0.2)
        assert tracker.estimate(at + 1).state == PAUSED
    at += silence
    tracker.observe(115.0 + skip, at, at + 0.2)
    still = tracker.estimate(at + 1)
    assert still.state != PLAYING and still.position == 115.0 + skip
    tracker.observe(120.0 + skip, at + 5, at + 5.2)
    assert tracker.estimate(at + 6).state == PLAYING


def test_a_player_that_starts_reporting_less_often_is_followed_again():
    tracker = _played()
    for at in (75, 135, 195):
        tracker.observe(100.0 + at, START + at, START + at + 0.2)
    assert tracker.estimate(START + 200).state == PLAYING


def test_reports_missed_by_slow_looks_do_not_teach_a_rhythm():
    """A player that reports every 5.25 s, looked at every 10.5 s and then every second again."""
    tracker = PlaybackTracker()
    for at in (0.0, 10.5, 21.0, 26.25, 31.5):
        if at > 21:
            tracker.observe(994.75 + at, START + at - 5.25, START + at - 1)  # nothing new yet
        tracker.observe(1000.0 + at, START + at, START + at)
        assert at == 0 or tracker.estimate(START + at).state == PLAYING, at


def _watch(tracker, reports, until, start=0):
    """Look once a second at what the service holds; ``reports`` are (second, position, stamp)."""
    for second in range(start, until + 1):
        held = [report for report in reports if report[0] <= second]
        if held:
            tracker.observe(held[-1][1], held[-1][2], START + second)


# Audiobookshelf 3.0.1 with TZ=America/New_York, Absorb 1.16 at 1.25x: every 20 s the phone's
# session report, stamped by the phone and stored five hours off.
ZONE = -18000.0
STEADY = [(second, 93000.0 + 1.25 * second, START + second - 0.4 + ZONE) for second in range(0, 101, 20)]


def test_a_service_that_keeps_the_phones_time_in_another_zone_is_followed_all_the_same():
    tracker = PlaybackTracker()
    _watch(tracker, STEADY, 25)
    # The first two reports already tell the speed, though the first came with an unknown clock.
    assert tracker.estimate(START + 25) == Estimate(PLAYING, pytest.approx(93000 + 1.25 * 25.4, abs=0.2), pytest.approx(1.25, abs=0.01))
    _watch(tracker, STEADY, 100, start=26)
    assert tracker.estimate(START + 110) == Estimate(PLAYING, pytest.approx(93000 + 1.25 * 110.4, abs=1.0), pytest.approx(1.25, abs=0.01))
    assert tracker.last_report_at == pytest.approx(START + 99.6, abs=0.1)


def test_a_pause_stamped_by_the_service_itself_is_not_lost_among_reports_in_another_zone():
    """2026-12-30 20:49: the pause came by the route Audiobookshelf stamps with its own clock.
    Five hours from the reports before it, it read as playing on."""
    tracker = PlaybackTracker()
    pause = (113, 93000.0 + 1.25 * 102, START + 113.0)
    _watch(tracker, STEADY + [pause], 115)
    assert tracker.estimate(START + 115) == Estimate(PAUSED, pause[1], pytest.approx(1.25, abs=0.01))
    # Play is pressed in silence; the next regular report shows it, and tells no new speed.
    resumed = (135, pause[1] + 22.0, START + 134.7 + ZONE)
    _watch(tracker, STEADY + [pause, resumed], 136, start=116)
    assert tracker.estimate(START + 136) == Estimate(PLAYING, pytest.approx(resumed[1] + 1.25 * 1.3, abs=0.5), pytest.approx(1.25, abs=0.01))


def test_a_report_short_of_the_line_before_a_rhythm_is_known_is_a_pause():
    """The reader started following a minute ago, and the listener stops for a moment."""
    tracker = PlaybackTracker()
    reports = [(0, 5000.0, START - 0.2), (20, 5025.0, START + 19.8), (33, 5028.0, START + 32.9)]
    _watch(tracker, reports, 34)
    assert tracker.estimate(START + 34).state == PAUSED
    assert tracker.estimate(START + 34).position == 5028.0


def test_the_place_playback_stopped_does_not_bend_the_speed():
    """2026-12-30 20:29: a pause soon after pressing play. It lies near the line, not on it, and
    fitted in with the two reports since, 1.25x became 1.13x until the speed was learned again."""
    tracker = PlaybackTracker()
    reports = [(second, 92000.0 + 1.25 * second, START + second - 0.3) for second in range(0, 61, 20)]
    reports.append((67, 92083.0, START + 66.9))                      # paused
    reports += [(80, 92090.0, START + 79.7), (100, 92115.0, START + 99.7)]  # playing again, unannounced
    reports.append((104, 92119.2, START + 103.9))                    # and paused
    _watch(tracker, reports, 105)
    assert tracker.estimate(START + 105) == Estimate(PAUSED, 92119.2, pytest.approx(1.25, abs=0.005))


def _absorb(reports, until, start=0, tracker=None):
    tracker = tracker or PlaybackTracker(1.25)
    tracker.marks = 5.0
    _watch(tracker, reports, until, start)
    return tracker


def test_a_player_known_by_its_marks_is_followed_from_its_first_report_after_a_jump():
    """2026-12-31 14:23, Absorb: the listener went 38 minutes back and pressed play. The rhythm
    needs a second report to believe it, 24 s later; that one was the pause, and read as playing."""
    held = [(0, 93267.34, START - 50000.0)]
    played = held + [(100, 90995.0, START + 99.8 + ZONE)]
    tracker = _absorb(played, 110)
    assert tracker.estimate(START + 110) == Estimate(PLAYING, pytest.approx(90995 + 1.25 * 10.2, abs=0.5), 1.25)
    paused = played + [(124, 91024.6, START + 123.9 + ZONE)]
    _watch(tracker, paused, 125, start=111)
    assert tracker.estimate(START + 125) == Estimate(PAUSED, 91024.6, pytest.approx(1.25, abs=0.02))


def test_a_player_known_by_its_marks_reports_between_them_only_to_say_it_stopped():
    """Paused, played again unannounced and paused once more: the second pause is not a resume."""
    reports = [(0, 5000.0, START - 0.2), (20, 5025.0, START + 19.8), (27, 5033.4, START + 26.9), (60, 5046.2, START + 59.9)]
    tracker = _absorb(reports, 61)
    assert tracker.estimate(START + 61) == Estimate(PAUSED, 5046.2, pytest.approx(1.25, abs=0.02))
    # The first thing ever seen of it, when that is a regular report made just now, is playing.
    assert _absorb([(0, 7000.0, START - 0.3)], 3, tracker=PlaybackTracker()).estimate(START + 3).state == PLAYING
    # One made long ago says nothing about now.
    assert _absorb([(0, 7000.0, START - 900.0)], 3, tracker=PlaybackTracker()).estimate(START + 3).state == WAITING


@pytest.mark.parametrize("known, marks", [(2.0, None), (2.0, 5.0), (None, None)])
def test_a_lower_speed_is_not_taken_for_a_pause_at_every_other_report(known, marks):
    """Followed at 2x last time and at 1x now, or slowed down before a rhythm is known: every report
    falls short of the line, and none of them is a pause."""
    tracker = PlaybackTracker(known)
    tracker.marks = marks
    first = [] if known else [(second, 5000.0 + 2.0 * second, START + second - 0.3) for second in (0, 20, 40)]
    since, position = (40, 5080.0) if first else (0, 5000.0)
    slower = [(since + n * 20, position + n * 20.0, START + since + n * 20 - 0.3) for n in range(1 if first else 0, 12)]
    _watch(tracker, first + slower, since + 61)
    for second in range(since + 62, since + 220):
        _watch(tracker, first + slower, second, start=second)
        assert tracker.estimate(START + second) == Estimate(
            PLAYING, pytest.approx(position + second - since, abs=0.6), pytest.approx(1.0, abs=0.02)), second


def _every(seconds, rate, rounded=lambda position: position):
    return [(second, rounded(5000.0 + rate * second), START + second - 0.3) for second in seconds]


@pytest.mark.parametrize("reports, rate, known, marks", [
    # Absorb on mobile data: once a minute, longer than a player of unknown rhythm is trusted.
    (_every(range(0, 901, 60), 1.25), 1.25, None, 5.0),
    (_every(range(0, 901, 60), 1.25), 1.25, 2.0, 5.0),
    (_every(range(0, 901, 60), 1.0), 1.0, 2.0, None),
    # From a report every 20 s to one every 10 s: each second one looked early, so like a pause.
    (_every([*range(0, 121, 20), *range(130, 901, 10)], 1.0), 1.0, None, None),
    (_every([*range(0, 121, 20), *range(130, 901, 10)], 1.0), 1.0, None, 5.0),
    # Whole seconds: 7 and 8 of them in turn, so no two stretches are alike.
    (_every(range(0, 901, 10), 0.75, lambda position: float(int(position))), 0.75, 1.0, None),
    # On the marks and just off them in turn.
    ([(at, position + (0.3 if at % 40 else 0.1), stamp) for at, position, stamp in _every(range(0, 901, 20), 1.25)], 1.25, None, 5.0),
])
def test_what_looks_like_a_pause_and_is_none_does_not_go_on_looking_like_one(reports, rate, known, marks):
    tracker = PlaybackTracker(known)
    tracker.marks = marks
    _watch(tracker, reports, 299)
    for second in range(300, 900):
        _watch(tracker, reports, second, start=second)
        assert tracker.estimate(START + second) == Estimate(
            PLAYING, pytest.approx(5000 + rate * second, abs=1.5), pytest.approx(rate, abs=0.05)), second


@pytest.mark.parametrize("name", PROFILES)
@pytest.mark.parametrize("rate", [0.75, 1.0, 1.5, 2.0])
@pytest.mark.parametrize("last_time", [0.75, 1.0, 1.25, 2.0])
def test_a_remembered_speed_gives_way_to_the_one_heard(name, rate, last_time):
    for seed in SEEDS:
        run = simulate(PROFILES[name], [], 1000, rate=rate, seed=seed, tracker=PlaybackTracker(last_time))
        assert run.share_within(1.5, 400, 1000) >= (0.8 if name == "slow_app" else 1.0)


def test_a_remembered_speed_is_given_up_at_the_third_report():
    tracker = PlaybackTracker(2.0)
    _watch(tracker, _every((0, 20, 40), 1.0), 41)
    assert tracker.estimate(START + 41) == Estimate(PLAYING, pytest.approx(5041.3, abs=0.2), pytest.approx(1.0, abs=0.01))


def test_a_regular_report_that_comes_early_says_nothing_against_the_marks():
    """From every 20 s to every 10 s to every 5 s, always on a mark."""
    reports = _every([*range(0, 101, 20), *range(110, 201, 10), *range(205, 301, 5)], 1.0)
    tracker = _absorb(reports, 300, tracker=PlaybackTracker())
    # Between two marks, and as late as a regular report: only the marks tell that it stopped.
    _watch(tracker, reports + [(306, 5303.3, START + 305.9)], 306, start=301)
    assert tracker.estimate(START + 306).state == PAUSED and tracker._keeps_marks()


def test_real_pauses_do_not_make_a_player_lose_its_marks():
    reports, at, position = [(0, 5000.0, START - 0.3)], 0, 5000.0
    for _ in range(4):
        reports.append((at + 8, position + 8.4, START + at + 7.9))      # paused between two marks
        at, position = at + 60, position + 25
        reports.append((at, position, START + at - 0.3))                # and playing again
    tracker = _absorb(reports, at + 1)
    assert tracker.estimate(START + at + 1).state == PLAYING
    _watch(tracker, reports + [(at + 9, position + 9.4, START + at + 8.9)], at + 10, start=at + 2)
    assert tracker.estimate(START + at + 10).state == PAUSED


@pytest.mark.parametrize("age", [7201.0, 18001.0])
def test_a_report_that_is_hours_old_does_not_start_playback(age):
    """Whole hours old, it could be one of those on another clock; nobody saw it arrive."""
    held = [(0, 5000.0, START - age)]
    tracker = _absorb(held, 10, tracker=PlaybackTracker())
    assert tracker.estimate(START + 10) == Estimate(WAITING, 5000.0, 1.0)
    # The next report settles it: made now by the right clock, the old one really was old.
    _watch(tracker, held + [(20, 5010.0, START + 19.7)], 21, start=11)
    assert tracker.estimate(START + 21) == Estimate(PLAYING, pytest.approx(5011.3, abs=0.2), 1.0)


@pytest.mark.parametrize("phase", [0.0, 0.2, 0.4, 0.6, 0.8])
def test_a_regular_report_saved_twice_is_no_pause(phase):
    """2026-12-31 19:47, Absorb playing from BookOrbit at 1.5x: 35 seconds of audio every 23.3 s, each
    saved again 0.2 s later. A look between the two saves made the reader stand still until the next."""
    tracker = PlaybackTracker()
    saves = [(23.33 * n + 1.1 + again, 2950.0 + 35 * n, START + 23.33 * n + again) for n in range(26) for again in (0.0, 0.2)]
    for second in range(0, 580):
        now = second + phase
        held = [save for save in saves if save[0] <= now]
        if held:
            tracker.observe(held[-1][1], held[-1][2], START + now)
        if second >= 50:
            assert tracker.estimate(START + now) == Estimate(
                PLAYING, pytest.approx(2950 + 1.5 * now, abs=0.5), pytest.approx(1.5, abs=0.02)), second
    # A pause is still one: the same place some seconds later.
    tracker.observe(held[-1][1], START + 581, START + 582)
    assert tracker.estimate(START + 583).state == PAUSED


def test_a_book_of_several_files_reports_a_little_past_the_marks():
    """A file that starts at 1234.17 s: Absorb's 0.2 s steps through it never land on a whole second."""
    reports = [(second, 5000.17 + 1.25 * second, START + second - 0.3) for second in range(0, 101, 20)]
    tracker = _absorb(reports, 0)
    for second in range(1, 101):
        _watch(tracker, reports, second, start=second)
        assert tracker.estimate(START + second).state == PLAYING, second
    _watch(tracker, reports + [(110, 5137.4, START + 109.9)], 111, start=101)
    assert tracker.estimate(START + 111) == Estimate(PAUSED, 5137.4, pytest.approx(1.25, abs=0.02))


def test_a_player_that_does_not_keep_to_its_marks_is_followed_by_its_rhythm():
    """Another version of the app may report anywhere: it must not read as paused for good."""
    reports = [(second, 5000.7 + 1.23 * second, START + second - 0.3) for second in range(0, 301, 20)]
    tracker = _absorb(reports, 80)
    for second in range(81, 300):
        _watch(tracker, reports, second, start=second)
        assert tracker.estimate(START + second).state == PLAYING, second
