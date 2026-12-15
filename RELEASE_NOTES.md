# Release Notes - 7.17.0

**Stock Kindles join BookBridge: send a book from its page, pair the Send to Kindle documents you already have, and your reading position and highlights sync both ways.**
Japanese and Chinese books align word by word, you can choose which BookOrbit libraries BookBridge searches, KOReader collections reach books you didn't get through Bridge Sync, and KOReader can open at the exact word.

This release also closes several security gaps in sign-in, so **everyone signs in to the dashboard once after updating**. It brings a full Russian translation and a long round of sync, read-along and matching fixes, many from contributors. Update Bridge Sync to 0.9.31 on every device.

## What's New

- **Stock Kindle support.** Connect a Kindle from Account → Integrations, pair existing Send to Kindle documents, or send a local EPUB from its book page. A newly sent book gets your reading position once Amazon has prepared it, so the Kindle offers your place the first time you open it. If BookBridge can't place it ahead of time, open the book once on the Kindle and it gets your position at the next check or when you choose **Sync Now**. **Send new matches to my Kindle** sends the books you add from then on, and **Send my books to Kindle** sends the ones already in your library, after a preview, up to 20 at a time. Amazon.com accounts only.

- **Kindle highlights and notes.** Turn on **Sync Kindle highlights and notes** in Account → Integrations to exchange highlights, and their notes when they are created, between BookBridge and linked Send to Kindle documents. Deletions sync both ways. New Kindle highlights are yellow; edits to existing notes from other readers are not pushed yet.

- **Japanese and Chinese books align.** Read-along EPUBs and transcribed audiobooks in Japanese or Chinese get a word-anchored alignment map instead of falling back to transcription or a rough estimate. Furigana is left out of the book text, and sentences split at Japanese and Chinese punctuation. Discover matches Japanese titles and author names with or without spaces and reads volume marks such as 第2巻, 上/下 and (3), and Library search finds Japanese and Chinese titles from part of the title. Contributed by [@poife](https://github.com/poife) in #666, #667, #668, #671, #672 and #676.

- **Choose which BookOrbit libraries find new books.** In Account → Integrations, enter the library IDs BookBridge should search and watch; leave it blank for all of them. Continue Reading, Continue Listening and Up Next follow the filter, and existing mappings and books you request stay available. (#664)

- **KOReader collections reach books you didn't get through Bridge Sync.** Books Calibre sends over Wi-Fi, and books you copied yourself that KOReader has opened, join their Calibre, Grimmory or Hardcover collections. Nothing is downloaded or moved, and a collection you delete or change on the device is put back at the next sync. Needs Bridge Sync 0.9.31. (#684)

- **KOReader can open at the exact word.** Turn on **Send KOReader the exact word, not the paragraph start** in the KOReader settings, and positions point at the word inside the paragraph instead of its start, which in a long paragraph can be a page or more earlier. Off by default. Contributed by [@alexjamesgodfrey](https://github.com/alexjamesgodfrey) in #688.

## Changed

- **The whole interface is in Russian**, the New interface included. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #690.
- **Watch reviews explain audiobook candidates**: why each was offered, which ones tie, and which other volumes were ruled out. When the AI judge is on, its pick on a close call is marked and listed first; it never pairs books by itself.
- **Edition pickers are easier to read.** StoryGraph shows edition titles, publisher, date and ISBN and loads more editions; Hardcover shows title, language and publisher and lists the most tracked editions first (contributed by [@tejassharma96](https://github.com/tejassharma96) in #656).

## Fixed

- **Sign-in security:** signing out now ends that browser's session on the server, so a copied sign-in cookie stops working (your other devices stay signed in). The KOReader sync and dashboard sign-in limits hold against bursts of guesses, one address can try at most 10 usernames in 15 minutes, and the dashboard answers as fast for unknown usernames as for real ones. The Goodreads browser helper no longer follows redirects.
- **Positions:** a reader that moved forward is no longer ignored because its percentage is lower, with **Compare text positions when percentages disagree** on (contributed by [@alexjamesgodfrey](https://github.com/alexjamesgodfrey) in #689); KOReader positions land on the right word in paragraphs split by italics, links or ruby (#682); positions written to EPUB readers point at the exact character (#668); a failed read from BookOrbit or Audiobookshelf no longer costs you your place (#669, #670, #686); rewinding a book Audiobookshelf marks finished works (#677, #678). Contributed by [@poife](https://github.com/poife).
- **KOReader collections** stay as they are while Grimmory or Hardcover can't be read, instead of moving every book to "Unsorted". (#684)
- **Read-alongs:** chapters that span several audio files line up (#679, #683, contributed by [@poife](https://github.com/poife)); a failed audio split says why; read-along copies show the 🔊 Read-along badge in Discover again.
- **Matching:** Discover stops suggesting ebooks you already paired (contributed by [@tejassharma96](https://github.com/tejassharma96) in #661); watch suggestions tell series volumes apart and show every saved candidate; BookOrbit audiobooks keep their length when matched (#693); Audiobookshelf EPUBs can be added in ebook-only mode (#691); EPUBs whose contents page has no list open again.
- **Highlights:** ebook highlights reach audiobook bookmarks from every copy of a book, and from read-alongs delivered to BookOrbit.
- **Fewer sign-ins and less noise:** BookBridge keeps its Grimmory sign-in for its full two hours instead of signing in every five minutes (#673); no false Audiobookshelf collection warnings, no "Library item not found" for ebook-only books (contributed by [@jeffhammett](https://github.com/jeffhammett) in #674), and no error every sync from KOSync servers that answer with a list.
- **AI:** OpenAI-compatible recaps and match judges handle reasoning models and remember which JSON mode works for each server and model. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #657 and #662.
- **Disk:** old cached ebooks and audio are cleaned up at startup and once a day, and the transcription model's memory is freed after a transcription. Contributed by [@poife](https://github.com/poife) in #675.

## Upgrading

Back up your `/data` directory, then pull the new image and restart:

```bash
docker compose pull && docker compose up -d
```

- **Everyone signs in to the dashboard once after updating.** Dashboard sessions now live on the server, so the old sign-in cookies stop working. From now on, signing out ends only that browser's session; your other devices stay signed in.
- **3 database migrations** apply automatically on start (Kindle links, Kindle highlights and dashboard sessions).
- **Update Bridge Sync to 0.9.31 on every device** for the new collection behavior.
- **Going back to 7.16.1 means restoring that backup.**

## Operational Notes

- **Behind a reverse proxy?** So the sign-in limits count each client by its own address instead of the proxy's, set **Trusted proxy addresses** (Settings → Services → KOReader / KoSync → Advanced) for the sync port and **Trusted Proxy Addresses** (Settings → Server → Reverse Proxy Auto-Login) for the dashboard. List only your proxy.
- **Kindle sync is off until each reader connects a Kindle** in Account → Integrations; it works with amazon.com accounts and Send to Kindle documents.
- **Your first Discover scan after updating rebuilds the Pairs list**, and some audiobook-to-ebook match scores may change once.

Thanks to [@poife](https://github.com/poife), [@alexjamesgodfrey](https://github.com/alexjamesgodfrey), [@tejassharma96](https://github.com/tejassharma96), [@chuzhba1-art](https://github.com/chuzhba1-art), [@jeffhammett](https://github.com/jeffhammett), and everyone who reported issues for this release.
