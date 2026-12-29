---
hide:
  - toc
description: "Connect StoryGraph to BookBridge with two cookies from a signed-in browser."
---

# StoryGraph

StoryGraph is a tracker: BookBridge posts your progress and finished books to it. It never moves your place in other apps. StoryGraph has no API, so BookBridge signs in with two cookies from your browser.

## 1. Turn it on (admin)

**Settings → Services → StoryGraph**

![Settings, StoryGraph card](../assets/guide/app-storygraph-settings.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable**, then **Save Settings**.
</div>

## 2. Add your cookies (each reader)

**Account → My Integrations → StoryGraph**

![My Integrations, StoryGraph](../assets/guide/app-storygraph-account.webp){ .bb-shot loading=lazy }

<div class="bb-callouts" markdown>
1. **Enable** it for your account.
2. **Session cookie:** the value of the `_storygraph_session` cookie.
3. **Remember-user token:** the value of the `remember_user_token` cookie.
</div>

Then **Save integrations**. [How to copy the cookies](../user-guide.md#storygraph-authentication) from your browser.

Signing out of StoryGraph in that browser can end the session. If updates stop, copy the cookies again.

When the edition you pick has a page count, BookBridge reports progress in pages.

**Finding the book.** The search box at the top of the link window takes a title, an author, a StoryGraph URL or a book ID. If several books fit, pick one from the list to see its editions.

**Choosing an edition.** On a book's page, linking StoryGraph opens **Select Edition**. Each edition shows its title and, when StoryGraph supplies them, its publisher, publication date and ISBN/UID. **Load more** adds editions without changing your selection, and the filter narrows the ones already loaded. If your saved edition is not visible, load it or choose an edition yourself before linking.

**Correcting a wrong link.** Link the book to the right one, and BookBridge moves your status, progress and read dates there, then removes the wrong book from your StoryGraph lists. This takes up to ten seconds. A star rating or review you wrote on the wrong book is not moved, so copy it first if you want to keep it. If the right book is already on your lists, it keeps its own status and gains the reads it lacks. If anything could not be moved, both the wrong book and the link stay as they were and the window tells you; link again to finish. The wrong book also stays if another of your BookBridge books is linked to it.

??? info "Other options"
    - **Add linked books to To Read** (My Integrations, with the default on the Settings card): turn it off and a
      linked book is added once you are more than 2% in, as
      Currently Reading. The setting is on by default.
