"""Audiobook players in virtual time, to measure the Follow Mode tracker against the truth.

The report rhythms are the ones read from the players' own source: BookOrbit's web
player, Audiobookshelf's web and phone apps, Absorb, and a slow app that reports
every 35 to 105 seconds, as BookOrbit's phone app does in practice. Apogee's was
measured while it played.
"""
import random
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple

from src.services.playback_tracker import PAUSED, PLAYING, PlaybackTracker

START = 1_800_000_000.0


@dataclass
class Profile:
    """How one player reports. ``interval`` gives the seconds of playing until its next report."""

    interval: Callable[[random.Random, int], float]
    reports_pause: bool = True
    reports_seek: bool = False
    whole_seconds: bool = False
    clock_error: float = 0.0
    delay: Tuple[float, float] = (0.05, 0.3)


BOOKORBIT_WEB = Profile(lambda rng, n: 5.25)
ABS_WEB = Profile(lambda rng, n: 20.0 if n == 0 else 10.0, reports_pause=False)
ABS_PHONE = Profile(lambda rng, n: 15.0)
ABSORB = Profile(lambda rng, n: rng.uniform(20.0, 25.0))
# Saves after every ten seconds of the book it has played, looking about every 0.7 s (at 1.5x).
APOGEE = Profile(lambda rng, n: rng.choice((6.67, 7.33)))
SLOW_APP = Profile(lambda rng, n: rng.uniform(35.0, 105.0))
PROFILES = {"bookorbit_web": BOOKORBIT_WEB, "abs_web": ABS_WEB, "abs_phone": ABS_PHONE,
            "absorb": ABSORB, "apogee": APOGEE, "slow_app": SLOW_APP}


@dataclass
class Sample:
    at: float
    truth: float
    truth_playing: bool
    state: str
    position: Optional[float]

    @property
    def error(self) -> Optional[float]:
        """Seconds the estimate is ahead of the narration."""
        return None if self.position is None else self.position - self.truth


@dataclass
class Run:
    samples: List[Sample] = field(default_factory=list)

    def between(self, start: float, end: float) -> List[Sample]:
        return [s for s in self.samples if start <= s.at < end]

    def share_within(self, seconds: float, start: float, end: float) -> float:
        """Share of the time playing that the estimate was moving and this close to the truth."""
        playing = [s for s in self.between(start, end) if s.truth_playing]
        good = [s for s in playing if s.state == PLAYING and abs(s.error) <= seconds]
        return len(good) / len(playing)

    def worst_moving_error(self, start: float, end: float) -> float:
        return max((abs(s.error) for s in self.between(start, end) if s.state == PLAYING), default=0.0)

    def settled_after(self, moment: float, seconds: float = 1.0, hold: float = 10.0) -> float:
        """Seconds after ``moment`` until the estimate is right and stays right for ``hold``."""
        good_since = None
        for sample in self.samples:
            if sample.at < moment:
                continue
            right = (abs(sample.error or 0.0) <= seconds if sample.position is not None else False) and (
                (sample.state == PLAYING) == sample.truth_playing)
            if not right:
                good_since = None
            elif good_since is None:
                good_since = sample.at
            elif sample.at - good_since >= hold:
                return good_since - moment
        return float("inf")


def simulate(profile: Profile, events: List[Tuple[float, str, float]], length: float, *, seed: int = 1,
             position: float = 1000.0, rate: float = 1.0, playing: bool = True, look_every: float = 1.0,
             tracker: Optional[PlaybackTracker] = None, outage: Tuple[float, float] = (0.0, 0.0),
             first_look: float = 0.0) -> Run:
    """Play ``events`` (seconds, "play" | "pause" | "seek" | "speed" | "lost_pause", value) for ``length`` seconds.

    The tracker looks at the service every ``look_every`` seconds, except during ``outage``.
    """
    rng = random.Random(seed)
    tracker = tracker or PlaybackTracker()
    pending = sorted(events)
    step = 0.05
    count = 0
    until_report = profile.interval(rng, count) * rng.uniform(0.1, 1.0)
    stored = (position, START + profile.clock_error)
    in_flight: List[Tuple[float, Tuple[float, float]]] = []
    next_look = first_look
    run = Run()

    def report(t: float) -> None:
        value = float(int(position)) if profile.whole_seconds else position
        in_flight.append((t + rng.uniform(*profile.delay), (value, START + t + profile.clock_error)))

    for tick in range(int(length / step)):
        t = tick * step
        while pending and pending[0][0] <= t:
            _, kind, value = pending.pop(0)
            if kind == "play":
                playing = True
            elif kind in ("pause", "lost_pause"):
                if playing and kind == "pause" and profile.reports_pause:
                    report(t)
                playing = False
                count, until_report = 0, profile.interval(rng, 0)
            elif kind == "seek":
                position += value
                if profile.reports_seek:
                    report(t)
            elif kind == "speed":
                rate = value
        if playing:
            position += rate * step
            until_report -= step
            if until_report <= 0:
                report(t)
                count += 1
                until_report = profile.interval(rng, count)
        for item in [item for item in in_flight if item[0] <= t]:
            in_flight.remove(item)
            stored = item[1]
        if t >= next_look:
            next_look += look_every
            if not outage[0] <= t < outage[1]:
                tracker.observe(stored[0], stored[1], START + t)
        if tick % 5 == 0:
            guess = tracker.estimate(START + t)
            run.samples.append(Sample(t, position, playing, guess.state, guess.position))
    return run


__all__ = ["PAUSED", "PLAYING", "PROFILES", "Profile", "Run", "START", "simulate"]
