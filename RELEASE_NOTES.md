# Release Notes - 7.15.0

**Switching between KOReader and your other reading apps is faster, Bridge Sync gets a
grouped menu with a Sync now button and a This book sheet, and the book page can show a
"story so far" and character list from your local AI model.** Fable joins the trackers,
an audiobook can live in two audio apps at once, and book requests can be searched for in
your library.

This release also keeps a KOReader device's re-sent position from undoing a newer one,
fixes several StoryGraph problems, and makes audiobook progress move KOReader forward in
heavily formatted books. Update Bridge Sync to 0.9.26 on every device.

## What's New

- **Faster KOReader hand-off.** When KOReader opens a book, BookBridge first syncs it (for
  up to a second), so a place you reached in BookOrbit's reader or player shows up straight
  away. When you close a book, Bridge Sync asks BookBridge to sync it at once; a book closed
  without Wi-Fi is sent when the device next connects.

- **Bridge Sync menu.** Tools → Bridge Sync now holds **Sync now**, **Sync status** and
  **Settings** (grouped into Connection, Library, Reading stats & status, Highlights,
  Advanced and About & updates). **This book** shows where the device is next to each
  reading app, **Get books from BookBridge** switches book downloads off for readers who use
  another plugin, and **Tell me about updates on wake** offers each new version once.

- **Story so far and characters.** Turn on Settings → AI → Story so far and the book page
  shows a "previously on" recap and a character list written by your local Ollama model,
  only up to your own furthest position. Bridge Sync shows the same on the device.

- **KOReader star ratings reach BookOrbit.** Rate a book on KOReader's end-of-book page and
  BookBridge sets it as your rating on the linked BookOrbit book.

- **Fable as a tracker.** Progress and finished books go to your Fable lists, like
  Hardcover, StoryGraph and Goodreads. Contributed by
  [@jeffhammett](https://github.com/jeffhammett).

- **A second audiobook copy.** If the same audiobook is in more than one of
  Audiobookshelf, BookOrbit and Grimmory, link the other copy and BookBridge keeps your
  position in both. Contributed by [@monkeCode](https://github.com/monkeCode).

- **Book requests:** **Search library** finds a requested copy under any title, BookOrbit
  arrivals pair within seconds by the book ID BookOrbit names, requests can go to a chosen
  BookOrbit library, and requested audiobooks can pair with your Audiobookshelf copy.

- **New interface Library:** accent colour, more shelf finishes, a blurred Library
  background, shelf props with your own trinkets, and a cover finish for face-out books.

- **Smaller additions:** Discover remembers its sort and series grouping, and a read-along
  made from your exact audiobook file needs no alignment (contributed by
  [@monkeCode](https://github.com/monkeCode)).

## Fixed

- **KOReader positions:** a re-sent position no longer undoes a newer one (#619, #630), a
  newer update survives a sync cycle's older write (#618), positions near the start sync
  (#614), an update that lands mid-sync no longer causes a phantom jump (#613), and a newly
  matched book reaches Bridge Sync right away (#615). Contributed by
  [@jucor](https://github.com/jucor).
- **Audiobook progress moves KOReader forward again** in books with lots of inline
  formatting (#634), and opening an unstarted book whose audiobook narrates parts out of
  order no longer jumps it to the middle (the known issue from 7.14.0).
- **StoryGraph:** linking keeps your existing shelf (#629), updates no longer fail as
  "session expired" (#620), cookies are accepted decoded or encoded (#622), and the link
  dialog shows the linked book. Contributed by [@jeffhammett](https://github.com/jeffhammett).
- **Trackers:** a sequel no longer links to the first book on Hardcover, StoryGraph or
  Goodreads.
- **Matching:** an ebook is never taken from another audiobook (#624), Match All keeps an
  aligned book's alignment (#625), existing read-along EPUBs are recognised (#626), and
  covers fall back the same way everywhere (#627). Contributed by
  [@monkeCode](https://github.com/monkeCode).
- **BookFusion** books can be added without an audiobook (#633).
- **Whisper** transcribes in the ebook's language when the setting is blank (#617).
- **Read-alongs** build with BookOrbit audio BookBridge can't read directly, and with
  ebooks that already carry sentence markup.
- **Bridge Sync:** closing a book sends stats even when book downloads are off, and the
  server address is accepted as you type it.
- **Also:** Save integrations stays in view and shows unsaved changes (#632); a requested
  book pairs with your CWA copy; Discover shows each reader only their own matches; Group
  series works on every shelf style; on/off settings accept `1`, `yes`, `on`, `0`, `no` and
  `off`; fewer repeated warnings; more of Classic is in Russian (contributed by
  [@chuzhba1-art](https://github.com/chuzhba1-art)); CTC builds install a patched PyTorch
  (contributed by [@splitsec2](https://github.com/splitsec2)).

## Upgrading

Back up your `/data` directory, then pull the new image and restart:

```bash
docker compose pull && docker compose up -d
```

- **9 database migrations** apply automatically on start (second audiobook links, Bridge
  Sync device reports, Fable details, KOReader star ratings, the story recap cache and when
  a request was delivered).
- **Update Bridge Sync to 0.9.26 on every device** to get the new menu, the close-book
  sync, star ratings and Story so far on the device.
- If you build the image yourself with `INSTALL_CTC=true`, rebuild it to get the patched
  PyTorch. The standard image doesn't include PyTorch.

## Operational Notes

- **Story so far is off by default.** It needs a local Ollama server (Settings → AI) but
  works independently of the other AI features. The first recap of a book you're deep into
  can take a few minutes.
- **The open-book sync follows **Instant sync**.** With `INSTANT_SYNC_ENABLED` off, KOReader
  gets the stored position as before.
- **Fable has no public API.** It signs in with your Fable email and password, like
  Fable's own apps.

Thanks to [@chuzhba1-art](https://github.com/chuzhba1-art),
[@jeffhammett](https://github.com/jeffhammett), [@jucor](https://github.com/jucor),
[@monkeCode](https://github.com/monkeCode), [@splitsec2](https://github.com/splitsec2),
and everyone who reported issues for this release.
