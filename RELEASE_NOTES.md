# Release Notes - 7.19.0

**BookBridge now keeps a history of the places each book has been, and you can go back to any of them.**

StoryGraph updates work again, linking a book to Hardcover or StoryGraph has a proper search, and you decide what goes on either one. This release also fixes BookOrbit sync for books that readers share, going back in the Audiobookshelf ebook reader, and BookOrbit ebooks over 100 MB. Bridge Sync is now 0.9.33.

## What's New

- **Go back to an earlier position.** In the New UI, a book's page has a **History** section in place of Recent syncs: every place the book has been, when, and which app moved it there. Press **Restore** to move all your linked reading and listening apps back to one of them; BookBridge lists the apps with this book that it could not move, and they catch up as you read on. Clear position, Mark Complete and a restore are in the list too, so each can be undone. Trackers are not rewound; they follow again once you read on. The newest 200 entries per book are kept for each reader. Stop playback and close the book on your devices before restoring. Contributed by [@shme14](https://github.com/shme14) in #716.

- **Search for the right book when linking Hardcover or StoryGraph.** The link window has a search box: type a title, an author, a URL or an ID and pick from the results. You can filter a long edition list by format, language or publisher, and **Cancel** and **Link Book** stay in view while it scrolls. Typing words into the StoryGraph window used to take the first result without asking. (#722)

- **Switch a book from a local file to the copy on your ebook server.** A book matched to a Local File never synced its ebook progress to Grimmory, BookOrbit or Kavita, even after you added the same file there. Open the book's page, or its reset menu in the Classic UI, and choose **Use a server copy**. BookBridge checks that the text is the same before it switches, and keeps your alignment and progress. Kavita needs the exact same file. (#709)

- **Keep Want to Read for yourself.** By default, linking a book still puts it on Hardcover's Want to Read or StoryGraph's To Read list. Turn off **Add linked books to Want to Read** (Hardcover) or **Add linked books to To Read** (StoryGraph) in Settings, or for yourself in My Integrations, and a book first appears there once you are more than 2% in, as Currently Reading. (#479)

- **Keep a book off Hardcover.** Open the Hardcover link window on a book and tick **Keep this book off Hardcover**. BookBridge then sends no progress, highlights or lists for that book from your account. Other readers keep their own choice, and what is already on Hardcover stays there. (#476)

- **The newest screens are in Russian.** Mapping Maintenance, Grimmory re-linking, the BookOrbit reset choice, Add service and the audiobook discovery settings are now translated. Contributed by [@chuzhba1-art](https://github.com/chuzhba1-art) in #724.

## Fixed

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

## Upgrading

Back up your `/data` directory, then pull the new image and recreate the container:

```bash
docker compose pull && docker compose up -d
```

- **Two database migrations** apply automatically at startup, for position history and for keeping a book off Hardcover.
- **Update Bridge Sync to 0.9.33** on your KOReader devices to stop a false error in the log when a device goes to sleep during a sync. Version 0.9.32 keeps working.
- **Books linked to a PDF in Audiobookshelf** have to be matched again, to an EPUB.
- Keep the pre-upgrade backup if you need to restore a prior version.

## Operational Notes

- **Position history starts with this version.** Earlier positions are not in the list.
- **Linked books still go on Want to Read and To Read by default.** Each reader can turn that off.
- **Read-along uploads to BookOrbit 3.14 or later** need Editor access to the audiobook's library on the BookOrbit account BookBridge uses.
- **Kindle sync remains disabled since 7.17.1**, including book sending and new device connections. Existing saved connections can be disconnected.

Thanks to [@shme14](https://github.com/shme14), [@r13922134](https://github.com/r13922134), [@chuzhba1-art](https://github.com/chuzhba1-art) and everyone who reported issues for this release.
