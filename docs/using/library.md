---
hide:
  - toc
description: "The Library: the book you are reading now, filters and sorting, and the book drawer with your position in every app."
---

# Library

The Library shows every book you sync, starting with the one you are reading now. In Classic it is called the **Dashboard**.

![The Library](../assets/guide/use-library.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Reading now:** the book that synced most recently. One bar marks where each app is, with time or pages left and a likely finish date. Choose what it shows on the [Display](display.md) page.
2. **Filter, sort and select:** filter by author, series or format, sort by reading status, title, author, series, progress, last synced, date added or rating, and **Select** several books at once. Typing a book you have not matched yet offers to look for it in Discover.
3. **A book:** progress, a tick once finished, and a strip showing where it is linked (ebook, audiobook, read-along, KOReader). Click it to open the book drawer.
4. **Processing:** how many books are being matched or aligned. Opens [Processing](processing.md).
</div>

Series stack into one card. Click the strip along the bottom to open the rest of the series.

## The book drawer

Opening a book shows everything about it in one place. In Classic, the same actions are on the book card.

![The book drawer](../assets/guide/use-drawer.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **What you have:** audiobook, ebook, its state and its rating.
2. **Where you are** in every app, on one bar.
3. **Show position:** a short excerpt of the text with a marker where you are synced to. A percentage-only position is labelled approximate.
</div>

![Your apps, in the book drawer](../assets/guide/use-drawer-apps.webp){ .bb-shot loading=lazy }

**Your apps** lists each app's position. **Leading** is the app the last sync followed; **Waiting for device** means the app has not reported this book yet.

<div class="bb-callouts" markdown>
1. **Change link:** point this book at a different file in that app.
2. **Link:** connect this book to an app it is not linked to yet, such as a Storyteller title.
</div>

**Create link** on another audio app (Audiobookshelf, BookOrbit or Grimmory) adds a second copy of the same
audiobook, so you can listen in either app. BookBridge checks in the Job Queue that both copies have the same
audio files in the same order, then keeps your position in both. Each reader links their own copies; **Unlink**
removes the link without touching the book or its alignment. On Discover, **Link to existing book** does the
same for a suggested audiobook.

**History**, in the New interface, lists the places this book has been: when, which app moved it there, and how far in. Press **Restore**
to move all your linked reading and listening apps back to one of them.

- Stop playback and close the book on your devices first. An app that is still playing, or a reader where you turn a
  page before it has picked up the restored position, counts as reading and moves the book again.
- In KOReader, open the book and accept the jump, or use **Pull progress from other devices** if automatic progress
  sync is off.
- BookBridge names any app with this book that it could not move. That app is moved back the next time the book syncs from another one.
- Trackers such as Hardcover and Goodreads keep what they have until you read on.
- **Clear position**, **Mark Complete** and a restore are in the list too, so you can undo them the same way.

The newest 200 entries per book are kept, separately for each reader. History starts when you update to
7.19.0, and is deleted with the mapping.

With **Story so far** on (**Settings → AI**), the book page also shows a recap of what you have read and a
character list, up to your own furthest position. Each book page has its own **Story so far** switch; **Turn Story
so far on for every book** (Settings → AI) decides whether books start on or off, so with it off only the books you
pick are sent to the AI. See [Configuration](../configuration.md#ai-llm-providers-optional).

![Tools, in the book drawer](../assets/guide/use-drawer-tools.webp){ .bb-shot loading=lazy }

| Tool | What it does |
| :--- | :--- |
| **Sync Now** | Syncs this book straight away instead of waiting for the next cycle. |
| **Mark Complete** | Sets progress to 100% in every app this book syncs with, then asks whether to remove it from BookBridge too. |
| **Clear position** | Clears this book's progress, for a re-read. |
| **Remap alignment** | Rebuilds the audiobook-to-ebook map and keeps your position. Admins can compare and restore maps under **Settings → Alignment → Alignment Health**. |
| **Create read-along EPUB** | Builds an EPUB with highlighted narration for BookOrbit. See [Read-along EPUBs](../user-guide.md#read-along-epubs-for-bookorbit). |
| **Delete Mapping** | Stops syncing the book. Your files stay where they are. |

A book matched to a **Local File** does not sync its ebook progress to Grimmory, BookOrbit or Kavita. If the same book is on one of them, open **Formats and files** on the book's page, or the reset menu on the book card in Classic, and choose **Use a server copy**. BookBridge checks that the text is the same before it switches, and keeps your alignment and progress. Kavita needs the exact same file.

For a legacy Grimmory ebook whose saved source ID is missing after a rename, use **Re-link Ebook** when offered on the book page. Pick the remote edition and BookBridge verifies compatibility with the original EPUB before repairing the link. Your alignment and progress stay with the existing mapping.

??? info "Going back on purpose"
    **Honor a Deliberate Rewind** (on by default, **Settings → Reading & Sync**) lets you go back in a book.
    After you go back, keep reading or listening from the new spot, so BookBridge can tell your rewind
    from an old device reporting late.
