"""Where an audiobook is right now, worked out from a player's occasional reports.

Players save a position every few seconds to every couple of minutes and say little
else: no speed, often nothing about a pause, a seek or pressing play. This module
turns those reports into a running estimate for Follow Mode. The estimate is for
showing only. It never reaches the sync engine, the database or a service.

It is pure: every method takes the time it is asked about, so tests can run hours of
listening in virtual time. The idea of fitting a line through the reports and reading
"off the line" as a pause, a seek or a new speed comes from BookFollow (MIT,
https://github.com/ratherDashing/bookfollow); the rules here were written for players
whose rhythm is not known beforehand.
"""

from collections import deque
from dataclasses import dataclass
from typing import Deque, List, Optional

PLAYING = "playing"
PAUSED = "paused"
WAITING = "waiting"

# Speeds a player can plausibly run at. Anything outside is a seek or a pause.
_MIN_RATE = 0.4
_MAX_RATE = 4.0
# A report this close to the estimate (seconds of audio) confirms it.
_ON_LINE = 1.0
# Position change (seconds) a paused player may show between two reports.
_STILL = 0.3
# When every report seems to arrive later than this (seconds), the player's clock is slow.
_SLOW_UPLOAD = 1.0
# How long to trust the estimate before a player's rhythm is known.
_DEFAULT_PATIENCE = 25.0
_MAX_PATIENCE = 240.0
# Two gaps (seconds) no longer than this are enough to know a rhythm. An app that reports
# less often does so irregularly, and two alike are chance.
_QUICK_RHYTHM = 30.0
# No player reports more often than this (seconds), so looks closer together miss nothing.
_SHORTEST_RHYTHM = 5.2
# Reports in a row that fit neither the line nor each other before giving up: two
# devices playing the same book take turns like that.
_MAX_CONFLICTS = 3


@dataclass(frozen=True)
class Estimate:
    """``position`` in seconds of audio, at the moment asked about."""

    state: str
    position: Optional[float]
    rate: float


@dataclass(frozen=True)
class _Report:
    position: float
    at: float  # on the player's own clock


class PlaybackTracker:
    """One player's playback of one book, for one user.

    ``now`` is the local clock, in epoch seconds. ``sampled_at`` is the player's own
    timestamp for a report and may come from a clock that is wrong, so the reports are
    compared with each other on that clock and only ``now`` is translated to it.
    """

    def __init__(self, rate: Optional[float] = None) -> None:
        self.state = WAITING
        self.rate = rate or 1.0
        self._rate_known = rate is not None
        self._last: Optional[_Report] = None
        self._last_key: Optional[tuple] = None
        self._previous_look: Optional[float] = None
        # Reports of the current uninterrupted run, for the line fit.
        self._run: Deque[_Report] = deque(maxlen=12)
        # Seconds between reports while playing.
        self._intervals: Deque[float] = deque(maxlen=5)
        # The longest time nobody looked since the last report.
        self._blind = 0.0
        self._clock_low: Deque[float] = deque(maxlen=20)
        self._clock_high: Deque[float] = deque(maxlen=20)
        self._clock_offset = 0.0
        self._off_line = 0

    def observe(self, position: float, sampled_at: Optional[float], now: float, *, ours: bool = False) -> bool:
        """Take in what the service holds at ``now``. True when it is a new report.

        ``ours`` marks a position BookBridge itself wrote there: it moves the book
        but says nothing about whether anybody is listening, so nothing is known
        about the player until it reports again.
        """
        key = (position, sampled_at)
        seen_before, self._last_key = self._last_key, key
        previous_look, self._previous_look = self._previous_look, now
        self._blind = max(self._blind, now - previous_look if previous_look is not None else 0.0)
        if key == seen_before:
            return False
        # Our own write was stamped by our clock, not the player's.
        at = now - self._clock_offset if ours else self._sample_time(sampled_at, now, previous_look)
        report = _Report(position, at)
        last, self._last = self._last, report
        if ours or self.state == PLAYING and report.at - last.at > self._patience():
            self.state = WAITING
        if last is None:
            self._run.append(report)
        elif ours:
            self._restart_run(report)
        elif self.state == PLAYING:
            self._while_playing(last, report)
        else:
            self._while_still(last, report)
        self._blind = 0.0
        return True

    def estimate(self, now: float) -> Estimate:
        """The best answer for ``now``: moving only while playback is confirmed."""
        if self._last is None:
            return Estimate(WAITING, None, self.rate)
        if self.state != PLAYING:
            return Estimate(self.state, self._last.position, self.rate)
        now -= self._clock_offset
        if now - self._last.at > self._patience():
            return Estimate(WAITING, self._last.position, self.rate)
        return Estimate(PLAYING, self._expected(now), self.rate)

    @property
    def last_report_at(self) -> Optional[float]:
        """When the player last reported, on the local clock."""
        return self._last.at + self._clock_offset if self._last else None

    @property
    def intervals(self) -> List[float]:
        """The rhythm learned so far, for diagnostics."""
        return list(self._intervals)

    def _while_playing(self, last: _Report, report: _Report) -> None:
        elapsed = report.at - last.at
        moved = report.position - last.position
        if abs(moved) < _STILL and elapsed > 1.0:
            self._pause(report)
            return
        expected = self._expected(report.at)
        slope = moved / elapsed if elapsed > 0 else 0.0
        # Until a speed has been seen, any plausible one is as good as 1.0.
        first_speed = not self._rate_known and elapsed >= 3.0 and _MIN_RATE <= slope <= _MAX_RATE
        if abs(report.position - expected) <= _ON_LINE or first_speed:
            self._off_line = 0
            early = self._came_early(elapsed)
            self._run.append(report)
            self._fit()
            if early:
                self._pause(report)
            else:
                self._learn(elapsed)
            return
        self._off_line += 1
        plausible = elapsed >= 3.0 and _MIN_RATE <= slope <= _MAX_RATE
        if self._off_line >= 2 and plausible:
            # The second report in a row off the old line, and in step with the first.
            self._off_line = 0
            self._run.clear()
            self._run.extend((last, report))
            self.rate, self._rate_known = slope, True
            self._learn(elapsed)
            return
        self._restart_run(report)
        if self._off_line >= _MAX_CONFLICTS:
            self.state = WAITING

    def _while_still(self, last: _Report, report: _Report) -> None:
        """The first news after a pause, a silence or the start."""
        elapsed = report.at - last.at
        moved = report.position - last.position
        self._off_line = 0
        self._restart_run(report)
        if abs(moved) < _STILL:
            self.state = PAUSED
            return
        if elapsed <= 0 or moved < 0:
            return
        if self._steady_rhythm() and elapsed > self._patience() and moved > self.rate * self._unheard():
            # A seek: playing this far would have been heard on the way. A player that reports
            # less often from now on is known by its next report.
            self._intervals.clear()
            return
        slope = moved / elapsed
        # Playing all along since the last report, or only resumed just now. A longer step
        # is a seek, which a paused player reports too.
        playing_since = _MIN_RATE <= slope <= _MAX_RATE and elapsed <= _MAX_PATIENCE
        if not playing_since and moved > _MAX_RATE * min(elapsed, _DEFAULT_PATIENCE) + _ON_LINE:
            return
        self.state = PLAYING
        if slope >= _MIN_RATE and elapsed >= 3.0 and not self._rate_known:
            self.rate = slope
            self._run.appendleft(last)
        if abs(slope - self.rate) <= 0.1 * self.rate:
            self._learn(elapsed)

    def _learn(self, elapsed: float) -> None:
        """Add to the rhythm, unless a report in between may have been missed."""
        if self._blind < _SHORTEST_RHYTHM:
            self._intervals.append(elapsed)

    def _pause(self, report: _Report) -> None:
        self.state = PAUSED
        self._off_line = 0
        self._restart_run(report)

    def _restart_run(self, report: _Report) -> None:
        self._run.clear()
        self._run.append(report)

    def _expected(self, now: float) -> float:
        return self._last_on_line() + self.rate * (now - self._run[-1].at)

    def _last_on_line(self) -> float:
        """The line's own value at the last report: it averages the reports' jitter."""
        if len(self._run) < 3:
            return self._run[-1].position
        mean_at = sum(r.at for r in self._run) / len(self._run)
        mean_position = sum(r.position for r in self._run) / len(self._run)
        return mean_position + self.rate * (self._run[-1].at - mean_at)

    def _fit(self) -> None:
        """Least-squares speed over the current run."""
        if len(self._run) < 2 or self._run[-1].at - self._run[0].at < 3.0:
            return
        mean_at = sum(r.at for r in self._run) / len(self._run)
        mean_position = sum(r.position for r in self._run) / len(self._run)
        spread = sum((r.at - mean_at) ** 2 for r in self._run)
        slope = sum((r.at - mean_at) * (r.position - mean_position) for r in self._run) / spread
        if _MIN_RATE <= slope <= _MAX_RATE:
            self.rate, self._rate_known = slope, True

    def _patience(self) -> float:
        if not self._intervals:
            return _DEFAULT_PATIENCE
        if self._steady_rhythm():
            return max(self._intervals) * 1.25 + 1.5
        return min(max(self._intervals) * 1.5 + 2.0, _MAX_PATIENCE)

    def _unheard(self) -> float:
        """How long a player with a steady rhythm can have played since its last report."""
        if self.state == PAUSED:
            return self._patience()
        # The pause itself went unreported, so it came up to one report later, and Audiobookshelf's
        # web player takes twice as long as usual for its first report.
        return 3 * max(self._intervals) + _ON_LINE

    def _steady_rhythm(self) -> bool:
        return len(self._intervals) >= 2 and max(self._intervals) <= min(_QUICK_RHYTHM, min(self._intervals) * 1.3)

    def _came_early(self, elapsed: float) -> bool:
        """A player with a steady rhythm only reports early to say it was paused."""
        steady = self._steady_rhythm()
        if len(self._intervals) < 3 and not steady:
            return False
        recent = list(self._intervals)[-3:]
        like_clockwork = len(self._intervals) == 5 and max(self._intervals) <= min(self._intervals) * 1.01
        share = 0.9 if like_clockwork else 0.8 if steady else 0.7
        return max(recent) <= min(recent) * 1.3 and elapsed < min(recent) * share

    def _sample_time(self, sampled_at: Optional[float], now: float, previous_look: Optional[float]) -> float:
        """When a report was made, on the player's clock, noting how far off that clock is.

        A report cannot arrive before it was made, and one seen appearing between two
        looks arrived after the earlier one. That brackets how far the clocks are
        apart. A slow upload widens the bracket too, so the player's clock is taken as
        right unless the bracket rules that out.
        """
        if sampled_at is None:
            return now if previous_look is None else (now + previous_look) / 2
        self._clock_high.append(now - sampled_at)
        if previous_look is not None:
            self._clock_low.append(previous_look - sampled_at)
        high = min(self._clock_high)
        if high >= 0 and (not self._clock_low or min(self._clock_low) <= _SLOW_UPLOAD):
            self._clock_offset = 0.0
        else:
            low = min(max(self._clock_low, default=high), high)
            self._clock_offset = (low + high) / 2
        return sampled_at
