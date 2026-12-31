---
hide:
  - toc
description: "Connect KOReader to BookBridge's built-in sync server, choose a sync login, and set up KOReader collections."
---

# KOReader

BookBridge is a KOReader sync server, so devices sync straight to it with no other server. Position sync works with plain KOReader. The free Bridge Sync plugin adds highlights, notes, reading status, History and book delivery, and can [follow an audiobook](../using/koreader-devices.md#follow-an-audiobook) while it plays.

## 1. Turn it on (admin)

**Settings → Services → KOReader / KoSync**

![Settings, KOReader / KoSync card](../assets/guide/app-koreader-settings.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable**, then **Save Settings**.
</div>

Leave **How devices recognise a book** on Content. It must match the same setting in KOReader.

## 2. Choose your sync login (each reader)

**Account → My Integrations → KOReader / KoSync**

![My Integrations, KOReader / KoSync](../assets/guide/app-koreader-account.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable** it for your account.
2. **Sync username:** any name you like. It is your login for BookBridge's sync server, not an account anywhere else.
3. **Sync password**, then **Save integrations**.
</div>

Leave **Authentication** on KoSync headers. HTTP Basic is only for relaying through Calibre-Web Automated.

## 3. Connect the device

Open **Account → Connect a KOReader device** and follow [Connect a KOReader device](../getting-started.md#6-connect-a-koreader-device-optional). In KOReader, use **Login** with the username and password from step 2. **Register** only works for a login already saved in My Integrations.

## KOReader collections (optional)

**Account → My Integrations → KOReader Collections**

![My Integrations, KOReader Collections](../assets/guide/app-koreader-collections-account.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Collection source:** turn your Grimmory shelves, your Hardcover lists or your Calibre custom columns into KOReader collections. Needs the Bridge Sync plugin. For **Calibre Columns**, list the columns to use (for example `#readinglist, #vls`); each value becomes a collection and books with no value go to `Unsorted`.
</div>

Collections also reach books that Bridge Sync did not deliver: books Calibre sends over Wi-Fi, and books you copied yourself that KOReader has opened. They join their Calibre, Grimmory or Hardcover collections with **Get books from BookBridge** on or off. Nothing is downloaded or moved. Collections update with **Stats & status**, so this needs Bridge Sync 0.9.31. Bridge Sync's collections mirror the source: a collection you delete or change on the device is put back at the next sync, and a book you add by hand to one of them is removed again. Collections you made yourself, or renamed, are left alone.

??? info "Other options"
    - **Send KOReader the exact word, not the paragraph start** (Settings → Services → KOReader / KoSync) makes a
      position BookBridge sends to KOReader point at the word inside the paragraph instead of the paragraph's
      start, which in a long paragraph can be a page or more earlier. BookBridge only sends the word when it can
      check that it lands in the same paragraph; otherwise it sends the paragraph start. Off by default.
    - **Compare text positions when percentages disagree** (Settings → Reading & Sync → Protecting your place) is for readers that count
      percentages differently, such as KOReader, Readest and BookBridge. A reader that moved forward can report a
      lower percentage and be ignored. With this on, BookBridge checks where the new position is in the text and
      accepts it when it isn't behind. Off by default, because it has to open the book, which can add a few
      seconds to the first sync.
    - **Reading preferences** (My Integrations) has your own switches for copying highlights between devices,
      showing a book as reading or finished everywhere, sharing History, and stopping an out-of-date device moving
      you backwards.
    - **Bridge Sync: only download books on these Grimmory shelves** limits which books the plugin puts on the device.
    - **Take each reader's sync login from Grimmory** (Settings) copies each reader's KOReader login from their
      Grimmory account.
    - **Sync KOReader by percentage instead of exact position** (Settings) skips the text matching.
    - **Advanced — behind a reverse proxy:** list your proxy under **Trusted proxy addresses**. Five wrong
      passwords lock a sign-in out for a minute, and this makes the lockout follow each device's own address
      instead of everyone sharing the proxy's.
    - **Advanced — cross-device progress:** **When two KOReader devices disagree** starts on watch-and-log only.
    - **Advanced — external KoSync server:** leave **Target KOSync URL** empty to use the built-in server.
