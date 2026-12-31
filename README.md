<div align="center">

<img src="static/icon-192.png" alt="BookBridge" width="112">

# BookBridge

**Read it. Hear it. Never lose your place.**

Switch between your audiobook and your ebook across the apps you already use.<br>Open source and self-hosted.

[![Documentation](https://img.shields.io/badge/docs-live-blue)](https://cporcellijr.github.io/bookbridge/)
[![License](https://img.shields.io/github/license/cporcellijr/bookbridge)](LICENSE)
[![Release](https://img.shields.io/github/v/release/cporcellijr/bookbridge)](https://github.com/cporcellijr/bookbridge/releases)

[Documentation](https://cporcellijr.github.io/bookbridge/) · [Quick start](#quick-start) · [Screenshots](#screenshots) · [Releases](https://github.com/cporcellijr/bookbridge/releases)

</div>

<br>

<p align="center"><img src="docs/assets/screenshots/library.png" alt="The BookBridge Library: the book you are reading now on top, with its synopsis, progress in each app and reading stats, above your library" width="100%"></p>

Listen in Audiobookshelf on the drive home, then open the book in KOReader and it is already where you stopped. Read a few chapters before bed, and the audiobook picks up from there in the morning.

Amazon's Whispersync for Voice does this for a Kindle book and its Audible audiobook bought from Amazon. BookBridge lines up the audio with the text itself, so it works with the audiobook and EPUB files you already have. It runs on your own server in Docker, with no cloud service in between. Ebook-only setups work too, keeping two or more reading apps on the same page.

## What it does

<table>
<tr>
<td width="50%" valign="top">

**Keeps your place across formats**<br>
A minute in the audiobook becomes the matching page in the ebook, and back again. Go back on purpose in one app and the others follow, instead of pulling you forward.

</td>
<td width="50%" valign="top">

**Alignment built in**<br>
Forced alignment matches each audiobook against its ebook on the CPU and finds every chapter in the audio. Whisper transcription, EPUB timing data and Storyteller transcripts fill in when a book needs them.

</td>
</tr>
<tr>
<td valign="top">

**Works with your apps**<br>
Audiobookshelf, KOReader, BookOrbit, Grimmory, Storyteller, Kavita, Calibre-Web Automated and BookFusion, with Hardcover, StoryGraph, Goodreads and Fable for tracking. Discover scans them for audiobook and ebook pairs you can link in bulk.

</td>
<td valign="top">

**Library and dashboard**<br>
An optional card for the book you are reading now, with its synopsis, listening and reading stats and your streak. Browse as Cards, Face-out shelves, Spine shelves or List, in Day or Night, or keep the Classic interface.

</td>
</tr>
<tr>
<td valign="top">

**Highlights, notes and reading status**<br>
With the Bridge Sync KOReader plugin, highlights, notes, reading status and reading stats move between your devices and supported readers. The plugin can also deliver books to KOReader for you.

</td>
<td valign="top">

**Multiple readers**<br>
Each reader signs in with their own service accounts and their own progress, and sees only the books they are reading, even when two people share a book.

</td>
</tr>
</table>

<details>
<summary><b>Everything it does</b></summary>

#### Sync

- Syncs progress across Audiobookshelf, KOReader, BookFusion, Storyteller, Grimmory, BookOrbit, Kavita, Calibre-Web Automated (Kobo sync) and reading trackers.
- Use Audiobookshelf, Grimmory or BookOrbit as the audio side; Audiobookshelf ebooks, BookFusion, Grimmory, BookOrbit, Kavita, Calibre-Web Automated or local files as the text side.
- KOReader follows an audiobook playing in BookOrbit or Audiobookshelf: it marks the narrated sentence and turns the pages (Bridge Sync plugin).
- Instant sync from Audiobookshelf playback, KOReader pushes and the changes BookOrbit announces, per-app polling, and a scheduled sweep as a safety net.
- Anti-regression guardrails, a deadband for tiny back-and-forth, and rewinds that stick once you continue from the new spot.
- Highlight and note relay to Grimmory, BookOrbit, BookFusion, Readest and Hardcover.
- KOReader collections from Calibre, Grimmory or Hardcover reach books on the device that Bridge Sync did not deliver, such as books Calibre sent over Wi-Fi.

#### Alignment

- Forced alignment on the CPU in every image, with Whisper and EPUB SMIL timing as automatic fallbacks for books it can't follow (other languages, out-of-order narration, a different edition).
- Japanese and Chinese read-along EPUBs and transcribed audiobooks get a word-anchored alignment map instead of a rough estimate.
- Content-match protection catches wrong audiobook and ebook pairings.
- Alignment Health scores each map and lets you remap or restore earlier ones.
- Read-along EPUBs for BookOrbit, built from the book's own audio, ebook and alignment, with no Storyteller server needed.

#### Library and interface

- Optional currently-reading card: synopsis, listening and reading stats, streak.
- Cards, Face-out shelves, Spine shelves or List; cover size, shelf finish and what each card shows are yours to choose.
- Day and Night themes, a phone layout with bottom navigation, and the Classic interface for anyone who prefers it.
- Filter by author, series or format; sort by progress, status, last sync, date added, rating and more; group a series into one card.
- Book drawer showing where you are in every app, a "Show position" excerpt of the text, and a history of earlier positions you can go back to.
- Listening and reading stats, with daily totals, a heatmap and a yearly recap, even without Audiobookshelf.
- English, Russian or Japanese in both the Classic and New interfaces, chosen by each reader.

#### Matching and automation

- Discover finds audiobook and ebook pairs, including books in the same folder, and queues them in bulk; scheduled scans keep it current.
- Watched collections in Grimmory, BookOrbit and Kavita link anything you drop into them.
- Optional automatic audiobook linking follows books you start listening to in BookOrbit or Audiobookshelf and finds their tracker matches.
- A Job Queue shows waiting, running and finished work, and lets you reorder what is staged.
- Optional AI assist (Ollama, OpenAI or an OpenAI-compatible server) for match suggestions, alignment rescue and Story so far, off by default.

#### Setup and security

- Settings live in the web UI, with connection tests and one save for everything.
- Split-port mode exposes only the sync API to the internet and keeps the dashboard on your LAN.
- An optional admin API for provisioning readers and their integrations.
- Audiobookshelf can be switched off entirely for ebook-only setups.

</details>

## Screenshots

Shown with a demo library of public-domain classics.

#### The book you are reading now

<p align="center"><img src="docs/assets/screenshots/hero-card.png" alt="Currently-reading card: cover, synopsis, progress in each app, listening and reading stats, and a reading streak" width="100%"></p>

<p align="center"><sub>Optional. Pick what it shows: synopsis, book stats, streak.</sub></p>

#### Browse your way

<table>
<tr>
<td width="50%"><img src="docs/assets/screenshots/view-covers.png" alt="Library as Cards"><br><sub>Cards</sub></td>
<td width="50%"><img src="docs/assets/screenshots/view-spines.png" alt="Library as Spine shelves"><br><sub>Spine shelves</sub></td>
</tr>
<tr>
<td><img src="docs/assets/screenshots/view-list.png" alt="Library as a List in the Day theme"><br><sub>List, in the Day theme</sub></td>
<td><img src="docs/assets/screenshots/view-classic.png" alt="The Classic interface"><br><sub>Classic interface</sub></td>
</tr>
</table>

#### Every app in one place

<table>
<tr>
<td width="50%"><img src="docs/assets/screenshots/book-drawer.png" alt="Book drawer showing the position in each app"><br><sub>Where you are in every app</sub></td>
<td width="50%"><img src="docs/assets/screenshots/discover.png" alt="Discover listing audiobook and ebook pairs to review"><br><sub>Discover: audiobook and ebook pairs to link</sub></td>
</tr>
</table>

#### On your phone

<table>
<tr>
<td width="33%"><img src="docs/assets/screenshots/phone-library.png" alt="Library on a phone"></td>
<td width="33%"><img src="docs/assets/screenshots/phone-drawer.png" alt="Book drawer on a phone"></td>
<td width="33%"><img src="docs/assets/screenshots/phone-discover.png" alt="Discover on a phone"></td>
</tr>
</table>

## Supported apps

| App | Use it for |
| :--- | :--- |
| **Audiobookshelf** | Audiobooks, plus its built-in ebook reader |
| **KOReader** | Ebooks on Kobo, PocketBook, Android or a jailbroken Kindle; highlights, notes and reading status with the Bridge Sync plugin |
| **Kindle** | Stock Kindle integration disabled since 7.17.1. [Details](https://cporcellijr.github.io/bookbridge/apps/kindle/) |
| **Calibre-Web Automated** | Ebook source, and progress for stock Kobo readers through Kobo sync |
| **BookOrbit** | Audiobooks and ebooks, reading sessions, highlights, read-along EPUBs |
| **Grimmory** | Audiobooks and ebooks, reading sessions, highlights, shelves as KOReader collections |
| **Storyteller** | Read-along books, and better alignment for books you built there |
| **Kavita** | Ebooks, progress both ways, collection-based matching |
| **BookFusion** | Ebook progress, highlights, uploading your EPUBs |
| **Readest** | Highlight relay and uploading books into a group |
| **Hardcover, StoryGraph, Goodreads, Fable** | Reading trackers: progress, status, and Hardcover lists as KOReader collections |

Every app is optional. Turn on the ones you use and add more later.

## Quick start

```yaml
services:
  abs-kosync:
    container_name: abs_kosync
    image: ghcr.io/cporcellijr/bookbridge:latest
    restart: unless-stopped
    ports:
      - "8080:5757"
      # - "5758:5758"  # Optional: expose the sync-only port when using KOSYNC_PORT=5758
    environment:
      - TZ=America/New_York
      - LOG_LEVEL=INFO
      # - KOSYNC_PORT=5758  # Optional: enable split-port mode
      # Configure ABS, KOSync, Grimmory, BookOrbit, Kavita, CWA, Storyteller, and other services in the Web UI.
    volumes:
      - ./data:/data
      - /path/to/ebooks:/books
      # - /path/to/storyteller/assets:/storyteller/assets    # Optional: Storyteller transcript ingest
```

Run `docker compose up -d`, open `http://your-server:8080`, and connect your apps in **Settings**. The optional **Bridge Sync** KOReader plugin installs from the dashboard or from the [Releases](https://github.com/cporcellijr/bookbridge/releases) page.

## Documentation

- [Getting started](https://cporcellijr.github.io/bookbridge/getting-started/): install, first sync, volumes
- [User guide](https://cporcellijr.github.io/bookbridge/user-guide/): the dashboard, sync modes, highlights and notes
- [Configuration](https://cporcellijr.github.io/bookbridge/configuration/): every setting
- [Troubleshooting](https://cporcellijr.github.io/bookbridge/troubleshooting/): logs and common fixes

## Development

```bash
python -m pip install -e ".[dev]"
python tests/run_all_tests.py
```

The runner uses four workers and keeps each test file together; pass `-n 0` for a serial run. Checkouts and worktrees share one lock, so a second run waits for the first. On Windows, put `C:/Program Files/Git/bin` first on `PATH` for the backup-script tests. See [the performance measurements](docs/test-suite-performance.md) for details.

## Credits

BookBridge began as a fork of [abs-kosync-bridge](https://github.com/J-Lich/abs-kosync-bridge) by [@J-Lich](https://github.com/J-Lich), the original Audiobookshelf ↔ KOReader progress bridge this project grew out of. Thanks also to everyone who has contributed since; see the [contributors](https://github.com/cporcellijr/bookbridge/graphs/contributors).

Following an audiobook in KOReader was inspired by [BookFollow](https://github.com/ratherDashing/bookfollow) by [@ratherDashing](https://github.com/ratherDashing).

## License

Released under the [MIT License](LICENSE).

Whispersync, Kindle and Audible are trademarks of Amazon.com, Inc. or its affiliates. BookBridge is not affiliated with or endorsed by Amazon.
