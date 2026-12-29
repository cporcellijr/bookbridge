# Position history and restore

## Why

A bad sync or an accidental jump can cost a reader their place, and BookBridge keeps only
each app's latest position. The book page gets a History section: every place the book has
been, with a Restore button that moves every linked app back to it.

## Agreed behaviour

- History replaces "Recent syncs" on the New interface's book page. Classic has no book page.
- One entry each time the position really moves, naming the app that led. Small forward moves
  by the same app within 10 minutes of the entry's start are merged into it. A jump (more than
  2% of the book, or backwards) always starts a new entry, so the place before it is kept.
- The first entry recorded for a book is preceded by the place the book was at before it.
- Restore asks first, moves every linked reading and listening app, then lists any with
  the book that it could not move. Trackers are not rewound; they follow again once the reader reads on.
- A restore, Clear position and Mark Complete are entries themselves, so each can be undone.
- Each reader sees and restores only their own history. The newest 200 entries per book are
  kept. Deleting the mapping (or the reader's claim on it) deletes them.
- Audiobookshelf (audio and ebook) is read back after the write; "restored" is only reported
  when it moved. Any other app that took the position, then or in a later sync, does not lead until
  a sync sees it somewhere other than its old place.
- The restore is written down before any app is moved, so a failure halfway cannot leave an app
  that pulls the others back. Until it is finished it is not in the list.
- A page turned on a KOReader while the restore runs wins; the restore reports KOReader as not moved.
  The same goes for a later sync that moves KOReader back.
- An entry that a sync has moved on since the page was loaded is refused, not restored.
- A KOReader device that only repeats the position it had reported before the restore is
  ignored. Any other position, or one the reader pushed deliberately, counts as reading.
- An app that could not be moved does not lead a sync from its old position. It is moved back
  by the next sync that has something to write, or leads again once the reader moves it. One that
  gave no answer, or 0%, is judged from where it is first seen afterwards.
- A sync that cannot read which apps those are moves nothing and leaves it to the next one.

Out of scope: history from before the update, restoring a single app, the Classic interface.
An app that is playing during the restore can still move the book again. That shows up as a
new entry, and the earlier one can be restored again.

## Approaches considered

1. **A history table written by the sync cycle (chosen).** Knows the leader, and one row holds
   every app's own locator, so a restore is as exact as the sync that recorded it.
2. Reuse `reading_sessions`. No schema change, but it keeps only percentages, closes late, and
   skips KoSync and BookOrbit.
3. Log every `State` save. Simplest to hook, but one sync writes a row per app and the rows
   cannot tell which app led.

## Files

| File | Responsibility |
|---|---|
| `src/db/models.py` | `PositionHistory` table; `alembic/versions/p34a20261223_position_history.py` creates it |
| `src/db/repositories/position_history.py` | record + merge + limit, read, restore holds |
| `src/services/position_history.py` | build an entry from a cycle; restore an entry |
| `src/sync_manager.py` | record after each synced book, `restore_position`, honour restore holds |
| `src/api/kosync_server.py` | ignore a device repeating its pre-restore position |
| `src/web/routes/book.py`, `book_actions.py`, `src/web/book_access.py` | page data, `POST /api/book/<id>/restore-position`, Mark Complete entry, unlink cleanup |
| `templates/next/_book_detail.html`, `static/js/next/book.js`, `static/css/next.css` | History section |

The migration skips a table that already exists: the first version of this feature had none, and
`create_all` made the table at startup.

## Review focus

Each has a test in `tests/test_position_history*.py`:

1. An app is offline during the restore: the others move, it is reported, and it does not drag them forward at the next sync.
2. A sync is already running: the restore says so instead of hanging or half-applying.
3. The entry belongs to another reader or another book: refused.
4. The app that led the entry is no longer linked: restored from the other recorded positions.
5. Recording history fails: the sync itself still succeeds.
