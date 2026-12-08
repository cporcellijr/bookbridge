# Release Notes - 7.16.0

**Audiobook bookmarks and ebook highlights now cross over: a bookmark you make while listening
becomes a highlight, and a highlight becomes a bookmark in BookOrbit, Audiobookshelf or Grimmory.**
Kavita highlights sync both ways, KOReader dog-ears sync between devices, Calibre columns
become KOReader collections, and the book page shows your highlights with a Markdown download.

BookOrbit reading now reaches your other apps in about 10 seconds, the database is much
smaller, Story so far works with any AI provider and can be turned on book by book, and
Goodreads, Hardcover and Stats get a round of fixes. Update Bridge Sync to 0.9.28 on every
device.

## What's New

- **Audiobook bookmarks ↔ ebook highlights.** Under **Audiobook bookmarks** in Account
  Integrations, **Turn my ebook highlights into audiobook bookmarks** adds a bookmark at the
  matching moment in BookOrbit, Audiobookshelf or Grimmory. Under each of those apps, **Copy
  audiobook bookmarks into my ebooks as highlights** highlights the sentence at each bookmark,
  with its title, time and note. Copies are never copied back, and your own highlights and
  bookmarks are left alone. Both need the book's alignment map.

- **KOReader dog-ears between devices.** Turn on **Sync my KOReader page bookmarks (dog-ears)
  between my devices** and a dog-ear you add or remove shows up on your other devices; with
  highlights-to-bookmarks on, it also becomes an audiobook bookmark at the top of the page.

- **Kavita highlights sync both ways.** Turn on **Highlight sync** under Kavita. Highlights and
  notes from Kavita's reader reach KOReader and your other apps, and theirs show up in Kavita.
  KOReader also finds Kavita ebooks by their exact file, even under a different filename.

- **Calibre columns as KOReader collections.** Set **Collection source** to **Calibre Columns**
  and list the custom columns to use; each value becomes a collection on your devices.
  Requested in #652.

- **Highlights on the book page.** In the New interface, a book's page lists your highlights
  and notes by chapter, with **Download as Markdown**. **Highlights export** also keeps a
  Markdown file per book in your own folder. Contributed by
  [@jeffhammett](https://github.com/jeffhammett) in #640.

- **Story so far, book by book.** Each book page has a **Story so far** switch, and **Turn
  Story so far on for every book** chooses whether books start on or off, so only the books you
  pick are sent to the AI. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #647.

- **Stats tells reading from listening.** On the Combined tab, bars stack reading (blue) and
  listening (purple), the heatmap shades each day by how much was listening, and Time of day
  counts listening too. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #644.

- **BookOrbit in about 10 seconds.** With **Instant Sync** on, BookBridge checks BookOrbit's
  list of your recently read books every 10 seconds and syncs only the books that changed.

## Changed

- **A much smaller database.** Read-along timing maps are stored compressed, and maps left
  behind by deleted books are removed (1 GB to under 200 MB on one library).
- **Cached ebooks aren't downloaded again** when BookOrbit says nothing changed.
- **Story so far uses the AI provider you picked** (Ollama, OpenAI or OpenAI-compatible) and
  sits under the main AI **Enable** switch.
- **BookOrbit search in Discover and Forge is more forgiving:** words in any order, part of a
  word, a small typo or an ISBN.

## Fixed

- **Trackers:** Hardcover keeps the edition you picked there (contributed by
  [@tejassharma96](https://github.com/tejassharma96) in #651); Goodreads no longer gets stuck
  on a bare or audio-CD edition (#645), waits out bot checks instead of reporting "no match",
  and explains a cookie copied with a trailing "…"; StoryGraph skips placeholder page counts.
- **Highlights:** a note edited on your e-reader is no longer undone by BookFusion or
  Grimmory; their highlights keep their style and stay apart; Grimmory highlights that start on
  an image sync, and a spot Grimmory already holds is reported once instead of every sync;
  BookOrbit web highlights arrive after BookOrbit rewrites a book's file.
- **Finding books:** KOReader matches BookOrbit ebooks by their exact file; books stored with
  their Calibre folder follow a Calibre rename; Calibre libraries with `#` in the folder name
  work; BookOrbit audiobooks are read from the shared folder even under a different path;
  Discover Search finds Audiobookshelf audiobooks by author and series (#638).
- **Read-alongs** build for books with a list, table or heading inside a paragraph, and line
  up when the last audio file ends in music or credits (contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #649).
- **Storyteller** no longer adds a day-long listening session to Audiobookshelf. Contributed
  by [@chemicalsno](https://github.com/chemicalsno) in #648.
- **Signing in to Calibre-Web** on the same host no longer signs you out of BookBridge.
  Contributed by [@jeffhammett](https://github.com/jeffhammett) in #646.
- **AI:** OpenAI's reasoning models work (#639), and choosing OpenAI-compatible actually uses
  that server.
- **Stats charts** read properly on the day theme, bars have height again, and Last 12 months
  shows the whole year. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #641,
  #642 and #643.
- **Also:** library-wide passes stop searching the whole library for every book; startup
  reports a failed connection as failed; Book Requests shelves newly paired BookOrbit ebooks.

## Upgrading

Back up your `/data` directory, then pull the new image and restart:

```bash
docker compose pull && docker compose up -d
```

- **4 database migrations** apply automatically on start (Kavita highlight sync, Story so far
  per book, compressed alignment maps and audiobook bookmark links).
- **The first start can take a few extra minutes on a large library** while existing alignment
  maps are compressed and the database is compacted. Let it finish.
- **Update Bridge Sync to 0.9.28 on every device** for dog-ear sync and to keep audiobook
  bookmark copies apart from your own highlights on KOReader.
- **Going back to 7.15.0 means restoring that backup.** 7.15.0 won't start on the upgraded
  database, and it can't read the compressed alignment maps.

## Operational Notes

- **Story so far now follows the main AI switch.** If you turned on Story so far without
  turning on **Settings → AI → Enable**, turn it on to keep your recaps.
- **All the new highlight and bookmark features are off until each reader turns them on** in
  Account Integrations.
- **Calibre Columns needs the Calibre library reachable** (`CALIBRE_LIBRARY_PATH`, or the
  library folder as an ebook folder).
- **You no longer need BookOrbit on its own poll timer** for quick hand-offs while Instant Sync
  is on.

Thanks to [@chemicalsno](https://github.com/chemicalsno),
[@jeffhammett](https://github.com/jeffhammett),
[@tejassharma96](https://github.com/tejassharma96), and everyone who reported issues for this
release.
