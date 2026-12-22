# Courier

A local Gmail client for Linux. Python backend, system WebKitGTK window, no bundled
Chromium, no Electron, no calendar.

Extra local development rules live in `.dev/`.

## Run

```sh
cd courier
./run.sh
```

Install the Debian package built from a checkout:

```sh
./packaging/build-deb.sh 1.0.0-1 dist
sudo apt install ./dist/courier_1.0.0-1_all.deb
```

Install a menu launcher for the checkout:

```sh
./install.sh
```

Remove the launcher but keep mail data:

```sh
./install.sh --uninstall
```

Developer mode:

```sh
COURIER_DEV=1 ./run.sh
```

Server only:

```sh
python3 -m app.main --serve
```

Runtime data lives in `~/.local/share/courier/` (`courier.db`, `courier.log`). Override
with `COURIER_DATA_DIR`. The database holds accounts, OAuth tokens, cached mail, and
settings. Directory mode is 0700, database 0600.

Do not put development data under `/tmp`; it may be cleared when the session restarts.
Project-local development artifacts live under `.dev/` (ignored by `.gitignore`).

## Requirements and platform

- Debian 12 / LMDE 6 with WebKitGTK 2.50 or newer.
- Python 3.11+ with `gi`, GTK 3.24, WebKit2 4.1.
- No pip packages, no Node build step, no npm runtime dependencies.

Memory footprint is roughly 300 MB PSS total across the Python
process and its WebKitWebProcess. WebKit hardware acceleration is deliberately disabled
by default to reduce memory; `COURIER_GPU=1` leaves it on.

## Architecture

```
LICENSE          MIT license
app/
  main.py        GTK window, WebKit settings, downloads, external links, server lifecycle
  server.py      local HTTP API, static files, page-token auth, OAuth callback, SSE AI proxy
  store.py       SQLite schema, threads/messages/accounts/labels/settings, counts
  gmail.py       OAuth helpers, Gmail REST client, MIME parser/builder
  sync.py        full/incremental sync, history paging, labels, older page tokens
  ai.py          OpenAI-compatible streaming summaries, prompt building, key isolation
  snippets.py    local email snippets: GitHub notification summaries and activities
  updater.py     release asset download, SHA-256 verification, package install
  notifications.py desktop notifications, sounds, AI notification summaries
  theme.py       account colour palette
  web/
    index.html
    styles.css
    icon.svg
    js/app.js    UI state, rendering, events, composer, settings, menus, lightbox
    js/body.js   sanitising, signature/quote detection, per-fragment iframes, images
    js/emoji-data.js  generated Unicode emoji names, categories, shortcodes, keywords
    js/icons.js  inline SVG icon set
    setup/       cropped Google Cloud screenshots for the setup guide
    sounds/soft-knock.wav  bundled default notification sound
    vendor/purify.min.js
tests/
  test_core.py    Gmail parsing, MIME building, store counts, labels, paging, sync
  make_demo.py    sample two-account database for UI work
packaging/
  build-deb.sh    builds an Architecture: all .deb without external tools
  courier         installed /usr/bin wrapper that sets PYTHONPATH
  courier.desktop menu launcher, installed under /usr/share/applications
  courier.1       manual page, installed under /usr/share/man/man1
  copyright       package copyright file
.github/workflows/
  debian.yml      JS checks, tests, .deb artifact, release asset on v* tags
docs/
  courier.png     main README screenshot, taken from the demo database
  themes/         collapsed README theme-combination screenshots
.dev/            ignored local demo DB, Chrome profile, helper scripts, screenshots
```

`app/__init__.py` defines `APP_VERSION`; bump it with each release. The Updates section
compares it with the latest GitHub release tag returned by `releases/latest`.

### Network and auth

- The HTTP server binds only to `127.0.0.1` and uses a random per-run page token.
  API routes require `X-Courier-Token` (or `t=` for image/attachment GETs).
- OAuth uses a Desktop app client created by the user. The auth flow generates
  state + PKCE, opens the default browser, and listens on the app's random loopback
  port. The redirect URI is the loopback root, `http://127.0.0.1:<port>`, which Google
  accepts for Desktop clients. The callback can also be served at `/oauth/callback`.
- Scopes: `https://www.googleapis.com/auth/gmail.modify` and
  `https://www.googleapis.com/auth/gmail.send`, plus `openid`, `email`, and `profile`.
  Keep the Google Cloud app in Testing and add the account addresses as test users.
  Google issues 7-day refresh tokens for external apps in Testing; the setup guide and
  README both mention this.
- Google setup is a six-step modal, not a wall of Settings fields. It opens on first
  launch while `googleSetupSeen` is false and reopens from **Settings → Accounts → Open
  setup guide**. It deep-links to project creation, Gmail API, Google Auth platform
  Branding/Audience/Data Access, and Clients, with an actual Google Cloud screenshot for
  each step. The screenshot assets live in `app/web/setup/`. The support email is replaced
  with `you@example.com`; client IDs and secrets are redacted. Never commit real account
  emails, client IDs, or secrets in these images. Replace the screenshots when Google
  changes the console; do not add CSS mockups back. Step 6
  imports the Desktop client JSON. `POST /api/oauth/import` validates the `installed`
  object (rejecting `web`), the client ID suffix, and the client secret.
  `POST /api/choose-oauth-json` uses a native GTK chooser in the desktop app; the paste
  box is the browser/server-only fallback. Replacing an existing client warns first and
  can require connected accounts to reconnect.
- `account_public` exposes the stored `scope`. After Google sign-in, the setup modal checks
  it against `GOOGLE_OAUTH_SCOPES` and lists missing permissions with a **Reconnect**
  action in the setup footer. Setup is complete only after a client is imported, an account
  is connected, and no scopes are missing. The setup modal blocks the automatic Settings
  open while it is visible; closing it sets `googleSetupSeen` and, on first run, opens
  Settings → Accounts.
- Google moved consent configuration to the **Google Auth platform**: Branding,
  Audience, Data Access, and Clients. Setup copy follows the official
  Google Workspace guides. The old "OAuth consent screen" labels are
  wrong; account setup uses Branding > Get started, Audience > Test users,
  Data Access > Add or remove scopes, and Clients > Create client > Desktop app.
  There is no redirect URI field to fill for a Desktop app.
- Background refresh modes live in the `refresh_mode` setting: fast = 10s (default),
  balanced = 60s, manual = no periodic sync after the startup pass. The GUI triggers an
  immediate sync after startup and whenever the window is shown from the tray; the
  background loop remains the periodic fallback. The frontend polls
  local `/api/state` every ~5s. Sync completion is signalled by `sync.revision`, bumped
  whenever thread metadata is upserted or removed, so the list refreshes without relying
  on catching a short syncing window. Gmail push is not used because it requires a public
  Pub/Sub webhook; polling at this rate is far below documented Gmail quotas.
- Secrets (OAuth client secret, refresh tokens, AI key) stay server-side and are never
  returned to the browser.
- A token endpoint failure sets `needs_reauth` only for `invalid_client`, `invalid_grant`,
  `invalid_scope`, or `unauthorized_client`. Rate limits, 5xx responses, and network errors
  stay transient, so a temporary Google outage cannot log an account out. Accounts already
  marked `needs_reauth` are skipped by the sync loop; the sidebar **Reconnect** action and
  the existing error state remain until sign-in succeeds, without repeating the same log and
  toast every 10 seconds.
- UI preferences are stored in the `ui_prefs` setting, not `localStorage`. The server
  injects theme, accent, and content-width into `<html>` in `_serve_index` so the first
  paint already has the saved appearance. Do not reintroduce `boot.js`.
- User labels are fetched from Gmail every 5 minutes during sync and stored in `labels`;
  only `type: user` labels are kept. The UI merges same-named labels across accounts.
- Labels are alphabetical until the user drags one inside an account. The first manual
  drop sets `accounts.label_order_manual`, stores `labels.position`, and shows a one-time
  modal explaining that automatic ordering is off. Ordering is per account; merged All
  accounts rows stay alphabetical and are not draggable. Gmail refreshes preserve
  positions, and labels added later go to the end. `POST /api/labels/order` saves the
  order; `POST /api/labels/order/reset` clears it. The account editor shows
  **Label order: Automatic, alphabetical** or **Custom** with a reset button, and the
  account context menu offers **Reset label order** while a custom order is active. Reset
  asks for confirmation before restoring alphabetical order.
- Courier creates and edits labels with Gmail `users.labels.create` and `users.labels.patch`.
  Gmail accepts only its fixed label colour palette, so Courier sends the nearest allowed
  colour while keeping the exact chosen display colour and icon locally
  (`labels.local_color`, `labels.icon`). Gmail has no label icons; the editor note makes the
  local-only icon and colour behaviour explicit. `replace_labels` preserves both fields
  and `labels.position` across Gmail refreshes.
- Older mail is fetched a page at a time through `/api/threads/older`, which holds Gmail
  page tokens per account and folder or label. Local lists page with `limit`/`offset`
  and report `has_more`.
- The Gmail client uses the REST API with `urllib`, not IMAP. Full sync pulls recent
  all-mail, spam, and trash thread IDs, then metadata for each in a 4-worker pool.
  Incremental sync uses Gmail history plus a recent-list safety net. Bodies are loaded
  only when a thread is opened and are cached in SQLite. Search first shows local cached
  matches from thread metadata plus cached message subject/snippet/body text and HTML,
  then automatically runs a throttled Gmail search in pages (`POST /api/search` with
  `page_tokens`; 10 results per account per page, up to 12 pages) that fetches metadata
  and merges results live. Search metadata fetching and account pages are paced, the
  client waits 1.4 s between pages, and quota/rate-limit replies are retried without
  surfacing Google's quota error toast. Enter submits immediately; typing debounces
  260 ms. While pages continue, the list shows a **Doing a more thorough search...**
  spinner row underneath results; during pacing/quota waits it reads **Waiting a moment
  to keep Google happy...**. Messages and drafts above 2 MB use the Gmail multipart
  upload endpoint instead of base64 JSON, which Gmail rejects around 5 MB. The MIME payload
  is capped at 34 MiB. Send and draft requests use XHR with a native timeout and upload
  progress; a send never waits for an in-flight draft save, and aborts it first. `_read_json`
  drains rejected oversized bodies and closes the connection before returning 413.

### Security

- DOMPurify sanitises mail HTML. It renders in a sandboxed iframe (`allow-same-origin`,
  popups) with scripts disabled, a restrictive iframe CSP, and a strict app CSP.
  Head `<style>` blocks are sanitised as a whole document and copied back into the
  fragment; otherwise DOMPurify drops them and designed mail loses its layout, including
  the CSS that hides desktop/mobile image pairs. Remote `<link>` stylesheets and fonts
  stay blocked by tag filtering and CSP.
- Conditional comments are expanded before sanitising. Downlevel-revealed content is kept
  with its markers removed, while downlevel-hidden Outlook-only blocks are dropped. This
  keeps desktop/mobile image swaps without duplicate fallbacks or Outlook-only markup.
- Remote images are rewritten to a transparent pixel and blocked by CSP until the user
  selects Show images for that message. 1×1 tracking pixels are removed.
- Links are forced to target `_blank`; the native shell opens only http, https, and
  mailto URLs in the system browser. File and JavaScript URLs are ignored.
- Attachments use per-index local URLs with the page token. Header values and filenames
  are sanitised before response. Clicking an attachment calls
  `POST /api/open-attachment`; `App.open_attachment` is installed by `run_gui` and
  validates that the URL is the local `/api/attachment` endpoint with the page token.
  The page sends an absolute attachment URL; the opener also resolves a relative
  `/api/attachment...` path against `app.base_url`. View downloads to
  `data_dir/attachments` (0700 directory, 0600 file) on a background thread and opens it
  with `Gio.AppInfo.launch_default_for_uri`. If there is no default app it shows
  `Gtk.AppChooserDialog`; failures use a native error dialog. Download uses
  `app.download_attachment`, which saves the bytes through a `Gtk.FileChooserAction.SAVE`
  dialog starting in Downloads. Do not use the WebKit script-message bridge for this; the
  server routes are the reliable path. Do not send arbitrary URLs or filenames to the
  shell.
- Compose subjects, references, addresses, and attachment names are stripped of CR/LF
  before MIME construction.
- Browser dialogs are not used. Connection removal and link creation use the in-app
  modal (`showModal`) so WebKitGTK behaves consistently. Permanent deletion is not
  exposed: `gmail.modify` allows trash/untrash but not bypassing Trash; requesting the
  full-mail scope only for that was not worth the extra access.

### UI decisions to preserve

- UI font: Liberation Sans first, then Helvetica Neue/Arial. Nimbus Sans caused visibly
  high glyph baselines inside flex-centered buttons and labels in WebKitGTK, so do not
  put it back into `--ui-font`. Email bodies keep their sender fonts.
- The visual language is restrained iPhone 4-era desktop: fine bevels, subdued gloss,
  inset wells, hairline rules, paper-like message sheets. Do not add heavy textures,
  glassmorphism, neon glows, giant icons, or marketing copy.
- No eyebrow labels, no AI badges, no calendar.
- Account badges use the custom `accounts.username` field (falling back to the part
  before `@`) and the custom `accounts.color`. There is no dot inside the badge. The
  full address is in the title.
- Badge placement is controlled by `prefs.badgePosition`: before/after sender or
  before/after subject. Label chip placement is `prefs.labelPosition` with the same four
  choices. In a shared position the account badge comes first, then the label chips.
  Label chips use `label_summary()["ids"][account_id]` to match thread label IDs, show at
  most two, and deliberately remain visible when `accountFilter` hides the account badge.
- The reader toolbar is a direct child of the scrolling reader, so it spans the full
  pane width, including Reading and full-screen modes. Do not put it back inside the
  max-width reader-inner. Reader-inner top padding is intentional breathing room below
  the action bar.
- Snippets are per-thread summary cards rendered in `#snippet-slot` between
  `.thread-head` and `.thread-content` (above the messages, below the subject). Settings
  → Reading has a Snippets row with brief copy and a **Modify snippets** button; it opens
  a modal listing available snippets with a top-level **All snippets** switch plus one
  switch per snippet. The modal toggles `state.prefs.snippets[id]` and saves through
  `/api/prefs`; the master switch turns every available snippet on or off and reflects
  whether all are enabled. `UI_PREF_DEFAULTS["snippets"]` starts as `{"github": true}`;
  `_clean_ui_prefs` accepts only known boolean snippet ids and the global
  `snippetsCollapsed` toggle. `SNIPPETS` in `app.js` mirrors the available providers.
- `app/snippets.py` computes snippets server-side in `/api/thread` (key `snippets`) so the
  browser only renders structured data, never scraped HTML. The GitHub snippet requires a
  GitHub notification subject `[owner/repo] Title (PR #N)` / `(Issue #N)` (the PR/Issue
  word is optional for issue-style `(#N)` subjects), at least one message from
  `notifications@github.com`, and at least one recognised activity. Activities cover
  review requests, approvals, change requests, pushes with commit lines, merges,
  closes/reopens, comments/reviews (first prose excerpt, skipping quoted diff lines),
  mentions/assignments, opened, and labels; Vercel bot deployment tables become
  deployment rows with project/status. Do not show snippets for every GitHub email: release
  notices and unrecognised formats return no snippet. Status is derived from the activity
  sequence (Merged/Closed/Approved/Changes requested/Review requested/Open) and returned
  with `title`, `repo`, `number`, `url`, `kind`, `activities`. No status badge is shown.
  The card uses a consistent tone-coloured 1px border all around (no thicker left edge)
  and a subtle tone wash: merged purple, approved green, open accent, review/changes
  amber, closed red. Its header is a 50/50 split with no dividing line: the left status
  panel holds a 36px circular tinted icon, bold tone-ink status label, and the latest
  status-related activity actor/action and time; the header background fades from the
  tone tint across the middle half of the header (25%–75%) into the right panel. Status
  icons: merged `gitMerge`, approved `checkCircle`, review `eye`, changes `warning`,
  closed `xCircle`, open `gitPullRequest`. The right panel holds the repo/kind kicker,
  linked title, and an **Open on GitHub** text link (both `_blank` external links). Status
  remains in the card's `aria-label`. Activities are chronological (oldest first, ties
  kept in message order) with commits, deployment status, and comment excerpts. Long
  lists initially show the latest three activities in chronological order with **Show N
  earlier updates** / **Show less** controlled by `state.snippetExpanded` keyed by thread
  and snippet id. The header's **Hide activity** / **Show activity** button toggles the
  whole activity area (the list and earlier-updates button) while keeping the status
  panel, repo/title, and links visible; the state is the persisted boolean
  `prefs.snippetsCollapsed` (default false) so collapsing one snippet keeps the next
  snippet collapsed too. Use `chevronUp` when open and `chevronDown` when collapsed.
  Escape closes the modal without closing Settings. Opening a thread
  passes `anchorSnippet: true` through `renderReader`/`mountThreadContent`; when a
  `.snippet-card` is visible in `#snippet-slot`, the reader stays anchored at the top of
  the thread (scrollTop 0, no latest-message jump during/after settling) so the snippet
  is visible instead of scrolling past it to the latest message.
- Message width is controlled by `prefs.contentWidth`: standard 880px, wide 1120px
  (default), full. The server writes it to `<html data-content-width>` before paint.
- Reply composer is never an overlay. Tray mode splits the reader vertically; panel
  mode splits horizontally and hides the list pane so the message remains readable.
  Composer content is preserved when switching modes or minimizing.
- Signatures and quotes are hidden behind explicit `Show signature` / `Show quoted
  text` rows. This is a core feature; never regress it. Forwarded chains use **Show
  forwarded messages** and render each embedded message in its own container with its own
  signature fold.
- `measureFrame` uses the greater of the body rect's bottom and `body.scrollHeight` (or the
  transformed rect height when scaled), not `body.offsetHeight` or
  `documentElement.scrollHeight`; the iframe viewport otherwise makes every short message
  150px tall. The rect bottom covers collapsed top margins that `scrollHeight` misses, which
  otherwise clips the last line of a forwarded message.
- Summaries push content down in their own panel, with no decorative AI chrome. The
  summary body traps wheel scroll at its boundaries so overscroll does not move the
  email thread.
- A one-message thread summarizes that message directly from the toolbar. Longer threads
  open a menu with thread, latest-message, and unread options. Threads with five or more
  messages show a compact **Summarize** offer below the thread. The summary panel also
  lives at the bottom of the thread, after the messages. Starting a summary from the
  toolbar scrolls the reader to that panel.
- Right-click summaries open a popover at the pointer and do not disturb the reader. The
  popover title bar is draggable; the first click outside closes it without activating the
  thing underneath (capture-phase handler), like the context menu.
- Completed reader summaries live in an in-memory cache: ten entries, 30-minute TTL.
  Reopening a thread restores its most recent summary; the X button discards that entry.
  Regenerate bypasses the cache. Do not cache context-popover summaries.
- Account and thread context menus are custom HTML. Thread rows offer summary,
  read/unread, spam, archive, and delete; account rows offer customisation, filtering,
  and reconnect. Marking the open thread unread closes the reader so no thread is selected,
  and updates cached message labels so the unread-summary option stays truthful. Inputs and
  editable fields keep the native edit menu.
- The unread-only list keeps the open thread visible and selected after it is marked read.
  `withPinnedUnreadThread` re-inserts the selected summary after each unread fetch, but only
  when it was already in the current list. A newly sent SENT-only thread opened after sending
  must not be pinned into Inbox. `renderList` hides read threads again as soon as
  `selectedKey` clears. Leaving the reader removes the row immediately and reloads the
  unread list; opening another thread drops the previous one. Do not reload an unread list
  without preserving the selected thread.
- AI summaries are gated by `aiEnabled` plus a configured endpoint, and are off by default.
  While either is missing, hide the toolbar **Summary** button, thread-list context summary
  items, reader overflow summary item, the five-message offer, and cached summary
  restoration. Turning it on requires the
  responsibility acknowledgement modal; only then do the endpoint/model/key fields render.
  Turning it off closes open summaries. The AI section warning must remain visible even
  when the fields are hidden. Notification AI controls live at the bottom of the AI section,
  not in Notifications.
- Settings is a page in `.main`, not an overlay. It hides the list and reader, marks the
  Settings sidebar row active, and dismisses when Inbox, All Accounts, a folder, a label,
  search, or Compose is used. The header is full width and has no back button. Settings is
  two-tiered like the mail views: the full-width `.settings-head` (title left-aligned with
  the Settings nav column, 22px inset) sits above `.settings-body`, which holds a
  `.settings-nav` column (same list background, border, row hover/active treatment, width
  `--settings-nav-width`) beside the scrolling `#settings-page`. Section order is
  Accounts, Notifications, Appearance, Reading, Mail, Window, AI summaries, About &
  Updates (the `updates` section keeps its id for `openSettings("updates")` and
  notification links but is labelled **About & Updates**). The About & Updates section
  keeps update controls first, then the update note, then an app-icon + **Courier**
  subtitle (`settings-about-head`, `brandMark(24)`) separated from Updates by a hairline
  top border, with the description copy below it aligned to the left padding (no extra
  indent), followed by a borderless two-column `.settings-about` `<dl>`
  grid with GTK/WebKitGTK, the GitHub link, and the current version (moved out of the
  update note). Nav rows come from `SETTINGS_SECTIONS` in the same order with
  `data-action="settings-section"`; clicking a row calls `scrollSettingsSection`, scrolls
  the page to the section (14px top offset, Accounts to 0), and marks the row active with
  `aria-current="true"`. A passive scroll listener on `#settings-page` calls
  `syncSettingsNavActive`, which marks the last section crossing the page top +56px
  threshold (and the last section at the bottom). Re-rendering or reopening Settings
  preserves the page scrollTop; `openSettings(focus)` still scrolls to and focuses the
  Updates button, AI controls, or setup callout as before. The Updates
  section compares `APP_VERSION` with GitHub's latest release. Automatic checks are off by
  default; when enabled they run after 15 seconds and then at 1, 5, or 8 hour intervals.
  `POST /api/update/check` returns the latest tag, URL, whether it is newer, the
  checksummed `.deb` asset, and the install mode. A newer
  version sends one desktop notification per version with the version in the title; clicking
  it opens Settings and scrolls to Updates. Manual status lives in `#update-status`;
  automatic checks only toast once per version when no desktop notification was sent.
- In-client updates only run for the packaged app at `/usr/lib/courier`; a source checkout
  shows the checkout reason and never replaces itself. `app/updater.py` asks the GitHub
  release API for the asset, requires a `sha256:` digest, streams the `.deb` into
  `data_dir/updates` (0700 directory, 0600 file), and rechecks the digest before install.
  The browser never supplies a URL. Installation uses `pkexec` plus
  `apt-get install -y --no-install-recommends` with noninteractive configuration handling,
  or `xdg-open` as a desktop-installer fallback. Installer tools are resolved from fixed
  `/usr/bin` paths, never `PATH`, and commands run without a shell. The operation is
  asynchronous and exposed through `GET /api/update/status`; `POST /api/update/apply`
  starts it.
  `update_installed_version` keeps the restart offer after Settings is closed. The
  **Restart Courier** button calls `POST /api/update/restart`, which re-execs
  `python3 -m app.main` with the original arguments after `App.stop()` releases the
  single-instance socket.
- Accounts own their labels in the sidebar. Each account row has a disclosure control;
  labels are nested beneath it, five at a time with Show more. All accounts is expandable
  too and shows merged labels. Selecting an account where the current label does not exist
  clears the label and shows that account's folder. Label summaries include labels with
  zero synced threads so accounts with older or unsynced labels still show them; selecting
  one fetches its threads from Gmail. Keep sidebar and list counts scoped to the account.
  Right-click an account for **Create label** and a label row for **Edit label**. The editor
  changes the Gmail name and colour plus the local icon; label rows and thread chips use the
  selected icon.
- Switching accounts collapses the previously active account and expands the new one,
  including All accounts. Chevron expansion is independent of the current filter.
- Account badges are omitted while `accountFilter` is set; they return in the merged view.
  Label chips do not disappear in that case.
- Schema v7 adds the `views` table and `accounts.default_view_id`. Schema v8 adds
  `accounts.signature_enabled` and `accounts.signature_html`. Schema v9 adds
  `labels.local_color` and `labels.icon`. Schema v10 adds `accounts.label_order_manual`
  and `labels.position`. Schema v11 adds `accounts.avatar_url` for the Google account
  profile picture.
- Account signatures live on the account, not in UI preferences. The account editor has a
  **Signature** toggle that reveals **Signature editor**. Its wide modal is titled
  **Signature editor for [email]**, is capped at 80vh, and explains that the signature is
  added automatically. The lorem ipsum sample sits above the signature inside the same
  uneditable paper, with `user-select:none`; clicking it explains that it is example text.
  A rich text editor provides the composer formatting, link, image insertion, image
  resizing, and toolbar/keyboard undo and redo, with a **Signature goes here...**
  placeholder when empty. Closing a changed editor through Cancel, Escape, or the backdrop
  asks **Discard signature changes?** with **Discard** and **Return to editor**. Signature
  images are stored as data URLs and are converted to inline MIME parts when sent.
  Signature HTML is sanitised with DOMPurify before saving and capped at 6 MiB. The
  signature toggle and the modal save immediately. The account editor's Save/Cancel buttons
  sit above a divider before the Signature section and only persist the account fields above
  that divider.
- The composer editor and signature editor paper follow the selected `emailTheme` while
  their content is plain. Any styling, formatting element, link, table, or image switches
  the paper to Fog white so the editor matches what the recipient sees. Returning to plain
  content restores the selected theme without a toast. The first switch to white in an app
  session shows **Styling detected. Changed background to match what the recipient would
  see.** once; later switches do not repeat it. A MutationObserver on each editor keeps the
  paper class in sync with typing, formatting, pasted content, images, and signature
  changes.
- `/api/state` never includes signature HTML. `GET /api/signatures` loads the per-account
  HTML once into `state.signatures`; account updates return the saved HTML so the cache can
  be refreshed without polling it every five seconds.
- The composer inserts an enabled account signature as an editable trailing
  `div[data-courier-signature]` block after a `div[data-composer-body-start]` spacer. The
  spacer provides the line for text entry and the usual **Write a message** placeholder
  when the body is still empty. Changing the From account updates the editor DOM in place
  instead of re-rendering the composer, preserves the message and the
  `data-composer-body-start` spacer, restores the previous caret, captures the old
  signature into `composer.signatureOverrides`, and restores edited signatures when
  switching back.
  Drafts retain the wrapper and edits; opening a draft preserves an existing wrapper when
  its account still matches, and otherwise replaces it. The wrapper is unwrapped only for
  send so Gmail drafts and repeated opens do not duplicate the signature. Reply composers
  put the caret in the spacer. Signature images stay data URLs in the editor and are
  adopted by the normal inline-image path on draft save or send.
- Custom views live in the `views` table and are scoped to one account. The filter shape
  is `include_labels`, `exclude_labels`, `include_senders`, `exclude_senders`,
  `include_subject`, `exclude_subject`, and `include_sent`. Include labels and senders are
  ANDed; excludes win. Spam and trash stay hidden unless explicitly included. Draft-only
  threads are hidden, but a reply draft that also carries `INBOX`, `SENT`, or `STARRED`
  must remain visible in views; do not hide every thread with a `DRAFT` label. A
  single-message sent-only thread stays out of views unless **Include sent mail** is on or
  the view explicitly includes `SENT`; threads with a reply remain visible.
  `GET /api/threads` with `view=<id>` returns `view_total`; view lists are local and never
  page through Gmail. Views render above labels under the account with an eye icon.
  Right-click an account for **Create custom view**; right-click a view to edit or delete.
- `accounts.default_view_id` selects the view opened when an account is chosen, including
  `window.courierOpenAccount`. Deleting a view clears that reference. The account editor
  exposes it as a select with Inbox as the fallback. Custom views are Courier-local
  filters; they do not alter Gmail filters or labels.
- The sidebar and list panes have persisted widths (`sidebarWidth`, `listWidth`). Resizers
  are keyboard-accessible separators; drag and arrow keys update the CSS variables and
  save through the normal preference debounce. Resizers hide when the pane is hidden or
  the sidebar is collapsed.
- AI summary bodies go through `clean_email_body` in `ai.py`, not the raw body. It drops
  known quote/signature HTML containers (`gmail_quote`, `gmail_signature`, etc.), `>`
  quote lines, `On ... wrote:` / `Original Message` / Outlook header markers, `--`
  separators, common closers, and contact-only signature tails. Quote-only forwards fall
  back to the original so the summary is not empty. Notification AI summaries use the same
  cleaner; do not read `body_text` directly there.
- AI endpoint/test requests are rejected server-side when `aiEnabled` is false.
  `notifications.py` requires `aiEnabled`, `notifyUseAI`, and a configured endpoint before
  using an AI notification summary. The notification monitor falls back to the normal
  sender/subject/preview when any of those is missing or the provider fails.
- The AI system prompt asks for short ordered bullet points rather than paragraphs, and
  tells the model to stop after the factual summary when nothing is required; the thread
  prompt no longer asks for a general action note. The UI also strips trailing "No action
  needed from you" boilerplate after streaming. This is needed because identifying the
  reader as "you" makes small models answer the action question explicitly.
- The app window must never scroll. `bindEvents` resets `window.scrollY` to zero so focusing
  a Settings control cannot move the whole shell and take the sticky header away.
- Settings copy sits directly under the option it describes. Notes use a 2–4px top gap,
  and a row or action block immediately following a note has no `border-top`; the account
  editor has no internal row/action dividers. The account editor has a single divider above
  the independent Signature section, and the Notifications Sound row keeps its separator
  after the archived-mail note. Toasts sit above the modal layer so feedback remains
  visible while a dialog is open.
- Email content themes are separate from client themes: `emailTheme` is fog, linen, sepia,
  graphite, or midnight. The five content themes pair with the client themes and live in
  the Appearance section below the client theme tiles, with paper preview tiles. Old saved
  values (paper/white/dark) migrate to fog/fog/midnight. The main message body chooses
  the selected content theme when it has no design tags; designed HTML and picture
  content uses the neutral white Fog palette so its own design is not recoloured. Theme
  classification happens after `body.js` removes folded signatures and quotes, so a
  designed signature must not force a plain main body onto Fog paper. Signature and quote
  frames use the main theme when their own fragment is plain, and Fog when they contain
  design tags. Simple Gmail `<div>`/`<br>` bodies count as plain. Design tags are `img`,
  `table`, `style`, `link`, `video`, `svg`, `canvas`, `iframe`, `object`, `embed`,
  `picture`, and `hr`; debug copies include whole-message and main-fragment tags.
  `body.js` owns the palette, applies CSS variables to the message host and inner paper,
  and passes the resolved palette into each sanitised iframe. On dark content themes, plain
  frames remove very dark inline text colours and dark `color` declarations in body style
  blocks so text such as Outlook's `color: rgb(0, 0, 0)` inherits the theme ink. Bright
  colours and links are preserved, and elements with an explicit background keep their own
  text colour so white cards remain readable.
- The message mount is `.message-body-host`; only the inner `.message-body` carries the
  paper border, padding, and shadow. Do not put the class on both, which produced a
  double frame.
- `recipientSummary` lists every To recipient by display name (or `me`) and appends
  `/ CC: name, ...` with display names. Keep the detailed recipient popover as the full
  To/Cc/Bcc list with addresses.
- The list header is 49px high to align its bottom border with the reader toolbar.
- Composer inline images are inserted at the saved selection with a `data-courier-cid`
  marker. On send they are rewritten to `cid:` URLs and sent as inline MIME parts in a
  `multipart/related` body. Inline images are not shown as attachment chips; unused ones
  are dropped at send time.
- Composer drafts are Gmail drafts. The debounced composer posts the same MIME content as
  send to `/api/draft`, which calls `drafts.create` or `drafts.update`; `draft_id` and the
  returned thread ID live on the composer object. The `drafts` SQLite table remains only
  as a legacy source and must not receive new drafts. `_get_thread` returns a `draft`
  object for DRAFT threads; `_thread_draft` pulls the composer payload from the parsed
  draft message, downloads attachments, and converts inline `cid:` images to data URLs.
  `restoreThreadDraft` opens new-message drafts full-height as `Draft · New message` and
  reply drafts minimized above the thread. Sending deletes the Gmail draft. A restored
  draft with an empty `subject` keeps the `Re:`/`Fwd:` subject derived from the thread;
  never let a blank draft subject override it. `primeComposerDraftBaseline()` recomputes
  `initialSignature` and `draftSignature` from the rendered editor after opening or
  restoring a draft, including inline images converted to CIDs. Merely opening a draft must
  not save it back to Gmail or bump its thread date. If a DRAFT thread no longer has a Gmail
  draft and no legacy payload, `_get_thread` removes the ghost thread (or drops the stale
  DRAFT label when real messages remain); a Gmail 404 on archive/trash/spam/inbox deletes
  the local ghost so it can be removed from Drafts. The send endpoint also removes any
  remaining Gmail drafts in the thread after a send, including a first draft save that was
  in flight when Send was clicked.
- DRAFT messages are filtered out of the reader; they belong only to the composer and the
  Drafts folder. `openThread` and `refreshSelectedThreadIfNeeded` both filter message
  labels before assigning `state.selected`, and set the local message count to the visible
  count so draft-only messages cannot cause endless quiet refreshes. A draft save can still
  move thread metadata, so `refreshSelectedThreadIfNeeded` compares visible message IDs and
  dates after the fetch. If only the draft changed, it updates the thread head, toolbar, and
  list in place without rerendering the reader, resetting expansion, or moving scroll.
- An untouched Reply must not create a Gmail draft. `composer.initialSignature` records
  the prefilled state and `saveComposerDraft` skips it; typing, attachments, or recipient
  changes then save normally. `openComposer` reuses an existing composer for the same
  thread instead of creating a second draft when Reply is clicked again. The composer
  header trash button runs `deleteComposerDraftAction`, confirms with `showModal`, deletes
  the Gmail/legacy draft, and refreshes the list.
- The sidebar has a **Drafts** folder (`DRAFT` label). Full and incremental sync list
  Gmail drafts explicitly; saving a new draft refreshes its thread metadata once so the
  folder updates without waiting for the next poll.
- The composer resize uses pointer capture and finishes on pointerup/cancel and window
  blur, so a fast drag outside the window cannot leave it stuck resizing.
- Composer Enter handling: Ctrl/Cmd+Enter sends; plain Enter in To/Cc/Bcc appends `, `
  and keeps focus; plain Enter in other composer inputs is prevented. Bare Enter must never
  submit the form. The server strips trailing commas/semicolons from recipient strings
  before `getaddresses`, so a trailing separator is not treated as an empty recipient.
  While the recipient suggestion list is open, Up/Down move the selection, Enter accepts
  it, Escape closes it, and Tab moves to the next field without selecting. Suggestions
  never open on focus alone; they require an input event.
- The To/Cc/Bcc fields are auto-growing textareas, not single-line inputs. Long recipient
  lists wrap; each field stops at 140px and scrolls internally. Pasted line breaks become
  `, ` separators before the draft is captured, and the fields regrow after composer,
  panel, layout, and window width changes.
- `GET /api/contacts` merges names from `threads.participants`, thread sender fields, and
  message From headers. Local-part fallbacks such as `ana` for `ana@example.com` are
  ignored; the best candidate prefers multi-word names, then length, then recency. Ranking
  prefers email/name prefixes, then name-word prefixes, then substrings, then usage count
  and recency. All connected account addresses are excluded. The menu is a fixed-position
  listbox; choosing an entry replaces the current comma/semicolon token with
  `Name <email>, ` and keeps focus in the field. Addresses already present in the field are
  filtered out. Cap the menu height to the space above `.composer-foot`; an overlong menu
  can cover the Send button and make it appear unresponsive.
- The composer toolbar has Undo/Redo, Bold, Italic, Underline, Bulleted list, Insert
  link, Emoji, and Insert image buttons backed by `document.execCommand` (except link,
  image, and emoji). Shortcuts are Ctrl/Cmd+Z undo, Ctrl/Cmd+Shift+Z or Ctrl+Y redo,
  Ctrl/Cmd+B, Ctrl/Cmd+I, Ctrl/Cmd+U, Ctrl/Cmd+Shift+8 for bulleted list, Ctrl/Cmd+K
  for link, Ctrl/Cmd+Shift+E for the emoji picker, and Ctrl/Cmd+Shift+I for an image.
  The editor keeps native typing history, and `mousedown` on format buttons is
  prevented so clicking them does not blur the selection. Toolbar titles include the
  shortcuts.
- The composer link modal has optional **Text** and required **URL** fields. A selected
  range prefills Text; leaving Text unchanged links the selection, changing it replaces
  the selection with a link using the entered text, and leaving it blank with no
  selection uses the URL as the link text. Links reject `javascript:` URLs and add
  `https://` when no scheme is present. The signature editor has an inline link row with
  the same Text and URL fields and behavior.
- Emoji data lives in `app/web/js/emoji-data.js`, generated from Unicode CLDR emoji
  annotations and shared shortcode/category data. It covers the full Unicode base emoji
  set with nine categories (the standalone skin-tone modifier category is excluded),
  names, shortcodes, search keywords/synonyms, and per-emoji skin-tone variant arrays;
  artwork comes from the system emoji font. `EMOJI_SYNONYM_OVERRIDES` in `app.js` adds
  curated synonyms on top of the generated keywords (for example `confetti` matches both
  the party popper and the confetti ball). `emojiScore` ranks exact shortcode/name
  matches and exact word matches in the name or shortcode above exact synonym-keyword
  matches, so primary matches stay ahead of synonym-only results. `state.prefs.emojiSkinTone`
  defaults to `default` and accepts `light`, `medium-light`, `medium`, `medium-dark`, and
  `dark`. The **Emoji skin tone** setting under **Settings → Appearance** renders each
  `EMOJI_SKIN_TONE_OPTIONS` entry as a circular `role="radio"` button showing the waving
  hand in that tone (`👋`, `👋🏻`, `👋🏼`, `👋🏽`, `👋🏾`, `👋🏿`); the selected button gets
  the accent outline like theme tiles via `.skin-tone-option.selected`, and
  `syncSkinToneSelection` updates `aria-checked` through the `emoji-skin-tone` action.
  No `<select>` dropdown is used. Both `.skin-tone-group` and the accent `.accent-swatches`
  row are right-aligned with `justify-content: flex-end` to match the other Settings
  controls. The custom accent colour wheel (`accent-custom-color`) hides the
  `.custom-color-ring::after` centre preview dot so it displays as a clean multicoloured
  picker; account and label custom colours keep their centre preview. `emojiCharForEntry`
  swaps in the selected variant wherever picker options, suggestion
  rows, and inserted/substituted emoji are rendered or inserted. The picker
  (`#emoji-picker`) opens above its toolbar button with category tabs, search, a
  scrollable grid, and Escape/outside-click dismissal. Category tabs hide while the
  search field has query text, and a clear button empties the search and restores the
  active category; choosing an emoji restores the saved editor range and inserts it with
  `execCommand("insertText")` (with a Range fallback) so undo works.
- Typing a colon at a word boundary opens `#emoji-suggestions` near the caret with up to
  eight relevance-ranked emojis (defaults on an empty query, synonym matches for text).
  Up/Down move the selection, Enter/Tab accepts, Escape closes, and clicking accepts;
  there is no popup when nothing matches. Typing a complete `:shortcode:` converts it
  automatically when the closing colon is entered. The popup is wired in both the
  composer and signature editor; close it on outside clicks, resize, composer re-render,
  and signature modal close. Do not add emoji data back to `app.js`; keep the generated
  dataset separate.
- The composer link modal and signature inline link row focus the **Text** field first so
  Tab reaches the URL or skips the optional text; selected text prefills Text.
- Leaving the composer flushes any pending draft: `flushComposerDraftBeforeLeaving` clears the
  draft debounce timer, captures a draft snapshot before the composer DOM can be cleared or
  replaced, chains after any in-flight draft save, saves the snapshot with
  `saveComposerDraft(composer, prebuiltDraft)`, and shows a **Draft saved to Gmail** toast
  when the snapshot is saved or already matches the last successfully saved
  `draftSignature`. Untouched initial content (`signature === composer.initialSignature`)
  and save errors do not toast, so an autosaved new-email draft still notifies when
  leaving for Settings or another destination. It is called from `closeComposer` (not
  discard paths), when opening Settings from an active composer, and from `openComposer`
  when replacing an existing composer. `saveComposerDraft` resolves to `true` on success
  and `false` on failure, stale sequence, or cancellation; send and draft deletion
  discard paths never show the toast.
- Custom context menus replace on right-click: when `state.menuOpen` is true, the
  contextmenu handler records whether the event target was inside `.menu-popover` or
  `#menu-root` before calling `closeMenu` (the backdrop element detaches when the root is
  cleared), returns after dismissing popover right-clicks, and otherwise resolves the
  underlying target with `document.elementFromPoint` so another right-click opens the
  item under the pointer or dismisses the menu on empty space. Left-click absorption stays
  on `.menu-backdrop` via `data-action="close-menu"`.
- Multi-email selection uses `state.threadSelection` (a Set of thread keys). Ctrl/Cmd+click
  toggles a row without calling `openThread`; when starting from an open thread,
  `selectedKey` is kept in the set so that first email's thread stays open, while starting
  with no open thread selects without opening anything. Plain clicks and `openThread` clear
  the set. `renderList` highlights selected rows while the set is non-empty, `clearSelection`
  clears it, and `loadThreads` prunes keys that are no longer present. Right-clicking a row
  inside a multi-selection opens `openThreadSelectionContextMenu` with a
  `.menu-title` header such as `5 emails selected`; its options use `context-selection-*`
  actions and `actOnThreads` sends `/api/thread/action` to each selected thread, updates
  local state, refreshes counts, and clears selection for moves or preserves it for
  read/unread. Right-clicking an unselected row clears the multi-selection first. The
  multi menu omits per-thread summaries and applies read/unread and spam/archive/delete
  state to the whole selection.
- Label modification uses `#label-picker-layer` (a fixed full-screen transparent
  `.label-picker-backdrop` plus `#label-picker` popover; `openLabelPicker`). The backdrop
  absorbs outside clicks and closes on click like `#menu-root`, right-clicks close and
  resolve the underlying element with `elementFromPoint`, and Escape/resize close it. It
  opens anchored to the thread toolbar tag button (`thread-label`, next to
  `star-thread`) or at the right-click `state.contextPoint`. Its title is **Modify labels**
  (or `Modify labels for N emails`), and items use `role="menuitemcheckbox"` with
  `aria-checked`/`data-applied` plus a check when every target has the label already.
  Choosing an unchecked label adds it; choosing a checked label removes it. The single
  and multi thread context menus include **Modify labels** via `context-label` and
  `context-selection-label`. `setLabelOnThreads(threads, label, remove)` sends
  `/api/thread/action` with `action:"label"`, the account-specific `label_id`, and
  `remove: true` when removing only the threads that need changing, then refreshes state
  and shows `Applied ...`/`Removed ...` for one email, or `Added labels for N emails` /
  `Removed labels for N emails` when multiple are involved. Server `_thread_action` validates the label
  belongs to the account, skips no-op Gmail calls, and otherwise calls
  `modify_thread(add=[label_id])` or `modify_thread(remove=[label_id])` and updates local
  labels.
- Drag-and-drop modifications: thread rows are `draggable="true"` and `dragstart` handles
  `.thread-row` before the sidebar's `.account-label-row` reorder drag, storing
  `state.threadDrag` keys (the whole multi-selection when dragging a selected row).
  `dragstart` sets `dataTransfer` (`effectAllowed = "copyMove"`, data) before visual work
  and catches visual errors. The native drag image is suppressed with
  `setDragImage` on a transparent 1×1 `.thread-drag-shield`, so it cannot float back on
  cancel; a custom fixed `.thread-drag-ghost` pill (`N emails`, or `1 email` for a single
  row) is appended to `body` and positioned with `transform` so the ring sits on the
  `(16, 16)` hotspot under the cursor. Cursor positions are tracked from
  `drag`/`dragenter`/`dragover`/`drop`/`dragend` with `threadPointUsable` rejecting zero/
  out-of-viewport coordinates and falling back to the source row center; the custom pill
  is removed synchronously on drop and cancel. `body.thread-dragging` sets
  `pointer-events: none` on `iframe.email-frame` while a thread drag is active, and
  iframe-targeted drag events are ignored, so dragging over the reader cannot report
  iframe-local coordinates and teleport the pill to the left edge.
  Dragging thread rows (a single card or a multiple selection) calls
  `startThreadDragVisual`, which defers cloning/blanking with `setTimeout(0)` so DOM
  changes do not cancel the drag; each dragged row is cloned as a `.thread-drag-card`, its
  original row becomes blank via
  `.drag-source-blank` (`visibility: hidden` keeps space and hides all content/highlights,
  including under `.thread-row.selected.drag-source-blank`). `runThreadCollectAnimation`
  drives the clones with a `requestAnimationFrame` loop reading the live
  `state.threadDrag.cursor`, so the collection target follows the pointer until each clone
  finishes shrinking away instead of aiming at the dragstart point. `renderList` adds
  `.selection-group-end` to the last row of each contiguous multi-selected
  group for a slight inset bottom shadow. Thread rows use `user-select: none` to prevent
  drag attempts turning into text selection. `state.threadBlankKeys` keeps original rows
  blank through any `renderList` refresh during drag/return. On `dragend` without a valid
  target (or on a label drop), `restoreThreadDrag` runs synchronously after removing the
  collection clones and custom pill: it re-blanks the current rows, creates each return
  clone at its original row rect with an initial transform putting its center at the
  usable cursor point (`scale(0.16)`, opacity `0.55`), and animates with WAAPI
  (`fill: both`, per-index delay) to `translate(0, 0) scale(1)`. Each clone is removed and
  only then is its original row revealed in the same task, so clone and original cards
  never visually overlap; final cleanup clears all blank keys/classes. `state.threadDropAnimating`
  blocks a new thread drag while a return or drop animation is running. Folder drops call
  `animateDropToFolder` before `actOnThreads`: layered `.thread-drop-card` mini cards
  (70×46px) start as a tight rounded bubble at the cursor, pop out into a larger messy
  stack with a distinct `dropStackLayout` angle/offset per card, then fly into the folder
  row while the blank source rows collapse height to zero and `display: none`, then
  actions run with `skipListRender` so moved rows do not flash back before the list
  reloads. `dragover`/`drop` accept sidebar labels and
  `.folder-row[data-folder]` rows mapped in `THREAD_DROP_FOLDER_ACTIONS`
  (`inbox`/`starred`/`archive`/`spam`/`trash` -> `inbox`/`star`/`archive`/`spam`/`trash`);
  only valid targets highlight with `.drag-label-target` or `.drag-folder-target`.
  `dragleave` is ignored for thread drags because dragleave `relatedTarget` is unreliable
  across child spans and caused highlight stutter; `dragover` manages clearing. Label drops
  toggle: if every dragged thread already has the account label, it is removed; otherwise
  it is applied to those missing it. Merged All accounts labels require every dragged
  account to have the label; account rows reject other accounts' mail. Folder drops call
  `actOnThreads` (including the star branch) and toast their result (`Moved N emails to
  Inbox`, `Starred`, `Archived`, etc.). `dragend` clears label-drag state and restores
  thread-drag state or clears it after drop animations; label reordering still uses
  `state.labelDrag`.
- Reply/forward with no loaded messages shows a toast instead of failing silently. If a
  same-thread refresh fails after a send, `openThread` restores the previous messages and
  expansion state so Reply remains usable. Send validation errors and API failures also
  raise a toast, not only the inline composer error.
- Send progress is `#send-status`, a fixed bottom-center popover, deliberately separate
  from the top-right generic toast. It persists with a spinner while `/api/send` is in
  flight and shows the browser upload percentage, then `Uploading to Gmail… Ns` while the
  server uploads. It then says `Message sent` (4.5 seconds) or shows the send error
  (8 seconds). The XHR timeout is five minutes; an in-flight draft save is aborted when
  sending starts so it cannot hold the send spinner open.
- The composer foot shows the approximate encoded message size to the left of Send,
  updated with a 350 ms debounce after typing, pasting, attachments, and image resizing.
  Above 34 MiB it reads `Too large · …`, disables Send, and suppresses draft saves so an
  oversized autosave cannot block sync or thread loads. Ctrl/Cmd+Enter still runs the same
  preflight and shows the error.
- Reply/Reply all targets are formatted with `formatRecipient`, which keeps the sender’s
  display name (`Jane Doe <jane@example.com>`). Do not format targets as bare emails;
  dropping the name makes recipients fall back to their local-part username. Single-word
  local-part fallbacks are omitted rather than written as names. After opening a composer,
  `enrichRecipientNames` checks any remaining bare addresses against the local contact
  history and fills a real name when one is known.
- The main Compose action calls `openComposer("new")` with `thread = null`, so it cannot
  inherit the viewed thread's account/draft context or open as a reply tray. `compose-only`
  is applied to every new composer, even when a thread is still selected behind it, so it
  fills the reader pane; closing it reveals the thread again.
- The GTK `run-file-chooser` handler opens a native chooser in the Downloads directory for
  sound upload. Only apply a MIME filter when the request has real MIME types other than
  `*/*`; an empty filter can hide every file.
- Composer Insert image does not use the WebKitGTK file input. It calls
  `POST /api/choose-inline-image`; `run_gui` installs `app.choose_inline_image`, which opens
  a single-file image chooser in Downloads (falling back to Pictures), returns one base64
  payload under 10 MB, and the composer inserts it as an inline attachment. The hidden file
  input remains only as the browser fallback when the native chooser is unavailable.
- Composer inline images can be resized from four corner handles or with the **Small** and
  **Original Size** actions below the image. The width and proportional height are written
  to the image's `width`/`height` attributes and to `width: Npx; height:auto;
  max-width:100%`, so the size survives Gmail drafts and sending. The selection border,
  handles, and actions live in `.editor-wrap`, outside `.composer-editor`, and are never
  serialised into the message. Handles use `--accent-ink` borders and a paper fill so they
  stay visible on dark themes. Typing, pressing a caret-moving key, pasting, or clicking
  elsewhere in the composer clears the selection and hides the border; modifier keys alone
  keep it. Dragging beyond the image's natural width clamps at the
  original size and shows a small `Already at original size` hint to the right of the
  corner handle. The hint is positioned once and does not follow the pointer. Right-clicking
  an inline image opens the custom menu with **Small**, **Original Size**, **Convert to
  attachment**, and **Delete image**. Converting removes the inline image and adds the same
  data as a normal composer attachment; deleting removes both the image and its inline
  attachment entry.
- Composer Attach does not use an HTML file input. It calls
  `POST /api/choose-attachments`; `run_gui` installs `app.choose_attachments`, which
  schedules `Gtk.FileChooserDialog` on the main loop, waits for the selection thread, and
  returns paths. The endpoint reads the files and returns base64 payloads; the composer
  adds them with the 20 MB total limit. This avoids WebKitGTK's unreliable generic file
  input path.
- Non-inline composer attachments render in `.composer-attachment-shelf` between the
  format bar and the Send footer, hidden while empty, with icon-only View and Delete
  actions. The shelf header is a toggle button; `composer.attachmentShelfCollapsed`
  controls the collapsed class and `aria-expanded`. Adding attachments re-expands it. The
  items use `repeat(auto-fill, minmax(min(240px, 100%), 1fr))` so wide composers get
  multiple columns, and the item list has a 126px internal scroll instead of growing the
  composer indefinitely. View posts the base64 payload to
  `/api/open-composer-attachment`; the server writes a private copy under
  `data_dir/attachments` and calls `app.open_attachment_file`, which launches it like a
  received attachment. Delete removes the original index from `composer.attachments` (do
  not use the filtered shelf index) and schedules a Gmail draft save.
- Sending with an empty subject or an empty body opens the in-app confirmation modal.
  If the body mentions an attachment and no non-inline files are attached, a second
  confirmation asks before sending.
- `accounts.name` is the outgoing From display name, editable as **Outgoing name** in the
  account editor. At OAuth connection, request `openid email profile` and take the name
  from the ID token (falling back to the OpenID userinfo endpoint); never use the custom
  badge username for sending. Existing accounts must reconnect to grant the profile
  scopes and refresh the name; Settings and the account context menu show Reconnect for
  every account, not only expired ones, so this does not require removing the account.
  Changing the name affects only new messages: sent messages keep their original From
  header, and Gmail's
  sendAs display name can override the raw From name. The ID token/userinfo `picture`
  claim is stored in `accounts.avatar_url`; existing accounts fetch it once per process
  from userinfo if their scope includes `profile`. Sidebar and Settings account avatars
  render it with a plain `<img>` (so GIF/APNG avatars animate), hiding initials once
  loaded and removing the image on error so the existing initials remain the fallback.
  Message-header sender avatars stay initials only. Courier has no settings scope to
  read or change sendAs, so the account editor note tells users to update Gmail's
  **Send mail as** name if the old name persists. `_outgoing_name` in `server.py` treats a
  stored name equal to the email local part as unset and falls back to the custom badge
  username before the local part.
- Right-clicking a `mailto:` link in a message frame opens Courier's menu with
  **Copy email address** instead of WebKit's page menu. `body.js` extracts the addresses
  from the href (minus the `?subject=` query) and passes the iframe-relative click point
  to the parent `openEmailAddressMenu`. Other context clicks inside frames are suppressed.
- `collectImageUrls` excludes images inside `a[href]`, and the image click handler skips
  them so the link keeps its normal behavior. Unlinked images get both a direct image
  listener and an absolute parent-DOM hotspot overlay over the iframe; the overlay makes
  clicks reliable in WebKitGTK where cross-document click listeners can be dropped. If the
  URL list is stale, the clicked image opens as a one-image lightbox.
- WebKit's `javascript_can_access_clipboard` setting is enabled for the local trusted
  page. Composer paste first reads clipboard files, then adopts data/blob images inserted
  by the default paste, and finally tries the Async Clipboard API. `prepareComposerImages`
  runs before send and converts any remaining data/blob URLs to inline attachments; blob
  images that cannot be read are removed rather than emailed as broken URLs.
- `collectImageUrls` uses only the current message's main content and signature, not its
  quoted previous emails, so the lightbox carousel stays scoped to one email. Quote-frame
  images do not get lightbox handlers. The lightbox image is `flex: none`, which allows
  zoom beyond the stage width and scroll/pan through the overflow.
- The reader overflow menu has **Copy debug content**. It copies JSON containing the raw
  HTML/text of every message, selected/resolved main theme, plain-text classification for
  the whole message and the main fragment, per-fragment signature/quote themes, forwarded
  message detection and headers, and signature/quote detection previews. Keep this
  diagnostic action when changing body rendering; it is how users report missed signatures
  and theme problems. Right-clicking a message header offers **Copy email debug content**,
  which uses the same payload shape with
  `scope: "message"` and only that message, so one email can be shared without the thread.
- Opening a thread keeps its toolbar, subject, account badge, and message count visible
  while a spinner occupies only the thread body area. The body stays `visibility: hidden`
  until every rendered message frame has loaded, measured, and settled its images; then
  the spinner is removed. Multi-message threads scroll once to the latest message unless
  a visible snippet anchors the reader to the top of the thread; single-message threads
  stay at the top of that message. Expansion state is reset on every open, and on a
  background refresh only when visible messages actually changed: only the newest message
  is expanded for every thread length (there is no fully-expanded short-thread exception).
  Carrying old expansion state across a refresh let previously expanded images shift the
  final scroll position. A metadata-only refresh caused by the open reply draft must leave
  the existing frames, expansion, and scroll untouched. The spinner has a three second
  fallback so a failed frame cannot leave the reader hidden.
- The loading-to-content handoff must replace only `.thread-content` with
  `preserveChrome: true`; rebuilding the toolbar or `.thread-head` there causes visible
  flicker. `updateThreadHead` and `updateThreadToolbarState` adjust the existing nodes in
  place. The reader also uses `scrollbar-gutter: stable`, because the scrollbar appearing
  when the hidden body is mounted otherwise changes the toolbar and subject width. Do not
  put the spinner back as a full-reader overlay.
- Polling compares the selected thread's message count and last date against the list
  summary; a newer thread is re-fetched quietly, its stale summary cache is invalidated,
  and the reader moves to the latest message only when it was already near the bottom.
  Clicking the already selected row also forces that check. A quiet refresh uses
  `read=0` while the window is hidden or unfocused, so a new message in the open thread
  stays unread long enough for the notification monitor; focusing the window marks the
  open thread read. The GTK window sends focus, show/hide, and iconified state to
  `window.courierSetWindowActive`, because WebKit's own `document.hidden`/focus state can
  lag behind a tray hide.
- Labels are alphabetically sorted in every account list; counts never reorder them.
- Archive means no `INBOX`, `SPAM`, `TRASH`, or `DRAFT` label. Sent-only threads stay out
  of Archive, but a thread with a sent reply (`SENT` and more than one message) appears once
  Inbox is removed. This keeps manually archived replies visible without duplicating the
  Sent folder.
- `fitWideEmail()` runs after each email frame load and after images load. It first fixes
  images that declare only a `height` and no inline width or height, so small logos and
  icons are not expanded to their intrinsic size. It then looks for a fixed design width in
  table, cell, or div width attributes/styles. If the design is wider than the frame, the
  body is laid out at the design width and scaled with `transform: scale(...)`; the scaled
  body rectangle is used for frame height. This preserves fixed-width layouts and prevents
  nested card columns from being clipped. Use `transform`, not CSS `zoom`: WebKitGTK does
  not apply `zoom` to layout. If the design fits, it falls back to clamping tables and fixed
  inline widths, including `min-width`, to the frame width. It never rewrites image widths
  otherwise; images keep `max-width:100% !important; height:auto !important`, so inline
  width/height pairs scale proportionally as the pane narrows and return to their designed
  size when it widens.
- Summary overflow only traps wheel scrolling when the summary body actually overflows;
  short summaries let the thread scroll normally.
- Inline images from a message open in a full-screen viewer. Multiple images from that
  message form a thumbnail carousel; zoom is 100–400% with buttons, +/-/0, arrow keys,
  and Escape to close. The viewer uses the sanitised, already-allowed image URLs. Scrolling
  over the image zooms toward the pointer: the image is translated and scrolled so the
  point under the cursor stays put until it reaches the canvas edge.
- Thread cards and account rows are the only things that intercept right-click. A generic
  right-click elsewhere suppresses WebKit's page menu.
- Expanded message headers collapse/expand on click except when clicking buttons,
  details, links, or selecting text.
- Per-message Reply all/Reply/Forward are small bordered buttons with icons, not bare text
  links, and sit at the left edge of the message content. There is no per-message
  Summarize button; the toolbar Summary and the bottom offer are the entry points.
- Full-screen email hides sidebar, topbar, and list; Escape exits. Reading mode hides
  the list behind a back control in the reader toolbar.
- Dark client themes do not recolour HTML or picture email content; that stays on white
  paper. A plain main message follows the selected email content theme, which may be dark,
  even when a folded signature or quoted reply contains designed HTML.
- The GTK window defaults to the right edge of the rightmost monitor so the user can keep
  other work on the left, then remembers its last position, size, and maximized state in
  the `window_geometry` setting. Configure events save the normal (unmaximized) rect with a
  short debounce, and close/hide/quit flush immediately; maximized state never overwrites
  the saved normal rect. On launch `parse_window_geometry`/`resolve_window_geometry`
  validate the saved rect and clamp it into the largest intersecting monitor workarea, or
  fall back to the right-edge placement if the old monitor is gone. Saved maximized windows
  maximize after mapping. `pending_restore` also re-applies the saved rect/maximized state
  whenever a hidden window is revealed again (close-to-tray or minimize-to-tray, same
  process), because window managers may remap a withdrawn window on the active/taskbar
  monitor; configure/state capture is paused until the restore is applied. This is not a
  window manager replacement; the user can still move it.
- Reading mode without a selected thread makes the list pane fill the workspace; the
  reader pane is hidden. Selecting a thread switches back to the full-width reader.
- Courier uses a deprecated-but-available `Gtk.StatusIcon` for the tray. Left click calls
  `show_window`, which reveals the window (`show_all`, then `deiconify`,
  `present_with_time` with the X11 server timestamp when available, `raise_`, `focus`, and
  a 90ms retry), refreshes state, triggers sync, and resets the unread baseline. The retry
  and timestamp keep hidden/minimized windows from reopening behind other windows or
  staying minimized. Right click builds a fresh menu with a disabled “N new emails since last
  opened” item, account items, and Quit. Account items call the page global
  `window.courierOpenAccount(id)`.
- `closeBehavior` (tray/quit), `minimizeBehavior` (default/tray), and `loginStartup`
  (off/minimized/foreground) live in `ui_prefs`. The GUI reads them fresh on each close or
  minimize event. Close/minimize to tray are disabled if the status icon could not be
  created, so the window cannot disappear without a tray entry.
- The optional **Native title bar** (`nativeTitleBar` in `ui_prefs`, Settings → Window)
  uses a hidden zero-height CSD titlebar (`set_titlebar`) plus overlay `Gtk.HeaderBar`
  controls positioned at the window edges from GTK's `gtk-decoration-layout` via
  `parse_decoration_layout`. The controls are the desktop's native GTK theme buttons;
  Courier adjusts the titlebutton side margins (`-1px`, matching the measured Windows
  95/Chicago95 titlebar spacing) and suppresses the theme's hover/active/checked/focus
  background and icon highlight rather than drawing its own icons. The overlay bars paint
  an opaque background matching the page beneath them (`--chrome`/topbar gradient for the
  right bar, `--sidebar`/sidebar gradient for the left bar, or the solid reader/settings
  background in other views) rather than using transparency over the WebKit child window,
  which otherwise leaves stale X11 pixels during resizes. JS measures the element under
  each bar and posts validated colors to `/api/window/colors`; the server also seeds
  defaults from the saved theme. Bars use outer GTK margins instead of horizontal CSS
  padding so no unpainted strip sits inside the bar window. `/api/state` and `/api/prefs`
  return `window_chrome` (`available`, `active`, `left`/`right` button lists, `left_inset`,
  `right_inset`); the page injects the same data attributes on `<html>` for first paint.
  Settings → Window has a **Copy debug** button before the Native title bar switch; it
  fetches `GET /api/window/debug` (OS/desktop/session, GTK theme and decoration layout,
  scale, compositing, visual depth, window/bar geometry, chrome and titlebar colours) and
  adds browser/page geometry before copying JSON to the clipboard for issue reports.
  CSS uses `--titlebar-left-inset`/`--titlebar-right-inset`: left controls push the
  sidebar header and move the Courier brand into `.topbar-brand` outside the sidebar
  (while Settings still keeps it in the sidebar), and right controls push the topbar
  actions inward. A collapsed rail with left controls widens to fit the controls and
  sidebar toggle. Header drag regions post `/api/window/drag` to GTK
  `begin_move_drag`; double-click uses `/api/window/action` to toggle maximize; CSD
  supplies the window resize frame. Server-only mode reports `window_chrome.available`
  false.
- The GUI writes/removes `~/.config/autostart/courier.desktop` when `loginStartup` changes,
  polling prefs every 2 seconds and again on quit. Demo mode and custom `COURIER_DATA_DIR`
  skip autostart changes. `--minimized` starts with only the tray visible; foreground
  startup uses no flag. `install.sh --uninstall` removes the autostart entry too.
- A Unix-domain single-instance socket lives under `$XDG_RUNTIME_DIR` (or `~/.cache`) with
  a hash of the data directory in its name. `main()` probes it before creating the store;
  `run_gui` also acquires it before starting the server/window, and `SingleInstance.start`
  probes an existing socket instead of unlinking it, so two simultaneous launches cannot
  steal each other's socket or open duplicate windows. A second launch sends `show` to the
  running instance and exits before creating a database, server, window, or tray icon;
  requests arriving during startup are held and shown once the window exists. The socket
  is removed on quit; stale sockets are cleaned on the next launch.
- `app/notifications.py` owns desktop notifications. It polls the thread list every two
  seconds, baselines at startup, skips sent/spam/trash threads, and uses libnotify. The
  default sound is the bundled `app/sounds/soft-knock.wav`; system sounds live under
  `/usr/share/sounds/freedesktop/stereo`, and playback uses `ffplay` first, then
  `paplay`, `pw-play`, and `aplay`. Playback runs in a background thread, checks each
  player's exit code, falls back to the next player, and logs a changed failure instead of
  failing silently. Custom sounds are uploaded to `data_dir/sounds` by
  `POST /api/notification-sound` and never leave the local machine.
- Missed mail found while the first startup sync is running is buffered instead of
  producing one notification per thread. When two or more threads are eligible, the
  monitor sends one `X+ new notifications` summary after the sync finishes; a single
  eligible thread keeps the normal sender/subject notification. The count uses eligible
  threads, and the `+` is a lower bound because filters and the 40-thread poll cap can hide
  additional mail. The startup window ends after the first sync, with a 90-second safety
  cap.
- Notification preferences are `notifyEnabled`, `notifyArchived`, `notifySound`,
  `notifySoundPath`, `notifyShowAccount`, `notifyBadgePosition`, `notifyUseAI`, and
  `notifyAIMinChars`. `notifyArchived` defaults to false; archived threads without
  `INBOX` stay quiet until it is enabled. `notifyUseAI` is ineffective unless the separate
  `aiEnabled` preference is on.
  `POST /api/notify/test` increments a setting counter; the GUI monitor notices it and
  sends a synthetic long notification using the current formatting and sound.
- Related notification rows use `.settings-cluster` so dependent controls share one
  container without internal borders. The AI length row is hidden unless `notifyUseAI`
  is on; the account-placement row is hidden unless `notifyShowAccount` is on. The whole
  notification AI cluster is hidden unless the main `aiEnabled` toggle is on.
- The notification uses the `suppress-sound` hint so the desktop daemon does not play its
  own sound over Courier's chosen sound. `notifyVolume` (0–100) is applied by `ffplay`
  first because PulseAudio/PipeWire stream restore can reset `paplay`/`pw-play` stream
  volume to 100%; those remain fallbacks. `aplay` has no volume fallback. The `system`
  sound option omits
  the suppress hint and plays nothing from Courier, intentionally leaving the daemon's
  configured sound in charge. Sound options remain `notifySound` and `notifySoundPath`.
- The notification monitor tracks the last seen date per thread; do not reintroduce a
  single global high-water mark. Draft saves and other filtered threads must not hide a
  notification for unrelated mail that syncs slightly later.
- The notification monitor skips archived threads (unless `notifyArchived`), draft-only
  threads, spam, trash, sent-only, and already-read threads. A reply-draft thread that
  still has `INBOX` can notify when a new incoming message arrives.
  Self-sent filtering uses `threads.last_from_email`, the actual From of the newest
  message, rather than `sender_email`: for a SENT thread the display sender is deliberately
  the recipient, which otherwise makes your own reply look like incoming mail. Schema v6
  adds `last_from_email` and migrates older databases in place.
- Real notifications attach a libnotify `default` action carrying `(account_id, thread_id)`
  and call `main.open_notification_thread`, which shows the window and runs
  `window.courierOpenThread(accountId, threadId)`. The notification object stays in
  `NotificationMonitor.active` until its `closed` signal; dropping it earlier loses the
  action callback. Test notifications have no thread id, so they get no action.
- AI notification summaries use `NOTIFICATION_PROMPT` in `ai.py` and
  `AIClient.notification_summary(timeout=8)`. The prompt asks for a one-line,
  sender-first action statement such as “John needs his password reset.” The monitor
  falls back to the normal preview on short messages, missing configuration, provider
  errors, or timeout. `_strip_thinking` removes paired and unclosed think/reasoning tags
  and their content before the notification line is taken; a lone trailing closing tag is
  removed while keeping the answer before it.

### Signature and quote detection

Located in `app/web/js/body.js`.

- Quote signals: Gmail/Yahoo/Proton/Zimbra/Outlook classes and ids (`gmail_quote`,
  `gmail_extra`, `moz-cite-prefix`, `divRplyFwdMsg`, `appendonsend`,
  `mail-editor-reference-message-container`), plus text markers (`On … wrote:`,
  `-----Original Message-----`, Outlook From/Sent/To blocks, long underscores).
- Forwarded chains are split by `parseForwardedChain` into individual messages. It handles
  Gmail `.gmail_quote` wrappers, Gmail `On … wrote:` attrs, Outlook From/Sent/To header
  blocks, and forwarded-message headers. Header detection requires an empty prefix so
  body text is not mistaken for a header. Plain forwarded messages use the selected content
  theme; designed ones use Fog. Each message keeps its own signature fold. Regular reply
  quotes remain a single fold. The forwarded list has no wrapper background or padding;
  only the gap between message containers. `stripForwardedQuoteBorders` removes the
  blockquote left border, left padding, left margin, and muted quote colour from forwarded
  message frames so Gmail/Outlook chain-depth bars do not stack. It runs at render time
  only; forwarded debug payloads keep the original HTML.
- The forwarded thread has an **Order** select: Latest first (default) or Latest last,
  stored as `forwardedOrder` in UI prefs and applied to future threads. The list is reversed
  in place so open folds survive. Clicking a message header collapses that message.
  Right-clicking it copies forwarded-message debug data with `scope: "forwarded-message"`,
  the parsed header, raw HTML/text, and `inspectEmailForDebug` output.
- A forward-only message may begin directly with the quoted block. Quote detection accepts
  an empty prefix only when the extracted quote is a forward; otherwise the body is restored.
  Signature detection allows an empty prefix after a forward so the forwarder's trailing
  signature still folds. Empty `appendonsend` markers are not quote boundaries. An outer
  signature after a forwarded quote stays out of the quote and is folded separately.
  Forward-only messages skip the empty main frame and show the forward fold before the
  signature fold.
- Signature signals: Gmail and other signature containers, RFC `--` separator,
  common closers on the first line of a block (Regards, Thanks, Sincerely, Best,
  cheers, sent-from-phone), then contact density, logos, addresses, social links.
- Folding splits the sanitised DOM into main, signature, and quote fragments with
  Range extraction. Each fragment gets its own measured iframe. A fold is skipped if
  it would leave no readable main content.
- `visibleText()` treats `<br>` and block ends as newlines, important for closers that
  arrive as `<p>Thanks,<br>Joel</p>`.
- When users supply real examples, add fixtures and tune closer/tail heuristics
  here. Keep the guard that requires content before a fold.
- `findInlineCloserBoundary` handles closers such as "Many thanks" inside one large
  Gmail `<div>`, where the closer is a text line after a `<br>` rather than its own block.
  It only folds when at least 55% of the visible text is before the closer.

### Tests

```sh
python3 -m unittest discover -s tests -v
```

CI runs the same tests and JavaScript syntax checks before building the package. The
Debian workflow runs only on `v*` tags and manual dispatch, not on ordinary commits or
pushes. It uses the standard Ubuntu 24.04 GitHub-hosted runner, which is free for public
repositories. Pushing a `v*` tag attaches the built `.deb` to a GitHub Release.

The 79 tests cover thread metadata extraction, plain-text fallback, inline/attachment
parsing, MIME construction, folder counting/archive/drafts semantics, thread label updates
and label application/removal actions,
account metadata, refresh intervals, user-label merging and label paging, Gmail label
colour mapping, label API payloads, local icon/colour preservation, manual label order
persistence and reset, folder paging, older-page fetching with Gmail page tokens,
notification default actions, archived-mail filtering, self-sent filtering, outgoing-name
and ID-token fallbacks, AI signature/quote cleaning, AI, Google-setup, forwarded-order,
and emoji skin-tone preference defaults, AI notification gating, contact name resolution,
custom view filtering/default clearing, GitHub snippet parsing/activity extraction and
non-GitHub exclusions, snippet preference defaults, window geometry
parsing/restoration/offscreen fallback, live single-instance socket preservation, release
asset version matching and checksum
selection, download digest verification, installer command construction, refresh error
classification, reauthorisation skipping, startup notification aggregation, account
signature storage, and a full sync plus lazy thread load using a fake Gmail client.
UI smoke tests cover custom account names/colours, the four badge and label positions,
wide/full reader widths, header clicks, entity decoding, summary scope and scroll
containment, labels/Show more, label creation/editing with local colour and icon, label
drag ordering and reset, custom view creation/filtering/default view, draft filtering/no
empty reply drafts, the draft trash confirmation, reply recipient name preservation/
contact enrichment, the composer attachment shelf and its View/Delete actions, the
attachment-mention prompt, composer formatting shortcuts, the link text field and default
focus, emoji picker categories/search/clear button and colon shortcode suggestions,
emoji skin-tone radio buttons, rendering, and insertion, confetti synonym ordering, the
draft saved toast on navigation including already autosaved and new-email drafts,
context menu right-click replacement and left-click absorption, Ctrl-click multi-email
selection, multi-selection context menu title and bulk actions, modifying labels (add and
remove) from the list context menu, thread toolbar, and drag-and-drop onto sidebar labels,
the multi-email drag bubble animation, dragging cards onto sidebar folders/starred,
Settings accent/skin-tone alignment, and the custom accent colour wheel, Settings
navigation, the six-step Google setup modal, client JSON import and replacement
confirmation, missing-scope warnings, AI acknowledgement and summary-action gating,
context menus, the summary popover, the mailto copy menu, and the image viewer.

Demo workflow:

```sh
COURIER_DATA_DIR="$PWD/.dev/demo-data" python3 tests/make_demo.py
COURIER_DATA_DIR="$PWD/.dev/demo-data" COURIER_DEMO=1 python3 -m app.main --serve
```

UI smoke tests used headless Chrome against the demo server plus the native GTK window.
Verified in Chrome: account-nested labels and Show more, zero-thread label visibility,
account-label boot-out, read/unread/spam context menu entries, unread-list pinning while
reading, local scroll paging, Settings navigation and full-width header, accent selection
ring, Settings focus scroll containment, thread/account context menus, single-message and
thread/unread summaries with
"You" in the prompt, summary cache restore/discard and trailing-boilerplate cleanup,
short-summary scroll pass-through, draggable summary popovers with click-away, account
collapse on switch, hidden single-account badges, resizable panes, composer formatting
shortcuts, link text modal insertion, emoji picker categories/search and insertion,
colon shortcode suggestions and automatic conversion, email content themes,
wide-table fitting, theme persistence across reload, forwarded-message containers with
per-message headers, themes, signature folds, order switching, header collapse, nested
forward-only chains, forwarded quote-border stripping, forwarded-message debug copy, and
the lightbox carousel/zoom. Verified natively: both
accounts merged, sidebar, thread opening, 6-message summary offer, context menu replacing
WebKit's page menu, single-message summary streaming, inline images, signature folding,
and no console errors except Chrome's password-field advisory. Native image clicks used
synthetic X events and were not a reliable input test; the image path is covered in
Chrome.

## Conventions

- Keep copy concrete. No greetings, exclamation marks, emoji, sparkle icons,
  "seamless", "supercharge", eyebrow labels, or explanatory filler.
- Interactive icon-only buttons need `aria-label` and `title`.
- Use sentence case. Uppercase only for short keyboard hints, if needed.
- New persisted interface preferences go in `state.prefs`, POST to `/api/prefs`, and are
  added to `UI_PREF_DEFAULTS`/`_clean_ui_prefs` in `server.py`. Do not use localStorage
  for preferences; it is scoped to the random port and resets each launch. Server secrets
  never go to the browser. Composer drafts are Gmail drafts; old localStorage drafts are
  read once for migration and cleared after the Gmail save, never written again.
- Run `node --input-type=module --check < app/web/js/app.js` and the Python tests
  after edits.
- Keep this file current.
