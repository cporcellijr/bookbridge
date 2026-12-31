# Device API for Reader Apps

Reader apps that pair an ebook with its audiobook can use a few extra routes on the KOSync server: find a book, download its word map, get sentence positions for a stretch of audio, follow the audiobook live, and ask for a sync right away. The word map lets an app highlight each word as the narrator reads it, and jump from the audiobook to the same word in the ebook (and back) without waiting for the next sync.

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

A reader built on crengine, such as KOReader, addresses text by XPath and can't resolve a CFI. With `locator=xpath` each point is `[seconds, chapter, xpath]`, where `xpath` is the word-level position BookBridge writes to KOSync, for example `/body/DocFragment[25]/body/p[205]/text().122`. A KOReader plugin can hand it straight to the document. A word inside inline markup is addressed through it (`…/p[169]/em/text().0`), so a sentence set in italics has its own position; the positions BookBridge writes to KOSync still stop at the paragraph for such text. A word that can only be placed at the start of its paragraph, such as ruby text, is left out and counted in `skipped`, so the points never step back up the page. The body carries `"locator": "xpath"`; everything else is the same as above, and `chapters` still names each chapter's file.

This map is built and kept separately from the CFI one and has its own `ETag`. It takes longer to build: about a minute for a 26-hour book with 90,000 matched words on a small server, and the response for that book is about 6 MB. So it is built off the request: until it is ready the answer is `202` with `status: "building"` and a `Retry-After` header (the same number of seconds is in the body as `retry_after`); ask again and the finished map is served from memory. An unknown `locator` answers `400`.

## Sentence positions for a stretch of audio

```
GET /device-sync/books/<abs_id>/sentences?from=<seconds>&to=<seconds>
```

For a reader that marks the sentence being narrated, such as KOReader on an e-ink screen, where a mark per word would mean a screen update several times a second. It answers with the KOReader position of each sentence narrated in that stretch of the audiobook:

```json
{
  "format": 1,
  "abs_id": "ab331e4e-…",
  "status": "ready",
  "map_version": "2026-11-02T16:05:11",
  "epub": { "filename": "book.epub", "sha256": "…" },
  "locator": "xpath",
  "from": 3600.0,
  "to": 3900.0,
  "sentences": 21199,
  "points": [
    [3598.41, "/body/DocFragment[14]/body/p[212]/text().87"],
    [3603.9, "/body/DocFragment[14]/body/p[213]/text().0"]
  ]
}
```

Each point is `[seconds, xpath]`: when the narrator starts the sentence, and where it starts in the text, in the same form as the word map's `locator=xpath`. The first point is the sentence being narrated at `from` and the last is the first one after `to`, so the points cover the whole stretch. `to` defaults to five minutes after `from` and is cut to fifteen. `sentences` is the number in the whole book. `format`, `map_version` and `epub` mean what they do in the word map: check `epub.sha256` against the file on the device before trusting the positions.

A reader asks for the next few minutes, marks from one point to the next as the audio reaches each, and asks again as it nears the end. Unlike the word map this needs no long first build: the sentence starts are found in about a second for a long novel, once, and only the positions asked for are worked out (77 sentences for five minutes of a 26-hour book took 0.05 s on a small server; that answer is under 5 kB).

The sentences are the same ones the read-along uses: every paragraph, heading or other block starts one, and inside a block they are split on closing punctuation, with the usual exceptions for abbreviations and initials. So a mark on the device covers the same words as a read-along clip. A sentence the map cannot give a time for is left out. Where the narration is out of reading order, the points follow the narration. The answers for not-ready and unsupported books are the same `202` and `409` as the word map; a `from` after `to`, or a value that isn't a finite number, answers `400` (`bad_range`).

## Follow the audiobook live

```
GET /device-sync/books/<abs_id>/playback
GET /device-sync/books/<abs_id>/playback?rev=<rev>&wait=<seconds>
```

Says whether the audiobook is playing in Audiobookshelf right now, where, and how fast, for an app that keeps a page in step with the narration.

```json
{
  "abs_id": "ab331e4e-…",
  "rev": "5f0c2a9e-12",
  "playing": true,
  "position": 3612.48,
  "rate": 1.25,
  "rate_known": true,
  "report_interval": 20.0,
  "server_time": 1798675692.944
}
```

`position` is the audio position in seconds at the moment of the answer, or `null` when BookBridge has not been able to read where the book stands yet (it tries again on the next request). While `playing` is true the app runs its own clock from there: `position + elapsed × rate`. `rate` is a guess of 1 until the speed has been seen in this book's reports. `rate_known` (whether it has) and `report_interval` (how often the player is reporting) are there for diagnosis; an app doesn't need them. `server_time` is BookBridge's clock, in case the app wants to allow for the time the answer took to arrive.

A player app does not tell Audiobookshelf "playing" or "paused", only where it is, every 20 seconds or so. BookBridge works the rest out from those reports, so the answer is an estimate:

- A pause shows within a second or two.
- Play shows at the player's next report: up to 20 seconds after it was pressed, or 60 on mobile data.
- A skip or a change of speed shows at the next report too.
- The rules for telling a pause from a timed report are those of the Absorb app (1.16 on iOS, with Audiobookshelf 3.0.1). Another player's position is still followed, but its pauses may be read late or wrongly until rules for it are added.

**Waiting for a change.** `rev` is a string that changes whenever the answer changes in a way the app can't work out for itself: play, pause, a skip, a new speed, a correction. Send the last `rev` with `wait` (up to 25 seconds) and the request stays open until `rev` changes or the wait runs out, then answers as usual. Treat `rev` as opaque: it also changes when BookBridge restarts, so an app that sends an old one is simply answered at once. An app that asks again as soon as each answer arrives hears of a pause straight away and makes about three requests a minute while nothing changes. Each waiting request holds one server thread, so at most four are held per Audiobookshelf account; a fifth is answered at once and should wait a few seconds before asking again.

While at least one app is asking about a book that is playing, BookBridge looks at that book's stored progress in Audiobookshelf every second or two, because Audiobookshelf doesn't announce a pause. It stops about 90 seconds after the last request.

| Response | Meaning |
| --- | --- |
| `200` | The estimate, above. |
| `400` | `wait` isn't a number of seconds (`bad_request`). |
| `409` | The book has no audiobook in BookBridge (`no_audio`), or its audio isn't an Audiobookshelf item (`unsupported_source`). |
| `503` | BookBridge has no live connection to Audiobookshelf for this reader right now (`no_live_source`): instant sync is off, or the connection is down. Ask again later. |

Errors have the same shape as the word map's: `{"status": "<code>", "error": "<text>"}`.

BookBridge's own writes to Audiobookshelf, such as a position synced from the ebook, are never taken for the player's position.

A reader is only ever told about their own listening: the answer comes from the Audiobookshelf account BookBridge syncs for that reader, and a reader whose connection is down gets `503`, not someone else's position.

## Sync a book now

```
POST /device-sync/books/<abs_id>/sync-now
```

Runs one sync of this book for the device's reader in the background and answers `202` with `{"started": true, "abs_id": "…"}` straight away. An app that has just saved a position to Grimmory, for example when the reader closes the ebook, can call this so the audiobook position is caught up by the time the reader opens it, instead of at the next scheduled check.
