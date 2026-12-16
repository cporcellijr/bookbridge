---
hide:
  - toc
description: "Connect a stock Kindle to BookBridge: two-way reading position and highlight sync for books you sent with Send to Kindle, and sending books from BookBridge."
---

# Kindle

BookBridge syncs your reading position with books you sent to your Kindle with **Send to Kindle**, on a Kindle e-reader or in a Kindle app on the same Amazon account. It can also send books from your library to the Kindle, and sync Kindle highlights and notes. No jailbreak or plugin is needed. For a jailbroken Kindle running KOReader, see [KOReader](koreader.md).

!!! danger "Turned off since 7.17.1"
    Amazon removed the Kindle devices BookBridge registered, and using Amazon's unofficial Kindle app interface could put your Amazon account at risk. Since 7.17.1 BookBridge no longer contacts Amazon: Kindle sync, sending and connecting are off. The rest of this page describes how it worked in 7.17.0.

!!! warning "What works today"
    - **amazon.com accounts only.** Other Amazon regions are not supported yet.
    - Only books sent with **Send to Kindle** (or by email to your Kindle address) sync. Books bought from the Kindle Store and books copied over USB do not.
    - BookBridge uses Amazon's unofficial Kindle app interface, which Amazon may change.

## 1. Turn it on (admin)

**Settings → Services → Kindle**

<div class="bb-callouts" markdown>
1. **Enable**, then **Save Settings**. Each reader connects their own Amazon account, so there is nothing else to fill in here.
</div>

BookBridge checks each linked Kindle book on its own timer. **Check the Kindle every (seconds)** (default 300, at least 60) and **Wait until you stop reading on the Kindle** are under **Settings → Reading & Sync → How often each app is checked**. See [Settings tour](../settings-tour.md#reading-sync).

## 2. Connect your Amazon account (each reader)

**Account → My Integrations → Kindle**

1. Switch **Enable** on, then press **Connect Kindle**.
2. Press **Open Amazon sign-in** and sign in to Amazon in the new tab. The sign-in expires after 10 minutes.
3. Amazon then shows a page that may be blank or say it cannot be found. Copy that page's full address from the address bar. It starts with `https://www.amazon.com/ap/maplanding`.
4. Paste it into the box in BookBridge and press **Finish connecting**.

BookBridge joins your Amazon account as one more Kindle app. It is listed under **Manage Your Content and Devices** on Amazon, and removing it there disconnects BookBridge. **Disconnect Kindle** in BookBridge forgets the connection on the BookBridge side; also remove the BookBridge device on Amazon.

## 3. Pair the books already on your Kindle

Once connected, press **Find my Kindle books**. BookBridge pairs a Send to Kindle document with your book when its title and its text both match. Anything less certain is listed for you to confirm. A summary line shows **Books paired with your Kindle**, and **Show every paired book** lists them.

Pairing also lives on each book's window, in the Kindle row of the book's apps:

- **Confirm** pairs a suggested document with this book.
- **Not this book** stops treating a document as this book. It stops syncing with it.
- **Link anyway** pairs a document you dismissed earlier.

Once a book is paired, BookBridge reads your place on the Kindle on its own timer and sends your place from other apps to it.

## Send a book to your Kindle

- **One book.** On a book's page, the Kindle row has **Send to Kindle** when the book has an EPUB that BookBridge can send and is not already paired with a Kindle document. Open the book once on your Kindle to start syncing.
- **New matches.** Switch on **Send new matches to my Kindle (books you add from now on)** in My Integrations, and books you add from then on go to the Kindle on their own, a few at a time. Books already in your library are not included. If Amazon refuses the sign-in or limits requests, new matches wait an hour before trying again.
- **Books already in your library.** On My Integrations, press **Send my books to Kindle**. BookBridge shows a preview of the books that would be sent, and sends up to 20 at a time. Press the button again for the rest. Each book is added to your Amazon library, and removing it there is manual.

Only EPUB files are sent, and Amazon limits a Send to Kindle file to **200 MB**. A read-along EPUB that carries the audiobook is usually too big, so send the plain EPUB instead.

### The first time you open a book

A newly sent book gets your existing reading position once Amazon has prepared it, so the Kindle offers your place the first time you open it. If BookBridge cannot place it ahead of time, open the book once on the Kindle. It gets your position at the next check, or when you choose **Sync Now** on the book's window.

## Highlights and notes

Switch on **Sync Kindle highlights and notes** in My Integrations to exchange highlights, and the notes attached to them when they are created, between BookBridge and paired Kindle documents.

- New highlights made on the Kindle are yellow.
- A highlight you delete on either side is deleted on the other.
- Edits to the text of an existing note made in other readers are not pushed to the Kindle yet.

See [Highlights and notes](../using/koreader-devices.md#highlights-and-notes) for how highlights move between your other readers.

## Limits

- amazon.com accounts only.
- Only Send to Kindle documents. Store purchases and USB copies are not included.
- 200 MB per file; only EPUBs are sent.
- Amazon limits how often BookBridge may ask about your library. When it does, BookBridge says when the next check is allowed, and you can try again then.
