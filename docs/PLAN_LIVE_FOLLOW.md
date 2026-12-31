# Live Audiobook Follow Mode

A reader listens to an audiobook on a phone or in a browser, opens the matching EPUB in
KOReader and turns on **Follow audiobook** in Bridge Sync. The reader marks the sentence being
narrated and turns the pages. BookOrbit and Audiobookshelf are the two playback sources.

Inspired by [BookFollow](https://github.com/ratherDashing/bookfollow) (MIT), read at commit
`17fd36b`. No code was copied.

## Core rule

Live playback is for showing only. An estimated position never becomes progress: it is not
written to the database or a service, does not start a sync, cannot lead one, and marks nothing
finished. Pages turned by following are not the reader's, so the device sends no progress,
statistics or reading session for them.

## What the evidence said

### BookFollow

| Does well | Not usable here |
|---|---|
| The device counts on by itself between updates, so the mark moves smoothly on few network messages | Estimated page turns reach KOReader's own progress sync and statistics |
| Sends a window of `(second, place)` pairs instead of one position | No login on its server, no idea of which user is listening |
| Splits a sentence at a page break by text length | Extra container with direct access to BookBridge's database |
| Paints through a view module and stops on suspend and close | An nginx tap and ABS sockets for prompt events; BookOrbit unsupported |

### What the players report

Measured from their source code (BookOrbit 3.14.0, Audiobookshelf 3.0.1) and from report times
in this install.

| Player | Position every | On pause | Speed / play events |
|---|---|---|---|
| BookOrbit web | 5.25 s | at once | none |
| BookOrbit phone app | about 35–105 s | unknown | none |
| Apogee with BookOrbit | 6–7 s | at once, 2 of 3 | none |
| ABS web | 20 s, then 10 s | nothing | none |
| ABS Android / iOS | 15 s | at once | none |
| Absorb | 20–25 s | at once | none |

No player says how fast it plays or that it started. Both have to be worked out from two or more
positions and the player's own timestamps. ABS stamps with the server's clock, BookOrbit with
the client's, which may be wrong by seconds, so positions are only compared on one player's own
clock.

### Alignment

Compared on a book that has both a lexical and a CTC map. Between two anchors:

| Anchor gap | Positions within 1 s | Within 2 s |
|---|---|---|
| up to 10 s | 98% (p99 1.18 s) | |
| 10–20 s | 80% | 96% |
| over 20 s | 69% | |

Changed 2026-12-31 (#735): a gap of 20 to 300 s is trusted too where its text runs at 0.7 to 1.4 times the
book's usual pace. Interpolated between CTC anchors of this install's books that far apart, 98% of positions are
within 5 s at 60 s and 97% within 10 s at 300 s. At any other pace text is not narrated or audio is not in the
book; that holds for most wide gaps here (17 of 60 between 60 and 120 s pass).

Other sentences next to a gap over 20 s are left out: nothing is marked there and the page
stays put. All 44 aligned books of this install give a timeline in 0.3–4.3 s that covers about
94–98% of the audio (one lexical book only 33%, one 87%).

## Architecture

```
player → BookOrbit / ABS → [look, once a second while a reader asks] → PlaybackTracker
                                                                            │ estimate
EPUB + alignment map → FollowTimeline ── window ──→ GET …/follow (long poll) ┘
                                                          │
                       KOReader: child process → pipe → own clock → mark + page turn
```

| Part | File | Job |
|---|---|---|
| Tracker | `src/services/playback_tracker.py` | Pure. Positions in, `playing / paused / waiting` + position + speed out |
| Timeline | `src/services/follow_timeline.py` | Pure. Sentences with start, end and KOReader pointers |
| Service | `src/services/live_follow.py` | One thread per (user, book) while asked; wakes waiting requests; caches 3 timelines |
| Route | `src/api/kosync_server.py`, `GET /device-sync/books/<id>/follow` | Device login + claim check, then a long poll of up to 25 s |
| Own clients | `src/services/user_client_registry.py`, `new_clients` | A private client bundle |
| Reader | `plugins/bridgesync.koplugin/bridge_follow.lua` | Connection, clock, mark, page turns, progress protection |

Decisions worth knowing:

- **Private clients.** BookOrbit's client remembers the revision it last read and uses it to
  notice that somebody else moved the book before its next write. Reading every second through
  the shared client would refresh that memory and weaken the check, so Follow Mode has its own.
- **Only confirmed playback turns pages.** A position alone is where the audiobook was left, so in
  `waiting` the reader stays where they are. A pause counts once playback has been heard, so a jump made
  while paused is followed. **Go to the narration** is the reader's own request and works in any state.
- **Own writes.** When a sync moves the player, that position is recognised through the write
  tracker: by the moment BookOrbit stores with it, by percentage and time for Audiobookshelf. It moves
  the book, but it is no news of the player: the state is `waiting` until that reports again.
- **Silence ends playback for the next report too.** A report that comes after the patience has run out
  is judged like the first one, not like the next step of the old run. If the player is known to report
  every few seconds, a move it could only have made by playing unheard is a seek, not playback.
- **Rhythm is learned only from close looks.** Looks more than about 5 s apart can miss a report, and a
  doubled gap would make the next regular report look like an early one, which means a pause.
- **Zero is a position** when the service says since when. BookOrbit and ABS answer an unstarted book
  with 0 and no time.
- **A source is forgotten** when it is switched off, when the book is linked to another item of it, or when
  the user's BookOrbit or ABS login changes. Its playback would otherwise vouch for a position from somewhere else.
- **The version starts at the clock,** so a reader that kept a version from before a restart gets
  a fresh answer. Nothing about playback survives a restart.
- **The timeline cache key** holds the map's version and the EPUB's path, time and size. A
  re-align or a changed EPUB is picked up at the next request, within 25 s.
- **The wrong copy** is caught twice: the server refuses an EPUB the map was not made for, and
  the device compares sentence lengths and stops after three misses in a row.
- **Protecting progress on the device.** From the first automatic page turn until the reader turns
  a page while the audiobook is not turning them (paused, stopped, no connection, page turning
  off), the plugin holds an anchor: the place from before. The anchor is what gets saved, and
  KOSync pushes and pulls, statistics and Bridge Sync sessions are held back. Turning a page while
  the audiobook plays is looking around, until the fifth one ends following.
- **Whose page turn it was** is read from KOReader's own saved place (`rolling.xpointer`). Page
  numbers change with every font change, the place only by going somewhere.
- **KOReader reloads the book** to finish a font change. The narrated page is what it reopens, so the
  anchor waits in the book's settings meanwhile and survives a crash in between.
- **Two players only.** Grimmory's audio client is left out on purpose: it does not say when a position
  was taken, and its rhythm has not been measured.
- **No setting on the server.** Nothing runs unless a reader asks. Turning it off is not starting it.

### Rejected

| Alternative | Why not |
|---|---|
| Running BookFollow beside BookBridge | Extra container, no login or user scoping, reads the database, sends estimated progress |
| WebSocket or SSE | A new dependency and port, or a held connection KOReader's HTTP library cannot read piecemeal; a long poll reuses TLS, login and proxies as they are |
| Using ABS Socket.IO events for this | Same information at the same moment as a 1 s look, no BookOrbit equivalent |
| Sending one position at a time | A device on slow Wi-Fi would lag; the window lets it carry on through a gap |
| A read-along EPUB with media overlays | Must be generated and delivered; the ordinary EPUB plus the map has the same information |
| Feeding estimates to the sync engine | Breaks the core rule |

## Phases

| Phase | State |
|---|---|
| 0 Investigation | done |
| 1 Tracker and virtual-time simulator (`tests/playback_simulator.py`) | done |
| 2 Timeline | done |
| 3 Authenticated delivery | done |
| 4 Plugin menu, mark, page turns, progress protection | done |
| 5 Accuracy measurements, start/end log lines (rhythm and speed only, no text or positions) | done |
| 6 Later ideas | documented below |

## Results

Tracker, 20 random seeds per case, in virtual time:

| | BookOrbit web | ABS web | ABS phone | Absorb | Slow phone app |
|---|---|---|---|---|---|
| Steady playback 0.75–3x within 1 s | 100% | 100% | 100% | 100% | 82–100% |
| First lock, median (worst) | 7 s (9) | 13 s (20) | 14 s (21) | 18 s (26) | 39 s (98) |
| Speed change settled, median | 12 s | 17 s | 26 s | 39 s | 121 s |
| Seek followed, median | 2 s | 7 s | 10 s | 15 s | 39 s |
| Unreported pause stops after at most | 9.8 s | 16.2 s | 24.2 s | 37.5 s | about 154 s |

A pause the player reports is noticed in about 1 s. One that falls just before a regular report looks
like that report and is noticed from the silence instead: about 1 in 9 pauses with BookOrbit's web
player (10 s) and ABS's phone apps (25 s), 1 in 4 with Absorb. Clocks 8 s off, whole-second positions and slow
uploads are absorbed.

Pointers: 93,314 of 93,314 sentences in ten books select exactly the intended text in KOReader's
own engine (v2026.07.1).

Emulator: KOReader v2026.07.1 without a screen, the real route and service, a simulated
BookOrbit player. Over 600 steady samples the device's idea of the position differed from the
player only by the configured 0.3 s lead, and the marked sentence was the right one in every
sample. Covered: start while paused, play, 3x and 1.5x, pause and resume, seeks both ways, a
sentence across a page break, chapter changes, looking around and returning, five own pages, an open
dialog, font change with KOReader's reload, scroll and two-page mode, suspend and resume,
server gone for 60 s, server restart, map removed while following, close, and a font change with
following on and off. In all of them the only
progress and statistics sent were for pages turned by hand. That was plugin 0.9.34; what 0.9.35
changed (no page turn before playback, a second suspend during the resume) is covered by the Lua tests only.

Live, 2026-12-30, one 200 s run each on the owner's own account and test book. A script sent the
reports at each web player's rhythm to the real servers, and the real route was followed. After the test
the listening positions were put back.

| | BookOrbit 3.14.0 | Audiobookshelf 3.0.1 |
|---|---|---|
| Right after play | 6.5 s | 21.5 s |
| 1x to 1.5x | 9.5 s | 17 s |
| Seek back 60 s | 5 s | 9 s |
| Pause | 1.1 s and 11.5 s | stops after 9–11 s, up to 15 s of audio behind (not reported) |
| Error once right | at most 0.45 s, 0.01 s after a minute | at most 0.35 s |

Not measured live: BookOrbit's phone app, Audiobookshelf's phone apps, Absorb, a real player
instead of a script, and a physical reader.

First try on a physical reader, 2026-12-30: Kobo Libra Colour, plugin 0.9.35, Apogee at 1.46x, 3.5
minutes. Following worked; two faults, both changed in 0.9.36 and the server:

- The screen flashed at every sentence. KOReader's `ui` refresh lets the screen choose how to change
  a dot, and a colour Kobo flashes for a shade of grey. The mark is now a black line refreshed with
  `fast`, which only knows black and white, and only the line is refreshed. Shading stays as a choice.
- A pause ran on for 13 s. The reports came after 7, 7 and 3 s, and an early one counted as a pause only
  once three gaps were known. Two are enough now when they are alike and under 30 s. Apogee's reports
  replayed: 99.6% of the time within 1 s. One pause in three still falls too close to the regular
  report to be told from it and runs on for up to 11 s.

Second Codex review, 2026-12-30, of `9fb2082b`: eight findings, seven fixed in 0.9.37 and the server (reused
BookOrbit revision, own writes by percentage, a skip while paused, no accounts, the mark after
scrolling, missed reports, the first answer after a relink). Apogee's recorded reports still give 99.6% within 1 s.
Left as it is: the first start in a book looks it up while the screen shows "Asking BookBridge…", for at most
10 s, like every other lookup in the plugin.

First try on a Kindle, 2026-12-31: Paperwhite, BookOrbit at 1.5x, two minutes. Following worked. One
fault: at the first page turn the plugin sent the reader's place from before following, and the next sync took it
for a move and put the audiobook back about 20 s. The app kept playing and saved over it. Since 0.9.38 that place
is only kept on the device.

Usability review, 2026-12-31, changed in 0.9.39: a standstill is explained by a short message once it has lasted 10 s (a lost
connection at once, missing text once per start) and by the first line of the menu; stopping says how to read on from the
narrated page; **Go to the narration** answers when no text matches; one choice for the mark; "late" instead of negative
"early". KOReader cuts a notification off at the edge of the screen, at about 60 characters, so the texts are shorter than that. Codex's review of it: a request that can't be answered is dropped
instead of turning a page later, the text for silence no longer claims that nothing plays, and having the mark and the page
turns both off is pointed out.

PRs #735 and #736, 2026-12-31, plugin 0.9.41, from an afternoon with a Kindle and Absorb: a phone's times on an
Audiobookshelf server that is not on UTC, our own ebook write no longer taken for a pause, the last speed kept, cut-off
speech, **Audiobook time here**, and keeping the device awake by counting as a touch. `pause_auto_suspend` made KOReader's
autosuspend plugin on a Kindle reschedule its check without a delay after 15 minutes without a touch (read in its source,
v2026.07.1). Changed on top: a lower speed read as a pause at every other report for good; Absorb's 5-second marks hold on
iOS only (Android looks once a second); wide gaps only at the book's pace; times shown plain and divided by the speed. Codex's review of that: a guessed pause is
taken back when the next stretch runs just as fast (slow reports, a new rhythm, whole seconds and a wrong remembered speed
all got stuck before); a report hours old starts nothing; everything learned about a player goes with its login and item;
chapters are read with the reader's own login each time; a place without a time says so. Kept: the lookup for **Audiobook
time here** runs in the reader's own process (up to 10 s, with a message), because each fork copies the reader's memory.

## Known limits

- Accuracy is the alignment's. A CTC map follows well; a sparse lexical map marks only parts.
- A player that reports rarely reacts late (Apogee does not, see `PLAN_BOOKORBIT_EVENTS.md`): with BookOrbit's phone app a seek or speed change can take
  one or two minutes, and a pause it does not report goes unnoticed for up to about 2.5 minutes.
- The first seconds after play can be up to 2 s off, until a second report has arrived.
- EPUB in KOReader only. Audio from Storyteller, Grimmory and other services is not followed.
- The device stays awake and on Wi-Fi while it follows.

## Rollback

Plugin: don't start following, or install 0.9.33. Server: remove the route; older plugins never
call it, and a plugin that gets `404` says the book can't be followed. No migration, no setting,
no stored data.

## Device checklist

1. Mark and page turns on e-ink: no flash with 0.9.39 on a colour Kobo, no line left behind, also after
   scrolling.
2. A gesture set to **Follow audiobook**, and one to an option (General, next to the syncs).
3. Wi-Fi off and on while following; sleep cover closed and opened.
4. One hour of following: battery use, no sleep in between.
5. Close the book while following, open it again: it opens where it was before following.
6. Start following while nothing plays: the page stays, and turns once the audiobook plays.
7. Listening position in BookOrbit / Audiobookshelf unchanged by any of this.
8. The short messages (pause for 10 s, stop following) are readable, not cut off, and don't disturb.

## Phase 6, later

| Idea | Feasibility |
|---|---|
| "Now listening" on the dashboard | Easy: `LiveFollowService` has it, but it would have to look at players without a reader asking |
| Jump to the narration once, without following | Easy: one request with `hold=0` and a page turn; would have to count as the reader's own move |
| More audio services (Storyteller, Grimmory) | Any audio sync client that returns `ts` and `service_updated_at` works; their rhythm has to be measured first |
| Web reader with the text marked | The word map (`docs/device-api.md`) already has the positions; the reader itself is the work |
| Controlling the player from the reader | Neither player offers remote control today |
