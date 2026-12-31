---
description: "Every BookBridge environment variable: what only the environment can set, and every setting with its default, for Docker Compose installs."
---

# Configuration reference

This page is for setting BookBridge up with environment variables in Docker Compose. Most people never need it. Most saved settings can be changed in **Settings** or **My Integrations**. Environment-only controls are listed separately; BookBridge also maintains some internal values automatically. See the [Settings tour](settings-tour.md) and [Connect your apps](apps/index.md).

!!! warning "Environment variables only seed the first boot"
    On first boot BookBridge saves every setting in its database, taken from its environment variable or its default.
    From then on the saved value wins, so changing the variable in your compose file later does nothing. Change the
    setting in the web UI instead. A setting added by a later update takes its first value from the environment the same way.

    - Account credentials (marked *each reader* in [Every setting](#every-setting)) belong to each reader; only the
      primary admin's empty credentials are seeded from the environment.
    - Reading and display preferences (marked *server default; each reader can override*) follow the server default
      until a reader overrides them in **My Integrations** or **Display**.
    - The variables in the next section are read only from the environment, on every start.

## Set only in the environment

| Variable | Default | What it does |
| --- | --- | --- |
| `DATA_DIR` | `/data` | Where the database, caches and working files live. Settings shows it read-only. Changing it does not move existing data. |
| `KOSYNC_PORT` | empty | Also serve the KOReader sync API alone on this port. See [Split-port security](#split-port-security-optional). |
| `BOOKBRIDGE_SECRET_KEY` | empty | Encrypt stored credentials with this key instead of `DATA_DIR/secret.key`. `BOOKBRIDGE_SECRET_KEY_FILE` names a file holding it instead. See [Credential encryption](#credential-encryption). |
| `ADMIN_API_TOKEN` | empty | Turns on the [admin API](#admin-api-optional). At least 32 characters. |
| `BOOKBRIDGE_MODE` | empty | `worker` starts a [remote alignment worker](#remote-alignment-workers-optional) instead of BookBridge. The worker's other variables are listed there. |
| `WEB_SECRET_KEY` | empty | Signs sign-in sessions. Empty generates a random key once and keeps it in the database. |
| `SESSION_COOKIE_SECURE` | `false` | `true` sends the sign-in cookie over HTTPS only. Set it when every visit goes through HTTPS. |
| `DB_JOURNAL_MODE` | empty | Forces the SQLite journal mode. Empty uses WAL, or DELETE on network and Docker Desktop mounts where WAL loses writes; leave it empty. |
| `ALIGN_THREADS` | empty | CPU threads for forced alignment. Empty uses the CPUs the container can use, at most 8. |
| `CROSSFORMAT_DEADBAND_SECONDS` | `2.0` | Prevents tiny cross-format gaps from causing leader flips while avoiding backward writes to newer high-confidence ebook locators. |
| `CROSSFORMAT_ROUNDTRIP_TOLERANCE_CHARS` | `2` | Locator roundtrip tolerance used when stabilizing cross-format locators. |

### Credential Encryption

Every password, API token, sync key, and session cookie you give BookBridge — both
the server-wide ones in **Settings** and each reader's own under **My Integrations** —
is encrypted before it is written to the database. Values are decrypted in memory only
when a credential is actually used, so a copy of `database.db` on its own does not
hand over your connected accounts.

This is automatic. On first boot after upgrading, BookBridge generates a key at
`DATA_DIR/secret.key` (permissions `0600`) and encrypts anything it finds still stored
in the clear. Nothing to re-enter.

> [!IMPORTANT]
> **Back up `secret.key` together with your database.** Both live in your `/data`
> volume, so a whole-volume backup already covers it. Restoring a database *without*
> its key leaves those credentials unreadable — BookBridge treats them as "not
> configured" and asks you to re-enter them rather than sending bad values to your
> services. You will see `🔐 Could not decrypt …` in the log, naming each affected
> setting.

Usernames, server URLs, library IDs, and enable/disable toggles are deliberately left
readable, so you can still inspect and troubleshoot an install.

#### Holding the key outside the data volume

By default the key sits beside the database it protects. That defends a leaked
database file or backup, but not a host someone already has access to. To separate the
two, set `BOOKBRIDGE_SECRET_KEY` to any long random string:

```yaml
environment:
  - BOOKBRIDGE_SECRET_KEY=a-long-random-string-you-keep-safe
```

BookBridge then uses that instead of the key file. This is one of the very few values
that is **not** a Settings-page option and never reads from the database — a key
stored inside the data it encrypts would defeat the purpose. Changing or losing it has
the same effect as losing `secret.key`.

### Split-Port Security (Optional)

You can run the admin UI and the KOSync protocol on separate ports:

1. **Primary port (`8080`)**: Dashboard, Settings, logs, matcher, suggestions, and API routes.
2. **KOSync port**: KOSync routes only. This is the one you can expose to the internet.

To enable split-port mode, set `KOSYNC_PORT` and map the same port in Docker.

```yaml
ports:
  - "8080:5757"
  - "5758:5758"
```

Every KoSync sign-in, including KOReader's login and register buttons, is refused for
a minute after five wrong passwords for the same username from the same address. If
the KoSync port sits behind a reverse proxy or tunnel (nginx, Caddy, cloudflared), set
**Trusted proxy addresses** (`KOSYNC_TRUSTED_PROXIES`) to the proxy's address so the
count follows each reader's real address. Otherwise everyone shares the proxy's
address, and someone guessing a reader's password would lock that reader's own devices
out too.

### Admin API (Optional)

A small JSON API lets a script create readers and set their integrations, for
example an invite system that onboards people. It is off unless you set
`ADMIN_API_TOKEN` to a random string of at least 32 characters. Like
`BOOKBRIDGE_SECRET_KEY`, it is read from the environment only and is not a
Settings-page option.

```yaml
environment:
  - ADMIN_API_TOKEN=a-long-random-string-only-your-script-knows
```

Send it as `Authorization: Bearer <token>`. The API is on the primary port
only, never on the split-port sync server, so keep it on your LAN.

| Method and path | Body | Does |
| --- | --- | --- |
| `GET /api/v1/admin/users` | | List users (id, username, role, active) |
| `GET /api/v1/admin/users/<username>` | | One user, plus `off_server_wide`: the services this reader has switched on under **My Integrations** that are switched off in **Settings**, so are not running for them (an empty list when none) |
| `PUT /api/v1/admin/users/<username>` | `{"password", "role", "active"}`, all optional except `password` when creating | Create the reader if missing, otherwise update it. Safe to repeat, including concurrent calls. A new reader gets the shared library when Shared Library is on. `active` is set, not toggled. `role` may only be `"user"` |
| `PATCH /api/v1/admin/users/<username>/integrations` | `{"KOSYNC_ENABLED": true, "KOSYNC_USER": "...", ...}` | Set only the given per-user fields from **Account → My Integrations**. Each value must match its field: booleans must be JSON `true`/`false`, text and secrets must be strings (an empty string clears a field), and select fields must be one of their declared options. Anything else is rejected with 400 naming the field. Secret values are never returned. The response lists the keys saved (`updated`) and, in `off_server_wide`, any service switched on in this call that is switched off in **Settings**: the value is saved, but the service will not run for this reader until it is switched back on server-wide |

The token manages **readers only**. It can create `user` accounts and change existing
`user` accounts, but any attempt to create or promote an admin, or to change an
existing admin's password, active state, role or integrations, is refused with 403.
Admin accounts are managed in the dashboard. After five failed authentications from
one address within a minute, further requests from it get 429 until the window passes.

Disabling a user also stops their KOSync login, since KOSync authentication
skips inactive users.

Disabling a reader also stops their Audiobookshelf real-time listener and skips their
syncs. Usernames are matched case-insensitively across Unicode (for example `Émile` and
`émile` are the same account). Re-enabling a reader restores shared
books when Shared Library is enabled. Integration PATCH requests save all submitted
fields together; changing a Readest email or password discards its previous session
so the next sync authenticates with the updated credentials.

## Settings by app

Every integration card has an **Enable** switch, and that switch is server-wide: a
service switched off in Settings is off for everyone on the install. Readers still
have their own switch for the services they hold a login for, under **Account → My
Integrations**, but it applies only while the service is switched on server-wide. When
it is off, their switch is shown greyed out with the reason instead of letting them
turn on something that will not work. Nobody's personal choice is lost — switching the
service back on restores everyone's settings exactly as they were. A script using the
[admin API](#admin-api-optional) gets the same answer in `off_server_wide`, and a
KOReader device that keeps syncing to BookBridge while KoSync is off is noted once per
reader in the log, since the device itself cannot tell that its progress stops there.

### Audiobookshelf

Audiobookshelf remains the default audiobook source when a mapping is not explicitly using Grimmory or BookOrbit audio.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `ABS_ENABLED` | `true` | Turns Audiobookshelf on or off. Server-wide, with a per-reader switch in **Account → My Integrations**. |
| Server URL | `ABS_SERVER` | empty | Required unless Audiobookshelf is switched off. Server-wide. |
| API Token | `ABS_KEY` | empty | Per-user (set in **Account → My Integrations**). The admin's token also powers global library scans. |
| Library ID | `ABS_LIBRARY_ID` | empty | Per-user (set in user Integrations). Used by the matcher and search scoping. |
| Copy audiobook bookmarks into my ebooks as highlights | `ABS_AUDIO_BOOKMARK_TO_EBOOK` | `false` | Set per reader in Account Integrations. Copies your Audiobookshelf bookmarks on recently active audiobooks with a matching ebook and alignment map as sentence highlights (the bookmark title and time become the note). Uses the highlight sync interval. |
| Auto-add Collection | `ABS_COLLECTION_NAME` | `Synced with KOReader` | Per-user (set in user Integrations). Collection matched audiobooks are added to. The value here is the global default; the admin's value seeds from it on first startup. |
| Keep every match in its auto-add collection | `ABS_COLLECTION_RECONCILE` | `false` | Global. Every sync cycle, each matched Audiobookshelf audiobook missing from its owner's auto-add collection is added again, so an add that failed at match time is not permanent. An Audiobookshelf collection only holds books from one library, so with several audiobook libraries a collection of that name is kept in each. Add-only: while on, a book removed from the collection by hand is added back. |
| Progress Offset | `ABS_PROGRESS_OFFSET_SECONDS` | `0` | Rewinds progress written back to ABS by this many seconds. |
| Save reading checkpoints in ABS listening history | `ABS_READING_CHECKPOINTS` | `false` | Adds one second of artificial listening time when ebook reading advances the ABS audiobook position, preserving a recoverable entry in ABS listening history. Labels reading as listening and slightly increases ABS listening statistics. Resets, rewinds, unchanged positions, and existing audiobook listening credit are unaffected. |
| Only search the chosen Audiobookshelf library | `ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID` | `false` | In the UI this is a checkbox. Direct env usage can also be set to a library ID string. |
| Enable ABS Ebook Sync | `SYNC_ABS_EBOOK` | `false` | Turns on bidirectional reading-progress sync with the ebook file attached to an Audiobookshelf item. |
| ABS Ebook Position Format | `ABS_EBOOK_LOCATOR_FORMAT` | `cfi` | `cfi`, `readium`, or `auto`. See the note below. |

??? note "More about Audiobookshelf"

    - Use **Find IDs** next to **Library ID** under **Account → My Integrations → Audiobookshelf** to load your available ABS libraries and fill the field from a dropdown.
    - To run without Audiobookshelf, switch **Enable** off on the Audiobookshelf card. A reader who wants to opt out on their own account can switch it off under **Account → My Integrations** instead, without affecting anyone else. The older workaround of entering `disabled` in the ABS URL or token field still works and is still honoured, but the switch is the supported way now.
    - **ABS ebook sync** (`SYNC_ABS_EBOOK`) treats the ebook attached to an Audiobookshelf item as a full sync
      client in its own right, reading and writing its position like any other ebook source. Both of these settings
      are on the Audiobookshelf card in **Settings → Services**.
    - **Position format.** Audiobookshelf stores one position field that every reader shares, but readers disagree
      on how to write it. **CFI** is the safe default, and is what the official Audiobookshelf apps and the web
      reader read and write. **Readium locator** is for readers that speak Readium JSON. **Auto** mirrors whichever
      format your reader last wrote. If a mixed set of readers is opening books at the wrong place, or at the very
      start, this setting is the first thing to check.

### KOReader / KoSync

The bridge **is** a KoSync server — KOReader devices sync directly with it. Device onboarding
(the sync-server address to enter in KOReader, plus the Bridge Sync plugin download) lives on
**My Account → Connect a KOReader device**.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `KOSYNC_ENABLED` | `false` | Turns on KOSync support. |
| How devices recognise a book | `KOSYNC_HASH_METHOD` | `content` | `content` is safest. `filename` is faster but less reliable. |
| Take each reader's sync login from Grimmory | `KOSYNC_CREDENTIALS_FROM_GRIMMORY` | `false` | Global. At startup and each sync cycle, an active reader's KoSync username and password are taken from the KOReader login of their Grimmory account, and keep following it when it changes there. A reader who already has a different KoSync login set in BookBridge keeps it — clear their KoSync username to switch to the Grimmory one. A Grimmory username that another BookBridge user already has is skipped. Both cases are logged as warnings; readers without a Grimmory KOReader login are left alone. |
| KOReader: wait after the last page turn | `KOSYNC_PUT_DEBOUNCE_SECONDS` | `300` | Under **Reading & Sync → When BookBridge syncs**. Wait this long after KOReader stops pushing before running the sync cycle. |
| Use Percentage from Server | `KOSYNC_USE_PERCENTAGE_FROM_SERVER` | `false` | Uses raw percentage instead of text matching. |
| Send KOReader the exact word | `KOSYNC_WORD_LEVEL_XPATH` | `false` | Narrows the block-level position written to KOReader to the word inside that same block (`…/p[25]/text().38` instead of `…/p[25].0`). Applied only when the word pointer stays in the validated block, uses KOReader's first-text-node form and its offset agrees with the target within 80 characters; otherwise the block anchor is written unchanged. |
| Compare text positions when percentages disagree | `KOSYNC_XPATH_ORDER_ENABLED` | `false` | Under **Reading & Sync → Protecting your place**. KOReader, Readest and BookBridge count percentages their own way, so a reader that moved forward can report a lower percentage and be ignored. With this on, BookBridge checks where the new position is in the text and accepts it when it isn't behind. It has to open the book, which can add a few seconds to the first sync. |
| Highlight Sync | `KOREADER_ANNOTATION_SYNC` | `true` | Enables bridge-side annotation exchange for the Bridge Sync KOReader plugin. Requires the current Bridge Sync plugin on each device. |
| Highlights export | `HIGHLIGHTS_EXPORT_ENABLED` | `false` | Per-reader, under **My Integrations → Highlights export**. Writes the reader's highlights and notes to one Markdown file per book under `user-<id>`, on the **Sync highlights every** schedule. BookBridge only rewrites the part of each file between its `BookBridge highlights: start` and `end` markers, preserving all text outside them exactly. |
| Highlights export: my folder | `HIGHLIGHTS_EXPORT_FOLDER` | empty | Per-reader. Optional subfolder inside that reader's private `user-<id>` folder. Absolute paths, traversal outside the reader folder, and symlinked folders are refused. |
| Highlights export folder | `HIGHLIGHTS_EXPORT_DIR` | empty | Global, under **Reading & Sync → Highlights & notes**. Parent directory for private reader folders; blank uses `highlights` in the data folder. To export into an Obsidian vault, mount the vault (or a folder in it) into the container and enter that path. |
| Sync Reading Status Between Devices | `KOREADER_STATUS_SYNC_ENABLED` | `true` | Shares each book's KOReader status (reading / finished / abandoned) across your devices — including filling it in from your reading position, marking a book finished when the bridge decides it is complete, and clearing it when you clear progress. Requires the **BridgeSync 0.9.6** plugin (or newer) on each device. With **BridgeSync 0.9.16** or newer, the star rating you give a book on KOReader's end-of-book page also goes to the BookOrbit entry the book is linked to (one way: a rating changed in BookOrbit is not sent back to the device). |
| KOReader: share recently-read books between devices | `KOREADER_SYNC_READ_HISTORY` | `false` | Under **Reading & Sync → Reading history & stats**. Adds a book you read on one device into KOReader's History on your others, so views built from History (like a "Recent" shelf) look the same everywhere. Bounded per sync: only books whose file is already on the device, nothing read more than 30 days ago, and at most 25 books. Requires the **BridgeSync 0.9.6** plugin (or newer) on each device. |
| Target KOSync URL | `KOSYNC_SERVER` | empty | Under **Advanced** on the card. An empty value uses the built-in server at `http://127.0.0.1:<KOSYNC_PORT or 5757>`, including installs configured only through environment variables. Set another URL only to relay through a separate external KoSync instance. |
| Split-Port Listener | `KOSYNC_PORT` | empty | Optional dedicated KOSync port for internet-safe exposure. |
| Trusted Proxy Addresses | `KOSYNC_TRUSTED_PROXIES` | empty | Under **Advanced — behind a reverse proxy**. Comma-separated IPs or CIDR ranges of the proxy or tunnel in front of the KoSync port. Requests from them are rate-limited under the client address in `X-Forwarded-For`. Empty trusts only localhost. List only your proxy: any address covered here can claim to be any client. |
| When Two KOReader Devices Disagree | `KOSYNC_ACTIVE_DEVICE_WINS` | `shadow` | Under **Advanced — cross-device progress**. `shadow` (**Watch and log only**) records the choice the arbiter would make without changing anything readers receive; `on` (**Let the device you are reading on win**) lets the device you are actively reading — proven by several forward page turns in a row — outrank a stale device sitting at the furthest position; `off` (**Always use the furthest position**) keeps the original behavior. |

??? note "More about KOSync"

    - Each reader's KoSync **username and password** are per-reader — set them under **Account → My Integrations → KOReader / KoSync** (with a **Test** button), or as an admin under **Settings → Users → Integrations**.
    - Plain KOReader/KOSync progress sync does not need the Bridge Sync plugin. Highlight and note sync, status sync, and History sharing all do.
    - Tapping **Register** against the bridge's KoSync server only succeeds for an account that
      already exists in **My Account → My Integrations**; it does not create one. Use **Login**
      once the username and password are saved there.
    - **Sync Reading Status** and **Share Recently-Read Books** never touch your reading
      *position* — only KOReader's own status field and History list. When two devices disagree
      on status, the one whose status changed most recently wins, and "finished" breaks a
      same-day tie so simply reopening a finished book cannot quietly un-finish it.
    - **When Two KOReader Devices Disagree** only matters once a book is linked to more than one
      reader file. It ships on `shadow` deliberately, so you can check its logged decisions
      against your own devices before switching it to `on`.

### BookFusion

BookFusion is a supported ebook progress and highlight source. BookBridge can also upload a book's local EPUB into your BookFusion bookshelf when a link search finds no match.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `BOOKFUSION_ENABLED` | `false` | Server and each reader. The admin turns BookFusion on for the server; each reader turns on progress sync for themselves. |
| API URL | `BOOKFUSION_API_URL` | `https://www.bookfusion.com` | Usually leave this at the default. |
| Access Token | `BOOKFUSION_ACCESS_TOKEN` | empty | Per-reader. Device linking from **Account → My Integrations** is preferred (Link BookFusion button). |
| Calibre API Key | `BOOKFUSION_API_KEY` | empty | Per-reader. Only needed to **upload** books to BookFusion; get it from the [BookFusion Calibre integration page](https://www.bookfusion.com/integrations/calibre). |
| Highlight Sync | `BOOKFUSION_ANNOTATION_SYNC` | `false` | Per-reader. Enables BookFusion highlight relay for linked books. |
| Poll Mode | `BOOKFUSION_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` polls BookFusion separately. |
| Poll Interval | `BOOKFUSION_POLL_SECONDS` | `300` | Used when Poll Mode is `custom`. |

??? note "More about BookFusion"

    - Link BookFusion from **Account → My Integrations**. Admins can also enter a reader's token under **Settings → Users → Integrations**.
    - The access token (progress and highlights) and the Calibre API key (uploads) are **two separate credentials**.
    - BookFusion reports percentages as 0-100; BookBridge handles the conversion internally.
    - BookFusion matching uses linked BookFusion IDs. When a book is not linked, the dashboard link flow offers **Upload to BookFusion** if the book has a local EPUB and the reader has a Calibre API key configured.

### Kindle

Stock Kindle sync, sending books and connecting devices have been disabled since 7.17.1. BookBridge retains saved Kindle connections so readers can disconnect them from **Account → My Integrations → Kindle**. The settings below describe the former integration and do not activate it. See [Kindle](apps/kindle.md).

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `KINDLE_ENABLED` | `false` | Server-wide switch under **Settings → Services → Kindle**. Each reader also has their own switch. |
| Sync Kindle highlights and notes | `KINDLE_ANNOTATION_SYNC` | `false` | Per-reader. Exchanges highlights, and the notes attached to them when they are created, with paired Kindle documents. Deletions sync both ways; new Kindle highlights are yellow. |
| Send new matches to my Kindle (books you add from now on) | `KINDLE_SEND_ON_MATCH` | `false` | Per-reader. Sends books you add after switching it on to your Kindle, a few at a time. |
| Poll Mode | `KINDLE_POLL_MODE` | `custom` | The stock Kindle has its own timer: one check per book paired with a Kindle document. |
| Check the Kindle every (seconds) | `KINDLE_POLL_SECONDS` | `300` | Under **Reading & Sync → How often each app is checked**. At least 60. |
| Wait until you stop reading on the Kindle | `KINDLE_POLL_WAIT_FOR_SETTLE` | `false` | Holds the sync back while your position is still moving between checks, and runs it once it stops. |

### Readest

Readest can participate in highlight and note relay through Readest cloud sync, and can
receive copies of your books. It is not a progress sync source.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `READEST_ENABLED` | `true` | Server-wide switch for everything Readest does — the highlight relay and both uploads. Off means off for every reader. |
| Highlight Sync | `READEST_ANNOTATION_SYNC` | `false` | Per-reader. Enables Readest annotation relay for that reader. |
| Highlight Sync Interval | `READEST_ANNOTATION_SYNC_MINUTES` | `15` | Minutes between background Readest annotation relay cycles. |
| Account Email | `READEST_EMAIL` | empty | Per-reader. The Readest account email. |
| Account Password | `READEST_PASSWORD` | empty | Per-reader. Used to refresh cloud-sync tokens. |
| Supabase URL | `READEST_SUPABASE_URL` | `https://readest.supabase.co` | Leave as default unless you self-host Readest. |
| Readest API URL | `READEST_API_URL` | `https://web.readest.com/api` | Where book and highlight sync is sent. Leave as default unless you self-host Readest (your server's web address followed by `/api`). |
| Supabase Anon Key | `READEST_SUPABASE_ANON_KEY` | empty | Optional override for self-hosted Readest. |
| Upload Matched Books | `READEST_UPLOAD_ON_MATCH` | `false` | Per-reader. Uploads a book to Readest at the moment you match it. |
| Upload Currently Reading | `READEST_UPLOAD_READING` | `false` | Per-reader. Timed sweep that uploads books you are part-way through. |
| Group Name | `READEST_GROUP_NAME` | `BookBridge` | Per-reader. The Readest group uploaded books are filed into. |
| Upload Max Per Run | `READEST_UPLOAD_MAX_PER_RUN` | `5` | Global. Caps uploads per sweep so a first run cannot flood an account. `0` pauses uploading. |
| Upload Sweep Interval | `READEST_UPLOAD_SWEEP_MINUTES` | `60` | Global. How often to look for newly started books. Shares a daemon with the annotation syncs, so the fastest of those intervals wins. `0` removes it from that schedule. |

??? note "More about Readest"

    - Enter the Readest email and password under **Account → My Integrations** for each reader that wants Readest highlights.
    - Tokens are cached and refreshed by the bridge after login.
    - Readest sync depends on the same book identity being available to Readest and the bridge.
    - Uploads are off by default and set per reader. The two upload switches are independent:
      you can upload on match, on the currently-reading sweep, or both.
    - The sweep only considers books with a reading position above 0% and below
      `SYNC_COMPLETION_THRESHOLD`, and skips any book already present in that Readest account.
      This matters because Readest's free plan includes 500 MB, which a full library will not fit.
    - Uploading never overwrites your Readest reading position, reading status, or cover.
      If you move an uploaded book into a different group inside Readest, the bridge leaves it there.
    - Only EPUB files are uploaded. If the account runs out of storage, the bridge logs the
      quota and stops uploading rather than failing quietly.

### Storyteller

Storyteller is **optional** — the bridge does its own audio ↔ text alignment with built-in
Whisper transcription and EPUB SMIL data. Add this integration only if you use the
Storyteller read-along app; the bridge then syncs its position and prefers its transcripts
as an alignment source. The bridge talks to Storyteller through the REST API only.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `STORYTELLER_ENABLED` | `false` | Turns on Storyteller support. |
| API URL | `STORYTELLER_API_URL` | empty | Base URL for Storyteller. |
| Username | `STORYTELLER_USER` | empty | Storyteller username. |
| Password | `STORYTELLER_PASSWORD` | empty | Storyteller password. |
| Collection Name | `STORYTELLER_COLLECTION_NAME` | `Synced with KOReader` | Collection used when linked books are added to Storyteller. |
| Library Path | `STORYTELLER_LIBRARY_DIR` | `/storyteller_library` | Optional local Storyteller library path used for fallback/download helpers. Storyteller edition uploads go through the API. |
| Assets Path | `STORYTELLER_ASSETS_DIR` | empty | Root path that contains `/assets/{title}/transcriptions`. |
| Library Timeout | `STORYTELLER_LIBRARY_TIMEOUT` | `10` | Seconds to wait for a whole-library response (5–300). Increase for large libraries or slow servers; connection timeout stays 10 seconds. Failed searches report the error instead of appearing empty. |
| Upload Chunk Size | `STORYTELLER_UPLOAD_CHUNK_SIZE` | `5242880` | TUS PATCH chunk size in bytes for direct Storyteller uploads. |
| Automatically link aligned Storyteller books | `STORYTELLER_AUTO_LINK` | `false` | Per-user (set in **Account → My Integrations**). Once an hour, links Storyteller books that finished aligning to the reader's matching BookBridge books, skipping ambiguous matches. A declined book is retried after a week or after it is re-aligned. Each pass stops starting new books after ten minutes. |
| Poll Mode | `STORYTELLER_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` polls Storyteller separately. |
| Poll Interval | `STORYTELLER_POLL_SECONDS` | `45` | Used when Poll Mode is `custom`. |

??? note "More about Storyteller"

    - Storyteller edition uploads use the Storyteller REST/TUS API directly. A Storyteller library mount is optional unless you want local fallback access to generated artifacts.
    - If you mount `/path/to/storyteller/assets:/storyteller/assets`, set **Storyteller Assets Path** to `/storyteller`.
    - Storyteller timing data stays the preferred alignment source whenever valid transcript assets are available.
    - **Settings → Maintenance → Storyteller Backfill** rechecks existing Storyteller-linked books and rebuilds their alignment data without rerunning Whisper.

### Grimmory

Grimmory is a supported ebook and audiobook source. You can use it for ebook sync, audiobook-backed mappings, web-reader annotation relay, and Bridge Sync collection shaping.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `BOOKLORE_ENABLED` | `false` | Turns on Grimmory support. |
| Server URL | `BOOKLORE_SERVER` | empty | Grimmory base URL. |
| Username | `BOOKLORE_USER` | empty | Grimmory username. |
| Password | `BOOKLORE_PASSWORD` | empty | Grimmory password. |
| Shelf Name | `BOOKLORE_SHELF_NAME` | empty | Explicit destination shelf for matched ebooks. Blank disables matched-book shelving; existing saved names are retained. |
| Add matched books to the shelf only once they are aligned | `BOOKLORE_SHELF_REQUIRE_ALIGNMENT` | `false` | Global. A newly matched audiobook-and-ebook pair joins the shelf only once it has a fine-grained alignment map (forced alignment or the standard Whisper/lexical one, the same bar as read-along generation; a coarse fallback map does not count), checked every sync cycle. Covers manual matches, approved and auto-matched suggestions, "Up Next" auto-matches and Forge & Match. Each book is added once, with the matching reader's own Grimmory login and Shelf Name, so taking it off the shelf later sticks. Ebook-only matches and ebooks without a recorded Grimmory id are shelved at match time as before. Turning the option off shelves every book still waiting. |
| Shelf Owner | `BOOKLORE_SHELF_OWNER` | empty | Global, used with the aligned-only shelving option above, for a shelf that one Grimmory account owns and other readers only see. The BookBridge user whose own Grimmory login adds the waiting books, to the global Shelf Name, and removes a membership when its match is deleted only if the recorded account, shelf and creation evidence establish ownership. While the name is not an active BookBridge user the shelf is left alone and the books keep waiting. Empty uses each reader's own login and shelf. |
| Library ID | `BOOKLORE_LIBRARY_ID` | empty | Optional library restriction. |
| Record Reading Sessions | `GRIMMORY_READING_SESSIONS` | `true` | Sends reading or listening session updates back to Grimmory. |
| Highlight Sync | `BOOKLORE_ANNOTATION_SYNC` | `false` | Enables Grimmory web-reader highlight/note relay for this reader. Requires the current Bridge Sync plugin for KOReader device annotations. |
| Highlight Sync Interval | `BOOKLORE_ANNOTATION_SYNC_MINUTES` | `15` | Minutes between background Grimmory annotation relay cycles. |
| Copy audiobook bookmarks into my ebooks as highlights | `BOOKLORE_AUDIO_BOOKMARK_TO_EBOOK` | `false` | Set per reader in Account Integrations. Copies bookmarks from recently active Grimmory audiobooks with a matching ebook and alignment map as sentence highlights (title, notes and time become the note). Works for single-file and folder audiobooks. Uses the highlight sync interval. |
| Poll Mode | `BOOKLORE_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` polls Grimmory separately. |
| Poll Interval | `BOOKLORE_POLL_SECONDS` | `300` | Used when Poll Mode is `custom`. |
| Wait for Position to Settle | `BOOKLORE_POLL_WAIT_FOR_SETTLE` | `false` | Holds the sync back while your position is still moving between polls, and runs it once it stops. |
| Grimmory Audiobook Poll Mode | `BOOKLORE_AUDIO_POLL_MODE` | `global` | Listening progress is read separately from ebook progress and has its own poll. `custom` polls Grimmory audiobooks on their own interval. |
| Grimmory Audiobook Poll Interval (seconds) | `BOOKLORE_AUDIO_POLL_SECONDS` | `300` | Used when the audiobook poll mode is `custom`. |
| Wait for Position to Settle (audiobooks) | `BOOKLORE_AUDIO_POLL_WAIT_FOR_SETTLE` | `false` | Recommended while listening: holds the sync until playback pauses or stops, instead of writing on every poll. |

??? note "More about Grimmory"

    - Discover (Pairs and Search) and the match queue can use **Grimmory audiobooks** as the audio source.
    - The dashboard shows **BL Audio** progress when a mapping is driven by Grimmory audio.
    - When **Record Reading Sessions** is enabled, Grimmory gets session updates as you make progress.
    - Enable **Highlight Sync** in each reader's Grimmory integration if you want Grimmory web-reader highlights and notes to round-trip through the bridge.
    - **Settings → Maintenance → Refresh Grimmory Cache** forces a fresh cache rebuild after imports, removals, or large metadata changes.
    - Use **Find IDs** next to **Library ID** under **Account → My Integrations → Grimmory** to load your available Grimmory libraries and fill the field from a dropdown.
    - The **KOReader Collections** settings only matter if you use the optional **Bridge Sync** KOReader plugin.
    - KOReader collections are configured per reader under **Account → My Integrations → KOReader Collections**.
    - **Collection Source** chooses whether Bridge Sync should use Grimmory shelves, Hardcover lists or Calibre custom columns (for example a reading-list or virtual-library column).
    - When the source is Grimmory, **Grimmory shelf mode** controls which Grimmory shelves become KOReader collections. **Magic Shelves Only** means Bridge Sync uses shelves in Grimmory that fill themselves based on rules.
    - **Grimmory shelves to exclude** lets you list Grimmory shelf names you do not want turned into KOReader collections.
    - **Find Shelves** helps you pick shelf names from Grimmory instead of typing them by hand.
    - **Only download books on these Grimmory shelves** (under **KOReader / KoSync**) limits what Bridge Sync puts on the device, independently of collections. It can name your sync shelf (for example `Kobo`), which collections always skip. Books whose ebook doesn't come from Grimmory are left out while a filter is set, and shelf changes reach the device within a couple of minutes. If none of the named shelves exist, or a shelf can't be read and BookBridge has no earlier answer to reuse, the manifest request fails instead of returning an empty list, so the device never deletes its books because of a typo or an outage.

KOReader Collections per-reader settings:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Collection Source | `DEVICE_SYNC_COLLECTION_SOURCE` | `grimmory` | `off`, `grimmory`, `hardcover`, or `calibre`. Choose one source to avoid collection-name collisions. |
| Grimmory Shelf Mode | `DEVICE_SYNC_COLLECTIONS` | `off` | `off`, `all`, `magic`, or `shelf`. Used when Collection Source is `grimmory`. |
| Excluded Grimmory Shelves | `DEVICE_SYNC_EXCLUDED_SHELVES` | empty | Comma-separated shelf names to skip. |
| Only download books on these Grimmory shelves | `DEVICE_SYNC_SHELF_FILTER` | empty | Under **KOReader / KoSync**. Comma-separated Grimmory shelf names, case-insensitive. Blank downloads every matched book. |
| Hardcover List Mode | `DEVICE_SYNC_HARDCOVER_LISTS` | `all` | `all` or `selected`. Used when Collection Source is `hardcover`. |
| Hardcover List Names | `DEVICE_SYNC_HARDCOVER_LIST_NAMES` | empty | Comma-separated list names when Hardcover List Mode is `selected`. |
| Calibre Columns | `DEVICE_SYNC_CALIBRE_COLUMNS` | empty | Comma-separated Calibre custom-column labels, for example `#readinglist, #vls`. Used when Collection Source is `calibre`. Text, enumeration and series columns work; each value becomes a collection. Needs the Calibre library's `metadata.db`: set `CALIBRE_LIBRARY_PATH`, or use the library folder itself as an ebook folder. Applies to books whose ebook comes from that library or from CWA. Books with no value go in `Unsorted`. |
| Calibre Collection Prefix | `DEVICE_SYNC_CALIBRE_COLLECTION_PREFIX` | empty | Text added to the front of every Calibre collection name, including `Unsorted`. |

Advanced Grimmory cache tuning:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Max Detail Fetches per Refresh | `BOOKLORE_MAX_DETAIL_FETCHES_PER_REFRESH_CYCLE` | `1200` | Caps how many detailed records a refresh can hydrate in one pass. |
| Search Hit Refresh Min Age | `BOOKLORE_SEARCH_HIT_REFRESH_MIN_AGE` | `1800` | Minimum cache age before a successful search can trigger a quick validation refresh. |
| Search Hit Refresh Cooldown | `BOOKLORE_SEARCH_HIT_REFRESH_COOLDOWN` | `600` | Cooldown between quick validation refreshes after search hits. |
| Login Retry Delay | `BOOKLORE_LOGIN_RETRY_DELAY_SECONDS` | `1.1` | Delay before retrying duplicate refresh-token login conflicts. |
| Login Max Attempts | `BOOKLORE_LOGIN_MAX_ATTEMPTS` | `2` | Maximum login attempts before failing. |

### BookOrbit

BookOrbit is a supported ebook and audiobook source. You can use it for ebook sync, audiobook-backed mappings, BookOrbit reading sessions, web-reader highlight relay, and watched-collection auto-matching.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `BOOKORBIT_ENABLED` | `false` | Turns on BookOrbit support. |
| Use BookOrbit as an audiobook source | `BOOKORBIT_AUDIO_ENABLED` | `true` | Includes BookOrbit audiobooks in discovery, auto-matching, listening watch, audio bookmark sync, and audio progress sync. Turn off to use BookOrbit for ebooks only (e.g. when Audiobookshelf handles audiobooks from a shared library). Books already linked to a BookOrbit audiobook stop syncing their audio side while it is off. |
| Server URL | `BOOKORBIT_SERVER` | empty | BookOrbit base URL. |
| Username | `BOOKORBIT_USER` | empty | BookOrbit username. |
| Password | `BOOKORBIT_PASSWORD` | empty | BookOrbit password. |
| API Key | `BOOKORBIT_API_KEY` | empty | BookOrbit 3.8+ API key (per user). When set, BookBridge uses it instead of logging in, so it works with OIDC-only BookOrbit (`DISABLE_LOCAL_AUTH=true`). Create it in BookOrbit under **Settings → You → API keys** with **Read and write** access and the permissions Download, Upload, Delete books and Manage libraries; your BookOrbit account needs the **Create API keys** permission. Keep the username filled in if you use highlight sync or KOReader reading statistics. |
| Library IDs for finding new books | `BOOKORBIT_LIBRARY_ID` | empty | Per-reader, in **Account → My Integrations → BookOrbit**; comma-separated positive numbers, with **Find IDs** to list the libraries. Blank uses every accessible library. Limits where BookBridge searches and watches for new books; Continue Reading, Continue Listening and Up Next respect it, and existing mappings and books you explicitly request stay available. An entry that is not a positive whole number leaves the reader with no new books until it is fixed. |
| Collection Name | `BOOKORBIT_SHELF_NAME` | `Kobo` | Collection that auto-matched books are moved to on success. |
| Record Reading Sessions | `BOOKORBIT_READING_SESSIONS` | `true` | Sends reading or listening session updates back to BookOrbit. |
| KOReader Sync Username | `BOOKORBIT_KOSYNC_USER` | empty | BookOrbit KOReader-sync username used for web-reader highlights and KOReader reading statistics. |
| KOReader Sync Password | `BOOKORBIT_KOSYNC_KEY` | empty | BookOrbit KOReader-sync password used for web-reader highlights and KOReader reading statistics. |
| KOReader Sync Owner | `BOOKORBIT_KOSYNC_OWNER` | empty | Optional owner assertion; it (or the sync username when blank) must match the BookOrbit username, or statistics stay pending. |
| Highlight Sync Interval | `BOOKORBIT_ANNOTATION_SYNC_MINUTES` | `15` | Minutes between background BookOrbit annotation relay cycles. |
| Copy audiobook bookmarks into my ebooks as highlights | `BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK` | `false` | Set per reader in Account Integrations. Copies bookmarks from recently active BookOrbit audiobooks with a matching ebook and alignment map. Uses the highlight sync interval. |
| Turn my ebook highlights into audiobook bookmarks | `EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK` | `false` | Set per reader in Account Integrations, under Audiobook bookmarks. Exports highlights made in the last 14 days on recently active books with a matching alignment map as bookmarks in the book's audiobook service (BookOrbit, Audiobookshelf or Grimmory; Audiobookshelf bookmarks carry the highlight's start as the title, no note). Editing the note updates the bookmark, deleting the highlight deletes it (once the book is active again), a bookmark you delete in the player is not recreated, and on Audiobookshelf one you rename or replace is left to you (in BookOrbit and Grimmory a renamed copy still follows the highlight). An existing bookmark at the same moment is never overwritten. Bookmarks copied from audio bookmarks are never sent back. Page bookmarks (dog-ears) are exported too when KOReader page bookmark sync is on; their title is the start of the page. Uses the highlight sync interval. |
| Sync my KOReader page bookmarks (dog-ears) between my devices | `KOREADER_NATIVE_BOOKMARK_SYNC` | `false` | Set per reader in Account Integrations, under Audiobook bookmarks. Needs Bridge Sync 0.9.27 or later and KOReader highlight sync. Dog-ears you add or remove on one device appear on or disappear from your other updated devices; with **Turn my ebook highlights into audiobook bookmarks** on, they also become audiobook bookmarks at the top of the page. Older Bridge Sync versions keep syncing highlights only and never delete dog-ears. Dog-ears are not sent to BookOrbit, Grimmory, Readest, BookFusion or Hardcover. PDF page bookmarks are not synced. |
| Poll Mode | `BOOKORBIT_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` polls BookOrbit separately. |
| Poll Interval | `BOOKORBIT_POLL_SECONDS` | `300` | Used when Poll Mode is `custom`. |
| Wait for Position to Settle | `BOOKORBIT_POLL_WAIT_FOR_SETTLE` | `false` | Holds the sync back while your position is still moving between polls, and runs it once it stops. |
| BookOrbit Audiobook Poll Mode | `BOOKORBIT_AUDIO_POLL_MODE` | `global` | Listening progress is read separately from ebook progress and has its own poll. `custom` polls BookOrbit audiobooks on their own interval. |
| BookOrbit Audiobook Poll Interval (seconds) | `BOOKORBIT_AUDIO_POLL_SECONDS` | `300` | Used when the audiobook poll mode is `custom`. |
| Wait for Position to Settle (audiobooks) | `BOOKORBIT_AUDIO_POLL_WAIT_FOR_SETTLE` | `false` | Recommended while listening: holds the sync until playback pauses or stops, instead of writing on every poll. |
| When BookOrbit Syncs Read-Along Books Itself | `BOOKORBIT_READALONG_POLICY` | `defer` | `defer` (**Let BookOrbit handle it**) writes only the ebook side and lets BookOrbit's own 3.0+ read-along sync move the audio position on a book where BookBridge maps both formats onto the same BookOrbit entry; `takeover` (**Turn BookOrbit's off and drive both sides**) switches that entry's own sync off so BookBridge owns both; `ignore` lets both write, which can conflict. Only matters when a book's audio and text are the same BookOrbit entry — the usual separate-entry setup is unaffected either way. See [troubleshooting](troubleshooting.md#a-read-along-book-keeps-shifting-position-or-bookorbit-and-bookbridge-disagree). |
| Read-Along Audio Bitrate | `READALONG_AUDIO_BITRATE` | `32k` | Use `source` to preserve a single AAC LC audiobook without another lossy encode, including its channels and sample rate. Other codecs, multiple input files, or a failed copy fall back to 64 kbps mono AAC. Numeric values such as `32k` or `64k` always encode mono AAC; lower saves space (roughly 14MB per hour at 32k). Invalid values fall back to 32k. Regenerate existing read-alongs to apply a change. |

Optional "Up Next" collection watch — drop a book onto a collection in BookOrbit and the bridge auto-matches it on the next poll:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Watch a Collection | `BOOKORBIT_SHELF_WATCH_ENABLED` | `false` | Turns on auto-matching from a watched collection. |
| Collection Name | `BOOKORBIT_SHELF_WATCH_NAME` | `Up Next` | Create this collection in BookOrbit. Books placed on it are auto-matched and moved to the collection above on success. |
| Match Threshold | `BOOKORBIT_SHELF_WATCH_THRESHOLD` | `95` | Minimum match confidence (60–100) before a book is auto-linked. |
| Rescan Interval (Hours) | `BOOKORBIT_SHELF_WATCH_RESCAN_HOURS` | `24` | How often a still-unmatched book on the watch collection is retried. |
| Also generate a read-along EPUB for auto-matched books | `BOOKORBIT_SHELF_WATCH_READALONG` | `false` | When a watched-collection match uses a BookOrbit audiobook, also requests a [read-along EPUB](user-guide.md#read-along-epubs-for-bookorbit); it is generated once the book's alignment finishes. Ebook-only, Audiobookshelf-audio and Grimmory-audio matches are unaffected. |

Optional matching of books you start reading — under **Books You Start Reading** on the BookOrbit card:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Auto-match books you start reading in BookOrbit | `BOOKORBIT_READING_WATCH_ENABLED` | `false` | Once you are past 1% of a BookOrbit ebook that BookBridge has not matched, it looks for the audiobook. A match is added to **Suggestions** for you to confirm; a book with no audiobook becomes an ebook-only mapping so its progress syncs. A suggestion you dismiss is not offered again. |

??? note "More about BookOrbit"

    - BookOrbit is available across Discover, the match queue, and the dashboard. Pick it as the ebook source, the audio source, or both when you create a mapping.
    - After saving the server URL and your BookOrbit login, use the **Test** button in Settings to check the connection.
    - To sync BookOrbit web-reader highlights through the bridge, fill in the BookOrbit KOReader sync username/password in each reader's Integrations. BookBridge only relays annotations when ownership is clear.
    - **Moving from Grimmory to BookOrbit?** You do not need to rematch. A helper script, `scripts/migrate_grimmory_to_bookorbit.py`, re-points your existing Grimmory ebook links at BookOrbit by filename, leaving the audio link and reading progress untouched. Enable and scan BookOrbit first, then run it from inside the container (it is a dry run by default; add `--apply` to commit):

        ```bash
        docker exec abs_kosync python -m scripts.migrate_grimmory_to_bookorbit --apply
        ```

    - **Generating a read-along EPUB** for BookOrbit needs a mapping whose audio source is
      BookOrbit and that already has an alignment map (forced alignment or the standard Whisper/lexical one).
      See [Read-Along EPUBs for BookOrbit](user-guide.md#read-along-epubs-for-bookorbit) in the
      User Guide.

### Kavita

Kavita is a supported EPUB source and bidirectional reading-progress client. It can
provide books to Discover, the match queue, managed KOReader devices,
and ebook-only mappings. BookBridge uses Kavita's native KOReader progress endpoint,
so the same Kavita position is visible in its web reader and other compatible
clients.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `KAVITA_ENABLED` | `false` | Turns on Kavita catalog and progress support. |
| Server URL | `KAVITA_SERVER` | empty | Internal/reachable Kavita base URL used by BookBridge. |
| Browser URL | `KAVITA_WEB_URL` | empty | Optional public URL used for dashboard links; falls back to Server URL. |
| Auth Key | `KAVITA_API_KEY` | empty | Per-reader Kavita auth key from **User Settings → 3rd Party Clients**. Treat it like a password. |
| Library ID | `KAVITA_LIBRARY_ID` | empty | Per-reader optional numeric library ID; blank searches all EPUB libraries visible to that key. |
| Collection Name | `KAVITA_COLLECTION_NAME` | `BookBridge` | Per-reader collection that successfully matched books are moved to. |
| Highlight sync | `KAVITA_ANNOTATION_SYNC` | `false` | Per-reader. Two-way highlight and note sync between your Kavita account and your other readers, for books whose Kavita file has the same KOReader document hash as the linked ebook (in practice, the same EPUB file). Highlights you make in Kavita's reader reach KOReader and the other highlight apps; theirs appear in Kavita. Notes edit both ways; deleting a highlight on either side deletes it on the other. A highlight is sent to Kavita only when Kavita would show it on exactly the same text, so a few short highlights on repeated words may stay out. Kavita itself doesn't draw highlights over text the EPUB stores as character codes (such as `&amp;`), its own highlights included. If a highlight changes in Kavita and somewhere else between syncs, Kavita's version is kept, and a highlight edited in Kavita after you deleted it elsewhere comes back. A note saved in Kavita at the very moment BookBridge writes that same highlight can still be overwritten, because Kavita can't refuse an out-of-date write. Connecting a different Kavita account, or a reinstalled Kavita, copies your highlights there; nothing is deleted. Other readers' shared Kavita highlights are never copied. |
| Poll Mode | `KAVITA_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` polls Kavita separately. |
| Poll Interval | `KAVITA_POLL_SECONDS` | `300` | Used when Poll Mode is `custom`. |
| Wait for Position to Settle | `KAVITA_POLL_WAIT_FOR_SETTLE` | `false` | Holds the sync back while your position is still moving between polls, and runs it once it stops. |

Optional "Up Next" collection watch — add an EPUB to a Kavita collection and the
bridge auto-matches it on the next poll:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Watch a Collection | `KAVITA_SHELF_WATCH_ENABLED` | `false` | Turns on auto-matching from a watched Kavita collection. |
| Collection Name | `KAVITA_SHELF_WATCH_NAME` | `Up Next` | Books placed here are auto-matched and moved to the collection above on success. |
| Match Threshold | `KAVITA_SHELF_WATCH_THRESHOLD` | `95` | Minimum match confidence (60–100) before a book is auto-linked. |
| Rescan Interval (Hours) | `KAVITA_SHELF_WATCH_RESCAN_HOURS` | `24` | How often a still-unmatched book is retried. |

??? note "More about Kavita"

    - Create a non-expiring auth key for each reader in Kavita under **User Settings ->
      3rd Party Clients**, then save it under **Account → My Integrations → Kavita**.
    - The Kavita user behind the key must be able to read/download the selected library
      and manage collections if collection workflows are enabled.
    - Kavita support is ebook-only. Grimmory and BookOrbit remain the library-server
      choices when the audio side of a mapping also comes from that service.
    - Only EPUB chapters participate; comic/archive and PDF progress models are outside
      this integration.

### Calibre-Web Automated (CWA)

CWA is a supported ebook source and optional Kobo-sync progress source. Use it to search/download ebooks from Calibre-Web Automated, and enable Kobo sync when you want stock Kobo readers or KOReader-via-CWA to participate in progress sync.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `CWA_ENABLED` | `false` | Turns on OPDS / CWA ebook search and download. |
| Server URL | `CWA_SERVER` | empty | CWA base URL. |
| Username | `CWA_USERNAME` | empty | Per-reader (set in **Account → My Integrations**). |
| Password | `CWA_PASSWORD` | empty | Per-reader. |
| Kobo Sync Enabled | `CWA_SYNC_ENABLED` | `false` | Turns on reading-progress sync through CWA's Kobo sync protocol. |
| Kobo Sync Token | `CWA_SYNC_TOKEN` | empty | Per-reader token used for CWA Kobo sync requests. |
| Write Kobo span bookmarks | `CWA_KOBO_SPAN_SYNC` | `true` | Writes a position marker the device can act on, read from the KEPUB that CWA serves it. Turn it off to send percentage only and leave the device's own bookmark alone. |
| Kobo Sync Poll Mode | `CWA_SYNC_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` polls CWA separately. |
| Kobo Sync Poll Interval | `CWA_SYNC_POLL_SECONDS` | `300` | Used when Kobo Sync Poll Mode is `custom`. |
| Wait for Position to Settle | `CWA_SYNC_POLL_WAIT_FOR_SETTLE` | `false` | Holds the sync back while your position is still moving between polls, and runs it once it stops. |
| Use Calibre ABS Identifier | `CALIBRE_USE_ABS_IDENTIFIER` | `false` | Uses Calibre's `audiobookshelf_id` identifier to make suggestion matching authoritative when available. |
| Calibre Library Path | `CALIBRE_LIBRARY_PATH` | empty | Optional path to the Calibre library containing `metadata.db`, mounted read-only. Used for identifier lookup, and to recognise KOReader copies downloaded from CWA (see below). |

??? note "More about CWA"

    - CWA appears as a standard ebook source in Discover and the match queue.
    - Kobo sync lets CWA-sourced ebook progress participate alongside KOReader, Grimmory, BookOrbit, Storyteller, and ABS ebook progress.
    - The CWA username/password and Kobo sync token are per-reader integration credentials.
    - With **Embed Metadata** on, CWA rewrites an EPUB's metadata on every download, so a copy a reader downloads from CWA does not hash the same as the file BookBridge matched. When `CALIBRE_LIBRARY_PATH` points at the library, BookBridge looks an unknown KOReader hash up in CWA's checksum history (`book_format_checksums`, which CWA creates and writes only while its KOReader sync is enabled) and links it to the matching book on the reader's first sync. If BookBridge has no mapping for that book yet, the hash leads to the book's EPUB in the Calibre library, and auto-discovery maps it on the reader's first forward sync, with CWA as the ebook source when no other library hosts the file. A match you accept from a suggestion gets the CWA source on the reader's next sync, provided the mapping uses that same library file. The EPUB must also be under `BOOKS_DIR` or `EXTRA_EBOOK_DIRS`, and `AUTO_CREATE_EBOOK_MAPPING` must be on.
    - If you use the Audiobookshelf Calibre plugin, the bridge can read the `audiobookshelf_id` identifier from Calibre metadata or CWA as a fallback to avoid fuzzy matching already-linked books.

### Hardcover

Hardcover provides modern reading tracking with a beautiful UI. BookBridge can post reading progress to Hardcover, push selected highlights, and optionally project Grimmory shelves into Hardcover lists. It is a **write-only tracker**: it receives progress but never leads a sync.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `HARDCOVER_ENABLED` | `false` | Turns on Hardcover updates. |
| API Token | `HARDCOVER_TOKEN` | empty | Per-reader personal API token from Hardcover. |
| Update Cooldown (minutes) | `HARDCOVER_UPDATE_COOLDOWN_MINS` | `60` | Global. Minutes of no new progress before a book's position is posted; new progress restarts the wait. Finishing a book posts at once. `0` posts on every sync cycle. |
| Highlight Sync | `HARDCOVER_ANNOTATION_SYNC` | `false` | Global. Pushes supported KOReader highlights to Hardcover. |
| Highlight Sync Interval | `HARDCOVER_ANNOTATION_SYNC_MINUTES` | `30` | Minutes between background Hardcover annotation relay cycles. |
| Grimmory Shelves to Hardcover Lists | `HARDCOVER_GRIMMORY_LIST_SYNC` | `off` | Per-reader. `off`, `all`, `magic`, or `shelf`. |
| Hardcover List Name Prefix | `HARDCOVER_GRIMMORY_LIST_PREFIX` | `Grimmory: ` | Prefix for lists created from Grimmory shelves. |
| Excluded Grimmory Shelves | `HARDCOVER_GRIMMORY_LIST_EXCLUDED_SHELVES` | empty | Comma-separated shelf names to skip during list projection. |
| Add linked books to Want to Read | `HARDCOVER_ADD_ON_LINK` | `true` | Server default; each reader can override. When off, linking a book does not put it on your shelf. It is added once you are more than 2% in, as Currently Reading, or as Read if you have finished it. |

??? note "More about Hardcover"

    - When enabled, progress is synced from KOReader/Audiobookshelf and other bridge leaders to Hardcover.
    - Use the **Edition Picker** on the dashboard to select which specific edition to track.
    - Each reader supplies their own Hardcover token under **Account → My Integrations**.
    - Hardcover lists can also be used as KOReader collections when **KOReader Collections → Collection Source** is set to **Hardcover Lists**.
    - Grimmory shelf projection creates or updates Hardcover lists for books already matched to Hardcover. It is per-reader, so one reader's shelves are not projected into another reader's account.
    - To keep one book off Hardcover, open the Hardcover link window on that book and tick **Keep this book off Hardcover**. This stops progress, highlights and lists for that book. What is already on Hardcover stays. A newly linked book goes on Want to Read right away, so turn **Add linked books to Want to Read** off if a book must never show up there.

### StoryGraph

StoryGraph is a popular alternative to Goodreads that focuses on reading data and moods. Like Hardcover, it is a **write-only tracker**: it receives progress but never leads a sync.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `STORYGRAPH_ENABLED` | `false` | Turns on StoryGraph updates. |
| Session Cookie | `STORYGRAPH_SESSION_COOKIE` | empty | `_storygraph_session` cookie value. |
| Remember User Token | `STORYGRAPH_REMEMBER_USER_TOKEN` | empty | `remember_user_token` cookie value. |
| Update Cooldown (minutes) | `STORYGRAPH_UPDATE_COOLDOWN_MINS` | `60` | Global. Minutes of no new progress before a book's position is posted; new progress restarts the wait. Finishing a book posts at once. `0` posts on every sync cycle. |
| Add linked books to To Read | `STORYGRAPH_ADD_ON_LINK` | `true` | Server default; each reader can override. When off, linking a book does not put it on a list. It is added once you are more than 2% in, as Currently Reading, or as Read if you have finished it. |

??? note "More about StoryGraph"

    - Requires browser cookies for authentication. See [StoryGraph authentication](user-guide.md#storygraph-authentication) for instructions on how to retrieve these.
    - Supports **Edition Picking**: Select specific editions (Paperback, Kindle, etc.) to ensure accurate page counts.
    - **Switch Editions**: The bridge can automatically "switch" your tracked edition on StoryGraph to match your selection.
    - When the selected edition has a page count, BookBridge reports estimated page
      progress and selects **Pages** on the next progress update, even if the book
      previously used Percentage. This cannot guarantee the exact print page for a
      reflowable ebook or audiobook. Books without a page count continue using
      percent.

### Goodreads

Goodreads is a **write-only tracker**, like Hardcover and StoryGraph: it receives your
progress, page count and finished books, and never leads a sync. It is **off by default**.

Goodreads has no public API, so BookBridge works through your own signed-in Goodreads
session. Its progress updates appear in your Goodreads feed like ones you post yourself.
Goodreads' terms don't allow automated access and its pages can change, so updates may
stop working until BookBridge is updated.

| Setting | Key | Default | Description |
|---|---|---|---|
| Enable | `GOODREADS_ENABLED` | `false` | Turns on Goodreads updates. |
| Browser URL | `GOODREADS_BROWSER_URL` | empty | WebDriver address of a Chrome that is signed in to Goodreads (recommended). |
| Session Cookie | `GOODREADS_SESSION_COOKIE` | empty | Your Goodreads `Cookie` header, for use without a browser. |
| Cookie Refresher URL | `GOODREADS_COOKIE_REFRESH_URL` | empty | Address of a [goodreads-cookie-refresher](https://github.com/Lyfts/goodreads-cookie-refresher) service. |
| Cookie Refresher Token | `GOODREADS_COOKIE_REFRESH_TOKEN` | empty | That service's `AUTH_TOKEN`, if set. |
| Update Cooldown (minutes) | `GOODREADS_UPDATE_COOLDOWN_MINS` | `60` | Global. Same meaning as StoryGraph's cooldown. |

??? note "More about Goodreads"

    - **Recommended: a signed-in browser.** Goodreads often blocks plain HTTP requests as a bot.
      BookBridge uses the one Chrome session already open on goodreads.com; it does not open one.
      Run `selenium/standalone-chrome` with a [goodreads-cookie-refresher](https://github.com/Lyfts/goodreads-cookie-refresher),
      which opens that session and keeps it alive, then sign in once through noVNC. The
      [Goodreads guide](apps/goodreads.md) has the full compose recipe. Set **Browser URL** to the internal address,
      for example `http://selenium:4444`. Keep port 4444 off your host ports: that browser is signed in as you.
      Each Goodreads account needs its own browser.
    - **Without a browser**, paste your Goodreads `Cookie` header as **Session Cookie**. This needs no
      extra container but is the least reliable option.
    - Books are matched by ISBN, ASIN or title and author, and you can pick the edition from the
      book's page.

### Fable

Fable is a **write-only tracker**, like Hardcover, StoryGraph and Goodreads: it receives your
progress and finished books but never leads a sync.

Fable has no public API, so BookBridge signs in with your Fable email and password the way
Fable's own apps do, and uses their app API. Fable can change it at any time, so updates may
stop until BookBridge is updated.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `FABLE_ENABLED` | `false` | Turns on Fable updates. |
| Account email | `FABLE_EMAIL` | empty | The email you sign in to Fable with. |
| Account password | `FABLE_PASSWORD` | empty | Your Fable password. Stored encrypted, like other passwords. |
| Update Cooldown (minutes) | `FABLE_UPDATE_COOLDOWN_MINS` | `60` | Global. Same meaning as StoryGraph's cooldown. |

??? note "More about Fable"

    - **Lists:** past 2% a book moves to Currently Reading, and at 99% to Finished. Want to Read is only set
      on a book that isn't on any of your lists yet. A Finished or Did Not Finish book is never moved back.
    - **Matching:** Fable lists each edition as its own book, so BookBridge first looks for the book on your own
      Fable lists (by ISBN, or title and author), then searches Fable by ISBN, ASIN, then title and author.
      Change the match from the book's page with a Fable URL, ID or search text.
    - **Sign-in:** BookBridge keeps the signed-in session in memory and renews it with Fable's refresh token,
      so your password is only sent again after a restart or when the session can't be renewed. After a
      rejected sign-in it waits 30 minutes before trying again.
    - Your rating and reviews are never posted; the book's Fable rating is shown on its card.

### Progress Trackers

Hardcover, StoryGraph, Goodreads and Fable are independent - enable any of them on their cards in
**Settings → Services**. Each reader then picks which they use, and supplies their own
token/cookies, under **Account → My Integrations**. Admins can also manage those values under
**Settings → Users → Integrations**.

When a tracker cannot take a book's update — most often because the book has no match
there, but also when the edition has no page count, the book is missing from the account, or
the service is down — BookBridge retries after 15 minutes, then waits twice as long each
time, up to every 6 hours. New reading progress gets a fresh attempt once its cooldown has
passed. See [troubleshooting](troubleshooting.md#hardcover-or-storygraph-gets-many-requests-or-a-book-never-updates-there).

### Telegram Notifications

Found under **Settings → Server**.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable | `TELEGRAM_ENABLED` | `false` | Turns on Telegram notifications. |
| Bot Token | `TELEGRAM_BOT_TOKEN` | empty | BotFather token. |
| Chat ID | `TELEGRAM_CHAT_ID` | empty | Target user or group ID. |
| Min Log Level | `TELEGRAM_LOG_LEVEL` | `ERROR` | Lowest log severity that gets forwarded. |

### Getting missing books

Found under **Settings → Library & Matching → Getting books**. When a Discover search finds
only the audiobook or only the ebook, readers can request the missing half from BookOrbit or
Shelfmark, and BookBridge pairs it when it arrives. See
[Getting missing books](using/get-books.md).

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Let readers get missing books | `ACQUISITION_ALLOW_READERS` | `false` | Admins can always request; turn this on to let other readers do it too. |

### Shelfmark

Found under **Settings → Library & Matching**.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable Shelfmark | `SHELFMARK_ENABLED` | `false` | Turns on Shelfmark as a source for missing-book requests. An install that already had a Shelfmark URL counts as enabled. |
| Shelfmark URL | `SHELFMARK_URL` | empty | Your Shelfmark server. Settings also shows an **Open Shelfmark** link, and `/shelfmark` opens it. |
| Shelfmark username / password | `SHELFMARK_USER`, `SHELFMARK_PASSWORD` | empty | Per reader, under **Account → My Integrations**. |
| Audiobook destination library | `SHELFMARK_AUDIOBOOK_LIBRARY_ID` | empty | Per reader. The BookOrbit library to scan when a Shelfmark audiobook download finishes; blank leaves it to BookOrbit's normal scans. |

BookOrbit readers can also turn on **Follow audiobook requests I make in BookOrbit and pair
them with my ebook** (`BOOKORBIT_ADOPT_REQUESTS`, per reader, off by default) in their BookOrbit
integration. **Library ID for ebooks I request** and **Library ID for audiobooks I request**
(`BOOKORBIT_REQUEST_LIBRARY_EBOOK`, `BOOKORBIT_REQUEST_LIBRARY_AUDIOBOOK`, per reader, empty) send that
reader's requests to a BookOrbit library; empty uses BookOrbit's default library for the format.

**Pair requested audiobooks with my Audiobookshelf copy of the same files** (`BOOKORBIT_PAIR_ABS_COPY`,
per reader, off by default) is for readers who listen in Audiobookshelf while BookOrbit imports requested
audiobooks into a folder Audiobookshelf also scans. When a requested audiobook arrives, BookBridge pairs the
Audiobookshelf item in the same folder instead of BookOrbit's copy. The two apps can mount the folder at
different paths: the folder and its parent must match, or the folder name and a duration within 1%. If no
single item matches, the BookOrbit copy is paired as before. Pairings made before you turn it on are not moved.

### Series Display

Found under **Settings → Library & Matching**.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Show each series as the book you're reading | `SERIES_SHOW_CURRENT_BOOK_DETAIL` | `false` | Each series on the Library becomes the full card of the book you are on (in progress, or the next unread one), with the series name, how many are finished and the other books listed along its bottom. Click that strip to open the rest of the series. Finished series keep their usual card. When off, a closed series shows each book as a compact row. |

### AI / LLM Providers (Optional)

Found under **Settings → AI**. The bridge can use Ollama, OpenAI, or an OpenAI-compatible local endpoint such as llama-server or llama-swap. The local OpenAI-compatible option expects standard `/v1/models`, `/v1/embeddings`, and `/v1/chat/completions` endpoints.

This is an advanced, opt-in feature. If you run a local [Ollama](https://ollama.com) server, the bridge can use it to make smarter book-match suggestions and to rescue audio↔text alignments that plain text matching misses. Everything here is **off until you enable it**, and every feature falls back to the normal behavior if Ollama is unreachable — so it never blocks a sync.

Connection:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Provider | `LLM_PROVIDER` | `ollama` | `ollama`, `openai`, or `openai_compatible`. llama-server and llama-swap use `openai_compatible`. |
| OpenAI-compatible Base URL | `LLM_BASE_URL` | `http://localhost:8080/v1` | Used by `openai_compatible`; include the `/v1` path. |
| API Key | `LLM_API_KEY` | empty | Optional for local OpenAI-compatible servers. OpenAI cloud uses `OPENAI_API_KEY` or this value. |
| Generic Embedding Model | `LLM_EMBED_MODEL` | empty | Overrides the legacy Ollama embedding model setting for all providers. |
| Generic Chat / Judge Model | `LLM_CHAT_MODEL` | empty | Overrides the legacy Ollama chat model setting for all providers. On OpenAI-compatible servers, BookBridge asks for `reasoning_effort: "none"` and drops it when the server rejects the parameter. If a reply uses its entire budget thinking, BookBridge can retry once at 8,192 tokens when that increases the budget. It remembers the larger budget for that server and model after a complete reply. BookBridge retries HTTP 400 responses with a simpler JSON request. It skips the rejected mode on future requests to the same server and model when the error identifies the mode as unsupported and the simpler request succeeds. |
| Enable | `OLLAMA_ENABLED` | `false` | Master switch for every AI feature below, including **Story so far**. |
| Server URL | `OLLAMA_URL` | `http://ollama:11434` | Your Ollama server. Use container DNS (`http://ollama:11434`) or `http://localhost:11434`. |
| Embedding Model | `OLLAMA_EMBED_MODEL` | `nomic-embed-text` | Used for similarity. Pull it first: `ollama pull nomic-embed-text`. |
| Chat / Judge Model | `OLLAMA_CHAT_MODEL` | `qwen2.5:14b` | Used to judge ambiguous matches. Thinking models such as qwen3 work too: BookBridge turns thinking off for these calls (`"think": false`). |
| Keep the model loaded for | `OLLAMA_KEEP_ALIVE` | `5m` | How long models stay loaded after a request (`5m`, `1h`, `-1` = forever, `0` = unload now). |
| Chat Context Length | `OLLAMA_NUM_CTX` | empty | Context window for judge calls. Empty = server default. |

What it can do — each is a separate toggle, and the defaults below only take effect once **Enable** is on:

| Feature | Env Var | Default | What it does |
| --- | --- | --- | --- |
| Re-rank suggestions | `OLLAMA_RERANK_SUGGESTIONS` | `true` | Re-scores borderline suggestions by meaning, not just fuzzy text. |
| Suppress weak suggestions | `OLLAMA_SUGGEST_JUDGE_GATE` | `true` | Drops candidates the model can't confirm as a real match. |
| Judge ambiguous matches | `OLLAMA_JUDGE_SUGGESTIONS` | `true` | Asks the chat model to resolve close calls. |
| Alignment fallback | `OLLAMA_ALIGN_FALLBACK` | `true` | Locates a position by meaning when fuzzy text matching fails. |
| Ebook position rescue | `OLLAMA_EBOOK_TEXT_FALLBACK` | `true` | The same idea for KoSync/Storyteller ebook lookups. |
| Anchor rescue | `OLLAMA_ALIGN_ANCHOR_RESCUE` | `true` | Builds a real audio↔text map when n-gram alignment fails. |
| Content guard | `OLLAMA_ALIGN_CONTENT_GUARD` | `true` | Refuses to store an alignment when the audio and ebook are clearly different content (wrong edition, abridged, translation). The similarity cutoff (`OLLAMA_ALIGN_CONTENT_MIN_SIM`, default `0.45`) was set for the default `nomic-embed-text`; other embedding models score on their own scale, so a score below it is overruled when the transcript contains the ebook's own text. |
| Tracker match verify | `OLLAMA_TRACKER_MATCH` | `true` | Double-checks Hardcover/StoryGraph matches before writing. |
| Library match rescue | `OLLAMA_LIBRARY_MATCH` | `true` | When a Grimmory/BookOrbit ebook won't match by name, shortlists the library and lets the model pick the right book. |

Story so far — a recap and character list on each book page, written by the provider above:

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Show a "Story so far" recap | `STORY_RECAP_ENABLED` | `false` | Needs **Enable** above. Off by default even then, because it is the heaviest AI feature. |
| Turn Story so far on for every book | `STORY_RECAP_ALL_BOOKS` | `true` | Each book page has its own **Story so far** switch; this sets it for books where nobody has used the switch. Off, recaps are written only for the books you turn on, so a paid provider never reads the others. |
| Model for recaps | `STORY_RECAP_MODEL` | empty | A model name for the provider above (for Ollama, as `ollama list` shows it). Empty uses **Chat / Judge Model**. Give the model at least 12,288 tokens of context; long books may need more for the recap. Recaps send most of each book to the model, so on a paid provider they cost more than the other AI features. |

??? note "How Story so far works"

    - Each book page has a **Story so far** switch. Off, that book gets no recap: nothing is sent to the AI and
      Bridge Sync does not offer one. The switch belongs to the book, so it applies to every reader of it.
    - The EPUB is read in parts of about 16,000 characters, cut at chapter breaks where possible. Each part
      is summarised once with the characters in it; then a short "previously on" recap is written from those
      summaries.
    - Each reader sees only the parts they have finished, going by their own furthest ebook position, or their
      audiobook position when the book has an audio-to-text alignment. Nothing past that point is shown.
    - After a sync moves someone's position, BookBridge prepares the part the furthest reader of that book is
      in, so the next recap is ready when they finish it. It starts once a reader is past 1%.
    - Parts are cached and shared by every reader of an EPUB with the same text. A first recap for a book you
      are deep into takes a few minutes (about 25 seconds per part on a home GPU).

??? note "More about Ollama"

    - The model never runs on hot sync paths — only on linking, suggestion scans, alignment work and, with Story so far on, recap building in the background after a sync — so day-to-day syncing stays fast.
    - Use the **Test** button to confirm the server is reachable. It reports each model's context length and capabilities, and warns if your embedding model can't actually embed.
    - OpenAI-compatible providers are tested with `/v1/models`; embeddings and chat calls are still lazy so local servers can load models on first real use.
    - Existing `OLLAMA_*` feature toggles remain supported. Generic `LLM_*` connection/model settings take precedence when present.
    - Finer tuning knobs (score bands, judge margins, similarity thresholds) are available in the Settings UI if you want them, but the defaults are a sensible starting point.

## Engine settings

### Suggestions

Enabled under **Settings → Library & Matching**. The Discover page (Pairs and Ebook Only) is a review workspace: it waits for your approval before creating mappings unless you turn on auto-match.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Enable Suggestions | `SUGGESTIONS_ENABLED` | `false` | Enables Discover's suggestions and background suggestion discovery. |
| Auto-link audiobooks I start listening to | `AUDIO_AUTOLINK_ENABLED` | `false` | Per-reader, under My Integrations → Audiobook discovery. Links newly started Audiobookshelf and BookOrbit audiobooks; a unique exact BookOrbit ebook match is paired automatically. See [automatic audiobook linking](user-guide.md#audiobooks-you-start-listening-to). |
| Auto-match suggestions at or above a score | `SUGGESTIONS_AUTO_MATCH_ENABLED` | `false` | Links a book automatically when a scan finds a candidate at or above the threshold; lower-scoring suggestions stay on the page for review, and so does an Audiobookshelf item that holds more than one EPUB. |
| Auto-Match Threshold (%) | `SUGGESTIONS_AUTO_MATCH_THRESHOLD` | `100` | 100 links only exact matches (an identifier agreement, or an identical title and author). Below 95 the top candidate is often a different book. |
| Also generate a read-along EPUB for books auto-matched to a BookOrbit audiobook | `SUGGESTIONS_AUTO_MATCH_READALONG` | `false` | Requests a [read-along EPUB](user-guide.md#read-along-epubs-for-bookorbit) for each auto-match to a BookOrbit audiobook, generated once alignment finishes. |
| Scheduled Scan Interval | `SUGGESTIONS_AUTO_SCAN_MINUTES` | `0` | Minutes between scheduled library scans, counted from the end of the previous one (0 = off, minimum 5). Runs as the primary admin, reusing cached results like a normal scan. |
| Ignore local files in Suggestions | `SUGGESTIONS_EXCLUDE_LOCAL_FILES` | `false` | Leaves locally scanned files (`BOOKS_DIR`, `EXTRA_EBOOK_DIRS`) out of Pairs and Ebook Only on the next scan; ebooks from your connected library services stay included. |
| Scheduled Full Refresh | `SUGGESTIONS_FULL_REFRESH_ENABLED` | `false` | Turns the scheduled full refresh on; the schedule field appears once it is ticked. |
| Full Refresh Schedule | `SUGGESTIONS_FULL_REFRESH_CRON` | _(empty)_ | Five-field cron expression (minute hour day-of-month month day-of-week, in the `TZ` timezone; `*`, ranges, steps, lists and `jan`/`sun`-style names). Each time it fires the scan cache is cleared and the whole unmatched library is rescanned. A fire missed while BookBridge was down runs when it comes back, up to a day late. Used only while the full refresh is enabled; empty = off; an invalid expression turns it off and logs a warning. |
| Weekly Full Refresh Day / Time | `SUGGESTIONS_FULL_REFRESH_DAY` / `SUGGESTIONS_FULL_REFRESH_TIME` | `off` / `04:00` | Legacy weekly schedule, used only while `SUGGESTIONS_FULL_REFRESH_ENABLED` is off (`sunday` + `04:20` behaves like `20 4 * * sun`). Saving **Settings → Library & Matching** converts it to the cron setting. |

??? note "More about Suggestions"

    - A normal scan reuses cached results so repeat scans are faster.
    - **Full Refresh** rescans the whole unmatched library from scratch.
    - Scheduled scans never overlap a running scan, and a slow scan pushes the next one back instead of queueing it. The time of the last scheduled scan and the day of the last weekly refresh are stored, so a restart neither scans straight away nor repeats a refresh already done that day.
    - A scheduled scan uses the primary admin's own credentials, the same as that account pressing the buttons on Discover. An open Discover page shows the scheduled results the next time it loads.
    - Discover can queue audiobook-backed links from Audiobookshelf, Grimmory, or BookOrbit, and can use CWA as the ebook side for audiobook-backed, ebook-only, and Storyteller-assisted links.
    - If your audio and ebook providers expose the same mounted `/books` tree,
      sibling files in the same title folder are treated as same-folder matches
      before fuzzy or Ollama scoring.

### Transcription Settings

Found under **Settings → Alignment**. Transcription powers the bridge's own
audio ↔ text alignment; it runs locally by default and needs no external services.

> [!TIP]
> If you use Storyteller, its transcript assets are preferred over SMIL and Whisper whenever they are available and valid — so those books skip transcription entirely.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Provider | `TRANSCRIPTION_PROVIDER` | `local` | `local`, `deepgram`, or `whispercpp`. |
| Whisper Model | `WHISPER_MODEL` | `tiny` | Local Whisper model size or a custom Whisper.cpp model name. |
| Whisper Language | `WHISPER_LANGUAGE` | empty | Local Whisper only. Blank uses the ebook's language, or detects each chunk's language when the ebook names none; a code such as `ru` or `en` fixes it for every book. Applies to new transcriptions; saved transcripts are reused. |
| Skip music and silence | `WHISPER_VAD_FILTER` | `false` | Local Whisper only. Uses voice activity detection to reduce transcription over music and silence while preserving audio timestamps. Check quiet narration before enabling broadly. Applies to new transcriptions. |
| Whisper Device | `WHISPER_DEVICE` | `auto` | `auto`, `cpu`, or `cuda`. |
| Whisper Compute Type | `WHISPER_COMPUTE_TYPE` | `auto` | Precision mode for local Whisper. Auto uses float32 on NVIDIA GPUs that lack efficient float16 support. |
| Whisper.cpp URL | `WHISPER_CPP_URL` | empty | Full endpoint URL, including the path — e.g. `http://HOST:8080/v1/audio/transcriptions`. |
| Whisper.cpp Timeout | `WHISPER_CPP_TIMEOUT` | `600` | Seconds to wait for a single transcription request. Raise it for slow servers or long uploads. |
| Split Uploads | `WHISPER_CPP_CHUNK_MINUTES` | `0` | Split each upload into sub-requests of this many minutes and offset the returned timestamps. `0` disables. |
| Send Original Audio | `WHISPER_CPP_SEND_ORIGINAL` | `false` | Upload the original mp3/m4b instead of converting to WAV and splitting locally. |
| Audio Split Length | `AUDIO_SPLIT_DURATION_MINUTES` | `45` | Chunk length audio is split into before transcription. Lower it if a small GPU runs out of memory. |
| Deepgram API Key | `DEEPGRAM_API_KEY` | empty | Deepgram API key. |
| Deepgram Model | `DEEPGRAM_MODEL` | `nova-2` | Deepgram model tier. |
| SMIL Validation Threshold | `SMIL_VALIDATION_THRESHOLD` | `60` | Minimum token match percentage for accepting SMIL timing data. |
| Refuse alignments that look like a different book | `CONTENT_MATCH_GUARD` | `true` | Refuses to store an alignment when transcript and ebook wording overlap too little, even without Ollama. |
| Content-Match Min Overlap | `CONTENT_MATCH_MIN_OVERLAP` | `0.15` | Minimum direct word n-gram overlap required by the guard. Raise only when you knowingly align a rough edition. |
| Handle chapters read aloud out of order | `ALIGNMENT_SEGMENTED_MAPS` | `false` | Experimental. Enable only for a collection whose audiobook narrates sections in a different order from the EPUB spine, then remap that book. |
| Use Forced Alignment | `CTC_ENABLED` | `true` | Recommended. Aligns each audiobook directly against its ebook's text, word by word, instead of transcribing it first; also locates each chapter directly in the audio, so long books skip Whisper entirely. Runs on the CPU in every image via the default QuartzNet model. Off always uses transcription (Whisper/lexical). New installs default on; existing installs keep whatever they had. |
| Alignment model | `CTC_MODEL` | `quartznet` | `quartznet` (NVIDIA QuartzNet15x5, English only) runs on the CPU in every image. `mms_fa` (Meta MMS, ~1000 languages) needs a self-built image with `INSTALL_CTC=true` and effectively an NVIDIA GPU. Visible under Advanced once forced alignment is on. |
| QuartzNet Model File | `CTC_QUARTZNET_MODEL_PATH` | empty | Optional path to a local `model.onnx` (or the folder holding it). Empty downloads it once (77 MB) from Storyteller's package registry into `/data/models/quartznet15x5-en/`; set this if that download fails. |
| — (environment only, see [above](#set-only-in-the-environment)) | `ALIGN_THREADS` | empty | CPU threads QuartzNet alignment uses. Empty uses the CPUs the container can actually use (its `cpus:` limit, then its CPU affinity), at most 8; the choice is logged when the model loads. Set it to use more than 8, or fewer to leave CPUs for other work. Read when the model first loads, so a change needs a restart. |
| Run the MMS model on | `CTC_DEVICE` | `auto` | MMS only — QuartzNet always runs on the CPU. Uses an NVIDIA GPU when available; CPU is practical only for short books with MMS. |
| Use a read-along's own timings when they check out | `SMIL_SKIP_CTC` | `false` | Applies while forced alignment is on. When the ebook is a read-along (a Storyteller or StoryAlign EPUB with media overlays), checks its timings for places where they lose sync with the audio; timings that pass become the book's map without running forced alignment. Off: forced alignment runs first, and the read-along's timings are used only if it fails. |

??? note "More about Transcription"

    - The **Whisper Model** field in Settings is a text box with common suggestions. You can use a normal preset like `tiny` or enter a custom model name directly.
    - The `whispercpp` provider works with any OpenAI-compatible transcription endpoint — whisper.cpp server, speaches, parakeet, or a proxy such as llama-swap — not just whisper.cpp itself. Use the 🔗 **Test** button next to the URL to check the endpoint before saving. Inside Docker, do not use `localhost`; use the host's LAN IP or the whisper container's service name.
    - **Split Uploads** exists for servers that return one merged segment per request (parakeet does this). Alignment can only be as precise as the segments it gets back, so on those servers set it low — 2 or 3 minutes — and leave it at `0` for servers that already return fine-grained segments.
    - **Send Original Audio** skips local ffmpeg normalization and splitting, which saves minutes per book, but only works on servers that decode arbitrary formats *and* chunk long audio themselves (e.g. parakeet with `-long-audio`). Leave it off for whisper.cpp, which requires 16kHz WAV input. When it is on, **Audio Split Length** no longer applies — the server controls chunking.
    - **Refuse alignments that look like a different book** is the safe default. It prevents a wrong, abridged, or otherwise incompatible ebook/audio pairing from replacing a usable map when semantic matching is unavailable. Check the selected editions before lowering its threshold.
    - **Handle chapters read aloud out of order** is an opt-in fix for an unusual edition where the EPUB's chapter order does not match narration order. It does nothing for normally ordered books. Enable it, then use **Remap alignment** for the affected book.
    - **Forced alignment** is the recommended, default-on method: it runs on the CPU in every published image (standard and `-cuda`) using QuartzNet, and it finds each chapter directly in the audio, so long books skip the Whisper transcript entirely — a 22-hour audiobook takes about 7.5 minutes on a modern 8-thread CPU, a 39-hour one about 15. It falls back to transcription automatically, with no user action needed, for a book that is not in English, whose audio does not follow the text closely enough, whose chapters are narrated out of order, or that appears to be a different book — that fallback is expected, not an error. New installs default it on; existing installs keep whatever they had.
    - For a non-English book, switch **Alignment model** to `mms_fa` under **Advanced — forced alignment model**. MMS needs a self-built image (`INSTALL_CTC=true`) and effectively an NVIDIA GPU — see [Forced alignment for non-English books (MMS)](#forced-alignment-for-non-english-books-mms) below.

### Shared choices

A few choices that used to be repeated on every service card are now one control each
on the Settings page. Saving copies the value into every service's own setting, so the
per-service environment variables in the tables above still work and still seed a first
boot. Where the services currently hold different values, the card says so and each service
keeps its own value until you change that control; the changed value then goes to all of them.

| Settings control | Where | Saves into |
| --- | --- | --- |
| When to check / Check every / Wait until you pause | Reading & Sync → How often each app is checked | `*_POLL_MODE`, `*_POLL_SECONDS`, `*_POLL_WAIT_FOR_SETTLE` for Storyteller, Grimmory (+ audiobooks), BookOrbit (+ audiobooks), Kavita, CWA Kobo sync and BookFusion |
| Sync highlights every (minutes) | Reading & Sync → Highlights & notes | `BOOKORBIT_`, `BOOKLORE_`, `READEST_` and `HARDCOVER_ANNOTATION_SYNC_MINUTES` (the highlight timer always ran on the shortest of these) |
| "Up Next" shelf | Library & Matching → "Up Next" shelf | `BOOKORBIT_`, `BOOKLORE_` and `KAVITA_SHELF_WATCH_ENABLED` / `_NAME` / `_THRESHOLD` / `_RESCAN_HOURS` |
| Wait before posting progress (minutes) | Reading & Sync → Posting to trackers | `HARDCOVER_`, `STORYGRAPH_`, `GOODREADS_` and `FABLE_UPDATE_COOLDOWN_MINS` |

When the services currently disagree, the control shows the fastest custom check timer,
"on" if any service has a switch on, the shortest highlight interval and the longest tracker
cooldown.

### Sync Tuning

Found under **Settings → Reading & Sync**, except the two job-retry rows, which are under **Settings → Server → Background jobs**. Each app that cannot notify BookBridge has one row in **How often each app is checked**; Alignment Health is under **Settings → Alignment**.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Sync every (minutes) | `SYNC_PERIOD_MINS` | `5` | Main background sync interval. |
| Smallest audio move that counts (seconds) | `SYNC_DELTA_ABS_SECONDS` | `60` | Minimum audio move before it counts as real movement. While a BookOrbit audiobook plays, smaller steps add up to one sync; see [How soon a change syncs](apps/bookorbit.md#how-soon-a-change-syncs). |
| Smallest ebook move that counts (%) | `SYNC_DELTA_KOSYNC_PERCENT` | `0.5` | Minimum ebook percentage change before it counts as real movement. |
| Treat apps this close as already in step (%) | `SYNC_DELTA_BETWEEN_CLIENTS_PERCENT` | `0.5` | Minimum gap between clients before propagation begins. |
| Text matching strictness (0–100) | `FUZZY_MATCH_THRESHOLD` | `80` | Matching threshold used by several book and text lookups. |
| Retry a failed job up to (times) | `JOB_MAX_RETRIES` | `5` | Retry count for failed background jobs. |
| Job Retry Delay (Minutes) | `JOB_RETRY_DELAY_MINS` | `15` | Delay before retrying failed jobs. |
| Reading Session Merge Gap (Minutes) | `READING_SESSION_MERGE_MINUTES` | `5` | Groups non-KOReader progress into one session. The effective idle gap is at least twice the sync period and at most 30 minutes. |
| Honor a Deliberate Rewind | `SYNC_TRUST_CORROBORATED_REWIND` | `true` | Lets a rewind lead after the same app reports you continuing from the new position; an isolated stale backward report is held briefly. |
| Position double-check tolerance (seconds) | `LOCATOR_ROUNDTRIP_TOLERANCE_SECONDS` | `30` | Rejects an otherwise character-close rebuilt locator when it lands far away on the audio timeline, which protects segmented maps at a section seam. |

### Advanced Toggles

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| XPath Fallback | `XPATH_FALLBACK_TO_PREVIOUS_SEGMENT` | `false` | Tries the previous segment if a locator lookup fails. |
| Reprocess on Clear | `REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT` | `true` | Rebuilds missing data after resetting progress when needed. |
| Instant Sync | `INSTANT_SYNC_ENABLED` | `true` | Turns ABS playback-triggered sync, KOReader push-triggered sync, the BookOrbit recently-read check and the 30-second check of linked Kindles on or off together. The BookOrbit check reads each reader's recently read list every 10 seconds and syncs only the books on it that changed. It looks right away when BookOrbit announces a change: a position from KOReader or Kobo, a book started or finished, or another whole percent of an audiobook. BookOrbit doesn't announce page turns in its web reader or playback within the same percent, so those wait for the next check. [Follow audiobook](using/koreader-devices.md#follow-an-audiobook) on KOReader tracks playback by itself and works with this off. |
| ABS Socket Listener | `ABS_SOCKET_ENABLED` | `true` | Enables the ABS socket listener used by instant sync. |
| ABS Socket Debounce | `ABS_SOCKET_DEBOUNCE_SECONDS` | `30` | Wait time after ABS playback activity before syncing. |

### Paths and System

Found under **Settings → Server**.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Timezone | `TZ` | `America/New_York` | Container timezone. |
| Log Level | `LOG_LEVEL` | `INFO` | Application log level. |
| Data Directory | `DATA_DIR` | `/data` | Database, cache, and working state. Environment only; Settings shows it read-only. Changing it does not move existing data. |
| Books Directory | `BOOKS_DIR` | `/books` | Local ebook library path inside the container. |
| Extra Ebook Directories | `EXTRA_EBOOK_DIRS` | empty | Additional library folders to search, for multi-library setups where some ebooks live outside `BOOKS_DIR`. Comma- or newline-separated container paths. |
| Audiobooks Directory | `AUDIOBOOKS_DIR` | `/audiobooks` | Local audiobook root. When ABS reports a track path inside this directory and its size matches, BookBridge reads that mounted file directly instead of downloading an audio cache copy. Other tracks keep the existing stream/download path. |
| Storyteller Library Directory | `STORYTELLER_LIBRARY_DIR` | `/storyteller_library` | Optional local Storyteller library path for fallback/download helpers. |
| Storyteller Assets Directory | `STORYTELLER_ASSETS_DIR` | empty | Optional transcript asset root. |
| Storyteller Upload Chunk Size | `STORYTELLER_UPLOAD_CHUNK_SIZE` | `5242880` | TUS upload chunk size in bytes for direct Storyteller uploads. |
| Ebook Cache Size | `EBOOK_CACHE_SIZE` | `3` | Parsed-ebook cache size. |

For the ABS audio shortcut, mount the same underlying audiobook files at the
same container paths in ABS and BookBridge. A path and size match cannot detect
different files of the same size on unrelated mounts.

### Local ebook sources are confined to these directories

`BOOKS_DIR`, everything listed in `EXTRA_EBOOK_DIRS`, and the internal EPUB cache
are the only places BookBridge will read a **Local File** ebook source from. A
path outside them — including one reached through `..` or a symlink pointing out
of a library folder — is refused and logged, and directories and non-regular
files are refused as well.

This is a security boundary, not a convenience filter: it keeps a signed-in
account from reaching files outside your ebook directories. It matters most on
multi-user installs.

The practical consequence: **if some of your ebooks live outside `BOOKS_DIR`, add
those folders to `EXTRA_EBOOK_DIRS`.** Mount them read-only where you can — a
library BookBridge only reads from does not need write access.

## Every setting

Generated from BookBridge's settings registry, so it lists every setting, including ones with no
section above. A linked name has its description earlier on this page. **Applies to** says whether
the value is server-wide or each reader's own; *server default; each reader can override* is a reading or display
preference with a server default; *server and each reader* is a service switch, which
each reader turns on for themselves and the admin can turn off for everyone. **Restart** marks
settings read only at startup, which restart the app when saved in Settings.

<!-- settings-index:start -->

### Audiobookshelf { #every-setting-audiobookshelf }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`ABS_ENABLED`](#audiobookshelf) | `true` | server and each reader | yes |
| [`ABS_SERVER`](#audiobookshelf) | empty | server | yes |
| `ABS_WEB_URL` | empty | server |  |
| [`ABS_KEY`](#audiobookshelf) | empty | each reader | yes |
| [`ABS_LIBRARY_ID`](#audiobookshelf) | empty | each reader | yes |
| [`ABS_COLLECTION_NAME`](#audiobookshelf) | `Synced with KOReader` | each reader | yes |
| [`ABS_COLLECTION_RECONCILE`](#audiobookshelf) | `false` | server |  |
| [`ABS_PROGRESS_OFFSET_SECONDS`](#audiobookshelf) | `0` | server | yes |
| [`ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID`](#audiobookshelf) | `false` | server |  |
| [`ABS_SOCKET_ENABLED`](#advanced-toggles) | `true` | server | yes |
| [`ABS_SOCKET_DEBOUNCE_SECONDS`](#advanced-toggles) | `30` | server |  |
| [`ABS_AUDIO_BOOKMARK_TO_EBOOK`](#audiobookshelf) | `false` | each reader |  |
| [`EBOOK_HIGHLIGHT_TO_AUDIO_BOOKMARK`](#bookorbit) | `false` | each reader |  |
| [`KOREADER_NATIVE_BOOKMARK_SYNC`](#bookorbit) | `false` | each reader |  |
| [`ABS_READING_CHECKPOINTS`](#audiobookshelf) | `false` | server default; each reader can override |  |

### Sign-in { #every-setting-sign-in }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| `REMOTE_AUTH_ENABLED` | `false` | server |  |
| `REMOTE_AUTH_HEADER` | `Remote-User` | server |  |
| `REMOTE_AUTH_TRUSTED_PROXIES` | empty | server |  |

### KOReader / KoSync { #every-setting-koreader-kosync }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`KOSYNC_ENABLED`](#koreader-kosync) | `false` | server and each reader |  |
| [`KOSYNC_SERVER`](#koreader-kosync) | empty | server |  |
| `KOSYNC_USER` | empty | each reader |  |
| `KOSYNC_KEY` | empty | each reader |  |
| `KOSYNC_AUTH_METHOD` | `kosync` | each reader |  |
| [`KOSYNC_CREDENTIALS_FROM_GRIMMORY`](#koreader-kosync) | `false` | server |  |
| [`KOSYNC_HASH_METHOD`](#koreader-kosync) | `content` | server | yes |
| [`KOSYNC_USE_PERCENTAGE_FROM_SERVER`](#koreader-kosync) | `false` | server |  |
| [`KOSYNC_WORD_LEVEL_XPATH`](#koreader-kosync) | `false` | server |  |
| `KOSYNC_RECENT_EXTERNAL_PUT_SECONDS` | `600` | server |  |
| `KOSYNC_AUTO_MAP_ON_AGREEMENT` | `true` | server |  |
| `SYNC_OBSERVATION_TRAIL_SECONDS` | `600` | server |  |
| `SYNC_REWIND_CORROBORATION_COUNT` | `2` | server |  |
| [`SYNC_TRUST_CORROBORATED_REWIND`](#sync-tuning) | `true` | server |  |
| `SYNC_REWIND_HOLD_SECONDS` | `300` | server |  |
| `KOSYNC_HASH_RECONCILE_ENABLED` | `true` | server |  |
| `KOSYNC_HASH_RECONCILE_MINUTES` | `360` | server |  |
| [`KOSYNC_XPATH_ORDER_ENABLED`](#koreader-kosync) | `false` | server |  |
| `KOSYNC_FURTHEST_WINS` | `true` | server default; each reader can override |  |
| [`KOSYNC_ACTIVE_DEVICE_WINS`](#koreader-kosync) | `shadow` | server |  |
| [`KOSYNC_TRUSTED_PROXIES`](#koreader-kosync) | empty | server |  |
| [`KOSYNC_PUT_DEBOUNCE_SECONDS`](#koreader-kosync) | `300` | server |  |
| `KOSYNC_BOOKORBIT_DISCOVERY_LIMIT` | `40` | server |  |
| `AUTO_CREATE_EBOOK_MAPPING` | `true` | server |  |
| `KOREADER_COMBINE_DEVICE_STATS` | `true` | server |  |
| [`KOREADER_ANNOTATION_SYNC`](#koreader-kosync) | `true` | server default; each reader can override |  |
| [`KOREADER_STATUS_SYNC_ENABLED`](#koreader-kosync) | `true` | server default; each reader can override |  |
| [`KOREADER_SYNC_READ_HISTORY`](#koreader-kosync) | `false` | server default; each reader can override |  |
| [`HIGHLIGHTS_EXPORT_ENABLED`](#koreader-kosync) | `false` | each reader |  |
| [`HIGHLIGHTS_EXPORT_FOLDER`](#koreader-kosync) | empty | each reader |  |
| [`HIGHLIGHTS_EXPORT_DIR`](#koreader-kosync) | empty | server |  |

### Storyteller { #every-setting-storyteller }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`STORYTELLER_ENABLED`](#storyteller) | `false` | server and each reader |  |
| [`STORYTELLER_API_URL`](#storyteller) | empty | server | yes |
| [`STORYTELLER_USER`](#storyteller) | empty | each reader | yes |
| [`STORYTELLER_PASSWORD`](#storyteller) | empty | each reader | yes |
| [`STORYTELLER_AUTO_LINK`](#storyteller) | `false` | each reader |  |
| [`STORYTELLER_COLLECTION_NAME`](#storyteller) | `Synced with KOReader` | server |  |

### Grimmory { #every-setting-grimmory }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`BOOKLORE_ENABLED`](#grimmory) | `false` | server and each reader |  |
| [`BOOKLORE_SERVER`](#grimmory) | empty | server | yes |
| `BOOKLORE_WEB_URL` | empty | server |  |
| [`BOOKLORE_USER`](#grimmory) | empty | each reader | yes |
| [`BOOKLORE_PASSWORD`](#grimmory) | empty | each reader | yes |
| [`BOOKLORE_SHELF_NAME`](#grimmory) | empty | each reader | yes |
| [`BOOKLORE_LIBRARY_ID`](#grimmory) | empty | each reader |  |
| [`GRIMMORY_READING_SESSIONS`](#grimmory) | `true` | server |  |
| [`BOOKLORE_ANNOTATION_SYNC`](#grimmory) | `false` | each reader |  |
| [`BOOKLORE_ANNOTATION_SYNC_MINUTES`](#grimmory) | `15` | server |  |
| [`BOOKLORE_AUDIO_BOOKMARK_TO_EBOOK`](#grimmory) | `false` | each reader |  |
| [`DEVICE_SYNC_COLLECTION_SOURCE`](#grimmory) | `grimmory` | each reader |  |
| [`DEVICE_SYNC_COLLECTIONS`](#grimmory) | `off` | each reader |  |
| [`DEVICE_SYNC_EXCLUDED_SHELVES`](#grimmory) | empty | each reader |  |
| [`DEVICE_SYNC_SHELF_FILTER`](#grimmory) | empty | each reader |  |
| [`DEVICE_SYNC_HARDCOVER_LISTS`](#grimmory) | `all` | each reader |  |
| [`DEVICE_SYNC_HARDCOVER_LIST_NAMES`](#grimmory) | empty | each reader |  |
| [`DEVICE_SYNC_CALIBRE_COLUMNS`](#grimmory) | empty | each reader |  |
| [`DEVICE_SYNC_CALIBRE_COLLECTION_PREFIX`](#grimmory) | empty | each reader |  |
| `DEVICE_SYNC_EBOOK_CACHE_TTL_MINUTES` | `360` | server |  |
| [`BOOKLORE_SHELF_REQUIRE_ALIGNMENT`](#grimmory) | `false` | server |  |
| [`BOOKLORE_SHELF_OWNER`](#grimmory) | empty | server |  |
| `BOOKLORE_SHELF_WATCH_ENABLED` | `false` | server |  |
| `BOOKLORE_SHELF_WATCH_NAME` | `Up Next` | server |  |
| `BOOKLORE_SHELF_WATCH_THRESHOLD` | `95` | server |  |
| `BOOKLORE_SHELF_WATCH_RESCAN_HOURS` | `24` | server |  |

### BookOrbit { #every-setting-bookorbit }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`BOOKORBIT_ENABLED`](#bookorbit) | `false` | server and each reader |  |
| [`BOOKORBIT_AUDIO_ENABLED`](#bookorbit) | `true` | server |  |
| [`BOOKORBIT_SERVER`](#bookorbit) | empty | server |  |
| `BOOKORBIT_WEB_URL` | empty | server |  |
| [`BOOKORBIT_USER`](#bookorbit) | empty | each reader |  |
| [`BOOKORBIT_PASSWORD`](#bookorbit) | empty | each reader |  |
| [`BOOKORBIT_API_KEY`](#bookorbit) | empty | each reader |  |
| [`BOOKORBIT_SHELF_NAME`](#bookorbit) | `Kobo` | each reader |  |
| `BOOKORBIT_ADOPT_REQUESTS` | `false` | each reader |  |
| `BOOKORBIT_PAIR_ABS_COPY` | `false` | each reader |  |
| [`BOOKORBIT_AUDIO_BOOKMARK_TO_EBOOK`](#bookorbit) | `false` | each reader |  |
| [`BOOKORBIT_POLL_MODE`](#bookorbit) | `global` | server |  |
| [`BOOKORBIT_POLL_SECONDS`](#bookorbit) | `300` | server |  |
| [`BOOKORBIT_LIBRARY_ID`](#bookorbit) | empty | each reader |  |
| `BOOKORBIT_REQUEST_LIBRARY_EBOOK` | empty | each reader |  |
| `BOOKORBIT_REQUEST_LIBRARY_AUDIOBOOK` | empty | each reader |  |
| [`BOOKORBIT_POLL_WAIT_FOR_SETTLE`](#bookorbit) | `false` | server |  |
| [`BOOKORBIT_AUDIO_POLL_MODE`](#bookorbit) | `global` | server |  |
| [`BOOKORBIT_AUDIO_POLL_SECONDS`](#bookorbit) | `300` | server |  |
| [`BOOKORBIT_AUDIO_POLL_WAIT_FOR_SETTLE`](#bookorbit) | `false` | server |  |
| [`BOOKORBIT_READING_SESSIONS`](#bookorbit) | `true` | server |  |
| [`BOOKORBIT_SHELF_WATCH_ENABLED`](#bookorbit) | `false` | server |  |
| [`BOOKORBIT_SHELF_WATCH_NAME`](#bookorbit) | `Up Next` | server |  |
| [`BOOKORBIT_SHELF_WATCH_THRESHOLD`](#bookorbit) | `95` | server |  |
| [`BOOKORBIT_SHELF_WATCH_RESCAN_HOURS`](#bookorbit) | `24` | server |  |
| [`BOOKORBIT_SHELF_WATCH_READALONG`](#bookorbit) | `false` | server |  |
| [`BOOKORBIT_READING_WATCH_ENABLED`](#bookorbit) | `false` | server |  |
| [`BOOKORBIT_ANNOTATION_SYNC_MINUTES`](#bookorbit) | `15` | server |  |
| [`BOOKORBIT_KOSYNC_OWNER`](#bookorbit) | empty | each reader |  |
| [`BOOKORBIT_READALONG_POLICY`](#bookorbit) | `defer` | server |  |
| [`READALONG_AUDIO_BITRATE`](#bookorbit) | `32k` | server |  |

### Kavita { #every-setting-kavita }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`KAVITA_ENABLED`](#kavita) | `false` | server and each reader |  |
| [`KAVITA_SERVER`](#kavita) | empty | server |  |
| [`KAVITA_WEB_URL`](#kavita) | empty | server |  |
| [`KAVITA_API_KEY`](#kavita) | empty | each reader |  |
| [`KAVITA_LIBRARY_ID`](#kavita) | empty | each reader |  |
| [`KAVITA_COLLECTION_NAME`](#kavita) | `BookBridge` | each reader |  |
| [`KAVITA_ANNOTATION_SYNC`](#kavita) | `false` | each reader |  |
| [`KAVITA_POLL_MODE`](#kavita) | `global` | server |  |
| [`KAVITA_POLL_SECONDS`](#kavita) | `300` | server |  |
| [`KAVITA_POLL_WAIT_FOR_SETTLE`](#kavita) | `false` | server |  |
| [`KAVITA_SHELF_WATCH_ENABLED`](#kavita) | `false` | server |  |
| [`KAVITA_SHELF_WATCH_NAME`](#kavita) | `Up Next` | server |  |
| [`KAVITA_SHELF_WATCH_THRESHOLD`](#kavita) | `95` | server |  |
| [`KAVITA_SHELF_WATCH_RESCAN_HOURS`](#kavita) | `24` | server |  |

### BookFusion { #every-setting-bookfusion }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`BOOKFUSION_ENABLED`](#bookfusion) | `false` | server and each reader |  |
| [`BOOKFUSION_API_URL`](#bookfusion) | `https://www.bookfusion.com` | server |  |
| [`BOOKFUSION_ACCESS_TOKEN`](#bookfusion) | empty | each reader |  |
| [`BOOKFUSION_API_KEY`](#bookfusion) | empty | each reader |  |
| [`BOOKFUSION_ANNOTATION_SYNC`](#bookfusion) | `false` | each reader |  |
| [`BOOKFUSION_POLL_MODE`](#bookfusion) | `global` | server |  |
| [`BOOKFUSION_POLL_SECONDS`](#bookfusion) | `300` | server |  |
| `BOOKFUSION_POLL_WAIT_FOR_SETTLE` | `false` | server |  |

### Kindle { #every-setting-kindle }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`KINDLE_ENABLED`](#kindle) | `false` | server and each reader |  |
| [`KINDLE_POLL_MODE`](#kindle) | `custom` | server |  |
| [`KINDLE_POLL_SECONDS`](#kindle) | `300` | server |  |
| [`KINDLE_POLL_WAIT_FOR_SETTLE`](#kindle) | `false` | server |  |
| [`KINDLE_SEND_ON_MATCH`](#kindle) | `false` | each reader |  |
| [`KINDLE_ANNOTATION_SYNC`](#kindle) | `false` | each reader |  |

### Calibre-Web Automated { #every-setting-calibre-web-automated }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`CWA_ENABLED`](#calibre-web-automated-cwa) | `false` | server and each reader |  |
| [`CWA_SERVER`](#calibre-web-automated-cwa) | empty | server | yes |
| `CWA_WEB_URL` | empty | server |  |
| [`CWA_USERNAME`](#calibre-web-automated-cwa) | empty | each reader | yes |
| [`CWA_PASSWORD`](#calibre-web-automated-cwa) | empty | each reader | yes |
| [`CWA_SYNC_ENABLED`](#calibre-web-automated-cwa) | `false` | server and each reader |  |
| [`CWA_SYNC_TOKEN`](#calibre-web-automated-cwa) | empty | each reader | yes |
| [`CWA_KOBO_SPAN_SYNC`](#calibre-web-automated-cwa) | `true` | server |  |
| [`CWA_SYNC_POLL_MODE`](#calibre-web-automated-cwa) | `global` | server |  |
| [`CWA_SYNC_POLL_SECONDS`](#calibre-web-automated-cwa) | `300` | server |  |
| [`CWA_SYNC_POLL_WAIT_FOR_SETTLE`](#calibre-web-automated-cwa) | `false` | server |  |
| [`CALIBRE_USE_ABS_IDENTIFIER`](#calibre-web-automated-cwa) | `false` | server |  |
| [`CALIBRE_LIBRARY_PATH`](#calibre-web-automated-cwa) | empty | server |  |

### Readest { #every-setting-readest }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`READEST_ENABLED`](#readest) | `true` | server and each reader |  |
| [`READEST_ANNOTATION_SYNC`](#readest) | `false` | each reader |  |
| [`READEST_ANNOTATION_SYNC_MINUTES`](#readest) | `15` | server |  |
| [`READEST_EMAIL`](#readest) | empty | each reader |  |
| [`READEST_PASSWORD`](#readest) | empty | each reader |  |
| [`READEST_SUPABASE_URL`](#readest) | `https://readest.supabase.co` | server |  |
| [`READEST_SUPABASE_ANON_KEY`](#readest) | empty | server |  |
| [`READEST_API_URL`](#readest) | `https://web.readest.com/api` | server |  |
| [`READEST_UPLOAD_ON_MATCH`](#readest) | `false` | each reader |  |
| [`READEST_GROUP_NAME`](#readest) | `BookBridge` | each reader |  |
| [`READEST_UPLOAD_READING`](#readest) | `false` | each reader |  |
| [`READEST_UPLOAD_MAX_PER_RUN`](#readest) | `5` | server |  |
| [`READEST_UPLOAD_SWEEP_MINUTES`](#readest) | `60` | server |  |

### Hardcover { #every-setting-hardcover }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`HARDCOVER_ENABLED`](#hardcover) | `false` | server and each reader |  |
| [`HARDCOVER_TOKEN`](#hardcover) | empty | each reader | yes |
| [`HARDCOVER_UPDATE_COOLDOWN_MINS`](#hardcover) | `60` | server |  |
| [`HARDCOVER_ANNOTATION_SYNC`](#hardcover) | `false` | server |  |
| [`HARDCOVER_ANNOTATION_SYNC_MINUTES`](#hardcover) | `30` | server |  |
| [`HARDCOVER_GRIMMORY_LIST_SYNC`](#hardcover) | `off` | each reader |  |
| [`HARDCOVER_GRIMMORY_LIST_PREFIX`](#hardcover) | `Grimmory: ` | each reader |  |
| [`HARDCOVER_GRIMMORY_LIST_EXCLUDED_SHELVES`](#hardcover) | empty | each reader |  |
| [`HARDCOVER_ADD_ON_LINK`](#hardcover) | `true` | server default; each reader can override |  |

### StoryGraph { #every-setting-storygraph }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`STORYGRAPH_ENABLED`](#storygraph) | `false` | server and each reader |  |
| [`STORYGRAPH_SESSION_COOKIE`](#storygraph) | empty | each reader |  |
| [`STORYGRAPH_REMEMBER_USER_TOKEN`](#storygraph) | empty | each reader |  |
| [`STORYGRAPH_UPDATE_COOLDOWN_MINS`](#storygraph) | `60` | server |  |
| [`STORYGRAPH_ADD_ON_LINK`](#storygraph) | `true` | server default; each reader can override |  |

### Goodreads { #every-setting-goodreads }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`GOODREADS_ENABLED`](#goodreads) | `false` | server and each reader |  |
| [`GOODREADS_SESSION_COOKIE`](#goodreads) | empty | each reader |  |
| [`GOODREADS_COOKIE_REFRESH_URL`](#goodreads) | empty | each reader |  |
| [`GOODREADS_COOKIE_REFRESH_TOKEN`](#goodreads) | empty | each reader |  |
| [`GOODREADS_BROWSER_URL`](#goodreads) | empty | each reader |  |
| [`GOODREADS_UPDATE_COOLDOWN_MINS`](#goodreads) | `60` | server |  |

### Fable { #every-setting-fable }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`FABLE_ENABLED`](#fable) | `false` | server and each reader |  |
| [`FABLE_EMAIL`](#fable) | empty | each reader |  |
| [`FABLE_PASSWORD`](#fable) | empty | each reader |  |
| [`FABLE_UPDATE_COOLDOWN_MINS`](#fable) | `60` | server |  |

### AI { #every-setting-ai }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`LLM_PROVIDER`](#ai-llm-providers-optional) | `ollama` | server | yes |
| [`LLM_BASE_URL`](#ai-llm-providers-optional) | `http://localhost:8080/v1` | server |  |
| [`LLM_API_KEY`](#ai-llm-providers-optional) | empty | server |  |
| [`LLM_EMBED_MODEL`](#ai-llm-providers-optional) | empty | server |  |
| [`LLM_CHAT_MODEL`](#ai-llm-providers-optional) | empty | server |  |
| `LLM_NUM_CTX` | empty | server |  |
| [`OLLAMA_ENABLED`](#ai-llm-providers-optional) | `false` | server |  |
| [`OLLAMA_URL`](#ai-llm-providers-optional) | `http://ollama:11434` | server |  |
| [`OLLAMA_EMBED_MODEL`](#ai-llm-providers-optional) | `nomic-embed-text` | server |  |
| [`OLLAMA_CHAT_MODEL`](#ai-llm-providers-optional) | `qwen2.5:14b` | server |  |
| [`OLLAMA_KEEP_ALIVE`](#ai-llm-providers-optional) | `5m` | server |  |
| [`OLLAMA_NUM_CTX`](#ai-llm-providers-optional) | empty | server |  |
| [`OLLAMA_RERANK_SUGGESTIONS`](#ai-llm-providers-optional) | `true` | server |  |
| `OLLAMA_RERANK_BAND_MIN` | `60` | server |  |
| `OLLAMA_RERANK_BAND_MAX` | `95` | server |  |
| [`OLLAMA_JUDGE_SUGGESTIONS`](#ai-llm-providers-optional) | `true` | server |  |
| `OLLAMA_JUDGE_MARGIN` | `5` | server |  |
| `OLLAMA_JUDGE_CONFIDENCE_MIN` | `85` | server |  |
| [`OLLAMA_ALIGN_FALLBACK`](#ai-llm-providers-optional) | `true` | server |  |
| `OLLAMA_ALIGN_SIM_THRESHOLD` | `0.72` | server |  |
| [`OLLAMA_EBOOK_TEXT_FALLBACK`](#ai-llm-providers-optional) | `true` | server |  |
| [`OLLAMA_ALIGN_ANCHOR_RESCUE`](#ai-llm-providers-optional) | `true` | server |  |
| `OLLAMA_ALIGN_MAX_WINDOWS` | `80` | server |  |
| [`OLLAMA_ALIGN_CONTENT_GUARD`](#ai-llm-providers-optional) | `true` | server |  |
| `OLLAMA_ALIGN_CONTENT_MIN_SIM` | `0.45` | server |  |
| [`OLLAMA_SUGGEST_JUDGE_GATE`](#ai-llm-providers-optional) | `true` | server |  |
| `OLLAMA_SUGGEST_AUTOKEEP_SCORE` | `90` | server |  |
| [`OLLAMA_TRACKER_MATCH`](#ai-llm-providers-optional) | `true` | server |  |
| [`OLLAMA_LIBRARY_MATCH`](#ai-llm-providers-optional) | `true` | server |  |
| [`STORY_RECAP_ENABLED`](#ai-llm-providers-optional) | `false` | server |  |
| [`STORY_RECAP_MODEL`](#ai-llm-providers-optional) | empty | server |  |
| [`STORY_RECAP_ALL_BOOKS`](#ai-llm-providers-optional) | `true` | server |  |

### Diagnostics { #every-setting-diagnostics }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| `DIAGNOSTICS_OPT_IN` | `false` | server |  |
| `DIAGNOSTICS_ENDPOINT_URL` | `https://bookbridge-diagnostics.duckdns.org/api/v1/diagnostics` | server |  |

### Telegram { #every-setting-telegram }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`TELEGRAM_ENABLED`](#telegram-notifications) | `false` | server | yes |
| [`TELEGRAM_BOT_TOKEN`](#telegram-notifications) | empty | server | yes |
| [`TELEGRAM_CHAT_ID`](#telegram-notifications) | empty | server | yes |
| [`TELEGRAM_LOG_LEVEL`](#telegram-notifications) | `ERROR` | server | yes |

### Getting missing books { #every-setting-getting-missing-books }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`SHELFMARK_URL`](#shelfmark) | empty | server |  |
| [`SHELFMARK_ENABLED`](#shelfmark) | `false` | server |  |
| `SHELFMARK_USER` | empty | each reader |  |
| `SHELFMARK_PASSWORD` | empty | each reader |  |
| [`SHELFMARK_AUDIOBOOK_LIBRARY_ID`](#shelfmark) | empty | each reader |  |
| [`ACQUISITION_ALLOW_READERS`](#getting-missing-books) | `false` | server |  |

### Sync, matching and alignment { #every-setting-sync-matching-and-alignment }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| [`SYNC_PERIOD_MINS`](#sync-tuning) | `5` | server | yes |
| [`SYNC_DELTA_ABS_SECONDS`](#sync-tuning) | `60` | server | yes |
| [`SYNC_DELTA_KOSYNC_PERCENT`](#sync-tuning) | `0.5` | server | yes |
| [`SYNC_DELTA_BETWEEN_CLIENTS_PERCENT`](#sync-tuning) | `0.5` | server | yes |
| `SYNC_FRESHNESS_GUARDS` | `true` | server |  |
| `SYNC_COMPLETION_PROPAGATION` | `false` | server default; each reader can override |  |
| `SYNC_COMPLETION_THRESHOLD` | `99` | server |  |
| `SYNC_ROLLBACK_VETO_SECONDS` | `600` | server |  |
| [`LOCATOR_ROUNDTRIP_TOLERANCE_SECONDS`](#sync-tuning) | `30` | server |  |
| [`XPATH_FALLBACK_TO_PREVIOUS_SEGMENT`](#advanced-toggles) | `false` | server | yes |
| [`SYNC_ABS_EBOOK`](#audiobookshelf) | `false` | server |  |
| [`ABS_EBOOK_LOCATOR_FORMAT`](#audiobookshelf) | `cfi` | server |  |
| [`REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT`](#advanced-toggles) | `true` | server |  |
| [`FUZZY_MATCH_THRESHOLD`](#sync-tuning) | `80` | server | yes |
| [`SUGGESTIONS_ENABLED`](#suggestions) | `false` | server |  |
| [`AUDIO_AUTOLINK_ENABLED`](#suggestions) | `false` | each reader |  |
| [`SUGGESTIONS_AUTO_MATCH_ENABLED`](#suggestions) | `false` | server |  |
| [`SUGGESTIONS_AUTO_MATCH_THRESHOLD`](#suggestions) | `100` | server |  |
| [`SUGGESTIONS_AUTO_MATCH_READALONG`](#suggestions) | `false` | server |  |
| [`SUGGESTIONS_EXCLUDE_LOCAL_FILES`](#suggestions) | `false` | server |  |
| [`SUGGESTIONS_AUTO_SCAN_MINUTES`](#suggestions) | `0` | server |  |
| [`SUGGESTIONS_FULL_REFRESH_ENABLED`](#suggestions) | `false` | server |  |
| [`SUGGESTIONS_FULL_REFRESH_CRON`](#suggestions) | empty | server |  |
| `SUGGESTIONS_FULL_REFRESH_DAY` | `off` | server |  |
| `SUGGESTIONS_FULL_REFRESH_TIME` | `04:00` | server |  |
| [`INSTANT_SYNC_ENABLED`](#advanced-toggles) | `true` | server | yes |
| `KOREADER_SESSION_GAP_MINUTES` | `30` | server |  |
| [`READING_SESSION_MERGE_MINUTES`](#sync-tuning) | `5` | server |  |
| [`STORYTELLER_POLL_MODE`](#storyteller) | `global` | server |  |
| [`STORYTELLER_POLL_SECONDS`](#storyteller) | `45` | server |  |
| `STORYTELLER_POLL_WAIT_FOR_SETTLE` | `false` | server |  |
| `STORYTELLER_LISTENING_SESSIONS` | `true` | server default; each reader can override |  |
| [`BOOKLORE_POLL_MODE`](#grimmory) | `global` | server |  |
| [`BOOKLORE_POLL_SECONDS`](#grimmory) | `300` | server |  |
| [`BOOKLORE_POLL_WAIT_FOR_SETTLE`](#grimmory) | `false` | server |  |
| [`BOOKLORE_AUDIO_POLL_MODE`](#grimmory) | `global` | server |  |
| [`BOOKLORE_AUDIO_POLL_SECONDS`](#grimmory) | `300` | server |  |
| [`BOOKLORE_AUDIO_POLL_WAIT_FOR_SETTLE`](#grimmory) | `false` | server |  |

### Server, paths and interface { #every-setting-server-paths-and-interface }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| `UI_MODE` | `classic` | each reader |  |
| `UI_THEME` | `auto` | server default; each reader can override |  |
| `UI_ACCENT` | `amber` | server default; each reader can override |  |
| `UI_LIBRARY_STYLE` | `cards` | server default; each reader can override |  |
| `UI_SHELF_FINISH` | `theme` | server default; each reader can override |  |
| `UI_LIBRARY_BACKGROUND` | `none` | server default; each reader can override |  |
| `UI_SHELF_PROPS` | `false` | server default; each reader can override |  |
| `UI_SHELF_PROP_KINDS` | `bookends,plant,stack,candle` | server default; each reader can override |  |
| `UI_SHELF_PROP_AMOUNT` | `3` | server default; each reader can override |  |
| `UI_COVER_FINISH` | `standard` | server default; each reader can override |  |
| `UI_COVER_SIZE` | `2` | server default; each reader can override |  |
| `UI_SHOW_PROGRESS` | `true` | server default; each reader can override |  |
| `UI_SHOW_FINISHED` | `true` | server default; each reader can override |  |
| `UI_SHOW_FORMAT_STRIP` | `true` | server default; each reader can override |  |
| `UI_SHOW_RATINGS` | `true` | server default; each reader can override |  |
| `UI_SHOW_TITLES` | `true` | server default; each reader can override |  |
| `UI_SHOW_HERO` | `true` | server default; each reader can override |  |
| `UI_HERO_CONTENT` | `stats` | server default; each reader can override |  |
| [`TZ`](#paths-and-system) | `America/New_York` | server | yes |
| [`LOG_LEVEL`](#paths-and-system) | `INFO` | server | yes |
| [`DATA_DIR`](#paths-and-system) | `/data` | server | yes |
| [`BOOKS_DIR`](#paths-and-system) | `/books` | server | yes |
| [`EXTRA_EBOOK_DIRS`](#paths-and-system) | empty | server | yes |
| [`AUDIOBOOKS_DIR`](#paths-and-system) | `/audiobooks` | server | yes |
| [`STORYTELLER_LIBRARY_DIR`](#storyteller) | `/storyteller_library` | server | yes |
| [`STORYTELLER_ASSETS_DIR`](#storyteller) | empty | server |  |
| [`STORYTELLER_UPLOAD_CHUNK_SIZE`](#storyteller) | `5242880` | server |  |
| `STORYTELLER_NO_EPUB_CACHE` | `false` | server |  |
| [`STORYTELLER_LIBRARY_TIMEOUT`](#storyteller) | `10` | server |  |
| `STORYTELLER_RECOVERY_MAX_WAIT_MINUTES` | `360` | server | yes |
| `STORYTELLER_RECOVERY_POLL_INTERVAL_MINUTES` | `2` | server | yes |
| [`EBOOK_CACHE_SIZE`](#paths-and-system) | `3` | server | yes |
| `ALIGNMENT_CACHE_SIZE` | `3` | server | yes |
| [`JOB_MAX_RETRIES`](#sync-tuning) | `5` | server |  |
| [`JOB_RETRY_DELAY_MINS`](#sync-tuning) | `15` | server |  |
| [`WHISPER_MODEL`](#transcription-settings) | `tiny` | server |  |
| [`ALIGNMENT_WORKER_TOKEN`](#on-the-main-instance) | empty | server |  |
| [`ALIGNMENT_LOCAL_WORKER`](#on-the-main-instance) | `true` | server |  |
| [`WHISPER_DEVICE`](#transcription-settings) | `auto` | server |  |
| [`WHISPER_COMPUTE_TYPE`](#transcription-settings) | `auto` | server |  |
| [`WHISPER_VAD_FILTER`](#transcription-settings) | `false` | server |  |
| [`WHISPER_LANGUAGE`](#transcription-settings) | empty | server |  |
| [`TRANSCRIPTION_PROVIDER`](#transcription-settings) | `local` | server |  |
| [`DEEPGRAM_API_KEY`](#transcription-settings) | empty | server |  |
| [`DEEPGRAM_MODEL`](#transcription-settings) | `nova-2` | server |  |
| [`WHISPER_CPP_URL`](#transcription-settings) | empty | server |  |
| [`WHISPER_CPP_TIMEOUT`](#transcription-settings) | `600` | server |  |
| [`WHISPER_CPP_SEND_ORIGINAL`](#transcription-settings) | `false` | server |  |
| [`WHISPER_CPP_CHUNK_MINUTES`](#transcription-settings) | `0` | server |  |
| [`CTC_ENABLED`](#transcription-settings) | `true` | server |  |
| [`CTC_MODEL`](#transcription-settings) | `quartznet` | server |  |
| [`CTC_QUARTZNET_MODEL_PATH`](#transcription-settings) | empty | server | yes |
| [`CTC_DEVICE`](#transcription-settings) | `auto` | server | yes |
| [`SMIL_SKIP_CTC`](#transcription-settings) | `false` | server |  |
| [`ALIGNMENT_SEGMENTED_MAPS`](#transcription-settings) | `false` | server |  |
| [`CONTENT_MATCH_GUARD`](#transcription-settings) | `true` | server |  |
| [`CONTENT_MATCH_MIN_OVERLAP`](#transcription-settings) | `0.15` | server |  |
| [`AUDIO_SPLIT_DURATION_MINUTES`](#transcription-settings) | `45` | server |  |
| [`SMIL_VALIDATION_THRESHOLD`](#transcription-settings) | `60` | server |  |
| `TRANSCRIPT_MIN_COVERAGE` | `0.85` | server |  |
| `DIAGNOSTICS_MAX_PAYLOAD_BYTES` | `800000` | server |  |
| `SHARE_ALL_BOOKS_WITH_ALL_USERS` | `false` | server |  |
| [`SERIES_SHOW_CURRENT_BOOK_DETAIL`](#series-display) | `false` | server default; each reader can override |  |

### Set by BookBridge { #every-setting-set-by-bookbridge }

| Variable | Default | Applies to | Restart |
| --- | --- | --- | --- |
| `READEST_ACCESS_TOKEN` | empty | each reader |  |
| `READEST_REFRESH_TOKEN` | empty | each reader |  |
| `READEST_TOKEN_EXPIRES_AT` | empty | each reader |  |
| `SERVICE_GATE_RECONCILED` | empty | server |  |
| `DIAGNOSTICS_PROMPTED` | empty | server |  |
| `DIAGNOSTICS_INSTANCE_ID` | empty | server |  |
| `DIAGNOSTICS_LAST_SENT` | empty | server |  |
| `DIAGNOSTICS_INGEST_TOKEN` | empty | server |  |

<!-- settings-index:end -->

## Remote Alignment Workers (Optional)

Aligning an audiobook to its ebook is CPU-heavy, and BookBridge aligns one book at a
time. A NAS with a `cpus:` limit can take days over a large backlog while a desktop on
the same network sits idle. A **worker** is the same image started in worker mode on
another machine. It takes books from this instance's alignment queue, aligns them
with its own CPUs, and sends each map back. This instance stores the map through the
same regression check as a local alignment, so a worse map never replaces a better one.

The worker gets only what alignment needs: the EPUB and audio files of the book it
took, served by this instance. It never sees the database, reading positions,
readers, or any stored credentials, and it starts no web server, KoSync server or sync.

### On the main instance

Open **Settings → Server**. Under **Background jobs**, set **Alignment worker token** to a
random string of at least 32 characters. It applies on save. Leave it empty and the worker
API does not exist. It is a separate token from the admin API's and opens nothing else.

| Setting | Env Var | Default | Notes |
| --- | --- | --- | --- |
| Alignment worker token | `ALIGNMENT_WORKER_TOKEN` | empty | Turns on the worker API (`/api/v1/worker/*`, primary port only). At least 32 characters. Stored encrypted. |
| Also align here while workers are on | `ALIGNMENT_LOCAL_WORKER` | `true` | Off leaves the books workers can take to the workers, so this machine's CPU stays free. Books workers are never given (see below) are still aligned here. No effect without a token. |

Like every setting, both can be seeded from the compose file on first boot; after that the
Settings page wins.

### On the worker machine

Run the same image in worker mode. The worker needs no settings page and no database of its own.

```yaml
services:
  bookbridge-worker:
    image: ghcr.io/cporcellijr/bookbridge:latest
    restart: unless-stopped
    environment:
      - BOOKBRIDGE_MODE=worker
      - WORKER_MAIN_URL=http://your-server:8080   # the dashboard port, not KOSYNC_PORT
      - WORKER_TOKEN=a-long-random-string-only-your-workers-know
      - WORKER_NAME=desktop                       # shown on the Job Queue page
      # - ALIGN_THREADS=14                        # default: the CPUs the container may use, at most 8
    volumes:
      - ./worker-data:/data                       # model cache and scratch space
```

| Variable | Default | What it does |
| --- | --- | --- |
| `BOOKBRIDGE_MODE` | empty | `worker` starts the worker instead of BookBridge. |
| `WORKER_MAIN_URL` | required | The main instance's dashboard address. |
| `WORKER_TOKEN` | required | The main instance's **Alignment worker token**. |
| `WORKER_NAME` | hostname | Letters, digits, `.`, `_`, `-`. The Job Queue shows "Aligning on worker *name*". |
| `WORKER_LEASE_SECONDS` | `300` | How long the main instance waits for a silent worker (60–3600). The worker reports every third of it. |
| `WORKER_POLL_SECONDS` | `30` | How often an idle worker asks for a book. |

### How books move

- **One queue.** Workers and this instance take books in Job Queue order, so moving a
  book up the queue applies to workers too. Two claimants never get the same book.
- **Leases.** A worker that stops reporting (crashed, switched off) loses the book
  after `WORKER_LEASE_SECONDS`. It goes back to its place in the queue, and that counts
  as an attempt, so a book that keeps killing workers ends as failed after
  `JOB_MAX_RETRIES` instead of cycling forever. Restarting this instance does not
  interrupt a worker's book.
- **Cancelling.** Deleting or re-matching a book while a worker has it tells the worker
  to stop at its next report.
- **Settings.** How a book is aligned follows this instance: forced alignment on or
  off, read-along timings, segmented maps and the content-match check are sent with
  each book. The engine is the worker's own: `CTC_MODEL`, `CTC_DEVICE`, `ALIGN_THREADS`,
  and the Whisper or transcription provider settings in its environment.
  The Ollama switches (on or off, and its alignment checks) are sent too, but which LLM
  answers is also the worker's: give it its own `OLLAMA_URL` and models, or it skips
  those checks when it cannot reach one.
- **Models.** A worker downloads the QuartzNet model (77 MB) and, for books that fall
  back to transcription, its `WHISPER_MODEL` (default `base`) into `/data/models` on
  first use, so give it internet access or copy them into that volume beforehand (then
  set `HF_HUB_OFFLINE=1`). A worker that cannot load a model fails that book, and it
  is retried like any other failure.
- **Local only.** Workers are offered books that need full alignment. Audio-only and
  ebook-only books, books aligned from Storyteller transcripts, and ebook input
  recovery stay on this instance.

## GPU Support (Optional)

For faster local transcription, you can give the container access to an NVIDIA GPU.

### 1. Use the CUDA image

The default image does not ship the NVIDIA CUDA libraries to keep it small. Switch to the `-cuda` tag, which bundles them:

```yaml
image: ghcr.io/cporcellijr/bookbridge:latest-cuda
```

Every release tag has a CUDA twin (`v1.2.3-cuda`, `dev-cuda`, and so on). Note that these are `amd64` only.

### 2. Install NVIDIA Container Toolkit

Follow the official guide for the [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html).

### 3. Update Docker Compose

```yaml
services:
  bookbridge:
    # ... other config ...
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
```

### 4. Configure the bridge

In **Settings**, set **Transcription Provider** to `local`. **Whisper Device** defaults to `auto`, which uses the GPU once the three steps above are done, so there is nothing else to set. Compute type follows the device (`float16` on GPU, `int8` on CPU).

Consider raising **Whisper Model** to `small` or `medium` if your GPU can handle it.

### Forced alignment for non-English books (MMS)

Forced alignment's default model, QuartzNet, needs no build and already runs on the
CPU in every published image — see [Transcription Settings](#transcription-settings)
above. For a book that is not in English, switch **Alignment model** to `mms_fa` (Meta MMS,
~1000 languages) instead. MMS is not included in the published images; build your own
with its torch and torchaudio dependencies, then select `mms_fa` under **Advanced —
forced alignment model** in Settings and use **Remap alignment** on the book:

```bash
docker compose build --build-arg INSTALL_CTC=true
docker compose up -d
```

Use an NVIDIA GPU for full-length audiobooks with MMS. CPU mode is available for short
books but is very slow. Leaving **Alignment model** on `quartznet` keeps the default
CPU-only pipeline unchanged.
