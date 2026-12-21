# Investigation dashboard

The React/TypeScript shell implements ANVIL-061 (#73): API-key sessions, hash
routing, authorized project selection, explicit request errors and accessible
keyboard navigation. Project data is fetched from the API, not a built-in demo.
No new public API or event schema is introduced.

## Run locally

Use Node.js 22 and npm 9.5 or newer:

```sh
cd web
npm ci
npm run dev
```

Open the loopback address printed by Vite. Its development proxy forwards `/v1`
to `http://127.0.0.1:8080`. Use an Anvil bearer API key with `runs:read` and project
grants. `npm run build` regenerates types from `api/openapi.yaml`, type-checks and
builds `web/dist`. The `openapi-fetch` client consumes those generated paths and
response types; generated types are reproducible and remain ignored by Git.

For deployment, serve the built assets and `/v1` API through the **same origin**,
using HTTPS except on loopback. Configure the reverse proxy explicitly; there is
no user-supplied remote API URL. Serve assets with an appropriate CSP (for example
`default-src 'self'; connect-src 'self'; script-src 'self'; style-src 'self';
object-src 'none'; base-uri 'none'; frame-ancestors 'none'`) and prevent caching
authenticated API responses. The Vite server is for local development only.

## Session, scope and navigation

The key is a password input, never a URL, cookie or browser-storage value. It is
kept in memory only, cleared on sign out/reload, and sent as a bearer header only
to same-origin `/v1` requests. Fetch omits cookies and rejects redirects, including
same-origin redirects. This is an API-key session, not an OIDC implementation.
Signing in takes the key and its project's UUID, then validates access through
`GET /v1/projects?project_id=...`; a 401 returns to sign-in, so a rejected key is
not treated as an authenticated success.

Only returned projects are selectable. Routes are `#/`, `#/projects/{id}` and
`#/login`; unknown routes and unavailable project IDs have explicit screens.
Deep links require sign-in and membership in the loaded authorized list.
Project switching does not authorize anything itself; server authorization and
RLS remain mandatory. Signing out unmounts project state; a new key starts with
an empty list. Pagination uses server cursors unchanged and rejects cursor
cycles. More projects can be loaded explicitly; an empty first page does not
invent a project.

Routes focus the heading, update the document title, and support browser history.
Native links, forms, selects and buttons support keyboard use; a skip link focuses
the main landmark without changing the hash route. Data and errors are rendered
as text, never raw HTML.

Opening the event inspector moves focus into it. The event timeline is a single
tab stop: arrow keys, Page Up, Page Down, Home and End move the selection, the
selected row is marked `aria-current="true"` and highlighted, and a polite live
region announces its position and type.

## Failure, cancellation and cleanup

Loading, no visible projects, unavailable project, forbidden access, expired key,
missing API, throttling and backend-not-ready states are distinct. HTTP errors
display safe local descriptions and available request IDs / `Retry-After`
metadata, not untrusted HTML response bodies. A 403 or 404 names the resource
that failed (run list, run events, capture gap list, comparison, deletion
status, recording, export job, export archive, live updates) and, for 403, the
scope its route needs; deletion status needs `admin`.
A 401 from any request, including the live-update stream, discards the session
and returns to sign-in. Other failures allow manual retry; apart from the recording
export's reads (below), there is no automatic retry loop. Network and malformed-response errors remain explicit. Project
responses receive shape checks before entering state.

Each project-page fetch owns an `AbortController`. Effect cleanup aborts requests
on sign out, replacement or unmount, and late responses cannot enter a new
session. There are no persistent subscriptions, timers or background services.
React render failures have a reload boundary; reload clears the in-memory key.

## Server API used by the dashboard

The Python API serves every read the dashboard needs. Each one names its
project in the path or in a required `project_id` query parameter:

- `GET /v1/projects?project_id=...` returns a single page holding the one
  project the key is bound to. Without `project_id` it returns
  `400 invalid_request`.
- `GET /v1/runs?project_id=...` lists runs, newest first, with
  `capture_state` and `execution_state` filters and keyset cursors.
- `GET /v1/runs/{run_id}/events?project_id=...` pages events in
  `(stream_id, sequence, event_id)` order, with `stream_id` and `type`
  filters, up to 500 per page.
- `GET /v1/runs/{run_id}/capture-gaps?project_id=...` lists the run's
  `capture.gap` events, each with `recovery_evidence_events` (#514).
- `GET /v1/runs/{run_id}/watch?project_id=...` is an authenticated SSE stream
  that resumes with `Last-Event-ID`.
- `GET /v1/recordings/{recording_id}?project_id=...` returns manifest
  eligibility.

The run list's capture-status filter is sent to the server as `capture_state`
and restarts pagination, so it covers every run, not only loaded pages. The text
filter searches loaded runs only; when it finds none and more pages exist, it
says so instead of reporting that no runs match.

Export recording jobs belong to the project overview, keyed by run ID, not to
the run row. Changing either filter, or a refresh of the run list, does not stop
an export: its button stays disabled until the job finishes, and the archive
downloads or the error is shown. While a filter hides the run, its export status
or error is listed under "Exports of runs not shown". Leaving the project
overview stops polling, and an abort clears any pending retry wait. A 429, 5xx
or network drop while polling the job or fetching the archive is retried up to
five times in a row (`web/src/export-retry.ts`), following the client rules in
[the API contract](api-contract.md#retries-and-throttling). Each wait is
exponential backoff with jitter, between one and two times 1, 2, 4, 8 and 16
seconds, and never shorter than the server's `Retry-After` (delay-seconds or
HTTP date). An HTTP-date `Retry-After` is measured against the browser's
clock, not the server's, so a client clock that is fast shortens that wait (down
to the jittered backoff) and one that is slow lengthens it; delay-seconds is not
affected. The consecutive waits of one read add up to at most 300 seconds: a
`Retry-After` that would pass that bound ends the export with an error that
says so, instead of retrying early. A 401 ends the session like any other
dashboard request.

Watching a run refreshes the first page of the run list at most once a second,
however many frames arrive, and merges it into the runs already loaded. A
refresh that fails leaves the stream open: an alert says the run list could not
be refreshed and live updates continue, and the next successful refresh clears
it. When the stream ends the Watch control returns to idle and a status says
live updates ended.

The run explorer (#74) and read-only event inspector (#75) are implemented.
The inspector loads event pages explicitly and renders only a bounded window of
rows (`web/src/timeline-window.ts`). It offers stream and model-chunk filters,
seek by event number, parent-event navigation and observed causal branches.
Capture completeness, execution outcome and eligibility are shown separately;
absent evidence never appears complete or successful. Seeking happens in the
browser over loaded events; the dashboard does not call the projection API.
The dashboard has no execution controls and makes no execution requests.

The inspector's "Capture gaps" section (`web/src/capture-gaps.ts`) lists the
first 500 stored gaps, in stream and sequence order, and says when more exist.
The last stream listed may then have gaps on the next page, so its outages read
as partial at best and say so. An `exporter_failure` gap whose stream had
events delivered later from a spool reads as an outage with recovery evidence
(when that count reaches the summed `expected_count` of every loaded
`exporter_failure` gap of the stream, because the server reports one shared
count per stream, not per gap) or with partial recovery evidence; any other gap
reads as an unrecovered loss, and its label still states the stream's spool
count. Every one also says the capture is still incomplete: the count is
evidence of recovery, not proof, because a drain renumbers events and the
server cannot tell which were lost.

## Browser checks

```sh
cd web
npm run build
npx playwright install --with-deps chromium
npm test
```

The Playwright runner starts its own strict-port loopback Vite server and stops
it when done. Run against an unused port 4173. Tests use synthetic keys and
intercepted contract-shaped API responses; no real credentials are required.
Coverage includes keyboard-only login/project switching/history/sign-out, skip
link, axe accessibility checks, authorization headers, reload/session isolation,
unknown routes, empty and malformed pages, HTTP and network errors, retry,
pagination/cursor cycles, stale request cancellation, redirect rejection, safe
text rendering and absence of execution calls. Chromium is the only browser
covered.

CI should run the commands above after `npm ci`; the browser installation needs
the Linux libraries supplied by `playwright install --with-deps chromium`.

## Real-server checks

`.github/workflows/dashboard-e2e.yml` runs `web/test/e2e/real-server.spec.ts`
against uvicorn, the seal worker and PostgreSQL 18, all connected as the
restricted `anvil_runtime` role. No request is intercepted. It needs the API on
port 8080 and a seed file:

```sh
python web/test/e2e/seed.py > seed.json   # needs ANVIL_DATABASE_URL
cd web
ANVIL_E2E_SEED=../seed.json npx playwright test -c playwright.e2e.config.ts
```

The first test captures a run over HTTP, signs in, watches it, and checks that
a new event refreshes the run list through SSE and that the inspector shows
the stored events. The second captures and seals 10,000 events, loads all 20
pages, and checks that scrolling renders at most 24 rows. It then times 50
browser seeks and 50 calls to
`GET /v1/projects/{project_id}/runs/{run_id}/projection?cursor=<event_id>`. It
fails if either p95 reaches 250 ms. Browser samples include Playwright's
command round trip; API samples include loopback HTTP. The first API call reads
and orders the sealed run, and later calls reuse that index (see
[playback.md](playback.md#rest-interface)). The job uploads raw samples, p50, p95 and the OS, CPU,
Node, Python, PostgreSQL and Chromium versions as the `dashboard-measurement`
artifact. This document quotes no number; read the artifact of the run you
care about.
