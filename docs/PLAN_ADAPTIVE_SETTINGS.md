# BookBridge adaptive settings

Make Settings easier to navigate by showing people the services and options that matter to their setup. Start with existing installations so people can benefit before the setup wizard arrives.

## In scope

**The adaptive redesign applies to the New UI only.** Classic keeps its existing layout, navigation and full set of controls. Both interfaces support the same functions, including the BookOrbit preference and reset confirmation.

- **Server settings.** Give administrators a sidebar for the services in use and an Add Service gallery for other services.
- **My Integrations.** Give each reader a personal list of connections and an Add Integration gallery limited to services the administrator allows.
- **Contextual settings.** Hide options unrelated to the reader’s setup and offer a Show all settings override.
- **Simple and advanced controls.** Keep common choices easy to reach and provide access to advanced options.
- **App navigation.** Keep core pages visible and adapt their contents to the services in use.
- **BookOrbit reset.** Each reader chooses Clear progress or Clear state under **My Integrations → BookOrbit → Advanced**. The backend must honor that reader’s choice.

## Automatic service visibility in the New UI

BookBridge decides which services to show. Keep **Show all services** available so people can inspect the full list they have permission to see. There are no individual visibility switches.

| Service condition | Default location | What the reader can do |
| --- | --- | --- |
| Configured and connected | Sidebar | Manage the connection. |
| Configured but unreachable | Sidebar | See the problem and troubleshoot it. |
| Saved with partial setup | Sidebar with **Incomplete setup** | Finish setup. |
| Manually disabled | Add service gallery | Reenable it with the saved configuration intact. |
| Never configured or added | Add service gallery | Start setup. |

**Add a service only after a successful save.** Opening a service in either gallery lets the person explore the form. Cancelling, leaving without saving, or a failed save leaves the normal list unchanged. Saving a partial configuration keeps it visible with **Incomplete setup** after reload.

Manual disablement takes priority over saved settings. An offline service stays visible. A service enabled by default with no saved setup belongs in the gallery.

### My Integrations

Apply the visibility rules to the signed-in reader’s own setup. Enabling a service on the server makes it available in **Add Integration**. It appears in the reader’s main list only once that reader saves the integration. Another reader’s connections have no effect on this list.

For example, if the server offers BookOrbit, KOReader and Hardcover, a reader using only BookOrbit and KOReader sees those two under My Integrations. The reader can add Hardcover from the gallery. A service disabled by the administrator cannot be added through the gallery or Show all services.

Preserve existing account recovery actions such as [disconnecting a linked Kindle](../templates/next/account_integrations.html#L82) even if the administrator later disables the service.

### Search and direct links

Search all settings the signed-in person may access, including hidden services and advanced options. Selecting a result or following a direct link temporarily reveals its section and focuses the requested field. Keep the normal service list, permissions and saved configuration unchanged. Browsing a result never adds or enables a service.

The [existing settings search and field links](../static/js/next/settings-p6.js#L223) already expand sections and locate fields. Check that an administrator can open a hidden Kindle setting from search and a bookmark, then return to the usual filtered view without losing unsaved edits. Verify that a regular reader cannot use either path to open an admin-only field.

### Core pages and shortcuts

Keep each role’s existing access to Library, Discover, Processing, Statistics, Account and Settings. Apply the same rules to the [desktop, mobile and keyboard menus](../templates/next/base.html#L107).

| Area | What adapts |
| --- | --- |
| Library and book details | Show relevant services and actions for the selected book. |
| Discover | Keep search available and show applicable discovery options. |
| Processing | Keep pending jobs accessible even if the reader disables a service. |
| Statistics | Hide irrelevant breakdowns. |
| Account and Settings | Show relevant devices, integrations and controls within the reader’s permissions. |
| Service and keyboard shortcuts | Offer configured services and available actions. |

For example, a reader with an ebook-only setup keeps the Statistics page and sees reading statistics. Audio alignment controls, transcription options and irrelevant listening breakdowns stay out of view.

## BookOrbit reset

Build on local dev commit `8bc88b4f`, the unpushed change that added [full BookOrbit reset](../src/api/bookorbit_client.py#L1272). The previous version wrote 0% only. Local [clear_progress](../src/sync_manager.py#L7423) still writes 0% and then requests the full reset once per distinct BookOrbit entry. The implementation chat needs that commit in its base.

| Advanced choice | What happens in BookOrbit for the linked book |
| --- | --- |
| **Clear progress (default)** | Send 0% for the ebook and return audio to the start where applicable. Never request a full reset, even if a write fails. |
| Clear state | Also mark the entry unread and clear the account’s positions, sessions, page statistics and reading history for that entry. |

**Clear progress applies on new installs and upgrades until the reader explicitly selects Clear state.** At reset time, read the acting reader’s preference. Never inherit another reader’s choice, including the administrator’s. BookOrbit decides how ordinary position updates affect its status and history.

**Verify reader isolation.** Use two readers with separate BookOrbit accounts linked to the same book. When only one opts into Clear state, only that account should receive a full reset request. Check the other reader still sees Clear progress after saving and reopening My Integrations.

Both [Classic](../templates/index.html#L4063) and the [New UI](../templates/next/_book_scripts.html#L455) currently ask “Clear all progress for this book?” The [reset route](../src/web/routes/book_actions.py#L145) already identifies the acting reader but ignores the result summary.

**Explain the saved choice at confirmation.** Both interfaces offer Cancel and Reset. Readers change the mode in My Integrations only. For a linked BookOrbit book, the dialog describes the effect before the reader confirms. Example wording for the BookOrbit portion follows.

| Saved choice | Example confirmation text |
| --- | --- |
| Clear progress | BookOrbit will return this book to the start. BookBridge won’t request deletion of your reading history. |
| Clear state | BookOrbit will mark this book unread and delete your progress, reading sessions, page statistics and reading history for this book. |

**Protect the reader’s choice.** Only the acting reader’s explicit Clear state preference authorizes a full reset. The [preference helper](../src/utils/user_config.py#L442) can fall back to server settings. Avoid that fallback here. Check the admin editor and provisioning API for indirect changes to a reader’s preference. A request parameter cannot override the preference.

Proposed safeguards include asking again if the saved mode changes while the dialog is open and reporting when progress resets but the full reset fails. Preserve the current behavior for other services. Check both modes with shared and separate ebook and audio entries.

## Design constraints

Preserve the [existing checks for Classic and New UI links and forms](../tests/test_ui_new_settings.py#L74). Verify that readers can change a setting in one interface and see the same saved value in the other.

The [settings save handler](../src/web/routes/settings.py#L199) treats missing checkboxes as off. [My Integrations](../src/web/account_helpers.py#L59) can also clear omitted text and selection fields. Test that saving an unrelated edit on either page preserves hidden values.

Audiobookshelf and Readest start enabled by default. Kindle and BookFusion store account details per reader. A status badge alone cannot establish which services are in use.

## Phased handoff and independent review

**One phase at a time.** After approval, a separate implementation chat starts with Phase 1. Use one implementation worktree based on local dev containing `8bc88b4f`. Record its path and base commit in every handoff. Preserve unrelated changes, including `PLAN_OF_ACTION.md` and `docs/PLAN_KINDLE_SYNC.md`. Keep the live checkout for integration.

**Implementation chat.** Follow the repository workflow. Implement only the assigned phase, include regression tests and update relevant user documentation and the changelog. Run focused tests and applicable JavaScript, template and syntax checks. Return the changed paths, test commands and results, evidence for each criterion, and any unresolved risk. Stop for review. Do not run or retry the full suite, commit, merge, deploy or push.

**Originating chat.** Review the diff independently against the phase criteria. Check the failure paths and reproduce the important behavior. Return findings to the implementation chat for correction and recheck them. After focused tests finish, run `.venv/Scripts/python.exe tests/run_all_tests.py` with Git Bash first on PATH. Follow the shared test lock. Record counts and compare them with the current baseline.

**Advance only after review.** Once checks pass, update branch status, commit and integrate locally into dev, restart or rebuild as required, and verify the affected flow. Use disposable accounts and books for destructive checks and clean them up. Record the reviewed commit and evidence before assigning the next phase. No push, publication or release is authorized.

### Phase 1 — BookOrbit reset preference

Deliver the reader’s reset choice independently of the redesign. Use the [BookOrbit reset requirements](#bookorbit-reset) in both interfaces.

- [ ] On fresh and upgraded accounts, confirm that missing, invalid or unavailable preferences never trigger a full reset. A failed progress write cannot escalate the action.
- [ ] Save opposite choices for two readers, reload and switch interfaces. Verify the backend acts only on the requesting reader’s choice and linked entries. Ignore any attempted reset override.
- [ ] Exercise ebook only, audio only, two separate entries and one shared entry. Check zero writes in both modes and exactly one full reset per distinct entry only in Clear state mode.
- [ ] Verify the confirmation describes the effect, Cancel makes no writes and unrelated services retain existing reset behavior. Test a changed preference during confirmation and a failed full reset. Report the actual outcome.

### Phase 2 — Automatic service detection

Establish the [visibility rules](#automatic-service-visibility-in-the-new-ui) for the server and each reader before changing the menus.

- [ ] Test each row of the visibility table, including an offline configured service, a saved partial setup and a disabled service with credentials. Confirm that a fresh install with default switches on does not appear configured.
- [ ] Compare an administrator and two readers with different integrations. Verify each sees only their permitted choices. Include services with personal credentials and a built-in KOReader server.
- [ ] Verify that calculating visibility leaves credentials, service enablement, polling and sync behavior unchanged. Document how the chosen signals distinguish a saved setup from untouched defaults.

**Phase 2 signals.** Detection covers the fourteen existing service tabs and Shelfmark (the acquisition integration). It returns existing connection-test IDs, including `booklore` for Grimmory, rather than renaming integration identifiers. A server entry uses shared endpoint settings and connection fields from a single global or active-reader account bundle; it never combines two incomplete logins. Explicitly enabling a normally-off service is a server setup step. Bootstrapped defaults (including ABS and Readest enabled, default cloud URLs and collection names) and UI badges are not setup evidence. Reader entries use non-default saved account fields from the reader's own credential row set, including partial text/secret values and connect-managed tokens, never global account credentials unless the caller explicitly opts into the primary admin’s existing global fallback (Phase 4). Explicit off wins over saved setup; untouched default-off entries stay not configured. Shared endpoint values are required where relevant, but never add a service to a reader's list on their own.

| Service | Complete connection signal (in addition to permitted enablement) |
| --- | --- |
| Audiobookshelf | Server URL and API token; legacy disabled URL/token is not a connection. |
| KOReader / KoSync | Server: explicitly enabled built-in endpoint or saved external URL. Reader: own sync username and password, no URL required. |
| Storyteller / Grimmory | Corresponding server URL and username/password. |
| BookOrbit | Server URL and API key or username/password. |
| Kavita | Server URL and authentication key. |
| BookFusion | Account access token; default API URL usable. Upload API key alone is partial. |
| Kindle | Reader's connect-managed token, device key and serial; release kill switch forces server disabled and hides the reader choice. Existing disconnect remains independent. |
| Readest | Email/password or stored access/refresh token; default Supabase URL usable. |
| Calibre-Web Automated | Server URL and OPDS username/password or Kobo sync token. |
| Hardcover | API token. |
| StoryGraph | Session cookie and remember-user token. |
| Goodreads | Browser cookie, cookie refresher URL or signed-in Selenium URL. |
| Fable | Email/password. |
| Shelfmark | Server URL (open servers supported); reader must have their own saved username/password for complete setup. |

The existing connection-test dispatcher returns transient responses; dashboard drift and readiness are not service connection results. Without a suitable retained result, complete setups have status and reachability `unknown`. The detection functions accept optional already-held, saved-configuration results scoped to that server or reader; these change only status/reachability, never placement. No network requests, cache, writes, or runtime enablement changes occur. Phase 4 must keep linked-Kindle disconnect accessible even when the service is excluded from the reader's allowed choices.

### Phase 3 — Administrator sidebar and Add Service

Use Phase 2 to present server settings in the New UI.

- [ ] Check fresh and existing installs on desktop and mobile. An empty sidebar offers a working Add Service path. Existing connections appear without reconfiguration.
- [ ] Browse, cancel, fail validation and reload. None adds a service. Save a partial configuration, reload and see Incomplete setup. Complete it and verify the status changes.
- [ ] Disable and restore a service through the gallery. Verify retained values, Show all services, connection testing and saving an unrelated field. Compare Classic before and after.

### Phase 4 — Personalized My Integrations

Apply the same rules to the reader’s [personal connections](#my-integrations).

- [ ] Reproduce the BookOrbit, KOReader and Hardcover example with two readers. Connecting or disabling an integration changes only that reader’s list. Unavailable services cannot be added.
- [ ] Check successful saves, abandoned forms and retained hidden values, including the Phase 1 preference. Keep existing disconnect actions accessible when a service becomes unavailable.
- [ ] Verify administrators can manage server configuration independently of their own account. Confirm that switching readers reveals no other reader’s account data.

### Phase 5 — Contextual settings, advanced controls and search

Keep common controls visible and reveal advanced or unrelated settings on demand.

- [ ] Compare an ebook-only setup with one that also uses audio. Verify common controls are easy to reach, advanced controls can be expanded, and Show all settings reveals permitted options.
- [ ] Follow the [search and direct link example](#search-and-direct-links). Check keyboard focus, returning to normal visibility, unsaved edits, the changed-only filter and permission boundaries.
- [ ] Save with hidden fields and compare stored text, checkbox, selection and secret values. Check both interfaces retain equivalent saved values.

### Phase 6 — Adaptive page contents and shortcuts

Apply the [core page rules](#core-pages-and-shortcuts) across the New UI.

- [ ] Compare desktop, mobile and keyboard navigation as a reader and an administrator. Core destinations stay in place within each role. Check service shortcuts and book actions against the actual integrations and book mappings.
- [ ] Check Discover, Statistics and Account with and without audio, trackers and device integrations. Disable a service with a pending job and verify the job remains reachable in Processing.
- [ ] Repeat the full reader journey from gallery selection through save, search, book details and reset confirmation. Confirm Classic retains its layout and all functions.

## Open questions

None remain. The plan is ready for review.

## Deferred

- Revisit the first-run wizard after adaptive settings. The proposed first screen after account creation lets readers pick services to guide the rest of setup.
