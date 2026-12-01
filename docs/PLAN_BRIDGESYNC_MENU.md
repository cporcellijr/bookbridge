# Plan: BridgeSync menu, status, This book, recap

Status: phases 1-2 built 2026-11-30 (branch `feature/bridgesync-menu`); phases 1-2 merged to dev + verified on device; phase 3 built 2026-11-30 (0.9.19: story and characters on separate pages, owner ask after first device try). Owner approved the shape; phases run in order.

## Why

The KOReader plugin's menu (`addToMainMenu`, main.lua:3906) is one flat list of 24
items: actions, status, toggles, credentials and prompts mixed, no groups, no help.
Status is a 6-second toast. Several labels say more than the code does:

- Wake / Network / On close / Manual Only gate only the **library** sync
  (download, rename, delete). Sessions, close-time highlights and auto stats run on
  wake regardless (main.lua:947-950).
- "Sync Now" is library only; stats ride its tail (main.lua:2091) and highlights
  have their own buttons.
- Positions are never BridgeSync's job: KOReader's Progress Sync (KoSync) moves them.
- With library sync off, closing a book uploads the session and that book's
  highlights but never runs stats/status/highlight pull (stats only start from the
  tail of `syncFromBridge`).
- There is no "don't download books" switch: Manual Only stops automatic library
  syncs, but tapping Sync Now still downloads (and deletes, if that toggle is on).

Owner's use case: downloads come from OrbitShelf; BridgeSync should still send
sessions, stats/status and highlights on wake and on book close.

Reference: BookOrbit's plugin (Open / This book / Settings; settings one level deep
with values shown; a Status page that answers first, details one tap down; a This
book sheet with both positions). Concepts only. Bookshelf is AGPL: concepts only.

## Principles

- Stock KOReader widgets only (TouchMenu, ButtonDialog, TextViewer, KeyValuePage).
  No custom widget kit; the Kindle already froze once under a heavy UI plugin.
- Setting keys stay as they are (no settings migration). Labels change, keys don't.
- Dispatcher/gesture action ids stay as they are.
- Each phase ships alone: plugin version bump, README, CHANGELOG, tests,
  on-device check.

## Phase 1: menu restructure + library switch + stats on close (plugin only)

Menu moves out of main.lua into `bridge_menu.lua` (pure move first, then reshape).

```
Bridge Sync
├─ Sync now                     library (if on) → sessions → stats/status → highlights
├─ Sync status: Idle · 2 waiting   (still the summary toast until phase 2)
└─ Settings ▸
   ├─ Bridge Sync on            (Enable Sync)
   ├─ Connection ▸              Server: … · Username: … · Key: set/not set · Test connection
   ├─ Library ▸
   │  ├─ Get books from BookBridge       NEW master switch, default on
   │  ├─ Download when the device wakes  (auto_sync_on_resume)
   │  ├─ Download when WiFi connects     (auto_sync_on_network)
   │  ├─ Download after closing a book   (auto_sync_on_close)
   │  ├─ Only when I tap Sync now        (manual_only)
   │  ├─ Wait until no book is open      (do_not_sync_while_book_open)
   │  ├─ Delete books removed from BookBridge
   │  ├─ Max downloads per sync: N
   │  ├─ Managed folder: …
   │  └─ Sync library now
   ├─ Reading stats & status ▸  Track reading sessions · Send stats automatically ·
   │                            Waiting sessions: N (tap to send) · Sync stats now
   ├─ Highlights ▸              Sync highlights & notes · Sync highlights now · Sweep all
   ├─ Advanced ▸                Wake sync delay: Ns
   └─ About & updates ▸         Version · Check for update
```

Every item gets `help_text` (long-press) saying exactly what it does and does not
do; the Library items say "positions are synced by KOReader's Progress Sync".
Children of "Get books from BookBridge" grey out when it is off.

Behaviour changes:
1. `library_sync_enabled` (new plugin setting, default true). Off ⇒ no library sync
   from any trigger, including Sync now and "Sync library now" (which says so).
2. Sync now submits the families in order (library if on, sessions, stats,
   highlights) as existing coordinator jobs, then one combined result message.
3. `onCloseDocument` calls `_maybeAutoSyncStats("close")` (existing 5-min cooldown
   and toggle checks; highlight exchange already chains after stats).

Tests (Lua, `tests/test_bridgesync_lua.py`):
- library off: Sync now and wake/close never call `syncFromBridge`; sessions/stats
  still submitted.
- close with library off submits a stats job (fails with change 3 reverted).
- menu builds: every Settings group present, no item without `help_text`,
  old dispatcher ids still registered.

Deploy: plugin re-download only (version bump; bridge serves plugin files live).
On-device: Kobo + Kindle, menu opens, toggles persist across restart, owner's setup
(library off) sends stats on close, log lines captured.

## Phase 2: Sync status page + This book sheet

Status page (replaces the toast): verdict line first (All synced / Offline: N
waiting / Last sync failed: reason), then last success per job family (library,
sessions, stats, highlights), waiting counts, buttons (Sync now, Test connection,
Send waiting), and "Technical details" = today's `_syncStatusSummary`.
Needs per-family last result: `last_sync_job` becomes one entry per family.

This book (reader menu only, plus a gesture action; owner 2026-11-30: no button in the file browser's
long-press book popup, so it never clashes with Bookshelf's hold popup): for the open document,
- this device's position, and each linked service's position (display names,
  e.g. "Grimmory"), with "last moved" time;
- "Send this position" → KOReader's KOSyncPushProgress event (the PUT triggers the
  bridge's instant sync, on by default, so no separate sync-now call);
- "Get BookBridge's position" → KOReader's KOSyncPullProgress event (no position
  math in the plugin);
- highlights/bookmarks counts on this device.

Server (new): `GET /koreader/device-sync/books/by-hash?hash=…&hash=…` (kosync auth):
abs_id, title, per-service `{service, name, audio, pct (0–1), seconds, updated_at}`, book
status (recap availability comes with phase 3). Read-only: linked hashes only. Resolves through the existing KoSync-document → book link, so
OrbitShelf/BookOrbit-delivered files work. Python tests incl. a hash from another
user's document returns 404.

Deploy: bridge restart (bind-mounted) + plugin re-download.

## Phase 3: Story so far in KOReader

Owner decisions (2026-11-30): same position rule as the web (furthest point in any
app, audio included); story so far + characters only, no per-part summaries; no new
setting on the device or the web. The web Story so far switch (`STORY_RECAP_ENABLED`)
is the only on/off, and the device button follows it.

Server: `GET /koreader/device-sync/books/<abs_id>/recap` (kosync auth, device-claimed
book). Shares one helper with `api_book_recap` (book.py:138) so both routes use the
same StoryRecapService flow (reader_fraction → view → ensure_built ahead=1). Device
response: `state`, `recap`, `characters`, `through` only (`parts` dropped). 404 when
the switch is off. by-hash adds `recap: true|false` (switch on and the book has an
EPUB) so the button needs no extra request.

Size (measured on the live DB, 121 entries): recap avg 1.2 KB / max 1.6 KB, one part
with characters avg 1.9 KB / max 3.5 KB, so one tap is about 2-6 KB. Fetched only on
tap; sync paths unchanged.

Plugin: "Story so far" button on This book (shown when by-hash says recap) and a
gesture → TextViewer (recap, then characters). Building → "Being written, check back
in a minute" (no polling loop on device).

Deploy: bridge restart + plugin re-download. Live: a book mid-read shows the same
recap on device as on the web page.

## Phase 4 (optional, needs owner OK)

- Pin "Bridge Sync" near the top of Tools.
- Warning when BookOrbit's plugin auto-sync and KoSync are both writing positions.

## Open decisions

1. Recap spoiler cutoff: user's furthest position across services (what the web
   page uses) or this device's position. Default: same as web.
2. This book lists every linked service (default) or only the leader.
