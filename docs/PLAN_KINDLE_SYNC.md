# Plan: stock Kindle sync (Send-to-Kindle documents)

Status: Phases 1–5 are on local dev and verified live for the owner. Phase 6 adds Send to Kindle from the book page. Token longevity and request rate are still being observed.

## Goal

Sync reading position between BookBridge and the **stock Kindle reader** (no jailbreak, no KOReader) for books the reader sent with Send to Kindle (email or the web uploader), in both directions:

- Kindle → BookBridge: the Kindle's position drives ABS, KoSync, Storyteller and the rest like any other leader.
- BookBridge → Kindle: a position from listening or reading elsewhere reaches the Kindle as its own "Go to that location?" prompt.

Out of scope: Kindle Store purchases (DRM; never downloaded), USB-sideloaded books (they never reach Amazon's cloud), PDFs (no text positions).

## Why this works (spike results, 2026-12-08)

There is no Kobo-style "point the device at our server" switch. The Kindle's sync addresses are built into the firmware and it authenticates with a certificate stored on the device. So BookBridge joins the account as one more Kindle app and talks to Amazon's cloud, which the Kindle already syncs with.

Proven live against the owner's amazon.com account and a physical Kindle, with a standalone script (not BookBridge code):

| Step | Call | Result |
|---|---|---|
| Register a device | browser sign-in, paste back the `/ap/maplanding` URL, `POST api.amazon.com/auth/register` | device "BookBridge Spike" added; `adp_token` + RSA key returned |
| List emailed books | signed `GET todo-ta-g7g.amazon.com/FionaTodoListProxy/syncMetaData?type=EBOK` | every document in the account's Docs (3 of 3), plus store books |
| Read position | signed `GET cde-ta-g7g.amazon.com/FionaCDEServiceEngine/sidecar?type=PDOC&key=<id>` | JSON with `guid`, `kindle.lpr` (furthest) and `kindle.most_recent_read`; 46401 matched the owner's screen exactly (7%) |
| Get the text | signed `GET …/FSDownloadContent?type=PDOC&key=<id>` | plain MOBI, no DRM; position = byte offset into the decoded MOBI HTML |
| Write position | signed `POST …/sidecar?type=PDOC` with a `<last_read>` XML body | 200, confirmed by reading it back; the Kindle prompted and landed on the target chapter |

The spike scripts are kept, git-ignored, in `.local-review-notes/kindle-spike/` (`kspike.py`: login/register/library/sidecar/lastread/write; `mobitext.py`: MOBI decode + text at an offset). They are a working reference for Phase 1, not code to ship. Credentials were not copied. The scripts write `state/` next to themselves, so to use them again, re-run `login` + `register`.

Existing books need no re-sending. Reads work by document ID for documents never delivered to the new device.

### Protocol rules (each one fails silently: HTTP 200, nothing stored)

- Signature: RSA PKCS#1 v1.5 SHA-256 over `METHOD\npath?query\nDATE\nBODY\nadp_token`. Headers: `x-adp-token`, `x-adp-alg: SHA256withRSA:1.0`, `x-adp-signature: <base64 sig>:<DATE>`. DATE is `YYYY-MM-DDTHH:MM:SSZ`.
- Register as the legacy "Kindle for iOS" device type `AGZZ1ST63LKBW`. That identity is why downloads come back as MOBI rather than KFX.
- Write URL has **no `key=`** (only `?type=PDOC`). `Content-Type: application/xml`. No XML prolog, no whitespace between elements.
- Body: `<annotations version="1.0" timestamp="T"><book key="ID" type="PDOC" guid="GUID"><last_read begin="N" pos="N" timestamp="T"/></book></annotations>`. T is local time with a colon-less offset (`2026-12-08T13:08:00-0600`).
- `guid` must be the document's real one, from the sidecar read. A document gets one only after its **first open in the stock reader or a Kindle app**; before that, writes are dropped.
- Write only `last_read` (most recent). Amazon raises furthest-read itself when the new position is ahead.
- The signature covers the exact body bytes sent.
- The MOBI download carries a 60-byte Amazon prefix before the `BOOKMOBI` header. Text is PalmDOC-compressed UTF-8, and trailing record entries must be stripped (extra-data flags were 0x3).

## Limits the design must respect

1. **The Kindle only prompts when the furthest position moves.** Forward pushes appear on the Kindle; backward pushes are stored but the Kindle won't offer them. (Two independent sources say so; we have tested forward only.)
2. **First open.** A book must be opened once in the stock reader before BookBridge can write to it. Reads work before that (position 0 or empty).
3. **Rate limits.** Amazon asks for at most one `syncMetaData` call per 300 s. The first call right after registering returned only 15 default items; a later call returned the full list. Setup must retry the listing after 5 minutes.
4. **Positions outlive deletion.** Documents removed from Docs still answer by ID. Only link documents that appear in the listing.
5. **Unofficial API.** Not documented by Amazon, and it could change. Using it is an opt-in, with a plain warning in Settings.
6. **Token lifetime is unverified.** Prior art says the device key doesn't expire. We check this in Phase 5 rather than assuming it.

## Licences

All BookBridge code is written fresh. The prior art is reference only:

| Project | Licence | Use |
|---|---|---|
| bunkford/whispersync.koplugin | none | protocol facts (write rules); no code |
| tldev/flyleaf | none | protocol facts (PDOC read); no code |
| mkb79/kindle, mkb79/audible | AGPL-3.0 | concepts only; never a dependency (BookBridge is MIT) |
| crosspoint-reader/crosspoint-sync | MIT | code may be ported, with attribution |
| dkuester/NickelInkSync | MIT | not needed (KFX path); reference only |

Dependencies: `requests` and `cryptography`, both already installed. Nothing new.

## Phases

Each phase is one change that can be checked on its own. The order puts the riskiest assumptions first.

### Phase 1: Amazon client (`src/api/kindle_client.py`)

A stateless client built from per-user device credentials:

- `build_login()` → sign-in URL plus the PKCE state to keep (serial, verifier, client id).
- `register(pasted_url, login_state)` → `adp_token`, private key, serial, and the device name as Amazon reports it.
- `list_documents()` → `{documents: [PDOC id, title, authors, content_size], complete}`, honouring the 300 s floor (`min_sync_metadata_request_interval`) and Amazon's own 429/503 `Retry-After` (`KindleRateLimited`). `complete` is False when Amazon reports `has_more`.
- `get_position(doc_id)` → `{guid, most_recent, furthest}`, or `None` when the body is empty. No timestamp: see "Found while building Phase 1".
- `download(doc_id, dest)` → the MOBI file.
- `set_position(doc_id, guid, pos)` → POST, then read back. Success only if the read-back shows `pos`.
- A MOBI text extractor (PalmDOC + trailing entries), plus a map from plain-text characters to raw byte offsets.

Tests, with no network:
- Signing bytes against a synthetic key, for both PKCS#1 and PKCS#8 keys.
- The exact write body, byte for byte.
- Sidecar parsing for empty, lpr-only and both-records responses.
- A small synthetic MOBI fixture for decoding, including trailing-entry stripping.
- 404 / `ResourceNotAvailableException` handled as "not found".

### Phase 2: Connect the account (settings + credentials)

- Per-user settings `KINDLE_ENABLED` and `KINDLE_POLL_MODE` / `KINDLE_POLL_SECONDS`, added with the `/add-setting` skill. Booleans go in `bool_keys` and are read with `env_truthy`.
- Device credentials stored per user through `secret_store`, never in plain settings.
- The UI on the Settings form:
  1. **Connect Kindle** opens the sign-in link.
  2. The user pastes the address they land on.
  3. BookBridge registers and shows "Connected as \<device name\>".
- An opt-in warning next to the button: unofficial API, the device appears under Manage Your Devices, and removing it there disconnects.
- Disconnect deletes the stored credentials and tells the user to remove the device on Amazon. A deregister call is unverified, so we don't promise one.
- Live check: connect the owner's account from the UI, then confirm the device appears on Amazon.

**As built (2026-12-08):**
- Settings: per-user `KINDLE_ENABLED` (bool, service gate, default false), plus `KINDLE_ADP_TOKEN` / `KINDLE_DEVICE_KEY` (encrypted via `secret_store`) and `KINDLE_DEVICE_SERIAL` / `KINDLE_DEVICE_NAME`, written only by the connect flow, never typed. `KINDLE_POLL_MODE` / `KINDLE_POLL_SECONDS` moved to Phase 4, where the poller that reads them is built.
- Connect lives on Account > Integrations (Classic + New), not the admin Settings form: each reader signs in to their own Amazon account. The Settings form only carries the Kindle section with the global enable and the warning. No admin "connect on behalf of" route.
- `POST /api/kindle/connect/start` keeps the PKCE verifier + serial server-side per signed-in user for 10 minutes; `/finish` uses it once (expired / missing / another user's → 400 "Start again"); `/disconnect` blanks the four credentials.
- Test button: one listing call (counts against the 300 s floor; throttled → "deferred, next check in N s", unusable key → "connect the Kindle again").
- After the Codex review: the four device keys are connect-managed (`CONNECT_MANAGED_KEYS`): not global settings, not pre-filled for the admin, never resolved from `os.environ`. Connect refuses to store them if encryption would fall back to plaintext. A disconnect or newer Connect during registration cancels it. Disconnect sits in the group header so it stays reachable when Kindle is switched off.

### Phase 3: Link documents to books

- A new table `user_kindle_links` (user_id, abs_id, doc_id, guid, title, author, created/updated), shaped like `user_bookfusion_links`. Queries go in a `src/db/repositories/` mixin. The migration is additive only.
- Discovery: list documents, then for each unlinked one:
  - Score title and author against the catalogue, reusing the existing title/author matching rather than a new matcher.
  - Confirm by text: download the MOBI once and check that samples of its text occur in the book's EPUB.
- Accept a link only when both agree. Show the rest as suggestions to confirm, like the BookFusion link UI.
- Cache the decoded MOBI text under `/data` (not `/static`), keyed by doc_id. It is downloaded once and re-downloaded if Amazon's size changes.
- Live check: the owner's 3 documents get matched correctly, or are correctly left unmatched.

**As built (2026-12-08):**
- Table `user_kindle_links` (migration `f9c2a6e1d4b7`): one row per reader and Amazon document, `status` linked / suggested / dismissed, plus `device_serial`. No `guid` column: Phase 4 reads the guid fresh before each write. A book syncs with one document per reader: a partial unique index on (user_id, abs_id) WHERE status = 'linked' enforces it, and a second `linked` is saved as `suggested` (also when another writer wins the race). Each index is created on its own if missing, so a half-run upgrade finishes. Queries in `src/db/repositories/kindle_links.py`; rows follow book merges, go with deleted books, orphan cleanup, a reader unlinking the book (`unlink_user_book`) and deleted users (generic `user_id` sweep).
- A row counts only while the reader claims the book and the device it was found through is still connected. Reads join `user_books`; `save_kindle_link` and `update_kindle_link_status` re-check the stored serial and the claim inside the write transaction and return None when refused. The confirm/dismiss routes only update an existing row, never create one.
- Bound to the device, not the Amazon account: every Connect registers a new device (new serial), so reconnecting means discovering again. Connecting another device and Disconnect drop that old serial's links and download folder only; discovery also drops rows and folders of any other serial when it starts.
- Discovery (`src/services/kindle_discovery.py`) runs from a "Find my Kindle books" button on Account > Integrations, in the background, one run per reader at a time (reserved before the 202 reply, so the page's first poll sees it). It lists documents (reusing a listing this device fetched under 5 minutes ago, e.g. by Test, via `list_documents(allow_recent=True)`; a bare 429 is a 300 s deferral), skips documents already linked/suggested/dismissed, and shortlists the reader's own books whose title matches (`clean_book_title` + `calculate_similarity` ≥ 0.85 after stripping a file extension and `_`/`.`; same volume number, and the raw titles' last numbers agree when both have one) and whose EPUB author does not disagree (any single author name, or comma part, ≥ `author_match_floor`). It then downloads the document and links it only when exactly one candidate's EPUB and the document contain each other (`transcript_text_overlap` ≥ 0.5 in BOTH directions, actually sampled, at least 1000 words each side). Several confirming books, or none, give a suggestion. A download that fails is skipped (no row) and retried next run; at most 20 downloads per run. Throttled = deferred; a disconnect or a different device mid-run saves nothing.
- Downloads cached at `DATA_DIR/kindle/<user_id>/<device serial>/<doc_id>-<content_size>.mobi` (ids validated); a new size replaces the old file only after it downloaded and decoded. After a run only linked documents' files are kept. Deleting a reader removes their folder.
- UI: the list shows each document, its book and its state (Linked / Suggested / Not this book), with Confirm / Not this book / Link anyway. One poll timer per run; replies from an older run or after Disconnect are ignored.
- Not built: picking a book by hand for a document with no title match (unmatched documents are only counted). Add it if the live check shows titles that don't match. No `content_size` column either: the cache filename carries the size Phase 4 needs.
- Russian catalogue: the new UI strings are untranslated; the translation contributor owns the `.po` files.

### Phase 4: `KindleSyncClient`

- Internal key `'Kindle'`, display name "Kindle". The client goes in the DI container like `BookFusionSyncClient`. `supports_book` is true only for linked books.
- `get_service_state`:
  - Read the sidecar and take `most_recent_read`.
  - `pct = offset / len(mobi_text_bytes)`, a 0–1 fraction converted here at the boundary.
  - Timestamp: NOT the sidecar's `creationTime` (it never moves). Either detect change by location against the poller cache, or use `getAnnotations?filter=last_read` per-device `time` (unverified). Decide here.
- `get_text_from_current_state`: the plain text starting at the offset (tags stripped). `sync_manager` then finds it in the EPUB through the existing `get_locator_from_text`.
- `update_progress`:
  - Find `request.txt` in the MOBI plain-text map, using the hint percentage to tell repeated phrases apart.
  - Snap to the start of the enclosing `<p` (what the spike wrote), then `set_position`.
  - `record_write('Kindle', abs_id)` once the read-back confirms.
  - Refuse when the guid is missing, with a clear one-line message: "open this book once on the Kindle".
- Backward targets: write them anyway, since most-recent-read is correct data. Log at INFO that the Kindle won't prompt for a backward move.
- Polling: `ClientPoller`, using the same `{CLIENT}_POLL_MODE` pattern as the others, one sidecar read per linked book. `syncMetaData` is never called on the poll path.
- `is_own_write('Kindle', …)` is checked before reacting to a change, as with every client.
- Tests:
  - Using the BaseSyncCycleTestCase pattern: Kindle leads into ABS/KoSync, ABS leads into Kindle, own-write suppression, missing guid, and an empty sidecar.
  - A regression test pinning the spike's real values: offset 46401 → the "Dinner tonight. On me! —Erica" passage.

**As built (2026-12-08, not committed):**
- `src/sync_clients/kindle_sync_client.py`, key `Kindle` (state rows `kindle`), in each reader's client bundle (`user_client_registry`); not in the global DI dict (no per-user link there). `is_configured`/`supports_book` re-read the reader's credentials per call (`connected_device`) and need a `linked` row for the connected device on a claimed book.
- Read: sidecar `most_recent` → byte offset, validated against the decoded markup (out of range, never opened, 404, auth or Amazon errors leave progress alone, each through the persistent-condition logger). pct = plain-text character index / plain-text length, so it lines up with EPUB text; `kindle_offset` kept in the state (lands in `locator_json`). Text for the cycle: 800 characters of plain text from the offset.
- Write: locate the leader's text in the MOBI plain text (`locate_text`: first unique 10-word run, else exact match nearest the hint, else fuzzy within ±10 % of the hint, else whole text), falling back to the hint percentage with an INFO line; snap to the opening tag of the enclosing block (`block_start`, skips blocks already closed); fresh `get_position` for the guid right before the POST, and the link is re-checked then; no guid → "open document … once on the Kindle". `record_write('Kindle', …)` after every accepted POST, confirmed or not. Backward targets are written with an INFO line.
- The linked document's MOBI comes from the discovery cache; when missing it is downloaded (`<doc>-unknown.mobi`). Decoded maps are memoised (4 documents) by path, size and mtime.
- Polling: `ClientPoller` entry `('Kindle', 'KINDLE')`; `KINDLE_POLL_MODE` defaults to `custom`, `KINDLE_POLL_SECONDS` to 300 (this install's scheduled sync is hourly), `KINDLE_POLL_WAIT_FOR_SETTLE` false. Not part of the shared "all apps" poll control (saving it would reset the Kindle to the scheduled sync); own field "Check the Kindle every (seconds)" in Settings. The library listing is never on this path.
- Codex review fixes (2026-12-08): an unconfirmed write is recorded as BookBridge's own (marker `serial:doc:offset`, bound to the reader) but returns a failure, so the Kindle's saved position stays what it reads until the write shows up; each reading carries `kindle_doc` (serial:document) and the first reading of a document on a device is saved as its starting point, never as movement (first link and relink); text is handed over only for the document that was read; the Kindle is excluded from completion propagation (no verified end to write); `block_start` walks real tags (comments and attribute values skipped, nesting tracked, self-closing ignored); `locate_text` tries the whole phrase first, moves a unique 10-word run back to the phrase start, fuzzy-matches only phrases of 10+ words near the hint, and never across the whole book; leader text that cannot be found leaves the Kindle where it is (skipped, current position saved), while a request with no text (reset, audio-only) is placed by percentage; offsets in the markup after the last word are the end of the book (1.0, last 800 characters as text); sidecar shape and whole-number positions validated, 401/403 are sign-in errors, a 429 pauses that reader's Kindle calls for Retry-After; an unreadable cached copy is downloaded again; poller fingerprint includes `kindle_offset`/`kindle_doc`, Kindle interval floored at 60 s, and `KINDLE_POLL_WAIT_FOR_SETTLE` has its own checkbox so a Settings save keeps it.
- Not built: the pinned spike regression (offset 46401) needs the real document, which is copyrighted and not in the repo; Phase 5 checks it live instead. A re-sent document with a new size is not re-downloaded automatically (an out-of-range position is reported instead; whether Amazon keeps the id for a re-sent document is not verified). Concurrent downloads of the same document are not coalesced (atomic replace keeps them safe). A disconnect in the instant between the final link check and the POST is not guarded.

### Phase 5: Live verification (owner's Kindle)

1. Read the Kindle into BookBridge: the dashboard shows the Kindle position, and other services follow.
2. Push forward from ABS (listen ahead): the Kindle prompts and lands on the right paragraph.
3. Push backward: confirm and document what the Kindle does.
4. Leave it running for a few days: check that the token still works and that the request rate stays polite.

Evidence is captured as log lines and read-backs. Test positions are reset afterwards.

**Results (2026-12-08, live, owner's Kindle):**
- Restart: 3 Kindle settings bootstrapped, poller "Kindle: 300s". First check recorded both linked documents as starting points; one sat at 0.00% while its book was at 82% elsewhere, so the starting-point rule prevented a rewind of every service.
- Kindle → others: Kindle at offset 31177 (6.46%, passage confirmed on the device) filled KoSync and BookOrbit, which had no position (same paragraph).
- KOReader → Kindle (forward, a chapter): written at the chapter's first block (offset 65719, 16.42%; KOReader 17.26% page-based, BookOrbit 16.41%), confirmed by read-back; the Kindle landed on the right paragraph, but only after the owner chose sync on the Kindle (no prompt on open).
- Audio → Kindle: a BookOrbit audiobook position (82.5%) was written to the other linked document (0% → 82.94%), matching KoSync/BookOrbit.
- Own-write echo: the Kindle reading back BookBridge's write was excluded from leader selection.
- Backward: not tested. KoSync ignores a lower position from a device ("awaiting fresh forward reading"), so KOReader cannot drive it; owner dropped the step.
- Found: after the Kindle lands on a written block it saves its own page position a few hundred bytes later; when KoSync's page-based percentage still leads, the discrepancy re-sync writes the block start again (a small backward write, logged). The same re-sync rewrites an unchanged Kindle target. Harmless, but redundant Amazon calls; fix: skip the write when the Kindle already sits at or just past the target in the same block.
- Step 4 (token longevity, request rate over a few days) is still open.

### Phase 6: Send to Kindle

- A signed-in reader can send a local EPUB from a book they claim. Classic and New offer the action on active EPUB mappings with no linked or suggested Kindle document. The send route verifies the file exists inside a library or cache root. It prefers the original EPUB and takes its title and first author from EPUB metadata.
- The Kindle app API at `kd.amazon.com` allocates an upload slot. BookBridge streams up to 200 MiB from the same open file to the verified `zme-caps.amazon.com` HTTPS origin, using a separate session and rejecting redirects. After rechecking the reader, device and file, it submits the slot for archiving without target devices. The signed requests use the existing device key and raw PKCS#1 v1.5 padding over the SHA-256 digest. The returned SKU identifies the personal document.
- An upload receipt under the reader's device cache records the submission before the final request and retains a known SKU while linking is pending. A repeat with a known SKU retries the link. If Amazon's response is lost, the reader can explicitly retry after an hour after checking their Kindle library. A send already submitted to Amazon can finish if the reader disconnects while it is in flight.
- `POST /api/kindle/send/<abs_id>` saves the link and unopened state together. A sent document answers 404 until it is first opened on the Kindle, however long that takes; until then it logs "waiting to be opened" (INFO), never "no longer in the library" (found live 2026-12-08: five unopened sends would have warned after the original one-hour limit). Opening the document once supplies the GUID needed for writes. The next Kindle check or **Sync Now** can fill the Kindle from the reader's existing position while the other apps are settled. That initial handoff writes only to Kindle. The opening position becomes ordinary reading progress when the reader moves it or BookBridge confirms its write.

### Phase 7: send books without opening each one (approved and built 2026-12-08, not live-tested)

Both parts reuse `kindle_discovery.send_book` unchanged, so its refusals, the durable send receipt, the "uncertain" block and the sent-document placeholder apply to every automatic send.

**Shared: `send_missing(db, parser, user_id, since=None, limit)`.** The reader's eligible books: claimed (and, with `since`, claimed after it), active, an `.epub` as the send file, no linked or suggested document on the connected Kindle, no send receipt. Sent one at a time, oldest claim first, with a pause between sends; stops the run on a sign-in refusal or throttling. One run per reader at a time (the discovery-style reservation).

**7a: "Send new matches to my Kindle".** Per-reader checkbox in the Kindle section of Account → Integrations (`KINDLE_SEND_ON_MATCH`, per-user bool, default off). Switching it on records when (`KINDLE_SEND_ON_MATCH_SINCE`); only books claimed after that are sent, so turning it on never uploads the existing library. Hook: the reader's Kindle poller tick (already every 5 minutes per reader) runs `send_missing(since=…, limit=3)`. One hook covers every match path (match page, Discover queue, auto-match, shelf watch/acquisition) and books whose EPUB arrives after the match, and it survives restarts. Not a per-match checkbox: the read-along intent lives on the shared `Book` row, a Kindle intent is per reader and would need new storage plus edits to four match paths; the book page's "Send to Kindle" covers one-offs.

**7b: "Send my books to Kindle" (backfill).** A button in the same Kindle section, not automatic: every send adds a document to the reader's Amazon library and removing them is manual. Steps: run "Find my Kindle books" first (books already on the Kindle get paired, not sent twice); show "N books would be sent" with the list; on confirm, `send_missing(limit=20)` in the background with progress shown like discovery (sent / skipped / failed). Pressing it again continues with the rest.

**Tests:** eligibility (claimed-after cut-off, active, EPUB, linked/suggested/receipt excluded), ordering and limit, stop on auth/throttle, poller hook only with the setting on and a connected Kindle, the setting's on/off writes `…_SINCE`, backfill route auth/preview/confirm/progress, both settings spellings (`true`/`on`).

**Deploy:** restart (new per-user settings bootstrap on boot; no migration).

**As built:**
- `KINDLE_SEND_ON_MATCH_SINCE` is stamped by the per-user save (`_apply_user_integrations`) whenever the box is on without a valid start time, and cleared when it is off, so switching it off and on again never sends books added while it was off. It is not a field (not in `PER_USER_FIELD_GROUPS`) and is read straight from the reader's own credentials, so it needs no `CONNECT_MANAGED_KEYS` entry.
- A book with no claim time is never "new". `active` is `Book.status` (`get_books_by_status('active', user_id=…)`).
- The hook runs in `ClientPoller._poll_client` after each reader's Kindle poll, on a background thread; it only exists while `KINDLE_POLL_MODE` is `custom` (the default). Counting: `sent`; `failed` = failed, uncertain or sent-but-not-linked; everything else `skipped`. A sign-in refusal or throttling stops the run and logs through the persistent-condition logger.
- Codex review fixes (2026-12-08): a book BookBridge sent keeps a `sent-<sha256(abs_id)>` marker in the device's cache folder, so removing and re-adding it never uploads it again (the book page can still send it). Connecting a Kindle and the share-all bulk claim of a re-enabled reader restart the `…_SINCE` clock (`restart_send_on_match`); a disconnect forgets the last discovery result. Only uploads count toward the limits: refused books are skipped and the run goes on. An uncertain send stops the run like auth/throttling. The automatic path pauses for an hour after auth/throttling; a book Amazon refused is not retried by send runs for a day (in memory). Owner default: claims the reader did not make by hand (share-all fan-out of a new match, KOReader auto-claim, shelf watch) count as books added.
- Two readers who connect the same Amazon account each send their own copy: links and send records are per reader.
- Not handled: `migrate_book_data` moves links but not receipts/markers (keyed by the old abs_id).
- Backfill routes: `GET /api/kindle/send-missing` (preview list + run state), `POST /api/kindle/send-missing` (409 until a discovery run for the current device finished with nothing left unchecked, or while new matches are being sent; 202 when started or already running; `?books=0` returns the run state only). The page confirms with a dialog listing the books.

### Later

- **Highlights and notes.** The same sidecar carries them, and the write rules are known from the prior art. They would go through the annotation hub.
- **Store purchases.** Reading the position works for them too, but turning it into text would need the book's content. Not planned.

## Deploy

Phases 1, 2, 4 and 6: restart. Phase 3: migration + restart (start.sh runs `alembic upgrade head`). No rebuild; no new dependencies.

## Found while building Phase 1 (live, 2026-12-08)

- **`creationTime` is not an update time.** Both sidecar records still said `2026-12-08 18:57:39.0` after their locations moved twice (our write, then the Kindle's own sync: most_recent 93645, furthest 93792). Phase 4 cannot use it for freshness.
- **Downloads are not byte-stable.** A second download was the same size (534592) with 70 bytes changed in the header area (offsets 4203–4402). The decoded text was identical. Phase 3's cache must key on `content_size` or the decoded text, never on a file hash.
- **`has_more` was `true`** in the full listing that held all 3 documents. Whether later pages exist (and how to ask for them) is unknown. The client reads the first page and logs at INFO when `has_more` is set.

## Carried into later phases (Codex review of Phase 1, 2026-12-08)

- **Phase 2:** bind the pending PKCE state to the signed-in BookBridge user, keep the verifier server-side, expire it and use it once. The client already refuses a malformed token or an unusable key; show that as "reconnect". Token expiry and renewal remain unverified.
- **Phase 3:** keep "listing incomplete" (`complete: False`), "listing throttled" (`KindleRateLimited`, a deferred outcome, not an error or an empty library) and "confirmed absent" apart; never unlink because a document is missing from an incomplete listing. Scope the MOBI cache per account. `content_size` is an invalidation hint, not proof the text is unchanged. Concurrent downloads to one path are safe (unique temp file + atomic replace, last valid copy wins).
- **Phase 3 (from the Phase 2 review):** resolve credentials per user with no global fallback, and run discovery only when the reader's Kindle is enabled AND connected. Bind links and the MOBI cache to the connected device (serial), so reconnecting to another Amazon account never reuses the old links or cache blindly. Share the listing cooldown with the Test button (it is already per token in `kindle_client._next_listing_at`) and reuse a recent successful listing instead of a second call. Throttled = deferred, not failed and not empty. Disconnect must cancel in-flight discovery, and discovery must re-check that the same device is still connected before saving results.
- **Phase 4:** read the guid fresh from the sidecar before each write rather than trusting the one saved at link time. Reject negative or past-the-end offsets before computing pct. Snap to the real enclosing block, not just the nearest preceding `<p`. `set_position` returning False means the POST was accepted but not confirmed: still `record_write`, so a late-landing write is not mistaken for Kindle movement. Detect movement by comparing successive positions; never use `creationTime`.

## Carried into Phase 4 (Codex review of Phase 3, 2026-12-08)

- Register the client as `Kindle`. Require a current reader claim, an enabled connection and a `linked` row for that device (`get_linked_kindle_doc`). Revalidate before a remote write; discard in-flight results after a disconnect or reconnect.
- Read `most_recent` from the sidecar. Validate the byte offset against the decompressed MOBI markup, convert to a 0–1 fraction at the client boundary, and use the byte-to-text map for the passage. Empty, malformed or out-of-range reads leave progress alone.
- The linked document's MOBI may be missing from the cache (or have a new size): download it again before mapping, never map against a stale copy.
- Locate the target text in the same MOBI edition, use the hint percentage for repeats, snap to the real enclosing block, fetch the guid fresh before writing; missing guid → "open this document once on the Kindle". Keep backward writes and log the missing backward prompt. Record every accepted POST as an own write, including one whose read-back returns False.
- Poll sidecars only (five-minute default per linked book, the existing poll-mode controls). Detect movement from successive offsets, suppress own writes first, scope poll state to reader, device and document. Never use `creationTime`; never list the library on the poll path. Tests: the pinned 46401 passage, both directions, own-write suppression, invalid offsets, empty sidecars.

## Decisions (owner, 2026-12-08)

1. **Who gets it:** per-user. Every reader connects their own Amazon account.
2. **Backward moves:** write them anyway; log at INFO that the Kindle won't prompt.
3. **Poll interval:** 5 minutes per linked book by default.
4. **v1 scope** (not asked; the build prompt already scopes it): documents the reader already sent; sending books from BookBridge comes later.
