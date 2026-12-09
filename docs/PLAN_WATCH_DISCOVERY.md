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

## Phase 5 — Improved review interface and match explanations

Improve candidate differentiation and explanations using structured evidence,
explicit ambiguity and availability state, and consistent Classic/New UX.
Show why a candidate was accepted, rejected or requires manual review without
misrepresenting a score as an authoritative match.
