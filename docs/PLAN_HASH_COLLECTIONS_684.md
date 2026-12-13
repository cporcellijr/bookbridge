# Plan: KOReader collections for books BridgeSync did not deliver (#684)

## Problem

BridgeSync builds KOReader collections only at the end of its Books step
(`syncFromBridge` → `_runSync` → `_updateCollections(items)`), and only for files
in its Managed Folder. With "Get books from BookBridge" off, or for books Calibre
sends over Wi-Fi, no collection is ever written, even when KoSync has linked the
book by hash.

## Goal

A book BookBridge knows (any collection source: Calibre, Grimmory, Hardcover)
lands in its collections on the device wherever the file lives, without
downloading or moving anything, and with "Get books" on or off.

Done = on a device with "Get books" off, a Calibre-sent book that has never been
opened, and an opened hash-linked book, both appear in their collections after
"Stats & status" runs; nothing else on the device moves.

## How the device finds its copies

1. **Managed Folder** (as today) and **KOReader history by content hash**:
   `_buildLibraryHashIndex` already maps md5 → path (history covers opened books,
   last 200 entries; the hash comes from the sidecar, nothing is hashed).
2. **Calibre inbox by uuid**: KOReader's Calibre plugin keeps
   `<inbox_dir>/metadata.calibre` (or `.metadata.calibre`), a JSON list whose
   entries keep `uuid` and `lpath` (`G_reader_settings` key `inbox_dir`). The
   file path is `inbox_dir .. "/" .. lpath`. Calibre's `metadata.db` has
   `books.uuid`, so uuid → Calibre book id → column values. Covers unopened books.

Scope: only books in BookBridge (the reader's active books). Calibre books
BookBridge doesn't know get nothing.

## Server

- `calibre_columns.calibre_book_uuids(library_dirs)` → `{calibre_id: uuid}`,
  last-good cache like `calibre_column_memberships`.
- `DatabaseService.get_linked_hashes_for_books(abs_ids)` → `{abs_id: {md5}}`
  (KosyncDocument links + `Book.kosync_doc_id`); `_linked_hashes_by_book` reuses it.
- The `_apply_*_collections` helpers return whether a mapping was applied;
  the Calibre one can also report each book's Calibre id.
- `GET /koreader/device-sync/collections` (+ `/device-sync/collections`), KoSync
  auth, per user: `{source, by_hash: {md5: [names]}, by_uuid: {uuid: [names]}}`.
  Source off → empty maps. Mapping unavailable (outage, no cache) → 503 so the
  device keeps what it has.

## Plugin (0.9.30)

- `bridge_collections.lua` (pure): read the Calibre inbox index, resolve the
  response into path → names, and a stable fingerprint.
- `_collectionPlan(history_index)` in the Stats & status step, after status.
  Both sync steps run in a forked child, so the child only plans; the parent
  writes with `_applyCollectionPlan`, like reading history (0.9.29 wrote in the
  child: the parent never saw the fingerprint or managed list, so every sync
  rewrote and a just-written collection looked hand-made). Writes only when the
  fingerprint changes (repeated ReadCollection rewrites are what froze a Kindle
  before). Error → keep current collections. 404 → old server.
- `_runSync` uses the endpoint too; on 404 it falls back to the manifest
  shelves as today, so a new plugin on an old server behaves as before.
- `_writeCollections` keeps its rules: collections the reader made by hand are
  never replaced; only BridgeSync-managed ones are rewritten.

## Review fixes (Codex, 2026-12-13)

- Failure is never applied as an empty result. Server: unreadable settings,
  a Hardcover read failure (no longer cached as "no lists") and an unreadable
  Calibre uuid map answer 503. Device: a response without `source`, or an
  unreadable `metadata.calibre` while uuids are expected, keeps current
  collections; a torn `metadata.calibre` serves its last good read.
- The fingerprint is saved only after a successful write, and is length-prefixed.
- The Stats child gets the managed books from the parent (it has no SQLite
  handle) and reuses the status step's hash index; indexes are built only when
  the response needs them.
- An unchanged manifest revision still plans collections.
- Second round: Bridge Sync's collections carry a `bridgesync` mark in their
  KOReader settings, so a reader's own collection with a recorded name is never
  replaced or removed (names recorded before 0.9.30 are trusted once, then
  marked). Nothing is written when KOReader already holds the plan; items are
  numbered once instead of a scan per add. Every copy of a content hash is
  filed. A failed stats upload no longer stops status and collections. Grimmory
  read failures raise instead of returning a partial mapping (also protects
  Hardcover list sync). The admin's global Grimmory sync shelf is excluded only
  for readers who inherit the global config. Calibre ids are looked up in one
  batched query.
- Not automatic: a collection 0.9.29 wrote and then forgot (the owner's devices
  only; 0.9.29 never shipped) stays the reader's. Delete it by hand once.

## Not doing

- Hashing unopened files outside the Managed Folder (reads every book).
- Collections for Calibre books BookBridge doesn't know.

## Verification

- Python: endpoint per source, user isolation, 503 on outage, uuid + hash
  fan-out, Calibre id paths (CWA, filename, original filename).
- Lua: inbox index (both file names, missing file, bad JSON, missing lpath),
  resolve, fingerprint, write-only-on-change, 404 fallback.
- `luac -p`, full suite.
- Live: endpoint on the running server for the admin (curl with KoSync auth),
  then the plugin on the Kindle with a hand-made `metadata.calibre`.
