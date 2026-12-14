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
Signing in validates access through `GET /v1/projects`; a rejected key is not
treated as an authenticated success.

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

## Failure, cancellation and cleanup

Loading, no visible projects, unavailable project, forbidden access, expired key,
missing API, throttling and backend-not-ready states are distinct. HTTP errors
display safe local descriptions and available request IDs / `Retry-After`
metadata, not untrusted HTML response bodies. A 401 discards the session and
returns to sign-in. Other failures allow manual retry; there is no automatic
retry loop. Network and malformed-response errors remain explicit. Project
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
- `GET /v1/runs/{run_id}/watch?project_id=...` is an authenticated SSE stream
  that resumes with `Last-Event-ID`.
- `GET /v1/recordings/{recording_id}?project_id=...` returns manifest
  eligibility. `GET /v1/projects/{project_id}/recordings/{recording_id}/projection?before_event_id=...`
  seeks a recorded projection through cached checkpoints.

The run explorer (#74) and read-only event inspector (#75) are implemented.
The inspector loads event pages explicitly and renders only a bounded window of
rows (`web/src/timeline-window.ts`). It offers stream and model-chunk filters,
seek by event number, parent-event navigation and observed causal branches.
Capture completeness, execution outcome and eligibility are shown separately;
absent evidence never appears complete or successful. No seek or scroll latency
has been measured against a real server. The dashboard has no execution
controls and makes no execution requests.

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
The real-server proof, including capture, SSE refresh, 10,000 events and the
latency artifact, runs in `.github/workflows/dashboard-e2e.yml` using
`web/test/e2e/real-server.spec.ts`. Its artifact is the source of any quoted
seek or scroll measurements; this document does not claim a number until a CI
run supplies one.
Coverage includes keyboard-only login/project switching/history/sign-out, skip
link, axe accessibility checks, authorization headers, reload/session isolation,
unknown routes, empty and malformed pages, HTTP and network errors, retry,
pagination/cursor cycles, stale request cancellation, redirect rejection, safe
text rendering and absence of execution calls. Chromium is the current browser
target; other browsers and real server integration are not yet covered.

CI should run the commands above after `npm ci`; the browser installation needs
the Linux libraries supplied by `playwright install --with-deps chromium`.
