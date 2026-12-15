# AutomaticBookSelector

A private, local audiobook companion that recommends unread books already available in your Audiobookshelf (ABS) library and sends your choices to an ABS playlist for Bookramp.

## Start on Windows

Requires Docker Desktop running with Linux containers.

1. Copy `.env.example` to `.env` if you have not configured credentials yet. Set `ABS_URL` to the server's final address (including any reverse-proxy path) and `ABS_TOKEN` to a dedicated API key for **your listening account**. For an ABS server on the same computer, `localhost` is automatically routed through `host.docker.internal` inside Docker; the `.env` file stays unchanged.
2. Place your original Goodreads CSV export in the project folder.
3. Run `./start.ps1` from PowerShell. It copies the newest root CSV to the read-only imports folder and starts Docker.
4. Open **http://localhost:5077**. Initial ABS sync can take a few minutes for a large catalogue.
5. Edit **Your taste**, select books in **Discover**, choose an existing playlist or create/use **AutomaticBookSelector**, then click **Add selected to ABS**. Configure Bookramp to consume that same playlist.

Manual Docker startup:

```powershell
New-Item -ItemType Directory -Force imports
Copy-Item .\goodreads_library_export.csv .\imports\
docker compose up -d --build
```

Use `docker compose down` to stop; persistent data remains. `docker compose down -v` destroys the database volume, so only use it when intentionally starting over.

## What this version does

For a user-approved one-time Goodreads queue cleanup, the authenticated
`POST /api/goodreads/confirm-current-imported` records an **explicit user assertion**
that every currently active review episode is already imported. It requires
`confirm_all_imported: true` and an exact unique `items` list of
`{book_id, completion_snapshot}` from the current non-skipped review queue.
Also pass `queue_snapshot` from review's `confirmation_queue_snapshot` to bind
the exact latest export batches/states; a new batch invalidates the preview.
Stale/incomplete/extra episodes or ineligible latest export states reject the whole
request. Skipped entries are untouched. Durable confirmations hide only those exact
source/completion snapshots; a changed episode returns to review. This neither
verifies Goodreads nor uploads anything. See [GOODREADS-EXPORT.md](GOODREADS-EXPORT.md).

- Imports the newest CSV once at startup if no Goodreads seed exists. A file hash prevents duplicate imports. An explicit import in the web UI can refresh seed entries later without changing ABS progress or local feedback.
- Saves all Goodreads shelves, ratings, review text, read counts and read dates. `to-read` and other unread shelves are not treated as completed.
- Reads all accessible book libraries (or just `ABS_LIBRARY_IDS`) with pagination. Requires audio files and excludes missing or invalid items. Keeps exact ABS item IDs for playlist additions.
- Reads the authenticated user's completion/progress every 15 minutes by default, independent of whether the browser is open. Refresh interval can be set with `SYNC_INTERVAL_SECONDS` (minimum 60 seconds).
- Excludes Goodreads-read works, ABS-finished works, in-progress items, rated/DNF works and explicitly hidden items from discovery. Matches by ISBN or normalized title **and** author; does not fuzzy-match titles alone. Shows one audiobook edition per work.
- Learns from explicit local ratings, theme feedback, highly rated Goodreads authors, matched rated-book descriptions, and your editable profile. Completion never creates a positive rating. The local engine stores Goodreads reviews without treating all their words as positive preferences; optional AI interprets selected reviews in context.
- Keeps saved feedback in **After the last page → Your reviews**, with title/author search and **Edit feedback** to change ratings, notes, taste scope, or the did-not-finish flag. Editing mood-specific feedback preserves the kick it was originally saved with.
- Offers post-completion questions, including a marker for books previously selected in the app. Skipped questions remain dismissed.
- Adds a temporary **Current kick**, with one-, three-, or six-week expiry or manual clearing. Its keyword boost stays separate from lasting taste. Feedback can apply generally, only to the active kick, or simply remain a note.
- Supports optional SMTP completion emails or weekly roundups, quiet hours, duplicate suppression, and signed-in links directly to a book's feedback form. Email starts off. See [EMAIL.md](EMAIL.md) for Brevo setup and delivery behavior.
- Adds selections through ABS's playlist batch endpoint, checks the library and playlist owner, and skips books already present. It does not replace existing playlist contents or write back listening progress.

The local recommendation engine uses weighted keyword similarity, theme weights and author affinity. Optional OpenAI recommendations interpret your reviews and current mood, then choose from an expanded shortlist of unread ABS books. Press **Refresh recommendations** to generate a saved set; reopening the page never makes a paid call. This app enforces a maximum $5 USD monthly AI allowance and keeps local picks available. See [AI.md](AI.md) for configuration, data sharing, caching and spending details.

Cover images come from ABS through the authenticated app. The browser never sees the ABS token, and covers are not sent to OpenAI. Missing covers show a placeholder.

## Goodreads exports and listening stats

**Already-imported older books:** after the episode-provenance upgrade, a legacy item already marked imported stays out of review when its original stored six-column CSV maps unambiguously to its export items in exact order and its Date Read exactly equals the current genuine ABS/BookRamp completion date. This is read-only episode proof, not marking more books imported: no item states, saved matches, CSVs or provenance rows are rewritten. Each legacy batch is parsed once per review. Different/newer, missing or invalid dates and malformed/ambiguous CSVs remain behind explicit per-book reread/date review; a saved match date or import timestamp is never proof. Existing episode provenance and unconfirmed-card confirmation safeguards are retained. Offline validation (2026-12-11): 256 unit tests and 68 focused Goodreads tests passed; all three Node suites and five JS syntax checks passed. No live services or production data were accessed.

**Confirm one imported book directly:** an eligible **exported-unconfirmed** card has **Confirm imported**. Check that exact completion in Goodreads first: this records your assertion, not app-verified import success. It uses the card's exact latest export batch and episode; stale requests are rejected, never redirected to a newer batch. Success removes the card and updates queue counts and history locally without rebuilding other cards or discarding drafts/selections. Only if focus was inside the removed card, it moves to the confirmation status with scrolling prevented, never to another Confirm imported button. Export history remains the audit/fallback, including legacy exports without episode provenance. No bulk-confirm mode or automatic upload is added.

**How to clear your queue:** import the CSV in Goodreads, expand **Export history**, paste rejection output, explicitly check that the remainder imported, then **Finish this batch: clear imports, keep failures**. Resolve ambiguity with **Choose failed books manually**, read the exact import/failure/skip counts, then **Confirm: apply this plan and clear imported books**. Verified still-exported books leave the queue; failures return to review. The checkbox asserts your verification, not per-row Goodreads evidence. With no failures, verify the titles and choose **I already imported these in Goodreads — clear them from the queue**, then confirm the count. Empty output never clears anything by itself; unknown/ambiguous prose cannot confirm the remainder. **Confirm imported** and **Return to review** remain per-title history actions. **Skip this book** hides unwanted books from working cards, retaining them under collapsed **Skipped (n)** with per-title **Restore to queue**. Skipped books still inform recommendations through private feedback, but never export to Goodreads while skipped and remain excluded from catalog matching/re-check/auto-resolve and clearing counts (reported separately). Skip/restore is a reversible flag, retaining saved details, completion dates, identifiers and all export history; unsaved edits are not saved. Suggestions come from free catalogs or the ABS-supplied ASIN, not Goodreads. Exporting/page load never clears the queue. Both Google search links retain first-author/audiobook queries; saved/exported authors and the ISBN-edition link are unchanged.

Google Books lookup is anonymous by default. Optional `GOOGLE_BOOKS_API_KEY` in the ignored `.env`/server environment supplies Google's quota credential server-side only; it is never sent to Open Library, the browser, logs or export evidence. Provider-blocked lookups stay blocked from export and have an explicit bounded quota/transport retry action; see the export guide for cooldown and durable-attempt behavior.

**Goodreads export** is manual-but-assisted: each non-skipped completed, not-confirmed-imported episode shows its cover through the authenticated ABS proxy, title/author, Google search button, ASIN-or-ISBN field, optional public stars, **Save** and **Skip this book**. Expand **More details** to edit title, authors, completion date and Goodreads link, or use optional catalog matching. Save confirms your details for export, never import success; it selects the book for **Export selected CSV**. All unconfirmed previous exports remain in the queue, including duplicate completed editions, except skipped titles which are hidden and recoverable via **Restore to queue**. Restore re-enables export eligibility for previously confirmed valid unchanged details; unreviewed/stale books still need Save. Known Goodreads reads are blocked from ordinary export: a trustworthy strictly later ABS/BookRamp completion becomes a reread candidate needing review/Save; otherwise **This is a reread** plus a valid actual completion date must be explicitly saved per book. Confirmation is bound to the source/completion snapshot and resets when it changes. Imported episodes stay excluded, but genuinely newer completions on the same ABS ID can return. Additive provenance tables preserve old exports; legacy imports without safe date proof require explicit reread review. Goodreads may update rather than append repeat-read CSV rows, so a manual one-book acceptance test remains required. States distinguish never attempted, exported-unconfirmed, import-failed and returned-to-review; confirmed imported titles remain visible in history. **Export history** defaults collapsed: expand it for the batch selector, download, individual-title actions and finish-import controls. Native disclosures support keyboard and accessibility APIs; collapse/reopen retains selection, form drafts and title-list state. **Confirm imported** is an explicit latest-batch action; pasted errors use the conservative preview/save flow with success protection and explicit ambiguity selection. Recommendation ranking continues to read private `feedback` ratings/DNF, never `gr_matches.ignored`.

ISBN-10/13 checksums and ten-uppercase-alphanumeric ASIN syntax are validated; ASINs are never labeled ISBNs except for the unchanged six-column CSV header, where either chosen identifier belongs. Every row needs a genuine **Date Read**. Public stars enter the CSV only, never private feedback, taste or recommendations. No lookup occurs on page load. Optional bounded Google Books/Open Library matching fills suggestions for you to confirm with Save; manual identifiers always win, including edits made during lookup. Provider endpoints, server-side key handling, transport, rate limits and caches are unchanged; no private feedback, ratings or dates enter provider queries. Nothing uploads automatically. See [GOODREADS-EXPORT.md](GOODREADS-EXPORT.md) for safety details and local validation.

**Listening stats** combines ABS completion with measured BookRamp sessions, reporting source/actual hours, weighted speed, time saved, and a downloadable monthly PNG card. Missing telemetry remains unavailable. Create/revoke write-only BookRamp tokens here; no token is put in Git or URLs. The optional native receiver uses `/api/v1/bookramp/status` and `/api/v1/bookramp/sessions`. See [BOOKRAMP-INTEGRATION.md](BOOKRAMP-INTEGRATION.md) for the sender contract, duplicate handling, offline behavior and the existing Cloudflare gateway requirement. This build does not modify BookRamp or weaken private phone access.

## Local development

Python 3.14. The Cloudflare JWT verifier uses PyJWT and its cryptography dependency:

```powershell
python -m pip install -r requirements.txt
python -m unittest discover -s tests -v
python server.py
```

Native Python uses `./data/selector.sqlite3` by default and reads a root CSV. Docker uses a named volume and `/imports`; these are separate databases. Keep one running on port 5077 at a time. To import and sync without serving, use `python server.py --bootstrap-only`.

## Credentials, privacy and backup

`.env`, CSVs, databases, imports and runtime files are Git-ignored. The Docker build context uses an explicit allowlist of source files and never includes `.env` or reading data. ABS credentials are read only on the server and sent to ABS as an Authorization header, never a URL query parameter. The optional Google Books credential uses Google's server-to-server `key` query parameter at its fixed endpoint; provider URLs are never returned or logged. Upstream bodies and tokens are not logged or returned to the browser. HTTP redirects are rejected to avoid forwarding a token to another host; fix `ABS_URL` to the final address instead. TLS certificate verification stays enabled.

Compose publishes only to `127.0.0.1:5077`. Host validation, same-origin checks and a custom request header protect local write actions. Local access is a single-user interface. Use a separate data directory/volume for each ABS account; the app refuses to sync a different user into an existing database.

Optional private phone access is described in [TUNNEL.md](TUNNEL.md). A public hostname requires Cloudflare Access authentication and signed-token verification at both the tunnel and app. Bookmark `/#finished` to open completion feedback directly.

Back up the Docker volume after stopping the service:

```powershell
docker compose stop selector
New-Item -ItemType Directory -Force backups
$selectorContainer = docker compose ps -a -q selector
docker cp "${selectorContainer}:/data/selector.sqlite3" .\backups\selector.sqlite3
docker compose start selector
```

ABS sync commits only after all library/progress reads succeed. A failed request retains the last local snapshot and shows an error in the app. Playlists are changed only by the selection action. If a write is interrupted, refresh and retry; remote playlist contents are checked before adding again.

## ABS integration reference

Verified against the [ABS API-key documentation](https://www.audiobookshelf.org/docs/documentation/server-management/api-keys/) and current [ABS source](https://github.com/advplyr/audiobookshelf/tree/master/server/controllers). The older [API reference](https://api.audiobookshelf.org/) is marked unmaintained. Endpoints used: `GET /api/me`, `GET /api/libraries`, paginated library `items`, library `playlists`, individual playlists, `POST /api/playlists`, and `POST /api/playlists/:id/batch/add` with `{items: [{libraryItemId}]}`. `GET /api/me/progress` is a fallback for servers that omit progress from `/api/me`.

Bookramp's automatic playlist ingestion belongs to Bookramp; this app writes a normal ABS playlist and does not require changes to the Android app.
