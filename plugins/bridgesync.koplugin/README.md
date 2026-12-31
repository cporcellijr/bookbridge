# Bridge Sync KOReader Plugin

`bridgesync.koplugin` is an optional KOReader plugin that mirrors bridge-managed books into a local folder on your e-reader. It keeps a managed library in sync with the bridge server so your device always has the right books available.

This plugin is **not required** for normal bridge syncing — it is an optional companion for users who want the bridge to push books directly to their KOReader device.

## What It Does

- Downloads books from the bridge-managed manifest into a local folder
- Verifies files with MD5 hashes and reuses existing copies when they already match
- Renames local files when the bridge filename changes
- Optionally deletes local files the bridge no longer tracks
- Syncs automatically on device wake, WiFi reconnect or book close, or manually on demand; getting books can be switched off on its own
- Skips auto-sync while you are reading to avoid interruptions
- Tracks reading sessions (time, pages, progress) and uploads them to the bridge
- Follows an audiobook playing in BookOrbit or Audiobookshelf: marks the narrated sentence and turns the pages, without touching your reading position
- Serializes book, statistics, session, and highlight jobs so lifecycle syncs are queued instead of dropped
- Keeps network requests off the KOReader UI thread and retries persisted close-time highlight snapshots after reconnect/restart
- Uploads large statistics and highlight backlogs in byte-bounded, acknowledgment-gated batches without repeatedly rebuilding unchanged key sets
- Uses manifest file sizes to give large downloads enough time while enforcing byte ceilings, atomic `.part` files, and hash checks
- Verifies self-update archive size, SHA-256, plugin identity, and offered version before atomically replacing the installed plugin
- Relays a bounded unread tail of its diagnostic log after book/session syncs; the local log rotates at 512 KiB

## Install

BridgeSync is listed in KOReader plugin stores such as [Storefront](https://github.com/ultimatejimmy/storefront.koplugin): search for **BridgeSync** on the device and install it. It is published from each stable release to [cporcellijr/bridgesync.koplugin](https://github.com/cporcellijr/bridgesync.koplugin).

Prebuilt plugin ZIPs are attached to each [GitHub Release](../../releases) (built automatically by CI). To install by hand:

1. Download `bridgesync-<version>.zip` from the latest release.
2. Extract the ZIP.
3. Copy the `bridgesync.koplugin` folder into your KOReader `plugins/` directory.
4. Restart KOReader.

Common plugin locations by device:

| Device  | Path                            |
|---------|---------------------------------|
| Kobo    | `.adds/koreader/plugins/`       |
| Kindle  | `koreader/plugins/`             |
| Linux   | `~/.config/koreader/plugins/`   |
| Android | `/sdcard/koreader/plugins/`     |

To build the ZIP locally instead:

```bash
python scripts/package_koreader_plugins.py bridgesync.koplugin
```

Output is written to `dist/plugins/`.

## Configure

Everything is in KOReader under **Tools > Bridge Sync**. Long-press any item to see what it does.

| Menu item   | What it does |
|-------------|--------------|
| Sync now    | Syncs every part that is switched on, one after another: books (if **Get books from BookBridge** is on), waiting reading sessions, stats and status, then highlights. One message at the end says how each part went. Also available as the gesture action **Bridge Sync: Sync now**. |
| This book   | Only while a book is open. Where this device is next to each reading app BookBridge syncs the book with (and which one is ahead), with **Send this position** and **Get BookBridge's position** buttons that use KOReader's Progress Sync. Also the gesture action **Bridge Sync: This book**. Not in the file browser's book popup. When Story so far is on in BookBridge's settings, **Story so far** and **Characters** buttons show the recap and the people in it up to your furthest point in any app, as on the web book page, each on its own page (Story so far is also the gesture action **Bridge Sync: Story so far**); they are fetched only when you tap them. |
| Follow audiobook | Only while an EPUB is open. Marks the sentence the audiobook is at and turns the pages with it. Turn pages yourself to look around, **Go to the narration** to return. The first line says what following is doing, or why nothing moves. Also in here: the sentence mark (off, underline or shading), turn the pages or not, and the timing. Pages turned this way are not sent as progress and don't count in statistics. While following, the dictionary window and the selection menu have **Audiobook time here**: when that sentence is narrated. Also the gesture action **Bridge Sync: Follow audiobook** |
| Sync status | Whether everything is synced, what is waiting to send, and when each part (books, sessions, stats, highlights) last ran; with Sync now, Test connection and technical details |
| Settings    | The groups below |

Reading positions are not part of Bridge Sync: KOReader's own **Progress Sync** sends and fetches them.

### Settings

| Group | Setting | Default | Description |
|-------|---------|---------|-------------|
| — | Bridge Sync on | Off | Master switch. Off: no reading sessions are recorded, nothing is sent when the device wakes or a book closes, and highlights don't sync |
| Connection | Server / Username / Key | — | Your BookBridge address (the KOSync port) and KOSync login |
| Connection | Test connection | — | Signs in with those details and says whether it worked |
| Library | Get books from BookBridge | Asked at setup | Downloads the books BookBridge sends this device into the managed folder, renames/moves them when they change, and updates their collections. Turn it off if you get books another way (another plugin, USB): sessions, stats and highlights keep syncing. A new install asks once, right after the connection is filled in. An updated device starts with it off when its download triggers (wake, Wi-Fi, close, manual only) were all off, and on otherwise |
| Library | Download when the device wakes | Off | Checks for new or changed books after a wake, once the wake delay has passed |
| Library | Download when Wi-Fi connects | Off | Checks for new or changed books when Wi-Fi connects |
| Library | Download after closing a book | On | Checks for new or changed books a few seconds after you close a book |
| Library | Only when I tap Sync now | Off | Never checks for books on its own; Sync now still gets books |
| Library | Wait until no book is open | On | Holds automatic downloads while a book is open |
| Library | Delete books removed from BookBridge | Off | Deletes a managed book BookBridge no longer sends |
| Library | Max downloads per sync | Unlimited | The rest come with the next sync |
| Library | Managed folder | Auto | Where books are saved (KOReader folder picker); books outside it are never touched |
| Library | Sync library now | — | Gets books now, and nothing else |
| Reading stats & status | Track reading sessions | On | Records reading sessions (start/end time, pages, progress) locally |
| Reading stats & status | Send stats automatically | On | When the device wakes or Wi-Fi connects, after you close a book, and with Sync now: sends KOReader's statistics, swaps finished/reading status and reading history with your other devices, then syncs highlights. At most every 5 minutes |
| Reading stats & status | Waiting sessions | — | Sessions not sent yet; tap to send |
| Reading stats & status | Sync stats now | — | Sends stats and swaps status and history now |
| Highlights | Sync highlights & notes | On | Swaps highlights and notes with your other devices and BookOrbit's web reader; a book's highlights are sent when you close it |
| Highlights | Sync highlights now / Sweep all highlights | — | Sync now, or go through every book on the device in the background |
| Advanced | Wake sync delay | 30 s | Wait after a wake before syncing, so Wi-Fi can connect (minimum 5 s) |
| About & updates | Version / Check for update | — | Compares versions and offers to install a newer plugin; a background check runs daily (hourly at most with update notices on) |
| About & updates | Tell me about updates on wake | Off | When the device wakes or Wi-Fi connects, at most once an hour, checks for a newer plugin and offers to install it; each version is offered once |

Sessions are stored locally and sent when Wi-Fi is available. Sessions shorter than 30 seconds or with no page progress are discarded.

## Files

The plugin stores its data in the KOReader settings directory:

| File                    | Purpose                              |
|-------------------------|--------------------------------------|
| `bridge_sync.lua`       | Plugin settings (server URL, toggles)|
| `bridge_sync_state.lua` | Sync state (manifest items and pending lifecycle work; SQLite-backed on supported builds) |
| `bridge_sync.log`       | Rotating debug log; new lines are relayed to the authenticated bridge after book/session syncs |

## Notes

- This plugin is optional and is not required for normal bridge syncing (KOSync progress sync works without it).
- The plugin uses the same KOSync credentials as the bridge's KOSync integration.
- The managed folder defaults to `Books/BridgeManaged` on the device root (Kobo: `/mnt/onboard/Books/BridgeManaged`, Android: `/sdcard/Books/BridgeManaged`).
