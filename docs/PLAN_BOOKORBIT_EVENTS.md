# BookOrbit events

BookOrbit announces some changes over Socket.IO. BookBridge now listens to them and looks sooner
than its next 10-second check. An announcement is only a hint to look: the position always comes
from BookOrbit's API, and everything after that (own-write check, settling, locks, leader choice)
is unchanged.

## Decision

`/scan` is added to the connection BookBridge already keeps open to BookOrbit for book requests
(`src/services/bookorbit_request_watcher.py`), and `ClientPoller` does the looking. No new
connection, thread, setting or dependency. **The 10-second check stays exactly as it was**,
because BookOrbit announces neither page turns in its web reader nor most audio saves.

| Option | Verdict |
|---|---|
| 1. Leave polling as it is | Works, but every change waits up to 10 s, average 5 s |
| 2. **Announcements make the existing poller look early** | **Chosen.** One owner of the snapshots, retries and settling; events that never come cost nothing |
| 3. A separate listener that starts syncs itself | Second copy of the own-write, settling and mapping rules, and two threads racing over one baseline |
| 4. Events instead of polling, or polling less while connected | Not safe: starting to read in the web reader announces nothing after the first save, and most audio saves announce nothing |
| 5. One connection per namespace | An extra connection and thread for each reader, for nothing: Socket.IO carries several namespaces on one connection |

Option 4 needs the change proposed upstream below.

## What BookOrbit does

Versions: BookOrbit 3.14.0 (`d4463fbc`, installed and in the test instance), socket.io 4.8.4,
engine.io 6.6.13 (protocol 4). BookBridge: python-socketio 5.20.0 in the container.

- **Connection.** Path `/socket.io/`, outside `/api/v1`; websocket and long polling. Ping every
  25 s, timeout 20 s. BookOrbit itself does not support running under a subpath; BookBridge
  follows one if the configured address has it.
- **Login.** Only `auth.token` in the handshake: an API key or a login token. No scope is
  needed. It is checked once, at the handshake, so a revoked key keeps an open connection.
- **Refusal.** BookOrbit accepts the namespace, sends `unauthorized {"reason":"invalid_token"}`
  and closes that namespace. `connect()` does not raise. A reader without request permission is
  refused on `/book-requests` this way and stays connected on `/scan`. `/scan` is asked for first:
  python-socketio closes the connection when the only namespace open so far is refused, which cost
  1 of 100 connections in the other order and none in this one.
- **Unknown namespace.** `connect_error {"message":"Invalid namespace"}`. With python-socketio's
  default `wait=True` that one refusal ends the whole connection, so BookBridge uses `wait=False`.
  If BookOrbit knows neither namespace it closes the connection itself after 45 s (measured), and the
  supervisor waits as after any other lost connection.
- **Rooms.** A connection joins its own account's room by itself. Library rooms have to be asked
  for (`subscribe:library`). BookBridge does not ask: they carry metadata edits and scans.
- **Another account's activity never arrives** (measured with two accounts).

### Payloads on `/scan`

| Event | Payload | Used |
|---|---|---|
| `book:progress-changed` | `{"bookId":1,"progress":20,"source":"koreader"}` (`progress` 0–100; `source` `koreader` or `kobo`) | `bookId` only |
| `books:changed` | none | as "something changed" |
| `scan:progress`, `scan:books:added`, … | library rooms only | no |

`books:changed` comes at once and then at most once a second.

### Which change is announced

S = verified from the deployed source, R = verified through isolated runtime testing.

| Change in BookOrbit | `book:progress-changed` | `books:changed` | Evidence |
|---|---|---|---|
| Web reader: page or chapter | no | no | S, R |
| Web reader: first save, 100%, back to 0, or a save that changes the reading status | no | yes | S, R |
| Web reader: closed | no | no | S |
| KOReader to BookOrbit's own sync server | yes, every push, also for a second file of the book | yes | S, R |
| Kobo, when its bookmark moved | yes | yes | S; not run |
| Audio: first save, another whole percent, 0, finished | no | yes | S, R |
| Audio: a save within the same rounded percent (most of them) | no | no | S, R |
| Audio: pause, seek | no | only if the rounded percent changed | S, R |
| Audio: start of playback, speed | Unsupported: BookOrbit is not told | Unsupported | S |
| BookBridge's own writes | as above | as above; the sender is not left out | S, R |
| Reading status set by hand, progress reset | no | yes | S, R (reset: S) |
| Audio position deleted | no | no | S |
| Title or other metadata edited | no | library rooms only | S, R |
| Library scan, nothing new | no | no | R |
| Library scan, new book | no | once per batch, everyone | R |
| Reading session saved by itself | Unverified | Unverified | |

Verified through upstream source: `main` is 20 commits past 3.14.0 with these files unchanged.

### Differences from the preliminary findings

- BookBridge already had an authenticated BookOrbit connection per reader, for `/book-requests`.
- `book:progress-changed` is not sent for the web reader, although its type lists `web_reader`.
- `books:changed` for audio follows the **rounded** percent: about once per percent, so every six
  minutes in a ten-hour book.
- The 3.14.0 web reader saves with `PUT /api/v1/reading-progress`; the older per-file address
  behaves the same.

## Recently read list

`POST /books/query`, newest `lastReadAt` first, 20 rows, every 10 s per reader while Instant Sync is on.

- Any accepted audio save and any moved ebook position brings the book to the top.
- A row shows the progress of the book's **main** ebook file or its audio, whichever is newer. A
  second file (a PDF next to the EPUB) never shows there. If that book is on top already and its status
  was set by hand, the row does not change at all: the list check cannot see it, the announcement can.
- The list cannot be asked less often without delaying exactly what is not announced: web reading
  and most listening.

## How it works

```
BookOrbit ── /scan ──> BookOrbitRequestWatcher (one supervised connection per reader)
                          │ user id, book id or nothing; no request, no lock held for long
                          ▼
              ClientPoller.bookorbit_changed ──> due in 1 s, at least 5 s after the last look
                          ▼  (poller thread, looks once a second)
              recently read list ──> changed rows + the named book ──> own-write check,
                                       settling ──> sync_cycle(target_abs_id, user_id)
```

- **Nothing in an announcement is trusted.** Only a positive whole `bookId` is taken, and it is
  resolved through that reader's own links. The percentage is never read.
- **One owner.** Socket threads write two small dictionaries under a lock; the poller thread does
  everything else. A failed look keeps the named books for the next one, and looks between ticks do not
  use up the retries of a book whose position could not be read.
- **Bursts.** Announcements wait at least 5 s after the last look. The regular tick handles any
  announcement due on the tick itself, avoiding two reads at the same time.
- **Settling.** With **Wait for Position to Settle** on, an announced move is held like any other
  and syncs after 90 s without movement. A changed row or a newly detected position restarts the
  wait. A repeated notification with unchanged details does not.
- **Small audio steps.** While a player saves every few seconds, steps too small to sync are held and add
  up; see [What it costs](#what-it-costs).
- **Reconnecting.** The supervisor of the request watcher, unchanged: 5 s, doubling to 5 minutes, back
  to 5 s after a connection that lasted a minute. Nothing has to be caught up afterwards, because
  the 10-second check never stopped.
- **Accounts.** Each reader's connection uses their own login. Every 60 s (was 5 minutes)
  connections are closed whose account is gone or switched off, or whose BookOrbit login changed; the
  second case was missed before and kept announcing the old account's requests.

### Own writes and revisions

BookOrbit answers BookBridge's own writes with announcements too. They wait 1 s, by which time the
write is on record, and the existing own-write check drops them: one list request and one position
read, no sync.

Looking sooner made an existing gap likelier. The poller reads audio through the same client object
the sync writes with, and that client sent the **last revision it had read**. If the listener moved
while a sync was running and the poller looked in between, BookOrbit accepted the older position
over the newer one. Reproduced against a real BookOrbit, then fixed: the sync's own read carries
its revision (`playback_revision`) through to its write, and BookOrbit turns the write down. Ebook
writes already did this with a timestamp.

**Whose save is it?** BookBridge recognises its own write by `capturedAt`, the moment the saving client
gives. Every BookOrbit with revisions (3.2 on) stores it unchanged until the next save. The revision itself
will not do: resetting a book in BookOrbit starts it at 1 again.

A refused write (HTTP 409) is the protection at work and is logged at INFO; the next check finds the
listener's position. **Mark complete** and a progress reset have no read of their own, so the audio
client reads the current revision first. Before, they used the remembered one and were refused when the
listener's app had saved since (reproduced live 2026-12-30).

## Measurements

Isolated BookOrbit 3.14.0 with two accounts; BookBridge's real watcher, poller, clients and
database; sync itself replaced by a recorder. Delay is from BookOrbit's answer to the sync start.

| | Before | After | Basis |
|---|---|---|---|
| KOReader position, mean (worst) of 8, after: of 16 | 5.8 s (9.2) | 2.2 s (4.2) | measured |
| Audio, another whole percent, mean (worst) of 8 | 6.3 s (10.0) | 2.4 s (4.0) | measured |
| Web reader page, mean (worst) of 8 | 4.5 s (9.5) | 4.8 s (8.5) | measured |
| Audio within a percent, mean (worst) of 5 | 4.3 s (9.0) | 4.0 s (9.1) | measured; not announced |
| Lists requested per idle reader | 6 a minute | 6 a minute | measured |
| Position reads per idle reader | 0 | 0 | measured |
| 60 titles edited in 1.3 s | 2 lists in 20 s, no position read | the same | measured |
| 88 KOReader pushes in 20 s | 2 lists, 2 position reads, 2 syncs | 6 lists, 4 position reads, 4 syncs | measured |
| Most lists per reader, constant announcements | 6 a minute | 12–18 a minute | calculated |
| After a BookBridge write | 1 position read, 0 syncs (calculated) | the same, plus at most 1 list request | measured |
| Connections per reader, extra background workers | 1, none | 1, none | measured |
| BookOrbit restarted (web back after 8.5 s) | the next list check (from the source) | connection back after 16 s; a push made as soon as the web was back synced in 4.7 s | measured |
| Login changed to another account | connection kept the old account (from the source) | closed at the next look (at most 60 s); an old-account push then synced nothing | measured |
| Wrong key, 20 tries in a row | – | each ends in 1 s, nothing left open | measured |
| Follow audiobook while active | 1 read a second | 1 read a second | unchanged |

"Before" is the same build with announcements off.

### Independent verification

An isolated BookOrbit 3.14.0 server with synthetic books and two accounts exercised the
watcher, clients and poller. A recorder stood in for the downstream sync cycle.

- A KOReader-format PUT returned HTTP 200. The named and generic notifications for the
  same update produced one targeted sync in 1.49 s and none on the next scheduled check.
- The non-admin account could listen on `/scan` even though BookOrbit refused its request
  channel. Its audio change produced one targeted sync. A stale write returned HTTP 409
  and left the listener at 250 s. A write based on the fresh revision succeeded at 130 s,
  with no echo sync. The other account stayed at 0 s.
- Pausing the test server for 54 s without closing the sockets interrupted both connections.
  Both rejoined after the server resumed. The next audio notice reached only the correct user.

## What it costs

Counted on 2026-12-31 on the owner's installation (two readers, 42 and 13 books linked to BookOrbit)
by passively watching the container's traffic; no request was added.

| Per hour, both readers | Idle | Listening, player saves every 6–7 s |
|---|---|---|
| Recently read lists | 720 | 740 |
| Five-minute sync, about 2 reads per linked book and reader, and other upkeep | 1,260 | about 1,300 |
| Position reads after a movement, by the check and again by its sync | 0 | about 1,100 |
| Writes | 0 | 50–360 |
| **All** | **1,980** (6.5 MB) | **3,600** (9.4 MB) |

One list takes BookOrbit about 20 ms and 5–6 kB, one position 5–13 ms and 1.5 kB. All of BookOrbit used
1.6% of one processor core while idle and 2.0% while listening, BookBridge 0.7% and 3.7%. The cost was in the syncs: 337 in one hour of
listening, of which 252 found too little movement and saved nothing. In the parts of a book where text and audio
percentages differ by 0.5% or more at the same place (46% of listening time over 37 aligned books), every
one of them wrote to BookOrbit and KOReader instead.

**Now small steps add up.** After a sync that brought every other app to the audiobook's place,
`SyncManager` remembers that place. While each check finds the book moved again,
`hold_audio_step` lets the poller hold a step that is ahead of it by less than the limits a sync
applies itself: `SYNC_DELTA_ABS_SECONDS`, or `SYNC_DELTA_BETWEEN_CLIENTS_PERCENT` of the book if that is
less.

- The step is measured from that sync, not from the last check, so any listening adds up.
- The first check that finds playback stopped runs the sync for a held step.
- **Holding only puts a step off.** The next sync of the book, whatever starts it (that check, KOReader opening
  the book, the five-minute sync), finishes a held step however small it is. Without
  this rule a step was lost when the text's percentage is 0.5 to 0.7% above the audio's: the audiobook had caught
  up with it, the apps looked in step, and KOReader stayed up to a minute behind (found by Codex's review). As
  before, a step that was never held has to pass the usual limits.
- **The app used last is left alone.** A sync also remembers the place of every other app, and each later sync
  looks who moved. An app used after the audiobook last moved is where the reader is now, however small the page. The
  audiobook then neither counts as moved nor overwrites that app, and brings its last seconds only to the others.
  This ends when the audiobook plays on. BookOrbit's ebook place and KOReader's come back unrounded (measured:
  within 0.0001%), so one page is enough there; other apps have to move by the usual 0.05% or 30 s. A Kobo that opens
  the book saves the place it was given under its own percentage (seen live: 72.7230% came back as 72.8600%); the
  same KOReader location is the same place, whatever the percentage. An app more than
  30 s back is left to the usual rewind rules, which may put it back.
- **Tied to the linked copies.** Another audiobook, ebook file or KOReader document, or an app that joins, ends it.
- **Only listening that is outstanding is held.** At the synced place itself nothing is, so a finished hold does not
  come back.
- Never held: a step back past the last sync, a jump, the end of the book, a book whose progress anything
  wrote since, or one whose last sync did not reach every app.
- Unchanged: ebooks, `custom` polling, **Wait for Position to Settle**, the five-minute sync, players that save
  less often than every check (BookOrbit's phone app, every 60–70 s), Follow.
- Nothing is stored. After a restart the first movement syncs as before.

One simulated hour: real poller, clients, sync engine and database, an in-memory BookOrbit, one reader, one book.

| | Requests | Syncs | Saving nothing | Ebook writes | Other apps behind, mean (worst) |
|---|---|---|---|---|---|
| Same percentages, before | 1,914 | 366 | 312 | 54 | 32 s (72) |
| Same percentages, now | 1,281 | 49 | 1 | 60 | 30 s (72) |
| Different percentages, before | 2,217 | 364 | 0 | 364 | 4 s (16) |
| Different percentages, now | 1,285 | 49 | 0 | 61 | 29 s (71) |
| Page in the web reader every 45 s, before | 711 | 66 | 57 | 0 | 0 s |
| Page in the web reader every 45 s, now | 726 | 73 | 62 | 0 | 0 s |
| Saves every 30 or 60 s, idle | the same before and now | | | | |

The few extra syncs while reading in the web reader come from no longer writing over its pages: BookBridge's own write
used to hide the pages after it.

After a pause KOReader was exact in every case tried: text percentages from 0.8% below to 0.8% above the audio's,
paused after 50, 100 and 130 s, on opening the book and by waiting. In 650 random sessions (pauses, rewinds,
jumps, speeds, 1 to 25 hour books) it was off after 24, before after 43: moves below the usual limits that were never
held (one small jump, a player that saves every 15 or 30 s, the first steps after KOReader led).

**Pages after listening.** Before this change, a page turned in the web reader after listening was often put back
where the percentages differ: the web reader has no mark that tells its save from BookBridge's own, so a move below
0.5% passed for our own write and the audiobook led. In 360 random sessions that mix listening, pages in both readers,
opening KOReader and waiting, that rule undid 123 pages; now 8, in no session more than before. What is left: a page more than 30 s back, and
pages of the web reader and KOReader competing with each other after KOReader, not the audiobook, had led.

The last column is the price: where percentages differ, other apps used to follow at every check, and now
follow about once a minute, as they already did everywhere else.

### Not done

| Idea | Why not |
|---|---|
| Ask for the list less often while nobody reads | Saves at most 240 of an idle reader's requests an hour at 30 s, about 5 s of BookOrbit's time, and an unannounced first movement is then found after up to 30 s instead of 10 |
| Give the check's position to the sync it starts | After the change above only about 100 reads an hour. The sync's own read carries the revision its write depends on |
| Leave unchanged books out of the five-minute sync | The largest share while idle, but it needs remembered positions, and it is the net under everything else. It takes 1.3 s every five minutes |
| Share Follow's reads | Its estimate must never reach a sync, and its client must not share a revision with one |
| A lighter request | BookOrbit 3.14.0 has no positions-in-bulk and no changed-since request |

More readers: each adds 360 lists an hour and about 24 reads an hour per linked book (calculated).

| Readers with 40 books each, idle | 2 | 5 | 10 | 20 |
|---|---|---|---|---|
| Requests an hour | 2,600 | 6,600 | 13,200 | 26,400 |
| Of these, lists | 720 | 1,800 | 3,600 | 7,200 |

## Follow audiobook

Left as it is. It reads the position once a second while a device follows, which finds every save
within a second; announcements cover only whole percents and say nothing about play, pause or
speed. They could only shorten the wait before the first look at a book just started, at most 10 s.
The five findings of the Follow review are fixed in `0e740968`. None affects the listener: Follow
uses its own BookOrbit client, so its reads never touch the revision a sync writes with.

### Apogee instead of BookOrbit's own phone app

An observational test on 2026-12-30 collected 83 reports over 10 minutes.

| | BookOrbit's app (same evening, same book) | Apogee |
|---|---|---|
| Saves the position every | 60–70 s | 6–7 s (10–11 s of audio, played at 1.5x and 1.65x) |
| Seek | not seen | reported at once |
| Pause | not seen | reported at once in 2 of 3, the third taken for a regular report |
| `books:changed` | once per percent | the same, 7 in 10 minutes |

The recording was replayed through `PlaybackTracker`. Against the line between the reports, 99.6% of 478
seconds were within 1 s and 95% within 0.22 s. The 30 s seek was followed in 1 s; the unreported
pause stopped the marking after about 11 s; playback after a pause was found in 6–7 s. So Apogee follows
about as well as BookOrbit's web player, and nothing had to be changed for it. Not run: a device following
it live.

## Proposal for BookOrbit (not sent)

**Announce every saved audio position.** `AudiobookService.putPlaybackState` and
`BookService.saveAudioProgress` announce a change only when the rounded percent moves. An
additional event after every accepted save, to the owner's room only:

```
/scan  audiobook:progress-changed
{ "bookId": 3, "currentFileId": 4, "positionSeconds": 1234.5, "percentage": 11.4,
  "revision": 60, "capturedAt": "…", "clientKind": "app" }
```

- `revision` lets a client drop repeats and its own saves.
- Keep the rounded check where it is: `books:changed` and the StoryGraph export rely on it. Don't reuse
  `book:progress-changed`: web views reload on it.
- BookOrbit's own web player would gain too: it asks every 15 s whether another device took over.
- The same for ebooks (`source: "web_reader"`, already in the type) would let clients stop polling.
- A request for the positions of all books changed since a time would replace the reads of the five-minute sync.
- Speed and play/pause would need new fields in the save itself.

## Limits

- No real-time sync: web reading and most listening are still found by the 10-second check.
- A proxy between BookBridge and BookOrbit must pass WebSocket connections. Without them everything
  runs at the 10-second pace, as before.
- A connection lost without a goodbye is noticed after up to 45 s (BookOrbit's ping settings).
- Not run: a real Kobo or BookOrbit's block after many wrong keys.

## Rollback

`INSTANT_SYNC_ENABLED` off stops this and the 10-second check. To remove only the announcements, drop
`on_reading=` in `src/web_server.py`. To remove only the holding of small audio steps, make
`SyncManager.hold_audio_step` return `False`. No migration, no setting, no stored data.
