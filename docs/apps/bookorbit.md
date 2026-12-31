---
hide:
  - toc
description: "Connect BookOrbit to BookBridge: the server address in Settings, and each reader's login or API key in My Integrations."
---

# BookOrbit

BookOrbit can hold both the audiobook and the ebook. BookBridge syncs your listening and reading position, records reading sessions, and can relay highlights from BookOrbit's web reader.

## 1. Turn it on (admin)

**Settings → Services → BookOrbit**

![Settings, BookOrbit card](../assets/guide/app-bookorbit-settings.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable.**
2. **Server URL:** the address the BookBridge server reaches BookOrbit at.
3. **Save Settings**, then add and save your login in step 2. **Test** checks the connection once that login is saved.
</div>

**Use BookOrbit as an audiobook source** is on by default. Turn it off if Audiobookshelf handles your audiobooks and you use BookOrbit for ebooks. This disables BookOrbit audio discovery, new audio matches, listening watch, audio bookmark sync and audio progress sync, including the audio side of existing matches. BookOrbit ebook sync still works.

## 2. Add your login (each reader)

**Account → My Integrations → BookOrbit**

![My Integrations, BookOrbit](../assets/guide/app-bookorbit-account.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable** it for your account.
2. **Username** of your BookOrbit web account.
3. **Password** of that account.
4. **API key** instead of the password, on BookOrbit 3.8 and newer. It also works when BookOrbit only allows single sign-on. Create it in BookOrbit under **Settings → You → API keys** with **Read and write** access and the Download, Upload, Delete books and Manage libraries permissions. Your BookOrbit account needs the **Create API keys** permission.
</div>

Then **Save integrations**.

**Web-reader highlights and KOReader reading statistics** need your BookOrbit **KOReader sync username** and **password** further down: the separate KOReader sync login from BookOrbit's own settings, not your web account. Keep your BookOrbit **Username** filled in when using an API key. **KOReader sync owner**, or the sync username when owner is blank, must match that BookOrbit username. See [BookOrbit reading statistics](../bookorbit-session-deduplication.md).

## How soon a change syncs

With **Instant Sync** on, BookBridge looks at your recently read list in BookOrbit every 10 seconds. BookOrbit also announces some changes itself, and BookBridge then usually looks within 2 to 4 seconds:

- a position KOReader or a Kobo sends to BookOrbit;
- another whole percent of an audiobook, or the first time you play it;
- a book started, finished or given another reading status.

BookOrbit usually stays silent for web-reader page turns and short audio jumps within the same rounded percent. The regular check still runs about every 10 seconds, even when a proxy blocks WebSockets.

**Wait for Position to Settle** still applies. When enabled, BookBridge waits for about 90 seconds without movement before syncing a change detected by the recently read check. Repeated announcements of the same position do not restart that wait.

Some players save your place every few seconds while an audiobook plays. BookBridge adds up these small steps instead of syncing each one, and brings your other apps along each time you have listened far enough: 60 seconds of audio by default, less in books shorter than about 3 hours 20 minutes. About 10 to 20 seconds after you pause, or when you open the book in KOReader, your other apps get your exact place. Going back past the last synced place or jumping ahead is checked right away. If you turn a page in one app after listening, the audiobook's last seconds go only to your other apps, and that page stays until the audiobook plays on. The limit is **Smallest audio move that counts** in [Sync tuning](../configuration.md#sync-tuning).

All of this is about syncing your saved position. [Follow audiobook](../using/koreader-devices.md#follow-an-audiobook) on KOReader is separate: while it runs it looks at your player about once a second, whether **Instant Sync** is on or off, and what it shows is never saved as progress.

## Resetting a book

Under **My Integrations → BookOrbit → Advanced**, each reader can choose **Clear progress (default)** or **Clear state**. Clear progress sends zero progress for the ebook and returns audio to the start, without requesting deletion of BookOrbit reading history. Clear state also invokes BookOrbit's native reset, returning the entry to unread and clearing its positions, reading sessions, page statistics and reading history. BookOrbit determines the effects of ordinary position updates. The confirmation explains the saved choice; if it changes, review the confirmation again. Successful position resets are retained if a full reset fails.

??? info "Other options"
    - **Copy audiobook bookmarks into my ebooks as highlights** (My Integrations): bookmarks you make while
      listening in BookOrbit become highlights on the matching sentence. See
      [Page bookmarks and audiobook bookmarks](../using/koreader-devices.md#page-bookmarks-and-audiobook-bookmarks).
    - **Library IDs for finding new books (comma-separated; blank uses all libraries)** (My Integrations) limits
      which BookOrbit libraries BookBridge searches and watches for new books. **Find IDs** lists the libraries you
      can access; each one you pick is added to the field. Leave it blank to use every library you can access.
      Continue Reading, Continue Listening and Up Next respect it. Mappings you already have and books you
      explicitly request stay available.
    - **Collection name** (My Integrations): matched books are moved to this BookOrbit collection.
    - **Follow audiobook requests I make in BookOrbit and pair them with my ebook** (My Integrations).
    - **Pair requested audiobooks with my Audiobookshelf copy of the same files** (My Integrations): when you listen
      in Audiobookshelf and it scans the folder BookOrbit imports into. See
      [Configuration](../configuration.md#shelfmark).
    - **Auto-match books you start reading in BookOrbit** (Settings): once you pass 1% of an unmatched ebook,
      BookBridge looks for its audiobook and suggests the match.
    - **Auto-link audiobooks I start listening to** (My Integrations → Audiobook discovery) finds books you start
      listening to. See [automatic audiobook linking](../user-guide.md#audiobooks-you-start-listening-to).
    - **When BookOrbit syncs read-along books itself** (Settings): only matters when one BookOrbit entry holds both
      the audio and the text. **Let BookOrbit handle it** is the default.
    - **Read-Along Audio Bitrate** (Settings): the audio quality of
      [read-along EPUBs](../user-guide.md#read-along-epubs-for-bookorbit).
    - A watched **"Up Next" shelf** that matches whatever you put on it is under
      **Settings → Library & Matching**.
