"""``anvil playback`` — inspect a recorded run without executing anything.

Recorded playback is a pure read. This command loads a recording from a file
or from the Anvil API, projects it, and prints the result. It never loads an
agent, calls a tool, contacts a model provider or schedules a job, and every
output carries the same explicit mode labels the REST API returns so a result
can be audited after the fact.

Exit codes are stable and distinguish failure kinds, so CI can branch on them:

====  ==========================================================
Code  Meaning
====  ==========================================================
0     Success.
1     Usage error (unreadable file, bad option, unknown cursor).
2     The recording could not be projected or reconstructed.
3     The API rejected the request or could not be reached.
130   Interrupted by the operator (SIGINT).
====  ==========================================================

``anvil policy replay`` adds 4: the proposed policy newly blocks a call in a
run that succeeded (``--fail-on`` widens this to any new block, or turns it
off). 2 means a recording could not be projected; nothing executes either way.

``anvil export claude-eval`` writes a ``claude plugin eval`` case for a recording
archive: 1 is a usage error (including an option the export refuses, such as a
reserved case name or ``--tools`` declarations that do not fit the recording),
2 a recording the case format cannot express.

``anvil corpus review``, ``add`` and ``verify`` add 4: a refusal (an
unapproved run, a run changed since review, a secret-scan or deny-list match,
an invalid recording, or a corpus that does not verify). Nothing executes.

``anvil test run`` is the exception: it schedules a suite run on the server
and exits with the suite's gate. 0 every case passed, 1 a case failed, 2 the
suite or command line is invalid, 3 infrastructure or API error, 4
cancelled, 5 inconclusive.
"""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any, Iterable, Mapping

import typer

from .canonical import NO_CANONICAL_FORM, CanonicalizationError
from .playback import (
    PROJECTION_VERSION,
    SUPPORTED_PROJECTION_VERSIONS,
    PlaybackError,
    ProjectionIndex,
    projection_hash,
)
from .streaming import (
    MAX_SPEED,
    MIN_SPEED,
    ManualClock,
    PlaybackSession,
    StreamingError,
    reconstruct_streams,
)

#: Mirrors ``anvil_server.app.PLAYBACK_MODE`` so CLI and REST output agree.
PLAYBACK_MODE = {
    "mode": "recorded_playback",
    "executes_agent_code": False,
    "executes_tools": False,
    "contacts_model_provider": False,
    "schedules_jobs": False,
}

EXIT_USAGE = 1
EXIT_UNPROJECTABLE = 2
EXIT_API = 3
EXIT_INTERRUPTED = 130

#: The list-events endpoint caps ``limit`` at 500.
PAGE_SIZE = 500
#: Bound the paging loop so a misbehaving server cannot spin forever.
MAX_EVENT_PAGES = 1000


class CliError(Exception):
    """A failure that should be reported to the operator, not a traceback."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


def _plain_help_off_a_terminal() -> None:
    """Typer styles help as if for a terminal whenever GITHUB_ACTIONS is set, even into a pipe.

    A script reading the help then finds escapes inside option names. Styling is
    left to what the stream is, unless the user asked for it by name.
    """
    try:
        from typer import rich_utils
    except ImportError:
        return
    if rich_utils.FORCE_TERMINAL and not (os.getenv("FORCE_COLOR") or os.getenv("PY_COLORS")):
        rich_utils.FORCE_TERMINAL = None


_plain_help_off_a_terminal()

app = typer.Typer(
    name="anvil",
    help="Anvil recorded playback. Reading a recording never executes it.",
    no_args_is_help=True,
    add_completion=False,
)
playback_app = typer.Typer(
    help="Inspect a recorded run. Playback is read-only.",
    no_args_is_help=True,
)
app.add_typer(playback_app, name="playback")


@app.command("report")
def report_command(
    source: pathlib.Path = typer.Argument(..., help="JSON file containing suite cases."),
    format: str = typer.Option("json", "--format", help="json, junit or markdown"),
) -> None:
    """Export a previously computed suite report without running any case."""
    from .suites.exporters import export_json, export_junit, export_markdown

    exporters = {"json": export_json, "junit": export_junit, "markdown": export_markdown}
    if format not in exporters:
        raise CliError("Unsupported suite report format", EXIT_USAGE)
    data = _read_file(source)
    cases = data.get("cases")
    if not isinstance(cases, list):
        raise CliError("Suite report requires a cases array", EXIT_USAGE)
    try:
        sys.stdout.write(exporters[format](cases))
    except (ValueError, TypeError) as error:
        raise CliError("Suite report is invalid", EXIT_USAGE) from error


def _emit(payload: Mapping[str, Any]) -> None:
    """Write one JSON document to stdout with a trailing newline."""
    json.dump(payload, sys.stdout, indent=2, sort_keys=True)
    sys.stdout.write("\n")


def _read_file(path: pathlib.Path) -> dict[str, Any]:
    try:
        data = path.read_bytes()
    except OSError as error:
        raise CliError(f"Cannot read {path}: {error.strerror or error}", EXIT_USAGE)
    try:
        raw = data.decode()
    except UnicodeDecodeError:
        raise CliError(f"{path} is not UTF-8 text", EXIT_USAGE)
    try:
        document = json.loads(raw)
    except RecursionError:
        raise CliError(f"{path} nests JSON too deeply", EXIT_USAGE)
    except ValueError as error:
        # JSONDecodeError, or the plain ValueError for an integer past the digit limit.
        raise CliError(f"{path} is not valid JSON: {error}", EXIT_USAGE)
    if not isinstance(document, dict):
        raise CliError(f"{path} must contain a JSON object", EXIT_USAGE)
    return document


def _events_from(document: Mapping[str, Any], source: str) -> list[Mapping[str, Any]]:
    """Extract events from a recording file or an API page.

    Recording files carry ``events``; the API's paginated list carries
    ``items``. Accept both rather than silently projecting nothing.
    """
    events = document.get("events")
    if events is None:
        events = document.get("items")
    if not isinstance(events, list):
        raise CliError(f"{source} has no 'events' array", EXIT_USAGE)
    for event in events:
        if not isinstance(event, dict):
            raise CliError(f"{source} contains a non-object event", EXIT_USAGE)
    return events


def _event_problem(event: Mapping[str, Any]) -> str | None:
    """Name the first field that keeps ``event`` from being projected, if any."""
    if event.get("event_id") is None:
        return "has no event_id"
    if event.get("stream_id") is None:
        return "has no stream_id"
    if type(event.get("sequence")) is not int:
        return "has no integer sequence"
    if not isinstance(event.get("type"), str):
        return "has no type"
    if not isinstance(event.get("payload") or {}, dict):
        return "has a payload that is not an object"
    if not isinstance(event.get("parent_event_ids") or [], list):
        return "has parent_event_ids that is not an array"
    return None


def _check_events(events: Iterable[Mapping[str, Any]], source: str = "") -> None:
    """Refuse a recording whose events projection cannot read, naming the first such event."""
    for position, event in enumerate(events, start=1):
        problem = _event_problem(event)
        if problem is not None:
            name = position if event.get("event_id") is None else event["event_id"]
            raise CliError(f"{source}Recording cannot be projected: event {name} {problem}",
                           EXIT_UNPROJECTABLE)


def _http_url(value: str) -> bool:
    try:
        return urllib.parse.urlparse(value).scheme in {"http", "https"}
    except ValueError:
        return False


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urllib.parse.urlsplit(url)
    scheme = parts.scheme.lower()
    return scheme, (parts.hostname or "").lower(), parts.port or {"http": 80, "https": 443}.get(scheme)


class _SameOriginRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to the request's own origin, so the token stays there."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        try:
            same = _origin(newurl) == _origin(req.full_url)
        except ValueError:  # a malformed port: no origin to match, so refuse it
            same = False
        if not same:
            fp.close()
            raise CliError(f"API redirected {req.full_url} to another origin: {newurl}", EXIT_API)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_OPENER = urllib.request.build_opener(_SameOriginRedirects)


def _open(request: urllib.request.Request, timeout: float) -> Any:
    return _OPENER.open(request, timeout=timeout)


def _run_id_from(document: Mapping[str, Any]) -> str | None:
    run = document.get("run")
    if isinstance(run, dict) and isinstance(run.get("run_id"), str):
        return run["run_id"]
    value = document.get("run_id")
    return value if isinstance(value, str) else None


def _exchange(
    request: urllib.request.Request, timeout: float, limit: int | None = None
) -> tuple[int | None, Any, bytes]:
    """Send ``request`` and read its whole reply: (error status or None, response, body).

    With ``limit``, read at most that many bytes of the body.

    Every way of not receiving a complete reply, including a cut-short error
    body, becomes one API error here, so callers only interpret the reply.
    """
    url = request.full_url
    try:
        failed: int | None = None
        try:
            response = _open(request, timeout)
        except urllib.error.HTTPError as error:
            # An error status still has a body left to read.
            response, failed = error, error.code
        with response:
            if limit is None:
                return failed, response, response.read()
            body = response.read(limit)
            if len(body) < limit:
                # A capped read returns a cut-short body as if it were whole;
                # reading on raises IncompleteRead for the bytes still owed.
                body += response.read()
            return failed, response, body
    except urllib.error.URLError as error:
        raise CliError(f"Cannot reach {url}: {error.reason}", EXIT_API)
    except TimeoutError:
        raise CliError(f"Timed out after {timeout}s contacting {url}", EXIT_API)
    except (http.client.HTTPException, OSError) as error:
        # urllib wraps failures while sending; a drop, reset or truncated body
        # while reading the response arrives unwrapped.
        raise CliError(f"Lost connection to {url}: {error}", EXIT_API)


def _fetch(url: str, token: str | None, timeout: float) -> dict[str, Any]:
    """GET a recording from the API. Only reads; never POSTs or schedules."""
    request = urllib.request.Request(url, method="GET")
    request.add_header("Accept", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    failed, _, body = _exchange(request, timeout)
    if failed is not None:
        detail = body.decode("utf-8", "replace").strip()
        raise CliError(
            f"API returned {failed} for {url}" + (f": {detail}" if detail else ""),
            EXIT_API,
        )
    try:
        document = json.loads(body)
    except json.JSONDecodeError as error:
        raise CliError(f"API returned invalid JSON: {error}", EXIT_API)
    if not isinstance(document, dict):
        raise CliError("API returned a non-object response", EXIT_API)
    return document


def _load(
    recording: pathlib.Path | None,
    api: str | None,
    project: str | None,
    run: str | None,
    token: str | None,
    timeout: float,
) -> tuple[list[Mapping[str, Any]], str | None]:
    """Resolve the two mutually exclusive sources into events plus a run id."""
    if recording is not None and api is not None:
        raise CliError("Use either --recording or --api, not both", EXIT_USAGE)
    if recording is not None:
        document = _read_file(recording)
        return _events_from(document, str(recording)), _run_id_from(document)
    if api is not None:
        if not project or not run:
            raise CliError("--api requires --project and --run", EXIT_USAGE)
        if not _http_url(api):
            raise CliError("--api must be an http or https URL", EXIT_USAGE)
        base = (
            f"{api.rstrip('/')}/v1/projects/{urllib.parse.quote(project)}"
            f"/runs/{urllib.parse.quote(run)}/events"
        )
        # The list endpoint is paginated. Projecting only the first page would
        # silently truncate the recording, so follow every cursor to the end.
        events: list[Mapping[str, Any]] = []
        cursor: str | None = None
        seen: set[str] = set()
        run_id: str | None = None
        for _ in range(MAX_EVENT_PAGES):
            url = base + f"?limit={PAGE_SIZE}"
            if cursor is not None:
                url += "&cursor=" + urllib.parse.quote(cursor)
            document = _fetch(url, token, timeout)
            events.extend(_events_from(document, url))
            run_id = run_id or _run_id_from(document)
            cursor = document.get("next_cursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or cursor in seen:
                raise CliError(
                    "API returned a repeated or invalid pagination cursor", EXIT_API
                )
            seen.add(cursor)
        else:
            raise CliError(
                f"Recording exceeds {MAX_EVENT_PAGES} pages; project it server-side",
                EXIT_API,
            )
        return events, run_id or run
    raise CliError("Provide --recording PATH or --api URL", EXIT_USAGE)


def _index(
    events: Iterable[Mapping[str, Any]], run_id: str | None, version: str
) -> ProjectionIndex:
    if version not in SUPPORTED_PROJECTION_VERSIONS:
        supported = ", ".join(sorted(SUPPORTED_PROJECTION_VERSIONS))
        raise CliError(
            f"Projection version {version!r} is not supported (have: {supported})",
            EXIT_USAGE,
        )
    _check_events(events)
    try:
        return ProjectionIndex(events, version=version, run_id=run_id)
    except PlaybackError as error:
        raise CliError(f"Recording cannot be projected: {error}", EXIT_UNPROJECTABLE)


_RECORDING = typer.Option(
    None, "--recording", "-r", help="Path to a JSON recording.", exists=False
)
_API = typer.Option(None, "--api", help="Base URL of the Anvil API.")
_PROJECT = typer.Option(None, "--project", help="Project id, required with --api.")
_RUN = typer.Option(None, "--run", help="Run id, required with --api.")
_TOKEN = typer.Option(
    None,
    "--token",
    help="Bearer token. Defaults to ANVIL_TOKEN. Prefer the environment variable.",
)
_TIMEOUT = typer.Option(30.0, "--timeout", min=0.1, help="API timeout in seconds.")
_VERSION = typer.Option(
    PROJECTION_VERSION, "--projection-version", help="Projection version to apply."
)


def _token_or_env(token: str | None) -> str | None:
    return token or os.environ.get("ANVIL_TOKEN")


def _hash(projection) -> str:
    try:
        return projection_hash(projection)
    except CanonicalizationError:
        raise CliError("Recording cannot be projected: " + NO_CANONICAL_FORM, EXIT_UNPROJECTABLE)


@playback_app.command("projection")
def projection_command(
    recording: pathlib.Path = _RECORDING,
    api: str = _API,
    project: str = _PROJECT,
    run: str = _RUN,
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    projection_version: str = _VERSION,
    cursor: str = typer.Option(
        None, "--cursor", help="Event id to stop at. Defaults to the whole recording."
    ),
) -> None:
    """Print the projection of a recording and its canonical hash."""
    events, run_id = _load(recording, api, project, run, _token_or_env(token), timeout)
    index = _index(events, run_id, projection_version)
    if cursor is None:
        position = len(index)
    else:
        try:
            position = index.position_of(cursor)
        except PlaybackError:
            raise CliError(
                "Cursor does not identify an event in this recording", EXIT_USAGE
            )
    projection = index.at(position)
    digest = _hash(projection)
    _emit(
        {
            **PLAYBACK_MODE,
            "run_id": run_id,
            "projection_version": projection_version,
            "position": position,
            "event_count": len(index),
            "cursor": index.cursor(position),
            "next_cursor": index.cursor(position + 1) if position < len(index) else None,
            "projection_hash": digest,
            "projection": projection,
        }
    )


@playback_app.command("streams")
def streams_command(
    recording: pathlib.Path = _RECORDING,
    api: str = _API,
    project: str = _PROJECT,
    run: str = _RUN,
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    projection_version: str = _VERSION,
    transcript: bool = typer.Option(
        False, "--transcript", help="Print the reconstructed text instead of JSON."
    ),
) -> None:
    """Reconstruct what a user saw streamed, without replaying the model."""
    events, run_id = _load(recording, api, project, run, _token_or_env(token), timeout)
    index = _index(events, run_id, projection_version)
    try:
        records = reconstruct_streams(index.events)
    except StreamingError as error:
        raise CliError(f"Stream cannot be reconstructed: {error}", EXIT_UNPROJECTABLE)
    if transcript:
        for record in records:
            sys.stdout.write(record["text"] + "\n")
        return
    _emit(
        {
            **PLAYBACK_MODE,
            "run_id": run_id,
            "projection_version": projection_version,
            "streams": [
                {**record, "frames": [frame.as_dict() for frame in record["frames"]]}
                for record in records
            ],
        }
    )


@playback_app.command("play")
def play_command(
    recording: pathlib.Path = _RECORDING,
    api: str = _API,
    project: str = _PROJECT,
    run: str = _RUN,
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    projection_version: str = _VERSION,
    speed: float = typer.Option(
        1.0, "--speed", min=0.0, help="Playback speed. 0 emits frames immediately."
    ),
) -> None:
    """Replay the recorded stream frame by frame to stdout.

    Timing is simulated, never slept in real time, so the command is safe in
    CI and cannot hang. Frame identity is independent of ``--speed``.
    """
    if speed != 0 and not MIN_SPEED <= speed <= MAX_SPEED:
        raise CliError(f"--speed must be 0 or between {MIN_SPEED:g} and {MAX_SPEED:g}", EXIT_USAGE)
    events, run_id = _load(recording, api, project, run, _token_or_env(token), timeout)
    index = _index(events, run_id, projection_version)
    try:
        records = reconstruct_streams(index.events)
    except StreamingError as error:
        raise CliError(f"Stream cannot be reconstructed: {error}", EXIT_UNPROJECTABLE)
    # ManualClock keeps the command deterministic: the recorded offsets are
    # reported, not waited on.
    for record in records:
        session = PlaybackSession(
            record["frames"], clock=ManualClock(), speed=speed or 1.0
        )
        # Always release the session, including on interrupt or broken pipe.
        with session:
            for frame in session.play():
                sys.stdout.write(frame.delta)
                sys.stdout.flush()
        sys.stdout.write("\n")


@playback_app.command("verify")
def verify_command(
    recording: pathlib.Path = _RECORDING,
    api: str = _API,
    project: str = _PROJECT,
    run: str = _RUN,
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    projection_version: str = _VERSION,
    expect: str = typer.Option(
        None, "--expect", help="Projection hash this recording must produce."
    ),
) -> None:
    """Check that a recording still projects to an expected hash.

    Intended for CI: a drifted hash exits non-zero with both values reported.
    """
    events, run_id = _load(recording, api, project, run, _token_or_env(token), timeout)
    index = _index(events, run_id, projection_version)
    actual = _hash(index.full())
    # Hashes are often written with their algorithm, as ``sha256:<hex>``.
    matched = expect is None or actual == expect.removeprefix("sha256:")
    _emit(
        {
            **PLAYBACK_MODE,
            "run_id": run_id,
            "projection_version": projection_version,
            "event_count": len(index),
            "projection_hash": actual,
            "expected_hash": expect,
            "matched": matched,
        }
    )
    if not matched:
        raise CliError(
            f"Projection hash mismatch: expected {expect}, got {actual}",
            EXIT_UNPROJECTABLE,
        )


#: ``anvil test run`` exits with the suite's gate.
GATE_EXIT_CODES = {"pass": 0, "fail": 1, "error": EXIT_API, "cancelled": 4, "inconclusive": 5}
EXIT_INVALID = 2

test_app = typer.Typer(
    help="Run regression suites on an Anvil server.",
    no_args_is_help=True,
)
app.add_typer(test_app, name="test")


def _send(
    method: str,
    url: str,
    token: str | None,
    timeout: float,
    body: Mapping[str, Any] | None = None,
    key: str | None = None,
    invalid: frozenset[int] = frozenset(),
) -> tuple[Any, bytes]:
    """Make one API call. A status in ``invalid`` is the suite's fault (exit 2)."""
    request = urllib.request.Request(
        url, data=None if body is None else json.dumps(body).encode(), method=method
    )
    request.add_header("Accept", "application/json")
    if body is not None:
        request.add_header("Content-Type", "application/json")
    if token:
        request.add_header("Authorization", f"Bearer {token}")
    if key:
        request.add_header("Idempotency-Key", key)
    failed, response, reply = _exchange(request, timeout)
    if failed is None:
        return response.headers, reply
    try:
        detail = json.loads(reply).get("detail", "")
    except (ValueError, AttributeError):
        detail = ""
    raise CliError(
        f"API returned {failed} for {method} {urllib.parse.urlparse(url).path}"
        + (f": {detail}" if detail else ""),
        EXIT_INVALID if failed in invalid else EXIT_API,
    )


def _object(body: bytes) -> dict[str, Any]:
    try:
        document = json.loads(body)
    except ValueError as error:
        raise CliError(f"API returned invalid JSON: {error}", EXIT_API)
    if not isinstance(document, dict):
        raise CliError("API returned a non-object response", EXIT_API)
    return document


def _key(*parts: str) -> str:
    """A stable idempotency key, so a rerun finds what an earlier run created."""
    return "anvil-cli-" + hashlib.sha256("\0".join(parts).encode()).hexdigest()[:48]


@test_app.command("run")
def test_run_command(
    suite: pathlib.Path = typer.Argument(..., help="RegressionSuite YAML file."),
    api: str = _API,
    project: str = typer.Option(None, "--project", help="Project id."),
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    format: str = typer.Option(
        "markdown", "--format", help="Report format: json, junit or markdown."
    ),
    report: pathlib.Path = typer.Option(
        None, "--report", help="Write the report here instead of stdout."
    ),
    wait: float = typer.Option(
        1800.0, "--wait", min=1.0, help="Seconds to wait for the run to finish."
    ),
    poll_interval: float = typer.Option(1.0, "--poll-interval", min=0.05),
) -> None:
    """Run a suite on the server and exit with its gate.

    Exit codes: 0 every case passed, 1 a case failed (a regression), 2 the
    suite or the command is invalid, 3 infrastructure or API error, 4
    cancelled, 5 inconclusive.
    """
    from .suites import SuiteError, parse_suite
    from .suites.status import aggregate_cases

    if not api or not project:
        raise CliError("--api and --project are required", EXIT_INVALID)
    if not _http_url(api):
        raise CliError("--api must be an http or https URL", EXIT_INVALID)
    if format not in {"json", "junit", "markdown"}:
        raise CliError("--format must be json, junit or markdown", EXIT_INVALID)
    try:
        source = suite.read_text(encoding="utf-8")
        name = parse_suite(source).name
    except (OSError, UnicodeError) as error:
        raise CliError(f"Cannot read {suite}: {error}", EXIT_INVALID)
    except SuiteError as error:
        raise CliError(f"{suite}: {error}", EXIT_INVALID)
    token = _token_or_env(token)
    root = api.rstrip("/")
    scoped = f"{root}/v1/projects/{urllib.parse.quote(project)}"

    created = _object(_send("POST", f"{scoped}/suites", token, timeout, {"name": name},
                            _key(project, "suite", name), frozenset({400}))[1])
    version = _object(_send(
        "POST", f"{scoped}/suites/{urllib.parse.quote(str(created.get('id')))}/versions",
        token, timeout, {"yaml": source}, _key(project, "version", str(created.get("id")), source),
        frozenset({400, 404, 409}))[1])
    headers, _ = _send("POST", f"{scoped}/suite-runs", token, timeout,
                       {"suite_version_id": version.get("id")}, uuid.uuid4().hex,
                       frozenset({404, 409}))
    location = headers.get("Location")
    if not location or not location.startswith("/v1/projects/"):
        raise CliError("API did not return the suite run location", EXIT_API)
    run_url = root + location

    deadline = time.monotonic() + wait
    while True:
        run = _object(_send("GET", run_url, token, timeout)[1])
        if run.get("status") in {"succeeded", "failed", "cancelled"}:
            break
        if time.monotonic() >= deadline:
            raise CliError(f"Suite run {location} did not finish within {wait:g}s", EXIT_API)
        time.sleep(poll_interval)
    if run["status"] == "failed":
        raise CliError(f"Suite run {location} could not evaluate its cases", EXIT_API)
    cases = run.get("cases") or []
    gate = "cancelled" if run["status"] == "cancelled" else aggregate_cases(
        [case.get("status") for case in cases])

    if run["status"] == "succeeded":
        _, body = _send("GET", f"{run_url}/report?format={format}", token, timeout)
        content = _object(body).get("content", "") if format == "json" else body.decode()
        if report is None:
            sys.stdout.write(content)
        else:
            try:
                report.write_text(content, encoding="utf-8")
            except OSError as error:
                raise CliError(f"Cannot write {report}: {error.strerror or error}", EXIT_INVALID)
    for case in cases:
        line = f"{case.get('status')}: {case.get('name')}"
        typer.echo(line + (f" ({case['detail']})" if case.get("detail") else ""), err=True)
    typer.echo(f"suite {name}: {gate}", err=True)
    if GATE_EXIT_CODES[gate]:
        raise typer.Exit(GATE_EXIT_CODES[gate])


policy_app = typer.Typer(
    help="Evaluate tool policy changes against recorded runs. Nothing executes.",
    no_args_is_help=True,
)
app.add_typer(policy_app, name="policy")

#: ``anvil policy replay`` gate: the proposed policy blocks a call it should not.
EXIT_POLICY_GATE = 4
FAIL_ON = ("blocked-success", "any-block", "never")
MAX_REPLAY_PAGES = 1000


def _policy_file(path: pathlib.Path):
    from .policy_rules import PolicyError, parse_policy

    try:
        source = path.read_bytes()
    except OSError as error:
        raise CliError(f"Cannot read {path}: {error.strerror or error}", EXIT_USAGE)
    try:
        return parse_policy(source)
    except PolicyError as error:
        raise CliError(f"{path}: {error}", EXIT_USAGE)


def _selector(runs: str) -> list[str] | None:
    if runs == "all":
        return None
    ids = [part.strip() for part in runs.split(",")]
    try:
        parsed = [str(uuid.UUID(part)) for part in ids]
    except ValueError:
        raise CliError("--runs takes 'all' or comma-separated run ids", EXIT_USAGE)
    if not 1 <= len(set(parsed)) <= 100:
        raise CliError("--runs takes at most 100 run ids", EXIT_USAGE)
    return sorted(set(parsed))


def _local_items(recordings: list[pathlib.Path], baseline, proposed) -> list[dict[str, Any]]:
    from .playback import project
    from .policy_replay import run_item

    items = []
    for path in recordings:
        document = _read_file(path)
        events = _events_from(document, str(path))
        _check_events(events, f"{path}: ")
        run = document.get("run") if isinstance(document.get("run"), dict) else {}
        state = run.get("outcome") or document.get("execution_state")
        if state is None:
            try:
                state = project(events)["status"]
            except PlaybackError:
                state = None
        item = run_item(_run_id_from(document) or str(path), state, run.get("capture_completeness"),
                        events, baseline, proposed)
        items.append(item)
    return items


def _api_items(api: str, project: str, runs: str, execution_state: str | None, baseline_path: pathlib.Path,
               proposed_path: pathlib.Path, token: str | None, timeout: float) -> list[dict[str, Any]]:
    if urllib.parse.urlparse(api).scheme not in {"http", "https"}:
        raise CliError("--api must be an http or https URL", EXIT_USAGE)
    body: dict[str, Any] = {"baseline": json.loads(baseline_path.read_bytes()),
                            "proposed": json.loads(proposed_path.read_bytes()), "limit": 50}
    if (selected := _selector(runs)) is not None:
        body["run_ids"] = selected
    if execution_state is not None:
        body["execution_state"] = execution_state
    url = f"{api.rstrip('/')}/v1/projects/{urllib.parse.quote(project)}/policy-replays"
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for _ in range(MAX_REPLAY_PAGES):
        try:
            page = _object(_send("POST", url, token, timeout, body, invalid=frozenset({400, 404}))[1])
        except CliError as error:
            # 400 and 404 mean the request was wrong (a policy, a run id), not the API.
            raise CliError(str(error), EXIT_USAGE if error.code == EXIT_INVALID else error.code)
        if not isinstance(page.get("items"), list):
            raise CliError("API returned a page without items", EXIT_API)
        items.extend(page["items"])
        cursor = page.get("next_cursor")
        if cursor is None:
            return items
        if not isinstance(cursor, str) or cursor in seen:
            raise CliError("API returned a repeated or invalid pagination cursor", EXIT_API)
        seen.add(cursor)
        body["cursor"] = cursor
    raise CliError(f"Run set exceeds {MAX_REPLAY_PAGES} pages of {body['limit']} runs; select fewer runs with "
                   "--execution-state or run ids", EXIT_API)


@policy_app.command("replay")
def policy_replay_command(
    baseline: pathlib.Path = typer.Option(..., "--baseline", help="Current policy (JSON)."),
    proposed: pathlib.Path = typer.Option(..., "--proposed", help="Proposed policy (JSON)."),
    recording: list[pathlib.Path] = typer.Option(
        None, "--recording", "-r", help="Recording file to evaluate locally. Repeatable."),
    api: str = _API,
    project: str = typer.Option(None, "--project", help="Project id, required with --api."),
    runs: str = typer.Option(None, "--runs", help="With --api: 'all' sealed runs or comma-separated run ids."),
    execution_state: str = typer.Option(None, "--execution-state", help="With --api: only runs in this state."),
    format: str = typer.Option("json", "--format", help="json or markdown"),
    fail_on: str = typer.Option("blocked-success", "--fail-on",
                                help="Exit 4 when: blocked-success, any-block or never."),
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
) -> None:
    """Report which recorded tool calls a policy change would block, allow or send for approval.

    Exits 0, or 4 when the gate chosen by --fail-on trips: by default, when the
    proposed policy newly blocks a call in a run that succeeded. Exits 2 when a
    recording cannot be projected or holds tool activity that cannot be evaluated,
    1 on bad input and 3 on API errors.
    """
    from .policy_replay import combine, render_markdown

    if format not in {"json", "markdown"}:
        raise CliError("--format must be json or markdown", EXIT_USAGE)
    if fail_on not in FAIL_ON:
        raise CliError("--fail-on must be blocked-success, any-block or never", EXIT_USAGE)
    baseline_policy, proposed_policy = _policy_file(baseline), _policy_file(proposed)
    if recording and api is not None:
        raise CliError("Use either --recording or --api, not both", EXIT_USAGE)
    if recording:
        items = _local_items(recording, baseline_policy, proposed_policy)
    elif api is not None:
        if not project or not runs:
            raise CliError("--api requires --project and --runs", EXIT_USAGE)
        items = _api_items(api, project, runs, execution_state, baseline, proposed,
                           _token_or_env(token), timeout)
    else:
        raise CliError("Provide --recording PATH or --api URL", EXIT_USAGE)
    result = combine(items, baseline_policy, proposed_policy)
    if format == "json":
        _emit(result)
    else:
        sys.stdout.write(render_markdown(result) + "\n")
    if result["unprojectable_runs"] or result["incomplete_runs"]:
        raise typer.Exit(EXIT_UNPROJECTABLE)
    blocked = (result["blocked_successful_runs"] if fail_on == "blocked-success"
               else result["summary"]["newly_blocked"] if fail_on == "any-block" else 0)
    if blocked:
        raise typer.Exit(EXIT_POLICY_GATE)


export_app = typer.Typer(
    help="Export a sealed recording for another tool. Nothing executes.",
    no_args_is_help=True,
)
app.add_typer(export_app, name="export")


def _tool_declarations(values: list[str]) -> dict[str, Any]:
    """``--tools SERVER=FILE`` options: each FILE a saved ``tools/list`` response or a tool list."""
    declared: dict[str, Any] = {}
    for value in values:
        server, separator, path = value.partition("=")
        if not separator or not server or not path or server in declared:
            raise CliError("--tools takes SERVER=FILE, once per server", EXIT_USAGE)
        try:
            document = json.loads(pathlib.Path(path).read_bytes())
        except OSError as error:
            raise CliError(f"Cannot read {path}: {error.strerror or error}", EXIT_USAGE)
        except (ValueError, RecursionError):
            raise CliError(f"{path} is not valid JSON", EXIT_USAGE)
        declared[server] = document.get("tools") if isinstance(document, dict) else document
    return declared


@export_app.command("claude-eval")
def claude_eval_command(
    run: pathlib.Path = typer.Argument(..., help="The run's recording archive (.anvil)."),
    out: pathlib.Path = typer.Option(..., "--out", help="Eval directory to write; missing or empty."),
    tools: list[str] = typer.Option([], "--tools", help="SERVER=FILE: the MCP server's tools/list response."),
    case_name: str = typer.Option("recorded-session", "--case-name", help="Name of the case directory."),
) -> None:
    """Write a `claude plugin eval` regression case for a sealed recording."""
    from .claude_eval import OPERATOR_INPUT_CODES, ClaudeEvalError, export_claude_eval, write_export

    try:
        archive = run.read_bytes()
    except OSError as error:
        raise CliError(f"Cannot read {run}: {error.strerror or error}", EXIT_USAGE)
    try:
        files = export_claude_eval(archive, tools=_tool_declarations(tools), case_name=case_name)
    except ClaudeEvalError as error:
        # The operator's options are a usage error; the same recording exports with others.
        raise CliError(f"{error.code}: {error}",
                       EXIT_USAGE if error.code in OPERATOR_INPUT_CODES else EXIT_UNPROJECTABLE)
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise CliError(f"{out} exists and is not an empty directory", EXIT_USAGE)
    write_export(files, out)
    provenance = json.loads(files[f"{case_name}/anvil-export.json"])
    command = ["claude", "plugin", "eval", "<plugin dir>", "--eval-dir", "<eval dir below it>",
               "--trust-plugin", "--no-publish", "--mocks", "record", "--ablation", "none"]
    if provenance["scaffold"]:
        command.append("--scaffold")
    if provenance["allow_tools"]:
        command += ["--allow-tools", *provenance["allow_tools"]]
    _emit({"out": str(out), "files": sorted(files), "run_id": provenance["run_id"],
           "export_version": provenance["export_version"], "claude_code": provenance["claude_code"],
           "command": command})


corpus_app = typer.Typer(
    help="Review recorded runs and add approved ones to a corpus. Nothing executes.",
    no_args_is_help=True,
)
app.add_typer(corpus_app, name="corpus")

_RECORDER_DIR = typer.Option(None, "--recorder-dir",
                             help="Local recorder storage. Defaults to ANVIL_RECORDER_DIR.")
_CORPUS_API = typer.Option(None, "--api", help="Base URL of the Anvil API, to fetch the run by ID.")
_CORPUS_PROJECT = typer.Option(None, "--project", help="Project id, required with --api.")
_REPO = typer.Option(None, "--repo", help="Repository whose scripts/verify.sh secret scan applies.")
_CORPUS_REPO = typer.Option(None, "--repo", help="Required. The repository the corpus goes into: its "
                                                 "scripts/verify.sh, .anvil-corpus-deny and fixtures/corpus/v1 "
                                                 "are used.")
_DENY = typer.Option(None, "--deny", help="Deny list. Defaults to .anvil-corpus-deny at the repository root.")
#: The corpus folder ``anvil corpus add`` writes to, under ``--repo``, unless ``--corpus`` names another.
DEFAULT_CORPUS = pathlib.Path("fixtures") / "corpus" / "v1"
_REPO_HELP = "pass --repo with the Anvil checkout whose scripts/verify.sh secret scan applies"


def _corpus_archive(run: str, recorder_dir: pathlib.Path | None, api: str | None,
                    project: str | None, token: str | None, timeout: float) -> bytes:
    """A run's recording archive: from a server, an archive file, or local recorder storage."""
    from .bundles import MAX_BUNDLE

    if api is not None:
        if not project:
            raise CliError("--api requires --project", EXIT_USAGE)
        if not _http_url(api):
            raise CliError("--api must be an http or https URL", EXIT_USAGE)
        try:
            run_id, project_id = str(uuid.UUID(run)), str(uuid.UUID(project))
        except ValueError:
            raise CliError("With --api, RUN and --project must be ids", EXIT_USAGE)
        base = f"{api.rstrip('/')}/v1"
        described = _object(_send("GET", f"{base}/runs/{run_id}?project_id={project_id}", token, timeout)[1])
        recording_id = described.get("recording_id")
        try:
            recording_id = str(uuid.UUID(recording_id))
        except (TypeError, ValueError, AttributeError):
            raise CliError(f"Run {run_id} has no sealed recording", EXIT_API)
        url = f"{base}/projects/{project_id}/recordings/{recording_id}/archive"
        request = urllib.request.Request(url, method="GET")
        request.add_header("Accept", "application/vnd.anvil.archive+zip")
        if token:
            request.add_header("Authorization", f"Bearer {token}")
        failed, _, data = _exchange(request, timeout, MAX_BUNDLE + 1)
        if failed is not None:
            raise CliError(f"API returned {failed} for GET {urllib.parse.urlparse(url).path}", EXIT_API)
        return data
    path = pathlib.Path(run)
    if not path.is_file():
        directory = recorder_dir or os.environ.get("ANVIL_RECORDER_DIR")
        try:
            name = str(uuid.UUID(run))
        except ValueError:
            name = None
        if directory and name == run:
            path = pathlib.Path(directory) / f"{run}.anvil"
        if not path.is_file():
            raise CliError(f"{run} is not an archive file or a run in ANVIL_RECORDER_DIR; "
                           "fetch a server's run with --api and --project", EXIT_USAGE)
    try:
        return path.read_bytes()
    except OSError as error:
        raise CliError(f"Cannot read {path}: {error.strerror or error}", EXIT_USAGE)


def _corpus_content(run: str, archive: bytes):
    from .corpus import load_content

    content = load_content(archive)
    try:
        named = str(uuid.UUID(run)) == run
    except ValueError:
        named = False
    if named and content["recording"]["run_id"] != run:
        raise CliError(f"The archive found for {run} holds another run", EXIT_USAGE)
    return content


def _repository(repo: pathlib.Path | None, start: pathlib.Path) -> pathlib.Path:
    """``--repo``, else the checkout this package runs from; never the nearest ``verify.sh``.

    ``start`` is ignored: a ``scripts/verify.sh`` above the current folder may
    belong to another project.
    """
    from .corpus import SECRET_SCAN, package_repository

    found = repo if repo is not None else package_repository()
    if found is None or not (found / SECRET_SCAN).is_file():
        raise CliError(f"Cannot find the repository secret scan ({SECRET_SCAN}); {_REPO_HELP}",
                       EXIT_USAGE)
    return found


def _corpus_repository(repo: pathlib.Path | None) -> pathlib.Path:
    """``--repo``, required: the repository the corpus goes into.

    Its ``.anvil-corpus-deny``, ``scripts/verify.sh`` and corpus folder are
    used. There is no fallback to the current folder or to the checkout this
    package runs from: either may be another clone, whose deny list would be
    silently not the user's.
    """
    from .corpus import SECRET_SCAN

    if repo is None:
        raise CliError("--repo is required: the repository the corpus goes into, whose "
                       f".anvil-corpus-deny, {SECRET_SCAN} and {DEFAULT_CORPUS} are used", EXIT_USAGE)
    if not (repo / SECRET_SCAN).is_file():
        raise CliError(f"--repo {repo} has no {SECRET_SCAN}: name the repository the corpus goes into",
                       EXIT_USAGE)
    return repo


def _refusals(function):
    """Report a corpus refusal as ``error: <code>: <reason>`` with exit 4."""
    import functools

    @functools.wraps(function)
    def wrapper(*args, **kwargs):
        from .corpus import EXIT_REFUSED, CorpusRefused

        try:
            return function(*args, **kwargs)
        except CorpusRefused as error:
            raise CliError(f"{error.code}: {error}", EXIT_REFUSED)
    return wrapper


@corpus_app.command("review")
@_refusals
def corpus_review_command(
    run: str = typer.Argument(..., help="A .anvil archive, or a run id in local storage or (with --api) on a server."),
    out: pathlib.Path = typer.Option(..., "--out", help="Folder for the review file. Keep it out of the repository."),
    recorder_dir: pathlib.Path = _RECORDER_DIR,
    api: str = _CORPUS_API,
    project: str = _CORPUS_PROJECT,
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    repo: pathlib.Path = _CORPUS_REPO,
    deny: pathlib.Path = _DENY,
) -> None:
    """Write a review of everything `anvil corpus add` would commit for a sealed run."""
    import stat

    from .corpus import REVIEW_SUFFIX, content_hash, inspect, load_deny, render_review, secret_pattern

    root = _corpus_repository(repo)
    secrets, deny_list = secret_pattern(root), load_deny(deny, root)
    content = _corpus_content(run, _corpus_archive(run, recorder_dir, api, project,
                                                   _token_or_env(token), timeout))
    text = render_review(content, secrets=secrets, deny=deny_list)
    findings = inspect(content, secrets=secrets, deny=deny_list)
    run_id, digest = content["recording"]["run_id"], content_hash(content)
    out.mkdir(parents=True, exist_ok=True)
    target = out / f"{run_id}{REVIEW_SUFFIX}"
    # Never through a symlink, never into anything but a regular file, and
    # private even when an earlier review left the file with other permissions.
    try:
        descriptor = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600)
    except OSError as error:
        raise CliError(f"Cannot write {target}: {error.strerror or error}", EXIT_USAGE)
    with os.fdopen(descriptor, "wb") as handle:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise CliError(f"Cannot write {target}: not a regular file", EXIT_USAGE)
        os.fchmod(descriptor, 0o600)
        os.ftruncate(descriptor, 0)
        handle.write(text.encode())
    opaque = (f" --allow-opaque {run_id}" if findings.opaque else "")
    _emit({"review": str(target), "run_id": run_id, "content_sha256": digest,
           "secret_scan_matches": len(findings.secrets), "deny_list_matches": len(findings.deny),
           "redactions": len(findings.redacted), "unreadable": len(findings.opaque),
           "approve": f"anvil corpus add {run} --review {out} --repo {root} "
                      f"--approve {run_id}:{digest}{opaque}"})


@corpus_app.command("add")
@_refusals
def corpus_add_command(
    run: str = typer.Argument(..., help="The run, given as it was to `anvil corpus review`."),
    review: pathlib.Path = typer.Option(..., "--review", help="The folder `anvil corpus review` wrote to."),
    corpus_dir: pathlib.Path = typer.Option(None, "--corpus", help="Corpus folder inside --repo. "
                                                                    "Defaults to fixtures/corpus/v1 there."),
    approve: str = typer.Option(None, "--approve", help="RUN_ID:CONTENT_SHA256, from the review file."),
    approver: str = typer.Option(None, "--approver", help="Who approves, committed publicly with the entry. "
                                                          "Defaults to the git author."),
    allow_opaque: str = typer.Option(None, "--allow-opaque", metavar="RUN_ID",
                                     help="Export a run whose review flags unreadable content, after "
                                          "reviewing it by hand. Must name the run."),
    recorder_dir: pathlib.Path = _RECORDER_DIR,
    api: str = _CORPUS_API,
    project: str = _CORPUS_PROJECT,
    token: str = _TOKEN,
    timeout: float = _TIMEOUT,
    repo: pathlib.Path = _CORPUS_REPO,
    deny: pathlib.Path = _DENY,
) -> None:
    """Export an approved, reviewed run to the corpus. Exports nothing without --approve."""
    from .corpus import REVIEW_SUFFIX, build_entry, git_author, load_deny, secret_pattern, write_entry

    root = _corpus_repository(repo)
    if corpus_dir is None:
        corpus_dir = root / DEFAULT_CORPUS
    elif not corpus_dir.resolve().is_relative_to(root.resolve()):
        raise CliError("--corpus must be inside --repo: the deny list and secret scan are that "
                       "repository's", EXIT_USAGE)
    secrets, deny_list = secret_pattern(root), load_deny(deny, root)
    if approver is not None and (not approver.strip() or not approver.isprintable()):
        raise CliError("--approver must be one line of printable text", EXIT_USAGE)
    archive = _corpus_archive(run, recorder_dir, api, project, _token_or_env(token), timeout)
    run_id = _corpus_content(run, archive)["recording"]["run_id"]
    review_file = review / f"{run_id}{REVIEW_SUFFIX}"
    try:
        review_bytes = review_file.read_bytes() if review_file.is_file() else None
    except OSError as error:
        raise CliError(f"Cannot read {review_file}: {error.strerror or error}", EXIT_USAGE)
    existing = corpus_dir
    while not existing.exists() and existing != existing.parent:
        existing = existing.parent
    who = approver if approver is not None else git_author(existing)
    run_id, files = build_entry(archive, approval=approve, review=review_bytes,
                                secrets=secrets, deny=deny_list, approver=who, allow_opaque=allow_opaque)
    target = write_entry(corpus_dir, run_id, files)
    _emit({"entry": str(target), "run_id": run_id, "files": sorted(files)})


@corpus_app.command("verify")
@_refusals
def corpus_verify_command(
    corpus_dir: pathlib.Path = typer.Argument(..., help="Corpus folder."),
    repo: pathlib.Path = _REPO,
) -> None:
    """Check every entry's canonical hashes and approval, and the secret scan, over a corpus folder."""
    from .corpus import EXIT_REFUSED, secret_pattern, verify_corpus

    secrets = secret_pattern(_repository(repo, corpus_dir))
    try:
        verified = verify_corpus(corpus_dir)
    except ValueError as error:
        raise CliError(f"corpus does not verify: {error}", EXIT_REFUSED)
    for path in sorted(corpus_dir.rglob("*")):
        if path.is_file():
            try:
                text = path.read_text()
            except (OSError, UnicodeDecodeError):
                continue
            if secrets.search(text):
                raise CliError(f"secret_scan_match: {path} matches the repository secret scan",
                               EXIT_REFUSED)
    _emit({"corpus": str(corpus_dir), "verified": verified})


def _click_modules() -> tuple[Any, ...]:
    """Return every Click implementation whose exceptions Typer might raise.

    Typer >= 0.27 vendors Click as ``typer._click`` and raises *its* exception
    classes, but a standalone ``click`` may also be installed (uvicorn pulls
    one in). The two define distinct classes with identical names, so catching
    only one silently misses the other.
    """
    modules = []
    try:
        from typer import _click  # type: ignore[attr-defined]

        modules.append(_click)
    except ImportError:  # pragma: no cover - older Typer layout
        pass
    try:
        import click  # type: ignore[import-not-found]

        modules.append(click)
    except ModuleNotFoundError:  # pragma: no cover - Typer vendors Click
        pass
    return tuple(modules)


def click_exceptions() -> tuple[type[BaseException], ...]:
    """Return Click's exit and usage exceptions, tolerating layout drift."""
    found: list[type[BaseException]] = []
    for module in _click_modules():
        namespace = getattr(module, "exceptions", module)
        for name in ("Exit", "Abort", "UsageError", "ClickException"):
            candidate = getattr(namespace, name, None) or getattr(module, name, None)
            if (
                isinstance(candidate, type)
                and issubclass(candidate, BaseException)
                and candidate not in found
            ):
                found.append(candidate)
    return tuple(found) or (Exception,)


def _exit_code_of(error: BaseException) -> int | None:
    """Return the exit code Click attached to a control-flow exception."""
    code = getattr(error, "exit_code", None)
    return int(code) if isinstance(code, int) else None


def main(argv: list[str] | None = None) -> int:
    """Entry point returning an exit code rather than raising."""
    arguments = sys.argv[1:] if argv is None else argv
    # Exit 1 is a failed gate for ``anvil test``, so its usage errors are
    # invalid input (2) rather than the usual usage error.
    usage = EXIT_INVALID if arguments[:1] == ["test"] else EXIT_USAGE
    try:
        # Click returns, rather than raises, an explicit exit code when it is
        # not in standalone mode.
        code = app(args=arguments, standalone_mode=False)
    except CliError as error:
        typer.echo(f"error: {error}", err=True)
        return error.code
    except KeyboardInterrupt:  # pragma: no cover - operator action
        typer.echo("error: interrupted", err=True)
        return EXIT_INTERRUPTED
    except BrokenPipeError:  # pragma: no cover - downstream closed the pipe
        return 0
    except typer.Exit as exit_signal:
        return int(exit_signal.exit_code)
    except typer.Abort:  # pragma: no cover - operator action
        return EXIT_INTERRUPTED
    except click_exceptions() as error:  # type: ignore[misc]
        # ``--help`` and ``no_args_is_help`` arrive here as control flow rather
        # than failure: Click has already written the help text, so report
        # success instead of echoing a spurious error line.
        if type(error).__name__ == "NoArgsIsHelpError":
            # Click uses exit code 2 here, which this CLI reserves for an
            # unprojectable recording. Report it as a usage error instead.
            return usage
        if type(error).__name__ == "Exit":
            code = _exit_code_of(error)
            return code if code is not None else 0
        if type(error).__name__ == "Abort":  # pragma: no cover - operator action
            return EXIT_INTERRUPTED
        message = getattr(error, "format_message", lambda: str(error))()
        typer.echo(f"error: {message}", err=True)
        return usage
    return code if type(code) is int else 0


if __name__ == "__main__":  # pragma: no cover - module entry point
    raise SystemExit(main())
