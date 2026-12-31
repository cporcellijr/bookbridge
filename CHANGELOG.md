# Changelog

<!-- markdownlint-disable MD024 -->

All notable changes to BookBridge will be documented in this file.

## [Unreleased]

### Added

- **Follow an audiobook on your KOReader.** Play a book in BookOrbit or Audiobookshelf, open the matching EPUB in KOReader and choose **Tools → Bridge Sync → Follow audiobook → Start following**. The sentence being narrated is underlined and the pages turn by themselves, at any playback speed. Pages turned this way don't change your reading position or statistics. Pages you turn yourself count again once the audiobook is paused or you stop following. It needs a book BookBridge has matched to its audiobook, and Bridge Sync 0.9.41 on the device. When nothing moves, a short message and the first line of the menu say why: waiting for the player, paused, no connection, or a part of the audiobook without matching text. Following and its options can be set to gestures, listed under **General** with the other Bridge Sync actions. How quickly it notices a pause, a jump or a new speed depends on how often your player reports: seconds with BookOrbit's web player, up to a minute or two with its phone app. **Audiobook time here**, in the dictionary window and the selection menu, shows when a sentence is narrated, so you can move the player there yourself. Device findings, fixes and **Audiobook time here** contributed by [@ratherDashing](https://github.com/ratherDashing) in #735 and #736. Inspired by [BookFollow](https://github.com/ratherDashing/bookfollow).

- **Word map with KOReader positions.** For KOReader plugins that follow an audiobook: `GET /device-sync/books/<abs_id>/word-map?locator=xpath` returns each matched word's audio time with its KOReader XPath in place of an EPUB CFI. The default response and the positions written to KOSync are unchanged. Contributed by [@ratherDashing](https://github.com/ratherDashing) in #731.

- **Hide finished books in Discover.** Tick **Hide finished** next to **Group by series** and the Pairs and Ebook Only tabs leave out books you have already finished in Audiobookshelf, BookOrbit or Grimmory. A book you finish later goes after the next scan. Each tab remembers its own choice.

### Changed

- **BookBridge checks for BookOrbit changes sooner.** With Instant Sync on, BookBridge usually checks within 2 to 4 seconds when KOReader or Kobo sends BookOrbit a position or the rounded audiobook percentage changes. The regular 10-second check still covers web reading and most listening. **Wait for Position to Settle** still applies. The Instant sync setting now names every app it covers.

- **Bridge Sync offers plugin updates sooner.** With **About & updates → Tell me about updates on wake** on, it now asks BookBridge up to once an hour when the device wakes or Wi-Fi connects, instead of once a day. Each version is still offered once. Update the Bridge Sync plugin on each device (0.9.40) to get this.

- **Less work while you listen in BookOrbit.** Some players, such as Apogee and BookOrbit's web player, save your place every few seconds, and BookBridge ran a sync at every 10-second check. Small steps now add up to one sync each time you have listened far enough, 60 seconds by default. In some parts of a book your other apps used to follow every 10 seconds; there they now follow about once a minute too. About 10 to 20 seconds after you pause, or when you open the book in KOReader, they get your exact place, where they could stay up to a minute behind before. Going back past the last synced place or jumping ahead is still checked right away.

### Fixed

- **A page turned in BookOrbit's web reader right after listening stays.** In parts of a book where the text's and the audiobook's percentages differ, BookBridge could mistake the new page for its own last write and put the web reader back to where you stopped listening. It now leaves the web reader alone until the audiobook plays on. A page turned back by more than about half a minute of listening can still be put back there.
- **CTC rejects incomplete audiobook decodes.** BookBridge checks the decoded duration of each track and reports decoder errors before saving a CTC map. If an xHE-AAC track fails, use a decoder that supports xHE-AAC to make an AAC-LC copy, then re-align the affected book. (#729)

- **Whisper transcription and read-along no longer use damaged xHE-AAC audio.** FFmpeg can drop parts of an xHE-AAC file and still report success. Both now stop on such a file and the log says to convert it to AAC-LC. Other formats decode as before. (#729)

- **BookBridge protects new audiobook progress during a sync.** On BookOrbit versions with playback revisions, a background check could let a sync overwrite a position you had just reached. BookBridge now sends the revision it used to decide the update, so BookOrbit can reject a stale write.

- **Listening in BookOrbit right after a sync is no longer lost.** If you listened for a short while after BookBridge had moved your audiobook, the next sync could take that for its own update and put the audiobook back where it was. BookBridge now recognizes each of its own updates by the exact time it gave it. This needs a BookOrbit version with playback revisions.

- **Marking a book complete or resetting its progress reaches BookOrbit right after listening.** If your audiobook app had saved a position since BookBridge last looked, BookOrbit refused the change and the audiobook stayed where it was.

## [7.19.0] - 2026-12-29

### Added

- **Go back to an earlier position.** In the New UI, a book's page has a **History** section in place of Recent syncs: every place the book has been, when, and which app moved it there. Press **Restore** to move all your linked reading and listening apps back to one of them; BookBridge lists the apps with this book that it could not move, and they catch up as you read on. Clear position, Mark Complete and a restore are in the list too, so each can be undone. Trackers are not rewound; they follow again once you read on. The newest 200 entries per book are kept for each reader. Stop playback and close the book on your devices before restoring. Contributed by [@shme14](https://github.com/shme14) in #716.

- **Search for the right book when linking Hardcover or StoryGraph.** The link window has a search box: type a title, an author, a URL or an ID and pick from the results. You can filter a long edition list by format, language or publisher, and **Cancel** and **Link Book** stay in view while it scrolls. Typing words into the StoryGraph window used to take the first result without asking. (#722)

- **Switch a book from a local file to the copy on your ebook server.** A book matched to a Local File never synced its ebook progress to Grimmory, BookOrbit or Kavita, even after you added the same file there. Open the book's page, or its reset menu in the Classic UI, and choose **Use a server copy**. BookBridge checks that the text is the same before it switches, and keeps your alignment and progress. Kavita needs the exact same file. (#709)

- **Keep Want to Read for yourself.** By default, linking a book still puts it on Hardcover's Want to Read or StoryGraph's To Read list. Turn off **Add linked books to Want to Read** (Hardcover) or **Add linked books to To Read** (StoryGraph) in Settings, or for yourself in My Integrations, and a book first appears there once you are more than 2% in, as Currently Reading. (#479)

- **Keep a book off Hardcover.** Open the Hardcover link window on a book and tick **Keep this book off Hardcover**. BookBridge then sends no progress, highlights or lists for that book from your account. Other readers keep their own choice, and what is already on Hardcover stays there. (#476)

- **The newest screens are in Russian.** Mapping Maintenance, Grimmory re-linking, the BookOrbit reset choice, Add service and the audiobook discovery settings are now translated. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #724.

### Fixed

- **StoryGraph updates and linking work again.** Since December 25, StoryGraph's bot protection had been turning BookBridge away, so progress stopped posting and every link attempt said "Could not find book", even though the cookie test passed. BookBridge now identifies itself by its own name. If StoryGraph blocks it again, the logs, the link window and **Test connection** say so. Missed progress posts by itself after you update; you don't need new cookies or new links. (#720)
- **Correcting a wrong Hardcover or StoryGraph link cleans up after itself.** Your status and read dates move to the right book, and the wrong one is removed from your Hardcover shelf or StoryGraph lists once everything has arrived. Hardcover ratings, notes and reviews move too; a StoryGraph rating or review does not, so copy it first. If something could not be moved, nothing changes and the window tells you. Before, the wrong book stayed, and progress could go on updating it. (#722)
- **Hardcover edition links and number titles open the right book.** Pasting a link to an edition, or to a book whose title is a number, could open an unrelated book. (#722)
- **BookOrbit syncs for everyone who shares a book.** When more than one reader had a book, matching an Audiobookshelf audiobook to a BookOrbit ebook by hand left BookOrbit out of the sync without saying so. The same happened to readers who got the book through Shared Library. Each reader is now linked if their own BookOrbit account can see the ebook, and existing books are repaired on the next sync. Matching a book again to a different BookOrbit ebook now switches the sync to it, and an older position saved in BookOrbit no longer pulls a newly linked book back. (#725)
- **Going back in the Audiobookshelf ebook reader sticks.** If you returned to an earlier page and kept reading, every sync still put you back at the audiobook's position. Your earlier spot now becomes your place everywhere once later syncs see you reading on from it, usually the second one. The same applies to other reading apps that BookBridge only checks on its regular sync. Controlled by **Honor a Deliberate Rewind**. Safety checks contributed by [@r13922134](https://github.com/r13922134) in #721. (#719)
- **Auto-match links ebooks hosted in Audiobookshelf.** Suggestions scored these pairs but never linked them unless you did it by hand. They now link on the next scan, and pairing requested books with an Audiobookshelf ebook works too. If an Audiobookshelf item holds more than one EPUB, the pair stays in Suggestions for you to choose. (#718)
- **Audiobookshelf podcasts no longer count as audiobook listening.** Podcast shows appeared as books on the Stats page, and their time was added to your hours, heatmap, streaks and yearly recap. Only audiobooks count now, including for past listening. (#715)
- **BookOrbit ebooks over 100 MB download again.** A large ebook, such as a read-along, never reached your KOReader devices when BookBridge had to fetch it from BookOrbit, and could not be prepared for syncing or sent to Storyteller. It now downloads straight to disk, whatever its size.
- **AudioBooth opens books at the right page when chapter files have spaces in their names.** With **ABS Ebook Position Format** on Auto or Readium, AudioBooth could not read the position BookBridge saved for these books and opened them a few pages early. (#726)
- **Chapter files named by number are no longer mixed up.** In some EPUBs, a position in `11.xhtml` could be read as one in `1.xhtml`, putting your other apps in the wrong chapter.
- **Creating a Storyteller edition no longer accepts half an audiobook.** When BookBridge had to transcribe the audio itself, a download that was cut short, or stopped after some of its tracks, passed as the whole book and gave wrong positions. The audio is now checked against the length your library reports, and a short copy is downloaded again on the next try.
- **Aligning a book again after you replace its audio uses the new files.** When you swapped an audiobook in Audiobookshelf or Grimmory for another release, BookBridge still used the tracks it had kept from the old one and mixed both into the new alignment. It now compares the size of each kept track with your library and downloads the ones that differ. Transcripts saved from this version on are checked the same way. (#727)
- **PDFs in Audiobookshelf are no longer offered as ebooks.** BookBridge can only use EPUBs from Audiobookshelf, but a PDF could be suggested and linked, and the book then failed with "is not an EPUB". If an item has both, the EPUB is used.
- **Pick a release when BookOrbit can't choose one.** BookOrbit 3.14 can hand back an audiobook request because no release names the narrator you asked for, or because several recordings are on offer. BookBridge now lets you choose a release instead of telling you to wait. The same goes for requests where BookOrbit ruled out every good release, and for ones from the last 30 days already saved as failed.
- **More reliable BookOrbit upload errors.** When BookOrbit turned down a large read-along, the upload could end in a timeout that hid the reason, or make the next BookOrbit request hang. Both are now much less likely, and the log records the status BookOrbit answered with.
- **A wrong BookOrbit sync password no longer locks the login.** BookBridge kept sending refused KOReader sync details until BookOrbit blocked them for a minute, over and over. It now waits 15 minutes before trying again, and tries at once when you change the details.
- **BookOrbit says why a book stopped syncing.** If the ebook file you matched is replaced or removed in BookOrbit, the log now names it and tells you to match the book again. A book that only shares a file name with one in BookOrbit is no longer tried, and failed, on every sync.
- **A folder that disappears during a sync no longer stops the book.** Renaming or moving a folder in your library while BookBridge searched it ended that book's sync with "No such file or directory".
- **Files handed to Storyteller can be read when it runs as its own user.** Downloaded and copied ebooks and audio were saved so that only BookBridge's own user could open them.
- **Less constant database work.** KOReader statistics for a book BookOrbit doesn't have were rewritten and sent again on every sync. They now wait an hour between tries, and still arrive once BookOrbit has the book.
- **Fewer false warnings.** Comics and PDFs are no longer reported as broken EPUBs, a book Storyteller is still preparing is no longer reported as a missing file, and a KOReader device going to sleep during a stats sync no longer logs an error. Update Bridge Sync to 0.9.33 for the last one.

## [7.18.0] - 2026-12-22

### Added

- **Settings shows the connections you use.** In the New UI, Connections shows services you have configured, and **Add service** sets up or restores others. Incomplete setup is flagged. Settings hides inapplicable options, puts tuning knobs under **Show advanced settings**, and reveals contextual and advanced controls with **Show all settings**. Search and direct links can reveal individual fields. **My Integrations** follows the same pattern for each reader with **Add integration** and **Show all integrations**. Saved non-default choices stay visible, and saved connections can still be managed. Classic keeps its existing layout.

- **Audiobooks you start listening to can link themselves.** Turn on **My Integrations → Audiobook discovery → Auto-link audiobooks I start listening to**. BookBridge checks unmatched Audiobookshelf and BookOrbit audiobooks you start (past 1%, before 70%) for ebook matches. Newly linked audiobooks are matched to your Hardcover, StoryGraph, Goodreads and Fable accounts. BookOrbit pairs a unique eligible exact BookOrbit ebook match automatically, sends other matches to **Matches to review**, and adds audio-only books when there is no ebook match. It checks the other ebook sources and waits for complete search results. A removed book stays removed until you have listened at least another 1%. Off by default. (#698)

- **Use BookOrbit for ebooks only.** Turn off **Settings → BookOrbit → Use BookOrbit as an audiobook source** when Audiobookshelf handles your audio collection. BookOrbit audiobooks are skipped by discovery, matching, listening watch, audio bookmark and progress sync, including the audio side of existing mappings. BookOrbit ebook sync continues. On by default. Contributed by [@poife](https://github.com/poife) in #705.

- **Choose how resetting a book affects BookOrbit.** In **My Integrations → BookOrbit → Advanced**, choose **Clear progress** (default, returns to the start without requesting history deletion) or **Clear state** (also requests BookOrbit's native reset to unread, including reading sessions, page statistics and history). Each reader controls this choice, and both interfaces show its effect before the reset and report incomplete resets.

- **Mapping Maintenance for administrators.** **Settings → Maintenance → Manage catalog mappings** lists catalog entries, claimants, status and sources, with readers' progress kept private. Check sources explicitly, filter unclaimed or confirmed-missing mappings, claim a mapping for yourself, or confirm a catalog-wide deletion. Personal Library deletion removes only your claim when other readers retain the mapping. (#701)

- **Japanese interface.** Choose Japanese under **Account → Language → Interface language**. Contributed by [@poife](https://github.com/poife) in #706.

### Changed

- **Long database sessions are logged.** When a database session lasts at least five seconds, the log records its duration, caller, commit time and thread to help administrators investigate stalls.

### Fixed

- **Audiobookshelf instant sync works with reader-only credentials.** Readers get their own listeners even when the administrator has no Audiobookshelf key, including when they add their keys after startup. The first progress change after connecting syncs promptly, and the log names the signed-in user. (#703)
- **Self-hosted Readest receives sync.** Set **Readest API URL** to your server under Settings → Readest. Book uploads and highlight sync follow that URL, and **Test connection** checks that it answers. (#708)
- **Bridge Sync works with VPN or proxy hostnames.** For addresses such as Tailscale MagicDNS, Bridge Sync tries the configured connection directly, resolving the premature DNS lookup failure. Update Bridge Sync to 0.9.32. (#521)
- **Syncing uses less disk, network and memory.** BookBridge skips repeat ebook character counts for unchanged positions and caches ebook length and validated locator comparisons until the file changes or the cache evicts them. Unresolvable Kavita positions in accessible, unchanged EPUBs are skipped between polls; chapter-start locators resolve correctly. (#697)
- **Books that never match a tracker stop slowing down syncs.** After a successful search with no confident Hardcover, StoryGraph, Goodreads or Fable match, BookBridge waits seven days before trying again, or tries immediately after you relink the audio or ebook. Failed lookups still retry soon.
- **Blank Grimmory shelf names disable shelving.** Matching, shelf watch and deferred aligned shelving honor an empty shelf name. Deleting a mapping removes only memberships with evidence that BookBridge added them to the same remote account and shelf, preserving ambiguous older memberships. Existing saved names are retained. (#702)
- **Batch Match reports unsuccessful selections.** Rejected items stay in the queue with their reason and **Retry** and **Remove** controls. Discover and Processing show actual matching outcomes. (#700)
- **Repair renamed legacy Grimmory ebooks without rebuilding alignment.** **Re-link Ebook** verifies a chosen remote edition against the original EPUB before saving its stable identity, preserving alignment, progress, transcripts and KoSync links. Incompatible or conflicting selections are refused. (#699)
- **Shelf watch pairs large BookOrbit read-alongs.** EPUBs over 100 MB can be hashed from disk. Tracker matching uses the ebook's own details when the read-along exceeds the memory limit.
- **Unpacked EPUB folders are skipped.** Folders with names ending in .epub are excluded from KOReader document lookup and filename matching.
- **Calibre book IDs are saved safely when requests overlap.** Concurrent saves of a Calibre book's ID use an atomic database update.
- **Series with non-Latin names stay separate.** Japanese, Chinese, Cyrillic and other non-Latin series names, and names differing only in punctuation, have distinct cards and expand independently. Contributed by [@poife](https://github.com/poife) in #713.
- **Series titles fit narrow series cards.** The New UI Cards view stacks covers above the title and author on narrow cards. Contributed by [@poife](https://github.com/poife) in #711.
- **Local Whisper works on GPUs without efficient float16.** With compute type set to auto, BookBridge uses float32 on older NVIDIA cards that lack fast float16.
- **Story recaps and AI matching work with Azure-style OpenAI-compatible servers.** When a server rejects the `reasoning_effort` argument, BookBridge retries the request without that argument.
- **Cryptography dependency updated.** The packaged image uses the newer cryptography library to pick up security fixes.

## [7.17.1] - 2026-12-16

### Changed

- **Kindle sync is turned off.** Amazon removed the Kindle devices BookBridge had registered. BookBridge reaches Kindle through Amazon's unofficial app interface, and continuing to use it could put your Amazon account at risk, so this version no longer contacts Amazon at all: Kindle position and highlight sync, sending books and connecting a new Kindle are switched off, and Settings and Account → Integrations say so. Your other services are unaffected. Your saved Kindle connection stays stored and you can still disconnect it. If Amazon still lists a BookBridge device under **Manage Your Content and Devices**, you can remove it there.

## [7.17.0] - 2026-12-15

### Added

- **Japanese and Chinese books align.** Read-along EPUBs and transcribed audiobooks in Japanese or Chinese now pass read-along validation and get a word-anchored alignment map instead of falling back to transcription or a rough estimate. Ruby annotations (furigana) are left out of the book text, slower narration fits per chapter, and sentences split at Japanese and Chinese punctuation. Discover also matches Japanese titles and author names written with or without spaces, and reads volume marks such as 第2巻, 上/下 and (3). Library search finds Japanese and Chinese titles from part of the title, with or without spaces. Contributed by [@poife](https://github.com/poife) in #666, #667, #668, #671, #672 and #676.

- **Choose which BookOrbit libraries find new books.** In Account → Integrations, enter the library IDs you want BookBridge to search and watch. Leave the field blank to use all accessible libraries. Continue Reading, Continue Listening and Up Next respect the filter. Existing mappings and the books you explicitly request remain available. (#664)

- **Sync Kindle highlights and notes.** In Account → Integrations, turn on Sync Kindle highlights and notes to exchange highlights (and their attached notes on creation) between BookBridge and linked Send to Kindle documents. Deletions sync both ways. New Kindle highlights are yellow; edits to existing notes from other readers are not pushed yet.

- **Stock Kindle support.** Connect a Kindle from Account → Integrations, pair existing Send to Kindle documents, or send a local EPUB from its book page. A newly sent book gets your existing reading position once Amazon has prepared it, so the Kindle offers your place the first time you open it. If BookBridge can't place it ahead of time, open the book once on the Kindle and it gets your position at the next check or when you choose **Sync Now**. To skip the book pages, switch on **Send new matches to my Kindle** (books you add from then on go to the Kindle on their own), or press **Send my books to Kindle** to send the ones already in your library that aren't on it yet, after a preview, up to 20 at a time.

- **KOReader collections reach books you didn't get through Bridge Sync.** Books Calibre sends over Wi-Fi, and books you copied yourself that KOReader has opened, now join their Calibre, Grimmory or Hardcover collections, with **Get books from BookBridge** on or off. Nothing is downloaded or moved; collections update with **Stats & status**, and one you delete or change on the device is put back at the next sync. Update Bridge Sync to 0.9.31. (#684)

- **KOReader can open at the exact word.** Turn on **Send KOReader the exact word, not the paragraph start** in the KOReader settings, and a position BookBridge sends to KOReader points at the word inside the paragraph instead of the paragraph's start, which in a long paragraph can be a page or more earlier. BookBridge only sends the word when it can check that it lands in the same paragraph; otherwise it sends the paragraph start as before. Off by default. Contributed by [@alexjamesgodfrey](https://github.com/alexjamesgodfrey) in #688.

### Changed

- **Watch reviews explain audiobook candidates.** Shelf Watch and Continue Reading show why each candidate was offered, identify tied matches, and say when other volumes were ruled out. Similarity scores are not a confirmed match. When the AI judge is on, its pick on a close call is marked and listed first; its score is unchanged and it never pairs books by itself.

- **StoryGraph editions are easier to find and tell apart.** The picker shows edition titles and available publisher, publication date and ISBN/UID details, and loads more editions without changing your selection. If your saved edition is not visible, load it or choose explicitly before linking.

- **Hardcover editions are easier to tell apart.** The picker shows the edition title, language, and publisher when Hardcover supplies them and lists the most tracked editions first. Your linked edition stays selected in that order. If it is unavailable, choose an edition before saving. Contributed by [@tejassharma96](https://github.com/tejassharma96) in #656.

- **The whole interface is in Russian, the New interface included.** Library, book pages, stats, settings, the command palette, stock Kindle connect and send, and the request panels are now translated. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #690.

### Fixed

- **Signing out signs that browser out for good.** Before, a copy of the dashboard's sign-in cookie kept working after you signed out. Now signing out ends that browser's session on the server; your other devices stay signed in. Everyone signs in once after updating.

- **Sign-in limits hold up against bursts of guesses.** The KOReader sync sign-in and the dashboard sign-in now count each attempt before checking it, so sending many guesses at once no longer gets past the five-a-minute limit. One address can try at most 10 different usernames in 15 minutes, and the dashboard no longer answers faster for usernames that don't exist. If the KOReader sync server sits behind a reverse proxy, set **Trusted proxy addresses** in the KOReader settings so each device is counted by its own address.

- **The Goodreads signed-in browser helper no longer follows redirects**, so a helper address can't send BookBridge's requests on to another internal address.

- **A reader that moved forward is no longer ignored because its percentage is lower.** KOReader, Readest and BookBridge each count percentages their own way, so a reader that read a little further could report a lower number and be told someone was ahead. With **Compare text positions when percentages disagree** on, BookBridge now checks where the new position is in the text and accepts it when it isn't behind. Contributed by [@alexjamesgodfrey](https://github.com/alexjamesgodfrey) in #689.

- **KOReader positions land on the right word in split paragraphs.** When a paragraph's text is broken up by italics, links or ruby, KOReader reports the position inside one piece of it, and BookBridge now counts from that piece instead of from the start of the paragraph. Positions sent to KOReader for a paragraph that opens with styled text now point at the paragraph's start. Contributed by [@poife](https://github.com/poife) in #682.

- **Positions written to EPUB readers land on the exact spot.** The EPUB locations (CFIs) BookBridge writes now point at the exact character. Before, they could land a paragraph or more away. Contributed by [@poife](https://github.com/poife) in #668.

- **A failed read no longer costs you your place.** If BookOrbit returns an error page instead of progress, BookBridge no longer reads it as 0%. A service whose read fails during a sync is not written to in that sync, and Audiobookshelf is not written to when the check of its current position fails. Contributed by [@poife](https://github.com/poife) in #669, #670 and #686.

- **Rewinding a book Audiobookshelf marks finished works.** When you go back in a finished book, BookBridge clears Audiobookshelf's finished flag first, so the book moves back to the new position. BookBridge also reads the right file type for m4b tracks, skips tracks Audiobookshelf excludes, and catches up after the Audiobookshelf connection drops. Contributed by [@poife](https://github.com/poife) in #677 and #678.

- **Deleting a mapping clears its KOReader progress again.** Removing a book's mapping left its KOReader progress behind, so matching the same ebook again brought back the old position. Now it is cleared, and other readers' progress on the same ebook is kept. Merging a duplicate mapping also carries over every reader's links, sessions and bookmarks. Contributed by [@poife](https://github.com/poife) in #671.

- **No error every sync from a KOSync server that answers with a list.** Some third-party sync servers answer an unknown book with an empty list. BookBridge logged "Error fetching KoSync progress" for it on every sync; it now treats that answer as no saved position.

- **KOReader collections survive a Grimmory or Hardcover outage.** When Grimmory or Hardcover could not be read, Bridge Sync could move every book into an "Unsorted" collection for up to a day. Now your collections stay as they are until the service answers again. (#684)

- **Read-alongs whose chapters span several audio files line up.** Media-overlay EPUBs that switch audio files inside a chapter, or name their files out of order, no longer get overlapping or misplaced timings. More SMIL time formats and clips without an end time are read correctly. Contributed by [@poife](https://github.com/poife) in #679 and #683.

- **Read-along copies are marked again when you match a book.** A BookOrbit audiobook entry whose only ebook is BookBridge's read-along EPUB showed up in Discover as a second, identical ebook card, so it was easy to match the read-along (which carries the whole audiobook and is too big to send to a Kindle) instead of the standard EPUB. That card shows the 🔊 Read-along badge again.

- **A failed read-along audio split says why.** The error now includes ffmpeg's own message, such as a full disk, not just its exit code.

- **Discover stops suggesting ebooks you already paired.** Once you pair an ebook with an audiobook, Pairs no longer offers that same ebook for other audiobooks, while ebook-only entries and other editions of the book stay available. **Select all exact matches** queues the edition each card shows. Pairing one file of a multi-file BookOrbit or Grimmory book no longer removes your ebook-only entry for its other file. Your first scan after updating rebuilds the Pairs list. Contributed by [@tejassharma96](https://github.com/tejassharma96) in #661.

- **Watch suggestions tell series volumes apart and show the saved matches.** Shelf Watch and Continue Reading use audiobook subtitles and series numbers to rule out conflicting volumes, rather than suggesting several books with the same title as equally good matches. BookBridge now keeps audiobook subtitles and ebook series details received from BookOrbit without extra library requests, and uses matching series numbers ahead of conflicting subtitle numbers. Books without enough volume information still need the same matching checks. Discover audiobook-to-ebook suggestions also use the restored subtitles, so some match scores may change and the next Discover Pairs scan may reclassify books once. Review from Shelf Watch or Continue Reading now shows every saved audiobook candidate in ranked order, with its score and provider identity, and keeps the original ebook selected. Multiple candidates require a choice. You can approve any saved audiobook candidate, and the match stays tied to your watched ebook. Candidates with the same title show their subtitle and series number so you can tell them apart. Approving a match clears only the suggestion it came from. Missing suggestions and unavailable ebooks show an error instead of silently starting another search.

- **BookOrbit audiobooks keep their length when matched.** A match that came without a length saved the BookOrbit audiobook with none, so the book page could not show the length or time left, and a rematch could wipe a length already saved. BookBridge now asks BookOrbit for the book's total length and keeps the saved one when BookOrbit has none. Existing books get their length the next time you match them. (#693)

- **Audiobookshelf EPUBs can be added in ebook-only mode.** BookBridge now downloads the selected EPUB even when the Audiobookshelf item has no audio. (#691)

- **EPUBs whose contents page has no list open again.** An EPUB whose table of contents had a heading but no list of entries could not be read at all, so it could not be synced or aligned. It now opens normally.

- **Ebook highlights reach audiobook bookmarks from every copy of a book.** Turn my ebook highlights into audiobook bookmarks skipped highlights saved on another copy of the book, such as a BookOrbit file whose metadata BookOrbit rewrote, even though they showed on the book page. Highlights made on a read-along that BookBridge delivered to your BookOrbit audiobook now sync too, and become bookmarks when their text is found once in the book. A book skipped because its audio has only a rough alignment is now logged.

- **BookBridge signs in to Grimmory far less often.** BookBridge now keeps its Grimmory sign-in for as long as Grimmory says it is valid (two hours), and every part of BookBridge shares it. Before, it signed in again every five minutes and on each highlight or bookmark sync, which left Grimmory storing hundreds of new sign-in records a day and made its upgrades slow. Grimmory keeps the records it already has. (#673)

- **No false warning about the Audiobookshelf collection.** When Audiobookshelf answered that a book was already in the collection, BookBridge warned on every sync that the book could not be added. It now counts the book as present.

- **Audiobookshelf no longer logs "Library item not found" for ebook-only books.** Refreshing a KOReader copy of a book with no Audiobookshelf item no longer asks Audiobookshelf for it. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #674.

- **OpenAI-compatible recaps and match judges handle reasoning models and JSON modes.** BookBridge asks providers to turn reasoning off when supported. If reasoning still cuts a reply short, it can retry with a larger budget and remember what worked for that server and model. When a server says a JSON mode is unsupported and a simpler request succeeds, BookBridge remembers that for the server and model; errors specific to one request or schema still allow other requests to use structured output. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #657 and #662.

- **Old cached files are cleaned up.** BookBridge now clears cached ebooks and audio it no longer needs at startup and once a day, and frees the transcription model's memory when a transcription finishes. Contributed by [@poife](https://github.com/poife) in #675.

## [7.16.1] - 2026-12-09

### Fixed

- **Hardcover rate limits no longer block startup.** BookBridge opens the admin panel while integration connection checks run in the background. A long Hardcover retry delay pauses requests for the affected token until that delay expires. [#658](https://github.com/cporcellijr/bookbridge/issues/658)

## [7.16.0] - 2026-12-07

### Added

- **Calibre columns become KOReader collections.** Set **Collection source** to **Calibre Columns** in My
  Integrations, list the custom columns to use (for example `#readinglist, #vls`) and every value in those
  columns shows up on your KOReader as a collection. Books with no value land in `Unsorted`, and an optional
  prefix keeps these collections apart from your others. Text, enumeration and series columns work. It needs
  the Calibre library reachable (`CALIBRE_LIBRARY_PATH`, or the library folder as an ebook folder) and covers books whose ebook comes from that library
  or from CWA. Edits in Calibre reach the device on its next sync. Requested in #652.

- **Story so far, book by book.** Each book page now has a **Story so far** switch, and a new setting,
  **Turn Story so far on for every book**, chooses whether books start on or off. Turn the setting off to have
  recaps written only for the books you pick: no other book is sent to the AI, which keeps a paid provider's
  cost to the books you want. Books follow the setting until someone uses their switch, so nothing changes
  until you choose. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #647.

- **See your highlights on the book page, and keep them as Markdown.** In the New interface, a book's page
  now has a **Highlights** section: your highlights and notes from KOReader and the other apps BookBridge
  syncs with, in reading order and grouped by chapter, with **Download as Markdown**. Turn on **Highlights
  export** in My Integrations and BookBridge also keeps a Markdown file per book in a private `user-<id>`
  folder, updated on the highlight sync schedule. An optional subfolder stays inside that private folder.
  BookBridge preserves all text outside its managed markers, uses stable identity-based filenames, and
  treats reader text as literal Markdown. The export is off by default. Contributed by
  [@jeffhammett](https://github.com/jeffhammett) in #640.

- **Stats tells reading from listening.** On the Combined tab, the Year in review and Time of day bars
  stack reading (blue) and listening (purple) like Weekly activity, and each Last 12 months day runs from blue
  to purple by how much of it was listening, its strength still showing how long. Time of day now counts
  audiobook listening too, from Audiobookshelf's listening sessions (the newest 1,000) or BookBridge's own,
  and appears on the Listening tab as well. The Reading tab now has the Last 12 months heatmap too, under its
  calendar, where you can click a day to see what you read.
  Contributed by [@jeffhammett](https://github.com/jeffhammett) in #644.

- **Audiobook bookmarks and ebook highlights cross over.** Under **Audiobook bookmarks** in Account
  Integrations, **Turn my ebook highlights into audiobook bookmarks** adds a bookmark at the matching moment
  of the audiobook in BookOrbit, Audiobookshelf or Grimmory (on the right track for folder audiobooks). Under
  each of those apps, **Copy audiobook bookmarks into my ebooks as highlights** highlights the sentence at each
  bookmark you make while listening, with its title, listening time and note. Edits and deletions follow while
  you're reading or listening to the book, and a copy is never copied back. A sentence you already highlighted
  keeps your own highlight, and an audiobook bookmark you already have at that moment is left alone. Both need
  the book's alignment map. With Bridge Sync 0.9.28 a copy and your own highlight on the same sentence stay two
  separate highlights on KOReader.

- **KOReader dog-ears sync between devices and become audiobook bookmarks.** Turn on **Sync my
  KOReader page bookmarks (dog-ears) between my devices** under Audiobook bookmarks in Account
  Integrations and update Bridge Sync to 0.9.28. A dog-ear you add or remove shows up on your other
  updated devices, and with **Turn my ebook highlights into audiobook bookmarks** on it also becomes an
  audiobook bookmark at the top of that page. Older Bridge Sync versions keep syncing highlights as before.

- **Kavita highlights sync both ways.** Turn on **Highlight sync** under Kavita in Account Integrations.
  Highlights and notes you make in Kavita's reader reach KOReader and your other highlight apps, and theirs
  show up in Kavita on the same text. Deleting one on either side deletes the other. This works for books
  whose Kavita file is the same EPUB file as your linked ebook (matched by its KOReader document hash).

- **KOReader finds Kavita ebooks by their exact file.** Kavita stores the same file hash KOReader uses, so
  when you open a book BookBridge doesn't know yet, it now asks Kavita for that hash. It downloads the
  matching EPUB, checks it is the same file and links it, even when the filename on your device is different.
  Before, a Kavita ebook matched only when the filenames agreed.

- **Reading or listening in BookOrbit now reaches your other apps within about 10 seconds.** While
  **Instant Sync** is on, BookBridge checks BookOrbit's list of your recently read books every 10 seconds, with
  one request per reader, and only reads the books on it that changed. You no longer need BookOrbit on its own
  poll timer, which read every book one by one, to get quick hand-offs. With **Wait until you pause** on, the
  sync runs once you have stopped for about 90 seconds, not after every position BookOrbit saves while you listen.

### Changed

- **The database is much smaller.** Read-along timing maps are now stored compressed, and the
  backup maps left behind by deleted books are removed. On one library this took the database from
  1 GB to under 200 MB. The first start after updating converts the existing maps and compacts the
  file, which can add a few minutes to that one start on a large library.

- **Cached ebooks are no longer downloaded again when nothing changed.** Books BookBridge keeps its own
  copy of (for example, BookOrbit ebooks with no local file) used to be fetched again in full every 6 hours.
  BookBridge then had to re-read the book, which could take over 10 seconds for a large one and made
  KOReader's position check on open miss. It now asks BookOrbit whether the file changed first, keeps an
  identical copy as it is, and doesn't rewrite the copy when a check fails.

- **Story so far works with any AI provider and follows the main AI switch.** It used to talk only to an
  Ollama server, whatever you picked under Settings → AI. It now uses the same provider as the other AI
  features (Ollama, OpenAI or an OpenAI-compatible server), and its switch sits with theirs under the main
  **Enable** toggle. If you turned on Story so far without turning on that toggle, turn it on to keep your
  recaps.

- **BookOrbit search in Discover Search and Forge is more forgiving.** Type the author, title and book number in any
  order ("bruce sentar dungeon 302"), part of a word, a word with a small typo, or an ISBN, and the BookOrbit
  book now turns up. Before, BookOrbit only found books whose title or author contained your exact words in
  that order. Automatic pairing still uses the strict matching it always has.

### Fixed

- **Startup no longer says a connection is verified when it failed.** A rejected token (for example a 401
  from Audiobookshelf) now logs "connection failed" instead of "connection verified".

- **Storyteller no longer adds a day-long listening session to Audiobookshelf.** When Storyteller led a sync,
  BookBridge counted the whole distance Audiobookshelf's position moved as listening time. On the first sync
  after a book was mapped, that could be most of the book, and Audiobookshelf's stats showed more than 24 hours
  of listening for one day. Listening time now counts only Storyteller's own advance since its last sync, and
  no more than the time that passed. Sessions Audiobookshelf already recorded stay as they are. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #648.

- **Library-wide background passes no longer search your whole library for every book.** With more than 100
  books syncing, BookBridge forgot where each ebook file was before it needed it again, so the device-sync
  manifest and the hash check searched the library folders once per book on every pass (minutes per pass on a
  network share). It now remembers up to 5000 file locations by default (`EBOOK_PATH_CACHE_SIZE`). The debug log
  also stops repeating "keeping primary kosync_doc_id" for the same books on every pass; it now appears only when
  a link is actually added.

- **KOReader finds BookOrbit ebooks by their exact file.** BookBridge checks the content hashes in the
  reader's own BookOrbit details (or their read-only BookOrbit KOReader catalog) before guessing from a
  filename, so a renamed ebook can match without being downloaded, and same-name files with different hashes
  can't. Candidates are checked before linking, ambiguous matches stay unresolved, and existing mappings are
  not replaced. A title with a subtitle in the EPUB filename now matches too.

- **Books stored with their Calibre folder are found again after a Calibre rename.** A book whose ebook
  name includes its folder (`Author/Title (176)/Title - Author.epub`) stopped syncing once its title changed
  in Calibre, and logged "Refused book path lookup" on every sync. It now follows the rename the way
  plain file names already did, and the warning is logged once.

- **Calibre libraries whose folder name contains `#` now work.** The Calibre identifier lookup (`CALIBRE_USE_ABS_IDENTIFIER`)
  could not open `metadata.db` in a folder such as `Library #2` and quietly found nothing.

- **BookOrbit audiobooks are read from the shared folder even when BookOrbit mounts it at a different
  path.** If BookOrbit sees your audiobooks at `/books/Audiobooks/<book>/` while BookBridge has the
  same folder at `/audiobooks/<book>/`, BookBridge now finds the file under `AUDIOBOOKS_DIR` (same
  name and size) instead of downloading a full copy for every read-along build. On one library
  those copies took 27 GB.

- **Book Requests now adds newly paired BookOrbit ebooks to your configured shelf (Kobo by default).**
  The exact ebook is added when its audiobook pairing is saved, including when the audio is in
  Audiobookshelf. Existing pairings are not re-shelved, so books you remove stay removed. A shelf
  error is logged without undoing the successful pairing. A blank collection name uses Kobo.

- **Discover Search finds Audiobookshelf audiobooks by author and by series.** Searching for an
  author's name or a series name used to show no Audiobookshelf audiobooks, because only title matches were
  read. Those books now show up alongside the title matches. Reported in #638.

- **Read-along builds no longer refuse books with a block inside a paragraph.** EPUBs that put a list,
  table, heading or `<div>` inside a `<p>` stopped with "Refusing to build read-along EPUB ... could not map
  original XHTML for spine item N". Those chapters now build, and the book's own markup is kept.

- **Read-alongs whose last audio file ends in music or credits now line up with the audiobook.** BookBridge
  placed a read-along's audio files only when each file's last line of text ended within a minute of the file's
  end, so closing music or credits longer than that stopped the whole book from lining up. The last file may now
  end in untimed audio, as long as the files still end where the audiobook does. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #649.

- **A highlight note edited on your e-reader is no longer undone by BookFusion or Grimmory.** If the
  edit couldn't be sent right away, or landed while BookBridge was already sending, the next pull put
  the older note from BookFusion or Grimmory back on every device. The edit now waits and is sent on
  the next sync. BookOrbit also no longer skips an edit made during a sync.

- **BookFusion and Grimmory keep your highlights' style and stay apart.** A BookFusion or Grimmory web
  note no longer turns a KOReader underline or strikeout back into a plain highlight, two BookFusion
  highlights on the same words no longer take turns overwriting one highlight's note, and a Grimmory
  highlight that had to be recreated after you moved it is no longer deleted everywhere when the
  recreate fails. A Grimmory web note edited on your e-reader is also no longer held back behind
  other highlights waiting to sync.

- **Grimmory highlights that start on an image sync both ways.** They no longer log "Grimmory annotation
  CFI conversion failed" on every sync.

- **Grimmory no longer retries a highlight it refuses every sync.** Grimmory keeps one highlight per spot;
  when it already holds a different one there, BookBridge now says so once instead of logging "annotation
  create failed ... status=409" on every sync.

- **BookOrbit web highlights reach BookBridge again after BookOrbit rewrites a book's file.** When BookOrbit
  writes metadata into an EPUB, the file gets a new fingerprint. BookBridge kept asking for highlights under the
  old one, so a first highlight made in BookOrbit's web reader never arrived. It now also checks the copy
  BookOrbit currently has, and only takes highlights when BookOrbit names the same book.

- **Hardcover keeps the edition you picked there.** BookBridge now posts progress to the edition on your
  current Hardcover read, or on your shelf, and works out pages or listening time from that edition. Before,
  it used the edition linked in BookBridge and could switch your read to it. Linking a book no longer moves
  it back to *Want to Read* when it is already on your Hardcover shelf. If your chosen edition has no page
  count or duration on Hardcover, BookBridge skips the post and says so in the log. Contributed by
  [@tejassharma96](https://github.com/tejassharma96) in #651.

- **Goodreads progress no longer gets stuck on a bare or audio-CD edition.** Automatic matching by title could
  pick an edition with no page count or a "1 page" audio CD. Goodreads refuses to shelve those, so progress for
  that book never posted and kept retrying. New matches now use the book's main edition instead, and a failed
  Goodreads post logs which step failed and the HTTP status. Books already linked to such an edition keep their
  link: click the book's Goodreads entry and choose the main edition. StoryGraph matching now also passes over
  editions listing under 50 pages, and progress on such an edition is posted as a percentage instead of a page
  number that would round to 0 or 100%. Reported in #645.

- **Goodreads bot checks no longer look like "no match".** With the signed-in browser connection, a search that
  hit Goodreads' bot check could be read before the check finished, so the book was treated as not on Goodreads
  and skipped for 6 hours. BookBridge now waits for the check to clear, and when Goodreads can't be reached it
  tries the book again in 15 minutes instead of 6 hours.

- **A Goodreads cookie copied with a trailing "…" gets a clear message.** A cookie copied from a shortened
  display made every Goodreads request fail with a "'latin-1' codec can't encode" error. BookBridge now
  says once to copy the whole cookie again.

- **The AI features work with OpenAI's reasoning models** (#639). Those models refuse the usual length and
  temperature settings, so every request failed with "returned 400". BookBridge now switches to the settings
  the model accepts and retries, and the log line for a refused request includes the server's reason.

- **Choosing "OpenAI-compatible (llama-server / llama-swap)" under Settings → AI now actually uses that
  server.** Since 7.1.0 the AI features quietly kept calling Ollama with that choice, even though **Test**
  passed against the OpenAI-compatible server.

- **Signing in to Calibre-Web no longer signs you out of BookBridge.** Browsers share cookies between ports on
  the same host, and BookBridge kept its sign-in in a cookie named `session`, the same name Calibre-Web,
  Calibre-Web Automated and other Flask apps use. With one of them on the same host, using it replaced
  BookBridge's cookie, and BookBridge asked you to sign in again. The sign-in cookie is now called
  `bookbridge_session`. Existing sign-ins carry over to the new cookie, so nobody has to sign in again after
  upgrading. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #646.

- **Stats charts read properly.** On the day theme the chart's dates, durations, legend and gridlines were
  drawn in white and now follow the theme (#641). Year in review and Time of day bars rise to their share of the
  busiest month or hour instead of sitting as thin lines (#642). Last 12 months has a row of its own, so the whole
  year shows, and Recent sessions scrolls within its panel and fits on phones (#643). Contributed by
  [@jeffhammett](https://github.com/jeffhammett) in #641, #642 and #643.

## [7.15.0] - 2026-12-01

### Added

- **Bridge Sync's menu is easier to find your way around.** In KOReader, Tools → Bridge Sync now holds just
  **Sync now**, **Sync status** and **Settings**, and Settings is grouped into Connection, Library, Reading stats
  & status, Highlights, Advanced and About & updates. Each item shows its current value, and long-pressing it says
  what it does. **Sync now** syncs every part that is switched on (books, waiting reading sessions, stats and
  status, highlights) and ends with one message saying how each part went. It is also a gesture action. A new
  **Get books from BookBridge** switch under Library stops every book download, including from Sync now, for
  readers who get their books through another plugin or USB; sessions, stats and highlights keep syncing. A new install asks about it once while you set it up; an updated device keeps getting no books if all its download options were off.
  **Sync status** now opens a page that says first whether everything is synced, then what is waiting to send
  and when each part last ran. While you read, **This book** shows where this device is next to each reading
  app BookBridge syncs the book with and which one is ahead, with buttons to send this position or get
  BookBridge's through KOReader's Progress Sync. When Story so far is on in BookBridge, the sheet also has
  **Story so far** and **Characters** buttons (Story so far is a gesture action too) that show the same recap and
  characters as the web book page, each on its own page, fetched only when you tap them. Turn on **About & updates → Tell me about updates on wake** and
  Bridge Sync checks once a day, when the device wakes or Wi-Fi connects, and offers each new version once. Update the Bridge Sync plugin on each
  device (0.9.26) to get this.
- **Switching between KOReader and your other reading apps is faster.** When KOReader opens a book, BookBridge
  first syncs that book (for up to a second), so a place you reached in BookOrbit's reader or player shows up
  straight away instead of after the next poll. If that takes longer, KOReader gets the last known position as
  before and the sync finishes in the background. When you close a book, Bridge Sync asks BookBridge to sync it
  at once, so your other apps have your KOReader position without the usual wait of up to a few minutes.
  Pausing on a page or putting the device to sleep doesn't trigger it. A book closed without Wi-Fi, or while
  BookBridge couldn't answer, is sent when the device next connects. Update the Bridge Sync plugin on each
  device (0.9.26) to get the close part.
- **Your KOReader star rating reaches BookOrbit.** Rate a book on KOReader's end-of-book page and Bridge Sync
  (plugin 0.9.26) sends the rating along with the book's reading status; BookBridge then sets it as your rating on
  the BookOrbit entry the book is linked to. A rating changed on the device is sent again; a rating changed in
  BookOrbit stays as it is until you change the rating on a device. Ratings in your managed KOReader library
  are picked up on the plugin's first status sync.
- **Story so far and characters on the book page.** Turn on Settings → AI → Story so far and the book page shows
  a "previously on" recap of what you have read, a character list with who each person is and how they are
  connected, and a part-by-part summary, written by your local Ollama model. It uses completed parts up to
  your own furthest ebook or aligned audiobook position. Starting at 1%, BookBridge can prepare the part the
  furthest reader is in. The first recap can take a few minutes if you are already deep into a book. Readers
  share cached parts when their EPUBs have the same text and section boundaries.

- **Fable is now a tracker.** Like Hardcover, StoryGraph and Goodreads, BookBridge can post your progress and
  finished books to [Fable](https://fable.co): turn it on under **Settings → Services → Fable**, then enter your
  Fable email and password under **Account → My Integrations → Fable**. Books move to Currently Reading and
  Finished as you read, are matched to the copy already on your Fable lists first, and can be
  relinked from the book's page. The book's Fable rating shows on its card. Fable has no public API, so this uses
  the same sign-in and app API as Fable's own apps. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #631.

- **Add a second audiobook copy to a book you already have.** If the same audiobook is in more than one of
  Audiobookshelf, BookOrbit and Grimmory, open the book in the New interface and use **Create link** on the
  other audio app, or **Link to existing book** on a Discover suggestion. BookBridge checks in the Job Queue
  that both copies have the same audio files in the same order, then keeps your position in both, so you can
  listen in either app. Each reader links their own copies, and **Unlink** removes the link without touching
  the book or its alignment. Contributed by [@monkeCode](https://github.com/monkeCode) in #628.

- **Book requests find and pair what you asked for more often.**
  - **Search library** under a request that is still waiting for its ebook or audiobook (for example because
    you added the book to BookOrbit yourself, or its library title is different) lets you look for it by any
    title and pick the right copy. Copies with the request's author and title (a tagline after the title is
    fine) are offered, and your pick is paired as the book you asked for. A copy that was delivered but still
    hasn't been found an hour later shows under **Needs your choice** on the Library page.
  - A finished BookOrbit request pairs within seconds: BookBridge listens for BookOrbit's request updates and
    pairs exactly the book BookOrbit says it filed, looked up by its BookOrbit ID. It pairs even when the
    library title differs from the request (a dropped comma, or a tagline such as "Title: A Space Opera"), and
    a same-titled copy already in your library is no longer picked while the request is still downloading. A
    read-along BookBridge generated is never taken as the requested ebook or used for its KOReader link.
  - **Choose which BookOrbit library your requests go to.** On a shared BookOrbit server, a request that names
    no library lands in BookOrbit's default library for that format, which may belong to someone else. Your
    BookOrbit integration now has **Library ID for ebooks I request** and **Library ID for audiobooks I
    request**; leave them blank to keep BookOrbit's default.
  - **Requested audiobooks can pair with your Audiobookshelf copy.** If Audiobookshelf scans the folder
    BookOrbit imports requested audiobooks into, turn on **Pair requested audiobooks with my Audiobookshelf
    copy of the same files** in your BookOrbit integration. A requested audiobook then pairs the
    Audiobookshelf item holding the same files, waiting up to 15 minutes ("Waiting for Audiobookshelf to add
    this audiobook.") and falling back to BookOrbit's copy when no single item matches. Off by default;
    existing pairings are not moved (#585).
  - The request dialog asks for the author when there is no ISBN, so BookBridge can recognise the book when it
    arrives.

- **More ways to make the New interface's Library your own.** Each reader picks their own in Account →
  Display; Classic is unchanged.
  - An **Accent colour** (Amber, Teal, Rose, Violet or Blue) for progress bars, highlights and the
    current-page marker, five more **shelf finishes** (Walnut, Cherry, White, Glass and Pastel), and a
    **Library background** that shows a soft blur of the book you are reading.
  - **Shelf props**: plants, candles and stacks of your own books lying flat every few books, with bookends
    holding up your Spine shelves. Pick which trinkets you want and use **How many trinkets** for fewer or
    more. Stacked books are still your books: tap one to open it. **Your trinkets** lets you add your own
    pictures (SVG, PNG or WebP, up to 512 KB each, 12 per reader); only you can see them. Off by default.
  - **Cover finish** gives face-out books a Hardcover, Paperback or Flat look; Standard keeps today's look.

- **Discover remembers your sort and series grouping.** The sort order and **Group by series** on the Pairs and
  Ebook Only tabs now stay as you left them after closing the browser, as Library's already do.

- **A read-along made from your exact audiobook file needs no alignment.** When the audiobook is a single file
  that is byte-for-byte the track inside a read-along EPUB, BookBridge builds its position map from the EPUB's
  own timings instead of running Whisper or CTC. Contributed by [@monkeCode](https://github.com/monkeCode) in #623.

### Fixed

- **Closing a book sends your reading stats even when Bridge Sync isn't getting books.** With the book
  download options off, a closed book's stats, reading status and highlights from other devices waited for the
  next time the device woke. They are now sent a few seconds after you close the book (at most every 5 minutes),
  with Bridge Sync 0.9.26.
- **Audiobook progress moves KOReader forward again in books with lots of inline formatting** (#634). In books
  where most paragraphs carry italics or styling, BookBridge sent KOReader to an earlier, plain paragraph instead
  of the one you'd reached, and kept sending the same one, so KOReader said the progress was already synchronized.
  It now points at the paragraph you're actually in.

- **A BookFusion book can be added without an audiobook** (#633). Choosing **No audiobook (ebook only)** with a
  BookFusion copy, on Discover or the Match page, no longer stops with "BookFusion links require an audio mapping".
  BookBridge downloads the book from BookFusion and syncs it with KOReader and your other ebook apps.

- **Read-along builds hold up better with BookOrbit audio.** When BookBridge can see your BookOrbit audio files
  but isn't allowed to read them, it now downloads the audio from BookOrbit instead of failing with
  "Permission denied". In a long book split into several audio files, the last sentence of each file no longer
  gets an end time before its start. Ebooks that already carry sentence markup (for example, one previously
  prepared for read-along elsewhere) no longer fail with "Marker injection changed spine item … text at offset …";
  BookBridge builds the read-along for them.

- **More of the Classic interface is in Russian.** The request and edition-picker panels, the Job Queue, the Account and
  integration pages, and the integration field labels added in 7.13 and 7.14 are now translated. Contributed by
  [@chuzhba1-art](https://github.com/chuzhba1-art) in #636.

- **Builds with the optional CTC aligner install a patched PyTorch.** Building the image with `INSTALL_CTC=true` now
  requires torch and torchaudio 2.10 or newer, which fixes a high-severity PyTorch advisory. The standard image
  doesn't include PyTorch and is unchanged. Contributed by [@splitsec2](https://github.com/splitsec2) in #635.

- **Save integrations stays in view and shows when something is unsaved.** On **My Integrations** and an
  admin's per-user integrations page, in both interfaces, the Save integrations bar now stays at the bottom of
  the screen while you scroll. It is greyed out until you change something, then lights up with
  **Unsaved changes**. Undoing every change, or saving, greys it out again, so flipping a switch such as
  Grimmory's no longer looks saved when it isn't. Linking BookFusion also keeps its switch and saved state
  in step on both pages. (#632)

- **A sequel no longer links to the first book on Hardcover, StoryGraph or Goodreads.** When BookBridge
  found a tracker book by title, "Book 2" could match "Book", so progress for book 2 went to book 1. A match
  by title now has to carry the same volume number; matches by ISBN are unchanged.

- **The StoryGraph link dialog shows the book you linked.** StoryGraph changed its book pages, so BookBridge
  read every book's title as blank. Reopening the dialog on a linked book then searched again instead of
  showing your link, and pasting a StoryGraph URL linked a book with no title. Titles read correctly again.

- **A requested book pairs with your Calibre (CWA) copy.** When the other half of a requested book was an
  ebook in Calibre-Web Automated, the pairing failed with "The pairing could not be saved" once the new file
  arrived, because BookBridge tried to fetch the ebook from Grimmory. It now fetches it from your CWA.
- **Discover shows each reader only their own matches.** A reader who signed in on a browser another reader had
  used could see that reader's Discover pairs, and they were then saved as their own. A new scan replaces them.
- **Discover recognises an audiobook whose title repeats its series.** An audiobook called "Title: Series,
  Book 2 (Unabridged)" now counts as the same title as the ebook "Title" when both are Series #2, instead of
  waiting for review.
- **Whisper transcribes in the ebook's language.** With **Whisper Language** blank, an audiobook that opens
  with music could be detected as English, and Whisper then wrote an English translation of the narration that
  the ebook could never match. When the setting is blank, BookBridge now asks Whisper for the language the
  ebook names, and detects it only when the ebook names none. A transcript already saved is reused, so for a
  book that failed this way, delete its saved transcript and retry (see Transcription problems) (#617).
- **KoSync keeps the newest position across ebook copies.** With furthest-wins off, a newer device update
  received during a sync cycle survives the cycle's older write, including rewinds and updates on another
  copy. Contributed by [@jucor](https://github.com/jucor) in #618.
- **A KOReader device re-sending its last position no longer undoes a newer one.** With furthest-wins off,
  KOReader re-sends its last position on every sleep, disconnect and close. BookBridge now treats a repeat of
  the same position from the same device as a re-send, so it no longer outranks a place you reached since on
  another copy or in another app, or a more recent write to that copy by the sync cycle, another device or
  **Clear position**. A **Push progress** without turning a page still counts with Bridge Sync 0.9.14 or newer.
  Contributed by [@jucor](https://github.com/jucor) in #619 and #630.
- **Linking a book to StoryGraph keeps what you already have there.** Automatch, picking an edition and
  pasting a URL used to set every linked book to **To Read**, so a book you had read or were reading went
  back to To Read. Only a book that isn't on your lists is set to To Read now. Automatch links the edition you
  have already shelved, so the book no longer appears twice, and picking an edition no longer copies an
  empty edition over yours. Contributed by [@jeffhammett](https://github.com/jeffhammett) in #629.
- **StoryGraph updates no longer fail as "session expired" while Test passes.** Status, progress and
  edition changes now send the session StoryGraph re-issues with each page, which its form check requires.
  Contributed by [@jeffhammett](https://github.com/jeffhammett) in #620.
- **StoryGraph accepts cookies pasted decoded or URL-encoded.** Cookie-export extensions show the values in
  different forms; BookBridge now sends them in the encoded form StoryGraph set them in.
  Contributed by [@jeffhammett](https://github.com/jeffhammett) in #622.
- **Matching never takes an ebook from another audiobook.** Pairing a second audio copy with an ebook that is
  already paired with an audiobook used to replace that pairing and its progress. BookBridge now refuses the
  match and keeps the existing pairing, from every match path; an ebook-only entry is still folded in as
  before. Contributed by [@monkeCode](https://github.com/monkeCode) in #624.
- **Match All keeps an Audiobookshelf book's alignment.** Re-matching an aligned audiobook to the same EPUB
  through **Match All** no longer sends it back to pending, as the single-book Match already did. A changed
  EPUB is still re-aligned. Contributed by [@monkeCode](https://github.com/monkeCode) in #625.
- **Read-along EPUBs you already have are recognised.** A linked EPUB that already carries narration (or a
  BookOrbit entry with read-along on) now shows as a read-along, and **Create read-along** no longer makes a
  second one. Contributed by [@monkeCode](https://github.com/monkeCode) in #626.
- **Library covers fall back the same way everywhere.** The hero, the grid and the book page all prefer the
  EPUB's cover, then the provider's art, then the placeholder, and a renamed EPUB still finds its cover.
  Contributed by [@monkeCode](https://github.com/monkeCode) in #627.
- **Bridge Sync accepts the server address as you type it.** A server address with a space around it, a
  capital `HTTP://`, or no `http://` at all made Bridge Sync report "Server URL is invalid". It now tidies the
  address and defaults to `http://`, and the message shows the address it tried. Update the Bridge Sync plugin
  on each device (0.9.13) to get this.
- **Storyteller read-along files are found in your Storyteller library folder.** When Storyteller was too busy
  to send a read-along book, BookBridge looked for the file only in a fixed folder and ignored your
  **Storyteller Library Path** setting. It now looks there first. When the file isn't there either, it says
  so once and tries again next sync, instead of logging two errors every few minutes.
- **No second download of a BookOrbit book that has no ebook file.** BookBridge tried the same BookOrbit book
  twice in each sync and logged an error for the second try; it now tries once.
- **Fewer repeated warnings for a book whose ebook can't be found.** The "Failed to load ebook text for
  normalization" warning now appears once per book and app instead of on every change, and BookBridge no
  longer claims Grimmory isn't configured when Grimmory simply doesn't have the book.
- **Group series now works on Spine shelves, Face-out shelves and List.** These views showed **Group series**
  ticked but ignored it. With it on, each series now sits together on the shelf in reading order; turn it off
  to sort every book on its own.
- **A newly matched book reaches Bridge Sync right away.** Once a new book finished processing, KOReader's
  Bridge Sync could take up to 30 minutes to see it, so it didn't download until then. The book list now
  refreshes as soon as the book is ready. Contributed by [@jucor](https://github.com/jucor) in #615.
- **KOReader positions near the start of a book sync again.** A KOReader position in the first few percent of
  a book, such as an Introduction after image-only front matter, was mistaken for a reset to the start and
  never sent to your other apps. It is now synced; a position further into the book that lands back at the
  start is still blocked. Contributed by [@jucor](https://github.com/jucor) in #614.
- **No more phantom jumps from a KOReader update that lands mid-sync.** If KOReader sent a position while a
  sync was saving the same book, the next sync could measure a far bigger move than you made, or treat a
  position behind the synced one as reading forward. Contributed by [@jucor](https://github.com/jucor) in #613.
- **Opening an unstarted book no longer jumps it to the middle.** For a book whose audiobook narrates parts in
  a different order from the ebook, a KoSync update at 0%, **Sync Now** or Bridge Sync's sync-now on a book
  nobody had started could move the ebook to mid-book. Zero progress across apps stays put, and early
  reading progress can still sync when the audiobook and ebook are at different places.
- **On/off settings accept every spelling.** Settings set in `docker-compose.yml` as `1`, `yes` or `on` now
  count as on everywhere, and `INSTANT_SYNC_ENABLED` / `ABS_SOCKET_ENABLED` set to `0`, `off` or `no` now turn
  those features off (only `false` did before).
- **A book recognised as your Calibre (CWA) copy updates Bridge Sync's book list right away**, instead of up to
  30 minutes later.

## [7.14.0] - 2026-11-24

### Added

- **Get the missing ebook or audiobook from Discover, and have it paired with the book you
  already have** (#585). When a search on Discover's Search tab finds only one half of a book,
  or neither, **Get the ebook**, **Get the audiobook** or **Get both** files a request with
  BookOrbit or finds a release in Shelfmark, using your own login on each service. BookBridge
  saves one request for the exact edition you asked about and, when the file arrives (even days
  later or after a restart), pairs it with exactly that book. An arrival it can't identify with
  certainty goes to Discover's review instead of being guessed.
  - Admins can always use it; other readers need **Let readers get missing books** switched on
    (off by default). Each reader adds their own Shelfmark login on their account's integrations
    page and can choose an **Audiobook destination library**, so a finished Shelfmark audiobook
    asks BookOrbit to scan that library.
  - Processing follows each request through release, approval, delivery, import, review and
    pairing, and a **My requests** strip shows where each one is until it arrives and is paired,
    declined or cancelled. A partial or uncertain submission stays with its request and is never
    sent twice.
  - When BookOrbit is set not to grab releases automatically, you can pick the release for your
    request in BookBridge. This needs the BookOrbit permission "Download books directly"
    (`book_request_self_fulfill`) on the login or API key BookBridge uses.
  - Shelfmark results only list releases of the format you asked for (an audiobook search no
    longer offers an EPUB) and always name their source. A download that has made no progress for
    30 minutes says so and suggests checking your download client or indexer sign-in; nothing is
    cancelled automatically.
  - Arrivals whose library title adds "(Unabridged)" or ": A Novel" still match. Edition credits
    such as "(Abridged)" and series numbers have to agree.
  - Optional, per reader: **Follow audiobook requests I make in BookOrbit** picks up the
    audiobooks you requested inside BookOrbit itself in the last 30 days. They pair automatically
    only with one BookOrbit ebook whose title, authors and series agree; anything less certain is
    offered for review.
  - The Shelfmark tab is gone from the navigation in both interfaces. `/shelfmark` still opens
    your Shelfmark site, and Settings has an "Open Shelfmark" link.
  - Known limits: arrivals are found in your BookOrbit library only, and a Shelfmark download
    waits as "Downloaded, waiting for the library" until BookOrbit has scanned it in.

- **Other machines can work through the alignment queue.** Run the same image with
  `BOOKBRIDGE_MODE=worker`, point it at this instance and give it the token from
  Settings → Server → Background jobs → Alignment worker token. Workers take books in Job Queue
  order, and the Job Queue shows "Aligning on worker <name>". This instance still checks
  and stores every map, and a worker never sees reading positions or credentials. If a
  worker stops, its book goes back in the queue. Turn off "Also align here while workers
  are on" to leave the alignment work to the workers. See
  [Configuration](docs/configuration.md).
  Contributed by [@eschatus](https://github.com/eschatus) in #606, #607 and #608.

- **Pick which ebook edition pairs with an audiobook when a BookOrbit or Grimmory book holds
  more than one.** Selecting such a book in Discover (Classic and New) opens an edition chooser
  with filenames, sizes, the primary-file marker and confirmed read-along labels; a book with a
  single ebook is selected directly. The chosen file is used for hashing, matching, Forge,
  library downloads, KOReader delivery and BookOrbit progress. If it is later removed or
  replaced, that book stops syncing its ebook rather than silently switching to another file.
  Grimmory reports one progress value for the whole book, so its native progress is skipped for
  alternate editions while ABS and KOReader keep syncing. Existing links are unchanged.
  Contributed by [@monkeCode](https://github.com/monkeCode) in #596.

- **Goodreads as a progress tracker, off by default.** Like Hardcover and StoryGraph,
  BookBridge can now post your reading progress, page count and finished books to Goodreads.
  Goodreads has no public API, so it works through your own signed-in Goodreads session,
  ideally a Chrome container you sign in to once. See
  [Configuration → Goodreads](docs/configuration.md#goodreads).

- **BookOrbit can connect with an API key instead of a password.** BookOrbit 3.8 added
  API keys; paste one into your BookOrbit account settings in BookBridge and it is used in
  place of the username and password, with no login or token refresh. This makes BookOrbit
  installs that sign in only through OIDC/SSO (`DISABLE_LOCAL_AUTH=true`) work with
  BookBridge. Give the key **Write** access plus Download, Upload, Delete books and Manage
  libraries; the Test button reports which BookOrbit account the key belongs to (#482).

- **A Display page for the New interface, and more ways to show your Library.** Open
  **Display** from the account menu (Classic readers find it there too). Changes save as you
  make them, follow you to every device and show in a live preview built from your own books.
  - **Theme:** Day, Night or Follow device (the default); the Day/Night button in the sidebar
    changes the same setting.
  - **Library style:** Cards, Face-out shelves, Spine shelves or List. Face-out stands every cover
    on a shelf with its title and author below (three per shelf on phones), and Select works on it
    like on Cards. Shelves can match the theme or use a Wood, Dark or Plain finish.
  - **Book covers:** five cover sizes (three books per phone row by default) and separate
    switches for progress, the finished tick, the format strip, rating stars, and title and author.
  - **Current book on series stacks**, in both interfaces. This option moved here from My
    Integrations; saved choices carry over.
  - Switching between Classic and New also moved here, out of the navigation bar.

- **The New Library shows your current book in a hero card.** Above the Library controls, one
  card shows the most recently synced book in progress: its cover, where and when it last moved
  ("Listening on BookOrbit · 29m ago"), the series and number, a star rating, the percentage with
  time or pages left and an estimated finish date, and one progress bar that marks where each of
  your other apps is. Under Display → Layout → Hero content you can add a two-line synopsis, book stats
  (listening and reading side by side) and your reading streak. Phones show a compact card with
  the percentage, time left and rating. Turn it off under Display → Behaviour. Classic is
  unchanged.

- **Remove several books at once from the Classic library.** Select books and delete them
  together, with the same ownership checks as removing one.

- **CTC alignment jobs show progress during the model pass.** The Job Queue advances from 10% to
  90% as QuartzNet or MMS works through the audio, and from 91% to 95% during the
  post-transcript upgrade. Contributed by [@hnrydvd](https://github.com/hnrydvd) in #587.

### Changed

- **The documentation site and README are redesigned.** The docs site opens on a new home page
  with screenshots and a quick install, and adds a "How a new book gets synced" walkthrough, a
  Settings tour, a Supported apps page and a page for each part of the app (Library, Discover,
  Processing, Display, Stats, KOReader devices and getting a missing book), under a regrouped
  menu. The README is shorter, with a feature grid and screenshots.

- **The New Library is one continuous grid.** The In progress, Not started and Finished sections
  are gone. Cards, shelves and List share one collection with every series volume shown once,
  sorted by reading status by default (in progress first, then not started, then finished, most
  recent sync first in each). Search, Filter, Sort and Select sit on one toolbar row on desktop
  and tablets and two rows on phones. Saved Status sort preferences carry over.

- **The New Library header is easier to scan.** The book count shows once beside the title,
  with compact **Matches to review**, a Processing link, and **Needs attention** for failed or
  out-of-sync books only, which can filter the affected books. Format, Author and Series filters
  and the type-to-filter field stay visible on phones.

- **Spines and covers in the New Library look more like your books.** Each spine carries the
  edge of its cover's art (or its main colour), its thickness follows the book's length, and
  shelves have depth and shadow in both themes. Books you're partway through stand face-out
  with their progress, finished books get a gold tick, and hovering a spine shows its full
  title. Covers fill their empty space with the book's own colour, the last-synced and
  out-of-sync icons stay visible without hovering, and each book's rating shows as one star
  figure beside the author.

- **The New Library is lighter and faster.** Cards and series previews use reduced copies of
  each cover (about 86% less to download); the original artwork is never changed. An idle
  Library tab checks for running jobs every 30 seconds instead of every 5, and a tab in the
  background makes no requests. The first page load after a restart no longer waits for the
  out-of-sync checks, and a BookOrbit book list that is due a refresh is refreshed in the
  background. The book window loads a thumbnail cover, the app icon is 42 KB instead of 1 MB,
  and Discover's JSON is compressed.

- **BookOrbit audiobook tracks are read straight from a verified shared mount.** When BookOrbit
  supplies a track path that resolves inside `AUDIOBOOKS_DIR` with a matching name, file ID and
  size, BookBridge reads the original file instead of downloading a copy. Anything unverified
  uses the download cache as before, and a job whose original changes mid-run retries instead
  of saving timings from changed audio.

- **KOReader statistics reach BookOrbit with their original device identity.** Raw page events
  go to BookOrbit's own endpoint, so direct plugin uploads and BridgeSync uploads share one event
  identity, and retries never duplicate them. This needs matching BookOrbit KOReader credentials.
  BookOrbit ebook movement no longer creates estimated local sessions.
  Contributed by [@monkeCode](https://github.com/monkeCode) in #598.

- **Cache Cleanup previews instead of deleting.** The old action could mistake BookOrbit cache
  folders for unused ones. Both Settings interfaces now offer **Review Inactive Cache**, which
  reports protected, unverified and possibly unused storage separately. Deleting from it is off
  until BookBridge can guarantee that no running job owns a folder.

- **Changing a password signs that account out everywhere else.** Only the browser where you
  made the change stays signed in. Everyone signs in once after updating.

### Fixed

- **A finished book stays finished in Grimmory, KOReader and your other ebook apps.**
  The end of an ebook and the end of its audiobook rarely line up, so BookBridge wrote the
  audiobook's end back as about 98% of the ebook; Grimmory moved the book back to Reading, the
  Kobo kept it in progress, and BookOrbit audiobooks flipped back to re-reading. With *Propagate
  Completion* on, the 100% write was also undone a few minutes later. An app that is already
  finished is now left alone while the leading app is finished too. (#609, #610)

- **A reader left open at an old page no longer pulls a finished book back.** If a Kobo or
  other KOReader device sent its old position after you finished the book elsewhere, and
  BookBridge could only place that position by percentage, it rewound your other apps. It now
  needs you to actually keep reading from there.

- **A KOReader copy that is behind the book can no longer pull it back** (#592). One page turn
  on an older copy could take the book back to where that copy was. A device now has to have
  been sent the book's current position before its pushes can move the book back; a deliberate
  rewind still works. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #592.

- **KoSync keeps an approved rewind when you continue reading, including on another copy of
  the book** (#599). Contributed by [@jucor](https://github.com/jucor) in #600.

- **Short reading sessions in KOReader sync again in long books.** A few pages in a long novel
  can be under the 0.5% threshold but past the 2,000-character backstop, and that backstop
  never fired for KOReader. KOReader progress now syncs after about 2,000 characters, and page
  turns add up across pushes.

- **A failed update to one app is retried instead of left behind.** If writing your position to
  an app failed (for example a brief Audiobookshelf outage), that app stayed at the old spot
  until you read again. BookBridge now retries up to five times, while the app with your latest
  position would still lead. One app returning a broken reply no longer stops every other book
  from syncing.

- **A re-aligned book uses its new map straight away**, instead of possibly serving the old
  positions until the next restart.

- **The KoSync server rejects positions and document hashes it can't use.** A percentage outside
  0–1 (for example `45` instead of `0.45`) was saved as your position, and a text percentage or a
  malformed request caused a server error; these now get a clear "invalid" reply and nothing is
  saved. A hash that isn't exactly 32 hex digits no longer starts a library-wide search.
  Contributed by [@chemicalsno](https://github.com/chemicalsno) in #591.

- **Books keep syncing after you rename them in Calibre or CWA.** Editing a book's title or
  author renames its EPUB, and the bridge lost the file ("Could not locate or download locator
  target EPUB" every cycle) until you matched the book again. It now follows the Calibre book to
  its new name, including when the library is mounted twice.
  Contributed by [@chemicalsno](https://github.com/chemicalsno) in #589.

- **A book downloaded in KOReader from CWA's or Storyteller's catalog finds its progress in
  filename mode** (#590). BookBridge now also matches the title and authors inside the EPUB.
  Contributed by [@chemicalsno](https://github.com/chemicalsno) in #590.

- **Readium reading positions resolve when chapter filenames are URL-encoded**, so readers such
  as AudioBooth no longer fall back to a whole-book percentage.
  Contributed by [@josephyancey](https://github.com/josephyancey) in #594.

- **CWA sync no longer re-downloads every book on every poll.** With more than eight books linked
  to Calibre-Web-Automated, each pass fetched every book's Kobo file again, which could freeze
  CWA. Unchanged bookmarks now reuse the last position. (#593)

- **Linking an audiobook to an ebook you had already added no longer breaks the book later.**
  The book later failed with "library item no longer exists", and re-matching didn't help.
  Affected books are repaired on upgrade. (#597)

- **BookOrbit audiobooks with unmeasured files no longer jump to the last file.** When BookOrbit
  has no duration for some files of a multi-file audiobook, BookBridge skips that audiobook with a
  warning until a BookOrbit library scan measures them. (#601)

- **BookOrbit audio writes recover after a library scan changes the audiobook.** Every write
  failed with `status=412` until a restart; BookBridge now picks up the new layout on the next
  sync. (#602)

- **Regenerating a BookOrbit read-along works when the old copy is still attached.** BookBridge
  uploads the new edition beside the old one and never deletes the old copy or its reading
  history. If BookOrbit keeps using the old copy, the job tells you to make the new file the
  book's primary file in BookOrbit.

- **BridgeSync no longer deletes books from your e-reader when the server briefly can't find
  them.** If the library folder or BookOrbit was unavailable while the device list was built,
  devices with "delete removed books" on deleted those books with their position and highlights.
  BridgeSync also no longer overwrites a KOReader collection you made yourself with a server
  shelf of the same name, keeps the existing copy if a move to a new filename fails, and cleans up
  downloads cut off by a power loss. Update the BridgeSync plugin to 0.9.12.

- **BridgeSync reading stats sync uses KOReader's real statistics database.** A stray
  `statistics.sqlite` next to `statistics.sqlite3` no longer makes Sync Reading Stats fail with
  `no such table: book`. Update the BridgeSync plugin to 0.9.12.
  Contributed by [@jeffhammett](https://github.com/jeffhammett) in #603.

- **One reader's KOReader session upload no longer erases another reader's reading history**
  when both read the same book within a few minutes of each other.

- **Unread endnotes no longer send an in-order book to the slow Whisper path** (#604). A
  back-matter chapter the narrator never reads could look like out-of-order narration; such a
  match now counts as not found.

- **A transcription stuck on short downloaded audio recovers on its own.** BookBridge now throws
  away cached audio that is shorter than the library's runtime and downloads it again.

- **The AI alignment checks work with thinking models such as qwen3**, which used up the whole
  answer budget thinking and returned nothing. Contributed by
  [@eschatus](https://github.com/eschatus) in #605.

- **Extracting covers from large read-aloud EPUBs no longer loads their embedded narration**, and
  existing artwork survives a failed extraction.
  Contributed by [@monkeCode](https://github.com/monkeCode) in #595.

- **Read-along and transcript work is steadier under load.** Overlapping read-along work no
  longer runs out of database connections, a read-along's final clip no longer raises a false
  short-overlay warning, and parallel Storyteller transcript imports no longer remove each
  other's files.

- **Suggestions no longer miss BookOrbit ebooks whose file name differs from their title**, and
  readers who are not admins get BookOrbit ebooks in their Suggestions scan too (#586). A file
  disappearing mid-scan or an unavailable `/books` mount no longer drops other books.

- **"Clear stale suggestions" no longer erases your "Never suggest" list.** It removes only
  pending suggestions for books that aren't in your library.

- **Test on a Settings integration page in the New interface uses your saved account** instead of
  reporting "Missing URL, username, or password" (#584).

- **PDFs are no longer passed into EPUB parsing during sync.**

- **Forge & Match adds the book to the reader's own Audiobookshelf collection name**, not the
  admin's.

- **Telegram alerts with a `<` in them arrive again.** Alerts are now plain text and cut to
  Telegram's length limit.

- **Wrong passwords from one person no longer lock everyone else out of sign-in.** Behind a
  reverse proxy every visitor looked like the proxy; if your proxy is listed under **Trusted
  proxy addresses**, each visitor is now counted separately.

- **Your Audiobookshelf API key no longer shows up in logs.** A failed cover or audio download
  could write the full URL, key included, to the logs, Telegram, Processing and diagnostics.
  Covers now send the key in a header, and any `token=` value in a logged URL is redacted.

- **Closed the last place in the Classic dashboard where a crafted book id from an external
  server could run script in your browser.**

## [7.13.0] - 2026-11-10

### Added

- **The New interface (beta) gives BookBridge a fresh look while keeping Classic available.** Switch
  interfaces immediately: choose **New interface** beside the Classic account menu, or use
  **Classic | New** above the user menu in New (also in the phone account menu). The page reopens in
  your chosen interface without a Save step, and Classic stays the default. New has a redesigned
  Library with Covers, Spines and List, Discover, a book drawer, search with Ctrl K (or ⌘K on Mac),
  day and night themes, and phone navigation. A strip on each Library cover shows where the book is
  linked (ebook, audiobook, read-along, KOReader) and lights the app that led its last sync; on a
  touch screen it stays visible, and tapping an icon shows that app's position. Library cards show
  your progress on the cover (a percentage badge and a thin line, or a check once finished), with the
  author under the title; books you haven't started show none. The book window shows your current
  audiobook chapter (#428) for Audiobookshelf, BookOrbit and Grimmory audiobooks that carry chapter
  information: its title, where it falls in the book (for example 18 of 32) and how far into it you are.

- **Suggestions is now Discover, with three tabs: Pairs, Ebook Only and Search, open to every reader.**
  Each reader sees only their own scans, suggestions, ignores and queue, and when several readers
  scan, the scans run one at a time.
  - **Pairs** keeps the audiobook/ebook matching, candidate review and Batch Match Queue.
  - **Ebook Only** lists ebooks the last scan found no qualifying audiobook for, dated "as of" that
    scan, with Find audiobook (opens Search with the ebook already chosen), Create ebook-only (or Add
    to your library, when another reader already added the same ebook), Hide for now and a saved
    Ignore you can undo.
  - Both tabs group books by series (collapsed, numbered in series order, with an Other / No Series
    group; switch to a flat list any time), and have search, series, source, status and sort filters
    that each tab remembers separately. Ticking a series selects every exact match in it; review
    matches are never selected that way. A scan that could not read every source says the results
    may be incomplete instead of presenting them as final, and opening a tab never starts a scan.
  - **Search replaces Add Book.** Search your libraries by title, author or file name, pick the
    audiobook (or none, for an ebook by itself), then the ebook, a Storyteller title or Audio only,
    and add it to the Batch Match Queue, which now also offers Create Storyteller Edition Only and a
    read-along EPUB for BookOrbit audiobooks. Reader Documents moved there too, and old Add Book links
    open it. The server's own ebook folder is listed for admins only.
  - **Ignore local files in Suggestions** is a new admin setting, off by default. Enable it to leave
    locally scanned files out of Pairs and Ebook Only on the next Scan Library while keeping ebooks
    from your library services.

- **Device API for reader apps** (#579). An app that pairs an ebook with its audiobook can now
  find a book by its Grimmory or BookOrbit id, download a word map (when each matched word is
  spoken, and exactly where that word sits in the EPUB) to highlight words as the narrator
  reads them or switch between listening and reading at the same word, and ask BookBridge to
  sync one book right away. Apps sign in with the reader's KOSync username and password and
  only see that reader's matched books. See **Device API** in the docs. Contributed by
  [@adam-fox](https://github.com/adam-fox) in #579.

- **EPUB/audio transcription pre-flight measurements** (#528). Before a full Whisper fallback,
  BookBridge counts the EPUB's words and divides by the audiobook's catalog duration, and
  **Processing** (Classic and New) shows the result below the job. Once five of your books
  have been measured and passed the content check, it also shows how the new book compares
  with them, for example "2.01× your library median · your library: 7,000–8,000 across 5
  books", so an omnibus paired with one narrated volume stands out before the long run ends.
  It is a measurement, not a verdict: work never pauses, **Dismiss** only hides the advisory,
  and the final content-match check still refuses real mismatches. Chapter comparison and audio
  sampling are not included yet.

### Changed

- **Stats is now open to every reader** for their own reading and listening activity.

### Fixed

- **A book downloaded from CWA in KOReader now matches even if you never added it to
  BookBridge** (#582). CWA's checksum history already recognised a fresh CWA download, but
  only for books BookBridge had mapped, so a new book downloaded through KOReader's OPDS
  catalog stayed unmatched until you added it by hand. Now the hash leads to the book's EPUB
  in your Calibre library, and the usual auto-discovery runs on your first forward sync:
  it links to an existing mapping of that book, auto-maps or suggests an audiobook, or
  creates an ebook-only mapping with CWA as the ebook source. If you accept a suggested match
  instead, the book gets CWA as its ebook source on your next sync. A different file with the
  same name elsewhere in your library is never mistaken for the book. The Calibre library must
  be set in `CALIBRE_LIBRARY_PATH` and sit under `BOOKS_DIR` or `EXTRA_EBOOK_DIRS`.
- **Forced alignment no longer over-subscribes a CPU-limited container** (#580). QuartzNet
  used up to 8 threads based on the host's core count, so a container capped with `cpus: 4`
  ran 8 threads on 4 CPUs' worth of time and was throttled. It now uses the CPUs the
  container can actually use (still at most 8), and the model-load log line names the
  count. The new `ALIGN_THREADS` environment variable overrides it, including above 8; a
  change needs a restart. Contributed by [@eschatus](https://github.com/eschatus) in #580.
- **BookOrbit ebooks you have not opened yet receive their first synced position.** Current
  BookOrbit servers reject the older progress route BookBridge used for a never-started ebook
  ("BookOrbit ebook update failed: 403"), so the ebook stayed at 0% while the audiobook moved on.
  BookBridge now sends that first position through BookOrbit's reading-progress API, the same
  route it already used for books with saved progress. Older BookOrbit servers without that API
  still use the older route.
- **Hardcover progress syncs again for a matched book that is missing from your Hardcover
  library.** If the book never made it onto your Hardcover shelf, or was removed there, BookBridge
  skipped its progress on every sync ("get_user_book returned None"). When Hardcover confirms the
  book isn't in your library, BookBridge now adds it back as Want to Read and syncs the progress;
  a failed or rate-limited lookup changes nothing.
- **Ebook details are read from EPUBs whose navigation page has no table of contents.** Such books
  failed with "Could not read EPUB metadata ... list index out of range", so Hardcover and
  StoryGraph matching got no title or ISBN for them. They now read normally.
- **Read-along EPUBs now build for books saved with Windows line endings.** About one EPUB in ten
  stores its text with Windows (CRLF) line endings, and BookBridge refused to build a read-along
  edition for every one of them ("could not map original XHTML for spine item"). They now build
  normally.
- **Adding a book to an Audiobookshelf collection it is already in no longer reports a failure.**
  Audiobookshelf answers a repeated add with "Book already in collection", and BookBridge now treats
  that as done.
- **Books land in the right Audiobookshelf collection when two libraries share a collection name.**
  Adding a single book used the first collection with that name on the server, even one in another
  library, so the add failed; removing a book could miss it the same way. Both now use the
  collection in the book's own library.
- **Diagnostics reports no longer include your ebook file names.** Stored ebook file names, and file
  paths containing apostrophes, are now scrubbed from diagnostics, including tracebacks and recent
  log lines.
- **Removing a background job while it runs no longer brings it back.** A progress update for a job
  that was just deleted is dropped instead of recreating it or updating a different job.
- **One reader's automatic matching no longer changes another reader's book.** A shelf watch or a
  KoSync device opening a new ebook could re-point an audiobook someone else had already matched, and
  reset it for re-alignment. Now a different pairing is left alone, and the same pairing just adds the
  book to the second reader's library.

## [7.12.0] - 2026-11-02

### Added

- **The interface is available in Russian** (#516). Each reader picks a language on their Account page. The
  Library, Settings, integration fields, buttons, dialogs and statistics follow it, and any text without a
  translation stays in English. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #567, #570,
  #571 and #572.
- **A book your KOReader device syncs finds its Audiobookshelf copy on its own** (#576). With **Sync with
  Audiobookshelf's own ebook reader** on, a new EPUB that is the same file (same name and size) as an
  Audiobookshelf book's ebook is linked to that book and keeps its position in step with Audiobookshelf's reader.
  A file that fits more than one book is left alone.

### Changed

- **Settings are reorganized, and most changes apply without a restart.** The sidebar is grouped by purpose
  (**Services**, **Reading & Sync**, **Library & Matching**, **Alignment**, **AI**, **Server**, **Maintenance** and
  **Users**), settings are described in plain words, search covers every tab, and **Different from defaults** lists
  what you have changed, each with a reset link. A setting marked **restart** still restarts BookBridge when you
  save it, and the Save bar says so first.
- **One setting per choice instead of one per app.** How often apps are checked, how often highlights sync, the
  "Up Next" shelf and the wait before posting progress to Hardcover and StoryGraph each apply to every app you use.
  Apps you had set differently keep their values until you change that setting. **Find shelves** lists the
  collections in every library app, not only Grimmory.
- **Each reader sets their own reading preferences** under **My Integrations → Reading preferences**: sharing
  highlights, reading status and History between KOReader devices, protection from an out-of-date device,
  finishing a book everywhere, Audiobookshelf reading checkpoints, counting Storyteller as listening time, and the
  Library's series view. Each starts at **Server default**.
- **More options are in Settings instead of environment variables only**: identifying books a KOReader device
  opens that BookBridge doesn't know yet, the Storyteller collection for synced books, combining KOReader
  statistics across devices, and the Whisper.cpp server timeout.
- **A book you start reading in BookOrbit is matched to its audiobook on its own when the match is certain.** With
  **Auto-match books you start reading in BookOrbit** on, a Continue Reading book whose audiobook scores 95 or
  higher is linked straight away. Weaker matches still wait for you in Suggestions.

### Fixed

- **Audiobooks and ebooks are matched more reliably** on the Suggestions page, Up Next and Continue Reading.
  Letter case, "(Unabridged)", accents, "&" or "and", a leading "The", a missing author, and a subtitle such as
  "Stories" or "A Novel" no longer lower a correct match. A different volume of a series, a similar title by
  another author, or the same words in a different order is no longer offered as a sure match, and AI re-ranking
  no longer pulls an exact match below 100. When two audiobooks tie, BookBridge asks you instead of picking one.
- **"Add all exact" adds only matches nobody needs to check.** It skips ties, files on disk that aren't library
  entries, other editions, authors it couldn't confirm and series volumes that share a title, and BookBridge checks
  again when you press it. A skipped card says **Manual choice** with the reason, and each card notes what decided
  its score.
- **The Suggestions page shows a scan's progress until it finishes**, including the local-AI step, instead of
  showing "No scan results yet" while it runs. Pressing a scan button again joins the running scan.
- **Suggestions from your listening progress skip ebooks by someone else.**
- **Review on an Up Next or Continue Reading suggestion opens with the right books selected**, and approving a
  different book from the same library no longer takes the shelved book off Up Next.
- **A book you put on BookOrbit's Up Next finds an audiobook you added shortly before.**
- **Suggestions no longer offer the wrong volume of a series titled "Series: Book N"**, and a book Audiobookshelf
  lists in several series is matched by its numbered one. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #563 and #564.
- **A book found from a reader's KOReader device belongs to that reader** (#575) instead of the first admin, and
  the search for it uses the reader's own logins.
- **BookBridge starts with a `DATA_DIR` other than `/data`** (#573). `DATA_DIR` is now set only in the environment.
  The "no ebook source" startup warning names your real books folder (#574).
- **BookBridge no longer overwrites a page you just turned to in BookOrbit** (BookOrbit 3.6 or newer).
- **A brief BookOrbit hiccup no longer sends a book to slow Whisper transcription.** Audio downloads now retry
  before giving up.
- **Storyteller listening shows as one Audiobookshelf session per sitting** (#566).
- **The stats page's listening books add up to its total when you use Audiobookshelf.** Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #560.
- **KOReader positions are better protected.** A device replaying an old position no longer rewinds your other
  apps, a few pages read right after a sync are no longer rewound, a book you removed no longer comes back on its
  own from a stale report, and a book no longer takes over another book's KOReader hash.
- **Matching a BookOrbit or Grimmory audiobook links Hardcover and StoryGraph automatically**, as the other ways
  of matching do.
- **The content-match guard no longer refuses correct pairings scored by OpenAI embeddings** (#556).
- **The English-only CTC aligner recognizes text written in other alphabets**, so a mostly Russian book quoting a
  few English words isn't taken for English. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #569.

## [7.11.0] - 2026-10-26

### Added

- **Job Queue page** (#529) in the top navigation: see which books are waiting, processing or recently finished, including requested read-along EPUBs. Move staged Add Book items and books waiting for alignment up, down or to the top before processing starts. Alignment order is saved across restarts; books already processing can't be reordered, and you can only move your own books.
- **Optional reading checkpoints in Audiobookshelf's listening history.** With **Save reading checkpoints in ABS listening history** on (Audiobookshelf card in Settings → Integrations, off by default), ebook reading that moves the audiobook forward adds one second of listening time, so ABS keeps an entry you can go back to. It labels reading as listening and adds slightly to ABS listening stats. Contributed by [@rafjaf](https://github.com/rafjaf) in #530.
- **Storyteller-only libraries link both EPUB editions to the same reading progress** (#519). BookBridge registers the original EPUB's KoSync hash and, when needed, the full read-aloud EPUB's hash, without changing the book's existing KoSync text. An hourly check notices re-alignment and keeps old hashes valid. Each reader can also turn on **Automatically link aligned Storyteller books** in their Storyteller integration (off by default): the hourly check links aligned books it can match with confidence, skips ambiguous ones, retries a declined book after a week or after it is re-aligned, and works for up to ten minutes per pass, so a large library is linked within the first hour or two.
- **Use a read-along's own timings instead of forced alignment when they check out** (#553). A new option under forced alignment (off by default) checks a Storyteller or StoryAlign EPUB's timings for places where they lose sync with the audio. Timings that pass become the book's map without running forced alignment, which can take hours of CPU on a long book; timings that fail are aligned as usual. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #553.
- **Generate read-along EPUBs for books auto-matched to a BookOrbit audiobook** (#524), whether the BookOrbit collection watch (BookOrbit card in Settings → Integrations) or Suggestions auto-match (Settings → Features) made the match. Both are off by default. The Suggestions queue also has an **Also generate read-along EPUBs** box for the BookOrbit audiobooks you match from it.
- **BridgeSync is listed in KOReader plugin stores** (#547). Find and install it from a store such as [Storefront](https://github.com/ultimatejimmy/storefront.koplugin) on the device itself. The store copy is the stable release's plugin; once installed, BridgeSync still offers its own updates from your BookBridge server.
- **Groundwork for a translated interface** (#516). Page text is ready for translation, and readers will be able to pick a language on their Account page once a translation ships. None is included yet, so the interface stays in English. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #520, #536, #538, #546 and #551.

### Fixed

- **Readers using the same EPUB get the exact position** (#523). When KOReader or Grimmory led, BookBridge rebuilt the position by searching for its text, which could land later in the book, and saved that to the other readers. A reader on the same file now gets the leader's exact XPath or CFI; other editions still use text matching. **Show position** also uses the service that last led instead of the one updated most recently.
- **KOReader reading reaches the audiobook when the two percentages happen to match but sit at different places in the book** (#531), as with an ebook that has long endnotes or an appendix the audiobook doesn't read out. Instant sync now also compares the two positions in audiobook time, so reading ahead is no longer held back until the percentages drift apart. Contributed by [@nmackler](https://github.com/nmackler) in #532.
- **Audiobookshelf instant sync connects when the server address starts with `api`**, such as `https://api.example.com`. The listener mangled those addresses and never connected, while scheduled sync kept working.
- **Multi-user installs skip a sync or poll round when the list of readers or a reader's books can't be read**, for example during a brief "database is locked" error. That round used to run with the admin's integrations across every book; the next round now runs normally.
- **Books whose saved filename includes their library folder sync again.** A mapping saved as 'Folder/Book.epub' was refused when BookBridge looked the file up, so the book's KOReader positions stopped converting. That exact path is now found inside your library folders, and a saved name can't reach a file outside them.
- **BridgeSync downloads managed books with filename hashing** (#554). With KoSync set to hash by filename, every download failed BridgeSync's file check and was retried on every sync. Progress from those books also links to the right book, because BookBridge matches the name the book has on your device. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #554.
- **KOReader reading time is kept after a book's match is removed.** A device that still had the book kept uploading its reading sessions, BookBridge turned them down, and after five tries the device dropped them. Sessions for a book you already have reading history for are now recorded under it, with its title.
- **Read-alongs with audio split into several files are accepted** (#545). Each file's timings start at zero, and BookBridge placed them on the audiobook from its chapters; a wrong placement made the timings end early, so the book was rejected. BookBridge now records each file's length when it caches the EPUB and checks both placements against the timings. A read-along cached before this update still relies on the chapters until its cached copy is downloaded again. Read-alongs BookBridge generates record their file lengths too, so they can be imported back. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #545.
- **Read-along timings no longer start up to 43 seconds late** (#544). Some read-alongs nest each word inside the next one, so a sentence's first words took a later word's time. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #544.
- **Long sentences in a read-along keep their own timings** (#552). Clips that split a sentence were joined and their words spread evenly, placing positions in the middle up to 14 seconds off. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #552.
- **Read-along timings load much faster for long chapters** (#543): one long book went from about three minutes to three seconds. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #543.
- **Remap keeps complete transcripts with hyphenated words or numbers** (#527). Whisper sometimes splits a hyphenated word or a number such as "$1,700" across timed words, or times a word slightly past its segment; those transcripts failed the check, so Remap deleted them and transcribed the book again.
- **An interrupted Whisper transcription resumes instead of starting over** (#540). On resume, parts short enough to skip splitting were not found, so a multi-file audiobook looked too short, was rejected, and lost every finished chunk. Resume now finds every cached part, and a rejected cache costs a re-download rather than the transcript.
- **The content-match guard no longer miscounts books with hyphenation hints** (#526). Invisible soft hyphens, common in Russian EPUBs, split words in two, so a correct pairing could look like a different book and be refused.
- **Local File suggestions can auto-match** (#507). Auto-match couldn't compute a Local File's KoSync hash, so it skipped every Local File match. It now hashes the file itself, as manual matching does. Files it can't hash, and hashes already used by another audiobook or reader, stay in Suggestions for review. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #507.
- **Suggestions tell series volumes, editions and edited Calibre metadata apart** (#541). Matching reads Calibre's live metadata database, series numbering and edition credits, and keeps distinctive titles when two libraries number volumes differently. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #541.
- **Suggestions offer BookOrbit as the ebook source for books whose file isn't named 'Title - Author'** (#549). A full Suggestions scan matched BookOrbit's books to files on the shared library by filename, so a book stored as 'Author - Series 15 - Title.epub' (or with a subtitle or a moved 'The') was offered only as a Local File. BookBridge now also matches the title inside the ebook's own metadata.
- **Hidden library folders no longer supply Local File search or suggestion results** (#539). Calibre's trash and hidden snapshot or sync folders are ignored; books already mapped from them keep working. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #539.
- **The stats heatmap shows the last 12 months and earlier years** (#548). It no longer goes blank on January 1, opens on the current week on a narrow screen, keeps its month labels in step with the weeks, and shows each day on its own date in time zones ahead of UTC. Stepping the yearly recap back a year shows that year on the heatmap. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #548.
- **The yearly recap counts the audiobooks you finished** (#550). Listening counted every book you had ever listened to, and Combined left audiobooks out. Both now count the audiobooks you finished that year (as Audiobookshelf marks them, or from BookBridge's own listening sessions when you listen without Audiobookshelf, such as in BookOrbit), a book finished as both ebook and audiobook counts once, and finish dates no longer show a day late in time zones behind UTC. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #550.
- **Storyteller books added without an ebook file keep their title** (#519). Choosing only a Storyteller book in Add Book saved it as "Ebook". New ones use the Storyteller title, and books already named "Ebook" are renamed on the next hourly Storyteller check.
- **Finishing a book on a Kobo synced through Grimmory finishes it everywhere** (#537). The finish was read as the start of the book, and BookBridge wrote the audiobook's position back over it, so the audiobook was never marked finished. Kobo positions from Grimmory also land inside their chapter instead of snapping back to its start. A finish that was already overwritten isn't recovered: sync it again from the Kobo, or mark the book finished in Audiobookshelf.
- **Grimmory highlights select the correct text** (#535). Highlights spanning italics, links or other inline formatting no longer point at the wrong part of a paragraph when synced between KOReader and Grimmory. Highlights synced before this update may still be in the wrong place in Grimmory; editing one in KOReader sends it again at the right place. Don't delete them in Grimmory to fix them: that also deletes them from your device.
- **The `latest` image no longer shows a permanent "update available" banner.** The 7.10.0 `latest` image could report its version as "latest", so the dashboard always offered an update.
- **A book's detail in Stats lists its listening sessions** (#555). Each audiobook session now shows with its date and progress, and the book's listening session count and average session length count audiobook listening only, not reading. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #555.
- **KOReader reading sessions reach the right book with filename hashing** (#557). For a book added outside Bridge Sync, BridgeSync sent its sessions under the content hash, which BookBridge doesn't link in that mode, so they were never matched. Needs BridgeSync 0.9.10. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #557.
- **Books you copied to KOReader yourself link to their BookBridge book with filename hashing** (#558). BridgeSync now reports each copy's content and filename hashes, so reading statistics, statuses and highlights from a copy BookBridge never served reach the right book, including copies whose filename names a co-author. A book's unopened copies also take its reading status. Needs BridgeSync 0.9.10. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #558.
- **Reading statistics, statuses and highlights from BridgeSync downloads link with filename hashing** (#559). KOReader names a book by its content hash for these even with filename hashing, and BookBridge now links that hash too. Contributed by [@chemicalsno](https://github.com/chemicalsno) in #559.
- **BridgeSync keeps older Calibre-Web Automated books up to date.** Books matched from CWA before the fix for #427 store their title instead of CWA's book number, and refreshing BridgeSync's copy of them failed every six hours, so the copy never picked up changes. BookBridge now finds the book by its title, the same way sync already did.
- **Quieter logs when browsing and matching.** Pages that show many BookOrbit covers no longer log hundreds of "Connection pool is full" warnings, and the covers are cached by your browser for five minutes. Matching a BookOrbit, Grimmory or ebook-only book to Hardcover or StoryGraph no longer logs an Audiobookshelf warning for a book that was never in Audiobookshelf.

## [7.10.0] - 2026-10-15

### Added

- Fill the Stats page's Listening section from BookBridge's own listening sessions
  (BookOrbit, Grimmory) when you don't use Audiobookshelf: daily totals, heatmap,
  recent sessions and the yearly recap. Audiobookshelf users keep its numbers.
  Deleting a book mapping now keeps its reading and listening history, so finished
  books you remove still count in Stats.
- Local Whisper language override and opt-in non-speech filtering (VAD), with
  per-chunk language and script-mismatch diagnostics (#504). VAD is off by default.
- Token-authenticated admin API to create readers and save their integrations
  from a script, off unless the environment-only `ADMIN_API_TOKEN` is set to a
  random string of at least 32 characters. It manages readers only, protects admin
  accounts, validates settings, saves account and integration changes atomically,
  and limits bad tokens. Responses identify integrations switched off server-wide.
  Deleting a reader removes scoped data, retains the shared catalog, and never
  reuses their account number. Disabling a reader stops sync and their ABS listener;
  re-enabling restores shared books. Unicode usernames match regardless of case,
  and changing Readest credentials clears the old session. Contributed by
  [@splitsec2](https://github.com/splitsec2) in #494 and #517.
- Link CBZ comics as ebook-only books, keeping them out of manual, bulk and
  automatic audiobook matching and alignment (#459).
- Optionally filter KOReader downloads to matched books on selected Grimmory
  shelves. Unverifiable ownership or malformed membership data withholds the
  manifest instead of presenting an empty library (#464).
- Defer optional Grimmory shelf additions until a fine-grained alignment is
  ready, with an optional Shelf Owner for shared shelves. Ebook-only books are
  shelved immediately; removal keeps using the account that added the book even
  if alignment waiting is later switched off (#471).
- Scan for suggestions on a schedule as the primary admin. Full rescans can follow a
  cron schedule (Settings → Features → Scheduled full refresh); an existing weekly
  day and time carries over. Contributed by [@benjitobz](https://github.com/benjitobz)
  in #472 and #488.
- Share automatic ebook matches across users. Re-enabling an account restores its
  catalog, including books that account previously removed (#473).
- Reconcile Audiobookshelf collections with the configured mappings (#474).
- Optionally mirror Grimmory KoSync logins while preserving manually managed
  credentials; credential rotation saves together so a failure can be retried
  without leaving a partial login (#475).
- Set how long BookBridge waits for Storyteller's book list in Settings →
  Storyteller → Library Timeout, for large libraries or slow servers. Failed
  searches report the error, and searches reuse the downloaded library (#483).

### Changed

- Prefer ebooks already mounted in the configured library, with cache and provider fallback
  when no safe mounted file is available. Directory links cannot escape configured
  roots, and lookup continues past missing directories or stale handles (#470).
- Full sync cycles fetch Audiobookshelf progress and unrestricted item access in
  bulk, skip built-in KoSync reads for linked books without progress, and reuse
  database snapshots and one client-fetch worker pool. This reduces idle-cycle
  work while preserving per-user access checks and individual-read fallbacks.
  Contributed by [@nmackler](https://github.com/nmackler) in #491, #492, and #493
  for #490.
- Read Local File suggestion titles and authors from Calibre or EPUB metadata and the
  filename, scoring whichever reading fits best, so an "Author - Title" filename or a
  placeholder title no longer misses. Co-authors listed with commas each match,
  "Surname, Given" credits read correctly, translator, narrator and illustrator
  credits are ignored, and an editor counts when no author is credited. One unreadable
  EPUB no longer stops the whole scan. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #499.
- Suggestions match an audiobook to an ebook whose title differs only by a subtitle,
  using the Audiobookshelf subtitle when there is one. A match found only by dropping
  the subtitle scores below the default auto-keep and auto-match cutoffs, so a bare
  series title can't link the wrong volume unverified. Contributed by
  [@benjitobz](https://github.com/benjitobz) in #487.

### Fixed

- Stop readers from changing or removing each other's books when matching. On a
  multi-user install, matching could fold another reader's book into yours, taking
  their progress with it, or point their book at a different ebook. A reader can now
  only change books in their own library; matching a book someone else already set up
  with the same ebook just adds it to your library, and anything that would change it
  is refused with a message to ask an admin. Admins work as before.
- Harden KoSync sign-in for servers reachable from the internet. KOReader's login and
  register buttons now share the limit on wrong passwords that already protected
  syncing, so they can no longer be used to guess a reader's password without limit.
  Behind a reverse proxy or tunnel, the limit can follow each reader's real address
  (set **Trusted proxy addresses** under KOSync → Advanced), so a stranger's wrong
  guesses no longer lock a reader's own devices out. The split-port KoSync server
  now refuses request bodies over 8 MB, and keys are compared in constant time.
- Map a book added to the BookOrbit watch shelf to its own audiobook when the same
  BookOrbit entry has audio files, instead of creating an ebook-only entry when
  the book was added recently (#515).
- Keep syncing audiobook progress to KOReader in books whose chapters wrap
  paragraphs in a `<span>`; the generated position no longer points at a
  paragraph that doesn't exist, which made the update get skipped (#514).
- Show Audiobookshelf listening stats from the signed-in user's own Audiobookshelf
  account, and keep each admin's cached stats separate (#508).
- Skip adding books to an Audiobookshelf collection when the collection name is
  blank, instead of asking Audiobookshelf to create a collection with no name.
- Report repeated diagnostics warnings that differ only by a JSON request ID or a
  memory address as one finding instead of one per occurrence.
- Keep empty lists in KOReader plugin uploads (reading statuses, device logs,
  reading statistics) encoded as JSON arrays, so the server accepts them and the
  device still pulls merged statuses.
- Follow a user's current Audiobookshelf key in their instant-sync listener. A key
  saved on the integrations page or through the admin API now reconnects a running
  listener or starts one for an account that had none, instead of retrying the old
  key until the next restart. Saving an unrelated integration leaves the socket
  connected.
  Contributed by [@splitsec2](https://github.com/splitsec2) in #518.
- Replace your library's book titles in diagnostics reports even where a log line
  names a book without quoting it, as the opt-in screen promises.
  Contributed by [@splitsec2](https://github.com/splitsec2) in #513.
- Recover provable legacy CWA input failures from the retained EPUB and a matching,
  complete word-timed transcript, without downloading audio or transcribing again.
  Recovery stays bound to the approved pairing across retries and restarts and
  commits alignment, backup, activation and completion together. A changed pairing,
  map, job or document owner leaves newer state untouched; incomplete or
  contradictory timings require manual review. Reader progress and history remain
  intact (#509, #510).
- Preserve the existing BookOrbit read-along when a replacement upload encounters
  a filename conflict. Identical-content uploads still count as delivered.
- Avoid matching a bare CWA title to a subtitle-qualified volume, and apply token
  redaction and failure cooldown to CWA connection checks.
- Withhold device manifests when reader ownership cannot be verified. Resolve
  KOReader's unindexed `DocFragment` locators for single-spine EPUBs while retaining
  the same-file cross-hash comparison guards.
- Record internal KoSync pushes for the authenticated reader so another reader's
  device update cannot erase their position. Contributed by
  [@benjitobz](https://github.com/benjitobz) in #512; retain the guarded comparison
  across hashes of the same cached EPUB.
- Honor explicitly mapped CWA ebooks from cache or by exact Calibre ID, and
  retry normalized CWA searches without selecting unrelated or ambiguous books
  (#509, #511).
- Skip companion PDFs and other non-EPUB ABS attachments during ebook acquisition.
  Reject unreadable ebook input before locking a KoSync hash or starting audio
  transcription, with a persistent error that preserves completed transcripts
  (#510).
- Compare KoSync text positions across hashes identified as the same cached EPUB,
  avoiding repeated percentage-scale rollback loops. Unknown copies and different
  original/forged files keep percentage fallback to protect reading progress (#502).
- Keep completed transcripts after alignment failure and reuse valid word timings
  on Remap. Content-match refusals show token counts, regional overlap and a
  neutral explanation on the dashboard, without weakening the guard (#503).
- Restore the settings unsaved-change count and leave-page warning when edits are
  undone, including changes made through shelf pickers (#506).
- BridgeSync initializes and repairs each closed book's saved checksum when syncing
  reading status, preventing KOReader from sending a new book's progress under the
  previous book's ID. Positions and highlights are retained. Managed-book rename,
  deletion, and replacement use KOReader's metadata APIs, including centralized
  storage, instead of an incorrect `.epub.sdr` path. Re-download plugin **0.9.9**
  and sync reading stats with affected books closed to repair their identities.
- Show the real Calibre-Web and Kavita logos in the Library header and on the dashboard,
  and fix the Kavita settings section's expand arrow. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #501.
- Resolve KOReader filename hashes when Calibre reorders title and author, with
  per-user matching and ambiguity guards; refresh filesystem hashes after changing
  the hash method, keeping both methods' hashes so devices on either setting still
  match. A newly matched copy can't drag your saved position back. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #497 and #500.
- A mapped book that KoSync has no position for gets one: once your other services
  agree, or the next time one of them moves, their position is written to KoSync. It
  never replaces a position a device already stored and never picks the leader, and
  the original KoSync server's empty reply counts as "no position" too. Contributed by
  [@chemicalsno](https://github.com/chemicalsno) in #498.
- **Read-along highlights cover the whole sentence.** A sentence with italics, bold,
  a link, a drop cap, small caps or a page marker inside it was only partly
  highlighted, up to one sentence in ten in some books. Pages the narrator never
  reads (copyright notices, newsletter sign-ups, acknowledgments, about the author)
  no longer get a highlight that races through them in a second or two. Regenerate
  a read-along to pick up both fixes.
- **Forced alignment stays on time to the end of the book.** Some audiobook files,
  often ones stitched together from separately encoded chapters, mark more time
  than their audio holds at each chapter join. The aligner skipped those gaps, so
  timings drifted early through the book: a read-along's highlight ran more than a
  second ahead of the narrator by the last chapter, and minutes ahead in a few badly
  built files. Re-align an affected book, then regenerate its read-along.
- Ebooks with no Audiobookshelf item no longer stop syncing when ABS Ebook Sync
  is on. BookBridge sent their progress to an Audiobookshelf item that didn't
  exist, then marked the book 'error' as a stale mapping. Books that use
  Grimmory or BookOrbit audiobooks had the same problem. Re-match any book
  already showing the error once after updating (#486).
- Normal sync cycles check for stored alignment maps without loading them;
  recovery still validates a map before completing an unfinished job (#484, #485).
- BookFusion uploads link the reader API ID used by progress endpoints, including
  EPUBs without author metadata. Existing invalid links can be repaired with
  `scripts/repair_bookfusion_user_api_ids.py --user-id USER --abs-id BOOK`;
  add `--apply` to save changes (#478, #480).
- KOReader copies downloaded from CWA sync on first open. CWA embeds metadata on
  download, so the device's hash differs from the matched file; BookBridge now looks
  unknown hashes up in CWA's checksum history when `CALIBRE_LIBRARY_PATH` is set (#302).
- CWA search and UUID lookup tolerate bare HTML line breaks in Calibre-Web's
  XHTML review content while retaining strict metadata and XML security checks (#477).
- BookFusion duplicate uploads now accept author objects as well as strings while
  preserving exact title and author matching.
- KoSync discovery skips unavailable document hashes and continues scanning for
  a valid match without attempting to persist a null hash.
- Concurrent credential saves preserve encryption and user isolation, and
  Grimmory cache updates recover when a competing operation removes the row.
- Save dashboard account changes atomically and always keep an active admin, even
  during concurrent updates. The primary admin can no longer be deleted, and
  deleting an account disconnects its Audiobookshelf listener (#494).
- Log once per reader when KoSync receives device progress while the integration
  is switched off server-wide, so a device that still reports success no longer
  leaves the stopped cross-service sync unexplained. Contributed by
  [@splitsec2](https://github.com/splitsec2) in #517.

## [7.9.0] - 2026-10-05

### Added

- **Books you start reading in BookOrbit get matched automatically.** Turn on
  **Auto-match books you start reading in BookOrbit** on the BookOrbit card
  (Settings → Integrations; off by default). Once you're past 1% of an ebook the
  bridge hasn't matched, it looks for the audiobook: a match lands in Suggestions
  for you to confirm, and a book with no audiobook is added as ebook-only so its
  progress syncs.

- **Show each series as the book you're reading (#449).** With **Show each series as
  the book you're reading** on (Settings → Features → Series Display, off by
  default), a series on the Library is one card: the full card of the book you are
  on — the one in progress, or the next unread one — with the series name and
  author, how many are finished and the other books listed along its bottom. Click
  that strip to open the rest of the series below it. The card keeps that book's
  per-service progress while the series is closed. Finished series keep their usual
  card.

### Changed

- **Read-alongs can preserve the audiobook's audio quality.** Set Read-Along Audio
  Bitrate to `source` to reuse a single AAC LC audiobook without another lossy
  encode. Other formats and multi-file audiobooks use 64 kbps mono AAC. Numeric
  bitrate choices and the 32k default remain available. Regenerate existing
  read-alongs to apply the setting.

- **Mounted Audiobookshelf audio avoids a duplicate download (#455).** If an ABS
  track exists inside the configured Audiobooks Directory and its size matches
  ABS metadata, BookBridge uses it for CTC or transcription. Unavailable or
  mismatched tracks keep the existing download and stream fallback.

- **StoryGraph defaults to page progress (#458).** When the matched edition has
  a page count, BookBridge sends an estimated page and selects Pages in
  StoryGraph. Books without a page count continue to sync by percentage. EPUB
  and audiobook positions do not identify an exact print page.

- **Library cards pack together instead of lining up in rows.** Each card keeps its
  own height and the next one sits directly under it, so short cards no longer stretch
  to match a tall neighbour and no gaps open up below them. Opening a series, or a
  book's reading position, moves only the cards beneath it.

### Fixed

- **Hardcover and StoryGraph are no longer called every sync cycle for books they
  can't update (#468).** When a tracker couldn't take a post (for example, a book
  with no Hardcover match), BookBridge retried on every sync cycle, even with
  nothing being read. One unmatched book could use hundreds of Hardcover API
  requests a night. Failed posts now retry after 15 minutes, then wait twice as
  long each time, up to every 6 hours. New reading progress still gets posted
  after the usual cooldown. Hardcover also detects a re-read of a finished book
  again: starting the book over opens a new read once you're 2% further in.

- **Forced alignment no longer stalls on noisy FFmpeg decode errors (#467).**
  QuartzNet streams audio while capturing decoder errors in a temporary file,
  preventing a full stderr pipe from blocking the job. Decode failures retain
  their error details. After updating and restarting, retry affected jobs;
  existing reading progress needs no repair.

- **CWA Kobo sync finds books whose audiobook title differs from Calibre's
  (#462).** A CWA book could be skipped every cycle with "Could not unambiguously
  resolve … to a single book" when its audiobook title carried a subtitle,
  edition tag, "(Unabridged)" or a translated title that Calibre's catalog
  title doesn't have. The bridge now also searches CWA for the title stored in
  the ebook file itself and for the audiobook title without its decoration.
  The exact Calibre book is still chosen by its id, so a broader search can't
  bind progress to a different book.

- **Russian and other non-Latin books are no longer refused by the Content-Match
  Guard (#460).** The guard only recognised Latin letters, so a Russian book was
  compared on its page numbers and stray markup and every correct pairing failed
  at a few percent. It now reads words in any alphabet and ignores accent
  differences such as `ё`/`е`. Chinese, Japanese and Thai, which don't put spaces
  between words, are no longer judged by this check. English books score the
  same or slightly higher than before.

- **Built-in KoSync works with an empty server URL (#456).** When KoSync is
  enabled, the sync client now connects to the built-in server on port 5757 (or
  `KOSYNC_PORT` in split-port mode) without requiring a Settings page save or an
  explicit `KOSYNC_SERVER`. Explicit external URLs still work.

- **Add Book ebook cards show the full title.** Long titles now wrap instead of
  hiding their ending, so volumes with the same opening words can be told apart
  on a phone.

- **Add Book finds editions whose titles differ only in punctuation.** A quoted
  ebook title and its unquoted audiobook title now appear together when you
  search for either spelling. Long-title searches use a short shared phrase
  and check the full title before showing matches, so other volumes stay out
  of a specific volume's results.

- **CTC alignment can use Audiobookshelf audio (#455).** When forced alignment is
  enabled, BookBridge now caches ABS tracks locally so CTC can read them. A failed
  track download still leaves the stream available for transcription, and download
  logs no longer expose the stream token.

- **BridgeSync book downloads no longer time out on network-mounted libraries
  (#454).** Books whose ebook the bridge fetched from Audiobookshelf were looked
  for across the whole library twice before the bridge checked its own copy. On
  an SMB/CIFS or NFS share that took longer than KOReader waits for a download
  to start, so the downloads failed with `Request interrupted: wantread`. They
  now start at once.

- **Positions no longer jump back to near the start of some books.** In EPUBs
  that put quotation marks in their own formatting, a position read from
  KOReader, BookOrbit, Grimmory or the ABS reader could be matched to an
  earlier line of dialogue — or to the title page — so the other apps were
  sent to the wrong place (or the sync was skipped).

- **Dismissed Up Next suggestions no longer come back after the daily re-scan.**
  Once you dismiss a match suggestion, it stays dismissed — the periodic re-scan
  used to resurrect it.

## [7.8.0] - 2026-09-25

### Added

- **See what's new after an upgrade.** The first time you open the Library after
  BookBridge is updated, a banner says which version you are now on, links to its
  release notes and shows anything you need to do, such as updating the KOReader
  plugin. Dismiss it, or open the notes, and it does not come back until the next
  update. Every user sees it once; development builds don't show it.

- **Read-along EPUBs for BookOrbit, built by BookBridge — no Storyteller needed.**
  BookBridge can now turn a matched audiobook and ebook into a read-along EPUB: the
  book with its narration built in, highlighting each sentence as it is read. It uses
  the book's own alignment, so no Storyteller server is involved, and it is delivered
  straight into the book's BookOrbit audiobook folder, where it plays with highlighting
  in both the BookOrbit app and the web reader, including Safari on iPhone and iPad.
  Tick **Also generate a read-along EPUB for BookOrbit** when you match a book and it
  is built as soon as the book's alignment finishes, or use **Create read-along EPUB**
  from the book's menu on the dashboard at any time; progress shows step by step.
  EPUB 2 books are converted automatically, a book that already carries narration is
  left as it is, and a failed rebuild keeps the previous read-along. A blue headphones
  pill marks books with a finished read-along, beside the CTC pill, which moved under
  the ratings. Needs BookOrbit as the audiobook source; **Read-Along Audio Bitrate**
  (default 32k) sets the size of the embedded audio. When BookBridge cannot write to
  BookOrbit's folder itself (different mount paths, or the ebook and audiobook kept in
  one library folder), it uploads the read-along through BookOrbit instead, within
  BookOrbit's maximum upload size.

- **Forced alignment is now a regular, recommended option, and runs on any CPU.**
  Settings now offers a plain choice: **Use forced alignment (recommended)**, which
  aligns each audiobook directly against its ebook's text word by word, or leave it
  off to always use transcription. It used to be an experimental option that needed
  the multi-gigabyte `-ctc` image and, in practice, an NVIDIA GPU. The new model,
  QuartzNet, runs on the CPU through a component every image already includes, and
  it finds each chapter in the audio itself, so long books no longer wait for a
  Whisper transcript: a 22-hour audiobook aligns in about 7 minutes, a 39-hour one
  in about 15. Tested against 15 existing books, it matched the previous alignment
  on 11 (98-99% of words within half a second), fixed one whose old alignment was up
  to 2 hours off, and sent the two it could not follow to transcription on its own:
  one narrated out of chapter order, one whose audiobook retells the text instead of
  reading it. QuartzNet only understands English, so books in other languages use
  transcription automatically. The model is downloaded once on first use (77 MB);
  if that download fails, point **QuartzNet model file** (under **Advanced — forced
  alignment model**) at a copy you already have. It is on by default for new
  installs; existing installs keep their current choice.

- **Recently-read books can now be shared between your devices.** KOReader writes its
  History only when you open a book *on that device*, so a book you read on the Kobo
  never appeared in the Kindle's History — and anything built from it, like a "Recent"
  shelf, stayed empty there even though progress, status and reading stats had all
  synced. Your devices already exchange the underlying reading events; this files them
  into History too, so recently-read means recently-read *by you*, not *on this device*.
  **Off by default** — it changes what History means — and switched on with **Share
  recently-read books between devices** under Settings → KOReader / KoSync. Bounded so a
  first sync cannot bury your real history: only books already on the device, nothing
  read more than 30 days ago, and at most 25 per sync. Requires the updated **BridgeSync
  0.9.6** plugin on each device.

- **A part-read book now shows as in progress on your readers too.** The bridge counts a
  book as in progress from your reading *position*, but KOReader's "reading" is a separate
  flag it only writes through its own book-status screen — so a book you opened and dipped
  into showed as in progress on the dashboard and as untouched on every device. The bridge
  now supplies that status from the position it already tracks. It only ever fills a gap:
  a book you deliberately marked finished or abandoned keeps that, because opening a book
  says less than a decision you made about it. Books barely opened are ignored, using the
  same 1% floor the reading-tracker updates already apply.

- **Finishing a book anywhere now marks it finished on your KOReader devices.** When the
  bridge decides a book is complete — whether you reached the end in BookOrbit, ABS,
  Grimmory, CWA or Storyteller — your readers are told, and the book shows as finished in
  the file browser instead of sitting at "in progress" forever. This rides the completion
  the bridge already works out during a normal sync, so there is nothing new to poll and
  nothing to turn on per service. It is deliberately independent of the existing
  "propagate completion" setting: telling your readers a book is done is a different
  decision from pushing 100% into every other service, and wanting the first should not
  require accepting the second.

- **Clearing a book's progress now also clears its status on your readers.** Clearing
  progress reset every service to the beginning but left the book showing as finished in
  KOReader, which made the clear look like it had not worked — and clearing is usually
  what you do just before re-reading something. The book now goes back to unread on your
  devices too. Only the status is removed: a rating or note you wrote stays, and a book
  your device has never opened is left alone rather than given a sidecar just to say
  nothing.

- **A book you start on one KOReader device now shows as in progress on the others.**
  Reading status — in progress, finished, abandoned — lived only in the sidecar file
  on whichever device you set it on. Nothing carried it anywhere: progress sync moves
  your *position*, and the reading-stats sync has no place to put a status. So a book
  you finished on the Kobo still looked untouched on the Kindle, and one you started
  on the Kindle showed up as new everywhere else. Your devices now share status
  through the bridge, including for books that were delivered to a device but never
  opened there — those get their status without you having to open them first. When
  two devices disagree, the one whose status changed most recently wins, and
  "finished" settles a same-day tie so reopening a book cannot quietly un-finish it.
  Your reading position is untouched by this: only the status is shared, never how far
  through you are. On by default; turn it off with **Sync reading status between
  devices** under Settings → KOReader / KoSync. Requires the updated **BridgeSync
  0.9.6** plugin on each device.
  *Note:* after a sync writes statuses or reading history, the bridge tells the rest
  of KOReader that book metadata changed, so the file browser — and shelf plugins
  that listen for that — drop their caches and redraw instead of needing a restart.

- **The device you are reading on can win over the furthest one (#215).** When one
  book is linked to more than one reader file, the furthest position has always won —
  which means a device you have not opened in weeks can keep pulling you forward on
  the device you are actually reading, every time it syncs, indefinitely. That device
  can now win instead, but only once it has proved itself: several page turns in a
  row, moving forward, from that same device. A single reading is never enough, so
  simply opening a stale reader still cannot move you, and with no proof the furthest
  position wins exactly as before. New setting **When two KOReader devices disagree**
  under Settings → KOReader / KoSync → Advanced cross-device progress. It ships on
  **Watch and log only**, which records the choice it would have made without changing
  anything your readers receive.

### Fixed

- **A missing CWA ebook is no longer re-downloaded as the wrong book (#448).**
  When a cached CWA ebook had to be fetched again, BookBridge searched CWA for the
  book's ID number as text and accepted the only result, even when that result was a
  different book whose title happened to contain those digits (an ISBN, for
  example). Several audiobooks could end up aligned against one unrelated ebook. It
  now only accepts the book with that exact ID, and otherwise fetches it directly by
  ID. If you were affected, delete the duplicate `cwa_*.epub` files in
  `/data/epub_cache` (they share an identical checksum) and re-align those books.

- **Reading on in Storyteller after listening no longer snaps you back to the
  audiobook position (#447).** When you switched from listening in
  Audiobookshelf to reading in Storyteller, each sync mistook your first few
  pages of reading for BookBridge's own update and put Storyteller back where the
  audiobook stopped. That kept happening until you had read about 1% of the book
  in one go or restarted BookBridge. BookBridge now recognises its own
  Storyteller updates by the exact timestamp it sent with them, so any newer
  Storyteller position is treated as your reading, however small the move.

- **Registering from KOReader or Readest no longer pretends to succeed (#446).**
  Tapping "Register" against BookBridge's built-in sync server always reported
  success without creating anything, so the device then failed every login with no
  explanation. BookBridge sets up sync accounts in its own settings, so "Register"
  now only succeeds for an account that already exists there, and otherwise shows a
  message pointing you to **My Account → My Integrations** to set a KoSync username
  and password and then use **Login**.

- **EPUBs that style part of a word (e.g. "bionic reading" bold formatting)
  extract correctly.** Some EPUBs render a few letters of each word in bold to
  help reading speed. BookBridge's text extraction previously read these as
  separate words with an extra space injected mid-word (`<b>Th</b>e` became
  "Th e" instead of "The"), which could break audiobook alignment and position
  syncing for affected books. Word boundaries are now preserved without changing
  anything for ordinary books. Contributed by
  [@mehalter](https://github.com/mehalter) in #445.

- **Synced ebook positions land in the right place.** When progress from an
  audiobook was sent to an ebook reader, the position could land in the previous
  paragraph (KOReader and CFI-based readers alike), and a position that fell on a
  "* * *" scene break jumped back to the start of the chapter, which could be tens
  of thousands of words. A line repeated elsewhere in a chapter could also resolve
  to its first copy. Positions now resolve to the right paragraph. Positions read
  from Storyteller and the Audiobookshelf ebook reader also no longer land about a
  sentence early.

- **BookBridge and BookOrbit 3.0 no longer both write a read-along book.** BookOrbit
  3.0.0 added its own sync that keeps one entry's audiobook and EPUB in step, for entries
  holding an EPUB 3 with media overlays plus audio of matching length — and it runs off
  the same endpoints BookBridge writes to. On a book whose audio and text are the *same*
  BookOrbit entry, each side would answer the other's write and the position could drift.
  BookBridge now recognises when BookOrbit has a book in hand, writes only the ebook side,
  and treats the audio position as BookOrbit's mirror of that write rather than as
  somewhere you moved to. Books whose audio and text live in separate BookOrbit entries —
  the usual arrangement — are untouched. A new **BookOrbit → Read-Along Sync** setting can
  instead switch BookOrbit's per-book sync off so BookBridge drives both sides. Note that
  BookOrbit's own default for a qualifying book is **on**.

- **BookOrbit progress now reads and writes the same primary ebook when a book
  contains multiple ebook formats (#443).** A secondary KEPUB listed before the
  primary EPUB could receive every update while the EPUB stayed at its old
  position, causing repeated syncs. Cached ebook selection now respects the
  primary file, and writes use the same resolver as reads.

- **Going back on a second reader now sticks, once you carry on reading.** Going back
  in a book on one KOReader device while another device sat further ahead could never
  work: the first report was rejected for being behind, and because it was rejected it
  was never remembered either — so the reading you did afterwards, which is exactly
  what proves a rewind deliberate, could never add up to anything. Every page you
  turned was discarded and your reader was pulled forward again. What a device reports
  is now remembered whether or not it is accepted, so reading on from the new spot
  proves the move as it was always meant to. Opening a stale reader and leaving it
  alone still cannot move your position — that takes one report, and one report is
  never enough.

- **A second KOReader device no longer vouches for the first one's rewind.** Deciding
  whether a backward jump was deliberate means checking that the reader carried on
  reading from the new spot. Both devices' reports were being read as one sequence, so
  a second device simply reporting where it already sat could supply that evidence and
  make a stale jump look intentional. Each device's own reading is now judged on its
  own.

- **A BookOrbit or Grimmory audiobook you have not started no longer stops syncing
  for its book.** An unstarted audiobook reported no position at all, and the sync cycle
  crashed on it every time it compared positions, so nothing synced for that book
  until you pressed play. It is now treated as sitting at the start.

- **Grimmory shelf-watch no longer retries a book with no ID on every scan.** A shelf
  entry without an ID was read as a book literally called "None", so every scan
  tried to download it and logged a failure, forever. Entries without an ID are now
  skipped.

- **Readest no longer loses your position when a book was only just added.** When a
  book had just arrived in Readest but its library entry had not caught up yet,
  BookBridge uploaded the file a second time and sent a record that cleared your
  reading position in Readest. It now checks Readest's storage first and leaves a
  book that is already there alone until its entry appears.

- **The suggested KOReader sync address uses the port you actually browse on.** The
  **Connect a KOReader device** card on your account page always suggested port
  5757, so on the documented `8080:5757` setup KOReader was pointed at a port nothing
  publishes and failed with "Unknown server error". It now suggests the address in
  your browser unless a separate KoSync port is configured.

## [7.7.0] - 2026-09-15

Deliberate rewinds now stick, alignment can handle editions whose sections appear in
different orders, and alignment maps can be scored, remapped, and restored. The
dashboard gains author and series filters and sorts, while reading sessions are
recorded as the continuous stretches they actually were. Downloads, fixed-page comic
sync, and BridgeSync behavior on memory-constrained readers are substantially safer.

This release runs database migrations automatically and ships BridgeSync **0.6.10**.

### Added

- **Go back in one app and have it stick (#215).** If you fall asleep to the audiobook
  and then go back in your reader to where you actually drifted off, that position used to
  be wiped out on the next sync: the app that was furthest ahead always won, so your
  audiobook dragged your reader forward again. BookBridge now recognises a deliberate
  rewind and lets it win. It does not take your word for it from a single reading — one
  backward position could just as easily be an app reporting something stale — it waits
  until that app shows you actually *reading on* from the new spot, which is what tells a
  real rewind apart from a glitch. Controlled by **Honor a Deliberate Rewind** under
  Settings → Sync, on by default. This is separate from *furthest wins*, which protects
  you from a different device pulling you backwards; you no longer have to give that up to
  have your own rewinds respected.

  The same reasoning protects you in the other direction. If an app reports a position that
  suddenly jumps backwards and then goes quiet — which happens when a player reports a stale
  position — BookBridge no longer pushes that straight out to everything else. It waits a few
  minutes to see whether you are actually reading or listening from there. If you are, it
  follows you; if the app simply stays quiet, the position is accepted anyway, so a book is
  never left stuck.

- **Catch a wrong ebook/audiobook pairing without needing an LLM (#426).** BookBridge
  already refused to align content that clearly didn't match, but that check ran only
  when Ollama was configured and reachable — so on most installs it never ran at all,
  and a book matched to the wrong audio was quietly given a map that synced nonsense
  positions. There is now a direct check that needs no AI service: it measures how much
  of the ebook's actual wording turns up in the transcript, and refuses the alignment
  when almost none of it does. It also runs when Ollama is configured but *down*, so an
  outage no longer silently leaves you unguarded. Tunable under Settings →
  Transcription (**Content-Match Guard**, **Content-Match Min Overlap**); the default
  threshold was calibrated against 28 real book/transcript pairs, where correct pairings
  scored 0.30–0.85 and a different book scores near zero. On the developer's own library
  this check would have caught eight mismatched pairings, including an audiobook matched
  to the wrong volume of its own series.

- **Align an ebook whose sections are in a different order from the audiobook (#426).**
  Collections and omnibuses sometimes store their parts in a different order from the
  narration. Enable the experimental **Segmented Alignment Maps** setting and remap the
  affected book to fit those sections independently and follow the resulting segmented
  map as playback moves between them, instead of discarding every match that breaks the
  EPUB's spine order. Alignment Health reports any section it still cannot place rather
  than quietly publishing a misleading map. Normally ordered books are unaffected.

- **Alignment quality, in Settings → Alignment Health (#426).** Every map now carries a
  0–1 quality score, built from how evenly it paces against the audio, how large its
  biggest guessed-through gap is, and how densely it anchors. Poor maps are now listed
  for re-alignment next to the pre-LLM and linear ones, so a badly broken map is no
  longer reported as healthy just because it was built the normal way. Scores fill in
  for existing books a few at a time as you open the page.

- **Restore the previous alignment map (#426).** Each alignment already kept a backup of
  the map it replaced, but nothing could reach it. A **Restore previous** button now sits
  beside each book in Alignment Health.

- **See which books already use CTC alignment (#426).** A small CTC badge appears
  beside the card's sync time. Its reset menu shows a disabled **Already using CTC**
  action, while **Clear position** stays available. Both update on the dashboard's
  normal refresh when an alignment finishes.

- **Keep word-level audio timing during alignment (#426).** Built-in Whisper and
  compatible HTTP servers now supply word timestamps, and Storyteller re-alignment
  retains its existing word timing. Audio-part offsets and transcript caches preserve
  those timestamps through to EPUB matching. Segment-only transcripts keep their
  existing fallback. Existing books need fresh transcription/re-alignment to benefit.

- **Optional CTC forced alignment (#426).** A new alignment backend aligns the
  audiobook **directly against the ebook text** (Meta's MMS model via torchaudio),
  instead of transcribing the audio and matching the transcript back. That removes two
  approximations — invented per-word timings and sparse n-gram anchors — for denser,
  more accurate positions on char-precise readers (BookOrbit, ABS ebook, Grimmory).
  It's **opt-in, and not included in any published image**: torch/torchaudio are large,
  so *Use CTC forced alignment* under Settings → Transcription only takes effect on a
  self-built <code>-ctc</code> image (<code>INSTALL_CTC=true</code>). On the standard and
  <code>-cuda</code> images the setting is inert and the Whisper/lexical pipeline runs
  exactly as before. It also effectively needs an NVIDIA GPU — on CPU it is workable
  only for short books. Where it does run, CTC becomes the preferred backend with
  Whisper/lexical as the automatic fallback, and existing books adopt it via **Remap**.

  Books of any length are handled by aligning in chapter-sized pieces; large unspoken
  passages inside a book are detected and set aside rather than being given narration
  time they never had; and a rebuilt map must be at least as good as the one it
  replaces before it is kept — the previous map is saved either way, so a remap can be
  undone.

- **"Remap" a book's audio alignment from the dashboard (#426).** The Clear-Progress
  button on each book is now a small menu with two choices: **Clear position** (the old
  behaviour — reset progress everywhere) and **Remap alignment**, which rebuilds only
  the audio↔ebook map, leaving your reading position untouched. Remap picks the best
  backend automatically: an older, estimated map is rebuilt with word-level timing (its
  cached transcript is dropped so it re-transcribes with word timestamps), and a map
  that is already word-accurate is left alone. It runs through the normal rebuild queue.

- **Sort your library by author or by series.** The dashboard could sort by title,
  progress, status, last sync, date added and rating — but not by who wrote a book or
  where it sits in a series. Both are now in the Sort by menu. Series sort puts each
  series in reading order and keeps standalone books together at the end, so a
  flattened library reads the way you would actually work through it.

- **The Series and Author lists narrow to what you can actually pick.** With a few
  hundred authors and a hundred-odd series, most entries in those menus were dead ends
  under whatever else you had selected. Each list now shows only what is still
  reachable given your other choices, with a count beside it — pick a format and the
  author list drops to the authors who have books in it. Your own current choice always
  stays visible so you can undo it, even when it has stopped matching anything, and
  choosing an author never collapses the author list to that one author. The Format
  menu is left alone, and typing in the search box does not disturb the lists.

- **Filter the dashboard to a single author.** An Author filter lists every author in
  your library by name, plus **No Author** for anything BookBridge could not work one
  out for. It stacks with the format and series filters, so "everything by this author,
  in this series, that has audio" is three quick choices.

- **A book count in the filter bar.** The end of the controls bar now tells you how
  many books you are looking at — "48 books" normally, and "12 of 48 books" as soon as
  a filter or a search narrows it down, so you can see at a glance how much a filter
  actually cut. Grouping does not change the number: a series counts as the books
  inside it, whether it is stacked into one card or not.

- **Filter the dashboard to a single series.** A new Series filter sits beside the
  format filter and lists every series in your library by name, plus **No Series** for
  everything that isn't part of one. The two filters work together rather than
  replacing each other, so "audiobook-only, and only this series" is now one choice
  each — something the old single dropdown could not express. A series you own just one
  volume of is listed like any other.

### Fixed

- **Keep BookOrbit audiobook polling working after its playback API update.**
  BookOrbit's new audiobook reader replaced the old per-book audio-progress route
  with revisioned playback state and manifest asset IDs. BookBridge now reads and
  writes that contract, uses the manifest timeline for multi-file audiobooks, and
  retains compatibility with older BookOrbit releases.

- **Audiobookshelf clients see when another reader finishes a book (#433).**
  Completion now travels through Audiobookshelf's playback-session event path, so
  official and third-party clients that subscribe to session updates refresh without
  waiting for a poll. A completion propagated from reading adds no listening time.
  Contributed by [@Kyomorie](https://github.com/Kyomorie) in #433.

- **Calibre-Web Automated progress stays attached to the book you selected (#427).**
  BookBridge now stores the numeric ID from CWA's download link, resolves older
  mappings through title and filename hints, and accepts only an exact ID or slug
  match. An ambiguous search result is skipped instead of writing one book's progress
  onto another, and a corrected mapping can recover without restarting BookBridge.

- **KoSync timestamps mean UTC regardless of the container timezone (#438).**
  Older timezone-naive timestamps were interpreted as local time on non-UTC hosts,
  skewing freshness checks and the timestamp returned to readers. They are now
  converted explicitly as UTC. Contributed by
  [@grandson965](https://github.com/grandson965) in #438.

- **Actively read series appear under In Progress (#432).** With Group series on,
  a series containing any partially read volume now appears under In Progress.
  Completed volumes remain accessible under Finished, and switching grouping off
  places each book in its own progress section without duplicate cards. The collapse
  control also stays beside its series heading. (#430)

- **Show Grimmory ebook covers through its book media endpoint (#435).** Ebook
  covers use the book ID rather than the audiobook file-cover route. Contributed by
  [@grandson965](https://github.com/grandson965) in #435.
- **Keep Grimmory reads, writes, and cached books tied to the selected ID (#437).**
  Ambiguous or refused legacy mappings stop without guessing another book. Renames
  preserve the original cache filename, including older mappings where it was unset.
  Contributed by [@grandson965](https://github.com/grandson965) in #437.
- **Keep a reader's position when a sync only rounds it backward (#434).** A newer
  bridge write no longer overrides an older, further-ahead device position merely
  because it is newer. Only a corroborated rewind can retire positions reported
  before that rewind. Intentional rewinds still stick, including when XPath ordering
  is enabled, and later ordinary syncs keep the original rewind cutoff.

- **Keep CBZ page progress consistent between Grimmory and KoSync.** Fixed-page
  positions now travel as explicit page numbers rather than fake EPUB locators,
  use KOReader's page-count semantics (including its bundled MuPDF WebP support),
  never invent page 1 for non-zero progress, and preserve adjacent page turns even
  just after a bridge write. Unconfirmed Grimmory writes no longer hide concurrent
  reader progress. Unsupported comic archives and Kavita retain their existing
  behavior. Contributed by [@grandson965](https://github.com/grandson965) in #436.

- **Prepare KOReader's download list when books are matched.** After a bridge
  restart, catalog changes now start the manifest worker for installs that have
  used device sync, instead of waiting for KOReader to connect. Rapid matches
  share one background worker; a match arriving during a build queues another
  pass. The refreshed list is available once the build finishes.

- **Books with a malformed EPUB manifest now parse instead of failing.** Some EPUBs
  list a file in their manifest (e.g. an Adobe `page-template.xpgt`) that isn't actually
  in the archive, which aborted parsing of the whole book — so it couldn't be matched,
  aligned, or synced. BookBridge now parses a repaired copy with the missing manifest
  entries dropped, and the book's text extracts normally.

- **Recover from incomplete BookOrbit audiobook downloads.** Downloads are written
  to temporary files and checked against the response size before becoming usable.
  Cached tracks are also checked against BookOrbit's file size and re-downloaded
  when incomplete, preventing repeated mapping failures on the same partial audio.

- **An interrupted download no longer destroys the copy you already had.** Every
  book and audiobook transfer — Audiobookshelf, Calibre-Web Automated, Grimmory,
  BookOrbit, Storyteller and the transcription inputs — is now written beside its
  destination and only put in place once the whole file has arrived and been
  checked. A dropped connection, an empty reply, a short stream or a server error
  page leaves the previous file exactly as it was instead of overwriting it with
  something unusable, and no half-finished file is left behind for the next run to
  pick up. Storyteller's ReadAloud EPUB is additionally opened and checksummed
  before it is accepted. Downloads from servers that compress their responses are
  no longer mistaken for truncated ones.

- **Matching a BookOrbit or Grimmory audiobook now fills in its series right away.**
  Those matches saved the mapping without looking up the book's series, so it wouldn't
  group into its series card on the dashboard until you ran the series backfill by hand.
  The match now resolves series from the owning library the same way the backfill and
  the other match paths already do — no manual backfill needed.

- **A book that fails to download no longer takes the copy you already had with it.**
  BridgeSync replaced a book on your reader by deleting the old file first and moving
  the new one into place afterwards. If the download had produced nothing, or the move
  failed, you were left with no book at all — and with the reading position sidecar
  beside it gone too. The downloaded file is now checked for size and contents before
  anything on the device is touched, and only replaces the book you have once it is
  known good. A download that arrives missing, empty, the wrong size, or with the wrong
  contents is discarded and simply retried on the next sync, with your existing copy
  and its progress still sitting there. Files still named in the current manifest are
  preserved when a match receives a new internal ID. Requires the updated
  **BridgeSync 0.6.10** plugin on the device.

- **Two things touching the Storyteller cache at once no longer empty it.**
  BookBridge keeps a slim, narration-free copy of a Storyteller book to work reading
  positions out from. Every caller wrote that copy through the same two temporary
  filenames, so a re-strip and a download running together — or two of either — could
  pull the file out from under one another, leaving `FileNotFoundError` in the log and
  no cached copy. Each operation now works in its own private staging folder and swaps
  the finished book into place in one step, and one that fails leaves the last good
  cached copy exactly where it was instead of deleting it.

- **Matching the same audiobook twice at once no longer fails with a database error.**
  Two matches for one book arriving together — a batch match overlapping a manual one,
  or two people matching in a multi-user install — could both find the book absent and
  both try to create it, and the second one died with
  `UNIQUE constraint failed: books.abs_id`. The second match now adopts the entry the
  first one created instead of failing. The original creator keeps the book, and it
  lands in both people's libraries.

- **Grimmory highlight sync no longer retries the same highlight forever.**
  When a highlight already existed on Grimmory but BookBridge had no record of its id —
  after a restore, or when Grimmory's own reader had created it — BookBridge tried to
  create it again on every cycle, Grimmory refused the duplicate, and the highlight
  stayed unsynced indefinitely. BookBridge now looks for a highlight already sitting at
  the same place in the same book and adopts it, syncing its note and colour onto it
  rather than making a second one. A refusal it cannot match to an existing highlight is
  still left pending rather than assumed away, and nothing on Grimmory is deleted.

- **A Storyteller book that has not been narrated yet is reported as such instead of
  erroring.** Asking for the read-along copy of a book Storyteller had not finished
  processing crashed the download with an internal error and logged it as a failure.
  BookBridge now reports the book as not available yet and moves on, so it picks the
  book up on its own once Storyteller has produced the narration.

- **Cancelling a transcription no longer logs it as a failure.** Deleting a match while
  its audiobook was being transcribed did stop the work, but the clean stop was recorded
  as `Transcription failed` with a full traceback, which made an ordinary cancellation
  look like a bug in the diagnostics.

- **A continuous listen is now one reading session instead of dozens (#429).**
  A 45-minute audiobook stretch used to land in Grimmory and BookOrbit as ~40
  separate 60-second sessions, with gaps and overlaps between them, because a
  session was written every time progress synced and its length was measured in
  book position rather than time spent. Sessions now accumulate until you stop
  reading, finish the book, or hit a four-hour boundary, and are then written
  once to your local history, Grimmory, and BookOrbit. Progress itself still
  syncs immediately — this only changes session history.
  Settings shows the effective merge gap (at least twice the global sync period),
  and the old statistics field is now labelled **KOReader Session Gap**. Buffered
  sessions survive restarts, and a destination that is temporarily unreachable is
  retried without duplicating your local history or holding up the other one.
  Where BookOrbit already logged part of a stretch itself, only the remainder is
  credited rather than the whole session being dropped. Services that report
  progress infrequently are handled properly: a long wait followed by a large
  jump is recognised as continuous reading rather than being split in two, and
  the time credited is the time that actually elapsed instead of being clipped to
  the merge gap. Durations remain estimates
  from progress and elapsed observation time, not exact player telemetry. KOReader
  sessions are unchanged — the plugin already grouped those. Existing fragmented
  history is not merged. Requires migration + restart.

- **Adding an audiobook to a book you already had as an ebook no longer creates a
  second copy of it.** BookBridge merges the two into one entry — but only when you
  matched through the book's own page. Matching the same way from Suggestions skipped
  that step, so you ended up with two entries for one book: two copies downloaded to
  your reader, and only one of them able to receive your reading progress, because a
  book is identified to KOReader by the ebook's content and only one entry can own
  that. Both routes now merge. Existing duplicates are not cleaned up automatically —
  delete the leftover ebook-only entry and the audiobook one keeps the progress.

- **Adding a book adopts the KOReader progress already stored for that file (#431).**
  A matching KoSync document is linked as soon as the book is added, including older
  orphaned progress on the next device read. A hash that already belongs to another
  book is left alone, and re-matching an aligned book no longer sends it back through
  transcription or changes its identity underneath stored progress and annotations.

- **Suggestions show one entry for one physical audiobook (#383).** When
  Audiobookshelf and Grimmory index the same library tree, their copies are collapsed
  by normalized path. Matching one provider's copy also keeps the other from returning
  as an unmatched suggestion on the next scan.

- **Adding or removing a book now starts rebuilding your reader's book list
  immediately.** That list was refreshed only on a timer, so a match you had just
  added or deleted waited for the next tick before BookBridge even began to notice
  it. Adding, removing, or changing the status of a book now kicks off the refresh at
  once. Be aware the refresh itself still takes a few minutes on a large library — on
  a 413-book shelf it measures about ten — so a book you add will not appear on a sync
  you run seconds later; it will be there shortly after. BookBridge also no longer
  restarts that refresh a minute after each one finishes, which had it rebuilding an
  unchanged list almost continuously.

- **A deleted match no longer leaves your reader retrying the same upload forever.**
  When you remove a book from BookBridge, any reading sessions the device had already
  queued for it can never be accepted. BridgeSync kept re-sending them on every wake
  anyway, which showed up as `Session upload partially accepted: 0 accepted, N
  retained for retry` on the device and a matching `book not found` warning in the
  server log, every time, indefinitely. BridgeSync now reads why the server turned a
  session down: malformed ones are dropped at once, ones for a book that is no longer
  matched are retried a few times — in case you re-match the same file — and then let
  go, and genuine temporary failures keep retrying exactly as before. Requires the
  updated **BridgeSync 0.6.10** plugin on the device.

- **KOReader froze and ran out of memory on Kindle while BridgeSync was syncing.**
  The plugin was starting a full copy of KOReader in the background for every single
  request it made to the bridge — hundreds of them — each one briefly claiming as much
  memory as the reader itself. On a Kindle that eventually failed outright
  (`fork failed: Cannot allocate memory`), and while it was happening those background
  copies also fought the plugin for its own settings database
  (`database is locked`) and could hold a network port open behind other plugins such
  as HTTP Inspector. Requests now run directly, so the memory spike is gone; the
  database waits briefly for a competing writer instead of failing instantly; and the
  plugin keeps one sync queue for the whole app rather than one per open book, so a
  wake no longer replays the same uploads several times over. Going to sleep now also
  cancels queued work and stops anything still running, instead of leaving it holding
  memory until the next wake. Requires the updated **BridgeSync 0.6.10** plugin on the
  device.

- **Most ebook-only books showed no author.** BookBridge works an author out from
  Grimmory, from Storyteller, or by reading it off a `Title - Author.epub` filename —
  so a book from a library that names its files any other way ended up with no author
  at all, on the dashboard and in the new Author filter. On a BookOrbit library that
  was well over half of the ebook-only shelf. BookBridge now asks BookOrbit for the
  author it already knows, which recovered 67 of the 73 affected books on the library
  this was found on. It only fills a gap: an author already coming from Grimmory or
  Storyteller is left exactly as it was.

- **Series metadata can come from the EPUB itself (#261).** When a library API cannot
  supply a series — notably Calibre-Web Automated's OPDS feed — BookBridge now reads
  Calibre series metadata from the downloaded EPUB before falling back to guessing
  from the title. Library metadata remains authoritative when both are available.

- **Audiobook-only books were invisible to the library filter.** Books matched to an
  audiobook with no ebook side showed up under All Books but were hidden by *both*
  "Audiobooks" and "Ebooks Only", so there was no way to list them. The format filter
  now offers **Has Audio**, which covers everything with an audiobook, and **Audiobook
  Only** for those books specifically.

- **Sorting by Last Synced was much coarser than it looked.** The sort read the "2h
  ago" text shown on each card rather than the actual sync time, so every book synced
  within the same hour was treated as tied and ordered arbitrarily. It now sorts on the
  real timestamp.

- **Searching a series name ignored your filters.** Typing a series name into the
  dashboard search revealed every book in that series, including ones the format filter
  was meant to be hiding. The search now finds the series without overriding what you
  filtered out.

- **Wait for Position to Settle toggles now name their client.** Settings no longer
  presents several identically labelled controls without saying which integration each
  one affects.

## [7.6.0] - 2026-09-01

Positions stop drifting backwards, and a rewind you make now sticks. Audiobookshelf
and Readest gain proper Enable switches — and a service switched off in Settings is
now switched off for everyone. Audiobooks you have moved to BookOrbit can be
repointed in bulk instead of re-matched, your books can upload themselves to Readest,
and series and cover art now come from whichever library actually holds each book.

### Added

- **An Enable switch for Audiobookshelf — including per user.** Audiobookshelf was
  the one service you could not simply switch off; the only way was typing the word
  `disabled` into its server URL, which applies to everyone on the install. Settings →
  Integrations → Audiobookshelf now has the same Enable toggle every other service
  has, and each reader gets their own under Account → My Integrations (or Settings →
  Users → Integrations). Stop using Audiobookshelf without taking it away from the
  other people who share your install. The real-time listener honours the switch too,
  so nothing keeps connecting for a service you have turned off. It stays on unless
  you turn it off, so nothing changes on upgrade.

- **An Enable switch for Readest, covering everything it does.** Readest had no
  server-wide switch at all — highlight sync and both book uploads were per-reader
  only, so there was nothing for an admin to turn off. Settings → Integrations →
  Readest now has one, and it governs the highlight relay and both uploads together.
  It starts switched on, so nothing changes for anyone already using Readest, and each
  reader's own choices are remembered if it is ever switched off.

- **Moved your audiobooks to BookOrbit? Repoint them instead of re-matching them.**
  Settings → System → Advanced Options now has **Move Audiobooks to
  BookOrbit**, which points every already-matched book at its BookOrbit audiobook
  without rebuilding the match.
  Your reading progress, alignment, highlights, KOReader links and ebook pairing all
  stay exactly as they are — only who serves the audio changes. A book moves
  automatically only when the BookOrbit copy has the same running time, which is the
  check that proves your existing alignment still fits the audio; a different narration
  is never applied silently. Duplicate copies and anything ambiguous are listed for you
  to pick from, books that are not in BookOrbit stay on Audiobookshelf, and an **Undo**
  button sends everything back.

- **Your books can now upload themselves to Readest, filed into their own group.**
  Under *Account → My Integrations* there are two switches, and you can use either or
  both: **Upload matched books to Readest** sends a book the moment you match it, and
  **Upload books you are currently reading** runs on a timer and sends the books you
  are part-way through. Each one lands in your own Readest library, cover and all, in a
  group named **BookBridge** that you can rename. Both are off by default and set per
  account, so they only ever touch the Readest account you signed in with.

  The currently-reading switch exists because a library is usually far bigger than a
  Readest account — the free plan includes 500 MB, which a few hundred books will not
  fit, while the handful you are actually reading will. A cap (5 by default) limits how
  many go out per sweep so switching it on cannot flood the account, books already in
  Readest are skipped, and if you run out of storage BookBridge says so in the log and
  stops rather than failing quietly. If you move an uploaded book into a different
  group in Readest, BookBridge leaves it where you put it, and an upload never
  overwrites your reading position there. EPUB only. This does not sync reading
  progress to Readest — Readest already does that with Audiobookshelf and KOReader
  directly.

- **A collapsed series card now lists the books in the series.** Each row shows the
  volume number, title, and its own progress bar, with the book you are up to
  highlighted; long series show a five-book window around that book plus a count of
  the rest. The card is no longer a small placeholder next to full book cards — it is
  close to their height because it carries real information, not padding. The stacked
  cover art and the average-progress bar are unchanged, and the whole card still
  expands to the full book cards on click.

- **Chapter headings now stand apart in the reading-position preview.** The preview
  flattened every book into one unbroken run of text, so a chapter or section title
  read as though it were part of the sentence beside it. Real `<h1>`–`<h6>` headings
  from the book now get a single line break before and after — no bold text, boxes, or
  colours, and the position marker is still the only thing highlighted. Where a book's
  markup is ambiguous the preview is left exactly as it was.
  Contributed by [@Kyomorie](https://github.com/Kyomorie) in #409.

- **A Backup & Restore guide, and a backup helper that is safe to run while
  BookBridge is running.** The bundled helper used to copy `database.db` straight off
  disk, which can miss data that SQLite is still holding in its write-ahead log. It
  now takes a proper online snapshot, verifies it before keeping it, and saves the
  credential key beside it so a restored database can still decrypt your logins. The
  new guide explains what actually needs backing up — including the completed Whisper
  transcript cache, so a re-alignment never means re-transcribing an audiobook. New
  snapshots are named `bookbridge_<timestamp>.db`; snapshots you already have are
  named `abs_kosync_<timestamp>.db`, and they remain valid and restore exactly the
  same way — nothing renames or removes them.
  Contributed by [@Kyomorie](https://github.com/Kyomorie) in #410 (#343).

- **New CWA setting: "Write Kobo span bookmarks"** (on by default). BookBridge reads
  the KEPUB that Calibre-Web Automated serves your device and writes the matching
  position marker into the Kobo reading state. Turn it off to send percentage only and
  leave the device's own bookmark alone.

### Changed

- **Creating a Storyteller edition is called the same thing everywhere.** A few corners
  still called it "Forge": the two **Forge Recovery** settings, the banner shown while an
  edition is being built, and the Storyteller permission notes on the integrations pages.
  They now say what they do. Wording only — no setting changed its meaning, its default,
  or its stored value, so there is nothing to re-enter. The two settings are now
  **Storyteller Recovery Max Wait** and **Storyteller Recovery Poll Interval**.

### Fixed

- **Your reading position no longer drifts backwards, and a rewind you make now
  sticks.** Two symptoms, one cause. Read forward, stop for a few minutes, and the
  book could jump back roughly a page; move a position backward deliberately — the
  sleep timer ran on past where you fell asleep, or you jumped back to re-read a
  chapter — and within a cycle or two BookBridge dragged it forward again. Every cycle
  BookBridge writes the agreed position out to your other services, each of those
  services stamps that write as "just updated", and on the next cycle BookBridge read
  its own echo back as though you had moved there. That fresher timestamp outranked
  where you actually were, and it blocked your rewind forever, since the gap only grew
  with the clock. BookBridge now recognises the echo of its own write and refuses to
  let it overrule you, compares positions on a common ruler before deciding anything
  is out of sync, and leaves your position alone when nothing has actually moved. A
  position you genuinely moved still carries full weight. Rewinds already overwritten
  cannot be recovered — reapply the one you wanted once after upgrading and it will
  hold. (#413, #416)

- **BookOrbit ebook progress no longer lands on the audiobook file.** For a BookOrbit
  book that has both an ebook and an audiobook, BookBridge read your position from the
  ebook but saved it onto the audiobook file. The ebook's own progress never moved, so
  BookOrbit looked permanently far behind every other service, its reader reopened at a
  stale position, and the audiobook's progress was overwritten with ebook percentages.
  BookBridge now chooses the file by format for both reading and writing, so ebook
  progress goes to the ebook and audio progress to the audiobook. Books that have both
  formats also now show up correctly in both the ebook matching pool and the audiobook
  picker, instead of only one of the two. (#417)

- **BookOrbit and Grimmory audiobook progress can now be polled.** If you listened to
  an audiobook in BookOrbit, your position could sit unnoticed for hours. Listening
  progress is read by a different client from ebook progress, and that client had no
  poll setting at all — so it was only ever checked on the slow global cycle, no matter
  what you set. BookOrbit and Grimmory audiobooks now have their own **Poll Mode**,
  **Poll Interval** and **Wait for Position to Settle** options in Settings, exactly
  like the ebook sources. Settle mode is the one to use while listening: it holds the
  sync back while playback keeps advancing and runs it once you pause or stop, instead
  of writing on every poll. The same settle option has been added to the BookOrbit,
  Grimmory and Kavita ebook polls, and Calibre-Web Automated now has poll settings in
  the UI rather than only in the database.

- **KOReader now opens where the audiobook actually was, not at the top of the
  chapter.** If your ebook lives in BookOrbit and you read it in KOReader, progress
  synced from your audiobook landed you at the right book and the right chapter, but
  always back at its beginning — losing however far into the chapter you had listened.
  BookBridge works out the exact spot in the ebook, but was not passing it on:
  BookOrbit was told only the percentage and a rough location, so when KOReader asked
  BookOrbit where you were, all BookOrbit could name was the chapter. BookBridge now
  sends the precise KOReader position with every BookOrbit update. Your next sync of an
  affected book repairs it — nothing to reset by hand. (#415)

- **A book could open at the very beginning instead of where you left off.** When a
  chapter's text sat inside styling tags, or a chapter held no text at all, BookBridge
  fell back to a made-up position that pointed at a paragraph the chapter did not have.
  KOReader could not find it, opened at the start of the book, and then reported that
  near-zero position back as your progress. BookBridge now builds the position from the
  chapter's real structure, and sends nothing at all when a chapter genuinely has no
  text to point at — leaving your position alone instead of resetting it. This also
  covers positions sent to KOReader through BookOrbit, not just direct KOReader sync.
  Contributed by [@Kyomorie](https://github.com/Kyomorie) in #420.

- **Storyteller books no longer fill your disk with narration audio, or take the
  container down with them.** A Storyteller readalong EPUB carries the full narration
  inside it, and most of the paths that cached one — matching, Batch Match, Batch
  Forge, Auto-Forge — wrote the whole thing to disk. On one measured install that was
  5.4 GB of audio across 33 books, 98.6% of the cache. Worse, the next sync that opened
  one of those books read the whole archive into memory and the container was killed
  and restarted in a loop. BookBridge now strips the narration from every cached copy
  as it is written, and repairs the oversized ones you already have on the next sync —
  nothing to delete by hand. Repaired books keep their full readalong precision and
  open about ten times faster. (#414)

- **An audiobook whose files misreport their own length can be transcribed again.**
  BookBridge checked that a downloaded audiobook covered the running time your library
  reports, but read that length out of the file's header rather than the audio itself.
  Some files declare a wildly wrong figure — one 5 MB part claimed to be over eight
  hours — so the check failed on the first part, the rest were never downloaded, and
  the book could never transcribe or align. Coverage is now judged on the audio as
  actually decoded. Genuinely short or truncated audio still fails, and now says so
  clearly.

- **Your Kobo no longer reverts the position BookBridge just synced.** A Kobo
  navigates by an internal bookmark, not by a percentage — so when BookBridge could
  only work out *how far* through a book you were and not *where* that was in the text,
  the number updated everywhere but the device still reopened at its own last page and
  pushed that back over the synced position. This is why it only ever went wrong when
  an audiobook was linked: reading progress from an ebook already carries an exact
  position, whereas an audiobook position has to be matched into the text first, and
  when that match missed, only the percentage survived. BookBridge now works the
  position back out of the book itself, so BookOrbit, Grimmory and Calibre-Web
  Automated all receive something your Kobo can act on. (#364)

- **BookBridge no longer erases the Kobo bookmarks stored in Calibre-Web Automated.**
  Version 7.4.1 cleared the stored bookmark on every write, on the theory that an
  out-of-date one would drag the device backwards. It did not help — the Kobo keeps its
  own copy regardless — and it quietly wiped the bookmark for every book in the
  library. BookBridge now writes a correct bookmark where it can, and otherwise leaves
  yours untouched. Upgrading stops the erasure; bookmarks are restored as each book
  next syncs.

- **Reading and listening time is no longer counted twice on BookOrbit.** BookBridge
  records a reading session for you on the service hosting a book — that is what fills
  in the time you spend reading in KOReader or listening in an app that only reports
  your position. But when you read or listen on BookOrbit's own site, BookOrbit already
  logs that session itself, and BookBridge was adding a second, estimated one on top.
  In one measured case a 149-second read was recorded as 149 seconds by BookOrbit and
  another 737 seconds by BookBridge. Before writing a session, BookBridge now asks
  BookOrbit whether it already has one covering that reading and stays out of the way
  if so. Your position was never affected — only the statistics. Existing duplicates
  stay as they are; you may want to clear the affected books' stats in BookOrbit
  yourself. Nothing is lost when BookOrbit *isn't* the one recording: if you listen in
  an outside player that only syncs your position, BookBridge still logs the session as
  before. It also no longer counts the same stretch twice when you switch between the
  ebook and the audiobook — that is one pass through the book, however you got through
  it. Grimmory is unchanged for now: it offers no way to read back the sessions it
  already has, so there is nothing to check against. (#424)

- **Turning a service off in Settings now turns it off for everyone.** The global
  switch for each integration was only a default: if a reader had switched that service
  on in their own integrations, BookBridge kept syncing it — so a Storyteller that was
  switched off (and not even running) was still being contacted every minute. A service
  switched off server-wide is now off for every reader, and their own integrations page
  shows the switch greyed out with the reason instead of letting them turn on something
  that will not work. Nobody's personal choice is lost: switch the service back on and
  everyone's settings return exactly as they were. Per-reader feature options, such as
  highlight sync, are unaffected. Calibre-Web Automated joins the same rule and now
  reacts to its switch the moment you save it, instead of waiting for a restart. And
  because the switches are now authoritative, BookBridge checks once on the first start
  after the update and switches on any service that readers were actually using with
  the server-wide switch left off, so nobody goes dark on upgrade.

- **A rewind Audiobookshelf declines is no longer recorded as though it happened.**
  Audiobookshelf deliberately keeps its own position when a sync proposes a backward
  one. That deliberate skip looked identical to a write that landed, so BookBridge
  recorded a position Audiobookshelf had not accepted. The two are now told apart, and
  what BookBridge stores is what Audiobookshelf actually reports. Contributed by
  [@Kyomorie](https://github.com/Kyomorie) in #421.

- **An open dashboard no longer keeps a CPU core busy.** The library page refreshes
  itself every 30 seconds, and that refresh was rebuilding the entire dashboard for
  every book on it — including the out-of-sync calculation, which reads a whole
  audiobook's alignment data per book to compare an audio position against an ebook
  one. On a large library that was hundreds of megabytes read and re-read every half
  minute, for numbers the refresh does not even redraw; people with the page left open
  saw a core pegged and their NAS fans spin up on a loop. The refresh now asks only for
  the figures it actually updates, the out-of-sync calculation is skipped entirely when
  a book has only one service reporting, its result is remembered until a position
  actually moves, and a dashboard in a background tab stops polling. (#412)

- **Ebook-only books now show their real covers.** A book with no audiobook — one
  matched straight from BookOrbit or Grimmory — displayed a blank gradient tile
  everywhere on the dashboard, and a collapsed series made entirely of them showed one
  flat slab where the cover stack should be. The artwork was there in your library the
  whole time; BookBridge simply never asked for it, because covers were only ever
  derived from the audiobook side. Ebook-only books now take their cover from the
  library that hosts them, served through BookBridge itself so no library address or
  API key reaches your browser. Books whose library has no artwork now show a proper
  fanned three-card stack instead of a single empty rectangle.

- **Series now come from the library that actually holds each book, and corrections
  reach the dashboard.** A series could group some of its books and leave others sitting
  loose — most visibly the first book — and whole series held only as ebooks never
  grouped at all, because BookBridge worked a book's series out from Audiobookshelf and
  nowhere else. Series are now read from whichever service holds the book, and recorded
  the moment it is added. Two buttons in Settings → System → Advanced Options repair
  what is already in your library: **Backfill Series Metadata** looks up everything
  still missing a series and groups it, and the new **Re-check All Series** revisits
  every book, applies corrections you have made at the source, and removes a series the
  library no longer reports — so a book wrongly filed under an author's name no longer
  keeps that "series" forever. Re-check only removes a series when the library actually
  answers, so an offline or unconfigured service leaves yours untouched, and it will not
  trade a volume number it already knows for an unknown one. Both are safe to re-run.

- **Expanding a series, or opening a position preview, no longer stretches the cards
  beside it.** Growing one card grew every other card in the same row to match it. The
  row now keeps its natural heights, and returns to normal once the series or the last
  preview is closed. Contributed by [@Kyomorie](https://github.com/Kyomorie) in #411.

- **The Match All button stays reachable on a long queue.** The actions at the top of
  Add Book and Suggestions scrolled away with the list, so on a queue of any size there
  was no way back to them without scrolling to the top. Only the list scrolls now. (#423)

- **"Out of sync" warnings on audiobooks you moved to BookOrbit.** A book whose audio
  was repointed from Audiobookshelf to BookOrbit keeps its old Audiobookshelf position
  on file so the move stays undoable. That old position is frozen — nothing updates it
  again — and the dashboard does not show it, but the drift badge was still comparing
  against it, so a perfectly in-sync book could read "Out of sync by 15.0%" forever and
  no amount of syncing would clear it. The badge now ignores Audiobookshelf for books
  whose audio lives somewhere else. Real Audiobookshelf drift is still reported.

- **Deleting a mapping now really does force a fresh shelf-watch match.** The "Up
  Next" watcher remembers when it last looked at each book so it does not re-scan the
  same one every cycle, but that memory is keyed to the book in your library and
  outlived the mapping. So the natural fix for a bad or out-of-date match — delete the
  mapping, correct the book in your library, drop it back on the watch shelf — did
  nothing for up to a day. Deleting a mapping now clears that memory, so the book is
  matched again on the next scan.

- **Automatic matches no longer lose their ebook hash.** Auto-match supplied the ebook
  ID under a source-neutral field, but the mapping service looked only at the older
  Grimmory-specific one, so a confident match was dropped instead of linked. This
  affected every library source the scan can suggest — Grimmory, BookOrbit and Kavita
  alike. BookBridge now accepts either form.

- **BookOrbit keeps working through temporary login refresh failures.** If an
  already-issued token is still accepted but a refresh attempt receives an HTTP error
  or loses its connection, BookBridge now keeps using that cached token during the
  retry cooldown. Previously only a 429 response got that fallback, so other transient
  refresh failures made otherwise valid BookOrbit requests report "no response."

- **A book with no author in Audiobookshelf no longer fails its whole sync cycle.**
  Audiobookshelf reports an empty author as nothing at all rather than as blank text,
  which BookBridge did not expect — the book errored out and retried until it gave up.

- **Audiobookshelf collections are created in the library that holds the book.**
  BookBridge always created a missing collection in the first library on the server,
  which Audiobookshelf rejects when the book lives in a different one — and every
  failure was then reported as a missing collection ID, which was never the real cause.
  It now uses the book's own library, and reports what Audiobookshelf actually said
  when a collection cannot be created.

- **Quieter, more accurate logs.** A position saved against a different edition of an
  ebook can legitimately miss every fallback and leave your position unchanged;
  BookBridge still reports the first one and checks in periodically if it keeps
  happening, instead of repeating the same warning thousands of times. Books Grimmory
  does not hold no longer warn about a Grimmory shelf every cycle. And a missing
  Storyteller book is now reported with the status Storyteller actually returned,
  rather than as "No Response", so a stale book link is no longer mistaken for an
  outage or a bad password.

## [7.5.0] - 2026-08-25

Kavita joins as a full ebook source and reading client, your library cards can
show you the text at your current position, and the dashboard learned to sort by
when you added a book. This release also contains a **security fix that matters
for multi-user installs** — see Security below.

### Added

- **Add Book and Suggestions now show each available edition's language.**
  Language metadata is displayed as a compact badge for Audiobookshelf, CWA,
  Grimmory, BookOrbit, BookFusion, and Kavita results when the provider supplies
  it. Language remains display-only and does not affect search or match ranking.
- **Kavita can now participate as a full ebook source and reading client.** BookBridge
  can search and import Kavita EPUBs, download them to managed KOReader devices,
  match them by their KOReader hash, synchronize progress in both directions, manage
  the configured collection for shelf-watch and forge workflows, proxy covers, and
  use Kavita books for Hardcover and StoryGraph metadata. Kavita credentials and
  library/collection choices are per-user; polling and shelf-watch controls follow
  the same model as Grimmory and BookOrbit.
- **Library cards can now show you the text around your current position.** On any
  book with an ebook, *Show position* beside the progress bar opens a short excerpt
  with a marker at the spot you are synced to — enough to recognise where you are
  without opening a reader. BookBridge uses the exact XPath or CFI when your reader
  saved one, maps an audiobook position through the stored audio↔ebook alignment
  when it did not, and clearly labels a percentage-only estimate as approximate
  rather than implying it is exact. The excerpt is only loaded when you ask for it,
  is scoped to your own books, and is not offered for audiobook-only mappings.
  Contributed by @Kyomorie in #397 (#394).

- **Sort your library by when you added a book.**
  The sort menu has a *Date Added* option, and the arrow beside it flips between
  newest and oldest first — so the books you just matched can sit at the top
  instead of wherever the alphabet put them. A series sorts by its most recently
  added book, so adding one title to a series you started long ago brings the whole
  group forward. Books added before BookBridge began recording per-book dates share
  a single stamp from that upgrade and stay grouped together, in title order.
- **Searching the library for a book you have not added yet now leads somewhere.**
  The search box above your books filters the books you already sync, so typing the
  name of a book you have not matched yet emptied the page and said nothing about
  why. It now offers to look for that title in your libraries instead, carrying what
  you typed straight into Add Book's search. The offer also appears when a search
  does find something, for when the book you actually wanted is the one that is
  missing.
- **The Add Book tab shows how many books are waiting in your queue.**
  The match queue survives leaving the page, but nothing outside Add Book said so.
  The tab now carries a count whenever you have books queued, so work in progress
  is visible from anywhere and one click away.
- **Suggestions names the service each audiobook came from.** A provider badge on
  every suggestion tells you whether a proposed pair is using Audiobookshelf,
  Grimmory, or BookOrbit audio before you approve it. Contributed by
  @Marcelwalter in #407.

### Changed

- **The Settings page opens immediately again.** It was loading every stored
  audio-to-ebook alignment map just to count them — on a large library that meant
  reading well over a gigabyte from disk before the page would render. It now asks
  the database for the counts instead.
- **The dashboard no longer re-checks every cover each time you open it.** Covers
  were served with no cache lifetime, so a browser revalidated all of them on every
  visit — hundreds of round trips on a large library, all answered "unchanged".
  They are cached properly now.

- **Storyteller edition creation is now clearly separated from ordinary matching.**
  Add Book and Suggestions show only **Match All** when the current reader has no
  Storyteller account configured. When Storyteller is available, the former Forge
  actions now say exactly what they do: **Create Storyteller Edition & Match All**
  and **Create Storyteller Edition Only**. Stale pages and direct requests are also
  blocked before they can drain the match queue or start an unusable job.

### Security

- **Forge and Match now confine a local ebook source to your configured library.**
  BookBridge did not fully verify that a selected *Local File* ebook stayed inside
  your configured ebook directories, so a signed-in account could cause the server
  to read a file from outside them. Local sources are now restricted to
  `BOOKS_DIR`, any `EXTRA_EBOOK_DIRS`, and the EPUB cache; anything outside those
  roots is refused and logged.

  **Who should update:** any install with accounts you would not trust with the
  server's files — this is the multi-user case, and it is the reason to upgrade
  promptly. On a single-user install, or one where every account is already trusted,
  this granted nothing an administrator could not already reach. Affects 7.4.2 and
  earlier. Found by external security review and reported privately; no exploitation
  in the wild is known.

### Fixed

- **BridgeSync's *Test Connection* now tells you when you have pointed it at the
  wrong server.** It only ever checked that the address accepted your login — and
  any KoSync-compatible server does, including other reading apps. So aiming
  BridgeSync at a different server passed the test and then failed on every real
  operation with an unhelpful error from software that had never heard of
  BookBridge. Test Connection now also asks the server to identify itself, and
  says plainly when the answer is not BookBridge. On success it names BookBridge
  and the plugin version it reported. Plugin updated to 0.6.6. (#403)

- **The source badge on the Add Book page is visible now, and it leads the card.**
  7.4.1 tried to stop a long title from pushing the badge out of sight and did not
  go far enough — the card grew by a few pixels and went on slicing the badge off
  its bottom edge, along with the book icon off the top. The card was locked to a
  square, so anything that did not fit was simply cut in half; it now sizes itself
  to whatever it holds. The badge naming the source — ABS, BookOrbit, CWA and the
  rest — also moved to the top of the card, so the answer to "which copy is this?"
  sits in the same place on every candidate rather than trailing a title whose
  length varies. (#381)

- **A KoSync timing setting you change now takes effect without a restart.** The
  instant-sync debounce window was read once at startup, so editing it in Settings
  appeared to save and then changed nothing until the container was restarted.
  Contributed by @Kyomorie in #404.

## [7.4.2] - 2026-08-21

A hotfix for the BridgeSync KOReader plugin. Every network operation in plugin
versions 0.6.1 through 0.6.4 ran itself twice over: it crashed KOReader outright
on Kindle, and on Android it made Test Connection, plugin update checks, book
sync, reading-stats sync and highlight sync all fail regardless of your settings.
Nothing on the server changed.

### Fixed

- **BridgeSync no longer crashes your Kindle when you tap Test Connection, and
  authentication works again.** Since 0.6.1 the plugin ran every non-download
  request inside a second background process nested inside the first one. On
  Kindle that left two copies of KOReader running against the same screen and
  the same input devices, which crashed the device and restarted it. On Android
  the inner process died before it could report anything back, so the plugin
  answered "Authentication failed" or "Version check failed" no matter how
  correct your server URL and credentials were. Book sync, reading-stats sync
  and highlight sync all travelled the same path. Plugin updated to **0.6.5**.
  (#370, #401)

- **A background operation that crashes no longer reports itself as a rejected
  login.** When one exited without returning a result, the plugin read that as
  success-with-nothing-in-it and fell back to its generic wording, so a hard
  crash reached you as a wrong username and password. It now reports the
  operation as failed, and says so.

### Operational Notes

- **Re-download the plugin by hand — it cannot update itself out of this.**
  "Check for Plugin Update" is one of the operations the bug breaks, so no
  device on 0.6.1-0.6.4 can pull the fix through the plugin. Go to your
  BookBridge account page, download the zip, unzip it into `koreader/plugins/`
  replacing the existing `bridgesync.koplugin` folder, and restart KOReader.
  Do this on every device.
- No database migration, and no settings changes. The server rebuilds the
  plugin zip automatically when the files change.


## [7.4.1] - 2026-08-21

A maintenance release for 7.4.0: five opt-in additions, and fixes across Hardcover,
KOReader position handling, CWA, Audiobookshelf and the BridgeSync plugin.

### Added

- **Share an existing library with the people who already have accounts.**
  *Shared Library* only ever applied going forward. Settings → Users now has a
  **Share library with all users** button that hands the whole catalog to every
  active user in one go — visibility only; progress, KoSync documents and stats
  stay per-user. (#384)

- **You can now change an existing account between user and admin.** Settings →
  Users gains a *Make admin* / *Make user* button per account, so widening or
  restricting someone's access no longer means deleting and recreating them —
  which threw away their reading progress and their saved service logins. A
  promoted admin keeps using **their own** service accounts: admins no longer
  inherit the global service credentials, which are the primary admin's own
  logins mirrored outward. The primary admin cannot be demoted, and neither can
  the last active admin. (#385)

- **Finishing a book on one service can now mark it finished everywhere.** Raw
  percentages never agree at the end of a book, so a title you finished in one app
  could sit at 92–97% in another. Turn on *Propagate Completion* under
  Settings → Sync. Off by default, threshold 99%. Contributed by
  [@benjitobz](https://github.com/benjitobz) in #374.

- **Suggestions can now link themselves when a match is certain.** Turn on
  *Auto-match suggestions* under Settings → Suggestions and candidates at or above
  the threshold are linked as a scan finds them. Off by default; loosely-matching
  titles and same-folder candidates are never linked automatically. Contributed by
  [@benjitobz](https://github.com/benjitobz) in #375.

- **You can now choose what happens when an out-of-date reader reports going
  backwards.** A second device sending a *lower* percentage has always been
  ignored so a stale Kindle or Kobo cannot drag your progress back; that
  protection is now a setting under Settings → KOSync, still on by default.
  Contributed by [@Kyomorie](https://github.com/Kyomorie) in #391.

- **Optionally compare text positions when percentages disagree.** Your reader and
  BookBridge can measure the same EPUB on slightly different scales, letting a
  stale spot win on the number alone. Turn on *Compare text positions when
  percentages disagree* under Settings → KOSync to check where the positions
  actually land in the text. **Off by default** — comparing means opening the book,
  so expect a few extra seconds on the first sync after you move. Contributed by
  [@Kyomorie](https://github.com/Kyomorie) in #380.

### Fixed

- **Saving settings no longer writes junk rows into your configuration.** The save
  handler persisted every field the form posted, including ones that are not
  settings at all — most notably the CSRF token every form carries, so each save
  stored a fresh token as if it were config. Only registered settings are saved
  now, and a field that looks like a setting but is registered nowhere is logged
  by name instead of being silently stored. (`KOSYNC_PUT_DEBOUNCE_SECONDS` was
  half-registered and is now properly declared.)

- **Re-reading a book no longer overwrites the read you already finished**, and a
  stale reader no longer invents one. A completed Hardcover read is never written
  to again, and a re-read is recorded only once the position actually moves
  forward — so a KOReader left closed at 4% cannot put a re-read on your profile.
  Contributed by [@Kyomorie](https://github.com/Kyomorie) in #398 (#390).

- **A broken Hardcover connection now says so once, clearly, with the next step**,
  instead of repeating the same failure and Hardcover's entire HTML error page on
  every attempt. Transient 5xx errors are retried, and recovery is announced.

- **Startup no longer reports a connection failure for a credential you cannot
  change.** The upgrade to multi-user left copies of your service logins in the
  global settings, where nothing can edit them; startup now checks the admin's own
  account credentials — the ones syncing actually uses.

- **Positions reported at the very start of a chapter no longer drift forward.**
  KOReader reports a position on an empty structural element as a boundary with no
  text attached; those fell back to raw percentage, which in one reported case
  landed roughly 7,900 characters further into the book. Contributed by
  [@Kyomorie](https://github.com/Kyomorie) in #382 (#276).

- **CWA progress updates no longer snap back when a stock Kobo opens the book.**
  Calibre-Web Automated treats a `null` Kobo location as "keep the old location",
  so a new percentage could be paired with an older page. A percentage-only write
  now clears the stale locator. (#364)

- **Audiobookshelf item lookups now ask for the expanded record**, so audio files
  and chapters are present rather than missing; lookup failures are logged instead
  of swallowed, and background work on a shared book falls through to a user who
  is actually configured. Contributed by
  [@TheSingularis](https://github.com/TheSingularis) in #371.

- **Mark Complete now works on books whose title contains an apostrophe.**
  Clicking ✅ on the dashboard did nothing at all for titles like *Returner's
  Defiance* — no confirmation, no error.

- **You can tell candidate books apart again when the title is long.** A title
  long enough to fill the card pushed the source badge out of sight on the Add
  Book page. (#381)

- **StoryGraph and Hardcover cooldowns now fire when their timer expires**,
  instead of waiting for the next global sync cycle.

- **BridgeSync 0.6.4: the KOReader plugin no longer fails to start on a fresh
  install.** 0.6.3, shipped in 7.4.0, crashed at startup on any device without an
  existing BridgeSync log file, so the plugin appeared in the list but never ran.
  Download the plugin again from *Settings → KOSync* — the broken version cannot
  update itself. Managed-folder detection and error reporting are improved in the
  same version. Reported in #370; fixed by
  [@theryanmc](https://github.com/theryanmc) in #373 and #377.

### Changed

- **KOReader XPath ordering is now persisted and prewarmed**, so position
  comparisons survive a restart instead of being rebuilt book by book. Adds one
  database migration, applied automatically on start. Contributed by
  [@Kyomorie](https://github.com/Kyomorie) in #389.

## [7.4.0] - 2026-08-17

### Added

- **Shared Library: one setting to give everyone every book.** New opt-in
  *Settings → Features → Shared Library*. With it on, every book anyone matches
  becomes visible to every user automatically, and a newly created account starts
  with the whole library — so nobody has to re-match a book someone else already
  processed. Only visibility is shared: reading progress, KOSync documents and
  reading stats stay per-user exactly as before, and removing a book still only
  removes it from your own library. Leave it off if each person curates their own
  shelves. (#361)

- **Book links now survive editing a book in your library.** Changing a book's
  metadata — genres, cover, anything that rewrites the file — changes the
  fingerprint KOReader syncs by, and used to silently break the link until you
  repaired it by hand. BookBridge now re-checks your books on a schedule and
  re-links them automatically. On by default under *Settings → KOSync*, every
  6 hours, and copies already delivered to a device keep working. Re-encoding an
  audiobook, re-extracting a cover and re-reading an edited EPUB are all picked up
  the same way, so a book you touch in your library no longer drifts out of sync
  with what BookBridge remembers about it.

- **A book a reader opens can now be identified against a BookOrbit library.**
  If a KOReader device opens a book BookBridge doesn't recognize, it previously
  searched only local files and Grimmory. It now searches BookOrbit as well.
  Because BookOrbit has no local files, each candidate has to be downloaded, so a
  *BookOrbit Search Limit* (default 40, 0 disables) caps how many are fetched per
  lookup; already-cached books are checked for free.

- **Public URL per integration.** Audiobookshelf, Grimmory, BookOrbit and CWA
  each get an optional *Public URL* field next to their Server URL. The server
  URL can stay on an internal address (a Docker hostname behind a reverse proxy
  or tunnel) while the header library buttons and every book-page link send your
  browser somewhere it can actually reach. Leave it blank to keep using the
  server URL, exactly as before. Contributed by
  [@benjitobz](https://github.com/benjitobz). (#366, #349)

- **Reverse proxy auto-login.** If a trusted reverse proxy already authenticates
  you — Authelia, Authentik, Cloudflare Access, PocketID and friends — BookBridge
  can accept the username it sets in a header instead of showing you a second
  login form. Off by default; enable it under *Settings → System → Reverse Proxy
  Auto-Login*, set the header name (default `Remote-User`), and list the proxy
  addresses allowed to send it. Only existing accounts match — unknown or disabled
  usernames fall through to the normal login and nothing is auto-created. The
  trusted-address list defaults to loopback only, so a request arriving from
  anywhere else is ignored until you deliberately add your proxy. Contributed by
  [@benjitobz](https://github.com/benjitobz). (#366)

- **Choose which position format BookBridge writes to Audiobookshelf.**
  Audiobookshelf keeps one ebook-position field that every reader shares, but the
  readers disagree about its format. New *ABS Ebook Position Format* setting:
  **CFI** (the default — every client can read it, and it is exact in the official
  Audiobookshelf app and web reader), **Readium locator** (exact in third-party
  readers such as Audiobooth, but the official app and web reader open at the
  cover), or **Auto** (write back whichever format your reader last used, which is
  the most precise option if you only ever use one reader and the wrong one if you
  switch between them).

- **Truncated audiobook downloads are now caught instead of silently accepted.**
  BookBridge verifies that a downloaded audio file is the size the server said it
  would be, and that the audio it is about to transcribe actually covers the
  runtime your library reports. A new *Minimum Transcript Coverage* setting
  (default 85%) controls the tolerance; set it to 0 if you deliberately sync
  abridged audio. The check runs *before* transcription starts, so a bad download
  fails in seconds instead of after hours of processing, and it names which stage
  lost the audio — the download itself or the conversion step — so a short book
  reports its own cause.

- **BridgeSync KOReader plugin 0.6.3 — faster, tougher, and safer to update.**
  Highlight exchanges now normalize and sort each book once and send only what
  changed, network requests run outside KOReader's UI thread, close-time highlight
  snapshots survive offline periods and restarts, full-library sweeps build in
  time-budgeted chunks and cancel safely on suspend, and device logs rotate at
  512 KiB. Book downloads gained stall detection, size-scaled timeouts and exact
  size and hash verification, and a new **Max Downloads per Sync** setting (0 =
  unlimited, the default) lets a few hundred newly matched books trickle onto the
  device in comfortable chunks instead of one marathon sync. The self-updater
  supports KOReader's current archive API, verifies the update it downloaded
  before installing it, and aborts cleanly rather than leaving a partial plugin
  behind. Re-download the plugin on each KOReader device to receive these changes.

### Fixed

- **Audiobookshelf mobile reading positions now work in both directions (#359).**
  The Audiobookshelf web reader and its mobile apps record ebook positions in two
  different formats, and BookBridge only understood the web reader's. A position
  saved from the mobile app couldn't be read — it logged an
  `Error resolving CFI->index` every sync cycle and fell back to matching by
  percentage alone — and a position BookBridge pushed back couldn't be restored by
  the app. Both formats are now read correctly and resolved to the exact spot in
  the book rather than a whole-book percentage, the recurring error is gone, and
  the format BookBridge writes is yours to choose (see *ABS Ebook Position Format*
  above).

- **Long audiobooks could be transcribed from only part of the audio, throwing
  every synced position off (#362).** If BookBridge only received part of an
  audiobook, it transcribed and aligned what it got without complaining — the
  result looked like a finished book, but every position it calculated was off by
  however much audio was missing. One reported case turned a 28-hour audiobook
  into 21 hours, putting the ebook roughly four hours ahead of where the listener
  actually was. BookBridge now refuses to align audio that falls short of the
  runtime your library reports, and re-checks any previously cached transcript, so
  an affected book repairs itself on its next transcription attempt instead of
  staying wrong forever. Books already aligned from short audio should be
  re-aligned.

- **Progress percentages shown for audio sources read too high (#362).** When
  converting an audiobook position into "how far through the book am I",
  BookBridge divided by the last point its transcript matched rather than the
  length of the book. On a healthy book that was a small over-estimate; on a book
  aligned from incomplete audio it was large. Existing books correct themselves as
  they sync.

- **Deleting a mapping now clears its KOReader progress, so re-matching a book
  starts clean (#358).** Removing a mapping only cleared the stored KOReader
  position for ebook-only mappings; for everything else the position was left
  behind, and because the KOReader document id is derived from the ebook file
  itself, re-matching the same file picked the old position straight back up. A
  book stuck at 100% came back at 100% no matter how many times you deleted and
  re-added it — so the one obvious remedy was the one guaranteed to fail. All
  mappings now clear their KOReader progress on delete. Books already stuck need
  one manual pass: unlink and delete the document under *Settings → KOSync
  Documents*, then re-match.

- **A book can no longer be wrongly marked finished everywhere (#358).** If a
  book's audio-to-ebook alignment was off, a position in the middle of the
  audiobook could resolve to the very end of the ebook, and BookBridge would push
  100% to KOReader, Grimmory, Hardcover and StoryGraph — where it fought back
  against every reset you tried. BookBridge already refused to write a bogus 0%;
  it now refuses a bogus 100% the same way. Genuinely finishing a book still syncs
  as before.

- **Adding a book someone else already matched no longer re-runs the whole
  process (#360).** In a multi-user setup the book catalog and its audio↔ebook
  alignment are shared, but each person needs their own claim on a book for it to
  appear in their library. Submitting an already-matched book for a second user
  used to reset it and re-run transcription and alignment from scratch. It now
  reuses the existing alignment and finishes immediately, as long as the same
  ebook and audiobook are being paired — genuinely re-pairing a book to a
  different ebook still reprocesses, as it must.

- **BridgeSync now accepts numeric IPv4 server addresses (#367).** On Android
  KOReader, the plugin could report `DNS lookup failed` for a server configured as
  an IP address and port even though no DNS lookup was needed. Update the plugin
  to 0.6.3 on each device.

- **A failed BridgeSync book download is retried on the next sync.** Previously,
  if one download failed mid-sync (network blip, server hiccup), the plugin still
  recorded the sync as up to date — so every following sync said "no changes" and
  the missing book quietly never arrived. A sync with any failed or deferred
  downloads now stays marked incomplete and the next sync retries just the missing
  books.

- **A book whose Audiobookshelf item has disappeared is now flagged instead of
  failing quietly.** If you reorganize your library and Audiobookshelf re-adds the
  moved files as brand new items, the books BookBridge matched to the old items
  can never sync again. Previously that showed up only as a repeating error buried
  in the logs; the book is now marked **error** on the dashboard so you know to
  re-match it. A temporary Audiobookshelf outage will not flag anything — only a
  confirmed missing item does.

- **Books from a library BookBridge only reaches over the network no longer go
  stale.** Ebooks downloaded from BookOrbit, Grimmory, Audiobookshelf, CWA or
  Kavita were cached once and served from that copy forever, so an edit upstream
  never reached your reader. Cached copies are now revalidated on a schedule
  (*Hosted Ebook Cache TTL*, default 6 hours, 0 = never expire), a refresh that
  fails can no longer damage the copy you already had, and a briefly unreachable
  library can't drop books off your device.

- **Bulk matches no longer crawl through the activation queue.** Audio-only and
  ebook-only matches need no transcription work, but they still waited in the same
  one-per-minute background queue as full audiobook matches — matching a large
  batch could leave books "pending" for hours. Those now activate immediately;
  audiobook+ebook matches that need transcript alignment still process one at a
  time, as before.

- **Storyteller-only ebooks now appear in KOReader managed-folder sync.**
  Ebook-only mappings whose only local EPUB is the downloaded Storyteller
  ReadAloud artifact were rejected as if they had no ebook, producing a warning on
  every manifest rebuild. The original publisher EPUB is still preferred whenever
  one is available.

- **Deleting one user's mapping no longer breaks another user's Storyteller sync.**
  When two mappings reference the same Storyteller book, removing either now
  preserves the shared EPUB and collection membership until the last reference is
  gone.

- **Multi-user installs are properly isolated.** One user's stale Audiobookshelf
  mapping could stop a shared book syncing for everybody; background book re-checks
  ran with the administrator's credentials, so books belonging to another user
  could never be revalidated; and the dashboard and status API could return a book
  without confirming who was asking. Each of those is now scoped to the user it
  belongs to, and a book is never taken out of service on the strength of a lookup
  that failed for an unrelated reason.

- **Several integration edge cases now fail cleanly or recover.** Audiobookshelf
  401 errors point directly to the ABS key setting; BookOrbit progress errors
  report the real HTTP status instead of calling every failure "no response";
  Audiobookshelf collections are created with their first book, as current ABS
  releases require; CWA is no longer asked to download books that belong to a
  different library; a reading session carrying only a linked document hash
  resolves to the right book instead of sitting in the device retry queue; a
  normal startup no longer reports a KOSync progress-read error; an EPUB with a
  broken spine entry keeps parsing instead of being abandoned whole; and malformed
  listening-stat dates no longer fail the entire stats API.

- **Very long audiobooks are converted to a file format that can describe them.**
  Past roughly 37 hours of audio, the standard WAV header can no longer state the
  file's own size. BookBridge now writes an extended header at that point, so it no
  longer depends on each ffmpeg build's tolerance of a file its own converter calls
  broken.

### Changed

- **KOReader device sync is ready immediately after a restart.** The list of books
  offered to a device lived only in memory, so the first device to sync after a
  container start paid for the whole thing to be rebuilt from scratch — around ten
  minutes on a 400-book library, with the reader waiting. That list is now saved to
  disk and served instantly on a cold start while it refreshes in the background,
  and background re-checking now yields to a device that is actively syncing. On
  the same library, the first sync after a restart went from about ten minutes to
  effectively instant.

- **Opt-in diagnostics are more private and easier to act on.** Email addresses and
  bare IP addresses are now anonymized the same way URLs and file paths already
  were. Reports that only differed by a random id — a book hash, a device id — used
  to quietly split into a new entry every time; they now dedupe into one. Error
  reports travel with a short, scrubbed snippet of the surrounding stack trace and a
  small note about your Python version and platform, making it much easier to tell
  an environment quirk from a real bug. Oversized reports trim themselves down and
  still go out instead of failing silently.

- **Error logs now carry full tracebacks.** Every error logged from a failure path
  includes the stack trace on both the console and in log files, so troubleshooting
  no longer starts with a bare one-line message; warnings stay one-line. Repeating
  warnings for a persistent condition — a service that stays unreachable, for
  example — now log once, then quietly count repeats with a checkpoint every 50th
  occurrence and a "recovered" note when the condition clears, so logs stay readable
  during long outages. Sync leader decisions now say why a leader was chosen and
  when a safety guard blocked one, making sync behavior easier to follow from the
  logs alone.

## [7.3.4] - 2026-08-04

### Fixed

- **Local transcription no longer crashes with `No module named 'nvidia'` on the
  standard image.** Since 7.3.0, the automatic GPU check that runs before local
  Whisper transcription assumed the NVIDIA CUDA libraries were at least present to
  inspect — but the standard (non-`-cuda`) image ships without them entirely, so on
  CPU-only installs every transcription failed immediately and books never finished
  syncing. The check now treats missing CUDA libraries as "use the CPU," which is
  what it always meant to do. Affected books were parked for retry, so they pick
  themselves back up on the next sync cycle after updating — no manual steps needed.
  Reported by [@ibrodebill](https://github.com/ibrodebill). (#355)

## [7.3.3] - 2026-08-03

### Added

- **Transcription can now run on an external GPU server, including ones that are not
  whisper.cpp.** The Whisper.cpp provider works against any OpenAI-compatible
  transcription endpoint — speaches, NVIDIA parakeet, or a proxy such as llama-swap —
  so a spare GPU elsewhere on your network can do the work without giving the
  BookBridge container a GPU of its own. A 🔗 **Test** button next to the server URL
  confirms the endpoint is reachable before you save. Two new options cover servers
  that behave differently from whisper.cpp: **Split Uploads** breaks each upload into
  short sub-requests and re-times the results, which restores sync accuracy on servers
  that return one merged segment per request, and **Send Original Audio** hands the
  original mp3/m4b straight to servers that decode and chunk it themselves, skipping
  minutes of local conversion per book. Contributed by
  [@chelming](https://github.com/chelming). (#330)

- **Audio Split Length is now adjustable from Settings.** The size of the chunks audio
  is cut into before transcription was previously fixed at 45 minutes; lowering it
  helps a smaller GPU get through long books without running out of memory.
  Contributed by [@chelming](https://github.com/chelming).

### Changed

- **Books that share a title are no longer impossible to tell apart when you add
  them.** Picking the right book out of a series used to be guesswork: three separate
  books all called "Warlock" showed up as three identical cards, with nothing to say
  which was book one, two, or three. Both sides of the Add / Update Book picker now
  show a small edition line under each result — the book's subtitle when your library
  has one ("Book 2"), and otherwise its series position ("Warlock #2"). This pulls in
  detail BookBridge was already fetching and quietly discarding, so libraries that
  track subtitles or series see the difference immediately, and standalone books look
  exactly as they did before. The label is only shown to help you choose; the title
  BookBridge stores and displays on your dashboard is unchanged.

### Fixed

- **Audiobook covers now load when Audiobookshelf is only reachable from the server,
  and your Audiobookshelf API token is no longer sent to the browser.** If
  Audiobookshelf runs as a Docker service alongside BookBridge, its address is an
  internal name like `https://audiobookshelf` that your browser cannot reach — yet
  that is exactly the address the dashboard put in each cover image, together with
  your Audiobookshelf API token. Every audiobook cover came up blank, and anyone who
  viewed the page received the token. Books with a local ebook cover hid the problem,
  because BookBridge shows that first and only falls back to the Audiobookshelf
  address when it is missing. BookBridge already had its own cover routes for
  Audiobookshelf, Grimmory and BookOrbit; covers now always go through them, so the
  browser only ever talks to BookBridge and no library address or token leaves the
  server. This applies everywhere covers appear — the dashboard, series stacks,
  Suggestions and the match queue — and covers already saved the old way are corrected
  as the page is drawn, so your existing books fix themselves on the next load with
  nothing for you to do. Reported by
  [@mahood73](https://github.com/mahood73). (#353)

- **Manual bug reports now include the recent logs needed to investigate them.**
  A written report could previously arrive with no technical evidence whenever no
  warning was buffered at that moment. Manual reports now attach up to 200 recent,
  scrubbed INFO-and-higher log lines even when their warning list is empty. These
  lines are shown only on the private report detail page and do not create anomaly
  findings.

- **Ebooks in an Audiobookshelf library are no longer offered as audiobooks to match.**
  If your Audiobookshelf holds ebooks alongside audiobooks, every one of those ebooks
  was being treated as an audiobook by the Suggestions scan, so it appeared as its own
  100% match against its own file. On a large ebook collection that buried the real
  audiobook suggestions under thousands of bogus ones. BookBridge asked
  Audiobookshelf for audiobooks only, but Audiobookshelf has no such filter and
  returned everything; the results are now checked for actual audio before use. (#351)

- **Books matched from a library BookBridge reaches only over the network now
  actually download.** If your ebooks live in BookOrbit or Grimmory and you have
  not mounted that library's folder into BookBridge, matching a book could still
  end in `EPUB not found in BookOrbit` and a job stuck on "failed, retry later" —
  even though the match had recorded exactly which book you picked. BookBridge was
  throwing that away and searching the library again by filename, which only worked
  when the filename happened to read like the book's title; anything with a series
  number or a year in it (`07. Agent in Place (2018).epub`) failed. It now fetches
  the exact book you matched, by id. Three further improvements come with it: a
  book you match is downloaded once and kept, instead of being fetched again later;
  the filename search still used for older matches now copes with series numbers
  and years; and an explicitly matched book is never quietly swapped for a
  different edition found by searching. Affected books recover on their own — they
  are retried automatically. (#352)

- **"Add all exact" on the Suggestions page no longer silently does nothing.** After
  a long library scan, the results were held only in memory — so if BookBridge
  restarted, or you came back to a tab that had been sitting open, clicking **Add all
  exact** or **Add selected** queued nothing at all. The counter still dropped to
  zero and every card still greyed out, so it looked like it had worked, and the only
  way to get a book onto the dashboard was to add it by hand from Add Book. Scan
  results are now restored from the cache BookBridge already writes to disk, so a
  restart no longer throws away a scan that took minutes to run. If a suggestion
  genuinely can't be queued, the page now says so instead of quietly pretending
  otherwise, and the affected cards stay selectable. (#351)

- **Concurrent KOReader manifest builds no longer collide while linking the same
  ebook hash.** Manifest hash linking now uses the same conflict-safe SQLite upsert
  strategy as KoSync progress writes, preserving existing progress and metadata
  while ensuring concurrent builders produce one shared document row.

- **Raising the log level now actually produces the extra detail.** Choosing DEBUG in
  Settings updated the logger but left the existing log handler at its previous level,
  so the messages were generated and then discarded before reaching the log.
  Contributed by [@chelming](https://github.com/chelming).

- **A failed transcription against an external server now reports the server's error.**
  When Send Original Audio was enabled, the failure path crashed while composing its
  own error message and buried the real cause from the transcription server.
  Contributed by [@chelming](https://github.com/chelming).

- **Diagnostics no longer exhaust their warning-template limit on short book IDs,
  filenames, or XPath fragments.** Short values inside quotes now share a stable
  diagnostic template while the original scrubbed warning remains available for
  troubleshooting. The scrubber also no longer mistakes the closing quote of one
  short value for the opening quote of another.

## [7.3.2] - 2026-07-29

### Added

- **You can now see at a glance which app last moved a book's position.** On the
  dashboard's In Progress cards, a small green dot now marks the service that most
  recently updated where you are — for example, Audiobookshelf if you last listened in
  the ABS app, or KoSync if you last read on your Kindle. It's a subtle indicator, so
  it stays out of the way while making it easy to tell which side drove the latest
  progress on books you're reading and listening to across services. (#333)

### Fixed

- **Simultaneous first-time KOReader updates no longer occasionally fail.** KoSync
  document progress now uses SQLite's atomic conflict-safe upsert, so two devices
  introducing the same ebook hash at once update one shared row instead of racing
  into a unique-constraint error.

- **KOReader managed-folder sync can recover ABS ebooks with ordinary filenames.**
  When a cached ebook is missing, BookBridge now tries the mapping's dedicated ABS
  ebook identity and its known ABS item identity instead of requiring the legacy
  `{item_id}_abs.epub` filename convention. IDs belonging to other ebook providers
  are no longer sent to Audiobookshelf during fallback.

- **Audiobookshelf instant sync now connects through HTTPS reverse proxies.**
  BookBridge now hands secure Audiobookshelf URLs to the WebSocket transport as
  `wss://` instead of `https://`, preventing the socket client from rejecting the
  URL while normal API requests continue to use HTTPS. Scheduled polling remained
  available on affected installs, and instant sync resumes automatically after the
  update is restarted.

- **Your book files are no longer read constantly when nothing is happening.** A
  background task that prepares the optional KOReader managed-folder sync list was
  re-reading (hashing) every book in your library once a minute, forever — even on
  installs that never use that feature and even when you hadn't opened a book in days.
  That kept hard drives from ever spinning down. BookBridge now only builds that list
  when a KOReader device actually requests it, and it remembers each book's hash until
  the file itself changes, so unchanged files are never re-read. Idle installs now
  leave your disks alone. (#342)

- **Shelf and matching-queue edge cases no longer leak or remove work.** BookOrbit
  now recognizes case-variant configured shelf names in every shelving path, so a
  book cannot be added to and then removed from the same collection. Persisted
  queue owners accept only positive ASCII SQLite user IDs, preventing Unicode
  numeric lookalikes from inheriting another user's queue. Grimmory retries shelf
  creation without icon metadata only for the known 400 compatibility response,
  avoiding duplicate non-idempotent requests after ambiguous server failures.

- **Book editions with apostrophes can now be selected from multi-result matching
  searches.** The Add / Update Book picker now reads each edition's existing card
  metadata instead of embedding its filename and title in inline JavaScript. (#339)

- **Matching queues are now consistent and private per user.** Add Book and
  Suggestions share one atomic background processor, including BookOrbit hashes,
  ownership claims, suggestion dismissal, and shelf-watch completion for direct,
  Forge & Match, Forge only, audio-only, and ebook-only approvals. If the recorded
  shelf move fails, the standard source-aware shelf fallback is now attempted; a
  failed destination add never removes the watch-shelf copy. **A Grimmory shelf move
  can no longer lose a book:** it previously cleared the old shelf first, so if the
  new shelf couldn't be written the book ended up on neither. Queue items are stamped to the
  acting user, so another user can no longer view, remove, clear, or process them.
  Pre-upgrade unowned queue items remain available only to the primary admin.
  Deleting a user removes their queued work, and malformed explicit queue owners
  are discarded on the next queue rewrite.

- **BookBridge can create Grimmory shelves again.** Shelving a book to a shelf that
  didn't exist yet silently did nothing: the request included icon fields that
  newer Grimmory builds reject outright, so the shelf was never created and the
  book was never filed. BookBridge now retries without the icon details, so your
  configured Kobo and Up Next shelves are created on first use as intended. If your
  shelves already existed you were unaffected.

- **Positions in some ebooks no longer fail to resolve.** In books whose HTML
  contains comments — common in files produced by conversion tools — reading a
  position from a service that speaks in CFI locators could hit one of those
  comments and give up, leaving that book out of the sync for the cycle. Those
  nodes are now skipped as the ebook standard requires, so the position resolves
  normally. (#341)

- **An expired StoryGraph login now tells you once instead of failing quietly
  forever.** When your saved StoryGraph session cookie expires, BookBridge could
  no longer write progress but kept trying for every book on every cycle, filling
  the log with hundreds of identical failures and hiding the real problem. It now
  logs a single clear warning asking you to sign in again and stops writing until
  you save fresh credentials, at which point it picks straight back up.

- **A round of log-noise fixes.** Several harmless situations were being reported
  as warnings or errors: cleaning up a book whose Audiobookshelf collection no
  longer exists, looking for a transcript on a book that has never been
  transcribed, and routine KOReader and Grimmory activity. These are now quiet or
  logged at debug level, so what remains in your log is worth reading. When
  BookOrbit does refuse to create a collection, the log now says why.

### Changed

- **Housekeeping.** The old match, batch-match, and forge screens had been fully
  replaced by the current Add / Update Book flow but were still shipping in the
  image; they have been removed and their links now go straight to Add / Update
  Book. The Shelfmark link opens the tool directly instead of wrapping it in a
  BookBridge page. A batch of unused code and four unused Python dependencies were
  dropped as well. No feature was lost.

## [7.3.1] - 2026-07-21

### Security

- **Stored credentials are now encrypted at rest.** Every password, API token, sync
  key, and session cookie BookBridge holds — for both per-user accounts and the
  admin's own global settings — was previously written to `database.db` as the exact
  plaintext you typed. Anyone with a copy of that file, or of a backup, could read
  every account the bridge touches. Values are now wrapped with Fernet
  (AES-128-CBC + HMAC-SHA256) before they are stored, and unwrapped only in memory
  when a credential is actually used.

  Upgrading is automatic: on first boot after the update, BookBridge generates an
  encryption key at `DATA_DIR/secret.key` (permissions `0600`) and rewrites every
  plaintext credential it finds. Nothing to re-enter, no migration to run.

  Three things worth knowing:

  - **Back up `secret.key` with your database.** They live in the same `/data`
    volume, so a whole-volume backup already captures both. If your routine instead
    copies `database.db` on its own, that backup is no longer self-sufficient — add
    the key file to it. Restoring a database *without* its key makes those
    credentials unreadable; BookBridge treats them as "not configured" and asks you
    to re-enter them rather than sending garbage to your services, and logs
    `🔐 Could not decrypt …` naming each affected setting.
  - **Downgrading after this release costs you your credentials.** Older BookBridge
    versions do not recognise the encrypted form and will send it to your services
    as though it were the password. If you roll back, either restore a pre-upgrade
    database backup or re-enter your credentials in the older version.
  - **Set `BOOKBRIDGE_SECRET_KEY` if you want the key off the volume.** By default
    the key sits next to the database it protects, which defends a leaked database
    file or backup but not a compromised host. Setting that environment variable to
    any long random string separates the two. It is deliberately not a Settings-page
    option: a key stored in the database it encrypts would be pointless.

  Usernames, server URLs, library IDs, and enable/disable toggles are intentionally
  left readable, so an install remains inspectable and supportable.

  Running from source rather than the published image? Install the new dependency
  with `pip install -r requirements.txt` — without it BookBridge logs
  `🔓 Credential encryption UNAVAILABLE` and keeps storing credentials in the clear.
  (#336)

### Fixed

- **The primary admin can now reset Grimmory to all libraries.** Clearing the
  optional Grimmory Library ID removes the stale master restriction instead of
  immediately inheriting it again, and the running client uses the unfiltered
  library scan on its next refresh. The optional Audiobookshelf Library ID can be
  cleared the same way. Existing affected installs should clear the field and save
  once after upgrading; no database repair is required. (#337)

- **KoSync auto-discovery now recovers when multiple users share one document
  hash.** A mapping claimed by another user still returns a privacy-preserving
  404, but BookBridge now verifies the requesting user's EPUB in the background,
  creates that user's own book claim, and allows the next GET/PUT sync. (#335)

- **Cleaned up historical edit markers and damaged text encoding.** User-facing
  scan status text and Grimmory, Hardcover, database, and ebook-resolution logs
  now render their intended symbols instead of mojibake; obsolete file-boundary
  banners and patch-history labels were removed without changing behavior.

- **Bugscout reliability fixes.** KoSync null progress is now handled as an empty
  state; disabled Audiobookshelf cleanup makes no invalid request; blank Grimmory
  shelf names fall back to `Kobo`; completed slow state fetches are retained; and
  expected missing Grimmory progress no longer emits warning noise.

- **Background transcription retries now remain bounded.** Retried jobs preserve
  their attempt count, while an all-empty Whisper result invalidates its completed
  cache and retries instead of being reused as a successful transcript.

- **External KoSync relays can now use HTTP Basic authentication.** Choose
  **HTTP Basic (Calibre-Web Automated)** in the user's KOReader / KoSync
  integration when targeting CWA's built-in `/kosync` endpoint; classic KoSync
  header authentication remains the default. (#334)

## [7.3.0] - 2026-07-19

### Added

- Added clickable Bugscout category counts to the private diagnostics dashboard
  for code bugs, configuration issues, documentation gaps, environment problems,
  and unclassified findings. Category views include reviewed active and archived
  findings, place the most frequent first, and identify code bugs as actionable.

- Redesigned the private local diagnostics dashboard as an inbox-first report
  center. Written user reports now appear once at submission level, reviewed
  Bugscout anomalies are the default view, the raw triage queue has its own
  filter, seven-day fleet totals remain visible, and large reports separate
  reviewed findings from those still waiting for analysis. Finding detail now
  offers review decisions for **Reviewed — no action**, **Fixed**, and **Reopen**,
  with completed findings retained in an Archived view.

- Added manual diagnostics bug reports with an optional written note and a
  compact, instance-private reply history under Settings. All admins on one
  BookBridge installation share that history; regular users and other
  installations cannot read it.
- Added a private local maintainer dashboard with fleet totals, clickable
  Bugscout anomaly analysis, technical evidence, links to written user feedback,
  and submission-level response forms. It runs only on `localhost:5761` and
  keeps receiver credentials server-side.

- **Opt-in anonymous diagnostics.** Help improve BookBridge by sharing a small
  daily diagnostic report: deduplicated warning lines from your sync logs with
  book titles, file paths, and URLs replaced by anonymous tokens — never your
  library contents or credentials. Admins are asked once via a dashboard
  prompt (existing installs see it after upgrading), and the choice can be
  reviewed anytime under Settings → Diagnostics, which also shows the last
  automatic send, an optional problem-description box, a "Send bug report"
  button, and recent replies. Nothing is ever collected or sent unless you opt
  in.

- **CUDA container images are now published alongside CPU images.** Use a
  `-cuda` tag such as `latest-cuda` or `dev-cuda` on amd64 hosts with NVIDIA
  GPU transcription. The image bundles the required CUDA libraries, while
  automatic Whisper device selection now verifies both those libraries and a
  GPU passed through to the container before choosing CUDA. Contributed by
  [@ykpdang](https://github.com/ykpdang). (#320)

- **BookFusion polling can now wait for your reading position to settle.** A new
  per-poll option holds the sync while your BookFusion position is still moving
  between polls — meaning you are actively reading — and runs it once a poll shows
  no further movement, avoiding a burst of intermediate writes mid-chapter.

### Changed

- **BookBridge has a redesigned interface.** A shared design system now spans
  every page: a compact top navigation bar (with Logs promoted to its own tab)
  replaces the old scattered links, and the dashboard, settings, account,
  matching, suggestions, forge, logs, stats, and Shelfmark pages are restyled
  onto one common base template. The navigation collapses to a swipeable strip on
  phones, and sign-in and first-run setup share the same look.

- Updated dashboard service cards and top library shortcuts with official
  BookOrbit, Shelfmark, KOReader, BookFusion, and Hardcover artwork. The shared
  navigation now links to the signed-in user's configured audiobook and ebook
  libraries instead of always presenting Audiobookshelf plus every enabled
  reading integration.

- Replaced the Account menu's Docs emoji with a consistent vector icon and
  repaired the GitHub Pages logo, favicon, and homepage hero buttons.

### Fixed

- **Stale BookFusion links now recover after a confirmed write-time 404.**
  BookBridge removes only the affected user's obsolete link so it stops retrying
  a deleted or incorrect BookFusion book and can be linked again cleanly.

- **KOReader managed-folder sync can now serve BookOrbit-sourced EPUBs.**
  When the original file is not mounted locally, BookBridge downloads the linked
  BookOrbit ebook into its existing EPUB cache instead of omitting the book.

- **Forge jobs now stop immediately when Storyteller is not configured.**
  Manual and automatic Forge & Match jobs no longer stage files or attempt a TUS
  upload that can only fail with a misleading authentication-token warning.

- Expected splitting of long audio for transcription is now logged as routine
  information rather than a warning requiring review.

- **BookOrbit login failures no longer hammer its rate-limited auth endpoint.**
  A failed login now pauses further attempts from that client for one minute,
  and a 429 reuses an existing cached token when available instead of claiming
  reuse while silently disabling BookOrbit requests.

- **Audiobookshelf instant sync now waits between HTTP-failure retries.** Socket
  token acquisition applies its existing backoff after 5xx responses as well as
  connection exceptions, giving short ABS or reverse-proxy outages time to
  recover before the listener falls back to its supervised restart.

- **KOReader sync server no longer aborts strict clients on books that aren't in
  the library yet.** The built-in sync server now answers "unknown document"
  requests with HTTP 404 instead of 502. KOReader treated both the same way, but
  strict sync clients (e.g. Crosspoint e-readers) read any 5xx as a fatal server
  error and abandoned the sync attempt entirely; they now correctly recognize 404
  as "no remote progress yet" and offer to upload local progress instead. (#332)

- **Missing remote annotations and already-absent collection items no longer
  create false diagnostics.** BookFusion highlight creation treats a 404 for a
  deleted or stale linked book as unavailable at DEBUG while preserving the
  local pending annotation for a future valid relink. Audiobookshelf collection
  cleanup now treats a 404 as successful idempotent removal.

- **Unavailable linked books no longer create false diagnostics or lead sync.**
  BookFusion highlight pulls quietly skip a saved book that now returns 404
  without deleting local annotation state, while genuine server failures still
  warn. Storyteller books whose linked ReadAloud EPUB cannot be resolved or
  recovered are excluded before leader selection, preventing a stale UUID from
  rolling another service back to 0%.

- **BookFusion ReadAloud uploads now reject incomplete Storyteller packages.**
  Before upload and automatic linking, BookBridge verifies that every narration
  reference in the EPUB's SMIL overlays points to an audio file actually present
  in the archive. If Storyteller is still processing the book, the upload stops
  with a clear retry message instead of creating a BookFusion book that later
  fails because its MP4 files are missing. Existing incomplete BookFusion copies
  must be deleted and uploaded again.

- **BookBridge now warns at boot when an admin's saved credentials have drifted
  from the shared engine copies.** After the 7.2.0 per-user credentials move, the
  global settings store and the primary admin's per-user credential rows could
  diverge silently — background workers (ABS socket, shelf-watch, scans, manifest)
  read the global copy while syncs and connection tests read the account copy,
  producing "connection test passes but sync fails" reports that only a data wipe
  seemed to cure. Startup now logs a stable warning per divergent key pointing at
  Account → Integrations as the reconcile path; a blank per-user value with a set
  global value stays silent, since that is the healthy admin fallback. (#328)

- Diagnostics maintainer APIs now fail closed when their read token is missing,
  manual-report quota checks are atomic, overlapping sender runs cannot consume
  unsent warning evidence, and private dashboard requests reject redirects and
  non-loopback plain HTTP endpoints.

- **Audiobookshelf audiobook-to-ebook sync now handles unopened and separate ebook items.**
  Explicit ABS ebook mappings participate from a 0% baseline before their first read,
  legacy direct matches resolve the separate ebook item ID, and percentage-only audio
  locations are converted to a validated EPUB CFI before ABS is updated. Zero-progress
  resets now target the ebook item as well. Existing mappings self-heal on their next
  sync cycle without rematching or database changes. (#322)

- **Hardened dashboard and KoSync trust boundaries.** Storyteller search results
  are rendered as text instead of executable HTML; requests are capped at 8 MiB;
  unknown-document discovery uses a bounded worker queue; repeated login and
  KoSync authentication failures are throttled; KoSync document access now
  requires the authenticated user's book claim; and regular users cannot change
  a hash shared with another claimant.

- **KOReader device setup now suggests a reachable sync-server address.** Reverse-proxied
  HTTPS keeps the browser-visible origin without exposing the internal KoSync port, while
  direct LAN access uses the configured KoSync port. Loopback addresses now show a warning
  and must be replaced before copying, and the Copy button only reports success after the
  clipboard operation succeeds (with a plain-HTTP fallback).

- **BookFusion dashboard link now validates the book exists before persisting.**
  Dashboard search and the duplicate-resolution path during upload previously
  persisted a BookFusion id without checking whether the BookFusion reader API
  could actually serve it. An inaccessible id (e.g. uploaded but not yet
  indexed, or belonging to a different account) would silently fail every
  download and reading-position request with 404. Both the manual link route
  and the upload-duplicate resolver now probe `get_download_url` first; a
  failed probe returns a clear 400 error suggesting the user upload or
  re-search, and the existing link (if any) is never overwritten. Already-broken
  links require re-uploading and re-linking; valid links self-sync on the next
  cycle.

- **Upgraded multi-user BookOrbit matches now keep each reader's library identity.**
  The 7.2.0 ownership migration could silently skip legacy rows whose shared book
  had no creator ID, leaving sync clients to reuse a shared BookOrbit ebook or
  audiobook ID. A follow-up migration and startup repair now recover those rows
  from their user claim (or default admin), preserve existing per-user links, and
  prevent a scoped client from using a legacy ID when multiple readers claim the
  same book. Existing installs self-heal after migration and restart; deleting and
  rematching the book is no longer required. (#318)

- **Audiobook-only mappings no longer trigger KoSync EPUB discovery.** KoSync is
  excluded from an `audiobook_only` sync cycle, and blank or placeholder document
  IDs (`None` / `null`) are rejected by the KoSync endpoint before they can create
  an unknown-document stub or scan the EPUB library. This prevents an audiobook
  match from issuing `/syncs/progress/None` and needlessly searching local EPUBs.

## [7.2.0] - 2026-07-13

The headline is **reader-owned integrations, full BookFusion support, and a more reliable BridgeSync**: BookBridge now gives each reader a self-service place for their own service accounts, connects to BookFusion for progress, highlight, and book-upload sync, reorganizes Settings and Integrations around a clearer per-service layout, and makes large-library synchronization faster and more resilient.

Highlight and note sync still requires the **BridgeSync KOReader plugin from 7.1.0 or newer**. Older BridgeSync builds and plain KOSync clients continue syncing reading position, but they do not have annotation exchange, sweep, close-capture, or managed collection support. Install the latest bundled plugin (0.5.4) for the reliability improvements below. Devices that briefly installed BridgeSync 0.5.0 must reinstall manually because that disabled build cannot run its own updater.

### What's New

- **Audiobook-only mappings are now supported.** Add / Update Book, the legacy
  Match page, and Batch Match can link an Audiobookshelf, Grimmory, or BookOrbit
  audiobook without an ebook. These mappings activate immediately and keep
  audiobook progress on the audio-time axis without EPUB, transcript, or Forge
  work; when a locator EPUB is unavailable, sync uses percentage fallback.

- **BookFusion progress and highlight sync is now wired in.** Readers can link a BookFusion account and sync reading progress with a real navigation anchor (chapter index, spine-normalized position, and CFI), so a book reopens in BookFusion where it was left off instead of jumping to the start. Highlights relay through the annotation hub using a freshly implemented UTF-16 offset/xpointer mapper and a stable creation-time identity key, so BookFusion's own mutable timestamps never get mistaken for an edit or a deletion on your other devices. BookFusion can be linked by device flow, and the integration forms point manual token setup to BookFusion's Calibre integration page.

- **You can now upload books directly to BookFusion, including the Storyteller ReadAloud edition.** When BookFusion's search finds no match for a book with a local EPUB, the dashboard offers to upload it using BookFusion's Calibre upload API (init → S3 PUT → finalize, with SHA-256 file/metadata digests). If the book is linked to Storyteller, you can instead upload the full ReadAloud EPUB3 — with embedded SMIL media overlays and narration audio — so BookFusion's own read-aloud feature has something to read. Upload failures report a clear, specific reason, including when a file exceeds your BookFusion account's own upload size limit, instead of a generic error.

- **Readers can now manage their own integrations.** The Account page now links to a self-service Integrations page where each signed-in reader can save their own service usernames, passwords, tokens, keys, and per-user sync toggles without needing admin Settings access. Admins can still manage integrations for any reader from Settings -> Users, and the admin page now points readers to the self-service path.

- **Readest and Hardcover can now participate in annotation sync.** Readest cloud highlights and Hardcover annotations join the annotation hub using each reader's own account configuration. Pushes use per-spoke version acknowledgments — the same mechanism devices use — so an annotation is only re-sent when its content actually changed, and edits made directly in Readest correctly propagate back to your KOReader devices.

- **Hardcover lists can now create KOReader collections.** BridgeSync-managed KOReader manifests can use either Grimmory shelves or Hardcover lists as the collection source. Hardcover collection mapping is per-user, only applies to books already matched in BookBridge, supports all lists or selected list names, and refreshes on a daily cache.

- **Grimmory shelves can now create Hardcover lists.** When enabled for a reader, newly matched Grimmory-backed books are added to Hardcover lists named from their Grimmory shelf membership, mirroring the shelf-to-KOReader-collection flow. The sync is additive only and can use all shelves, magic shelves only, or regular shelves only, with optional list prefixes and excluded shelf names.

- **KoSync document reads now warn on ambiguous user scope.** `get_all_kosync_documents()`, `get_all_states()`, and `get_all_books()` accept an optional user scope, and `/api/kosync-documents` exposes it as a query filter. Calls made without an explicit scope — including the fallback inside `_resolve_uid()` — now log a warning, making it easier to spot an operation that could silently default to the wrong reader in a multi-user install.

### What Changed

- **Settings and Integrations got a full reorganization.** Every service now has one card, one name, and one position — identical between the admin **Settings → Integrations** panel and each reader's **Account → My Integrations** page — with a monogram badge, a one-line description of what the service does, and a status pill (Configured / Not configured / Per-user accounts) so you can read your setup at a glance. Card headers expand/collapse, a sidebar "Find a setting…" search filters the cards, and the save bar counts unsaved changes. The admin sidebar is now Integrations / Sync / Features / AI / System / Users / Logs; sync-behavior settings live under **Sync**, and Telegram, Shelfmark, and Suggestions under **Features**. Old settings bookmarks keep working, and Hardcover/StoryGraph are tagged as write-only trackers.

- **Integration settings follow the reader.** User-owned credentials live with the reader, either in Account -> My Integrations or in the admin-managed user integrations page. Global Settings keep shared engine behavior such as server URLs, poll intervals, and daemon-level options.

- **KOReader collection settings now live with each reader.** The Grimmory-vs-Hardcover collection source selector now lives per reader under Integrations -> KOReader Collections, matching the per-user manifest behavior and making Hardcover-list collections discoverable even when Grimmory is disabled.

- **Connecting a KOReader device moved to My Account.** The sync-server address (pre-filled from your browser's address) and the BridgeSync plugin download now live in a step-by-step "Connect a KOReader device" card on the Account page, instead of being buried in admin settings. The KOReader / KoSync settings card keeps only sync behavior; the rarely-used external-KoSync-server option is tucked under Advanced.

- **The docs got a clarity pass.** The site now leads with "What do you actually need?" — Docker plus any two reading/listening apps — and says plainly, in several places, that **Storyteller is optional**: the bridge does its own audio ↔ ebook alignment with built-in Whisper transcription and SMIL data. Outdated content was refreshed too: BookFusion uploads are documented, the KOSync settings reference matches the per-user login model, StoryGraph appears in the supported-services table, and every "Settings → …" path points at the new layout.

- **BridgeSync handles large libraries and competing sync requests more reliably.** Annotation and statistics uploads are bounded and acknowledgment-gated, paged server results are drained completely, and overlapping work is serialized and coalesced. On-device job status, safer payload handling, xpointer repair, semantic update checks, and translated interface strings make sync behavior easier to understand and recover.

- **EPUB position resolution is substantially faster.** Book paths are cached and shared by the parser and sync manager (bounded to a configured LRU size), managed cache files bypass unnecessary library scans, and generated XPath lookups reuse already-resolved EPUB text instead of parsing the same book twice. (#318)

### Fixed

- **Shelf-watch matching is now scoped per reader.** Global and custom polling use
  each user's own library client and candidate pool, shared mappings are claimed
  through `UserBook`, and per-user BookOrbit ebook/audio IDs are stored in a link
  table so one reader's library identity cannot be used for another reader. (#318)

- **Manually selected KoSync hashes now stay selected.** The previous and served-file hashes remain linked as siblings, so devices and progress resolve through either EPUB build without a manifest refresh replacing the chosen primary hash. (#316)

- **Mark Complete and audiobook completion are more reliable.** BookBridge filters clients by book type and support and records completion only after a successful remote update; Audiobookshelf's finished flag now resolves progress to the book duration, Mark Complete persists service-native audio-position timestamps instead of wall-clock time, significance checks normalize every client to a percentage delta before applying thresholds, and Mark Complete honors Audiobookshelf's normal failure response before saving a completed state. (#318)

- **Fresh external KoSync progress no longer loses zero-delta discrepancy resolution.** A debounced device PUT can already be present in the database when its sync cycle starts, making its ordinary delta zero. Leader selection now retains that explicit recent external activity signal instead of demoting the device's percentage fallback and rolling it back to a stale service position.

- **Background work shuts down and resumes safely.** Deleting a mapping cancels its transcription worker without allowing a late save to recreate it, while restart recovery serializes pending full Forge uploads instead of launching them all together. (#313, #314)

- **Routine incomplete or temporarily locked data no longer aborts maintenance work.** Suggestion scans skip unusable Audiobookshelf duration records, and KOReader statistics writes retry ordinary SQLite lock contention. (#312, #315)

- **Audiobookshelf instant sync applies live debounce changes safely.** Listener replacements no longer leak debounce workers, and self-write suppression remains active across longer debounce intervals.

- **Multi-user access checks tightened across several endpoints.** Cover proxy endpoints (`proxy_cover`, `proxy_booklore_audiobook_cover`, `proxy_bookorbit_audiobook_cover`) now verify book ownership before serving images — provider audiobook routes resolve ownership through `audio_source`/`audio_source_id` so linked ebooks from other providers don't cause false 403s. The Forge active-tasks API now scopes non-admin callers to books they own. The global `test_connection`, `api_series_backfill`, and `api_debug_abs_series` endpoints now carry an explicit `@admin_required` decorator matching the existing before-request guard.

- **BridgeSync 0.5.4 is more reliable under real device conditions.** Managed paths on Kobo and Kindle storage now tolerate case-only mount-directory differences, so a path saved as `Koreaderbooks` still resolves when KOReader reports `KoreaderBooks`. Managed files count as deleted only after both the EPUB and its sidecar are removed. Reading-session uploads retain their local queue until the bridge acknowledges each session individually — accepted rows clear, rejected rows stay queued for retry, and repeated payloads are accepted idempotently without inflating reading statistics. Book deletion also removes user membership rows explicitly, with a cleanup path for orphan references left by older SQLite installs where foreign-key cascades weren't active.

- **Locator spine-position resolver and stabilization fixes from automated review.** Synthetic inter-spine separators now snap to the following non-empty spine item, while trailing empty navigation/cover documents clamp to the last real character. Resolved CFI values that were off by 136K+ characters. XPath resolution failures in locator stabilization no longer silently succeed with zero error. Regenerated CFI that fails round-trip verification is rejected before reaching Grimmory or BookOrbit. Marking a book complete now preserves the client's locator metadata (xpath, cfi) in the persisted state. KoSync GET resolution uses a per-user sibling's equal-percentage locator only when the synced state has no viable locator of its own. See `docs/automated-review/BUG_REPORT.md` for the full defect analysis.

## [7.1.0] - 2026-07-08

The headline is **a fuller reading-state bridge**: BookBridge now moves highlights, notes, web-reader activity, audiobook progress, and richer freshness metadata together instead of treating sync as only "who has the latest percentage?"

Highlight and note sync requires the **BridgeSync KOReader plugin from this release or newer**. Older BridgeSync builds and plain KOSync clients continue syncing reading position, but they do not have the annotation exchange, sweep, or close-capture support.

### What's New

- **Highlights and notes now have their own sync hub.** KOReader highlights and margin notes can move between devices and the Grimmory and BookOrbit web readers through the updated BridgeSync plugin. Each reader's annotations stay scoped to their own account, deletions travel with the same care as additions, and stable xpointer keys keep one device from erasing another device's highlights just because the same passage was represented slightly differently.

- **BridgeSync grew into a real annotation companion.** The latest KOReader plugin now has explicit **Sync Highlights** and **Sweep All Highlights** actions, captures new annotations when a book closes, scrubs JSON-null note sentinels that could crash KOReader, and uses atomic self-updates so plugin upgrades are less fragile.

- **Every reader can download the KOReader plugin.** The BridgeSync plugin download now appears on each user's Account page, so regular readers do not need admin Settings access to install or update their device plugin.

- **BookOrbit-hosted audiobooks now participate in sync.** Listening progress for BookOrbit audiobooks is read, written, converted across multi-file tracks, and recorded as BookOrbit reading-session activity, so BookOrbit can act as either the ebook side, the audiobook side, or both.

- **Combined audiobook+ebook entries cover ABS ebooks too.** Audiobookshelf ebook progress now participates when a book has both audio and ebook state, instead of being left out once the mapping also included an audiobook.

- **Progress decisions use richer service metadata.** The bridge now persists service-native update timestamps, status, and locator metadata. Leader selection uses that data to suppress stale reappearing states and veto obvious rollback candidates while still allowing genuine rereads or forward movement.

- **KOSync document linking lives in Add / Update Book.** Readers can now review recent unlinked KOSync document hashes, connect them to one of their books, copy the hash, unlink it, or delete stale entries from the same place they already match and repair book links.

- **AI features can use OpenAI or any OpenAI-compatible server.** The optional LLM layer (smarter match suggestions and audio-text alignment rescue) is no longer Ollama-only - point it at OpenAI or a local OpenAI-compatible endpoint such as llama-server or llama-swap via the new provider selector in Settings. Existing Ollama setups keep working unchanged, and every feature still falls back to normal behavior when the provider is unreachable.

### What Changed

- **Annotation sync is source-aware and account-aware.** BookOrbit ownership is guarded before web-reader annotations are relayed, Grimmory web notes use their own sub-spoke so notes survive round trips, and lossy spoke pulls no longer rewrite identity keys.

- **Storyteller sync understands the newer API shape.** BookBridge now talks to Storyteller's current v2 token and position endpoints while keeping a legacy fallback, and the poller notices meaningful locator changes even when the rounded percentage has not changed.

- **Alignment lookups are faster on repeat syncs.** Parsed alignment maps are cached and refreshed when a map is rebuilt, which avoids repeatedly reparsing large books during the same sync cycle.

- **Add / Update Book clears after queueing.** The search box now empties when you add a book to the queue, so you can go straight into your next search.

- **Settings point users to the right place.** Grimmory highlight sync is configured in each reader's Integrations, matching the per-user credential model introduced in 7.0.0. The admin integrations view also gives clearer KOReader and BookOrbit setup notes.

### Fixed

- **Audiobookshelf listeners recover on their own.** A dropped Audiobookshelf Socket.IO connection now revives itself instead of quietly going silent until the next restart.

- **Same-folder suggestions are stricter.** Split-root libraries no longer create misleading same-folder suggestions when the folder context is not actually the same book, and selected source paths stay anchored so duplicate-looking filenames do not drift to the wrong file.

- **Connection tests live where the credentials do.** The test buttons on the general settings gave inconsistent results because logins are now per-reader; they have been removed, and each reader tests connections from their own Integrations page.

- **BridgeSync self-updates find the plugin metadata reliably.** The updater now locates `_meta.lua` instead of assuming a specific zip layout.

## [7.0.0]

The headline change is **user accounts**: the bridge now supports more than one reader, each with their own sign-in, their own progress, and their own view of the library. This is a bigger release than usual — if you are upgrading from an earlier version, please read the upgrade note below.

### What's New

- **Multiple readers.** You can now create separate accounts for different people — for example, everyone in a household. Each person signs in to their own dashboard, sees only the books they are reading, and keeps their own progress, even when two people are reading the same book.

- **Separate logins for each reader.** The main account gives each reader their own Audiobookshelf, KOSync, Grimmory or BookOrbit, Storyteller, and tracker logins, so everyone syncs against their own accounts and their own shelves. The shared engine settings — how often it syncs, library scans, and shelf watching — still live in one place for the main account to manage.

- **A proper sign-in screen.** The dashboard is now protected by a login. The first person to open it sets up the main account, and that account can add more readers from a new Users area in Settings.

- **A streamlined Add Book screen.** Searching your libraries, queueing up several books at once, and matching or forging the whole queue now happen in one place.

- **Same-folder matching.** When an audiobook and an ebook live in the same library folder, the Suggestions page now flags them as a likely pair before any fuzzy or AI scoring — and treats them as an exact match only when the titles also agree, so two unrelated books sharing a folder aren't matched by mistake.

- **Review suggestions in bulk.** Tick several suggestions and add them to the queue at once, or add every exact (100%) match in one click with **Add all exact**. Adding to the queue no longer reloads the page, so you keep your place in a long list — and you can run **Forge & Match All** right from the Suggestions page.

- **Hardcover and StoryGraph, independently.** You can now enable both trackers at the same time, each with its own toggle, instead of having to choose one or the other.

- **Install the KOReader plugin from Settings.** Download the BridgeSync plugin straight from the KOSync settings section — no need to fetch it from GitHub Releases.

### What Changed

- **Upgrading from an earlier version.** After you update and restart, open the dashboard once. Because there are no accounts yet, you will be asked to create your main login — just pick a username and password. As soon as you do, your existing library, your matches, and every service login you had already entered are moved onto that account automatically, so there is nothing to set up again. Your KOReader devices keep syncing exactly as before. From there you can add accounts for other readers whenever you like.

- **The project is now called BookBridge.** This is a name and branding change only — your settings, mappings, KOReader devices, and the way syncing works are all unaffected.

- **Matching returns to the dashboard right away.** Single and batch matches now hand the slower work (tracker lookups, forging) to the background, so the screen comes back immediately and books appear as each one finishes.

### Fixed

- **CWA progress appears sooner.** Books synced through Calibre-Web-Automated's Kobo sync now show their CWA row on the dashboard right away, instead of only after the first position comes in.

- **More accurate Hardcover/StoryGraph matching.** Auto-matching now prefers the book's own ISBN, no longer grabs a wrong book that merely shares a title, and works for ebook-only books.

- **Forge & Match survives a restart.** If the bridge restarts while a Forge & Match is still processing, it now picks the job back up and finishes it instead of leaving the book stuck.

- **Storyteller forged books are no longer hidden.** Storyteller collections the bridge creates are now public, so the books it adds show up as expected.

- **KOReader syncs reliably on wake.** The BridgeSync plugin now syncs dependably when a device wakes from sleep.

- **Manual and forged KOReader links stay put.** Hash links you set by hand, or that come from forging, now persist across syncs.

- **Large Grimmory libraries scan fully.** Library scans now page through big Grimmory libraries (with configurable timeouts) instead of stopping short.

### Security

- **Hardened the web app for logins.** Session-based actions are now protected against cross-site request forgery, and the KOSync login endpoints no longer reveal the sync key.

## [6.8.0]

### What's New

- **Link Storyteller from any dashboard card.** The "Link" action that ebook-only mappings already had is now available on books with an audio↔ebook match too: the Storyteller row appears on every card when the integration is enabled, and any book without a linked Storyteller UUID gets the clickable Link affordance (opens the same search modal). Linking an audiobook-mode book downloads the Storyteller artifact, preserves the original ebook filename, ingests Storyteller transcripts with ABS chapters, and queues the book for reprocessing — exactly as match-based linking already did.

- **LLM match rescue for Grimmory and BookOrbit.** When filename/title matching fails to link an ebook to a Grimmory or BookOrbit library entry, the bridge now shortlists the cached library by fuzzy similarity and asks the Ollama judge to confirm the one true book (Settings → Ollama → "Library match rescue", `OLLAMA_LIBRARY_MATCH`, on by default). Hot sync/poll paths never pay LLM latency — the rescue only runs on linking paths — and verdicts are memoized until the next library refresh.

- **Semantic position rescue for ebook text lookups.** When KoSync/Storyteller position lookups can't fuzzy-match a phrase in the EPUB (paraphrased narration, transcription noise), the bridge can now locate the position by embedding similarity over the hint neighborhood, then refine to a character offset (`OLLAMA_EBOOK_TEXT_FALLBACK`, on by default, threshold shared with the alignment fallback).

- **Persistent embedding cache.** Suggestion scans no longer re-embed the whole library's titles every scan: embeddings are cached in a new `embedding_cache` table keyed by model + text hash (Alembic migration included). Rows for other models and rows older than 90 days are pruned automatically.

- **Structured outputs for the Ollama judge.** Judge calls now send a JSON schema (Ollama ≥ 0.5) so verdicts always come back with the right keys and types — older Ollama servers automatically fall back to plain JSON mode.

- **Ollama performance and reliability options.** New settings: **Keep Alive** (`OLLAMA_KEEP_ALIVE`, default 5m) controls how long models stay loaded between requests, and **Chat Context Length** (`OLLAMA_NUM_CTX`) overrides the judge's context window. Judge generation is now capped (`num_predict`) so a confused model can't stream until the timeout, and transient connection blips are retried once instead of aborting a whole scan's re-ranking.

- **Richer judge prompts.** Hardcover/StoryGraph match verification now includes series, release year, and the audiobook's ISBN/ASIN in the judge prompt when available, improving disambiguation of sequels and editions.

- **Ollama Test button reports model details.** The settings Test button now queries `/api/show` and displays each model's context length and capabilities, and warns when the configured embedding model doesn't report embedding capability.

### Fixed

- **Silent embedding truncation in alignment anchor rescue.** For long books, alignment windows could exceed the embedding model's token limit and Ollama silently truncated them at an unknown point. Windows are now embedded as a bounded prefix (4,000 chars) so anchors stay reliable on big books.

## [6.7.0] - 2026-05-11

### What's New

- **Book ratings now appear on dashboard cards.** Each card shows StoryGraph and Goodreads ratings as small badges under the cover, with tooltips that include the rating, review count, and source. Both ratings are captured automatically when a book is linked — Goodreads via the cached Grimmory metadata, StoryGraph via a one-time scrape of the book's community-reviews page. A one-time backfill runs in the background at startup so books linked before this release also get their StoryGraph ratings filled in (self-limiting; no settings toggle needed).

- **Sort by rating.** A new **Rating** option in the dashboard sort dropdown sorts books by the average of their StoryGraph and Goodreads ratings (using whichever is available when only one is present). Books without ratings always sort to the bottom regardless of direction.

- **Series grouping on the dashboard.** Books that are part of the same series can now be grouped into a single stacked card with combined progress and metadata, instead of showing each entry separately. A new Alembic migration adds the supporting series-metadata columns and existing series entries are populated automatically.

- **StoryGraph supports audio editions and shows audio duration.** The StoryGraph edition picker now detects audiobook, digital audiobook, audio CD, and narrated print/audio formats and displays duration alongside other edition metadata, so audiobook listeners can pick the correct StoryGraph edition.

- **Authoritative ABS identifier mapping via Calibre.** When the [Audiobookshelf-calibre-plugin](https://github.com/jbhul/Audiobookshelf-calibre-plugin) is in use, the bridge can read its `audiobookshelf_id` identifier from Calibre's `metadata.db` (or the CWA `/ajax/book/{id}` endpoint as fallback) and treat it as authoritative during suggestion scans — bypassing fuzzy title/author matching for already-mapped books. Configurable in Settings → CWA → Authoritative ABS Identifier Mapping.

- **Bridge Sync plugin can auto-upload KOReader reading stats.** A new "Auto-Sync Reading Stats" toggle (on by default) uploads KOReader's `statistics.sqlite` page-stat rows alongside the plugin's existing auto-syncs (wake, network reconnect, Sync Now), with a 5-minute cooldown between uploads so it stays quiet on the device.

- **Forge tuning for Storyteller ReadAloud workflows.** Three new settings appear in Settings → Storyteller / Forge:
  - **Skip ReadAloud EPUB Cache** (`STORYTELLER_NO_EPUB_CACHE`) — make Forge use the original EPUB for text extraction instead of downloading and caching Storyteller's ReadAloud EPUB. Useful when the original EPUB is on a mapped library volume.
  - **Forge Recovery Max Wait** (`STORYTELLER_RECOVERY_MAX_WAIT_MINUTES`, default 360) and **Forge Recovery Poll Interval** (`STORYTELLER_RECOVERY_POLL_INTERVAL_MINUTES`, default 2) — tune how long the bridge waits for in-flight Storyteller jobs to recover after restart before giving up.

### What Changed

- **Grimmory library scans are skipped when Grimmory is not configured.** Previously, library refresh paths could attempt a Grimmory scan even with no credentials configured, generating noisy error logs. The bridge now short-circuits cleanly when Grimmory is disabled.

### Fixed

- **KOReader sync was silently demoted to percent-fallback for many EPUBs with inline span markup.** KOReader emits XPaths in the form `/text()[N].MMM` whenever a paragraph contains inline children that split text into multiple nodes. The XPath resolver's offset-stripping regex only matched the unbracketed `/text().NNN` form, leaving the `.MMM` glued onto the path and causing `lxml` to reject it as invalid. The resolver fell back to percent-based normalization, bypassing single-client-delta and deadband-rollback protections in the sync manager. Both bracketed and unbracketed forms now parse correctly.

---

## [6.6.0] - 2026-05-01

### What's New

- **StoryGraph integration (alongside Hardcover).** The bridge now supports StoryGraph as a tracker target with linking, modal-based matching, edition picking, automatch, and either-or progress sync. A new `storygraph_details` table stores the link and matching metadata.
- **Either-or tracker mode.** Books can be tracked on either Hardcover *or* StoryGraph (one at a time per book) instead of having to pick a single tracker globally.
- **KoSync PUT debounce.** A new `KOSYNC_PUT_DEBOUNCE_SECONDS` setting coalesces bursts of KoSync writes so rapid page-turns no longer trigger a sync cycle per write.

### Fixed

- **Hangs during parallel state fetch.** `_fetch_states_parallel` now uses `concurrent.futures.wait()` instead of `as_completed()` so a single slow client no longer blocks the whole sync cycle until timeout.
- **StoryGraph edition and URL handling** has been hardened for edge cases discovered during the integration rollout.
- **KOReader DocFragment spine drift** is now handled gracefully when fragments are renumbered between updates.
- **ABS IDs are preserved for ebook-only matches** so manual matches don't lose their link after rematch.
- **LXML position fallback for XPath resolution** improves locator accuracy when the canonical XPath cannot be resolved exactly.

---

## [6.5.0] 2026-4-12

### What's New

= **Add CWA reading progress sync via Kobo sync protocol**
Enables bidirectional reading progress sync between the bridge and
Calibre-Web Automated using CWA's Kobo sync endpoints. This allows
stock Kobo e-readers (and KOReader via CWA) to participate in the
sync loop alongside Audiobookshelf, Storyteller, and other clients.

- **KOReader plugin can now update itself.** A new "Check for Plugin Update" option appears in the Bridge Sync plugin menu (after Test Connection). It checks whether a newer version of the plugin is available on your bridge server, and if so, offers to download and install it directly from KOReader — no more downloading a ZIP from GitHub and copying it manually.

- **KOReader stats now shows all your reading activity, not just linked books.** The stats page previously only listed books that were linked in BookBridge. It now shows every book KOReader has recorded, whether linked or not. Books that are not linked appear with an "Unlinked" marker so they are easy to tell apart.

### What Changed

- **Storyteller sync no longer rejects books when the transcript file count doesn't match.** If the number of Storyteller transcript files differs from the number of ABS chapters, the bridge previously rejected the book entirely. It now uses whatever transcript files are available and derives timing from them instead. This unblocks sync for books with partial Storyteller transcripts or different chunking than ABS expected.

### Fixed

- **Progress was being silently reset to the cover in Scrivener-style EPUBs.** EPUBs produced by Scrivener — and other tools that wrap every paragraph's text in a `<span>` element — caused the bridge to generate a position reference KOReader could not resolve. KOReader would fall back to position 0 (the cover page) and write that back, erasing saved progress on every sync. The bridge now generates the correct reference for these EPUBs.

- **Storyteller sync placed you at the wrong position in some books.** Fixed a case where Storyteller could not find the right location in books that use fragment IDs for navigation. Sync positions are now accurate for these books. (Thanks @Sirozha1337)

- **Storyteller auth could fail mid-session when tokens expired.** Improved token lifetime management so the bridge no longer hits authentication errors during long Storyteller sync sessions. (Thanks @Sirozha1337)

---

## [6.4.1] - 2026-04-04

### Fixed

- Fixed a manual Forge regression where Grimmory EPUB selections could be sent with the display label `Grimmory` instead of the internal `Booklore` source key, causing `Unknown text source: 'Grimmory'` failures.
- Improved Storyteller transcript-ingest diagnostics so title-directory misses now log the resolved `STORYTELLER_ASSETS_DIR/assets` search root, candidate titles, and a short sample of available asset directories before falling back to SMIL or Whisper.

## [6.4.0] - 2026-04-04

### Added

- Added an optional **Bridge Sync** KOReader plugin for pulling bridge-managed books onto a device-managed folder.
- Added **Find IDs** helpers for Audiobookshelf and Grimmory library ID fields in Settings, including quick pick dropdowns.
- Added an **Audiobookshelf disabled mode** by treating `disabled` as an intentional off switch for ABS URL or token settings.
- Added Grimmory shelf and magic shelf support for **Bridge Sync** plugin collection syncing.
- Added a Grimmory shelf picker in Settings to make Bridge Sync collection setup easier.

### Changed

- The **Whisper Model** field in Settings now accepts custom values instead of only the built-in preset list.
- The **Bridge Sync** KOReader plugin now keeps its settings submenu open while you make multiple configuration changes, and the **Managed Folder** setting now uses a folder picker instead of manual path entry.
- Storyteller Forge now uploads staged EPUB and audio files directly to Storyteller over the REST/TUS API instead of relying on watched-library folder hand-offs.
- Storyteller direct-upload settings now expose `STORYTELLER_UPLOAD_CHUNK_SIZE` for tuning TUS PATCH chunk size when needed.
- Grimmory compatibility was broadened across search, cache refresh, downloads, and progress/session handling so newer Grimmory installs work more reliably as both ebook and audiobook sources.
- Settings now test the values currently typed into the form, and saving settings shows a restart-wait page until the application is healthy again.
- Dashboard cards now show reading session details.
- Match, Batch Match, Suggestions, and Forge now show clearer working feedback when you start an action.
- Built-in KOSync testing in Settings now works with the values currently in the form.

### Fixed

- Fixed Grimmory session writes so reading and listening sessions stay in the strict format Grimmory expects.
- Fixed Storyteller TUS `Upload-Metadata` formatting for direct Forge uploads. Metadata pairs are now serialized without post-comma whitespace, which restores compatibility with Storyteller `web-v2.9.3` and prevents `400 Invalid upload-metadata` failures during Auto-Forge and manual Forge.
- Fixed Storyteller direct-upload and post-import issues, including `Upload-Metadata` formatting, import readiness timing, duplicate Forge triggers, and several incorrect locator/progress writes.
- Fixed Grimmory progress writes, single-file audiobook Forge downloads, cache hydration edge cases, and truncated downloads that could break matching or syncing.
- Fixed suggestions and sync edge cases around finished books, instant-sync replays, sentence-level KOReader locators, and cross-format rollback handling.
- Fixed deadband rollback behavior so tiny audiobook-vs-ebook gaps still avoid leader flapping without pushing older ABS progress back onto newer high-confidence ebook locators.
- Fixed Grimmory session reporting so reading and listening sessions are recorded more reliably.
- Fixed dashboard sync warnings so old inactive states do not create misleading out-of-sync messages.
- Fixed the built-in KOSync Test button so it no longer requires saving first.

---

## [6.3.3] - 2026-03-08

### Added

- Added a dedicated **Library Suggestions** page for scanning unmatched titles, reviewing likely audiobook and ebook pairs, and queueing approved matches in bulk.
- Added support for using **Grimmory audiobooks** as the audio side of a sync, including matching, batch processing, suggestions, Forge, and dashboard tracking.
- Added more flexible linking flows, including **ebook-only links**, **Storyteller-only links**, and a one-click **Refresh Grimmory Cache** action in Settings.

### Changed

- Suggestions scans now run in the background with progress updates, cached repeat scans, and a **Full Refresh** option for rescanning the whole unmatched library.
- Match, Batch Match, Suggestions, and the dashboard now show clearer source badges and audio-source details so it is easier to tell where each book came from.
- Storyteller transcript import is more forgiving of real-world file layouts and continues to prefer Storyteller timing data before falling back to SMIL or Whisper.

### Fixed

- Fixed cases where small cross-format differences could cause progress bounce-backs or an incorrect reset when switching between audiobook and ebook apps.
- Fixed ebook-only links getting stuck in processing by skipping audiobook preparation work they do not need.
- Fixed edge cases where Storyteller-only links or stale Grimmory data could break matching, hashing, or syncing until the book was refreshed.

---

## [6.3.2] - 2026-02-27

### Enhancements

- **Test Connection Buttons**: Added diagnostic "Test" buttons to every service section in Settings (ABS, KOSync, Storyteller, Grimmory, CWA, Hardcover, Telegram). Each button performs a live connectivity check and returns specific error messages — distinguishing wrong URL, wrong credentials, DNS failure, timeout, and disabled/unconfigured states.
- **Instant Sync Toggle**: Added `INSTANT_SYNC_ENABLED` setting to enable or disable event-driven instant sync globally. When off, the ABS Socket.IO listener and KoSync push trigger are both inactive and the bridge falls back to the standard background poll cycle.
- **Instant Sync Settings**: Added `ABS_SOCKET_DEBOUNCE_SECONDS` (default 30s) to control how long the socket listener waits after a playback event before triggering a sync. Tune this lower for faster response or higher to avoid hammering downstream services during active scrubbing.
- **Per-Client Polling**: Storyteller and Grimmory can now be configured with their own poll intervals, independent of the global sync cycle. Set either client to `custom` mode in Settings and choose a polling interval (in seconds). The poller checks for position changes on active books only and triggers a targeted sync when a real change is detected.
- **Shared Write Suppression**: Centralized write-tracking into a single `write_tracker` module. All clients (ABS, KoSync, Storyteller, Grimmory) now share the same suppression logic to prevent feedback loops after the bridge pushes a progress update.
- **Storyteller Transcript Priority Source**: Added Storyteller forced-alignment transcript ingestion as the top transcript source during matching/linking (priority: Storyteller -> SMIL -> Whisper).
- **New Optional Setting `STORYTELLER_ASSETS_DIR`**: Added Settings/UI support for Storyteller assets root (`{root}/assets/{title}/transcriptions`). This source is opt-in and skipped when unset.
- **Native Storyteller Alignment Maps**: Added direct map generation from `wordTimeline` data (`chapter`, local UTF-16 char, local ts, global ts) without anchor rebuild.
- **Direct Timestamp -> EPUB Locator (Storyteller only)**: ABS audiobook timestamps on Storyteller-transcript books can now resolve to EPUB locators directly from transcript offsets, bypassing fuzzy text search.
- **Storyteller Backfill Action**: Added a Settings maintenance action to bulk ingest/re-ingest Storyteller transcripts for existing Storyteller-linked books and rebuild storyteller-native alignments.
- **Storyteller Transcript Ingest in Forge Pipeline**: Added transcript ingestion and anchored alignment generation directly in the forge workflow.
- **Suggestion Discovery from Socket Events**: Unknown-book Socket.IO progress events now trigger suggestion discovery to surface likely matches automatically.
- **Event-Driven Real-Time Sync**: Added ABS Socket.IO listener for near-instant sync. When you play/pause an audiobook in Audiobookshelf, progress automatically syncs to all configured clients (KoSync, Storyteller, Grimmory, Hardcover) within ~30 seconds — no more waiting for the poll cycle. Also triggers instant sync on KoSync PUT from KOReader. Configurable via `ABS_SOCKET_ENABLED` and `ABS_SOCKET_DEBOUNCE_SECONDS`.
- **Dashboard Search**: Added instant client-side search filter to the dashboard. Users can now type in a "Search books..." field to filter the library by title or author in real time without a page reload.
- **Sync Now & Mark Complete Actions**: Added quick-action buttons to each book card — ⚡ triggers an immediate background sync cycle, and ✅ marks a book as finished across all configured platforms with an optional mapping cleanup prompt.
- **Dashboard Version Badge**: Cleaned up the version display badge. Dev builds now show `Build dev-N` and official releases show `vX.Y.Z` without redundant prefixes.

### Bug Fixes

- **Settings Save Not Restarting**: Fixed a critical bug where saving settings from the UI did not actually restart the application. The restart function called `sys.exit(0)` from a background thread, which in Python only raises `SystemExit` in that thread — the main process kept running with stale configuration. All service singletons (Grimmory, Storyteller, ABS socket, etc.) retained their old URLs, credentials, and settings until the container was fully rebuilt. Replaced with `os.kill(SIGTERM)` to properly signal the main process.
- **Grimmory Refresh Retry Storm**: Fixed an infinite retry loop when Grimmory is slow or unreachable. Failed cache refreshes left the cache timestamp at zero, causing every subsequent sync cycle to immediately retry the full library scan — spiking CPU and flooding logs. Added a 5-minute cooldown after failed refreshes that suppresses retries while preserving normal cache TTL behavior on the happy path.
- **ABS Socket.IO Auth Reliability**: The socket connection was previously sending the auth token at the transport level (HTTP headers + Socket.IO CONNECT packet) in addition to the `"auth"` event. On some ABS setups this caused both the primary token and the fallback to be rejected immediately. Auth is now sent exclusively via the `"auth"` event (the canonical ABS flow). If authentication fails, the listener disconnects cleanly and the bridge automatically falls back to the standard poll cycle — sync continues uninterrupted.
- **Storyteller Filename Prefix Compatibility**: Ingestion now accepts both `00000-xxxxx.json` and `00001-xxxxx.json` chapter prefixes.
- **Storyteller Format Guardrails**: Backfill/ingest now validates chapter JSON shape (`dict` with `wordTimeline`) before ingesting, preventing invalid files from failing alignment after copy.
- **ABS Sync Lag with Storyteller Transcripts**: Fixed delayed ABS synchronization behavior for Storyteller-transcript-backed books.
- **Tri-Link Drift and Storyteller Jump Detection**: Corrected drift handling and jump-detection logic to prevent incorrect position propagation.
- **Storyteller Backfill and Grimmory Reset Fallback**: Fixed backfill messaging/flow and Grimmory clear/reset fallback behavior.
- **KOSync Hash Mismatch**: Resolved a hash mismatch issue that occurred when the device epub differs from the bridge epub, preventing stale progress lookups.
- **KOSync Shadow Documents**: Fixed an issue where stale shadow documents could be returned in GET progress responses, causing incorrect sync positions.
- **KOSync Admin Endpoints**: Corrected auth handling on admin endpoints to allow dashboard access while keeping sensitive operations protected.
- **Grimmory Double Search**: Fixed a redundant double-search issue in Grimmory book lookups, improving match performance.
- **Database Schema**: Consolidated schema repair into a single clean Alembic migration, reducing startup migration time and preventing edge-case schema conflicts.
- **Mark Complete Crash**: Fixed a `TypeError` in the `mark_complete` endpoint caused by invalid `LocatorResult` keyword arguments.
- **LRUCache Thread Safety**: Added `threading.Lock` to the `LRUCache` class in `ebook_utils.py`. The cache is accessed concurrently by the sync daemon, forge background jobs, and web server requests, but `OrderedDict.move_to_end()` and `popitem()` are not thread-safe for concurrent mutation.
- **Forge Service Audio Copying**: Fixed an indentation error in the audio file copying logic that prevented files from being copied when found via exact path or suffix matching.
- **ABS Socket.IO Feedback Loop**: Fixed a self-triggering sync loop where BookBridge's own ABS progress writes fired a `user_item_progress_updated` socket event, which the listener then treated as a real user change and scheduled another sync cycle. A module-level write-suppression tracker now stamps each book after a write; any socket event arriving within 60 seconds of that stamp is silently dropped. A single real progress change now produces exactly one sync cycle instead of three.
- **Grimmory Full Library Scan on Progress Update**: Fixed `update_progress()` calling `_refresh_book_cache()` after every successful write, which fetched all books from the Grimmory API on every sync cycle. Progress is now applied to the cached entry in-place. Full library scans still occur on initial load and the hourly staleness check.

### Maintenance

- **Comment Cleanup**: Removed reflective/speculative inline comments for clearer, more maintainable code.

---

## [6.3.0] - 2026-02-23

### � Critical Update Requirements

- **Storyteller API v2 Requirement:** The bridge has fully transitioned to the Storyteller REST API v2 endpoints (`/api/v2/`). **You MUST update your Storyteller container to the latest version to use Bridge v6.3.0.** Legacy Storyteller versions are no longer supported and will result in 404 connection errors.
- **Docker Compose Volume Mounts for "Forge":** The new Auto-Forge pipeline requires the local content paths it reads from, such as `BOOKS_DIR` and any optional transcript/local-fallback mounts, to be mapped correctly in `docker-compose.yml`.
- **Database Migration:** This update includes a major database schema upgrade (Alembic) to support the Tri-Link architecture. **Highly Recommended: Backup your `database.db` and legacy JSON files before pulling this update.** If you encounter a boot-loop due to a locked database, simply deleting the DB and letting it rebuild is the fastest fix, as the bridge can auto-match most entries automatically.
- **KOSync "Stuck" Progress on Old Links:** Books matched under older versions of the bridge might lack the `original_ebook_filename` required by the new Tri-Link architecture. If an older book stops syncing progress to KOReader after this update, simply delete the mapping from the dashboard and re-match it to rebuild the link correctly.

### �🚀 New Features & Integrations

- **Tri-Link Architecture**: Maintain a three-way link between ABS audiobook, KOReader ebook, and Storyteller entries.
- **Auto-Forge Pipeline**: Automated downloading, staging, and upload to Storyteller for processing.
- **Hardcover.app Audiobook Support**: Link specific editions and sync listening progress (in seconds).
- **Grimmory & CWA (OPDS) Integration**: Fetch ebooks from Grimmory and OPDS sources, including backward-compatible fallbacks for Grimmory v2.
- **Split-Port Security Mode**: Run sync and admin UI on separate ports.
- **New Transcription Providers**: Support for Whisper.cpp Server, Deepgram API, and CUDA GPU acceleration.
- **Advanced Anchor Mapping**: Implemented BS4-to-LXML Hybrid Anchor Mapping and SMIL Extractor Smart Duration Mapping for perfect KOReader xpath generation.

### ✨ Enhancements

- **UI Redesign**: Horizontal dashboard cards, overhauled match pages, and responsive settings UI.
- **Progress Suggestions**: Smart auto-discovery and suggestions for potential matches.
- **Dynamic Configuration**: ABSClient web UI settings now take effect dynamically without requiring a restart.
- **Optimized Workflows**: Restored automatic addition of collections and shelves post Auto-Forge processing.
- **Logging Standardization**: Consistent emoji prefixes and log levels across the entire codebase.

### 🐛 Bug Fixes

- **KOReader Sync**: Fixed KOReader sync crashes caused by an XPath double `body` tag issue.
- **KOSync Sync Integrity**: Prevented destructive progress pushes, preserved manual hash overrides, and fixed KOSync hash overwrites by Storyteller artifacts.
- **Storyteller Stability**: Fixed race conditions in Storyteller ingestion and removed conflicting Storyteller fallback collection logic.
- **System Stability**: Fixed special characters in filenames breaking glob searches, corrected Grimmory shelf assignment issues during batch matching, and resolved legacy KOSync client headers, legacy exception types, and sync position payloads.
- **Database Persistence & Migrations**: Forced absolute paths for SQLite connections to prevent ephemeral Docker data loss, auto-upgraded legacy DB-migrated books, and prevented legacy DB crashes on startup via Alembic stamping.
- **XPath Hardening**: Defaulted Crengine-safe XPath suffixes, and hardened generation against fragile inline tags to prevent parsing drift.

### ⚠️ Breaking Changes & Deprecations

- **Unified DB Architecture**: Transitioned to SQLAlchemy for alignments, transcripts, and settings.
- **Alembic Migrations**: Improved migration tracking and safety checks.
- **Storyteller API**: Removed direct DB access in favor of strictly API-based communication; legacy Storyteller DB fallback has been deprecated.

---

## [6.2.0] - 2026-02-13

### 🚀 Features

#### Suggestion Logic (`b8527a4`)

- Implemented core logic for `PendingSuggestion`
- Added fallback matching using `difflib` for fuzzy text matching when exact matches fail
- Added `SuggestionManager` service to handle auto-discovery of unmapped books

### 🐛 Fixes

#### Sync Path Fallback & XPath Support (`5a57355`)

- Fixed `_get_sync_path` to properly handle `None` values
- Added XPath support for more accurate position tracking in KOReader
- Improved fallback logic when checking multiple sync paths

---

## [4.0.0] - 2024-12-31

### 🚀 Major: Storyteller REST API Integration

**Breaking Change:** Storyteller sync now uses the REST API instead of direct SQLite writes. This prevents the mobile app from overwriting synced positions.

#### Added

- **Storyteller REST API client** (`storyteller_api.py`)
  - Authenticates via `/api/token` endpoint
  - Updates positions via `/api/books/{uuid}/positions`
  - Auto-refreshes tokens (30-second expiry)
  - Falls back to SQLite if API credentials not configured
  
- **New environment variables:**
  - `STORYTELLER_API_URL` - Storyteller server URL (e.g., `http://host.docker.internal:8001`)
  - `STORYTELLER_USER` - Storyteller username
  - `STORYTELLER_PASSWORD` - Storyteller password

#### Changed

- `main.py` now imports from `storyteller_api` with SQLite fallback
- Dockerfile updated to include `storyteller_api.py`
- Startup logs now indicate which Storyteller mode is active (API vs SQLite)

#### Fixed

- **Mobile app overwrite issue** - Storyteller mobile app's 8-second sync cycle can no longer overwrite positions set by the sync daemon
- Uses timestamp leapfrog strategy for conflict resolution

---

## [3.0.0] - 2024-12-30

### 🚀 Major: Hardcover Integration

#### Added

- **Hardcover.app integration** (`hardcover_client.py`)
  - Auto-matches books by ISBN or title/author
  - Syncs reading progress to Hardcover
  - Updates reading status (Currently Reading → Finished)
  - Delta-based sync - only updates when progress changes >1%

- **New environment variable:**
  - `HARDCOVER_TOKEN` - API token from hardcover.app/account/api

#### Changed

- Sync cycle now includes Hardcover as fourth sync target
- Books are auto-matched to Hardcover on first sync

---

## [2.0.0] - 2024-12-28

### 🚀 Major: Three-Way Sync & Web UI

#### Added

- **Three-way synchronization** between ABS, KOSync, and Storyteller
- **Web management interface** on port 5757
  - Dashboard with progress visualization
  - Single match interface with cover art
  - Batch matching queue system
  - Book Linker for Storyteller processing workflow
  - Suggestions page for auto-discovered matches

- **Suggestion Manager** (`suggestion_manager.py`)
  - Auto-discovers unmapped books with activity
  - Fuzzy matches audiobooks to ebooks
  - Presents suggestions for user approval

- **Book Linker workflow**
  - Search and select ebooks + audiobooks
  - Auto-copy to Storyteller processing folder
  - Monitor for completed readaloud files
  - Auto-cleanup after processing

#### Changed

- Uses `token_sort_ratio` for more accurate fuzzy matching
- LRU cache (capacity=3) prevents memory issues with large libraries
- Thread-safe JSON database with file locking

---

## [1.0.0] - 2024-12-25

### 🎉 Initial Release

#### Features

- Two-way sync between Audiobookshelf and KOSync
- AI-powered transcription using Whisper
- Fuzzy text matching for position alignment
- Docker containerization
- Auto-add to ABS collections
- Grimmory shelf integration

---

## Migration Guide

### Upgrading to 4.0.0

1. **Add new environment variables** to your `docker-compose.yml`:

   ```yaml
   - STORYTELLER_API_URL=http://host.docker.internal:8001
   - STORYTELLER_USER=your_username
   - STORYTELLER_PASSWORD=your_password
   ```

2. **Rebuild the container:**

   ```bash
   docker compose down
   docker compose build --no-cache
   docker compose up -d
   ```

3. **Verify API mode** in logs:

   ```text
   ✅ Storyteller API connected at http://host.docker.internal:8001
   Using Storyteller REST API for sync
   ```

If you see "Using Storyteller SQLite fallback", check your credentials.

### Upgrading to 3.0.0

1. Add `HARDCOVER_TOKEN` environment variable
2. Rebuild container
3. Existing mappings will auto-match to Hardcover on next sync

---

## Environment Variables Reference

<!-- markdownlint-disable MD060 -->

> [!NOTE]
> All settings below can be configured via the **Web UI** at `/settings`. Environment variables are mainly for first boot or advanced overrides. Once a value is saved in the UI, the database value takes precedence.

### Audiobookshelf (Required)

| Variable | Default | Description |
|----------|---------|-------------|
| `ABS_SERVER` | empty | Audiobookshelf server URL |
| `ABS_KEY` | empty | Audiobookshelf API token |
| `ABS_LIBRARY_ID` | empty | Audiobookshelf library ID used for matching and search scoping |
| `ABS_COLLECTION_NAME` | `Synced with KOReader` | Collection name used for linked ABS audiobooks |
| `ABS_PROGRESS_OFFSET_SECONDS` | `0` | Rewind progress written back to ABS by this many seconds |
| `ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID` | `false` | Limit audiobook search to one ABS library. In direct env usage, this can also be set to a library ID string instead of `true`. |

### KOSync

| Variable | Default | Description |
|----------|---------|-------------|
| `KOSYNC_ENABLED` | `false` | Enable KOSync integration |
| `KOSYNC_SERVER` | empty | Target KOSync server URL |
| `KOSYNC_USER` | empty | KOSync username |
| `KOSYNC_KEY` | empty | KOSync password |
| `KOSYNC_HASH_METHOD` | `content` | Hash method: `content` (safer) or `filename` (faster) |
| `KOSYNC_USE_PERCENTAGE_FROM_SERVER` | `false` | Use raw percentage from KOSync instead of text-based matching |
| `KOSYNC_PORT` | empty | Optional dedicated KOSync listener port for split-port deployments |

### Storyteller

| Variable | Default | Description |
|----------|---------|-------------|
| `STORYTELLER_ENABLED` | `false` | Enable Storyteller integration |
| `STORYTELLER_API_URL` | empty | Storyteller server URL |
| `STORYTELLER_USER` | empty | Storyteller username |
| `STORYTELLER_PASSWORD` | empty | Storyteller password |
| `STORYTELLER_COLLECTION_NAME` | `Synced with KOReader` | Collection name used when linked books are added to Storyteller |
| `STORYTELLER_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` gives Storyteller its own polling interval. |
| `STORYTELLER_POLL_SECONDS` | `45` | Poll interval used when `STORYTELLER_POLL_MODE=custom` |
| `STORYTELLER_ASSETS_DIR` | empty | Optional root path for Storyteller transcript assets |

### Grimmory

| Variable | Default | Description |
|----------|---------|-------------|
| `BOOKLORE_ENABLED` | `false` | Enable Grimmory integration |
| `BOOKLORE_SERVER` | empty | Grimmory server URL |
| `BOOKLORE_USER` | empty | Grimmory username |
| `BOOKLORE_PASSWORD` | empty | Grimmory password |
| `BOOKLORE_SHELF_NAME` | `Kobo` | Shelf name used for linked ebooks |
| `BOOKLORE_LIBRARY_ID` | empty | Optional Grimmory library restriction |
| `BOOKLORE_POLL_MODE` | `global` | `global` uses the main sync cycle. `custom` gives Grimmory its own polling interval. |
| `BOOKLORE_POLL_SECONDS` | `300` | Poll interval used when `BOOKLORE_POLL_MODE=custom` |

### Grimmory Advanced

| Variable | Default | Description |
|----------|---------|-------------|
| `BOOKLORE_MAX_DETAIL_FETCHES_PER_REFRESH_CYCLE` | `1200` | Caps how many detailed records a cache rebuild can hydrate in one pass |
| `BOOKLORE_SEARCH_HIT_REFRESH_MIN_AGE` | `1800` | Minimum cache age before a successful search can trigger a quick validation refresh |
| `BOOKLORE_SEARCH_HIT_REFRESH_COOLDOWN` | `600` | Cooldown between quick validation refreshes after search hits |
| `BOOKLORE_LOGIN_RETRY_DELAY_SECONDS` | `1.1` | Delay before retrying duplicate refresh-token login conflicts |
| `BOOKLORE_LOGIN_MAX_ATTEMPTS` | `2` | Maximum login attempts before failing |

### CWA (Calibre-Web Automated)

| Variable | Default | Description |
|----------|---------|-------------|
| `CWA_ENABLED` | `false` | Enable OPDS / CWA ebook search and downloads |
| `CWA_SERVER` | empty | Calibre-Web Automated server URL |
| `CWA_USERNAME` | empty | Optional Calibre-Web Automated username |
| `CWA_PASSWORD` | empty | Optional Calibre-Web Automated password |

### Hardcover.app

| Variable | Default | Description |
|----------|---------|-------------|
| `HARDCOVER_ENABLED` | `false` | Enable Hardcover updates |
| `HARDCOVER_TOKEN` | empty | API token from hardcover.app/account/api |

### Telegram Notifications

| Variable | Default | Description |
|----------|---------|-------------|
| `TELEGRAM_ENABLED` | `false` | Enable Telegram notifications |
| `TELEGRAM_BOT_TOKEN` | empty | Telegram bot token |
| `TELEGRAM_CHAT_ID` | empty | Telegram user or group ID |
| `TELEGRAM_LOG_LEVEL` | `ERROR` | Lowest log severity that gets forwarded |

### Shelfmark

| Variable | Default | Description |
|----------|---------|-------------|
| `SHELFMARK_URL` | empty | URL to your Shelfmark instance |

### Sync Behavior

| Variable | Default | Description |
|----------|---------|-------------|
| `SYNC_PERIOD_MINS` | `5` | Main background sync interval in minutes |
| `SYNC_DELTA_ABS_SECONDS` | `60` | Minimum ABS timestamp change before it counts as real movement |
| `SYNC_DELTA_KOSYNC_PERCENT` | `0.5` | Minimum ebook percentage change before it counts as real movement |
| `SYNC_DELTA_KOSYNC_WORDS` | `400` | Extra guardrail for ebook movement |
| `SYNC_DELTA_BETWEEN_CLIENTS_PERCENT` | `0.5` | Minimum gap between clients before propagation begins |
| `FUZZY_MATCH_THRESHOLD` | `80` | Matching threshold used by book and text lookups |
| `SYNC_ABS_EBOOK` | `false` | Also sync progress to the ABS ebook item when present |
| `XPATH_FALLBACK_TO_PREVIOUS_SEGMENT` | `false` | Try the previous segment if a locator lookup fails |
| `SUGGESTIONS_ENABLED` | `false` | Enable the Suggestions workspace and background discovery |
| `REPROCESS_ON_CLEAR_IF_NO_ALIGNMENT` | `true` | Rebuild missing alignment data after clearing progress when needed |
| `INSTANT_SYNC_ENABLED` | `true` | Turns ABS playback-triggered sync and KOReader push-triggered sync on or off together |
| `ABS_SOCKET_ENABLED` | `true` | Enable the ABS socket listener used by instant sync |
| `ABS_SOCKET_DEBOUNCE_SECONDS` | `30` | Wait time after ABS playback activity before syncing |
| `CROSSFORMAT_DEADBAND_SECONDS` | `2.0` | Ignores tiny audiobook-to-ebook differences so the leader does not flap between apps |
| `CROSSFORMAT_ROUNDTRIP_TOLERANCE_CHARS` | `2` | Locator tolerance used when stabilizing cross-format position roundtrips |

### Transcription

| Variable | Default | Description |
|----------|---------|-------------|
| `TRANSCRIPTION_PROVIDER` | `local` | Provider: `local`, `deepgram`, or `whispercpp` |
| `WHISPER_MODEL` | `tiny` | Local Whisper model size |
| `WHISPER_DEVICE` | `auto` | `auto`, `cpu`, or `cuda` |
| `WHISPER_COMPUTE_TYPE` | `auto` | Precision mode for local Whisper |
| `WHISPER_CPP_URL` | empty | URL to your Whisper.cpp HTTP endpoint |
| `DEEPGRAM_API_KEY` | empty | Deepgram API key |
| `DEEPGRAM_MODEL` | `nova-2` | Deepgram model tier |
| `SMIL_VALIDATION_THRESHOLD` | `60` | Minimum match percentage required before SMIL timing data is trusted |

### System

| Variable | Default | Description |
|----------|---------|-------------|
| `TZ` | `America/New_York` | Container timezone |
| `LOG_LEVEL` | `INFO` | Application log level |
| `DATA_DIR` | `/data` | Database, cache, and working state |
| `BOOKS_DIR` | `/books` | Local ebook library path inside the container |
| `AUDIOBOOKS_DIR` | `/audiobooks` | Optional local audiobook path |
| `STORYTELLER_LIBRARY_DIR` | `/storyteller_library` | Optional local Storyteller library path for fallback/download helpers |
| `STORYTELLER_UPLOAD_CHUNK_SIZE` | `5242880` | TUS upload chunk size in bytes for direct Storyteller uploads |
| `EBOOK_CACHE_SIZE` | `3` | Parsed-ebook cache size |
| `JOB_MAX_RETRIES` | `5` | Retry count for failed background jobs |
| `JOB_RETRY_DELAY_MINS` | `15` | Delay before retrying failed jobs |

<details>
<summary>Archived legacy reference</summary>

<!-- markdownlint-disable MD060 -->

> [!NOTE]
> All settings below can be configured via the **Web UI** at `/settings`. Environment variables are only used for initial bootstrapping on first launch.

### Audiobookshelf (Required)

| Variable | Default | Description |
|----------|---------|-------------|
| `ABS_SERVER` | — | Audiobookshelf server URL |
| `ABS_KEY` | — | ABS API token |
| `ABS_LIBRARY_ID` | — | ABS library ID to sync from |
| `ABS_COLLECTION_NAME` | `Synced with KOReader` | Name of the ABS collection to auto-add synced books to |
| `ABS_PROGRESS_OFFSET_SECONDS` | `0` | Rewind progress sent to ABS by this many seconds |
| `ABS_ONLY_SEARCH_IN_ABS_LIBRARY_ID` | `false` | Limit ebook searches to the configured ABS library only |

### KOSync

| Variable | Default | Description |
|----------|---------|-------------|
| `KOSYNC_ENABLED` | `false` | Enable KOSync integration |
| `KOSYNC_SERVER` | — | Target KOSync server URL |
| `KOSYNC_USER` | — | KOSync username |
| `KOSYNC_KEY` | — | KOSync password |
| `KOSYNC_HASH_METHOD` | `content` | Hash method: `content` (accurate) or `filename` (fast) |
| `KOSYNC_USE_PERCENTAGE_FROM_SERVER` | `false` | Use raw % from server instead of text-based matching |

### Storyteller

| Variable | Default | Description |
|----------|---------|-------------|
| `STORYTELLER_ENABLED` | `false` | Enable Storyteller integration |
| `STORYTELLER_API_URL` | — | Storyteller server URL (e.g., `http://host.docker.internal:8001`) |
| `STORYTELLER_USER` | — | Storyteller username |
| `STORYTELLER_PASSWORD` | — | Storyteller password |

### Grimmory

| Variable | Default | Description |
|----------|---------|-------------|
| `BOOKLORE_ENABLED` | `false` | Enable Grimmory integration |
| `BOOKLORE_SERVER` | — | Grimmory server URL |
| `BOOKLORE_USER` | — | Grimmory username |
| `BOOKLORE_PASSWORD` | — | Grimmory password |
| `BOOKLORE_SHELF_NAME` | `Kobo` | Name of the Grimmory shelf to auto-add synced books to |
| `BOOKLORE_LIBRARY_ID` | — | Restrict sync to a specific Grimmory library ID |

### CWA (Calibre-Web Automated)

| Variable | Default | Description |
|----------|---------|-------------|
| `CWA_ENABLED` | `false` | Enable CWA/OPDS integration |
| `CWA_SERVER` | — | Calibre-Web server URL |
| `CWA_USERNAME` | — | Calibre-Web username |
| `CWA_PASSWORD` | — | Calibre-Web password |

### Hardcover.app

| Variable | Default | Description |
|----------|---------|-------------|
| `HARDCOVER_ENABLED` | `false` | Enable Hardcover.app integration |
| `HARDCOVER_TOKEN` | — | API token from hardcover.app/account/api |

### Telegram Notifications

| Variable | Default | Description |
|----------|---------|-------------|
| `TELEGRAM_ENABLED` | `false` | Enable Telegram notifications |
| `TELEGRAM_BOT_TOKEN` | — | Telegram bot token |
| `TELEGRAM_CHAT_ID` | — | Telegram chat ID to send messages to |
| `TELEGRAM_LOG_LEVEL` | `ERROR` | Minimum log level to forward (`DEBUG`/`INFO`/`WARNING`/`ERROR`/`CRITICAL`) |

### Shelfmark

| Variable | Default | Description |
|----------|---------|-------------|
| `SHELFMARK_URL` | — | URL to your Shelfmark instance (enables nav icon when set) |

### Sync Behavior

| Variable | Default | Description |
|----------|---------|-------------|
| `SYNC_PERIOD_MINS` | `5` | Background sync interval in minutes |
| `SYNC_DELTA_ABS_SECONDS` | `60` | Min ABS progress change (seconds) to trigger an update |
| `SYNC_DELTA_KOSYNC_PERCENT` | `0.5` | Min KOSync progress change (%) to trigger an update |
| `SYNC_DELTA_KOSYNC_WORDS` | `400` | Min word-count change to trigger a KOSync update |
| `SYNC_DELTA_BETWEEN_CLIENTS_PERCENT` | `0.5` | Min difference between clients (%) to trigger propagation |
| `FUZZY_MATCH_THRESHOLD` | `80` | Text matching confidence threshold (0–100) |
| `SYNC_ABS_EBOOK` | `false` | Also sync progress to the ABS ebook item |
| `XPATH_FALLBACK_TO_PREVIOUS_SEGMENT` | `false` | Fall back to previous XPath segment on lookup failure |
| `SUGGESTIONS_ENABLED` | `false` | Enable auto-discovery suggestions |
| `ABS_SOCKET_ENABLED` | `true` | Enable real-time ABS Socket.IO listener for instant sync on playback events |
| `ABS_SOCKET_DEBOUNCE_SECONDS` | `30` | Seconds to wait after last ABS playback event before triggering sync |

### Transcription

| Variable | Default | Description |
|----------|---------|-------------|
| `TRANSCRIPTION_PROVIDER` | `local` | Provider: `local` (faster-whisper), `deepgram`, or `whispercpp` |
| `WHISPER_MODEL` | `tiny` | Whisper model size (`tiny`, `base`, `small`, `medium`, `large`) |
| `WHISPER_DEVICE` | `auto` | Device: `auto`, `cpu`, or `cuda` |
| `WHISPER_COMPUTE_TYPE` | `auto` | Precision: `int8`, `float16`, `float32` |
| `WHISPER_CPP_URL` | — | URL to whisper.cpp server endpoint |
| `DEEPGRAM_API_KEY` | — | Deepgram API key |
| `DEEPGRAM_MODEL` | `nova-2` | Deepgram model tier |

### System

| Variable | Default | Description |
|----------|---------|-------------|
| `TZ` | `America/New_York` | Container timezone |
| `LOG_LEVEL` | `INFO` | Application log level |
| `DATA_DIR` | `/data` | Path to persistent data directory |
| `BOOKS_DIR` | `/books` | Path to local ebook library |
| `AUDIOBOOKS_DIR` | `/audiobooks` | Path to local audiobook files |
| `STORYTELLER_LIBRARY_DIR` | `/storyteller_library` | Path to Storyteller library directory |
| `EBOOK_CACHE_SIZE` | `3` | LRU cache size for parsed ebooks |
| `JOB_MAX_RETRIES` | `5` | Max transcription job retry attempts |
| `JOB_RETRY_DELAY_MINS` | `15` | Minutes to wait between job retries |

</details>
