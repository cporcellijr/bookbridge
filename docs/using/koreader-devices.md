---
description: "KOReader devices with the Bridge Sync plugin: the plugin menu, highlights and notes, reading status, History, collections and book delivery."
---

# KOReader devices

Plain KOReader syncs your reading position with BookBridge. The free **Bridge Sync** plugin adds the rest: highlights and notes, reading status and History across your devices, collections, delivering books to the device, and following an audiobook while it plays. To set up the sync server first, see [KOReader](../apps/koreader.md).

## Connect a device

**Account → Connect a KOReader device**

![Connect a KOReader device, on the Account page](../assets/guide/use-koreader-device.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **The address KOReader syncs to.** It is filled in from your browser's address; change the host to one your devices can reach, and **Copy** it into KOReader under **Tools → Progress sync → Custom sync server**.
2. **Download plugin (.zip)**, unzip it into `koreader/plugins/` on each device, and restart KOReader.
</div>

Use the current plugin on every device. After upgrading from an older plugin, close the books you were reading and run **Bridge Sync → Settings → Reading stats & status → Sync stats now** once; your positions and highlights are kept.

## The Bridge Sync menu

In KOReader, **Tools → Bridge Sync** holds:

- **Sync now** syncs every part that is switched on (books, waiting reading sessions, stats and status, highlights) and ends with one message saying how each part went. It is also a gesture action.
- **This book** (while a book is open) shows where this device is next to each reading app BookBridge syncs the book with, with buttons to send this position or get BookBridge's through KOReader's Progress Sync. With **Story so far** on in BookBridge, it also has **Story so far** and **Characters** buttons.
- **Sync status** says whether everything is synced, what is waiting to send and when each part last ran.
- **Settings**, grouped into Connection, Library, Reading stats & status, Highlights, Advanced and About & updates. Long-press an item to see what it does.

**Settings → Library → Get books from BookBridge** turns off every book download, including from Sync now, for readers who get their books through another plugin or USB; sessions, stats and highlights keep syncing. **About & updates → Tell me about updates on wake** checks when the device wakes or Wi-Fi connects, at most once an hour, and offers each new plugin version once.

## Follow an audiobook

Play the audiobook in BookOrbit or Audiobookshelf, open the matching EPUB in KOReader and choose **Tools → Bridge Sync → Follow audiobook → Start following**. As soon as BookBridge notices that the audiobook is playing, KOReader goes to the sentence being narrated, marks it and turns the pages. Until then it stays on your page; **Go to the narration** opens the place the audiobook was left at. You can also do all of this with gestures: in KOReader's gesture settings, under **General**, **Bridge Sync: Follow audiobook** starts and stops following, and the options of the menu have their own actions.

- **Turn a page yourself** to look around: the pages stop turning until you are back at the narration, or choose **Go to the narration**. After five pages of your own, following ends.
- **Your reading position is safe.** Pages turned by following are not sent as progress and don't count in your statistics. If you close the book while following, it opens next time where you were before. To carry on reading from the narrated page, pause the audiobook or stop following, and turn a page: from there it is your own reading again.
- **When nothing moves,** the first line of the menu says why: waiting for the player to report, paused, no connection, a part of the audiobook without matching text, or both the mark and the page turns switched off. A short message says so too, about 10 seconds after it stopped (up to a minute when the connection is lost); the one about missing text comes once each time you start following.
- **Audiobook time here** is in the dictionary window and the selection menu while following. It shows when that sentence is narrated, by chapter (Audiobookshelf only) and from the start of the book, so you can move the player there yourself. At another speed than 1× a second time in brackets is for players that divide the time by the speed; BookOrbit doesn't. Nothing is moved from the device.
- **Sentence mark** (Off, Underline or Shading), **Turn pages automatically** and **Timing** are in the same menu. A colour screen may flash at every sentence when it is shaded.

BookBridge must have matched the book's text to the audiobook, and the EPUB on the device must be the copy it was matched to. Parts where the match is too loose are not marked, and the page waits there; **Go to the narration** then opens the next sentence that does match, if the audiobook plays on. If a book can't be followed, the device says why.

Players don't tell anyone that you pressed play or changed the speed, so BookBridge works it out from the positions they report. The first lock takes two reports, and later changes show with the next one or two:

| Player | Reports about every | Pause noticed |
| :--- | :--- | :--- |
| BookOrbit in the browser | 5 seconds | Usually at once, at most 10 seconds |
| Apogee with BookOrbit | 7 seconds | Usually at once, at most about 12 seconds |
| Audiobookshelf in the browser | 10–20 seconds | Within about 15 seconds |
| Audiobookshelf's phone apps | 15 seconds | Usually at once, at most 25 seconds |
| Absorb with Audiobookshelf | 20 seconds on Wi-Fi, 60 on mobile data | Usually at once, at most about 40 seconds on Wi-Fi |
| BookOrbit's phone app | 35 seconds to 2 minutes | Up to a few minutes |

The device stays awake and on Wi-Fi while it follows, which uses more battery than reading. Needs Bridge Sync 0.9.41.

## Switching between devices and apps

When KOReader opens a book, BookBridge first syncs that book (for up to a second), so a place you reached in another app shows up straight away; if that takes longer, KOReader gets the last known position and the sync finishes in the background. This follows **Instant sync** in Settings. When you close a book, Bridge Sync asks BookBridge to sync it at once; a book closed without Wi-Fi is sent when the device next connects.

A star rating you give on KOReader's end-of-book page is sent with the book's reading status and set as your rating on the BookOrbit book it is linked to.

## Choose what your devices share

**Account → My Integrations → Reading preferences**

![Reading preferences, in My Integrations](../assets/guide/use-reading-prefs.webp){ .bb-shot loading=lazy }

Each line starts on **Server default**, which follows what the admin set in Settings. Pick **On** or **Off** to decide for yourself.

| Preference | What it does |
| :--- | :--- |
| **Copy my highlights and notes between my KOReader devices** | Highlights, notes, edits and deletions reach your other devices and supported web readers. |
| **Show a book as reading or finished on all my KOReader devices** | A book you start on one device shows as in progress on the others, even one that was delivered but never opened there. A book BookBridge sees finished in any app shows as finished. A status you set on a device yourself is kept. |
| **Show books I read on one KOReader device in the History of my others** | Adds books you read elsewhere to each device's History, so shelves built from History fill in. Only books already on that device, read in the last 30 days, at most 25 per sync. |
| **Don't let an out-of-date device move my place backwards** | A device that is behind your current place cannot pull you back to it. |
| **When I finish a book in one app, mark it finished in all of them** | Finishing anywhere marks the book finished in every app it syncs with. |

The last two lines are about Audiobookshelf and Storyteller listening time.

## Highlights and notes

With the plugin installed and the highlights preference on, highlights and notes you make in KOReader sync on their own. In the plugin menu, **Settings → Highlights → Sync highlights now** exchanges them now, and **Sweep all highlights** sends highlights that were on the device before you installed the plugin.

Web readers join in when the reader has them set up in **My Integrations**: Grimmory (turn on **Highlight Sync**), BookOrbit (your BookOrbit KOReader sync login), BookFusion (**Highlight Sync**), Kavita (**Highlight sync**), and Readest or Hardcover.

### Page bookmarks and audiobook bookmarks

Under **Audiobook bookmarks** in **My Integrations**:

- **Sync my KOReader page bookmarks (dog-ears) between my devices** shows a dog-ear you add or remove on your other devices. It needs Bridge Sync 0.9.28 on each device.
- **Turn my ebook highlights into audiobook bookmarks** adds a bookmark at the matching moment of the audiobook in BookOrbit, Audiobookshelf or Grimmory. With dog-ear sync on, a dog-ear becomes a bookmark at the top of its page.
- **Copy audiobook bookmarks into my ebooks as highlights** (under Audiobookshelf, BookOrbit or Grimmory) highlights the sentence at each bookmark you make while listening, with its title, time and note. A sentence you already highlighted keeps your own highlight.

Both directions need the book's alignment map, and a copy is never copied back.

### Reading and keeping your highlights

- **On the book page.** In the New interface, open a book from the Library: its **Highlights** section lists your highlights and notes in reading order, grouped by chapter, with **Download as Markdown** for a copy of them. Highlights from every copy of the book's file are included.
- **As Markdown files.** Turn on **Highlights export** in **My Integrations** and BookBridge keeps one Markdown file per book in your private `user-<id>` folder, updated on the highlight sync schedule. The server's highlights export folder (an admin sets it under **Settings → Reading & Sync → Highlights & notes**) contains a separate folder for each reader. You can add an optional subfolder inside your own folder under **Highlights export**. BookBridge only rewrites the part of each file between its markers, preserving text outside them exactly. Books read on KOReader but not in your BookBridge library are exported too, named after their file.

??? info "Exporting into Obsidian"
    Mount your vault, or a folder in it, into the BookBridge container, for example
    `- /path/to/vault/Highlights:/highlights`, and set the highlights export folder to `/highlights`. Each
    reader's files then appear in a subfolder of it. Each filename includes a stable book suffix, so
    renaming a book in BookBridge keeps its existing Markdown file and any notes you added to it.

## Collections and delivery

- **Settings → Library → Sync library now** in the plugin downloads your matched books to the device. They arrive identical to the library copy, so they link to BookBridge by themselves.
- **KOReader Collections** (My Integrations) turns your Grimmory shelves, Hardcover lists or Calibre custom columns into KOReader collections. Books Calibre sent over Wi-Fi and books you copied yourself that KOReader has opened join their collections too, with **Get books from BookBridge** on or off, once **Stats & status** runs (Bridge Sync 0.9.31). A collection you delete or change on the device is put back at the next sync. See [KOReader collections](../apps/koreader.md#koreader-collections-optional).
- **Only download books on these Grimmory shelves** (My Integrations) limits which books **Sync library now** puts on the device. Leave it blank for all of them.

??? info "When two devices disagree about your position"
    Normally the position furthest along wins. **When two KOReader devices disagree** (**Settings → Services →
    KOReader / KoSync → Advanced — cross-device progress**) can let the device you are actually reading on win
    instead, once it has shown several forward page turns in a row. It starts on **Watch and log only**, which
    logs what it would do without changing anything, so you can check it against your own devices before
    switching it on.

??? info "A book on the device says hash not found"
    The file on the device is not identical to the library copy, for example after a Kindle transfer or a
    download that changed the file's details. Deliver it with **Sync library now** instead, or link it by hand under
    **Reader Documents** on Discover's **Search** tab.
