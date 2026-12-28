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

??? info "Other options"
    - BookBridge uses the edition on your current Hardcover read or shelf to calculate pages or listening time. If Hardcover has no edition selected, BookBridge uses the edition linked on the book's page in BookBridge.
    - **Grimmory shelves to Hardcover lists** (My Integrations, with defaults on the Settings card) adds each matched
      Grimmory book to a Hardcover list named after its shelf.
    - Hardcover lists can also become KOReader collections; see [KOReader](koreader.md#koreader-collections-optional).
    - **Also post my highlights to Hardcover** (Settings → Reading & Sync → Highlights & notes) posts KOReader
      highlights made in the yellow style.
