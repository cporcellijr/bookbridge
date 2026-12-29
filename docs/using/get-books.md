---
hide:
  - toc
description: "Ask BookOrbit or Shelfmark for a missing audiobook or ebook, and let BookBridge pair it with your copy when it arrives."
---

# Get a missing book

When you have the ebook but not the audiobook (or the other way round), BookBridge can ask for the missing half and pair it with your copy when it arrives. Requests go through **BookOrbit** or **Shelfmark**, using your own login on each. It works the same in Classic and New.

## 1. Find the book

Search for it on Discover's **Search** tab. When only one half is in your libraries, a box says what is missing.

![Audiobook missing, on the Search tab](../assets/guide/use-get-book.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Get the audiobook** (or **Get the ebook**) asks for the missing half of this book. Ebook Only rows have the same button.
2. **Can't find it? Get a book** asks for a book that is not in your libraries at all.
</div>

## 2. Ask for it

![The Get a book dialog](../assets/guide/use-get-dialog.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Title** and **Author**, filled in for you. **More details** takes an ISBN or series. Without an ISBN the author is required, so BookBridge can recognise the book when it arrives.
2. **Existing copy to pair with:** the copy you already have. Choose **Do not pair with a current copy** to just get the book.
3. **Format:** Ebook, Audiobook or Both.
4. **Get** sends the request. With Shelfmark you first choose a release from its results.
</div>

## 3. Follow it

Your requests show as **My requests** on Discover and under **Book requests** in [Processing](processing.md), from request to download, import and pairing. **My requests** shows the provider's status, including **Arrived**, and a request ends as **Paired**, **Declined**, **Cancelled** or **Failed**. Processing separately follows download, library import, edition review and pairing. An arrived download is not necessarily paired or ready to sync. If BookBridge cannot be sure the new file is the book you asked for, it marks it **Needs a look** and sends it to Discover for you to check instead of guessing.

BookOrbit can hand a request back when it cannot settle on a release, for example because none names the narrator you asked for. Press **Pick a release** under **My requests** (**Choose a release** in Processing) to choose one yourself.

A download with no progress for 30 minutes says so. Nothing is cancelled for you.

## 4. If it isn't found

When a request is still waiting for its ebook or audiobook, for example because you added the book to BookOrbit yourself or its library title is different, use **Search library** under the request. Search by any title; copies with the request's author and title (a tagline after the title is fine) are offered, and the one you pick is paired as the book you asked for. A copy that was delivered but still hasn't been found an hour later shows under **Needs your choice** on the Library page.

??? info "Setup and options"
    - **Who can use it:** admins always can. Other readers need **Let readers get missing books** turned on in
      **Settings → Library & Matching** (off by default).
    - **BookOrbit:** uses your BookOrbit login from **Account → My Integrations**. When BookOrbit does not grab
      releases by itself, you can **Pick a release** in BookBridge; that needs the BookOrbit permission
      "Download books directly" on the login BookBridge uses.
    - **Shelfmark:** add your Shelfmark login under **Account → My Integrations**. Set **Audiobook destination
      library** there so BookBridge asks BookOrbit to scan a new audiobook in.
    - **Follow audiobook requests I make in BookOrbit** also pairs audiobooks you requested inside BookOrbit in the
      last 30 days with your ebook when the title, authors and series match.
    - **Library ID for ebooks I request** and **Library ID for audiobooks I request** (your BookOrbit
      integration) send your requests to that BookOrbit library. Blank uses BookOrbit's default library for the
      format, which on a shared server may belong to someone else.
    - **Pair requested audiobooks with my Audiobookshelf copy of the same files** links the Audiobookshelf item
      instead of BookOrbit's copy, for readers who listen in Audiobookshelf and have it scan BookOrbit's folder.
    - New books are found in your BookOrbit library only.
    - See [Shelfmark](../apps/shelfmark.md) and [BookOrbit](../apps/bookorbit.md) for setup.
