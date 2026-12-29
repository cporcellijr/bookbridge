---
hide:
  - toc
description: "Connect Hardcover to BookBridge: turn it on in Settings, and each reader adds their Hardcover API token in My Integrations."
---

# Hardcover

Hardcover is a tracker: BookBridge posts your progress and finished books to it, and can push highlights and turn Grimmory shelves into Hardcover lists. It never moves your place in other apps.

## 1. Turn it on (admin)

**Settings → Services → Hardcover**

![Settings, Hardcover card](../assets/guide/app-hardcover-settings.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable**, then **Save Settings**.
</div>

How soon progress is posted is under **Settings → Reading & Sync → Posting to trackers**.

## 2. Add your token (each reader)

**Account → My Integrations → Hardcover**

![My Integrations, Hardcover](../assets/guide/app-hardcover-account.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable** it for your account.
2. **API token:** copy your personal API token from your Hardcover account settings.
</div>

Then **Save integrations**.

**Finding the book.** The search box at the top of the link window takes a title, an author, a Hardcover URL or a book ID. If several books fit, pick one from the list to see its editions.

**Choosing an edition.** On a book's page, linking Hardcover opens **Select Edition**. Each edition shows its title, language and publisher when Hardcover supplies them, and the most tracked editions come first. Type in the filter to narrow a long list, for example `ebook english`. Your linked edition stays selected in that order. If it is unavailable, choose an edition before pressing **Link Book**.

**Correcting a wrong link.** Link the book to the right one, and BookBridge moves your shelf entry there: status, read dates, rating, notes and review. It then checks that everything arrived and removes the wrong book from your Hardcover shelf. This takes up to ten seconds. If the right book is already on your shelf, it keeps its own status, rating, notes and review, and gains the reads it lacks. The next sync sends your reading position. If anything could not be moved, both the wrong book and the link stay as they were and the window tells you; link again to finish. The wrong book also stays if another of your BookBridge books is linked to it.

**Keeping a book off Hardcover.** Tick **Keep this book off Hardcover** in the link window. BookBridge stops sending your progress, highlights and lists for that book. What is already on Hardcover stays, and other readers keep their own choice.

??? info "Other options"
    - **Add linked books to Want to Read** (My Integrations, with the default on the Settings card): turn it off and a
      linked book is added once you are more than 2% in, as
      Currently Reading. The setting is on by default.
    - BookBridge uses the edition on your current Hardcover read or shelf to calculate pages or listening time. If Hardcover has no edition selected, BookBridge uses the edition linked on the book's page in BookBridge.
    - **Grimmory shelves to Hardcover lists** (My Integrations, with defaults on the Settings card) adds each matched
      Grimmory book to a Hardcover list named after its shelf.
    - Hardcover lists can also become KOReader collections; see [KOReader](koreader.md#koreader-collections-optional).
    - **Also post my highlights to Hardcover** (Settings → Reading & Sync → Highlights & notes) posts KOReader
      highlights made in the yellow style.
