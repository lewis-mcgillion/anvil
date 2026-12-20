"""``anvil corpus review`` and ``anvil corpus add`` (#467).

A recorded session reaches a committed corpus only through a review file the
user read and an approval naming the run and its content hash. These tests use
the pinned Claude Code recording from ``claude_eval/recording.anvil`` (recorded
by the recorder's own hooks and uploader) and resealed edits of it.

Credentials planted below are assembled at run time, so this file never
matches the repository secret scan itself.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import http.server
import io
import json
import os
import random
import re
import shutil
import subprocess
import threading
import time
import unicodedata
from pathlib import Path
from types import SimpleNamespace

import pytest

from anvil_server import corpus
from anvil_server.bundles import (export_bundle, import_bundle, sealed_summary,
                                  validate_recording_archive)
from anvil_server.canonical import canonical_hash
from anvil_server.events import Event
from anvil_server.identifiers import new_uuid7
from anvil_server.policy import enforce
from anvil_server.sealing import seal

ROOT = Path(__file__).resolve().parents[2]
PINNED = Path(__file__).resolve().parent / "claude_eval" / "recording.anvil"
PROJECT = "0199b167-0000-7000-8000-0000000000c1"
# Assembled so the source never matches the scan: a fine-grained GitHub token
# shape, which the server's capture policy does not redact but the scan finds.
PLANTED = "github" + "_pat_" + "Q7xZ" * 16
APPROVER = "Test Reviewer <reviewer@example.invalid>"


# Helpers


def pinned_events() -> list[dict]:
    manifest, _ = import_bundle(PINNED.read_bytes())
    return json.loads(json.dumps(manifest["recording"]["events"]))


def reseal(events: list[dict], recording_id: str | None = None) -> bytes:
    """Seal edited events as the server seals them (see test_claude_eval.reseal)."""
    run = events[0]["run_id"]
    parsed = []
    for sequence, item in enumerate(events):
        stored, _ = enforce(item["type"], item["payload"])
        parsed.append(Event.model_validate({**item, "sequence": sequence, "payload": stored,
                                            "replay_safe": stored.get("replay_safe", False)}))
    manifest = seal(run, PROJECT, sealed_summary(parsed, "2"),
                    [{"stream_id": str(parsed[0].stream_id), "terminal": True}], [],
                    False, schema_version="2")
    manifest["artifacts"] = []
    dumped = [event.model_dump(mode="json") for event in parsed]

    def digest(value):
        return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"),
                                         ensure_ascii=False).encode()).hexdigest()

    return export_bundle(recording_id or str(new_uuid7()), {}, {
        "schema_version": "1", "run_id": run, "manifest": manifest, "events": dumped,
        "manifest_sha256": digest(manifest), "events_sha256": digest(dumped)})


def edited(change, recording_id: str | None = None) -> bytes:
    events = pinned_events()
    change(events)
    return reseal(events, recording_id)


def with_bash_output(text: str):
    def change(events):
        completed = next(event for event in events if event["type"] == "tool.completed"
                         and event["payload"]["tool_name"] == "Write")
        completed["payload"]["result"]["stdout"] = text
    return change


def leaves(value, path=()):
    if isinstance(value, dict) and value:
        for key, child in value.items():
            yield from leaves(child, (*path, key))
    elif isinstance(value, list) and value:
        for index, child in enumerate(value):
            yield from leaves(child, (*path, index))
    else:
        yield path, value


@pytest.fixture
def secrets_pattern():
    return corpus.secret_pattern(ROOT)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    """A repository root holding verify.sh's secret scan, a corpus and a review folder."""
    repo = tmp_path / "repo"
    (repo / "scripts").mkdir(parents=True)
    shutil.copy(ROOT / "scripts" / "verify.sh", repo / "scripts" / "verify.sh")
    monkeypatch.setattr(corpus, "_now", lambda: "2026-12-17T12:00:00Z")
    monkeypatch.delenv("ANVIL_RECORDER_DIR", raising=False)
    monkeypatch.delenv("ANVIL_TOKEN", raising=False)
    return SimpleNamespace(repo=repo, corpus=repo / "fixtures" / "corpus" / "v1",
                           reviews=tmp_path / "reviews", root=tmp_path)


def anvil(*arguments: str) -> SimpleNamespace:
    from anvil_server.cli import main

    stdout, stderr = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
        code = main(list(arguments))
    return SimpleNamespace(returncode=code, stdout=stdout.getvalue(), stderr=stderr.getvalue())


def write_archive(directory: Path, data: bytes, name: str | None = None) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    run_id = import_bundle(data)[0]["recording"]["run_id"]
    path = directory / (name or f"{run_id}.anvil")
    path.write_bytes(data)
    return path


def review(ws, source: str, *extra: str) -> SimpleNamespace:
    result = anvil("corpus", "review", source, "--out", str(ws.reviews), "--repo", str(ws.repo), *extra)
    return result


def add(ws, source: str, *extra: str, approve: str | None = None) -> SimpleNamespace:
    approval = () if approve is None else ("--approve", approve)
    return anvil("corpus", "add", source, "--review", str(ws.reviews), "--corpus", str(ws.corpus),
                 "--repo", str(ws.repo), *approval, *extra)


def approval_of(ws, run_id: str) -> str:
    text = (ws.reviews / f"{run_id}.review.txt").read_text()
    match = re.search(r"--approve (\S+:[0-9a-f]{64})", text)
    assert match, "the review names the approval to give"
    return match.group(1)


def run_id_of(data: bytes) -> str:
    return import_bundle(data)[0]["recording"]["run_id"]


def assert_nothing_exported(ws):
    assert not ws.corpus.exists() or not any(ws.corpus.iterdir())


# The secret scan is the repository's own


def test_secret_pattern_is_the_one_verify_sh_runs():
    shell = subprocess.run(["bash", "-c", 'eval "$(grep -E "^pattern=" scripts/verify.sh)"; printf %s "$pattern"'],
                           cwd=ROOT, capture_output=True, text=True, check=True).stdout
    assert shell
    assert corpus.secret_pattern(ROOT).pattern == shell


def test_secret_pattern_is_not_found_without_the_repository_script(tmp_path):
    with pytest.raises(corpus.CorpusRefused) as error:
        corpus.secret_pattern(tmp_path)
    assert error.value.code == "secret_scan_unavailable"


def test_find_repository_walks_up_to_the_secret_scan(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts" / "verify.sh").write_text("pattern='x'\n")
    assert corpus.find_repository(tmp_path / "a" / "b") == tmp_path


# Review and export equivalence


def random_value(rng: random.Random, depth: int = 0):
    alphabet = ["a", "Z", " ", "\n", "\t", "`", "```", "\"", "\\", "/", "~", "é", "\u202e",
                "\u2028", "\r", "\x00", "[REDACTED]", "- [", "] = ", "text (2 lines):", "0", "😀"]
    kind = rng.randrange(9 if depth < 4 else 5)
    if kind == 0:
        return None
    if kind == 1:
        return rng.choice([True, False])
    if kind == 2:
        return rng.choice([0, -1, 2**53 - 1, 7, rng.randrange(-10**6, 10**6)])
    if kind == 3:
        return rng.choice([0.5, -1.25, 1e-7, 3.0e21, rng.random()])
    if kind == 4:
        return "".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 8)))
    if kind in (5, 6):
        return {"".join(rng.choice(alphabet) for _ in range(rng.randrange(0, 4))): random_value(rng, depth + 1)
                for _ in range(rng.randrange(0, 4))}
    return [random_value(rng, depth + 1) for _ in range(rng.randrange(0, 4))]


def test_review_determines_the_export_for_random_content(secrets_pattern):
    rng = random.Random(467)
    for _ in range(400):
        content = {"recording_id": str(new_uuid7()),
                   "recording": {"run_id": str(new_uuid7()), "events": [
                       {"type": "tool.completed", "payload": random_value(rng)} for _ in range(rng.randrange(0, 3))],
                       "extra": random_value(rng)}}
        text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
        parsed, digest = corpus.parse_review(text)
        assert parsed == content
        assert digest == corpus.content_hash(content)
        # Every leaf the export holds is a line of the review.
        for path, value in leaves(content):
            assert corpus.render_path(path) in text


def test_review_of_the_pinned_session_determines_its_export(secrets_pattern):
    content = corpus.load_content(PINNED.read_bytes())
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    assert corpus.parse_review(text) == (content, corpus.content_hash(content))
    assert "/tmp/tmpl4wf5ydp/work/notes.txt" in text


def test_a_review_with_any_line_changed_or_removed_does_not_parse_to_the_content(secrets_pattern):
    content = corpus.load_content(PINNED.read_bytes())
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    lines = text.split("\n")
    leaf_lines = [index for index, line in enumerate(lines) if line.startswith('- [')]
    for index in leaf_lines[::7]:
        dropped = "\n".join(lines[:index] + lines[index + 1:])
        try:
            parsed, _ = corpus.parse_review(dropped)
        except corpus.CorpusRefused:
            continue
        assert parsed != content


def test_review_escapes_characters_that_could_hide_content(secrets_pattern):
    content = {"recording_id": "r", "recording": {"note": "safe\u202e\u2066txt\u200b\nnext"}}
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    for character in "\u202e\u2066\u200b":
        assert character not in text
    assert "\\u202e" in text
    assert corpus.parse_review(text)[0] == content


def test_review_marks_redactions_and_lists_them(secrets_pattern):
    def change(events):
        completed = next(event for event in events if event["type"] == "tool.completed"
                         and event["payload"]["tool_name"] == "Write")
        completed["payload"]["result"]["note"] = "DB_PASSWORD=[REDACTED]"
        completed["payload"]["redactions"] = ["/result/note"]
    content = corpus.load_content(edited(change))
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    marked = [line for line in text.split("\n") if '"note"]' in line and " = " in line]
    assert marked and all("[redacted]" in line for line in marked)
    findings = text.split("## Everything that would be committed")[0]
    assert "## Redactions (1)" in findings
    assert '"result", "note"' in findings


def test_review_summarises_files_hosts_and_paths(secrets_pattern):
    def change(events):
        completed = next(event for event in events if event["type"] == "tool.completed"
                         and event["payload"]["tool_name"] == "Write")
        completed["payload"]["result"]["stdout"] = ("fetched https://api.example.org/v2/items and "
                                                    "wrote /home/someone/project/out.txt for ops@example.net")
    content = corpus.load_content(edited(change))
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    summary = text.split("## Everything that would be committed")[0]
    files = summary.split("### Files touched")[1].split("###")[0]
    assert "`notes.txt`" in files and "`summary.txt`" in files
    assert "`/tmp/tmpl4wf5ydp/work/notes.txt`" in files
    hosts = summary.split("### Hosts mentioned")[1].split("###")[0]
    assert "`api.example.org`" in hosts and "`example.net`" in hosts
    assert "`/home/someone/project/out.txt`" in summary.split("### Paths mentioned")[1]
    assert "`ops@example.net`" in summary.split("### Email addresses mentioned")[1]


# Refusals


def test_add_refuses_an_unapproved_run(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    assert review(workspace, str(source)).returncode == 0
    result = add(workspace, str(source))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "not_approved" in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_an_approval_naming_another_run_or_hash(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    run_id, digest = approval_of(workspace, run_id_of(PINNED.read_bytes())).split(":")
    for approval in (f"{new_uuid7()}:{digest}", f"{run_id}:{'0' * 64}", digest, f"{run_id}:", "yes"):
        result = add(workspace, str(source), "--approver", APPROVER, approve=approval)
        assert result.returncode == corpus.EXIT_REFUSED, approval
        assert "not_approved" in result.stderr or "changed_since_review" in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_a_run_that_was_never_reviewed(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    content = corpus.load_content(PINNED.read_bytes())
    approval = f"{content['recording']['run_id']}:{corpus.content_hash(content)}"
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval)
    assert result.returncode == corpus.EXIT_REFUSED
    assert "not_reviewed" in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_a_run_changed_since_review(workspace):
    original = PINNED.read_bytes()
    source = write_archive(workspace.root / "runs", original)
    review(workspace, str(source))
    approval = approval_of(workspace, run_id_of(original))
    # The same run, sealed again with one tool result changed.
    source.write_bytes(edited(with_bash_output("a different result")))
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval)
    assert result.returncode == corpus.EXIT_REFUSED
    assert "changed_since_review" in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_a_review_file_edited_after_review(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    run_id = run_id_of(PINNED.read_bytes())
    approval = approval_of(workspace, run_id)
    path = workspace.reviews / f"{run_id}.review.txt"
    path.write_text(path.read_text().replace("hello world", "hello there"))
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval)
    assert result.returncode == corpus.EXIT_REFUSED
    assert "changed_since_review" in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_a_run_with_a_secret_scan_match(workspace):
    data = edited(with_bash_output(f"cloned with {PLANTED}"))
    source = write_archive(workspace.root / "runs", data)
    assert review(workspace, str(source)).returncode == 0
    text = (workspace.reviews / f"{run_id_of(data)}.review.txt").read_text()
    assert "## Secret-scan matches (1)" in text
    assert "[secret-scan]" in text
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id_of(data)))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "secret_scan_match" in result.stderr
    assert PLANTED not in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_a_run_with_a_deny_list_word_or_path(workspace):
    cases = [("# employer\nACME Corp\n", "wrote notes for acme corp"),
             ("**/clients/*\n", "see /srv/clients/initech/plan.md")]
    for deny, output in cases:
        (workspace.repo / ".anvil-corpus-deny").write_text(deny)
        data = edited(with_bash_output(output))
        source = write_archive(workspace.root / "runs", data)
        assert review(workspace, str(source)).returncode == 0
        text = (workspace.reviews / f"{run_id_of(data)}.review.txt").read_text()
        assert "## Deny-list matches (1)" in text
        assert "[deny-list]" in text
        result = add(workspace, str(source), "--approver", APPROVER,
                     approve=approval_of(workspace, run_id_of(data)))
        assert result.returncode == corpus.EXIT_REFUSED
        assert "deny_list_match" in result.stderr
        assert_nothing_exported(workspace)


def test_add_refuses_a_deny_list_word_added_after_review(workspace):
    data = edited(with_bash_output("notes for Initech"))
    source = write_archive(workspace.root / "runs", data)
    review(workspace, str(source))
    (workspace.repo / ".anvil-corpus-deny").write_text("initech\n")
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id_of(data)))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "deny_list_match" in result.stderr
    assert_nothing_exported(workspace)


def test_add_refuses_a_deny_list_term_in_the_approver(workspace):
    (workspace.repo / ".anvil-corpus-deny").write_text("initech\n")
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    result = add(workspace, str(source), "--approver", "Me <me@initech.example>",
                 approve=approval_of(workspace, run_id_of(PINNED.read_bytes())))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "deny_list_match" in result.stderr
    assert_nothing_exported(workspace)


def test_deny_list_parsing():
    deny = corpus.DenyList.parse("# comment\n\n  Initech  \nsecret-project/*\n*.internal\n")
    assert deny.words == ("initech",)
    assert deny.globs == ("secret-project/*", "*.internal")
    assert deny.word_hits("Working at INITECH today") == ["initech"]
    assert deny.word_hits("nothing here") == []
    assert deny.glob_hits("secret-project/plan.md") == ["secret-project/*"]
    assert deny.glob_hits("db.internal") == ["*.internal"]
    assert deny.glob_hits("notes.txt") == []


def test_add_refuses_a_run_already_in_the_corpus(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    approval = approval_of(workspace, run_id_of(PINNED.read_bytes()))
    assert add(workspace, str(source), "--approver", APPROVER, approve=approval).returncode == 0
    entry = workspace.corpus / run_id_of(PINNED.read_bytes())
    before = {path.name: path.read_bytes() for path in entry.iterdir()}
    again = add(workspace, str(source), "--approver", "Someone Else", approve=approval)
    assert again.returncode == corpus.EXIT_REFUSED
    assert "already_in_corpus" in again.stderr
    assert {path.name: path.read_bytes() for path in entry.iterdir()} == before


def test_add_refuses_without_an_approver(workspace, monkeypatch):
    for name in ("GIT_AUTHOR_NAME", "GIT_AUTHOR_EMAIL"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(workspace.root / "empty-gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.chdir(workspace.root)
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    result = add(workspace, str(source), approve=approval_of(workspace, run_id_of(PINNED.read_bytes())))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "no_approver" in result.stderr
    assert_nothing_exported(workspace)


def test_add_records_the_git_author_as_approver(workspace, monkeypatch):
    config = workspace.root / "gitconfig"
    config.write_text("[user]\n\tname = Config Name\n\temail = config@example.invalid\n")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_AUTHOR_NAME", "Env Author")
    monkeypatch.delenv("GIT_AUTHOR_EMAIL", raising=False)
    monkeypatch.chdir(workspace.root)
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    result = add(workspace, str(source), approve=approval_of(workspace, run_id_of(PINNED.read_bytes())))
    assert result.returncode == 0, result.stderr
    entry = json.loads((workspace.corpus / run_id_of(PINNED.read_bytes()) / "recording.json").read_text())
    assert entry["approval"]["approver"] == "Env Author <config@example.invalid>"


def test_add_refuses_a_run_with_artifacts(workspace, secrets_pattern):
    manifest, _ = import_bundle(PINNED.read_bytes())
    recording = manifest["recording"]
    data = export_bundle(manifest["recording_id"], {"extra.bin": b"payload"}, recording)
    with pytest.raises(corpus.CorpusRefused) as error:
        corpus.load_content(data)
    assert error.value.code == "invalid_recording"


def test_review_refuses_a_tampered_archive(workspace):
    manifest, _ = import_bundle(PINNED.read_bytes())
    recording = manifest["recording"]
    recording["events"][2]["payload"]["content"] = "tampered"
    source = write_archive(workspace.root / "runs", export_bundle(manifest["recording_id"], {}, recording))
    result = review(workspace, str(source))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "invalid_recording" in result.stderr


# Sources: an archive file, local recorder storage, a server


def test_review_reads_a_run_id_from_local_recorder_storage(workspace, monkeypatch):
    storage = workspace.root / "recorder"
    write_archive(storage, PINNED.read_bytes())
    monkeypatch.setenv("ANVIL_RECORDER_DIR", str(storage))
    run_id = run_id_of(PINNED.read_bytes())
    result = review(workspace, run_id)
    assert result.returncode == 0, result.stderr
    assert (workspace.reviews / f"{run_id}.review.txt").is_file()


def test_review_refuses_an_unknown_run_id(workspace, monkeypatch):
    monkeypatch.setenv("ANVIL_RECORDER_DIR", str(workspace.root))
    result = review(workspace, str(new_uuid7()))
    assert result.returncode == 1
    assert not workspace.reviews.exists()


class FakeAnvil(http.server.BaseHTTPRequestHandler):
    archive: bytes = b""
    recording_id: str = ""
    run_id: str = ""
    requests: list = []

    def do_GET(self):  # noqa: N802 - http.server API
        type(self).requests.append((self.path, self.headers.get("Authorization")))
        if self.path == f"/v1/runs/{self.run_id}?project_id={PROJECT}":
            body, kind = json.dumps({"id": self.run_id, "recording_id": self.recording_id}).encode(), "application/json"
        elif self.path == f"/v1/projects/{PROJECT}/recordings/{self.recording_id}/archive":
            body, kind = self.archive, "application/vnd.anvil.archive+zip"
        else:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def fake_anvil():
    data = PINNED.read_bytes()
    manifest, _ = import_bundle(data)
    FakeAnvil.archive, FakeAnvil.recording_id = data, manifest["recording_id"]
    FakeAnvil.run_id, FakeAnvil.requests = manifest["recording"]["run_id"], []
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), FakeAnvil)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_review_and_add_fetch_a_run_from_a_server(workspace, fake_anvil):
    run_id = FakeAnvil.run_id
    server = ("--api", fake_anvil, "--project", PROJECT, "--token", "read-key")
    assert review(workspace, run_id, *server).returncode == 0
    result = add(workspace, run_id, *server, "--approver", APPROVER, approve=approval_of(workspace, run_id))
    assert result.returncode == 0, result.stderr
    assert (workspace.corpus / run_id / "recording.json").is_file()
    assert all(token == "Bearer read-key" for _, token in FakeAnvil.requests)


# End to end: recorded session to an approved, verified corpus entry


def run_repository_secret_scan(tree: Path) -> subprocess.CompletedProcess:
    """Run the secrets step of scripts/verify.sh, unchanged, over a git repository."""
    script = (ROOT / "scripts" / "verify.sh").read_text()
    step = script.split('echo "== secrets"\n', 1)[1].split('echo "verify: ok"', 1)[0]
    subprocess.run(["git", "init", "-q", str(tree)], check=True)
    subprocess.run(["git", "-C", str(tree), "add", "-A"], check=True)
    return subprocess.run(["bash", "-c", "set -euo pipefail\n" + step], cwd=tree,
                          capture_output=True, text=True)


def test_recorded_session_to_approved_corpus_entry(workspace):
    data = PINNED.read_bytes()
    run_id = run_id_of(data)
    source = write_archive(workspace.root / "recorder", data)

    reviewed = review(workspace, str(source))
    assert reviewed.returncode == 0, reviewed.stderr
    review_file = workspace.reviews / f"{run_id}.review.txt"
    text = review_file.read_text()
    approval = approval_of(workspace, run_id)
    assert approval in reviewed.stdout

    added = add(workspace, str(source), "--approver", APPROVER, approve=approval)
    assert added.returncode == 0, added.stderr
    entry_dir = workspace.corpus / run_id
    assert sorted(path.name for path in entry_dir.iterdir()) == ["manifest.json", "recording.json"]
    entry = json.loads((entry_dir / "recording.json").read_text())

    # Approval: who, when, and the hash the review showed.
    assert entry["approval"] == {"approver": APPROVER, "approved_at": "2026-12-17T12:00:00Z",
                                 "content_sha256": approval.split(":")[1],
                                 "review_sha256": hashlib.sha256(review_file.read_bytes()).hexdigest()}
    # The export is exactly what the review showed, and every exported field is in it.
    assert entry["content"] == corpus.parse_review(text)[0]
    for path, value in leaves(entry["content"]):
        assert corpus.render_path(path) in text

    # The exported content is the sealed recording, and still verifies as an archive.
    original = import_bundle(data)[0]
    assert entry["content"] == {"recording_id": original["recording_id"], "recording": original["recording"]}
    validate_recording_archive(export_bundle(entry["content"]["recording_id"], {}, entry["content"]["recording"]))

    # Canonical hashes, as the other fixtures carry them.
    manifest = json.loads((entry_dir / "manifest.json").read_text())
    assert manifest == {"manifest_version": "1", "canonicalization": "RFC8785",
                        "fixtures": [{"id": run_id, "file": "recording.json",
                                      "sha256": canonical_hash(entry)}]}
    assert corpus.verify_corpus(workspace.corpus) == [run_id]
    verified = anvil("corpus", "verify", str(workspace.corpus), "--repo", str(workspace.repo))
    assert verified.returncode == 0, verified.stderr

    # The repository secret scan passes on the corpus folder, and would catch a planted key.
    scanned = workspace.root / "scan"
    shutil.copytree(workspace.corpus, scanned / "corpus")
    result = run_repository_secret_scan(scanned)
    assert result.returncode == 0, result.stdout + result.stderr
    (scanned / "corpus" / "planted.txt").write_text(PLANTED + "\n")
    assert run_repository_secret_scan(scanned).returncode != 0


def test_verify_corpus_refuses_a_changed_entry(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    review(workspace, str(source))
    run_id = run_id_of(PINNED.read_bytes())
    assert add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id)).returncode == 0
    path = workspace.corpus / run_id / "recording.json"
    original = path.read_text()
    for before, after in (("hello world", "hello there"), (APPROVER, "Someone Else")):
        path.write_text(original.replace(before, after))
        with pytest.raises(ValueError):
            corpus.verify_corpus(workspace.corpus)
        assert anvil("corpus", "verify", str(workspace.corpus), "--repo", str(workspace.repo)).returncode != 0
    path.write_text(original)
    assert corpus.verify_corpus(workspace.corpus) == [run_id]


def test_the_committed_corpus_verifies():
    corpus.verify_corpus(ROOT / "fixtures" / "corpus" / "v1")


# Review fixes (#472): deny-list matching, plain-text review, unreadable content


def content_with(*values, files=()) -> dict:
    """Content whose single event holds ``values`` in free text and ``files`` in a checkpoint."""
    return {"recording_id": "0199b167-0000-7000-8000-000000000001",
            "recording": {"run_id": "0199b167-0000-7000-8000-000000000002", "events": [
                {"type": "tool.started", "payload": {"input": {"command": list(values)},
                                                     "state": {"files": [{"path": path} for path in files]}}}]}}


def deny_hits(deny: str, *values, files=()) -> list:
    findings = corpus.inspect(content_with(*values, files=files), secrets=corpus.secret_pattern(ROOT),
                              deny=corpus.DenyList.parse(deny))
    return findings.deny


@pytest.mark.parametrize("deny, values, files", [
    ("**/clients/*", (), ("clients/plan.md",)),
    ("**/clients/*", ("cat clients/plan.md",), ()),
    ("**/clients/*", ('cat "clients/plan.md" | head',), ()),
    ("**/clients/*", ("less 'work/clients/plan.md'",), ()),
    ("**/clients/*", ("--file=clients/plan.md",), ()),
    ("*.internal", ("curl https://db.internal/api",), ()),
    ("*.internal", ("https://db.internal:5432/api",), ()),
    ("*.internal", ("ssh deploy@db.internal",), ()),
    ("acme-corp/", ("ls /srv/acme-corp/x",), ()),
    ("acme-corp/", (), ("/srv/acme-corp",)),
    ("/srv/acme-corp", ("cd /srv/acme-corp/x && ls",), ()),
    ("work/acme", ("see ./work/acme/notes.txt",), ()),
    ("work/acme", ("C:\\Users\\me\\work\\acme\\notes.txt",), ()),
    ("Client Files/*", (), ("Client Files/plan.md",)),
    ("**/Client Files/*", (), ("/Users/a/Client Files/plan.md",)),
    ("**/clients/*", (), ("CLIENTS/Plan.md",)),
])
def test_deny_globs_match_every_path_like_value(deny, values, files):
    assert deny_hits(deny, *values, files=files), (deny, values, files)


@pytest.mark.parametrize("deny, values, files", [
    ("**/clients/*", ("cat notes.txt",), ("notes.txt",)),
    ("*.internal", ("https://db.example.org/internal",), ()),
    ("acme-corp/", ("ls /srv/acme-corporate/x",), ()),
])
def test_deny_globs_do_not_match_unrelated_paths(deny, values, files):
    assert deny_hits(deny, *values, files=files) == []


def test_add_refuses_a_deny_glob_matching_the_working_tree_checkpoint(workspace):
    # The pinned session's first checkpoint lists the relative path notes.txt.
    (workspace.repo / ".anvil-corpus-deny").write_text("**/notes.*\n")
    data = PINNED.read_bytes()
    source = write_archive(workspace.root / "runs", data)
    assert review(workspace, str(source)).returncode == 0
    text = (workspace.reviews / f"{run_id_of(data)}.review.txt").read_text()
    assert "## Deny-list matches (0)" not in text
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id_of(data)))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "deny_list_match" in result.stderr
    assert_nothing_exported(workspace)


@pytest.mark.parametrize("deny, value", [
    ("Nestlé", "/Users/a/Nestle\u0301/plan.md"),
    ("Nestlé", json.dumps({"org": "Nestlé"})),
    ("Nestlé", json.dumps(json.dumps({"org": "Nestlé"}))),
    ("Nestle\u0301", "work for Nestlé"),
    ("acme", "Ａｃｍｅ Corp"),
    ("Ａｃｍｅ", "acme corp"),
    ("acme", "Ac\u200bme Corp"),
    ("acme", "%41cme"),
    ("**/nestlé/*", "/srv/Nestle\u0301/plan.md"),
])
def test_deny_words_and_globs_are_normalised(deny, value):
    assert deny_hits(deny, value), (deny, value)


def test_deny_word_in_a_key_or_the_written_entry_is_normalised():
    deny = corpus.DenyList.parse("Nestlé\n")
    assert deny.word_hits('{"org": "Nestl\\u00e9"}')
    assert deny.word_hits("ＮＥＳＴＬＥ\u0301")


def test_review_is_plain_text_and_shows_html_a_renderer_would_hide(workspace):
    hidden = "ok <!-- Acme Corp Q3 layoffs list --> done <details><summary>x</summary>secret plan</details>"
    data = edited(with_bash_output(hidden))
    source = write_archive(workspace.root / "runs", data)
    run_id = run_id_of(data)
    assert review(workspace, str(source)).returncode == 0
    assert not (workspace.reviews / f"{run_id}.review.md").exists()
    text = (workspace.reviews / f"{run_id}.review.txt").read_text()
    assert "<!-- Acme Corp Q3 layoffs list -->" in text
    assert "<details><summary>x</summary>secret plan</details>" in text
    assert "Markdown" not in text.split(corpus.CONTENT_HEADING)[0] or "not Markdown" in text


INVISIBLE_SAMPLES = (
    [chr(code) for code in range(0x110000)
     if unicodedata.category(chr(code)) in ("Cf", "Cc", "Zl", "Zp") and chr(code) not in "\n"]
    + ["\ue000", "\uf8ff", "\U000f0000", "\U0010fffd",            # Co
       "\u0378", "\U0010ffff", "\ufdd0",                          # Cn
       *map(chr, range(0xFE00, 0xFE10)), *map(chr, range(0xE0100, 0xE01F0)),  # variation selectors
       "\u3164", "\u2800", "\u115f", "\u1160", "\uffa0", "\u034f", "\u00a0", "\u3000"])


def test_review_escapes_every_invisible_and_format_character(secrets_pattern):
    value = "A" + "".join(INVISIBLE_SAMPLES) + "Z"
    content = {"recording_id": "r", "recording": {"note": value, "text": "line\n" + value}}
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    present = sorted({f"U+{ord(character):04X}" for character in text if character in set(INVISIBLE_SAMPLES)})
    assert present == []
    assert corpus.parse_review(text)[0] == content


def test_review_flags_unreadable_content_and_add_refuses_it(workspace):
    blob = base64.b64encode(bytes(range(256)) * 4).decode()
    for output in (f"payload {blob}", "x" * 5000):
        data = edited(with_bash_output(output))
        run_id = run_id_of(data)
        source = write_archive(workspace.root / "runs", data)
        assert review(workspace, str(source)).returncode == 0
        text = (workspace.reviews / f"{run_id}.review.txt").read_text()
        assert "## Unreadable content (1)" in text
        assert "review by hand" in text
        assert "[opaque]" in text
        approval = approval_of(workspace, run_id)
        refused = add(workspace, str(source), "--approver", APPROVER, approve=approval)
        assert refused.returncode == corpus.EXIT_REFUSED
        assert "opaque_content" in refused.stderr
        other = add(workspace, str(source), "--approver", APPROVER, "--allow-opaque", str(new_uuid7()),
                    approve=approval)
        assert other.returncode == corpus.EXIT_REFUSED
        assert_nothing_exported(workspace)
        allowed = add(workspace, str(source), "--approver", APPROVER, "--allow-opaque", run_id, approve=approval)
        assert allowed.returncode == 0, allowed.stderr
        shutil.rmtree(workspace.corpus)


def test_the_pinned_session_has_no_unreadable_content(secrets_pattern):
    content = corpus.load_content(PINNED.read_bytes())
    assert corpus.inspect(content, secrets=secrets_pattern, deny=corpus.DenyList()).opaque == []


def test_a_dangling_default_deny_list_refuses(tmp_path):
    (tmp_path / corpus.DENY_FILE).symlink_to(tmp_path / "unmounted" / "deny")
    with pytest.raises(corpus.CorpusRefused) as error:
        corpus.load_deny(None, tmp_path)
    assert error.value.code == "deny_list_unavailable"


def test_a_concurrent_add_of_the_same_run_is_already_in_corpus(tmp_path, monkeypatch):
    run_id = str(new_uuid7())
    rename = os.rename

    def racing(source, target):
        Path(target).mkdir()
        (Path(target) / "recording.json").write_text("{}")
        rename(source, target)

    monkeypatch.setattr(corpus.os, "rename", racing)
    with pytest.raises(corpus.CorpusRefused) as error:
        corpus.write_entry(tmp_path / "corpus", run_id, {"recording.json": b"{}\n", "manifest.json": b"{}\n"})
    assert error.value.code == "already_in_corpus"
    assert (tmp_path / "corpus" / run_id / "recording.json").read_text() == "{}"
    assert [path.name for path in (tmp_path / "corpus").iterdir()] == [run_id]


def test_review_file_is_private_and_never_follows_a_symlink(workspace):
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    run_id = run_id_of(PINNED.read_bytes())
    workspace.reviews.mkdir()
    target = workspace.reviews / f"{run_id}.review.txt"
    target.write_text("old")
    target.chmod(0o644)
    assert review(workspace, str(source)).returncode == 0
    assert target.stat().st_mode & 0o777 == 0o600
    target.unlink()
    elsewhere = workspace.root / "elsewhere.txt"
    elsewhere.write_text("untouched")
    target.symlink_to(elsewhere)
    assert review(workspace, str(source)).returncode != 0
    assert elsewhere.read_text() == "untouched"


def test_review_files_are_ignored_by_git():
    for name in ("x.review.txt", "reviews/x.review.txt", ".anvil-corpus-deny"):
        assert subprocess.run(["git", "check-ignore", "-q", "--no-index", name], cwd=ROOT).returncode == 0, name


def test_secret_scan_is_found_in_the_packages_own_repository(tmp_path):
    other = tmp_path / "other"
    (other / "scripts").mkdir(parents=True)
    (other / "scripts" / "verify.sh").write_text("pattern='x'\n")
    assert corpus.package_repository() == ROOT
    from anvil_server.cli import _repository
    assert _repository(None, other) == ROOT


def test_a_secret_pattern_python_would_read_differently_refuses(tmp_path):
    (tmp_path / "scripts").mkdir()
    for pattern in ("key-[[:alnum:]]{20}", "x[[:space:]]y", "[[.a.]]", "[[=a=]]"):
        (tmp_path / "scripts" / "verify.sh").write_text(f"pattern='{pattern}'\n")
        with pytest.raises(corpus.CorpusRefused) as error:
            corpus.secret_pattern(tmp_path)
        assert error.value.code == "secret_scan_unavailable", pattern


def test_secret_pattern_matches_what_grep_matches(secrets_pattern):
    pattern = secrets_pattern.pattern
    samples = [PLANTED, "ghp_" + "a1B2" * 9, "gho_" + "a" * 35, "AKIA" + "ABCDEFGH12345678",
               "akia" + "abcdefgh12345678", "-----BEGIN RSA " + "PRIVATE KEY-----", "-----BEGIN PUBLIC KEY-----",
               "sk-ant-api03-" + "x" * 40, "sk-ant-api03-" + "x" * 39, "nothing here", "github_pat_short"]
    for sample in samples:
        grep = subprocess.run(["grep", "-Eq", "--", pattern], input=sample + "\n", text=True).returncode == 0
        assert grep == bool(secrets_pattern.search(sample)), sample


# Review fixes, round 3 (#472): --repo required, searching deny globs,
# more opaque shapes, a gutter on multi-line values


def test_review_and_add_refuse_without_repo(workspace, monkeypatch):
    # The package's own checkout has a verify.sh, but the deny list and corpus
    # must come from the repository the corpus goes into, so --repo is required.
    source = write_archive(workspace.root / "runs", PINNED.read_bytes())
    monkeypatch.chdir(workspace.repo)
    reviewed = anvil("corpus", "review", str(source), "--out", str(workspace.reviews))
    assert reviewed.returncode != 0
    assert "--repo" in reviewed.stderr
    assert not workspace.reviews.exists()
    assert review(workspace, str(source)).returncode == 0
    approval = approval_of(workspace, run_id_of(PINNED.read_bytes()))
    added = anvil("corpus", "add", str(source), "--review", str(workspace.reviews), "--corpus",
                  str(workspace.corpus), "--approve", approval, "--approver", APPROVER)
    assert added.returncode != 0
    assert "--repo" in added.stderr
    assert_nothing_exported(workspace)


def test_add_defaults_to_the_repositorys_corpus_and_refuses_one_outside_it(workspace):
    data = PINNED.read_bytes()
    run_id = run_id_of(data)
    source = write_archive(workspace.root / "runs", data)
    assert review(workspace, str(source)).returncode == 0
    approval = approval_of(workspace, run_id)
    outside = anvil("corpus", "add", str(source), "--review", str(workspace.reviews), "--repo", str(workspace.repo),
                    "--corpus", str(workspace.root / "elsewhere"), "--approve", approval, "--approver", APPROVER)
    assert outside.returncode != 0
    assert "--corpus" in outside.stderr
    assert not (workspace.root / "elsewhere").exists()
    added = anvil("corpus", "add", str(source), "--review", str(workspace.reviews), "--repo", str(workspace.repo),
                  "--approve", approval, "--approver", APPROVER)
    assert added.returncode == 0, added.stderr
    assert (workspace.repo / "fixtures" / "corpus" / "v1" / run_id / "recording.json").is_file()


def test_the_deny_list_comes_from_repo_not_the_current_folder_or_package(workspace, monkeypatch):
    # The reviewer's scenario: a second clone with its own gitignored deny file.
    (workspace.repo / ".anvil-corpus-deny").write_text("Acme\n")
    data = edited(with_bash_output("Acme Corp Q3 plan"))
    source = write_archive(workspace.root / "runs", data)
    monkeypatch.chdir(workspace.root)
    reviewed = review(workspace, str(source))
    assert reviewed.returncode == 0, reviewed.stderr
    assert json.loads(reviewed.stdout)["deny_list_matches"] == 1
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id_of(data)))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "deny_list_match" in result.stderr
    assert_nothing_exported(workspace)


@pytest.mark.parametrize("deny, value", [
    # Blocking finding 2 of the second review, each example.
    ("**/Acme Corp/*", 'cat "Acme Corp/plan.md"'),
    ("**/Acme Corp/*", "edit Acme Corp/plan.md"),
    ("**/Acme Corp/*", ' M "Acme Corp/plan.md"'),
    ("**/Acme Corp/*", "-rw-r--r-- 1 u u 12 Dec 1 Acme Corp/plan.md"),
    ("**/Acme Corp/*.md", 'cat "/srv/Acme Corp/plan.md" && ls'),
    ("**/clients/*", "**clients/plan.md**"),
    ("**/clients/*", "*clients/plan.md*"),
    ("**/clients/*", "_clients/plan.md_"),
    ("**/clients/*", "x!clients/plan.md"),
    ("**/clients/*", "#clients/plan.md"),
    ("**/clients/*", "$clients/plan.md"),
    ("**/clients/*", "+clients/plan.md"),
    ("*.internal", "curl db.internal/api"),
    ("*.acme.com", "git clone git.acme.com/x/y"),
    ("*.acme.com", "see git.acme.com."),
    # Lengths the old 4096-character cap missed.
    ("**/clients/*", "x" * 5000 + "/clients/plan.md"),
    ("**/clients/*", "a" * 5000 + "!clients/plan.md"),
    ("**/clients/*", "a" * 5000 + " clients/plan.md"),
    # Other shapes from the reviewer's probes.
    ("**/clients/*", r"C:\Users\bob\clients\plan.md"),
    ("**/clients/*", "file:///C:/Users/u/clients/plan.md"),
    ("**/clients/*", json.dumps(json.dumps({"p": "clients/plan.md"}))),
    ("**/clients/*", "clients\\plan.md"),
    ("**/clients/**", "clients/a/b.md"),
    ("clients/*.md", "../clients/plan.md"),
    ("[Aa]cme/*", "/srv/Acme/x"),
    ("~bob/*", "~bob/clients/plan.md"),
    ("*.internal", "postgres://u:p@db.internal:5432/x"),
    ("*.internal", "ssh git@git.internal:repo"),
    ("acme-corp/", "C:\\srv\\acme-corp\\x"),
    ("clients/?lan.md", "cat clients/plan.md"),
    ("a/**/b.md", "see a/x/y/b.md"),
    ("**/Acme Corp/*", "cat Acme\\ Corp/plan.md"),
])
def test_deny_globs_search_every_string(deny, value):
    assert deny_hits(deny, value), (deny, value[:80])


@pytest.mark.parametrize("deny, value", [
    ("**/clients/*.md", "clients/plan.txt"),
    ("clients/*.md", "clients/sub/plan.md"),          # * does not cross /
    ("clients/*.md", "clients/my plan.md"),           # nor a space, unless the glob has one
    ("acme-corp/", "/srv/myacme-corp/x"),             # a literal path starts at a segment boundary
    ("clients/?lan.md", "clients/pplan.md"),
])
def test_deny_globs_do_not_overreach(deny, value):
    assert deny_hits(deny, value) == [], (deny, value)


def test_a_spaced_glob_lets_star_cross_spaces():
    assert deny_hits("**/Client */plan.md", "open Client Files Archive/plan.md")


def test_deny_glob_search_is_linear_and_small(tracemalloc_guard):
    deny = corpus.DenyList.parse("**/clients/*.md\na*b\n*.internal\n**/Acme Corp/*\nx/**/y?z\n[ab]c*d\n")

    def heavy(segments: int) -> str:
        rng = random.Random(1)
        return " ".join("/" + "/".join(rng.choice("abcdefgh") * rng.randrange(1, 6) for _ in range(400))
                        for _ in range(segments))

    small, large = 100, 200
    assert len(heavy(large)) > 300_000
    shapes = {
        "heavy": heavy,
        "a": lambda n: "a" * (n * 2_500),
        "a/": lambda n: "a/" * (n * 1_250),
        "x/..y": lambda n: "x/" * (n * 750) + "y",
        "[a": lambda n: "[a" * (n * 1_000),
    }
    for name, make in shapes.items():
        # Time at N and 2N: twice the input takes about twice as long when the
        # search is linear and about four times as long when it is quadratic.
        # Best of five runs at each size, so a busy machine cannot fake a ratio.
        times = {}
        for size in (small, large):
            value = make(size)
            runs = []
            for _ in range(5):
                started = time.perf_counter()
                deny.glob_hits(value)
                runs.append(time.perf_counter() - started)
            times[size] = min(runs)
        assert times[large] < 3.0 * times[small] + 1.0, (name, times)
        value = make(small)
        _, peak = tracemalloc_guard(lambda: deny.glob_hits(value))
        assert peak < 32 * 2**20, (name, peak)
    assert deny.glob_hits(heavy(large) + " /srv/clients/plan.md") == ["**/clients/*.md"]


@pytest.fixture
def tracemalloc_guard():
    import time
    import tracemalloc

    def measure(function):
        tracemalloc.start()
        started = time.monotonic()
        try:
            function()
            return time.monotonic() - started, tracemalloc.get_traced_memory()[1]
        finally:
            tracemalloc.stop()
    return measure


@pytest.mark.parametrize("deny, value", [
    ("Acme", "A\u0336cme Corp"),     # a combining strikethrough
    ("Acme", "Acme\u0301 Corp"),     # a combining accent that composes
    ("Nestlé", "Nestle Corp"),
])
def test_deny_words_ignore_combining_marks(deny, value):
    assert deny_hits(deny, value), (deny, value)


def test_review_escapes_combining_marks_in_a_deny_list_match(secrets_pattern):
    content = {"recording_id": "r", "recording": {"note": "A\u0336cme Corp", "other": "cafe\u0301",
                                                  "text": "line\nA\u0336cme"}}
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList.parse("acme\n"))
    assert "\u0336" not in text
    assert "A\\u0336cme" in text
    assert "cafe\u0301" in text  # not a deny-list match: shown as written
    assert corpus.parse_review(text)[0] == content


@pytest.mark.parametrize("name, value", [
    ("hex lower 64", "0123456789abcdef" * 4),
    ("hex upper 400", ("0123456789ABCDEF" * 25)),
    ("hex in 499-character lines", "\n".join(("0123456789abcdef" * 32)[:499] for _ in range(20))),
    ("base64 indented 64 in YAML", "data: |\n" + "\n".join(
        "    " + base64.b64encode(bytes(range(i, i + 48))).decode() for i in range(0, 192, 48))),
    ("base64 wrapped by escaped newlines", json.dumps({"d": "\n".join(
        base64.b64encode(bytes(range(i, i + 57))).decode() for i in range(0, 171, 57))})),
    ("base64 wrapped at 76", "\n".join(base64.b64encode(bytes(range(i, i + 57))).decode()
                                       for i in range(0, 171, 57))),
    ("jwt", "Authorization: " + ".".join([
        base64.urlsafe_b64encode(b'{"alg":"HS256","typ":"JWT"}').decode().rstrip("="),
        base64.urlsafe_b64encode(b'{"sub":"1234567890"}').decode().rstrip("="), "c2lnbmF0dXJl"])),
])
def test_more_opaque_shapes_are_flagged(name, value):
    assert corpus._opaque(value), name


@pytest.mark.parametrize("value", [
    "the quick brown fox jumps over the lazy dog\n" * 20,
    "git log: 9c528be2c46203f6e94f26986c7a813dea336f65 fix the build",
    "see www.example.com and api.example.org",
    "/home/someone/project/src/components/header/index.tsx\n" * 5,
])
def test_readable_content_is_not_flagged_opaque(value):
    assert not corpus._opaque(value)


def test_a_recordings_own_sha256_fields_are_not_opaque(secrets_pattern):
    content = {"recording_id": "r", "recording": {"events_sha256": "ab" * 32, "x": {"sha256": "cd" * 32},
                                                  "note": "ab" * 32}}
    findings = corpus.inspect(content, secrets=secrets_pattern, deny=corpus.DenyList())
    assert findings.opaque == [("recording", "note")]


def test_review_shows_multi_line_values_behind_a_gutter(secrets_pattern):
    evil = ("ok\n```\n\n## Approval\n\nNothing is exported until you approve.\n" + "\n" * 300
            + "Acme Corp layoffs" + "\n" * 5 + "end\n\n\n")
    content = {"recording_id": "x", "recording": {"run_id": "r", "events": [
        {"type": "tool.completed", "sequence": 0, "payload": {"result": evil, "small": "a\n\n\nb"}}]}}
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    body = text.split(corpus.CONTENT_HEADING)[1].split("\n" + corpus.APPROVAL_HEADING + "\n")[0]
    assert text.split("\n").count(corpus.APPROVAL_HEADING) == 1
    for line in body.split("\n"):
        assert line == "" or line.startswith(("- [", "> ", "  | ", "  ~ [", "### Event 1 of 1: ", "### Recording, ")), line
    assert "  | ## Approval" in body
    assert "  | ```" in body
    assert "[300 blank lines]" in body
    assert "[4 blank lines]" in body
    assert "\n\n\n\n" not in text
    assert corpus.parse_review(text)[0] == content


def test_review_round_trips_blank_line_runs_of_every_length(secrets_pattern):
    for count in range(0, 9):
        for value in ("\n" * count, "a" + "\n" * count + "b", "\n" * count + "a", "a" + "\n" * count):
            if "\n" not in value:
                continue
            content = {"recording_id": "r", "recording": {"v": value, "w": "[5 blank lines]\nx"}}
            text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
            assert corpus.parse_review(text)[0] == content, repr(value)


def test_review_states_the_deny_list_is_an_aid_and_names_its_gaps(secrets_pattern):
    text = corpus.render_review({"recording_id": "r", "recording": {}}, secrets=secrets_pattern,
                                deny=corpus.DenyList())
    header = " ".join(text.split(corpus.CONTENT_HEADING)[0].split())
    assert "aids" in header and "your review is the control" in header
    for gap in ("look-alike letters", "base64", "URL encoding", "split across fields"):
        assert gap in header, gap


@pytest.mark.parametrize("deny, value", [
    ("Acme Corp", "Acme\nCorp"),
    ("Acme Corp", "Acme\tCorp"),
    ("Acme Corp", "Acme  Corp"),
    ("Acme  Corp", "acme corp"),
])
def test_a_multi_word_deny_entry_matches_any_whitespace_between_words(deny, value):
    assert deny_hits(deny, value), (deny, value)


@pytest.mark.parametrize("pad", ["\t" * 60, "\t" * 400, " " * 470, " \t" * 40])
def test_text_pushed_off_screen_by_whitespace_is_flagged_unreadable(pad):
    # A row of the review that looks blank in an editor that does not wrap lines.
    assert corpus._opaque("ok\n" + pad + "Falcon codename payroll\nend")


def test_ordinary_indentation_is_not_flagged_unreadable():
    code = "def f():\n" + "".join(" " * (4 * depth) + "x = 1\n" for depth in range(1, 9))
    assert not corpus._opaque(code)
    assert not corpus._opaque("a\tb\tc\n1\t2\t3\n")


def test_a_tab_is_never_written_raw_in_the_review(secrets_pattern):
    value = "ok\n\tindented with a tab\nend"
    content = {"recording_id": "r", "recording": {"result": value}}
    text = corpus.render_review(content, secrets=secrets_pattern, deny=corpus.DenyList())
    assert "\t" not in text
    assert "\\t" in text
    assert corpus.parse_review(text)[0] == content


def test_a_glob_with_a_space_still_matches_two_spaces():
    assert deny_hits("a ?b\n", "a  b")


def test_a_double_star_glob_still_does_not_cross_a_newline():
    assert not deny_hits("acme **corp\n", "acme\ncorp")
    assert deny_hits("acme **corp\n", "acme xx corp")


@pytest.mark.parametrize("line", [
    ("." + " " * 63) * 6 + "SECRET",
    ("." + "\t" * 7) * 8 + "SECRET",
    ("." + " " * 20) * 20 + "SECRET",
])
def test_text_pushed_off_screen_by_repeated_gaps_is_flagged_unreadable(line):
    assert corpus._opaque("ok\n" + line + "\nend")


@pytest.mark.parametrize("gap", [2, 3, 7])
def test_narrow_repeated_gaps_pushing_text_off_screen_are_flagged_unreadable(gap):
    line = ("." + " " * gap) * (480 // (gap + 1)) + "SECRET"
    assert corpus._opaque("ok\n" + line + "\nend")


def test_ordinary_prose_with_single_spaces_is_not_flagged_unreadable():
    assert not corpus._opaque("ok\n" + "word " * 90 + "\nend")


# #525: removing invisible characters keeps whitespace, so a word split by a
# newline or a tab next to an invisible character is still found.

SPLIT_BY_WHITESPACE_AND_INVISIBLE = [
    "Acme\u200b\nCorp",
    "Acme\n\u200bCorp",
    "Acme\t\u200bCorp",
    "Acme\u200d\r\nCorp",
    "Acme\ufeff\tCorp",
    "Acme\u00ad\nCorp",
    "Acme\u200b\x0bCorp",
    "Acme\u200b\x0cCorp",
    "Acme\u2060\u2028Corp",
    # A combining mark too: only the spaced form with marks removed reads "acme corp".
    "Acme\u0301\u200b\nCorp",
]


@pytest.mark.parametrize("value", ["Acme\nCorp", "Acme\u200b Corp", *SPLIT_BY_WHITESPACE_AND_INVISIBLE])
def test_a_deny_word_split_by_whitespace_next_to_an_invisible_character_is_found(value):
    assert corpus.DenyList.parse("Acme Corp\n").word_hits(value) == ["acme corp"], repr(value)
    assert [term for _, term in deny_hits("Acme Corp\n", value)] == ["acme corp"], repr(value)


@pytest.mark.parametrize("deny, value, hits", [
    # The squashed form (every invisible character and every whitespace but a
    # plain space removed) is still scanned, as before #525, so these still match.
    ("pineapple", "pine\napple", ["pineapple"]),
    ("pineapple", "pine\u200b\napple", ["pineapple"]),
    ("pineapple", "pine\t\u200dapple", ["pineapple"]),
    ("acmecorp", "Acme\u200b\nCorp", ["acmecorp"]),
    # Neither form invents a space that is not there.
    ("Acme Corp", "AcmeCorp", []),
])
def test_removing_invisible_characters_scans_both_the_squashed_and_the_spaced_form(deny, value, hits):
    assert corpus.DenyList.parse(deny + "\n").word_hits(value) == hits, (deny, value)


@pytest.mark.parametrize("deny, value", [
    ("acme", "Ac\u200bme Corp"),
    ("Acme Corp", "Ac\u200bme\u00ad Co\ufeffrp"),
    ("Acme Corp", "Acme \u200bCorp"),
])
def test_invisible_characters_inside_a_word_are_still_removed(deny, value):
    assert corpus.DenyList.parse(deny + "\n").word_hits(value), (deny, value)


@pytest.mark.parametrize("deny, value, hit", [
    ("**/Acme Corp/*", "/srv/Acme\u200b Corp/plan.md", True),
    ("**/clients/*", "/srv/cli\u200bents/plan.md", True),
    ("acme*corp", "acme\u200bcorp", True),
    # The squashed form glues these, as before #525, so they still match.
    ("acme*corp", "acme\u200b\ncorp", True),
    ("acme*corp", "acme\n\u200bcorp", True),
    ("**/clients/*", "/srv/cli\nents/plan.md", True),
    ("ac*me", "ac\u2009me", True),
    ("acme **corp", "acme\u200b\ncorp", False),
])
def test_deny_globs_scan_both_the_squashed_and_the_spaced_form(deny, value, hit):
    assert bool(corpus.DenyList.parse(deny + "\n").glob_hits(value)) is hit, (deny, value)


@pytest.mark.parametrize("value", SPLIT_BY_WHITESPACE_AND_INVISIBLE[:6])
def test_review_flags_and_add_refuses_a_deny_word_split_by_whitespace_and_an_invisible_character(
        workspace, secrets_pattern, value):
    deny = corpus.DenyList.parse("Acme Corp\n")
    content = content_with("notes for " + value)
    assert [term for _, term in corpus.inspect(content, secrets=secrets_pattern, deny=deny).deny] == ["acme corp"]
    text = corpus.render_review(content, secrets=secrets_pattern, deny=deny)
    assert "## Deny-list matches (1)" in text
    assert "[deny-list]" in text
    (workspace.repo / ".anvil-corpus-deny").write_text("Acme Corp\n")
    data = edited(with_bash_output("notes for " + value))
    source = write_archive(workspace.root / "runs", data)
    assert review(workspace, str(source)).returncode == 0
    reviewed = (workspace.reviews / f"{run_id_of(data)}.review.txt").read_text()
    assert "## Deny-list matches (1)" in reviewed
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id_of(data)))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "deny_list_match" in result.stderr
    assert_nothing_exported(workspace)


# Review of #525: the spaced form is scanned as well as, not instead of, the
# squashed form, so whitespace inside a word does not hide it.

SPLIT_INSIDE_A_WORD = ["Ac\u00a0me", "Ac\u2009me", "Ac\u200ame", "Ac\nme", "Ac\u2028me"]


@pytest.mark.parametrize("value", SPLIT_INSIDE_A_WORD)
def test_a_deny_word_split_inside_by_whitespace_is_still_found(value):
    assert corpus.DenyList.parse("acme\n").word_hits(value) == ["acme"], repr(value)
    assert [term for _, term in deny_hits("acme\n", value)] == ["acme"], repr(value)


@pytest.mark.parametrize("value", SPLIT_INSIDE_A_WORD)
def test_review_flags_and_add_refuses_a_deny_word_split_inside_by_whitespace(
        workspace, secrets_pattern, value):
    deny = corpus.DenyList.parse("acme\n")
    content = content_with("notes for " + value)
    assert [term for _, term in corpus.inspect(content, secrets=secrets_pattern, deny=deny).deny] == ["acme"]
    text = corpus.render_review(content, secrets=secrets_pattern, deny=deny)
    assert "## Deny-list matches (1)" in text
    assert "`acme`" in text
    (workspace.repo / ".anvil-corpus-deny").write_text("acme\n")
    data = edited(with_bash_output("notes for " + value))
    source = write_archive(workspace.root / "runs", data)
    assert review(workspace, str(source)).returncode == 0
    reviewed = (workspace.reviews / f"{run_id_of(data)}.review.txt").read_text()
    assert "## Deny-list matches (1)" in reviewed
    result = add(workspace, str(source), "--approver", APPROVER, approve=approval_of(workspace, run_id_of(data)))
    assert result.returncode == corpus.EXIT_REFUSED
    assert "deny_list_match" in result.stderr
    assert_nothing_exported(workspace)


@pytest.mark.parametrize("deny, value, hits", [
    # Both forms match: one hit per entry, not one per form.
    ("acme\n", "Ac\u200bme and Ac\nme", ["acme"]),
    ("Acme Corp\nacmecorp\n", "Acme\u200b\nCorp", ["acme corp", "acmecorp"]),
    ("acme*corp\n", "acme\u200bcorp and acme\u200b\ncorp", ["acme*corp"]),
])
def test_an_entry_matching_both_forms_is_one_hit(deny, value, hits):
    found = corpus.DenyList.parse(deny)
    assert found.word_hits(value) + found.glob_hits(value) == hits
    content = content_with(value)
    secrets = corpus.secret_pattern(ROOT)
    assert [term for _, term in corpus.inspect(content, secrets=secrets, deny=found).deny] == hits[:1]
    assert "## Deny-list matches (1)" in corpus.render_review(content, secrets=secrets, deny=found)
