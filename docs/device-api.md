# Device API for Reader Apps

Reader apps that pair an ebook with its audiobook can use four extra routes on the KOSync server: find a book, download its word map, follow the audiobook while it plays, and ask for a sync right away. The word map lets an app highlight each word as the narrator reads it, and jump from the audiobook to the same word in the ebook (and back) without waiting for the next sync.

The routes live beside KOReader's own device-sync routes, so they are served on the KOSync port in split-port mode and use the same sign-in: the `x-auth-user` and `x-auth-key` headers with the reader's KOSync username and password (or its MD5 hash, as KOReader sends it). A device only sees books its reader has matched. Any other book answers `404`, exactly like one that doesn't exist.

Every route is available with and without the `/koreader` prefix.

## Find a book

```
GET /device-sync/books/lookup?source=grimmory&id=110
GET /device-sync/books/lookup?source=bookorbit&id=42
```

Apps usually know their library's ids, not BookBridge's. Pass `source` (`grimmory` or `bookorbit`) and the id of either the ebook or the audiobook; an entry that holds both files matches on either. `?grimmory_id=110` is short for `?source=grimmory&id=110`. BookOrbit ids are looked up among the reader's own BookOrbit matches, since each reader can link a book to their own BookOrbit entries.

```json
{
  "books": [
    {
      "abs_id": "booklore:111",
      "title": "Technopoly",
      "sync_mode": "audiobook",
      "status": "active",
      "ebook_grimmory_id": "110",
      "audio_grimmory_id": "111",
      "ebook_bookorbit_id": null,
      "audio_bookorbit_id": null,
      "has_word_map": true
    }
  ]
}
```

## Download the word map

```
GET /device-sync/books/<abs_id>/word-map
```

| Response | Meaning |
| --- | --- |
| `200` | The map, below. Carries an `ETag`; send it back as `If-None-Match` to get `304` when nothing changed. |
| `202` | Matching hasn't finished. The body has `status: "not_ready"`, the book's `book_status`, and, when a job exists, its `progress` (0–1), `stage` and `last_error`. |
| `409` | The book has no ebook in BookBridge (`no_ebook`), it's an ebook-only book with no audiobook (`no_audio`), or its EPUB is missing, unreadable or its text couldn't be placed in it (`unsupported`). |

```json
{
  "format": 1,
  "abs_id": "booklore:111",
  "status": "ready",
  "map_version": "2026-11-02T16:05:11",
  "align_method": "lexical",
  "quality_score": 0.94,
  "duration": 31872.4,
  "epub": { "filename": "Technopoly.epub", "sha256": "3f1c…" },
  "chapters": [
    { "href": "OEBPS/ch04.xhtml", "spine_index": 4, "spine_step": 8 }
  ],
  "points": [
    [1843.52, 0, "/4/2/14/1:212"],
    [1843.91, 0, "/4/2/14/1:217"]
  ],
  "skipped": 3
}
```

Each point is `[seconds, chapter, path]`: a moment in the audiobook, an index into `chapters`, and the in-document part of an EPUB CFI. The full CFI is `epubcfi(/6/<spine_step>!<path>)`, which for the first point above is `epubcfi(/6/8!/4/2/14/1:212)`. Unlike the positions BookBridge writes to Grimmory, which point at the start of a paragraph, these point at the word itself. The character offset after `:` counts UTF-16 units, the same as a browser's DOM offsets, so it works directly in foliate-js, epub.js or Readium.

Points are in audio order, one per matched word. Seconds count from the start of the whole audiobook: an app that plays a multi-file audiobook (BookOrbit reports its position within the current track) adds the lengths of the earlier tracks. Between two points, the narrator is between those two words. `skipped` counts map points that had no place in the XHTML, such as a gap after a chapter's last word.

The CFIs are for the EPUB named in `epub`. If the app has a different copy of the book (compare `sha256` with the file it downloaded), the positions may not line up and the app should fall back to chapter-level positions.

The map is built the first time it's asked for after each match or re-match, then kept in memory, so that first request for a long book can take several seconds.

### KOReader positions

```
GET /device-sync/books/<abs_id>/word-map?locator=xpath
```

A reader built on crengine, such as KOReader, addresses text by XPath and can't resolve a CFI. With `locator=xpath` each point is `[seconds, chapter, xpath]`, for example `[45998.709, 17, "/body/DocFragment[25]/body/p[205]/text().122"]`, and a KOReader plugin can hand the XPath straight to the document. Words inside inline markup have their own position (`…/p[169]/em/text().0`); the positions BookBridge writes to KOSync stop at the paragraph for such text. `skipped` also counts the words of a chapter whose text doesn't line up with the EPUB's. The body carries `"locator": "xpath"`; everything else is the same as above, and `chapters` still names each chapter's file.

This map is built and kept separately from the CFI one and has its own `ETag`. It is large: about 6 MB for a book with 90,000 matched words. To follow the audiobook, [Follow the audiobook](#follow-the-audiobook) sends only the next few minutes. An unknown `locator` answers `400`.

## Follow the audiobook

```
GET /device-sync/books/<abs_id>/follow
GET /device-sync/books/<abs_id>/follow?version=1798675339269&hold=25
```

Says where the reader's own audio player (BookOrbit or Audiobookshelf) is and which sentences come next. Without `version` it answers at once. With the `version` of the last answer it waits up to `hold` seconds (at most 25) and answers early when playback starts, stops, jumps or changes speed.

```json
{
  "status": "playing",
  "version": 1798675339269,
  "source": "BookOrbit",
  "position": 3040.502,
  "rate": 1.0,
  "until": 3340.502,
  "sentences": [
    [3038.1, 3042.77, "/body/DocFragment[9]/body/section/p[12]/text().0", "/body/DocFragment[9]/body/section/p[12]/text().74", 61]
  ]
}
```

`status` is `playing`, `paused` or `waiting` (nothing heard yet, or not for a while). While it is `playing`, count on from `position` at `rate`. Each sentence is `[start, end, from, to, length]`: seconds in the whole audiobook, KOReader pointers in the matched EPUB, and the number of characters without spaces, to check that the app has the same copy. `sentences` reaches up to `until`; ask again before that.

| Response | Meaning |
| --- | --- |
| `200` | The answer above. |
| `409` | It can't be followed. `reason` is `not_matched_yet`, `coarse_alignment`, `no_ebook`, `different_ebook` or `no_player`. |
| `503` | Too many readers are following. Try again later. |

The position is an estimate for showing on screen. Don't send it back as reading progress.

### When a sentence is narrated

```
GET /device-sync/books/<abs_id>/follow/sentences?fragment=43
```

Every narrated sentence of one KOReader DocFragment (a spine item, counted from 1), for an app that tells its user where in the audiobook a sentence on the page is, so they can move the player there.

```json
{
  "sentences": [
    [91258.3, 91261.2, "/body/DocFragment[43]/body/p[31]/text().0", "/body/DocFragment[43]/body/p[31]/text().34"]
  ],
  "chapters": [[90211.4, 91920.0, "Chapter 24"]]
}
```

Each sentence is `[start, end, from, to]` as above. `chapters` are the audiobook's own, as `[start, end, title]`, and empty when the player has none; players show a position by chapter, and some divide it by the playback speed. `400` without a `fragment` from 1, `409` with a `reason` as above. Nothing is moved.

## Sync a book now

```
POST /device-sync/books/<abs_id>/sync-now
```

Runs one sync of this book for the device's reader in the background and answers `202` with `{"started": true, "abs_id": "…"}` straight away. An app that has just saved a position to Grimmory, for example when the reader closes the ebook, can call this so the audiobook position is caught up by the time the reader opens it, instead of at the next scheduled check.
