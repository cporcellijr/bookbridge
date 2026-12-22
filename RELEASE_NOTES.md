# Release Notes - 7.18.0

**BookBridge can now link audiobooks as you listen, and the New interface adapts Settings and My Integrations to the services you use.**

Choose how BookOrbit handles book resets, use BookOrbit for ebooks alongside Audiobookshelf audio, manage the shared catalog as an administrator, and switch the interface to Japanese. This release also reduces repeated ebook reads and tracker searches, improves connection handling, and updates Bridge Sync to 0.9.32.

## What's New

- **Settings shows the connections you use.** In the New UI, Connections shows services you have configured, and **Add service** sets up or restores others. Incomplete setup is flagged. Settings hides inapplicable options, puts tuning knobs under **Show advanced settings**, and reveals contextual and advanced controls with **Show all settings**. Search and direct links can reveal individual fields. **My Integrations** follows the same pattern for each reader with **Add integration** and **Show all integrations**. Saved non-default choices stay visible, and saved connections can still be managed. Classic keeps its existing layout.

- **Audiobooks you start listening to can link themselves.** Turn on **My Integrations → Audiobook discovery → Auto-link audiobooks I start listening to**. BookBridge checks unmatched Audiobookshelf and BookOrbit audiobooks you start (past 1%, before 70%) for ebook matches. Newly linked audiobooks are matched to your Hardcover, StoryGraph, Goodreads and Fable accounts. BookOrbit pairs a unique eligible exact BookOrbit ebook match automatically, sends other matches to **Matches to review**, and adds audio-only books when there is no ebook match. It checks the other ebook sources and waits for complete search results. A removed book stays removed until you have listened at least another 1%. Off by default. (#698)

- **Use BookOrbit for ebooks only.** Turn off **Settings → BookOrbit → Use BookOrbit as an audiobook source** when Audiobookshelf handles your audio collection. BookOrbit audiobooks are skipped by discovery, matching, listening watch, audio bookmark and progress sync, including the audio side of existing mappings. BookOrbit ebook sync continues. On by default. Contributed by [@poife](https://github.com/poife) in #705.

- **Choose how resetting a book affects BookOrbit.** In **My Integrations → BookOrbit → Advanced**, choose **Clear progress** (default, returns to the start without requesting history deletion) or **Clear state** (also requests BookOrbit's native reset to unread, including reading sessions, page statistics and history). Each reader controls this choice, and both interfaces show its effect before the reset and report incomplete resets.

- **Mapping Maintenance for administrators.** **Settings → Maintenance → Manage catalog mappings** lists catalog entries, claimants, status and sources, with readers' progress kept private. Check sources explicitly, filter unclaimed or confirmed-missing mappings, claim a mapping for yourself, or confirm a catalog-wide deletion. Personal Library deletion removes only your claim when other readers retain the mapping. (#701)

- **Japanese interface.** Choose Japanese under **Account → Language → Interface language**. Contributed by [@poife](https://github.com/poife) in #706.

## Changed

- **Long database sessions are logged.** When a database session lasts at least five seconds, the log records its duration, caller, commit time and thread to help administrators investigate stalls.

## Fixed

- **Audiobookshelf instant sync works with reader-only credentials.** Readers get their own listeners even when the administrator has no Audiobookshelf key, including when they add their keys after startup. The first progress change after connecting syncs promptly, and the log names the signed-in user. (#703)
- **Self-hosted Readest receives sync.** Set **Readest API URL** to your server under Settings → Readest. Book uploads and highlight sync follow that URL, and **Test connection** checks that it answers. (#708)
- **Bridge Sync works with VPN or proxy hostnames.** For addresses such as Tailscale MagicDNS, Bridge Sync tries the configured connection directly, resolving the premature DNS lookup failure. Update Bridge Sync to 0.9.32. (#521)
- **Syncing uses less disk, network and memory.** BookBridge skips repeat ebook character counts for unchanged positions and caches ebook length and validated locator comparisons until the file changes or the cache evicts them. Unresolvable Kavita positions in accessible, unchanged EPUBs are skipped between polls; chapter-start locators resolve correctly. (#697)
- **Books that never match a tracker stop slowing down syncs.** After a successful search with no confident Hardcover, StoryGraph, Goodreads or Fable match, BookBridge waits seven days before trying again, or tries immediately after you relink the audio or ebook. Failed lookups still retry soon.
- **Blank Grimmory shelf names disable shelving.** Matching, shelf watch and deferred aligned shelving honor an empty shelf name. Deleting a mapping removes only memberships with evidence that BookBridge added them to the same remote account and shelf, preserving ambiguous older memberships. Existing saved names are retained. (#702)
- **Batch Match reports unsuccessful selections.** Rejected items stay in the queue with their reason and **Retry** and **Remove** controls. Discover and Processing show actual matching outcomes. (#700)
- **Repair renamed legacy Grimmory ebooks without rebuilding alignment.** **Re-link Ebook** verifies a chosen remote edition against the original EPUB before saving its stable identity, preserving alignment, progress, transcripts and KoSync links. Incompatible or conflicting selections are refused. (#699)
- **Shelf watch pairs large BookOrbit read-alongs.** EPUBs over 100 MB can be hashed from disk. Tracker matching uses the ebook's own details when the read-along exceeds the memory limit.
- **Unpacked EPUB folders are skipped.** Folders with names ending in .epub are excluded from KOReader document lookup and filename matching.
- **Calibre book IDs are saved safely when requests overlap.** Concurrent saves of a Calibre book's ID use an atomic database update.
- **Series with non-Latin names stay separate.** Japanese, Chinese, Cyrillic and other non-Latin series names, and names differing only in punctuation, have distinct cards and expand independently. Contributed by [@poife](https://github.com/poife) in #713.
- **Series titles fit narrow series cards.** The New UI Cards view stacks covers above the title and author on narrow cards. Contributed by [@poife](https://github.com/poife) in #711.
- **Local Whisper works on GPUs without efficient float16.** With compute type set to auto, BookBridge uses float32 on older NVIDIA cards that lack fast float16.
- **Story recaps and AI matching work with Azure-style OpenAI-compatible servers.** When a server rejects the `reasoning_effort` argument, BookBridge retries the request without that argument.
- **Cryptography dependency updated.** The packaged image uses the newer cryptography library to pick up security fixes.

## Upgrading

Back up your `/data` directory, then pull the new image and recreate the container:

```bash
docker compose pull && docker compose up -d
```

- **Two database migrations** apply automatically at startup, for audiobook auto-link removals and persistent tracker match misses.
- **Self-builders:** rebuild the image to install the updated cryptography dependency.
- **Update Bridge Sync to 0.9.32** on your KOReader devices for the VPN/proxy hostname fix.
- Keep the pre-upgrade backup if you need to restore a prior version.

## Operational Notes

- **Automatic audiobook linking is off by default** and can be enabled in each reader's My Integrations.
- **BookOrbit audio is enabled by default**, and the new reset preference defaults to Clear progress.
- **Kindle sync remains disabled since 7.17.1**, including book sending and new device connections. Existing saved connections can be disconnected.
- **Existing Grimmory shelf names are preserved.** Leave the shelf name blank if you prefer to leave shelving to Grimmory.

Thanks to [@poife](https://github.com/poife) and everyone who reported issues for this release.
