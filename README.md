# Juilcal calendar ingestion

This Python tool collects public events from the [Juilliard performance calendar](https://www.juilliard.edu/stage-beyond/performance/calendar), validates a complete date window, and writes reviewable JSON. It defaults to **today in New York through December 31 of the following year**. When supplied, `--start-date` determines the year used for the default end date. The database changes only when you supply `--publish`.

The updated client reads the separate `public."EventsV2"` table. Legacy `Events` data, timestamps, and bookmarks are not migrated by this tool.

## Install and verify

Python 3.13 is the tested runtime. Use a fresh environment; the old `.venv` may contain obsolete dependencies.

```sh
python3.13 -m venv .venv-2026
.venv-2026/bin/python -m pip install --require-hashes -r requirements.txt
.venv-2026/bin/python -m unittest discover -s tests -v
```

`requirements.in` lists direct dependencies. `requirements.txt` locks direct and transitive dependencies with hashes. The scraper uses ordinary Requests HTTP; it does not use Cloudscraper or a Cloudflare bypass. Supabase publishing uses a single narrowly scoped REST RPC, so the old Supabase Python SDK is no longer needed.

## Recurring refresh

Run from this directory. `refresh.py` uses the private environment to compare the complete result with production, including during a dry run. It never sends those credentials to Juilliard. Start with the following commands to inspect the daily plan and run a full refresh.

```sh
.venv-2026/bin/python refresh.py --mode daily
.venv-2026/bin/python refresh.py --mode weekly --publish
.venv-2026/bin/python refresh.py --mode check
```

The daily window is today plus the next 59 New York calendar days. The weekly window runs through December 31 of the following year. The first refresh of a new Monday–Sunday week covers both windows. A missed weekly run catches up after login or wake. A private macOS LaunchAgent checks at 15 minutes past the hour, starting at 8 AM New York time, and on login. It skips a completed day and waits at least three hours between failed attempts. The desktop must be running with the user logged in. Keep the project directory, private `.env` and virtual environment available at their installed paths.

```sh
.venv-2026/bin/python schedule_macos.py install
.venv-2026/bin/python schedule_macos.py status
.venv-2026/bin/python schedule_macos.py uninstall
```

Only run the last command to disable the two agents. Both run as the current user. The schedule contains no credentials. Failures use macOS Notification Center. The independent monitor runs at 6:45 PM Mac local time and alerts when a daily success is older than 36 hours or a weekly success is older than eight days. Check notification settings if alerts are muted. No remote service monitors the Mac while it is off.

Each attempt produces an ignored JSON report under `output/refresh/`. Check `state.json` for verified successes and the latest attempt. The most recent baseline before a changed publish is saved as `before-last-change.json`. Launch errors and standard output go to `~/Library/Logs/Juilcal/`. A lock prevents overlapping runs. Dry runs never advance success times. For a saved dry run or a reviewed rerun, pass `--pages-manifest` to an explicit daily or weekly command with matching dates. The capture needs a UTC timestamp less than two hours old. Scheduled imports always fetch live pages.

The runner checks the form dates, neutral filters, row sequence, page sizes, chronology, next links and unique occurrences. It compares the source against all database pages. It stops on an ambiguous reschedule, a partial read, an unverified empty source, or excessive removals. It publishes one transaction and checks a fresh database read against the approved window. If the transaction response or readback fails, inspect production before a manual retry.

### Upgrade the importer

Apply `migrations/002_refresh.sql` once after migration 001 using the project owner's SQL editor. This transaction preserves existing rows and permissions, updates the private reconciliation function, and adds public read-only `CalendarRefresh` metadata. It distinguishes confirmed replacements from disappeared occurrences for the 10% guard, writes changed events only, and records successful checks even when the source is unchanged. Short or historical imports cannot advance the upcoming freshness record.

Until migration 002 is installed the runner automatically uses the original function. It skips unchanged batches entirely and keeps the original physical-ID removal limit. Any changed batch still rewrites its entire date window with that function. Never split a rejected batch to get around the limit. Inspect the affected listings against the official source first.

### Permanent performance links and calendar revisions

[003_occurrences.sql](migrations/003_occurrences.sql) adds a read-only registry for permanent links, saved-event aliases and calendar feeds. It preserves the existing refresh command, RPC signature, result counts and hash-based `EventsV2` rows. It moves the original 002 writer into `juilcal_internal` and calls it within a single transaction from the public service-only RPC. The original writer holds the same advisory lock through the registry changes. Any failure rolls back the entire batch, including the refresh timestamp.

| Public read | Meaning |
|---|---|
| `EventOccurrences` | One row per occurrence with the last confirmed event fields, `publicId` UUID, immutable `initialId` hash, current hash `id`, `sourceNumber`, `previousStartDate`, `status`, zero-based `revision` and material `updatedAt`. |
| `EventAliases` | Lookup from any observed hash `id` since backfill to its permanent `publicId`. Earlier aliases cannot be inferred. |

Match by source number and exact UTC instant first. A retime requires one prior occurrence and one current occurrence globally, with both inside the validated window. Repeated shows get distinct identities. A slug edit changes the hash and preserves both aliases. The statuses are `scheduled`, `rescheduled`, `canceled` and `unconfirmed`. A disappearance leaves a recoverable unconfirmed record. Only a source cancellation marks it canceled. Exclude uncertain listings from active recommendations. A replay with no changes keeps all revisions, aliases and content timestamps.

The owner-only `juilcal_internal.occurrence_changes` records before and after values for each revision. It does not send notifications. A future delivery worker must verify the committed batch and suppress unconfirmed disappearances, backfills and duplicate revisions. Check `juilcal_internal.occurrence_review` for new listings whose source number also appears outside the refreshed window. Confirm a series or cross-window move with Juilliard before resolving it. The importer keeps separate identities for those shows pending review.

#### Owner rollout

1. Confirm 001 and 002 are installed and the SQL session owns the existing writer. Take a restorable database backup. Run the isolated checks below first. Record `EventsV2` row count and `CalendarRefresh` before applying. Choose a quiet interval between imports. No scraper credential or release build can perform this migration.
2. Apply 003 once via the project owner's SQL console. Keep `juilcal_internal` outside exposed API schemas. A duplicate source number and start, unexpected role grants, or existing installation stops the migration. Investigate before retrying. Do not rerun 001 or 002.
3. Run the validation query below before the next import. Expect equal row counts and zero mismatches. Check that `CalendarRefresh` remains unchanged. Verify the two read-only tables are visible through the public API after its schema cache refresh. Verify that the existing 002 reader still works. After the next scheduled run, inspect the normal local report and the private review list.

```sql
SELECT (SELECT count(*) FROM public."EventsV2") AS events,
       (SELECT count(*) FROM public."EventOccurrences") AS occurrences,
       (SELECT count(*) FROM public."EventAliases") AS aliases,
       count(*) FILTER (WHERE o."publicId" IS NULL OR a."publicId" IS DISTINCT FROM o."publicId"
                         OR e.id <> o."initialId" OR o.revision <> 0 OR e."updatedAt" <> o."updatedAt") AS mismatches
FROM public."EventsV2" e
LEFT JOIN public."EventOccurrences" o USING (id)
LEFT JOIN public."EventAliases" a USING (id);
```

**Recovery.** Before commit, roll back the migration as a unit. The isolated 003 test rehearses this path. After commit, a client rollback can keep the additive registry and continue reading `EventsV2`. If publishing fails, stop the affected writer and inspect committed rows, revision history and refresh state before retrying. Rehearse any repair against a restored copy. Avoid dropping aliases, replaying the earlier migrations or calling the private writer directly, which would desynchronize published identifiers.

## Review a scrape

```sh
.venv-2026/bin/python scrape.py
.venv-2026/bin/python scrape.py --start-date 2026-12-21 --end-date 2027-12-31 --save-pages saved/dec21 --output output/review.json
```

Each output includes the date window, page count, UTC collection and validation times, validated event count, time convention, and schema version. A saved manifest preserves the original `fetchedAt` on replay. Older captures without that timestamp report `null`. Credentials are optional for a dry run. Validation checks required fields, visible dates and times, source URLs, pagination, page limits, and duplicate records. Missing venues use an empty string. Promotional rows are excluded.

Live requests pause 15 seconds between pages. HTTP 429 responses trigger a cooldown of at least one minute with bounded retries. Access denials (401/403) stop immediately. When automated access is denied, use an approved export or save accessible pages through the browser.

Use `--save-pages` with a new directory to keep the source HTML. The importer writes `manifest.json` only after validation succeeds. Review the date bounds, titles, times, counts, and differences against production, then reuse the exact dates and manifest when publishing. This avoids fetching the calendar twice. The default JSON path is `output/events-START-END.json` with both dates in ISO format.

## Time and event identity

The live public HTML inspected on **September 16, 2026** labels New York wall-clock times with a misleading `Z` suffix. For example, the Rush Hour performance at Juilliard Station displays `5:30PM` under the September 16 date heading, but its attribute is `2026-09-16T17:30:00Z`. Its correct UTC instant is **2026-09-16T21:30:00Z**.

Default `--time-mode juilliard` compares each machine datetime with both the visible time and the group's `data-date`. A genuinely offset-correct ISO datetime is accepted directly. A zero-offset datetime using the confirmed mislabeled convention is interpreted in `America/New_York`, then stored as true UTC. Unrecognized conventions, mismatches, and ambiguous/nonexistent daylight-saving wall times stop the run. `--time-mode offset` and `--time-mode new-york-wall` are explicit diagnostic alternatives and still require visible date/time agreement.

The stable source key is Juilliard's numeric event number. For repeated shows, match the number and normalized instant. A changed date is paired automatically only when the number identifies a unique previous and current performance. An explicit cancellation remains listed with its source title. The physical row ID remains a hash of the full URL and UTC instant for compatibility. A renamed URL or new performance time changes this hash. The client follows verified matches when refreshing bookmarks.

## Saved HTML pages

`--pages-manifest` runs without fetching the website. Save **every page for the same filtered date window** and create a JSON manifest beside those files. For publication covering current or future dates, include the actual collection time as an ISO timestamp with offset in a top-level `fetchedAt` field. Unstamped historical files remain useful for offline validation.

```json
{
  "pages": {
    "https://www.juilliard.edu/stage-beyond/performance/calendar?start_date_from=01/01/26&start_date_thru=12/31/26": "page-0.html",
    "https://www.juilliard.edu/stage-beyond/performance/calendar?page=1&start_date_from=01/01/26&start_date_thru=12/31/26": "page-1.html"
  }
}
```

```sh
.venv-2026/bin/python scrape.py --start-date 2026-01-01 --end-date 2026-12-31 --pages-manifest saved/manifest.json --output output/review.json
```

The scraper follows pagination links through this mapping, retaining the requested date filters. Explicit dates using `MM/DD/YY` and `MM/DD/YYYY` are normalized, so equivalent browser-saved URLs match. An unfiltered default calendar page (whose date input is `now`) is not an export of the January–December 2026 window. Missing pages, repeated pages/URLs, conflicting records, and files outside the manifest directory are rejected. A single saved page that links to more results cannot be published as a complete calendar. The small files in `tests/fixtures` contain public event fragments for automated tests, **not a complete source export**.

For a browser that appends events using **Load More**, select the exact date window with every division/tag/venue filter set to All, load until no pagination control remains, and save the final cumulative DOM as `saved/2026-2027/calendar.html`. Use a manifest in the same ignored folder:

```json
{
  "captureMode": "browser-complete",
  "startDate": "2026-01-01",
  "endDate": "2027-08-31",
  "finalSourceUrl": "COPY_THE_ACTUAL_FINAL_BROWSER_URL_HERE",
  "pages": {
    "https://www.juilliard.edu/stage-beyond/performance/calendar?start_date_from=01/01/2026&start_date_thru=08/31/2027&division=All&tags=All": "calendar.html"
  }
}
```

```sh
.venv-2026/bin/python scrape.py --start-date 2026-01-01 --end-date 2027-08-31 --pages-manifest saved/2026-2027/manifest.json --output output/season-2026-27.json
```

Replace `finalSourceUrl` with the actual address after the last Load More, including its `page=N` parameter. The `pages` mapping keeps the logical base-window URL. The source currently serves 20 real events per page; a terminal page `N` requires more than `N × 20` and at most `(N + 1) × 20` saved event rows. This catches saving only the last page instead of the cumulative DOM. Source pagination changes require review rather than lowering this completeness check.

This mode checks the saved source date inputs and selected filters, rejects every remaining Load More/next control and duplicate occurrence, and reads all event-group roots. Source record numbers must be consecutive, either globally or in complete 20-row page blocks; a missing earlier fragment cannot be hidden by a partial final page. Unexpected record classes stop the import instead of being skipped. Neutral `All` UI filters are normalized out of URLs; actual filters remain distinct and are rejected for a complete-window snapshot. The capture mode is a validation request, not a claim of completion. Its output reports `N + 1` source pages and enforces `--max-pages` against that count. Save the DOM after loading finishes, not the original first-page source.

## Database setup and publishing

1. Review `migrations/001_events_v2.sql` and apply it once through an authenticated database-owner SQL session. It creates `EventsV2` and `reconcile_events_v2`; it does not modify legacy `Events` or expose a generic SQL endpoint.
2. Configure the browser client with a **publishable/anonymous key only** and the `EventsV2` table. The new table grants `anon` and `authenticated` only SELECT, enforced with row-level security. No browser role may invoke the reconciliation function.
3. Copy `.env.example` to `.env` in **this scraper directory**. Set `SUPABASE_URL` and the preferred private `SUPABASE_SECRET_KEY` (`sb_secret_...`). The scraper sends this opaque key only in the `apikey` header. A legacy `SUPABASE_SERVICE_ROLE_KEY` JWT is supported as a temporary fallback and is sent in both `apikey` and `Authorization: Bearer`. Public keys, user tokens, and malformed credentials are rejected before a request. Never copy either privileged credential into a browser environment variable or build. Environment files and generated output are ignored by Git. See [Supabase's key migration guide](https://supabase.com/docs/guides/getting-started/migrating-to-new-api-keys).
4. Review a successful dry run, then explicitly publish:

```sh
.venv-2026/bin/python scrape.py --start-date 2026-12-21 --end-date 2027-12-31 --pages-manifest saved/dec21/manifest.json --publish
```

Publishing revalidates every saved HTML page before calling the RPC. Without a manifest the importer fetches the source again. The RPC checks nonempty batches, fields, date bounds, source URLs, stable IDs, weekdays, duplicate occurrences, and completion metadata. It serializes writers and applies all updates/removals in one transaction, restricted to the requested New York calendar dates. Other windows and legacy `Events` remain unchanged.

A batch removing **more than 10%** of an existing window is rejected. Inspect source completeness, cancellations and reschedules before an owner makes an exceptional database change. This also blocks removing the only event in a tiny existing window. An empty source cannot erase the calendar. A connection failure during publishing can have an unknown outcome. Inspect the table before retrying.

The migration intentionally fails if already applied. Track its application in your deployment records rather than rerunning it without review. Applying this migration does **not** rotate an exposed service key or repair existing legacy grants; those are separate owner actions. **Creating new publishable/secret keys does not revoke an exposed legacy service-role key.** Move dependent callers to the new keys, then deactivate the legacy keys separately in the Supabase Dashboard; remove the old credential from environments and any published bundles. Do not reuse the exposed key as this scraper's fallback. See [Supabase's API-key security guidance](https://supabase.com/docs/guides/getting-started/api-keys).

## Validation and maintenance

The Python suite covers the actual 2026 source time convention, proper offsets, daylight-saving boundaries, date headings, URL restrictions, stable identity, missing fields, bounded pagination, denied HTTP requests, saved-page completeness, and default dry-run behavior.

The PostgreSQL integration suite runs an isolated PGlite database with no production credentials. It verifies browser read/write permissions, service-only RPC access, batch validation, transaction rollback, deletion limits, window isolation, and unchanged legacy data/schema/grants:

```sh
npm install --prefix /tmp/juilcal-pglite-validation --no-audit --no-fund @electric-sql/pglite@0.5.8
node tests/test_migration.mjs /tmp/juilcal-pglite-validation/node_modules/@electric-sql/pglite/dist/index.js
node tests/test_refresh.mjs /tmp/juilcal-pglite-validation/node_modules/@electric-sql/pglite/dist/index.js
node tests/test_occurrences.mjs /tmp/juilcal-pglite-validation/node_modules/@electric-sql/pglite/dist/index.js
```

CI runs Python checks, a dependency vulnerability audit, and the isolated database suite. To refresh the dependency lock intentionally:

```sh
.venv-2026/bin/python -m pip install pip-tools==7.6.1 pip-audit==2.10.1
.venv-2026/bin/pip-compile --generate-hashes --strip-extras --output-file=requirements.txt requirements.in
.venv-2026/bin/pip-audit --disable-pip -r requirements.txt
```

The macOS installer keeps production credentials local. CI runs offline tests and dependency checks only.
