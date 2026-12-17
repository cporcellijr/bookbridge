# Plan: auto-link audiobooks a reader starts listening to (#698)

Status: planned 2026-12-16, not built.

## Goal

A per-reader setting, off by default: when the reader starts an audiobook BookBridge has
not mapped, BookBridge either suggests its ebook (Discover suggestion, approval needed) or,
when no ebook is found, creates an **audio-only** mapping so progress reaches the trackers
(Goodreads, StoryGraph, Hardcover, Fable) and stats without a manual Discover step.

Covers **Audiobookshelf** and **BookOrbit audio**. Grimmory audio is out of scope (its client
has no in-progress listing to hook, and the owner's Grimmory is test-only).

## What exists (verified 2026-12-16)

| Service | Trigger already running | What it does now |
|---|---|---|
| ABS | Socket listener → `SyncManager.queue_suggestion` for an unknown item (`src/services/abs_socket_listener.py` `_handle_progress_event`); full cycle → `SyncManager.check_for_suggestions` over the ABS bulk progress it already fetched (`_run_sync_cycle`, `if not target_abs_id`). Both skip books over 70% / finished; the cycle path also skips under 1%. | `SyncManager._create_suggestion` searches Grimmory, `/books`, ABS-direct, CWA and ABS for an ebook, screens hits (`_screen_suggestion_matches`) and saves a `PendingSuggestion`. **No matches → logs "No matches found … skipping suggestion creation" and returns.** |
| BookOrbit audio | `ShelfWatchService._process_listening_watch` over `BookOrbitClient.list_continue_listening_books()`, gated on the GLOBAL `BOOKORBIT_READING_WATCH_ENABLED` via `_reading_watch_enabled()` (BookOrbit only). Runs inside `process_watch_shelf` → `_run_reading_watch` with the reader's bundle and contextvars bound. | Maps only when BookOrbit groups exactly one ebook edition with the audiobook (`editionEbookIds` length 1). Zero or several editions → skipped, nothing else happens. |

Reusable pieces:
- Audio-only writer: `_create_or_update_audio_only_mapping` in `src/web/mapping_creation.py` (the
  Discover "Audio only" writer; ABS, BookOrbit and Grimmory sources; refuses another reader's
  full mapping; returns an existing audio-only mapping of another reader unchanged).
- Ebook search for one audiobook: `SuggestionsService._scan_single_audiobook(ab, candidate_pool)`
  with `_build_ebook_candidate_pool()` (the Discover scanner).
- Reader linking: `database_service.link_user_book(user_id, abs_id)`.
- Removal choke point: `_delete_or_unlink_book(user, abs_id, book)` (web; single and bulk delete both use it).
- Per-reader ABS library: `ABS_LIBRARY_ID` (per-user key). BookOrbit library limits:
  `client.discovery_library_ids()` / `_discovery_library_allows(...)`, already used by the listening watch.

## Design decisions (owner-approved 2026-12-16)

1. **One per-reader bool setting** `AUDIO_AUTOLINK_ENABLED`, default false, label "Auto-link audiobooks
   I start listening to", in Account → Integrations (and the admin's own Settings). Use the
   `/add-setting` skill's touchpoints (`.claude/skills/add-setting/SKILL.md`); it is a per-user key
   (`PER_USER_CREDENTIAL_KEYS` + the per-user label table in `src/utils/user_config.py`), read with
   `user_setting()` per call, saved as true for both `'on'` and `'true'`.
2. **Never pair without approval.** An ebook candidate → suggestion only (no auto-pair at any score).
   No candidate → audio-only mapping, linked to the reader.
3. **Thresholds:** act only at ≥ 1% progress and ≤ 70% (keep the existing 70% cap so turning the
   setting on does not bulk-add books already mostly heard; finished books are skipped).
4. **Dismissals respected:** an existing suggestion for the book (pending, dismissed or ignored —
   `suggestion_exists`) blocks auto-link, as it already blocks a new suggestion.
5. **Removals stay removed until the reader keeps listening.** When a reader removes (deletes or
   unlinks) a mapping that has an audio source, record a removal marker:
   `(user_id, audio_source, audio_source_id, progress_fraction_at_removal, removed_at)`, taken from
   that reader's stored State for the audio client (no API call). Auto-link for that reader and book
   then requires current progress ≥ removed fraction + 0.01. Compare **0–1 fractions**, never seconds
   (BookOrbit audio seconds are within a track — CLAUDE.md failure mode #8). Clear the marker when
   the book is mapped again by any route. New table + Alembic migration (additive). Do NOT pack this
   into `ShelfWatchScan` or other existing columns.
6. **Library filter:** ABS — skip items outside the reader's `ABS_LIBRARY_ID` when set. BookOrbit — the
   existing `discovery_library_ids` filter.
7. **Shared catalog:** if the audiobook is already mapped by another reader, link this reader to that
   book (`link_user_book`) instead of creating anything; never modify the other reader's mapping.
   Today the ABS path's "already mapped" check is catalog-wide, so a second reader gets nothing — fix
   that only for the auto-link path.
8. **Layering:** `sync_manager` and `src/services` must not import `src.web`. Add
   `BookMappingService.create_audio_only_mapping(...)` holding the writer core and make
   `_create_or_update_audio_only_mapping` delegate to it, keeping its ownership check, cover default,
   duration lookup and ABS collection add. Behaviour of the Discover "Audio only" button must not change.

## Steps

### Phase A — shared pieces
- `BookMappingService.create_audio_only_mapping` + web writer delegating to it.
- Setting `AUDIO_AUTOLINK_ENABLED` (all touchpoints).
- Removal-marker table, migration, `DatabaseService` mixin methods (record / get / clear), recorded in
  `_delete_or_unlink_book` for books with an audio source, cleared on any new mapping of that audio item.
- One helper (pure function or `DatabaseService`-backed) `audio_autolink_allowed(user_id, source, source_id, progress_fraction)`
  that applies thresholds 3–5.

### Phase B — Audiobookshelf
- In `SyncManager._create_suggestion`, at the no-matches return: when the reader's
  `AUDIO_AUTOLINK_ENABLED` is on and `audio_autolink_allowed(...)` passes (and the item is inside
  `ABS_LIBRARY_ID` when set), create the audio-only mapping via `BookMappingService` and link the reader.
  Log at INFO with a stable greppable prefix, e.g. `🎧 Audio auto-link: …`.
- The socket path (`queue_suggestion`) currently has no 1% floor: apply it for auto-link.
- Shared catalog rule 7 for the "already mapped by another reader" case.
- Reader scoping: both paths already bind the reader's bundle; confirm `user_setting()` resolves the
  reader's value there (socket listener has `self._user_id`; cycle path uses `get_current_user_id()`).

### Phase C — BookOrbit audio (the owner's service)
- In `_process_listening_watch`: keep the edition link exactly as today (still under the global
  reading-watch toggle). For an audiobook with **zero or several** ebook editions, when the reader's
  `AUDIO_AUTOLINK_ENABLED` is on: run the Discover scanner (`_scan_single_audiobook` with a lazily
  built `_build_ebook_candidate_pool`, once per pass; when that pool is empty — always on BookOrbit,
  whose ebook list has no file names — a title search via `get_searchable_ebooks(title)`, and a raised
  search error defers) → a unique top match at score 100 that is an unmapped BookOrbit ebook (same
  language, allowed library) → full audio+ebook mapping (`🎧 Audio auto-link: paired …`, owner decision
  2026-12-16 evening); any other match → log `🎧 Audio auto-link: … has an ebook candidate; left for
  Discover`, save an ordinary `PendingSuggestion` (`bookorbit:<id>`, shown in Matches to review; an
  existing dismissed/ignored row is left alone) and throttle; no matches → audio-only mapping
  (`audio_source='BookOrbit'`) + `link_user_book`.
- The new path must run when the reader has auto-link on even if `BOOKORBIT_READING_WATCH_ENABLED` is
  off; check how `_run_reading_watch` is reached when shelf-watch itself is disabled.
- Progress for thresholds: get the audiobook's 0–1 progress from what Continue Listening or the
  BookOrbit audio progress call already returns (read the raw scroller payload; add the field to
  `list_continue_listening_books` output if it is there).
- Throttle: a book scanned with no change must not be rescanned every poll (the pass runs ~every 60s).
  Reuse the reading-watch throttle pattern (`_is_throttled` / `upsert_shelf_watch_scan` with a
  namespaced scan key) — that table's existing columns fit a throttle, which is its purpose.

## Tests (each must fail with its change reverted)
- ABS cycle path: unmatched item at 5%, no ebook hits, setting on → audio-only mapping created and
  linked; setting off → nothing (today's behaviour). Test both `'true'` and `'on'`.
- ABS: item at 0.5% → nothing; at 80% → nothing; existing dismissed suggestion → nothing.
- ABS: item outside the reader's `ABS_LIBRARY_ID` → nothing.
- ABS socket path: same no-match case creates the mapping; under 1% does not.
- Ebook hits found → suggestion only, no mapping (unchanged behaviour, setting on).
- Removal: remove an auto-linked book at 30% → next cycle at 30.5% does not re-add; at 31.5% does.
- Shared catalog: book mapped by reader A → reader B with auto-link on gets linked, A's mapping untouched.
- BookOrbit: zero editions + no ebook match → audio-only `BookOrbit` mapping; one edition → edition
  link exactly as before; zero/several editions with a scanner match → nothing created, throttled;
  setting off → today's behaviour.
- BookOrbit: second pass within the throttle window does not rescan.
- Discover "Audio only" button: existing tests still pass unchanged (delegation kept behaviour).
- Migration applies base→head on a fresh temp SQLite.
- Multi-user: a regular user's setting is read per user and never falls back to the admin's value.

## Done
- Full suite green via `.venv` (`PYTHONIOENCODING=utf-8 .venv/Scripts/python.exe tests/run_all_tests.py`).
- No `print(`, type hints on new public functions, `exc_info=True` on warnings/errors in `except`.
- CHANGELOG Unreleased **Added** entry (new feature) in user language.
- Deploy: **migration + restart**. Live check (Claude): BookOrbit as the owner (start an unmapped
  audiobook past 1%), ABS as a test user; capture the `🎧 Audio auto-link` lines; remove any test mapping.

## Out of scope
- Grimmory audio.
- Replacing the ABS path's ebook search with the Discover scanner.
- Auto-pairing audio with an ebook at any score.
