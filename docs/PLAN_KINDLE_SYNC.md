# Plan: stock Kindle sync (Send-to-Kindle documents)

Status: Phases 1–5 are on local dev and verified live for the owner. Phase 6 adds Send to Kindle from the book page. Token longevity and request rate are still being observed.

## Goal

Sync reading position between BookBridge and the **stock Kindle reader** (no jailbreak, no KOReader) for books the reader sent with Send to Kindle (email or the web uploader), in both directions:

- Kindle → BookBridge: the Kindle's position drives ABS, KoSync, Storyteller and the rest like any other leader.
- BookBridge → Kindle: a position from listening or reading elsewhere reaches the Kindle as its own "Go to that location?" prompt.

Out of scope: Kindle Store purchases until Phase 8 (percentage only; their content is never downloaded), USB-sideloaded books (they never reach Amazon's cloud), PDFs (no text positions).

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
| pwr/KSP | unstated (NOASSERTION) | protocol facts (annotation write/delete XML); no code |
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

### Whole-feature Codex review fixes (2026-12-09)

Ten blockers, each with a test that fails without its fix (`KindleWholeFeatureReviewTest`, `KindleRelinkPollerTest` in `test_kindle_sync_client.py`; `KindleWholeFeatureSendReviewTest`, `KindleWholeFeatureRoutesReviewTest` in `test_kindle_discovery.py`).

- B1: a sync result that is skipped with nothing read (`location` None, no `updated_state`) no longer overwrites the stored state, so a sync while a sent document is still being prepared keeps its `kindle_sent` placeholder (shared fix in `sync_manager`'s follower-state save loop).
- B2: a first-open fill waiting out the follower-fill cooldown skips the book for that cycle instead of falling through to the targeted discrepancy path (which wrote other apps). A fill (`fill_if_absent`) writes only while the fresh Kindle offset equals the stored opening offset on the same `serial:doc` binding; otherwise it is skipped with nothing saved, so the reader's move is seen next read.
- B3: the poller treats a changed `kindle_doc` binding as initialization (cached, no targeted sync). Not changed: a delta-0 instant sync from another app still picks the furthest position among all apps (general behaviour, `_determine_leader` untouched).
- B4: re-matching a book to another ebook (single match, batch match, forge match) calls `kindle_discovery.forget_replaced_ebook`: every reader's Kindle links and Kindle position for the book, and their send markers and receipts, are removed, so the replacement can be sent. Same ebook saved again: kept. Not done in `save_book`: re-alignment renames `ebook_filename` for the same ebook, so a filename check there would unpair Kindles that hold the right book.
- B5: a write whose block start lies more than max(2000 characters, the sync threshold) before the matched passage (one wrapper `<div>` with `<br>`s) is skipped with an INFO line instead of collapsing toward 0%.
- B6: send runs are bound to the Kindle connection they started with; new-match runs also to the `…_SINCE` value they started with. Either changing stops the run (`stopped`/`cancelled`), checked before each book, before staging and right before the upload is submitted (`send_book(still_wanted=…)`). The backfill button posts the previewed book ids (`abs_ids`, at most 20) and only those are sent; a POST without them is a 400.
- B7: a discovery result is stored with the serial it ran against; the backfill check needs a result from the current connection.
- B8: the admin "Share Library" bulk claim restarts every active reader's new-match clock.
- B9: a document discovery linked (or the reader confirmed) leaves the same on-Kindle marker as a send, so removing and re-adding the book never uploads it; dismissing that pairing removes a discovery marker (never a send marker).
- B10: `KINDLE_SEND_ON_MATCH` is not shown on, nor saved from, the admin's per-user integrations page; only the reader's own Account → Integrations changes it.
- Not done (review "should fix" / nits, later): a shared per-connection cooldown for 401/429 across all Kindle calls; disconnect/delete leaving state rows and the send summary; untranslated messages.

### Phase 8: Kindle Store purchases, by percentage (planned 2026-12-08; needs the 8.0 probe before the design is final)

**Goal.** A book the reader bought in the Kindle Store, and also has in BookBridge as an EPUB from elsewhere, syncs its position both ways at percentage level. The Kindle and the other apps open within about a chapter of each other, not on the exact sentence.

**Why it is possible.** Reading positions of store books come through the same sidecar as sent documents (`type=EBOK&key=<ASIN>`). The book's total length is in the first record of its download, which is not DRM-encrypted: a 64 KB `Range` request on `FSDownloadContent` reads the header only. For joint MOBI6 + KF8 files, the length comes from the KF8 part (EXTH record 121 points at it). Source of the idea: OpenWhisper (natedwhite; no license file, but the author gave the owner express permission to reuse anything, owner 2026-12-08). Our `mobi_text.mobi_html` already reads `text_length` from record 0; following EXTH 121 to the KF8 part is new.

**Hard rules.**
- Never download or decrypt a store book's content: header bytes only.
- If Amazon ignores the `Range` header, stop reading after 64 KB and close the connection.
- No text, so no text confirmation: a store book is only ever *suggested*, and the reader confirms the pairing.

**8.0 probe (read-only, owner OK needed).**
1. Does the owner's account have store books, and does `syncMetaData` list them as `EBOK`? Our 12-08 probe (no type filter, `item_count=1000`) returned 13 `PDOC` and no `EBOK`: either the account has none, or the listing needs other parameters.
2. Sidecar `GET` for one store ASIN: are `most_recent_read`/`lpr` present, and in what unit?
3. A 64 KB `Range` request for the same ASIN:
   - Does it answer 206?
   - Is it `BOOKMOBI` (byte offsets and `text_length` usable), or a KFX/YJ container (different position units: unsupported until shown otherwise)?
   - Does `location / text_length` match the percentage the Kindle shows?

**8.0 results (live, 2026-12-09, owner's free store book, ASIN B093GVNHQV, Kindle showed 8% at the end of chapter 1):**
1. `syncMetaData?type=EBOK` lists store books: 48 `EBOK` + 14 `PDOC`, `has_more` true. A book bought minutes earlier was **not** in the listing (paging or delay). Probes used its ASIN directly.
2. Sidecar `GET type=EBOK&key=<ASIN>` → 200, same JSON shape as PDOC: `kindle.most_recent_read` and `kindle.lpr`, both `location` 11760. The record id `…-EBOK-furthest-page-read` confirms the type.
3. `FSDownloadContent?type=EBOK` with `Range: bytes=0-65535` → **206**, `Content-Range: bytes 0-65535/606952`, `application/x-mobipocket-ebook`.
   - It has the 60-byte Amazon prefix, then `BOOKMOBI`: MOBI6 (version 6, UTF-8, compression 2).
   - **Encryption type 2** (DRM): the text records are encrypted, but record 0 is readable.
   - `text_length` = 137437. EXTH 121 = 0xFFFFFFFF: no KF8 part in this book.
4. 11760 / 137437 = **8.56%**, and the Kindle showed 8%. **The percentage maths matches.**
- Still unknown:
  - other store books may be joint MOBI6+KF8, or KFX-only (one sample so far);
  - how to find new purchases when the listing misses them.
- **8.3 write probe (owner OK, 2026-12-09):** `POST ?type=EBOK` with `<book key="<ASIN>" type="EBOK" guid="<from sidecar>"><last_read begin="34359" pos="34359" …/>` (25%) → 200, empty body. The read-back shows `most_recent_read` and `lpr` both at 34359 (Amazon raised furthest itself, as with PDOC). **On the device:** after Sync the owner had to choose the sync from the menu (no automatic prompt; possibly too soon after the write, as with PDOC in Phase 5). It landed at **26%, start of page 21 of 82**: the Kindle snaps to the start of the page holding the offset. **Store-book position write is proven** for this MOBI6 book.

**8.1 Pairing.**
- Store books appear in "Find my Kindle books" as suggestions, matched on title and author with the existing title rules.
- `user_kindle_links` gains `content_type` (`PDOC` default, `EBOK`): additive migration. A link of either type still means one document per book.

**8.2 Read.**
- `KindleSyncClient` reads `pct = location / text_length` for an `EBOK` link, with `text_length` cached per ASIN and content size.
- Same poller tick, own-write suppression and fingerprints as PDOC.
- **Open:** how `_determine_leader` and the follower path handle a leader with a percentage and no text. Find the precedent before designing; do not add a new path in `sync_manager`.

**8.3 Write.**
- `pos = round(pct × text_length)` for `type=EBOK`, guid read fresh before the write, as for PDOC.
- Whether the Kindle accepts an arbitrary byte offset (it may snap to its nearest position) is verified on the device before this ships.

**Limits to tell the reader.**
- The store edition and the reader's EPUB differ in front and back matter, so expect a few percent of drift.
- KFX-only store books are not supported unless 8.0 shows a usable length.

**Tests.**
- header parsing: MOBI6, joint KF8, not-MOBI → unsupported;
- 206 vs 200 handling (never more than 64 KB read);
- pct read and write round trip;
- EBOK pairing is suggested only;
- the migration base→head.

**Deploy:** migration + restart.

### Phase 9: Highlights and notes (probed 2026-12-09; 9.1 merged/deployed, 9.2 built in worktree)

**Goal.** Highlights and notes made on the stock Kindle, in a linked Send-to-Kindle document, show up on the reader's other apps through the annotation hub. Highlights made elsewhere show up on the Kindle. Deletes travel both ways.

**Proven live (2026-12-09, owner's Kindle, A Psalm for the Wild-Built):**

| | Read | Create | Delete |
|---|---|---|---|
| Highlight | ✅ incl. colour | ✅ shown on device after Sync | ✅ removed from device after Sync |
| Note | ✅ | ✅ shown on device | ✅ (only with the note text, see below) |

**Protocol facts (each from a live read-back).**
- **Read:** the sidecar GET that Phase 4 already makes returns one record per annotation in `payload.records[]`, next to the position records:
  - `{"type":"kindle.highlight","startPosition":"144365","endPosition":"144500","annotationId":"a2bb…","creationTime":"2026-12-09 13:31:28.0","lastModificationTime":"…","metadata":{"mchl_color":"pink"}}`
  - `{"type":"kindle.note","text":"Test note. ","startPosition":"144498","endPosition":"144500","annotationId":"a1d3…",…}`
  - Positions are strings holding MOBI byte offsets, the same coordinates as `last_read`. `endPosition` is the **last byte of the last character** (inclusive).
  - There is no text in a highlight record: the text comes from our decoded MOBI. The `byte → char` map gave the exact sentence on the owner's screen.
  - Times are UTC, with no zone in the string.
  - A highlight without `metadata` is yellow.
- **Notes are separate records.** A note has no reference to its highlight. The Kindle anchors it on the highlight's **last character** (same `endPosition`), so pair a note with the highlight that shares its `endPosition`. A note with no partner is a standalone note. The Kindle appends a trailing space to note text.
- Adding a note does **not** change the highlight's `lastModificationTime`. Change detection must look at both records.
- **Write:** the same POST as `last_read` (`?type=PDOC`, no `key=`, XML with no whitespace, fresh guid), with these children:
  - `<highlight action="create" begin="A" end="B" timestamp="T"/>`
  - `<note action="create" begin="E" end="B" timestamp="T">text</note>`, where E is the first byte of the highlight's last character.

  The reply is 200 with an empty body and **no annotation id**. The ids appear on the next sidecar read.
- **Delete:**
  - `<highlight action="delete" begin end timestamp/>` removes the highlight, matched by its range.
  - `<note action="delete">` **with no text silently does nothing** (200, note stays). With the note text as the element body, it works.
- **Unverified:**
  - `action="modify"` for note edits;
  - a colour attribute on create;
  - whether a note edited on the Kindle keeps its `annotationId`;
  - `kindle.bookmark` records (page bookmarks).
- The write format comes from pwr/KSP `src/handlers/sidecar.py`, a proxy that parses what real Kindles upload. Its licence is unstated (NOASSERTION): protocol facts only, no code.

**Design: an annotation-hub spoke, modelled on `KavitaAnnotationSync`.**
- **Where it lives:**
  - `src/services/kindle_annotation_sync.py`, called from `AnnotationSyncService.run_cycle` like the other spokes.
  - Spoke key `@kindle`, per-reader setting `KINDLE_ANNOTATION_SYNC` (boolean, default off; use `/add-setting`).
  - Runs only when the reader's Kindle is connected and the book has a `linked` row for that device (the `KindleSyncClient` rules).
- **Hub columns** (additive migration on `koreader_annotations`):
  - `kindle_annotation_id` (String, the highlight's id; indexed) and `kindle_note_id` (String);
  - `kindle_version` (the pair's newest `lastModificationTime`);
  - `kindle_synced_at`;
  - `kindle_binding` (`serial:doc_id`; a relink resets the rows);
  - `kindle_pending`.

  Same roles as the `kavita_*` columns, plus the note id because one hub row is two Kindle records.
- **Pull** (one sidecar GET per linked book per cycle):
  1. Pair notes to highlights.
  2. Take the highlighted text from the cached MOBI.
  3. Find it in the EPUB: the highlight text plus about 40 characters of MOBI context each side, normalised (quotes, dashes, whitespace), with the Kindle percentage as the tie-breaker for repeats. This turns the range into EPUB chapter offsets, and `BookFusionOffsetResolver.offsets_to_xpointers` turns those into `pos0`/`pos1`.
  4. Pass adds, edits and gone records to `apply_spoke_annotations(…, trust_positions=False)`, as Kavita does.
  5. Map the colour: `mchl_color` → KOReader colour.
  6. A highlight the EPUB can't place is skipped with a persistent-condition INFO, never guessed.
- **Push:**
  1. Take the hub row's EPUB text (`xpointer_to_offsets`).
  2. Find the same passage in the MOBI text, with context and a percentage hint.
  3. Compute byte `begin` and inclusive `end`.
  4. POST the highlight and note in one body, after recording `kindle_pending=create` with the binding first.
  5. Bind the new ids on the next read **by place** (begin/end), since the reply carries none. This is Kavita's lost-reply pattern.
  6. Deletes send the highlight range, plus the note with its text.
  7. Note edits: first probe `modify` on a throwaway highlight. If it doesn't work, use delete + create.
- **Echo and safety:**
  - A row the hub got from the Kindle is never pushed back (existing spoke ack state).
  - Audio-bookmark rows (`AUDIO_BOOKMARK_SOURCES`) are never pushed (owner decision).
  - Pushes are capped per book per cycle, as `_MAX_PUSH_PER_BOOK` does for Kavita.
  - The pull respects `_throttled_until` from `kindle_sync_client`.
  - Amazon errors go through the same persistent-condition logging.
- **Cost:** one extra sidecar GET per linked book per highlight-sync cycle. Sharing Phase 4's 5-minute read is possible later but couples two daemons. Not in v1.

**Decided (owner, 2026-12-09).**
1. Write colour: send no colour attribute; pushed highlights are yellow on the Kindle. Colour on write may be probed later.
2. Audio-bookmark rows (`AUDIO_BOOKMARK_SOURCES`) are never pushed to the Kindle.
3. Kindle page bookmarks (`kindle.bookmark`) are out of v1: ignored on pull, never pushed.

**Order.**
- 9.1 pull only;
- 9.2 push create + delete;
- 9.3 note edits (after the `modify` probe).

Each step is live-verified on a linked book with a throwaway highlight, and cleaned up afterwards.

**Tests.**
- The pinned 144365–144500 sentence, end-inclusive;
- note pairing by `endPosition` and an unpaired note;
- a repeated phrase resolved by context, then by the percentage hint;
- a lost create reply bound by place;
- note delete carries its text;
- a relink resets the rows;
- the setting is off, or the Kindle is disconnected → no calls;
- the migration base→head.

**Deploy:** migration + restart.

**As built — 9.1 pull only (2026-12-09; merged as `8870d679`, deployed with migration).**

- New `KindleAnnotationSync` in the annotation cycle, gated by the explicit per-reader
  `KINDLE_ANNOTATION_SYNC` setting (default false, no admin environment inheritance).
  Rechecks the connection, claimed link, setting and ebook mapping before applying a snapshot.
- `get_annotation_records` preserves every sidecar record; an unopened, malformed,
  wrong-document or unavailable snapshot cannot tombstone rows. No Amazon annotation POSTs.
- Shared annotation repository accepts Kindle string IDs without changing existing integer
  IDs. The note ID and device/document binding are saved in the same transaction as the row
  and spoke ack. Standalone notes use `note:<annotationId>` as the primary spoke ID and
  retain their raw Kindle note ID separately. Ambiguous end-anchor groups are not paired.
- Exact normalized matching uses the BookFusion chapter mapper directly (avoids reparsing
  the spine for each match and anchors the end in the last selected node). Text normalizes
  curly quotes/dashes/whitespace and retains the raw character offsets. Short selections
  need at least 12 matching context characters. Equal context scores require a unique
  percentage match within five percentage points, separated from the next candidate by
  at least 0.1 percentage points; otherwise skip. Cross-spine ranges are skipped.
- Note and highlight timestamps are independent: newest timestamp plus note ID, with
  content comparison at an unchanged version only when the hub has no unsent edit.
  Existing bound positions stay canonical, as with Kavita; Kindle-side range changes
  under a reused ID have not been established by a live probe.
- Rebinding clears the old spoke columns and ack after a successful snapshot without
  interpreting the old copy as deleted. The spoke shares the progress client's
  throttling/error handling; its MOBI download lets Kindle errors reach that handler.
- Migration `a9d4c7e2b6f1` adds the six columns and ID index. Eight migration head
  expectations advanced, without removing their previous coverage.

**Automated verification:** focused 74 passed / 54 subtests / 1 warning; full suite
9575 passed / 16 skipped / 17 warnings, exit 0, 210.34 s (worktree baseline 9553
passed after the documented 57 ignored Omni tests, +22). Temporary SQLite base→head
verified. Pinned 144365–144500 regression uses synthetic markup with the exact offsets,
not the owner's cached book.

New tests (20 in `tests/test_kindle_annotation_sync.py`, two in
`tests/test_kindle_client.py`):

- `test_pinned_144365_144500_end_inclusive`
- `test_inclusive_utf8_and_entity_ends`
- `test_invalid_and_partial_ranges_never_approximate`
- `test_repeat_uses_context_before_position`
- `test_equal_context_uses_percentage_hint_or_skips_tie`
- `test_adjacent_blocks_map_but_cross_chapter_highlight_does_not`
- `test_notes_pair_only_on_unique_end_and_bookmarks_are_ignored`
- `test_duplicate_or_malformed_ids_refuse_snapshot`
- `test_pull_add_note_color_exact_xpointers_and_ack_without_echo`
- `test_note_added_removed_and_edited_without_highlight_timestamp_change`
- `test_deleting_remote_highlight_tombstones_it`
- `test_unavailable_or_invalid_snapshots_never_tombstone`
- `test_unplaceable_highlight_is_skipped_and_bookmarks_ignored`
- `test_standalone_note_maps_one_character_with_context`
- `test_relink_clears_spoke_binding_without_tombstoning_old_rows`
- `test_off_disconnected_and_unlinked_never_call_amazon`
- `test_on_spelling_enables_spoke_and_no_admin_env_fallback`
- `test_disconnect_during_read_discards_snapshot`
- `test_rate_limit_is_shared_with_position_sync`
- `test_base_to_head_on_temporary_sqlite_has_all_additive_columns`
- `test_annotation_records_keep_every_highlight_and_note`
- `test_annotation_records_distinguish_empty_from_malformed_snapshot`


**9.1 gate update:** The live branch status records the merge and a healthy migration/restart
at 10:10 on 2026-12-09, but the spoke was still off for every reader and not itself live-exercised.
The 9.2 implementation was requested separately against this merged base; neither phase's
end-to-end spoke validation is claimed here.

**As built — 9.2 push create + delete (2026-12-09; isolated worktree, uncommitted).**

- The existing per-reader setting is now labelled "Sync Kindle highlights and notes". No
  migration or position/client-cycle logic change. The validated sidecar snapshot supplies
  the current GUID, record IDs, occupied ranges and exact raw note text.
- The reverse projection requires single-spine xpointers and corroborating hub quote,
  normalizes text and uses the same 40-character context and guarded percentage tie-break
  as pull. Convert the winning plain-text range to inclusive MOBI bytes and round-trip it
  before writing. A note is anchored on the first through last byte of the final character,
  including UTF-8 sequences and encoded entities.
- POST compact signed XML with no key query parameter; one highlight and optional note per
  request, no colour attribute, no modify action. Record `kindle_pending=create:A:B` and
  the current binding before submission. No acknowledgement based on HTTP 200 alone.
  A later snapshot binds a unique matching highlight by exact range, records both IDs and
  acknowledges the observed hub version only if its note matches. Local colour is retained.
- An ambiguous or absent read-back leaves the durable reservation in place, including a
  lost response or throttle error. Never blindly resend; if an operation never landed,
  recovery requires explicit inspection/reset of the pending marker. A definite 401/403
  auth refusal clears that marker; the next attempt still starts with a fresh snapshot.
  A partially created highlight without its intended note can bind, but the missing note
  stays unacknowledged for 9.3. Overlapping existing/pending ranges are deferred because
  Kindle overlap/merge semantics are not established.
- For a local tombstone, select the actual remote IDs in the current snapshot and delete
  the highlight plus any uniquely paired note using its raw, untrimmed text. A standalone
  note sends only its note operation. If the next read still shows the note alone, suppress
  the orphan import and retry only the note. Ack the tombstone only when both records
  are absent. Ambiguous same-end/range groups are deferred rather than deleting a stranger's
  annotation. If a pending create arrives after local deletion, bind the tombstone and
  remove the late-created remote records.
- Recheck the reader, claim, device, link, setting, mapping and throttle before writes,
  and re-read hub row version/deletion state before a POST. No new audio-bookmark, point
  or unbound Kindle-origin exports. Cap 50 attempted POSTs per book per cycle. Local note
  edits on bound records wait unacknowledged for 9.3; an unsupported style-only difference
  is acknowledged without sending a colour change. Existing remote edits still follow
  the 9.1 pull semantics.
- Repeat conditions use the persistent-condition logger; POST-attempt counts are distinct
  from read-back-confirmed creations/deletions.

**Automated coverage:** 17 new tests (14 spoke/placement, 3 client); focused 91 passed,
60 subtests passed, 1 warning. Full isolated-worktree suite: **9609 passed / 16 skipped / 17 warnings**,
exit 0 (231.75 s), +17 versus the 9592-test worktree baseline (57 ignored Omni
tests are present only in the live checkout).

In `tests/test_kindle_annotation_sync.py`:
- `test_inverse_byte_placement_includes_utf8_and_entity_last_character`
- `test_push_create_reserves_before_post_then_binds_on_next_snapshot`
- `test_lost_create_reply_does_not_resend_and_late_read_binds`
- `test_push_delete_uses_raw_note_and_waits_for_readback`
- `test_partial_delete_retries_only_remaining_note_without_import`
- `test_delete_already_absent_is_acked_without_post`
- `test_delete_pending_create_binds_late_then_removes_it`
- `test_standalone_note_delete_has_no_highlight_operation`
- `test_note_edits_on_bound_row_are_not_pushed_or_acked`
- `test_audio_highlights_and_page_bookmarks_are_not_pushed`
- `test_unplaceable_and_overlapping_hub_ranges_are_skipped`
- `test_per_book_post_cap`
- `test_disconnect_after_mapping_stops_push`
- `test_push_throttle_blocks_further_requests_and_keeps_uncertain_create`

In `tests/test_kindle_client.py`:
- `test_annotation_create_delete_xml_exact_and_escaped`
- `test_annotation_post_uses_signed_pdoc_url_and_no_readback_claim`
- `test_annotation_write_rejects_empty_note_delete_and_modify`

**Live gate:** No multi-highlight POST probe, actual Kindle write or device verification
was performed in this worktree. Use the conservative one-highlight-plus-note fallback
until the multi-element probe proves otherwise. After owner-approved merge and restart,
verify the 9.1 import and 9.2 create/bind/delete/cleanup sequence on the designated
throwaway range in A Psalm for the Wild-Built, preserving the owner's pink highlight
and note. Do not begin 9.3 until its modify probe.

**9.2 deploy:** restart (no new migration).

**9.1 + 9.2 live (2026-12-09):**
- **Pull:** the 10:25 cycle imported the owner's pink highlight with its note onto the exact sentence.
- **Push:** a BookOrbit highlight was POSTed at 10:41. The read-back bound it at 10:56 (`1 pending creates confirmed`), and the owner saw it in the iPhone Kindle app.
- **Not yet observed:** the two pending highlights on `bookorbit:5313` wait for that sent document's first open.

### Phase 10: Fast Kindle trigger (built 2026-12-09)

**Goal.** A Kindle position reaches the other apps within about 30 s of the reader putting the Kindle to sleep or closing the app, instead of up to 5 minutes. The idle cost (one counter read per reader every 30 s) does not grow with the number of linked books; each detected change costs a normal poll and highlight pass.

**Facts (live, 2026-12-09, owner's account).**
- **The Kindle uploads its position only at three moments**, never while reading:
  - **open:** e-ink only, and it sends the device's OLD position first, before its jump prompt;
  - **sleep:** e-ink;
  - **app close:** iPhone.

  Evidence: no upload in ~9 min of app reading, nor in ~10 min of e-ink reading.
- **The account counter catches every upload.** Every sidecar reply carries `syncToken` = base64(`<uuid>~~<n>`), where `n` is one write counter for the whole Amazon account. It moved with every device upload: app close 44082→44087, e-ink open 44091, e-ink sleep 44099. It also moves on our own writes (BookBridge's 11:01 write-back, 44095). Any document's sidecar shows the same counter.
- **Cost of the 5-minute poll:** the app's 10:57 close position (263077, ~85.6%) was never synced. The poll did not run before the e-ink's stale open upload (59401, ~21%) replaced it at 11:01.
- **The guard already handles stale opens.** At 11:01 the leader logic treated the 21% stale upload as a low-confidence single-client delta. Audio led and the Kindle was rewritten to 254226, so no app rewound. The 11:12 sleep upload led correctly ("genuine forward move ahead of stationary peer").

**Design: hook the existing poller loop, no new daemon.**
- **Where:** `ClientPoller.start` already runs every 10 s and calls `_watch_bookorbit_recent` each tick (`src/services/client_poller.py:151-160`). Add a sibling, `_watch_kindle_account`, built the same way.
- **Per Kindle target:** for each reader with a connected Kindle (`_poll_targets('Kindle')`, :232), at most every 30 s:
  1. Make one sidecar GET for one of their linked documents: the first linked one, kept while it answers; a 404, empty body or unreadable counter moves to the next at the following 30 s tick.
  2. Decode the counter.
  3. If it differs from the last value seen for (reader, device serial), run that reader's Kindle poll now through the existing `_poll_client_for_user('Kindle', …)`. That keeps the fingerprint compare, own-write suppression and leader guards exactly as they are.
- **First value seen:** a baseline only, never a trigger.
- **Throttling:** respect `_throttled_until` and `_amazon_error` from `kindle_sync_client`.
- **Own writes:** they move the counter too, so each one causes an extra position poll and highlight pass that normally finds nothing (the write tracker covers the position echo). Accepted; do not try to predict counter values. Measure the real rate during audio playback.
- **Keep the 5-minute poll as the fallback**, unchanged.
- **Cost:** about 120 counter GETs an hour per idle reader. Each change adds one position GET per active linked book, one annotation GET per linked book (when highlight sync is on) and any document downloads. With 14 books, a change every 5 minutes is about 340 extra GETs an hour; every minute, about 1,700. The 5-minute poll is about 170 an hour today.

**Decided (owner, 2026-12-09).**
1. **Interval:** a fixed 30 s, no setting.
2. **Highlights ride the same trigger:** a counter change also runs that reader's Kindle annotation sync (`KindleAnnotationSync.sync_user`) right away, in a background thread. It is gated as now: `KINDLE_ANNOTATION_SYNC` is on for the reader and the highlight interval is not 0. It never overlaps a running annotation cycle.

**Tests.**
- The counter decodes from a real `syncToken` shape.
- The first value seen is a baseline, not a trigger.
- A change triggers exactly one poll for that reader only; no change triggers none.
- The 30 s spacing holds per reader.
- A throttle skips the read.
- A disconnected Kindle, or no linked documents, makes no calls.
- A 404 on the probe document falls back to another linked document.
- Our own write causes at most one extra poll and no sync.

**Live verification.**
1. Read on the e-ink Kindle and let it sleep. Expect `Kindle leads` in the log within about 30–40 s.
2. Repeat with the iPhone app close.
3. Open on the e-ink Kindle to confirm the stale open upload is still ignored.

**Deploy:** restart.

**As built (2026-12-09).**
- `ClientPoller._watch_kindle_account` runs on the poller's 10 s loop whatever the Kindle poll mode is, gated on `INSTANT_SYNC_ENABLED`. It makes at most one counter GET per reader every 30 s, failures included.
- The counter is kept per (reader, device serial). A device change during a read drops that reply and its error.
- **First value:** the baseline. It also caches start positions for linked active books the poller has not seen yet.
- **Change:** that reader's position poll runs for every active book. Books with no cached position count as moved, so a failed priming read or a newly linked book still syncs. Then `AnnotationSyncService.sync_kindle_user` runs in a thread (late-bound by `web_server`). It takes the annotation lock non-blocking; if a cycle holds it, that highlight pass waits for the next change or the scheduled cycle.
- **Unchanged counter:** books whose read failed are re-read for up to 3 ticks, and books held for settle-wait are re-checked and released once still.
- Only reads were added. The triggered highlight pass can still push pending Phase 9.2 creates and deletes, as the scheduled cycle does.

**Review (Codex, 2026-12-09).**
- **Fixed:** an account change consumed by a failed read; a held settle-wait never released; incomplete priming; an old connection's 429 throttling the new one; the type hint; shared condition-logger state in tests; the tests now include real-poll cases.
- **Not changed:**
  - A pending trigger is not kept when the annotation lock is busy. The scheduled cycle covers it.
  - The prefix of the counter token is not validated. The token comes from Amazon over TLS, and a false change only costs one poll.
  - The in-flight own-write window predates Phase 10: `record_write` runs after `set_position`'s read-back, and the follow-up sync cycle waits on the sync lock.
  - Shared throttling across discovery and send is still a follow-up.

**Verification:** full suite 9630 passed, 16 skipped (exit 0). The cold-start, failed-read retry, cold-priming and settle-release tests each fail with their piece of the fix reverted. Not yet live.

### Later

- **Store purchases' highlights.** Out of scope: we never download store content (Phase 8), so a byte range can't be turned into text.

## Deploy

Phases 1, 2, 4 and 6: restart. Phase 3: migration + restart (start.sh runs `alembic upgrade head`). No rebuild; no new dependencies.

## Found while building Phase 1 (live, 2026-12-08)

- **`creationTime` is not an update time.** Both sidecar records still said `2026-12-08 18:57:39.0` after their locations moved twice (our write, then the Kindle's own sync: most_recent 93645, furthest 93792). Phase 4 cannot use it for freshness.
- **Downloads are not byte-stable.** A second download was the same size (534592) with 70 bytes changed in the header area (offsets 4203–4402). The decoded text was identical. Phase 3's cache must key on `content_size` or the decoded text, never on a file hash.
- **`has_more` was `true`** in the full listing that held all 3 documents. Whether later pages exist (and how to ask for them) is unknown. The client reads the first page and logs at INFO when `has_more` is set.

## Probed after Phase 7 (live, 2026-12-08, ideas from OpenWhisper)

- **`syncMetaData?item_count=1000`** still answered `has_more` true (13 PDOCs). Not the paging fix.
- **Sidecar `syncToken`:**
  - The value is `base64("<uuid>~~<n>")`, where `n` is one write counter for the whole account.
  - It stays the same across reads. Any write bumps it, even rewriting the same location (`creationTime` does not move).
  - `md5` differs on every read.
  - Not used: comparing offsets plus the write tracker already covers what it would tell us. Using it to detect change would also turn a write that doesn't move the position into a sync cycle that does nothing.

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
