"""Where an audiobook is playing right now, worked out from a player's occasional reports.

A phone app tells Audiobookshelf where it is now and then, never "playing", "paused" or the
speed. A reader that wants to follow the narration live (turn its pages, mark the sentence
being read) needs all three, continuously. This module infers them. It has no I/O and no clock
of its own: every call is given the time, so it runs offline in tests.

There are two parts. PlaybackEstimator is general: it keeps a line through the reports it
is given and works for any player that reports on a timer. AbsorbReportSorter is not: it
holds what one app is known to do, and tells the estimator which reports are the timer and
which are a pause. A player with other habits needs its own sorter (or none: Playback(sorter=
None) uses the estimator's own, slower, rules).

AbsorbReportSorter is written against Absorb 1.16 on iOS with Audiobookshelf 3.0.1,
from captures of its traffic. These are observations, not anything either project promises:

  * while playing: a report when the position crosses a multiple of 5 s and the interval has
    passed since the last one: 20 s on Wi-Fi, 60 s on mobile data. It reaches Audiobookshelf as
    a session POST and a progress PATCH, and is announced once on the live socket.
  * pause: a report at once, wherever the audio is (whole seconds), sometimes followed by a
    second copy rounded down to 5 s. The live socket does not announce it; the stored progress
    shows it.
  * play: nothing. Skips and speed changes: nothing. They show in the next timed report.

So a report that is not on a 5 s mark, or comes sooner than the timer allows, is the pause
(AbsorbReportSorter), and a line through the timed reports gives position and speed between them
(PlaybackEstimator).
"""

from typing import Callable, List, Optional, Tuple

# ---------------------------------------------------------------------------- sorting reports

ABSORB_WIFI_INTERVAL = 20.0       # seconds between Absorb's timed reports on Wi-Fi
ABSORB_MOBILE_INTERVAL = 60.0     # ... and on mobile data
ABSORB_MARK_SECONDS = 5.0         # its timed reports carry a position on a multiple of this


def on_absorb_mark(cur: float) -> bool:
    """Whether a position sits on one of the marks Absorb's timer reports at."""
    return abs(cur / ABSORB_MARK_SECONDS - round(cur / ABSORB_MARK_SECONDS)) < 0.004


class AbsorbReportSorter:
    """Sorts one book's position reports from Absorb into "timed" (still playing) and "pause"."""

    def __init__(self) -> None:
        self.last: Optional[Tuple[float, float, str]] = None   # (time, position, kind) last passed on
        self.every: float = ABSORB_WIFI_INTERVAL                # the app's report interval

    def paused(self, cur: float, now: float) -> None:
        """A pause learned some other way; the next timed report is judged from here."""
        self.last = (now, cur, "pause")

    def report(self, cur: float, now: float) -> Optional[str]:
        """A position report. Returns "timed", "pause", or None for a copy of one already seen."""
        last = self.last
        tick = on_absorb_mark(cur)
        early = False
        if last:
            dt = now - last[0]
            same = abs(cur - last[1]) < 0.5
            if same and dt < 2.0:
                return None       # the other half of the same report
            if same and tick and last[2] == "timed" and dt < 30.0:
                return None       # a late copy: the audio cannot still be where it was
            if last[2] == "pause" and dt < 3.0 and tick and last[1] - 5.0 <= cur < last[1] - 0.01:
                return None       # the pause again, rounded down: keep the exact one
            if last[2] == "timed":
                if tick and self.every > ABSORB_WIFI_INTERVAL and 19.0 <= dt <= 31.0:
                    self.every = ABSORB_WIFI_INTERVAL      # back on Wi-Fi
                elif tick and 50.0 <= dt <= 75.0 and 0.4 <= (cur - last[1]) / dt <= 3.6:
                    self.every = ABSORB_MOBILE_INTERVAL    # played straight through a full minute
                # too soon after the last timed report to be the timer again. A pause in between
                # does not count: the timer fires at the next 5 s mark once play resumes.
                early = dt < self.every - 1.0
        if tick and early and last[2] == "timed" and 0.0 < cur - last[1] <= 3.6 * dt + 5.0:
            # On a 5 s mark, moved on as if still playing, but too soon for the timer. The app
            # sometimes sends half of a timed report several seconds late, with the mark the
            # audio has reached since. It could also be a pause that happens to sit on a mark;
            # that one is found when the next timed report fails to come. Taking it for a
            # pause would freeze a follower while the audio plays on, which is worse.
            return None
        kind = "timed" if (tick and not early) else "pause"
        self.last = (now, cur, kind)
        return kind


# ---------------------------------------------------------------------------- the estimate
#
# feed(timed=True) and pause() take reports a sorter has sorted. feed() without `timed`
# also works on its own, for a player whose habits are not known:
#
#   * a report on schedule, at the expected position      -> still playing; refine speed/position
#   * a report early (off schedule), at the expected spot -> the user paused right now
#   * a report at an unexpected position while playing    -> a skip; carry on from there
#   * while paused: position moved on                     -> playing again (started a moment ago)
#   * while paused: same position again                   -> probably "play" pressed; start
#                                                            tentatively, stop if no report follows
#   * no report for longer than the schedule allows       -> paused (fallback)

RATE_MIN, RATE_MAX = 0.4, 3.6


def snap_rate(rate: float) -> float:
    """Players offer speeds in steps of 0.05; settle on the step when the estimate is close."""
    near = round(rate * 20) / 20.0
    return near if abs(near - rate) < 0.03 else round(rate, 3)


class PlaybackEstimator:
    """Turns sorted reports into "playing at this second, at this speed" for any moment."""

    def __init__(self, rate: float = 1.0, rate_known: bool = False,
                 log: Optional[Callable[..., None]] = None) -> None:
        self.rate = rate
        self.rate_known = rate_known     # learned from real reports (now or in an earlier session)
        self.moving = False
        self.tentative_until = None      # set while a "play" guess is unconfirmed
        self.t = None                    # best audio position at time `at`
        self.at = 0.0
        self.raw = None                  # (time, position) of the last report as received
        self.run = []                    # reports of the current uninterrupted stretch
        self.gaps = []                   # recent gaps between on-schedule reports
        self.whole = True                # reports so far were all whole seconds
        self.cand = None                 # speed suggested by the last "unexpected" report
        self.paused_pos = None
        self.after_skip = False
        self.sched_alt = None
        self.play_at = None
        self.sched_at = 0.0              # time of the last report that was on the timer
        self.report_every = 20.0         # the player's report interval (Absorb: 20 s, 60 s on mobile data)
        self.paused_at = None            # when the player's own pause report came (None: not seen)
        self.log = log or (lambda *a: None)

    # ---- schedule knowledge
    # The app reports on a timer, so gaps between scheduled reports repeat (20 s, 25 s, ...).
    # A report that lines up with the position but not with the timer is the pause report.
    def min_gap(self) -> float:
        return min(self.gaps) if len(self.gaps) >= 2 else 18.0

    def max_gap(self) -> float:
        return max(self.gaps + [self.report_every + 10.0])

    def on_schedule(self, gap: float) -> bool:
        # Only "earlier than the timer ever fires" is safe to call a pause: taking a late
        # scheduled report for a pause would freeze the page while the audio plays on.
        # The timer's gaps vary (20 s, 25 s, ...), so "early" means well under the shortest seen.
        return gap >= 0.7 * min(self.gaps + [20.0])

    # ---- estimate
    def playing(self, now: float) -> bool:
        if not self.moving:
            return False
        if self.tentative_until is not None:
            return now < self.tentative_until
        return (now - self.sched_at) < self.max_gap() + 2.5

    def position(self, now: float) -> Optional[float]:
        if self.t is None:
            return None
        return self.t + (now - self.at) * self.rate if self.playing(now) else self.t

    def expire(self, now: float) -> bool:
        """Call regularly: settles the state once a guess has run out. True if something changed."""
        if self.moving and not self.playing(now):
            self.moving = False
            if self.raw:
                self.t, self.at = self._floor_fix(self.raw[1], False), self.raw[0]
            self.tentative_until = None
            self.run = []
            self.log("no report in time -> paused at %.1f" % (self.t or 0))
            return True
        return False

    # ---- internals
    def _floor_fix(self, cur: float, moving: bool) -> float:
        # whole-second reports are cut off, not rounded: on average the truth is half a second on
        return cur + 0.5 if (self.whole and moving) else cur

    def _fit(self) -> None:
        n = len(self.run)
        if n < 3:
            return None
        mx = sum(x for x, _ in self.run) / n
        my = sum(y for _, y in self.run) / n
        sxx = sum((x - mx) ** 2 for x, _ in self.run)
        if sxx <= 0:
            return None
        slope = sum((x - mx) * (y - my) for x, y in self.run) / sxx
        return slope, my - slope * mx

    def _anchor(self, cur: float, when: float) -> None:
        """Set the estimate from the current run (line fit when there is enough of it)."""
        self.at = when
        self.t = self._floor_fix(cur, self.moving)
        fit = self._fit()
        if fit and RATE_MIN <= fit[0] <= RATE_MAX:
            self.rate = snap_rate(fit[0])
            self.rate_known = True
            fitted = fit[0] * when + fit[1]
            if abs(fitted - cur) < 1.5:
                self.t = self._floor_fix(fitted, self.moving)

    # ---- input
    def seed(self, cur: float, when: float) -> None:
        """Position known from the server before any live report (not evidence of playing)."""
        self.raw = (when, cur)
        self.t, self.at = cur, when
        self.paused_pos = cur
        self.paused_at = when            # the server's "last updated" is when it was paused
        if cur != int(cur):
            self.whole = False

    def pause(self, cur: float, when: float) -> bool:
        """The player's own "stopped here" report."""
        if cur != int(cur):
            self.whole = False
        was = self.moving
        self.moving, self.run, self.tentative_until = False, [], None
        self.raw = (when, cur)
        self.t, self.at = self._floor_fix(cur, was), when
        self.paused_pos = cur
        self.paused_at = when
        self.log("pause report at %.1f" % cur)
        return True

    def feed(self, cur: float, when: float, timed: bool = False) -> bool:
        """A live report. timed=True: known to be the player's periodic report (still playing).
        Returns True when the estimate changed."""
        if cur != int(cur):
            self.whole = False
        if self.raw is None:
            self.seed(cur, when)
            self.log("first report %.1f" % cur)
            return True
        dw, da = when - self.raw[0], cur - self.raw[1]
        if dw < 3.0 and abs(da) < 1.5 * max(1.0, self.rate):
            self.raw = (self.raw[0], max(cur, self.raw[1])) if self.moving else (self.raw[0], cur)
            return False                                   # same event reported twice
        was_tentative = self.tentative_until is not None
        self.tentative_until = None

        if self.moving:
            expected = self.rate * dw
            tol = max(2.0, 0.07 * expected)
            if was_tentative:
                # the "play" guess: any forward movement confirms it and tells us the speed
                early = (not timed) and self.play_at is not None and not self.on_schedule(when - self.play_at)
                if abs(da) < 1.5 and dw >= 3:
                    self.moving, self.run = False, []
                    note = "play guess wrong -> paused"
                elif early and da > 0 and (abs(da - expected) <= tol or
                                           (not self.rate_known and RATE_MIN <= da / dw <= RATE_MAX)):
                    # moved on as it should, but reported before the timer could fire: paused again
                    if not self.rate_known and dw >= 8:
                        self.rate, self.rate_known = snap_rate(da / dw), True
                    self.moving, self.run = False, []
                    note = "off the timer -> paused"
                elif da <= 0 or not (RATE_MIN <= da / dw <= RATE_MAX) or (early and self.rate_known):
                    # somewhere unexpected: a skip, still playing as far as we know
                    self.tentative_until = when + self.max_gap() + 2.5
                    self.run = [(when, cur)]
                    self.after_skip = True
                    note = "skip"
                elif da > 0 and RATE_MIN <= da / dw <= RATE_MAX:
                    if not self.rate_known or abs(da - expected) > tol:
                        self.rate, self.rate_known = snap_rate(da / dw), True
                    self.run = [(when, cur)]
                    if self.play_at is not None and when - self.play_at >= 13:
                        self.gaps = (self.gaps + [when - self.play_at])[-8:]
                    self.sched_at = when
                    note = "play confirmed"
                else:
                    self.moving, self.run = False, []
                    note = "play guess wrong -> paused"
            elif abs(da - expected) <= tol:
                gap = when - self.sched_at
                alt = when - self.sched_alt if self.sched_alt is not None else None
                if alt is not None and self.on_schedule(alt) and alt <= self.max_gap() + 2.5:
                    gap = alt
                if timed or self.on_schedule(gap):
                    self.run = (self.run + [(when, cur)])[-10:]
                    if gap < 35.0 and self.report_every > 20.0:
                        self.report_every, self.gaps = 20.0, []     # back to the short interval
                    self.gaps = (self.gaps + [gap])[-8:]
                    self.sched_at, self.sched_alt = when, None
                    self.after_skip = False
                    note = "on schedule"
                else:
                    self.moving, self.run = False, []
                    note = "off the timer -> paused"
            else:
                # Not where expected. Usually a skip (the app reports it at once): carry on from
                # the new place at the same speed. If the very next report is off again, the
                # speed itself was changed: take the speed that report implies.
                implied = da / dw if dw > 0 else 0
                if self.after_skip and dw >= 10 and RATE_MIN <= implied <= RATE_MAX:
                    self.rate, self.rate_known = snap_rate(implied), True
                    self.after_skip = False
                    note = "new speed"
                elif not self.rate_known and dw >= 10 and RATE_MIN <= implied <= RATE_MAX:
                    self.rate, self.rate_known = snap_rate(implied), True
                    note = "speed learned"
                else:
                    self.after_skip = True
                    note = "skip"
                self.run = [(when, cur)]
                if self.on_schedule(when - self.sched_at):
                    # could have been the timer's own report (speed change) or the user's skip:
                    # keep both possibilities for judging the next report
                    self.sched_alt, self.sched_at = self.sched_at, when
        else:
            if abs(da) < 1.5:
                # same place as when it stopped: most likely "play" was just pressed
                self.moving = True
                self.tentative_until = when + self.max_gap() + 2.5
                self.play_at = when                         # the app's timer starts with playback
                self.sched_at = when
                self.run = [(when, cur)]
                note = "same position -> assuming play"
            elif da > 0 and (da / max(dw, 0.001)) <= RATE_MAX:
                # it moved on while we thought it paused: playing, since da/rate seconds ago
                self.moving = True
                if 45.0 <= dw <= 75.0 and abs(da - self.rate * dw) <= max(2.0, 0.07 * self.rate * dw) \
                        and self.report_every < 60.0:
                    # it played straight through a gap we took for a pause: the app is on its
                    # long interval (mobile data)
                    self.report_every, self.gaps = 60.0, []
                self.tentative_until = when + self.max_gap() + 2.5
                self.play_at = None
                self.sched_at = when
                self.run = [(when, cur)]
                note = "moved on -> assuming playing"
                # Play may have been pressed at any moment since the last report, so the movement
                # is only a lower bound on the speed: it can show the speed went up, never down.
                implied = da / dw
                if dw >= 10 and RATE_MIN <= implied <= RATE_MAX and \
                        da - self.rate * dw > max(2.0, 0.07 * self.rate * dw):
                    self.rate, self.rate_known = snap_rate(implied), True
                    note += " at a new speed"
            elif timed:
                # the app's timer only runs while it plays: wherever this is, it is playing there
                self.moving = True
                self.tentative_until = when + self.max_gap() + 2.5
                self.play_at = None
                self.sched_at = when
                self.run = [(when, cur)]
                note = "timer report from a new place -> playing"
            else:
                self.run = []
                note = "moved while paused"                # scrubbed without playing
        self.raw = (when, cur)
        self._anchor(cur, when)
        if not self.moving:
            self.paused_pos = cur
        self.log("report cur=%.1f dw=%.1f da=%.1f rate=%.3f %s" % (cur, dw, da, self.rate, note))
        return True


# ---------------------------------------------------------------------------- one book, one listener

class Playback:
    """One listener's playback of one book: reports in, "where is it now" out.

    ``rev`` goes up whenever the answer changes in a way a follower cannot work out by itself
    (play, pause, skip, a new speed, a correction), so a client can ask to be told only then.
    """

    _DEFAULT = object()

    def __init__(self, rate: float = 1.0, rate_known: bool = False, sorter: object = _DEFAULT) -> None:
        # The sorter holds what is known of the player app. None: nothing is known, and the
        # estimator's own rules decide what each report means.
        self.sorter: Optional[AbsorbReportSorter] = AbsorbReportSorter() if sorter is self._DEFAULT else sorter
        self.estimator = PlaybackEstimator(rate=rate, rate_known=rate_known)
        self.rev = 0

    def seed(self, cur: float, when: float) -> None:
        """The stored position, before any live report: where it was left, not playing."""
        self.estimator.seed(cur, when)
        self.rev += 1

    def report(self, cur: float, now: float) -> bool:
        """A position the player reported, by whichever road it came (the same report may
        come by more than one). True when the estimate changed."""
        est = self.estimator
        if self.sorter is None:
            changed = est.feed(cur, now)
            if changed:
                self.rev += 1
            return changed
        kind = self.sorter.report(cur, now)
        if kind is None:
            return False
        if est.report_every != self.sorter.every:
            est.report_every, est.gaps = self.sorter.every, []
        if kind == "pause":
            changed = est.pause(cur, now)
        else:
            est.whole = False             # timed positions are exact, not cut to the second
            changed = est.feed(cur, now, timed=True)
        if changed:
            self.rev += 1
        return changed

    def tick(self, now: float) -> bool:
        """Call now and then: settles "no report came when one was due" into paused."""
        if self.estimator.expire(now):
            self.rev += 1
            return True
        return False

    def playing(self, now: float) -> bool:
        return self.estimator.playing(now)

    def snapshot(self, now: float) -> dict:
        """The estimate at ``now``. While playing, the position at a later moment t is
        ``position + (t - now) * rate``."""
        est = self.estimator
        playing = est.playing(now)
        position = est.position(now)
        return {
            "rev": self.rev,
            "playing": playing,
            "position": None if position is None else round(position, 2),
            "rate": est.rate,
            # for diagnosis; a follower needs only the four above
            "rate_known": est.rate_known,
            "report_interval": est.report_every,
        }
