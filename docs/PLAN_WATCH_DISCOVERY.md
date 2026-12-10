# Unified Discovery and Watch Matching

## Phase 1 — Correct watch suggestion review (scope reset)

Worktree: `C:/Users/cporc/.devspace/worktrees/abs-kosync-enhanced-2c7391c7`.
Base: local dev `698591dd85cdea8e336a7fb12ffab92768306788` (includes PR #661).
Keep implementation uncommitted. The previous worktree is reference-only.

### Behavior and boundary

- Review uses the acting reader's saved watch suggestion, returning every saved
  audiobook candidate in its saved order and with its saved score. It does not
  rediscover candidates by title.
- Resolve the watched ebook by exact provider, book ID, and file ID. Legacy
  suggestions without file IDs require a unique matching filename within the
  exact provider book. Missing, ambiguous, stale or inaccessible suggestions
  fail closed with a clear error; never fall back to search.
- New watch suggestions capture the provider's ebook file ID when available.
- Classic and New share the review implementation, preserve the watched ebook,
  and preserve watch selections across tabs without leaking to unrelated forms.
- Only the original audiobook candidate may be queued from watch review;
  revalidate both identities on the server. Alternative or conflicting pairings
  return 409; queue persistence failure returns 500. Identical queue entries
  are idempotent; an ordinary unpinned queue entry upgrades only when the
  freshly verified book has exactly one ebook. Keep the pinned provider file
  ID even for single-file books.
- Match All hashes the verified provider file, not a same-named local or
  Grimmory copy. Preserve a pre-existing manual/device hash only when the
  mapping already names the same exact pinned provider ebook. Direct Storyteller linking during watch mapping must not reuse
  a cached or mounted artifact when provider access is denied. Exact shelf
  approval targets the provider book ID, including Kavita parity.
- Keep ordinary Discover, queue, and mapping behavior outside this scope.
  Saved audio candidates are a snapshot, not a promise of live availability.
  Full suggestion identity and approval lifecycle belong to Phase 2.

No strict Forge stages, transcript-source prefixes, backfill/maintenance,
Forge restart ownership or atomic persistence, read-along handoff, or
alignment-input changes. Existing downstream Forge/alignment behavior is not
made strict by Phase 1. No migration, restart, commit, merge or push.

### Verification

Regression tests cover the saved candidate snapshot, ebook pin and legacy
ambiguity, stale review, queue guard and persistence errors, user scope,
provider metadata and Kavita, exact mapping hash, and both UI shells.
The first complete suite passed (9670 passed, 16 skipped, 17 warnings,
223.31 seconds, exit 0); sixteen targeted revert checks failed as expected.
Claude review `agt_5be91ab2` found no blockers, one should-fix and three nits.
All four were addressed in scope (single-file queue upgrade, exact-pin hash
preservation, shelf and mapping failure diagnostics). Six follow-up revert
checks detected the corresponding regressions. Final suite: 9674 passed, 16 skipped, 17 warnings, 238.02 seconds, exit 0.
One independent re-check requested; no further implementation loop.

## Deferred: strict provenance through Forge/alignment (needs owner design)

The following four findings are from the old worktree's completed
`.pytest_cache/phase1-review/recheck6-wait.log`; `recheck6.log` only contains
the timeout notice. File/line references below are historical, not references
to the reset implementation.

1. **Blocker — src/sync_manager.py:3759:** Strict Match All verifies and hashes
   the watched ebook, but the alignment worker can then pick a cached or
   mounted namesake through ordinary acquisition. Resolve strict alignment
   input from the pinned provider file or verified Storyteller artifact and
   fail closed if it is unavailable.
2. **Blocker — src/web/storyteller_maintenance.py:35:** An uploaded strict
   Forge job has a UUID before it has a `verified_` marker. Running Storyteller
   backfill in that window can import a different recording's title-matched
   transcript. Persist the policy with the initial mapping and job, and make
   backfill honor it throughout the attempt.
3. **Should-fix — src/web/mapping_creation.py:191:** Reapproving an unchanged
   active mapping can set `verified_pending` while leaving its legacy
   title-derived alignment active. Apply the same provenance check to ABS
   and library-audio matches, and require a verified rebuild before reusing
   the map.
4. **Should-fix — src/services/forge_service.py:2039:** If SMIL fails and the
   audio client is disconnected, the worker exits with status `forging`.
   Reconnecting does not restart it, and the new admission guard rejects a
   fresh Forge. Reattach the saved attempt on reconnect or expose an explicit
   resume action.

These findings are deferred, not resolved by this reset. A real design needs
proper database columns and a migration, not encoded strings in job stages
or transcript sources. Owner design approval is required before implementation.

## Phase 2 — Suggestion identity and approval lifecycle

Design stable reader-scoped suggestion identity independent of the candidate
audio key. Carry the original suggestion identity through the match queue,
validate the chosen candidate and watched file, recheck stale/dismissed
suggestions at processing, and consume only the originating suggestion/shelf
after successful mapping. Handle retry, failure, multiple suggestions sharing
an audio key, and acquisition provenance without cross-reader or cross-book
effects. Remove the temporary alternative approval guard only after the
lifecycle is proven by regressions. Any migration requires separate review.

## Phase 3 — Structured metadata and shared matching rules

Unify normalized metadata and matching evidence between watch and Discover.
Investigate volume/series, title/author, editions, authoritative relationships,
and ambiguity handling. Compare scoring against saved fixtures before changing
thresholds or policy; preserve acquisition strictness.

## Phase 4 — Catalog completeness and discovery optimization

Investigate provider pagination, search result completeness, caching/indexing,
and targeted exact-identity lookups. Establish measurements and correctness
baselines first. Avoid exhaustive walks when known identities are available.

## Phase 4A baseline (2026-12-09)

**Scope:** Read-only live probe for user 1; static audit at local dev
`43fcf5821f95822eee2eb561eee401f510251d0b`. No source/tests, database,
provider content or deployed configuration changed. The bind-mounted live
source is what the probe imported; the running daemon may have loaded an
earlier version (not restarted or verified against the worktree byte for byte).
Do not use create_app for a strictly read-only probe: setup_dependencies invokes
initialize_database/DatabaseService migrations, settings bootstrap and user
reconciliation. Instead used DatabaseService readers with a process-local
SQLAlchemy session factory on SQLite mode=ro plus PRAGMA query_only=ON,
loaded existing settings, resolved user 1 credentials, and wired only the
read-only suggestion/catalog services and a single BookOrbit client per process.
No routes or watch processing methods invoked. Two processes total: initial
catalog/recall probe and a corrected recall probe using BookOrbit's actual
author normalization; each built the pool once, with 17 detail GETs each
(34 total, below the 150 cap). The second is the authoritative M3 baseline.

### M1 — Catalog completeness and actual refresh frequency

| Metric | BookOrbit user 1 |
|---|---:|
| Forced listing elapsed | 0.518330 s |
| Page size / pages | 200 / 13 (last: page 12, 75 rows) |
| Provider reported total (stable across pages) | 2,475 |
| Raw rows / unique cached rows | 2,475 / 2,475 |
| catalog_complete / _last_refresh_failed | true / false |
| Warm candidate-pool construction | 0.005805 s |
| Second probe cold pool (includes listing) | 0.458117 s |

Kavita not configured for user 1; no requests. Grimmory intentionally skipped.
ABS also unconfigured for user 1.

Container log window 2026-12-09 01:26:05 UTC to 2026-12-10 01:26:05 UTC
(Dec 8 20:26 to Dec 9 20:26 EST): 20,198 lines, first/last in-window
01:26:23 / 01:25:46, 43 BookOrbit Loaded events (1.79/hour), zero Kavita.
22 listings of 2,473 books, 3 of 2,475, 18 of 708 (separate user-sized
catalog, consistent with user 2 dashboard warm-up; counts are not evidence
of truncation). Larger listings: 25 (1.04/hour). UTC hour counts:
Dec 9 02=2, 03=3, 05=1, 10=3, 12=2, 13=2, 14=6, 15=5, 16=2,
17=4, 18=2, 19=1, 21=2, 23=3; Dec 10 00=3, 01=2; other hours zero.

Attribution from neighboring log lines (not stack traces):
- 36 events in 18 pairs within about 1–2 seconds of each other, each
  associated with dashboard warm-up and often audio bookmark scanning;
  startup/cold-cache cluster, not proof that every call originated in
  dashboard. UTC pair starts: Dec 9 02:43, 03:26, 10:47, 12:02, 13:09,
  14:02, 14:15, 14:49, 15:10, 15:41, 16:53, 17:40, 17:57, 18:37,
  21:58, 23:10; Dec 10 00:40, 01:22.
- 03:36:40: typed audio search (No Exit) followed immediately; likely
  fuzzy search cache fill. 05:27:06: confirmed shelf-watch refresh,
  followed by pool construction and Esoterica suggestion. Dec 10
  00:12:51: near ebook cover extraction, exact caller unknown.
- 10:38:22, 15:13:47, 19:58:20, 23:03:03: no discriminating nearby
  log marker; unknown (could be TTL/identity lookup).
- Two total shelf-watch candidate-pool log messages: 03:26:09 (startup,
  before the subsequent larger Loaded event; no proven refresh attribution)
  and 05:27:06 (confirmed). Thus one confirmed watch full walk in 24h
  = 0.042/hour; two pool constructions = 0.083/hour. Do not attribute
  all 43 walks to shelf-watch. Source at shelf_watch_service.py:475-477,
  845-847 builds lazily only after existing/throttle checks. Acquisition
  also invokes the same helper. Current global-mode polling, shelf-watch
  and reading-watch enabled; no per-tick forced refresh when no eligible
  book. This window includes many cold-start clusters and is not a
  steady-state load benchmark.

### M2 — Catalog walk call sites (dev 43fcf582)

Paths below are relative to src/. Frequencies are trigger-based unless M1
establishes an observed count. BO = BookOrbit, K = Kavita. A warm BO
get_all_books is a list copy, not a network walk; cold/stale (1h TTL) or
forced calls can walk. K has its own cache and completeness contract.
Direct references plus the important indirect identity paths:

| File:line / function | Trigger / frequency | Identity known? / action |
|---|---|---|
| api/bookorbit_client.py:572,577 _ensure_cache | Cold/expired cache, cooldown on failure | Depends on caller; fix known-ID callers not generic cache |
| api/bookorbit_client.py:587,589 get_all_books | Forced or TTL listing | No specific ID at this abstraction |
| api/bookorbit_client.py:593-604 clear_and_refresh | Explicit invalidation; no external BO caller located | No; explicit full refresh |
| api/bookorbit_client.py:673 _with_catalog_hits | Fuzzy typed picker search | No; retain broad search semantics |
| api/bookorbit_client.py:767 search_audiobooks | Empty query, e.g. watch or Discover audio pool | No; inventory genuinely required |
| api/bookorbit_client.py:816 get_all_ebooks | Empty query, inventory / suggestions | No; full listing appropriate |
| api/bookorbit_client.py:1493 get_book_by_id | Every ID lookup with cache miss and allow_refresh | Yes; prefer get_book_detail, normalize numeric IDs, preserve light shape where needed |
| api/bookorbit_client.py:1535 find_book_by_filename | Filename-index hit | Yes (indexed ID); avoid refreshing listing for already resolved identity |
| api/bookorbit_client.py:1697 find_book_by_title | Title fallback; no external caller located | No |
| api/kosync_server.py:4332 candidate_ids | Content-hash discovery, after manifest/known/cached candidates | Target hash only; may need uniqueness proof across catalog; don't shortcut on speculative ID |
| api/kosync_server.py:4435-4455 candidates | Legacy filename-hash discovery; active mapping IDs first, then catalog within remaining budget | Known active IDs already yielded; unknown target still needs bounded fallback |
| services/audio_repoint_service.py:114 _audiobook_catalog | Repoint planning on demand | No target BO ID; inventory required |
| services/shelf_watch_service.py:477,523,847 _build_candidate_pool | Once per eligible shelf/reading-watch pass, not every tick | Ebook ID yes, unknown audio ID; freshness needed for new audio |
| services/acquisition_service.py:1666 _hand_off | Completed acquisition with partner/candidates | Intended IDs yes, but ranking/ambiguity guard requires broad comparison; no unsafe single-ID replacement |
| web/dashboard_projection.py:376,379 _prefetch_bookorbit_authors | Dashboard projection/warm-up, cold sync listing or stale background refresh | Yes, wanted IDs already collected; targeted cached details plausible |
| web/suggestions_audio_catalog.py:109 get_searchable_audiobooks | Explicit full refresh (Discover) | No; keep |
| web/suggestions_audio_catalog.py:195 get_searchable_audiobooks | Discover coverage validation | No; reuses listing when warm |
| web/suggestions_ebook_catalog.py:362 get_searchable_ebooks | Full refresh only if audio role not loaded | No; shares refresh across roles |
| api/kavita_client.py:346 clear_and_refresh | Explicit invalidation, no external K caller located | No |
| api/kavita_client.py:352 search_ebooks | Empty search | No; inventory |
| api/kavita_client.py:402 get_book_by_id | Exact chapter/series read failed; allow_refresh fallback | Yes; exact lookup already attempted; distinguish not-found vs failure |
| api/kavita_client.py:423 find_book_by_filename | Filename/index miss, allow_refresh | Usually no; synthetic kavita_ID already tried exact detail at 415 |
| api/kavita_client.py:442 find_book_by_koreader_hash | Hash lookup with refresh allowed | No; complete listing required for uniqueness |
| web/suggestions_ebook_catalog.py:506,516 get_searchable_ebooks | Discover inventory / normal empty query | No; strict completeness for Discover |

Indirect BO known-ID callers of get_book_by_id: sync_clients/bookorbit_sync_client.py:68,74
(per-user and legacy resolution, each sync/poll; ID already resolved);
api/kosync_server.py:2155 (edition auto-map, ID known; 2165 already
allow_refresh=False but might lack audio detail); web/match_queue_processor.py:201
(forge-only naming), web/routes/forge.py:439 (manual forge naming);
api/bookorbit_client.py:410,414,2984 intentionally use allow_refresh=False
(cache-only edition/card helpers). utils/series_metadata.py:339-341 already uses
get_book_detail for BO, 342 generic library exact lookup. Kavita exact
identity callers web/kosync_ebook_identity.py:88 (no refresh),
web/shelf_watch_service.py:54 and web/suggestions_discovery.py:179
(use provider detail/get_book_by_id as appropriate). The generic
web/routes/integration_lookups.py:150 refresh endpoint is Grimmory-only;
not a BO/K caller. Do not change KoSync's hash identity/ambiguity safeguards.

### M3 — Known-good pair recall

17 active user-1 mappings with both sources BookOrbit; all 17 included,
no detail failures. Pool 829 BookOrbit audio candidates. 95% threshold.
Anchor reconstructed from detail, using BookOrbit _format_authors (the shelf
adapter does this), ShelfWatchService._extract_author, structured series and
_cached_edition_audio_ids. Used the existing scan and both auto-pair guards.
This is a detail-enriched recall baseline, not a replay of shelf cards:
the current shelf/continue-reading card projection omits series fields;
already-mapped edition shortcuts are deliberately excluded by
_bookorbit_edition_audio_match. Same-entry auto shortcut not invoked.
First pass using raw author dictionaries stringified all 17 authors and gave
9 auto-eligible; corrected second pass gives 14. Both gave 17 rank-one.
No thresholds or scores changed in code.

| Result | Count |
|---|---:|
| Rank 1 | 17/17 (100%) |
| Rank 2–5 / lower | 0 / 0 |
| Missing | 0 |
| Wrong winner / strictly higher wrong winner | 0 / 0 |
| Auto-eligible correct / wrong | 14 / 0 |
| Review required | 3 |
| Same provider entry on both sides | 2 |

Mean scan 35.90 ms, median 33.71 ms, max 71.95 ms (excludes detail);
mean detail GET 10.37 ms. Total listing 13 requests plus 17 detail GETs in
the corrected process, no extra per-audio detail requests.
Per-pair data (ebook ID -> audio ID, rank, score, auto):

| IDs | Rank | Score | Auto |
|---|---:|---:|---|
| 5141 -> 5141 | 1 | 100 | yes |
| 2680 -> 5387 | 1 | 89 | no |
| 5407 -> 5407 | 1 | 100 | yes |
| 2185 -> 5562 | 1 | 100 | yes |
| 2641 -> 5867 | 1 | 100 | no |
| 6018 -> 6021 | 1 | 100 | yes |
| 6369 -> 6374 | 1 | 100 | yes |
| 6483 -> 6485 | 1 | 100 | yes |
| 6536 -> 6540 | 1 | 100 | yes |
| 7263 -> 7264 | 1 | 100 | yes |
| 7283 -> 7284 | 1 | 89 | no |
| 7286 -> 7287 | 1 | 100 | yes |
| 7292 -> 7290 | 1 | 100 | yes |
| 1775 -> 7293 | 1 | 100 | yes |
| 5947 -> 7296 | 1 | 100 | yes |
| 7299 -> 7300 | 1 | 100 | yes |
| 7306 -> 7307 | 1 | 100 | yes |

Missing/wrong-winner list: empty. The three correct-but-review cases:
- Esoterica 1 -> Esoterica (subtitle Part 1: Liam's Awakening; series
  Esoterica Chronicles #1), score 89; volume-conflicting competitor also
  scored 89. One-sided title number + conservative volume guard.
- Warlock -> Warlock (Book One; series Book 1), score 100; conflicting
  candidate also scored 100, so guard correctly blocks fuzzy auto-pair.
- Nevermore -> Nevermore: Echoes, Book 1 (Unabridged) (Echoes, Book 1;
  series Echoes #1), score 89; title/volume asymmetry capped score.

**Metadata loss found:** all 829 pool candidates have empty subtitle, despite
367/829 (44.3%) audio light rows having nonempty subtitle. BO
search_audiobooks('') at api/bookorbit_client.py:756-769 drops the light
record's subtitle; BookOrbitAudioSourceAdapter reads it at
services/audio_source_adapters.py:834. Shelf/reading card projection at
api/bookorbit_client.py:2907-2915 and 2955-2965 also omits structured series
even though detail is already loaded. These are deterministic data-flow
gaps, not measured recall failures. Detail-based recall is a small,
selected positive sample; it does not prove precision against wrong pairs,
other providers or full library Discover classification.

### M4 — Saved Discover Pairs snapshot

Not in DatabaseService: dev's suggestions_state_store.py:102-166 reads
user-scoped JSON at DATA_DIR/suggestions_scan_cache_user_1.json.
Read that saved file directly (no scan or save). Completed 2026-12-03
23:17:18 UTC (18:17:18 EST), state complete; older than this measurement.
Inventory 1,726; mapped 156; ignored 1; 1,569 classified entries,
810 has_audio, 752 no_audio, 7 unknown (0.45%). All 7 unknown reason
candidate_search_incomplete. 23 entries have search_complete=false
(1.47%), including the 7 unknown; 23 reached 500 visits. 202,122 recorded
visits total, max 500, cap per ebook 500 (not global); 1,569 new,
0 reused, so 202,122 / 784,500 maximum theoretical visits = 25.8%.
598 total shortlisted candidates as stored. Stored classification elapsed
0.590442 s (not end-to-end scan duration). Source states BO audio complete
822; ebook complete 1,726. Other sources disabled/not configured. The
snapshot predates Phase 3/current live catalog; no fresh Discover measurement
was authorized. Discover explicitly uses structured_volume=False at
services/ebook_discovery.py:621; M3 therefore measures Watch, not Discover.

### Candidate fixes for Phase 4B (ranked by measured impact)

1. **Preserve existing metadata, no new I/O.** 367/829 subtitles lost,
   shelf card series omitted; three correct review cases, no evidence
   to relax scores. Add subtitle to BO search_audiobooks('') projection
   and pass detail series using extract_series_from_library_detail into
   shelf and reading card shapes. Existing _watch_volume_conflict and
   BookOrbitAudioSourceAdapter already consume these fields. Tests:
   cold/warm empty-query projection retains subtitle without detail GETs;
   shelf and reading cards preserve series incl. zero and Part N; Esoterica
   rank-one with correct volume, Warlock tie stays review, no new auto
   eligibility against legacy guard. Re-run recall with true card-shaped
   anchors and adversarial negative fixtures.
2. **Resolve capped Discover searches safely.** 23 incomplete / 7 unknown
   out of 1,569, all 23 hit budget. Inspect stored/fixture shortlist
   candidates and use existing AudioCandidateIndex.shortlist exact
   title/author/edition paths before fuzzy traversal; retry only incomplete
   anchors if needed with bounded work; preserve unknown when proof
   unavailable. Tests: high-fanout author fixture that currently hits
   500, verified match retrieved, cap exhaustion never becomes no_audio;
   unchanged complete classifications. No blanket cap increase or policy
   change without fixture evidence.
3. **Exact-ID resolution before listing on known-ID hot paths.** 13
   calls / 0.518s versus mean 0.0104s detail; 36/43 log events are
   cold-start-associated (not individually proven identity calls).
   Start with BookOrbitSyncClient._resolve_book_info and
   BookOrbitClient.get_book_by_id/cache-miss callers; use get_book_detail
   plus existing _build_light_info if shape needed, normalize ID types,
   keep bulk-listing semantics and fail closed on exact miss. Dashboard
   _prefetch_bookorbit_authors may use cache snapshot then bounded
   exact details for wanted IDs; benchmark before changing (bulk may
   win for large wanted sets). Tests: cold known numeric/string ID
   resolves via one detail, listing forbidden; wrong/missing ID never
   substitutes; two users isolated; dashboard authors correct on cold
   and stale, large set uses bounded strategy. Instrument refresh caller
   provenance in future (no logging change this phase) to confirm savings.
4. **Defer unnecessary watch pool build only if measured again.** One
   confirmed forced watch walk/24h, two pool builds; same-entry shortcut
   is currently after pool construction. Consider _same_entry_audio_match
   before _build_candidate_pool for eligible same-entry books if
   worthwhile; test zero listing for known same-entry, fresh newly added
   separate audio still discoverable and ambiguity rules unchanged.
   Low priority here.

Not worth doing now: pagination rewrite (2,475/2,475, complete); persistent
catalog/index or wholesale cache overhaul (0.52s walk, 6ms warm pool;
revisit larger libraries); lowering 95 threshold, removing conservative
volume guard or changing fuzzy scorer (17/17 recall, no wrong winners,
three intentional reviews); replacing exhaustive Watch scoring with
an approximate index (36ms per ebook); blanket Discover budget increase
(only 23 capped; classify safely first); suppressing all watch refreshes
would risk newly imported audio and saves little here; optimizing
unconfigured Kavita/Grimmory based on nonexistent measurements. Keep
KoSync manifest-first and uniqueness checks; no measured hash-discovery
latency in this read-only phase.

**Container/provider command audit:** two invocations of
`export MSYS_NO_PATHCONV=1; docker exec -i -w /app abs_kosync_enhanced python -B -u -`
with inline Python heredocs: first M1/M3/M4, second normalized M3 and metadata
projection. Each used existing configured auth (no manual login loops);
13 read-only POST /api/v1/books/query and 17 GET /api/v1/books/{id} per
process, 26/34 total; no other observed BookOrbit _make_request calls.
Authentication may use its existing login flow or API key; auth endpoint
not counted by the wrapper. Two invocations of
`docker logs --timestamps --tail 200000 abs_kosync_enhanced 2>&1`
piped to local Python to filter the same UTC 24h window and classify
neighboring markers. No other container/provider commands. No agents,
Alembic, commit, push, restart, source or test edits. No test suite run
because documentation-only and explicit read-only phase.

## Phase 4B — Retain BookOrbit subtitles and series

Worktree based on `89fed5c4`, uncommitted. Implemented only Phase 4A
candidate fix #1: preserve cached audio subtitles and forward the series
name/index from the detail already fetched for both Watch card lists.
No new production requests, settings, migrations, or thresholds.

- Saved fixtures: Watch scores unchanged; Warlock loses its competing
  volume. Discover ebook-to-audio scores unchanged. Audio-to-ebook uses
  existing subtitle scoring: Sorcerer 89→92.2, wrong volume excluded;
  Esoterica two wrong candidates excluded; Warlock 100→89 due to its
  unconfirmed ebook volume. All eight Watch outcomes unchanged. Subtitle
  fingerprints change, so Discover may classify once again.
- Read-only worktree-code probe (17 verified active pairs, one client):
  complete catalog 2,475 books, 829 audio candidates; subtitles 0→367.
  Real shelf-card projection, before/after on same snapshot: rank one
  17/17→17/17, correct auto-eligible 14→14, wrong winners/auto pairs 0→0,
  reviews 3→3. Esoterica/Warlock/Nevermore remain reviews. 13 listing
  POSTs and 17 detail GETs; no writes. This probe preceded the review fix.
- Reviewer `agt_1ac97a0a` found conflicting subtitle/structured series
  numbers could exclude the correct audio. Second read-only probe (13
  listing POSTs, zero detail GETs, one client): 411/829 have structured
  series, 148 have both structured and parsed subtitle numbers, 3 disagree
  (BookOrbit IDs 5150, 5658, 6333). The narrow Watch correction prefers
  known same-series indices over BookOrbit subtitle numbers, but preserves
  explicit title-number conflicts and the automatic-pairing gate. New
  adversarial tests fail before the correction in both Watch modes; the
  legacy tie remains a suggestion with the correct candidate retained.
  All eight original fixtures pass after the correction. Final full suite:
  9,738 passed / 16 skipped (exit 0, +17 vs baseline). The one permitted
  reviewer re-check returned no verdict despite being given the probe count.
  Independent sign-off is outstanding. The two-process
  live probe limit precludes a third live run of the corrected code.
- Known limitations: provider metadata can still be incorrect (one
  structured zero index in the audio catalog); the live 17-pair sample
  is not a false-positive audit of every possible pairing. The reverse
  Discover score changes may change judge routing. No live Discover scan
  or persistent suggestion writes were performed. Fixes #2–#4 deferred.

## Phase 5 — Improved review interface and match explanations

Improve candidate differentiation and explanations using structured evidence,
explicit ambiguity and availability state, and consistent Classic/New UX.
Show why a candidate was accepted, rejected or requires manual review without
misrepresenting a score as an authoritative match.

### Phase 5 done (2026-12-10)

Implemented in the isolated worktree based on `8e8d5b58`. Watch scans
record a reason without changing scores, order, thresholds or auto-pair gates.
New shelf/reading/acquisition watch snapshots keep the number of volumes
excluded by the existing structured filter. Both Discover shells share the
reason chips, tie/excluded-volume messages, and similarity wording; legacy
candidates do not acquire fabricated reasons. Existing 404/410 messages
are preserved. No extra production provider requests, settings or migration.

- Final focused run: 113 passed, 6 subtests passed. All twelve revert checks
  failed as intended, including a Classic-only omission (New passed),
  unsorted acquisition ties, partial-title priority, below-floor work and
  unfiltered legacy scan isolation; restored.
- Babel extract: exit 0, all new strings present, temporary POT only.
- Initial suite: 9,754 passed / 16 skipped / 17 warnings in 212.50s, exit 0.
  Final suite after review fixes: 9,756 passed / 16 skipped / 17 warnings
  in 202.08s, exit 0 (+18 passing tests vs Phase 4B).
- Single read-only worktree-code probe: ebook 2680, 829 audio candidates;
  5387 = 89.0 (same_series), 5407 = 61.1 (title_author),
  5861 = 60.4 (title_author); three conflicting volumes excluded, highest
  removed score 89.0, auto-eligible false. 13 BookOrbit listing queries and
  one detail GET; also one import-time GitHub version-check GET. SQLite
  mode=ro/query_only; no saved suggestions or provider writes.
- Independent reviewer agt_85d4f341: fix first, no blockers; fixed the
  tie message for appended acquisition candidates (highest saved scores,
  no reordering), preserved partial-title explanations and skipped extra
  edition work below the existing score floor. Final offline Esoterica
  fixture reproduced the live probe scores/reasons/count. The single live
  probe preceded these fixes; not repeated. Final re-check (same reviewer
  agt_85d4f341): ready, no blockers or should-fix findings. Nonblocking
  translation-placeholder style nit left unchanged. Status and diff hash
  identical before and after each review.
- Original pending snapshots keep their original metadata on acquisition
  merges, including the original excluded-volume count; no backfill of
  legacy rows or per-rejected-candidate records. No commit, push, restart
  or Alembic command.
