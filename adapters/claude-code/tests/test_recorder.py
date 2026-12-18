"""The recorder without the Claude Code CLI: hooks, planning, upload and gaps.

These run everywhere the repository's Python environment does. Uploads go to
``local_anvil.LocalAnvil`` on 127.0.0.1, or to a closed port on 127.0.0.1.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from anvil_claude_code import (MINIMUM_CLAUDE_CODE, SUPPORTED_CLAUDE_CODE, VERIFIED_CLAUDE_CODE, files, hooks,
                               redact, upload, version_support)
from anvil_claude_code.upload import end_state, plan, upload_buffer
from local_anvil import PROJECT, LocalAnvil

PACKAGE = Path(__file__).resolve().parents[1]
HOOK = PACKAGE / "plugin" / "hooks" / "anvil_hook.py"
SESSION = "5f0c7a52-3a1e-4d2a-9d6e-000000000346"
KEY = "anvil-unit-capture-key-0346"
SECRET = "gh" + "p_" + "UnitC4n4ry" * 4


def config(tmp_path: Path, url: str) -> dict[str, str]:
    data = tmp_path / "plugin-data"
    data.mkdir(exist_ok=True)
    return {"ANVIL_URL": url, "ANVIL_API_KEY": KEY, "ANVIL_PROJECT_ID": PROJECT,
            "CLAUDE_PLUGIN_DATA": str(data)}


def closed_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}/v1"


def hook(event: str, work: Path, transcript: Path, **fields) -> dict:
    return {"session_id": SESSION, "transcript_path": str(transcript), "cwd": str(work),
            "hook_event_name": event, **fields}


def transcript_entries(work: Path, version: str = SUPPORTED_CLAUDE_CODE) -> list[dict]:
    def entry(kind: str, message: dict, **extra) -> dict:
        return {"type": kind, "version": version, "sessionId": SESSION, "message": message, **extra}
    write = {"type": "tool_use", "id": "toolu_1", "name": "Write",
             "input": {"file_path": str(work / "a.txt"), "content": "new\n"}}
    bash = {"type": "tool_use", "id": "toolu_2", "name": "Bash", "input": {"command": "cat token.txt"}}
    return [
        {"type": "queue-operation"},
        entry("user", {"role": "user", "content": "do it"}),
        entry("user", {"role": "user", "content": "injected reminder"}, isMeta=True),
        entry("assistant", {"id": "msg_1", "model": "m", "role": "assistant", "content": [write]}),
        entry("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_1",
                                                     "content": "ok", "is_error": False}]}),
        entry("assistant", {"id": "msg_2", "model": "m", "role": "assistant", "content": [bash]}),
        entry("user", {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "toolu_2",
                                                     "content": SECRET, "is_error": False}]}),
        entry("assistant", {"id": "msg_x", "model": "m", "role": "assistant",
                            "content": [{"type": "text", "text": "subagent"}]}, isSidechain=True),
        entry("assistant", {"id": "msg_3", "model": "m", "role": "assistant",
                            "content": [{"type": "text", "text": "done"}]}),
    ]


def record_session(tmp_path: Path, env: dict[str, str], version: str = SUPPORTED_CLAUDE_CODE,
                   stdout: str = SECRET, old: str = "old\n", new: str = "new\n",
                   bash_writes: str | None = None, claim: bool = True) -> Path:
    """Drive the real hook code through one session, without handing off.

    The Write replaces ``a.txt``'s ``old`` text with ``new``; the Bash call
    prints ``stdout`` and, given ``bash_writes``, then overwrites ``a.txt``.
    Without ``claim`` the buffer stays where a session that died left it.
    """
    work = tmp_path / "work"
    work.mkdir()
    (work / "a.txt").write_text(old)
    (work / "token.txt").write_text(SECRET + "\n")
    transcript = tmp_path / "transcript.jsonl"
    write_input = {"file_path": str(work / "a.txt"), "content": new}
    hooks.record(hook("SessionStart", work, transcript, source="startup"), env, str(HOOK))
    # Claude Code writes the session's transcript after SessionStart.
    transcript.write_text("".join(json.dumps(e) + "\n" for e in transcript_entries(work, version)))
    hooks.record(hook("PreToolUse", work, transcript, tool_name="Write", tool_input=write_input,
                      tool_use_id="toolu_1"), env, str(HOOK))
    (work / "a.txt").write_text(new)
    hooks.record(hook("PostToolUse", work, transcript, tool_name="Write", tool_input=write_input,
                      tool_use_id="toolu_1", tool_response={"type": "update"}), env, str(HOOK))
    bash_input = {"command": "cat token.txt"}
    hooks.record(hook("PreToolUse", work, transcript, tool_name="Bash", tool_input=bash_input,
                      tool_use_id="toolu_2"), env, str(HOOK))
    if bash_writes is not None:
        (work / "a.txt").write_text(bash_writes)
    hooks.record(hook("PostToolUse", work, transcript, tool_name="Bash", tool_input=bash_input,
                      tool_use_id="toolu_2", tool_response={"stdout": stdout, "stderr": ""},
                      duration_ms=3), env, str(HOOK))
    buffer = hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl"
    if not claim:
        return buffer
    claimed = hooks.private_dir(hooks.data_dir(env) / "uploading") / f"{SESSION}.1.jsonl"
    os.rename(buffer, claimed)
    return claimed


def gaps(env: dict[str, str]) -> list[dict]:
    path = hooks.data_dir(env) / "capture-gaps.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_upload_seals_a_run_with_redacted_tool_output_and_restore_data(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env), env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested" and result["run_id"] == run_id
    assert anvil.runs[run_id]["status"] == "sealed_complete"
    stored = anvil.events(run_id)
    assert [e["type"] for e in stored] == [
        "run.started", "state.checkpoint", "message.created", "tool.requested", "tool.completed",
        "state.checkpoint", "tool.requested", "tool.completed", "message.created",
        "state.checkpoint", "run.completed"]
    assert stored[2]["payload"]["content"] == "do it"
    change = stored[5]["payload"]["state"]
    assert change["before"]["content"] == "old\n" and change["after"]["content"] == "new\n"
    assert SECRET not in json.dumps(stored)
    assert stored[7]["payload"]["result"]["stdout"] == "[REDACTED]"
    assert gaps(env) == []
    assert not list((hooks.data_dir(env) / "uploading").iterdir())
    assert json.loads((hooks.data_dir(env) / "results" / f"{SESSION}.1.json").read_text()) == result


def pattern_canaries() -> dict[str, str]:
    """One credential per plugin pattern, each caught by that pattern alone.

    Assembled here so no credential-shaped literal sits in the repository.
    """
    return {
        "aws_key_id": "AK" + "IA" + "UNITCANARY000346",
        "github": "gh" + "p_" + "PatC4n4ry" * 3,
        "github_pat": "github" + "_pat_" + "PatC4n4ry0346" * 2,
        "slack": "xo" + "xb-" + "1234567890-slackcanary",
        "jwt": "ey" + "JhbGciOiJIUzI1NiJ9." + "eyJzdWIiOiJjYW5hcnkifQ." + "c2lnbmF0dXJlY2FuYXJ5",
        "pem": "MIIEcanary" + "PemBody0346",
        "url_password": "url" + "Canary" + "0346",
    }


def named_canaries() -> dict[str, str]:
    """Credentials written next to their name, as config files and env dumps hold them."""
    return {
        "DB_PASSWORD": "hunter2" + "canaryXYZ",
        "AWS_SECRET_ACCESS_KEY": "wJalrXUtnFEMI" + "K7MDENGbPxRfiCYcanary",
        "client_secret": "client" + "Canary456",
        "GITHUB_TOKEN": "plain" + "CanaryToken789",
        "password": "json" + "Canary123",
    }


def shape_canaries() -> dict[str, str]:
    """Credentials in shapes beyond a bare ``name=value``: quoted, glued, schemed, block, URL."""
    return {
        "double_quoted": "wJalrQuoted" + "CanaryAAAA",
        "spaced": "correct horse " + "spacedCanary",
        "single_quoted": "sqToken" + "Canary99",
        "yaml_quoted": "yaml quoted " + "yamlCanary",
        "glued": "pg" + "Canary12345",
        "basic": "dXNlcjpi" + "YXNlNjRDYW5hcnk=",
        "block_1": "multiLine" + "CanaryAAA",
        "block_2": "multiLine" + "CanaryBBB",
        "password_only_url": "redisOnly" + "PassCanary",
    }


def shape_text(values: dict[str, str]) -> str:
    return (f'export AWS_SECRET_ACCESS_KEY="{values["double_quoted"]}"\n'
            f'DB_PASSWORD="{values["spaced"]}"\n'
            f"API_TOKEN='{values['single_quoted']}'\n"
            f'password: "{values["yaml_quoted"]}"\n'
            f"PGPASSWORD={values['glued']}\n"
            f"Authorization: Basic {values['basic']}\n"
            f"password: |\n  {values['block_1']}\n  {values['block_2']}\nafter_block: kept-value\n"
            f"REDIS_URL=redis://:{values['password_only_url']}@cache:6379/0\n")


# Split so the repository secret scan does not read this fixture as a real key.
PEM_LABEL = "RSA PRIVATE" + " KEY"


def pattern_text(values: dict[str, str]) -> str:
    return (f"{values['aws_key_id']}\n{values['github']}\n{values['github_pat']}\n"
            f"{values['slack']}\n{values['jwt']}\n"
            f"-----BEGIN {PEM_LABEL}-----\n{values['pem']}\n-----END {PEM_LABEL}-----\n"
            f"remote = https://deploy:{values['url_password']}@git.example.invalid/r.git\n")


def named_text(values: dict[str, str]) -> str:
    return (f"DB_PASSWORD={values['DB_PASSWORD']}\n"
            f"export AWS_SECRET_ACCESS_KEY={values['AWS_SECRET_ACCESS_KEY']}\n"
            f"client_secret: {values['client_secret']}\n"
            f"GITHUB_TOKEN={values['GITHUB_TOKEN']}\n"
            f'{{"user": "ci", "password": "{values["password"]}"}}\n')


def upload_secrets(tmp_path: Path) -> tuple[bytes, list[dict]]:
    """Record a session whose Bash output and edited file hold every canary.

    Returns the raw request bodies the uploader sent, before any server policy
    ran, and the events as stored.
    """
    canary_text = (pattern_text(pattern_canaries()) + named_text(named_canaries())
                   + shape_text(shape_canaries()) + KEY + "\n")
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env, stdout=canary_text, old="v1\n" + canary_text,
                                new="v2\n" + canary_text)
        result = upload_buffer(buffer, env)
    assert result["state"] == "seal_requested", result
    [run_id] = anvil.runs
    return b"".join(anvil.bodies), anvil.events(run_id)


def test_every_credential_is_redacted_in_the_request_bodies_the_plugin_sends(tmp_path):
    raw, stored = upload_secrets(tmp_path)
    canaries = {**pattern_canaries(), **named_canaries(), "anvil_key": KEY}
    leaked = sorted(name for name, value in canaries.items() if value.encode() in raw)
    assert leaked == [], f"sent before any server policy ran: {leaked}"
    # The names stay, so a reader can see which credential was there.
    sent = raw.decode()
    assert "DB_PASSWORD=[REDACTED]" in sent and "client_secret: [REDACTED]" in sent
    assert '\\"password\\": \\"[REDACTED]\\"' in sent
    # Tool output, the edit's before and after snapshots and the end tree all carry them.
    completed = next(e for e in stored if e["type"] == "tool.completed"
                     and e["payload"]["tool_name"] == "Bash")
    assert "/result/stdout" in completed["payload"]["redactions"]
    change = next(e["payload"] for e in stored if e["type"] == "state.checkpoint"
                  and e["payload"]["label"] == "claude_code.file_change")
    assert {"/state/before/content", "/state/after/content"} <= set(change["redactions"])
    assert change["replay_safe"] is False


def test_quoted_glued_schemed_block_and_password_only_url_credentials_are_redacted(tmp_path):
    raw, stored = upload_secrets(tmp_path)
    leaked = sorted(name for name, value in shape_canaries().items() if value.encode() in raw)
    assert leaked == [], f"sent before any server policy ran: {leaked}"
    # Every word of a quoted value with spaces goes, not only the first.
    assert b"correct horse" not in raw and b"yaml quoted" not in raw
    sent = raw.decode()
    # Names, quotes, the auth scheme and the block indicator stay; what follows a block stays.
    for kept in ('AWS_SECRET_ACCESS_KEY=\\"[REDACTED]\\"', "API_TOKEN='[REDACTED]'",
                 "PGPASSWORD=[REDACTED]", "Authorization: Basic [REDACTED]",
                 # The SDK's own assignment pattern then takes the block's header line.
                 "\\n  [REDACTED]\\nafter_block: kept-value",
                 "redis://[REDACTED]@cache:6379/0"):
        assert kept in sent, kept


@pytest.mark.parametrize("text, expected", [
    ('KEY_SECRET="a b c d e f"', 'KEY_SECRET="[REDACTED]"'),
    ("token = 'abcdefgh'", "token = '[REDACTED]'"),
    ("'password': 'abc def'", "'password': '[REDACTED]'"),
    ('"api_key": "x"', '"api_key": "[REDACTED]"'),
    ("MYSQLPASSWORD=abcdefgh", "MYSQLPASSWORD=[REDACTED]"),
    ("csrftoken: abcdefgh", "csrftoken: [REDACTED]"),
    ("AWSSECRETKEY=abcdefgh", "AWSSECRETKEY=[REDACTED]"),
    ("Authorization: Bearer abcdefgh", "Authorization: Bearer [REDACTED]"),
    ("proxy_authorization=Digest abcdefgh", "proxy_authorization=Digest [REDACTED]"),
    ("  secret: >-\n    one\n\n    two\n  name: x\n", "  secret: >-\n    [REDACTED]\n  name: x\n"),
    ("- token: |\n    abc\nnext: 1", "- token: |\n    [REDACTED]\nnext: 1"),
    # Kept: names that only start with a credential word, non-credential names,
    # empty values, bare values under six characters, and blocks under other names.
    ("tokenizer=wordpiece", "tokenizer=wordpiece"),
    ("author: someone-else", "author: someone-else"),
    ("sort_key='abcdefgh'", "sort_key='abcdefgh'"),
    ('password=""', 'password=""'),
    ("DB_PASSWORD=Ab1!x", "DB_PASSWORD=Ab1!x"),
    ("script: |\n  echo hi\n", "script: |\n  echo hi\n"),
])
def test_named_credential_rule(text, expected):
    assert redact.redact_named(text) == expected


@pytest.mark.parametrize("text, expected", [
    # A name that is not a credential never hides one inside its value.
    ("https://h/me?access_token=abcdefgh", "https://h/me?access_token=[REDACTED]"),
    ("redirect_uri=https://app/cb?client_secret=abcdefgh",
     "redirect_uri=https://app/cb?client_secret=[REDACTED]"),
    ("env:DB_PASSWORD=abcdefgh", "env:DB_PASSWORD=[REDACTED]"),
    ("time=12:00:01 token=abcdefgh", "time=12:00:01 token=[REDACTED]"),
    ("a:b:password=abcdefgh", "a:b:password=[REDACTED]"),
    ('url="https://h/?refresh_token=abcdefgh"', 'url="https://h/?refresh_token=[REDACTED]"'),
    ("'cmd': 'export API_TOKEN=\"abc def\"'", "'cmd': 'export API_TOKEN=\"[REDACTED]\"'"),
    ("https://h/cb#id_token=abcdefgh&state=1", "https://h/cb#id_token=[REDACTED]"),
    # Non-credential names around them stay as they are.
    ("https://h/me?page=abcdefgh", "https://h/me?page=abcdefgh"),
    ("env:HOME=/home/someone", "env:HOME=/home/someone"),
])
def test_a_credential_inside_another_assignments_value_is_redacted(text, expected):
    assert redact.redact_named(text) == expected


@pytest.mark.parametrize("text, expected", [
    # A credential name's bare value can end at the next assignment's name
    # and separator. The assignment after it is still found, quoted or bare,
    # on the same line or nested under it on the next.
    ('credentials: DB_PASSWORD="correct horse battery"', 'credentials: [REDACTED]"[REDACTED]"'),
    ('Authorization: token="ab cd ef"', 'Authorization: [REDACTED]"[REDACTED]"'),
    ('token=abc&password="x y z"', 'token=[REDACTED]"[REDACTED]"'),
    ('auth:\n  password: "c h b"\n', 'auth:\n  [REDACTED] "[REDACTED]"\n'),
    ("auth:\n  password: hunter2hunter\n", "auth:\n  [REDACTED] [REDACTED]\n"),
    ("credentials:\n  'password': 'c h b'\n", "credentials:\n  '[REDACTED]': '[REDACTED]'\n"),
    # The bare-assignment pass, reading past the name that is not one, finds what the scan does not.
    ("env:\n  DB_PASSWORD: ://h/:Authorization:Basic dXNlcjpwYXNz",
     "env:\n  DB_PASSWORD: [REDACTED] [REDACTED]"),
    # A credential name with a short value does not end the scan.
    ("token: true\nhttps://h/?access_token=abcdefgh", "token: true\nhttps://h/?access_token=[REDACTED]"),
])
def test_a_credential_after_a_credential_names_value_is_redacted(text, expected):
    assert redact.redact_named(text) == expected


def test_the_embedded_credential_scan_resumes_after_the_value_it_redacted():
    # The scan alone, without the passes before it: a credential inside a
    # redacted quoted value is not redacted a second time.
    text = 'password="a token=xyzabc b" token=abcdefgh'
    assert redact._redact_assignments(text) == 'password="[REDACTED]" token=[REDACTED]'
    assert redact.redact_named(text) == 'password="[REDACTED]" token=[REDACTED]'


def embedded_canaries() -> dict[str, str]:
    """Credentials inside the value of a name that is not one: a URL, a prefix."""
    return {
        "query_access_token": "oauthAccess" + "Canary1111",
        "query_client_secret": "clientSecret" + "Canary2222",
        "query_refresh_token": "refresh" + "Canary3333",
        "fragment_id_token": "idToken" + "Canary4444",
        "prefixed_db_password": "dbPass" + "Canary5555",
        "query_pgpassword": "pgPass" + "Canary6666",
        "quoted_after_bare_value": "horse" + "Canary7777",
        "quoted_after_scheme_name": "tok" + "Canary8888",
        "quoted_after_query_value": "query" + "Canary9999",
        "nested_yaml_quoted": "yamlQuoted" + "Canary1212",
        "nested_yaml_bare": "yamlBare" + "Canary3434",
    }


EMBEDDED_SHAPES = {
    "query_access_token": "* GET https://graph.example.com/v19.0/me?access_token={} HTTP/1.1",
    "query_client_secret": "redirect_uri=https://app/cb?client_secret={}",
    "query_refresh_token": "curl https://h/oauth?grant=x&refresh_token={}",
    "fragment_id_token": "Location: https://app/cb#id_token={}&state=s",
    "prefixed_db_password": "env:DB_PASSWORD={}",
    "query_pgpassword": "DSN postgres://u@h/db?PGPASSWORD={}",
    "quoted_after_bare_value": 'credentials: DB_PASSWORD="{} 1111 battery"',
    "quoted_after_scheme_name": 'Authorization: token="{} 2222 x"',
    "quoted_after_query_value": 'token=abc&password="x {} z"',
    "nested_yaml_quoted": 'auth:\n  password: "{} q"',
    "nested_yaml_bare": "auth:\n  password: {}",
}


@pytest.mark.parametrize("shape", sorted(EMBEDDED_SHAPES))
def test_a_credential_embedded_in_a_url_or_after_a_prefix_never_reaches_the_request_bodies(tmp_path, shape):
    value = embedded_canaries()[shape]
    line = EMBEDDED_SHAPES[shape].format(value) + "\n"
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env, stdout=line, new="v2\n" + line, bash_writes="v3\n" + line)
        result = upload_buffer(buffer, env)
    assert result["state"] == "seal_requested", result
    raw = b"".join(anvil.bodies)
    # Tool output, the edit's after snapshot and the Bash-written end snapshot all carried it.
    assert raw.count(b"[REDACTED]") >= 3
    assert value.encode() not in raw, f"sent before any server policy ran: {shape}"


@pytest.mark.parametrize("text", [
    'a="' * 300_000,
    'password="' * 100_000,
    ('password="' + "y" * 4090 + "\n") * 250,
    "a:" * 500_000,
    "a=" * 500_000,
    ("a" * 127 + ".") * 8_000,
    ("token" + " " * 16 + "=" + " " * 16 + "basic ") * 25_000,
    "x=https://h/?" + "a=b&" * 250_000,
    'k="' + "\\\"" * 300_000,
    "password: |\n" * 80_000,
    "auth: password: token: " * 45_000,
    "credentials:\n  'password': " * 40_000,
], ids=["unclosed", "unclosed_named", "long_unclosed_named", "colons", "equals", "long_names",
        "spaced_schemes", "query_run", "escaped_quotes", "block_headers", "nested_names",
        "nested_quoted_names"])
def test_the_named_rule_stays_linear_on_adversarial_input(text):
    """About a megabyte of the worst shapes for the rule, scrubbed well within a second or two."""
    started = time.perf_counter()
    redact.redact_named(text)
    assert time.perf_counter() - started < 3.0


@pytest.mark.parametrize("name", [*pattern_canaries(), "anvil_key", "named"])
def test_removing_any_plugin_redaction_rule_makes_a_credential_leak(tmp_path, monkeypatch, name):
    """The test above fails when any one plugin rule is removed."""
    if name == "anvil_key":
        monkeypatch.setattr(upload, "KEY_REDACTION", False)
        expected = {"anvil_key": KEY}
    elif name == "named":
        monkeypatch.setattr(redact, "redact_named", lambda text: text)
        expected = named_canaries()
    else:
        index = list(pattern_canaries()).index(name)
        monkeypatch.setattr(upload, "PATTERNS", upload.PATTERNS[:index] + upload.PATTERNS[index + 1:])
        expected = {name: pattern_canaries()[name]}
    raw, _ = upload_secrets(tmp_path)
    assert all(value.encode() in raw for value in expected.values())


def test_a_bash_change_to_an_edited_file_is_kept_as_restore_data(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, bash_writes="new\nappended\n"), env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested"
    [end] = [e["payload"]["state"] for e in anvil.events(run_id) if e["type"] == "state.checkpoint"
             and e["payload"]["label"] == "claude_code.working_tree.end"]
    [change] = end["unattributed_changes"]
    assert change["path"] == "a.txt"
    # Its start is the Write's after state, and its end is the real end state.
    assert change["before"] == {"sha256": hashlib.sha256(b"new\n").hexdigest(), "size": 4}
    assert change["after"]["content"] == "new\nappended\n"
    assert end["complete"] is True


def test_end_state_flags_edited_files_changed_after_their_last_edit():
    def snap(path, text):
        return {"path": path, "exists": True, "kind": "file", "size": len(text),
                "sha256": hashlib.sha256(text.encode()).hexdigest(), "content": text}
    written = snap("a.txt", "x\n")
    steps = [{"type": "state.checkpoint", "call": "t1", "payload": {
        "label": "claude_code.file_change", "state": {
            "path": "a.txt", "before": {"path": "a.txt", "exists": False}, "after": written}}}]
    start = {"files": [], "complete": True}
    unchanged = {"files": [{"path": "a.txt", "sha256": written["sha256"], "size": 2}], "complete": True}
    assert end_state(start, unchanged, steps, "/nonexistent")["unattributed_changes"] == []
    moved_on = {"files": [{"path": "a.txt", "sha256": "0" * 64, "size": 4}], "complete": True}
    state = end_state(start, moved_on, steps, "/nonexistent")
    [change] = state["unattributed_changes"]
    assert change["path"] == "a.txt" and change["before"] == {"sha256": written["sha256"], "size": 2}
    # The file is gone by the time the end snapshot is read, so the end state
    # cannot be restored: the checkpoint says so rather than claiming complete.
    assert state["complete"] is False


def test_a_resumed_session_records_only_what_follows_its_session_start(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        upload_buffer(record_session(tmp_path, env), env)
        # Resuming keeps the session ID and appends to the same transcript.
        work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
        hooks.record(hook("SessionStart", work, transcript, source="resume"), env, str(HOOK))
        with open(transcript, "a") as handle:
            for kind, content in (("user", "again"), ("assistant", [{"type": "text", "text": "again done"}])):
                handle.write(json.dumps({"type": kind, "version": SUPPORTED_CLAUDE_CODE, "sessionId": SESSION,
                                         "message": {"id": "msg_9", "model": "m", "role": kind,
                                                     "content": content}}) + "\n")
        buffer = hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl"
        claimed = hooks.data_dir(env) / "uploading" / f"{SESSION}.2.jsonl"
        os.rename(buffer, claimed)
        result = upload_buffer(claimed, env)
    first, second = anvil.runs
    assert result["run_id"] == second and anvil.runs[second]["status"] == "sealed_complete"
    stored = anvil.events(second)
    assert [e["type"] for e in stored] == ["run.started", "state.checkpoint", "message.created",
                                           "message.created", "state.checkpoint", "run.completed"]
    assert stored[0]["payload"]["input"]["source"] == "resume"
    assert stored[2]["payload"]["content"] == "again"
    assert stored[3]["payload"]["content"]["content"] == [{"type": "text", "text": "again done"}]


def test_a_transcript_shorter_than_its_session_start_is_not_uploaded(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env)
        (tmp_path / "transcript.jsonl").write_text("")
        lines = buffer.read_text().splitlines()
        start = json.loads(lines[0])
        start["transcript_offset"] = 10 ** 9
        buffer.write_text("\n".join([json.dumps(start), *lines[1:]]) + "\n")
        result = upload_buffer(buffer, env)
    assert anvil.requests == [] and result["state"] == "capture_gap"
    assert [g["detail"] for g in gaps(env)] == ["session transcript is unavailable"]


def test_reading_past_the_end_of_a_transcript_is_an_error_not_an_empty_read(tmp_path):
    path = tmp_path / "t.jsonl"
    first, second = '{"n": 1}\n', '{"n": 2}\n'
    path.write_text(first + second)
    assert upload.read_jsonl(path) == [{"n": 1}, {"n": 2}]
    assert upload.read_jsonl(path, len(first)) == [{"n": 2}]
    assert upload.read_jsonl(path, 0, len(first)) == [{"n": 1}]
    # Rewritten to something shorter than the recorded offset: not this session's transcript.
    with pytest.raises(OSError):
        upload.read_jsonl(path, len(first + second) + 1)
    with pytest.raises(OSError):
        upload.read_jsonl(path, 0, len(first + second) + 1)


def test_the_plugin_lists_what_only_its_own_rule_redacted():
    """A field only the named-credential rule touches is listed, and the event is not replay safe."""
    content = "DB_PASSWORD=" + "onlyNamed" + "Canary1\n"
    out = upload._policy(KEY).apply("state.checkpoint", {
        "label": "claude_code.file_change", "replay_safe": True,
        "state": {"path": "app.env", "after": {"path": "app.env", "content": content}}})
    assert out["state"]["after"]["content"] == "DB_PASSWORD=[REDACTED]\n"
    assert out["redactions"] == ["/state/after/content"]
    assert out["replay_safe"] is False


def test_a_checkpoint_redacted_only_by_a_pattern_does_not_claim_complete():
    """Content only the SDK's or the plugin's patterns redact still no longer restores the file."""
    snapshot = {"path": "a.txt", "exists": True, "kind": "file", "size": 1, "sha256": "0" * 64}
    out = upload._policy(KEY).apply("state.checkpoint", {
        "label": "claude_code.file_change", "replay_safe": True,
        "state": {"path": "a.txt", "before": snapshot | {"content": "x"},
                  "after": snapshot | {"content": SECRET + "\n"}, "complete": True}})
    assert SECRET not in json.dumps(out)
    assert out["redactions"] == ["/state/after/content"]
    assert out["state"]["complete"] is False


def test_an_end_checkpoint_whose_paths_were_redacted_does_not_claim_complete(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env)
        # Bash leaves files named like credentials: redaction cannot tell them apart.
        (tmp_path / "work" / ("token=" + "fileNameCanary777.txt")).write_text("x")
        (tmp_path / "work" / ("api_key=" + "otherNameCanary777.txt")).write_text("y")
        result = upload_buffer(buffer, env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested"
    assert b"NameCanary777" not in b"".join(anvil.bodies)
    [end] = [e["payload"]["state"] for e in anvil.events(run_id) if e["type"] == "state.checkpoint"
             and e["payload"]["label"] == "claude_code.working_tree.end"]
    assert sum("[REDACTED]" in f["path"] for f in end["files"]) == 2
    assert end["complete"] is False


def checkpoints(anvil: LocalAnvil, run_id: str, label: str) -> list[dict]:
    return [e["payload"] for e in anvil.events(run_id) if e["type"] == "state.checkpoint"
            and e["payload"]["label"] == label]


def test_a_checkpoint_whose_file_content_was_redacted_does_not_claim_complete(tmp_path):
    # Not a secret, but the named rule cannot tell: the snapshot no longer restores the file.
    text = "const token = getTokenFromVault();\n"
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, new=text, bash_writes=text + "// more\n"), env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested"
    [change] = checkpoints(anvil, run_id, "claude_code.file_change")
    assert change["state"]["after"]["content"].startswith("const [REDACTED]")
    assert "/state/after/content" in change["redactions"]
    assert change["state"]["complete"] is False
    [end] = checkpoints(anvil, run_id, "claude_code.working_tree.end")
    assert end["redactions"] == ["/state/unattributed_changes/0/after/content"]
    assert end["state"]["complete"] is False


def test_a_file_change_checkpoint_is_complete_only_when_its_snapshots_restore_the_file(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        upload_buffer(record_session(tmp_path, env), env)
    [run_id] = anvil.runs
    [change] = checkpoints(anvil, run_id, "claude_code.file_change")
    assert change.get("redactions", []) == [] and change["state"]["complete"] is True
    missing = {"path": "a.txt", "exists": False}
    text = {"path": "a.txt", "exists": True, "kind": "file", "size": 2, "sha256": "0" * 64, "content": "x\n"}
    large = {"path": "a.txt", "exists": True, "kind": "file", "size": 2, "sha256": "0" * 64, "omitted": "size"}
    link = {"path": "a.txt", "exists": True, "kind": "symlink", "target": "b"}
    other = {"path": "a.txt", "exists": True, "kind": "other"}

    def complete(before, after):
        records = [{"hook": "PreToolUse", "file": before, "payload": {"tool_use_id": "t"}},
                   {"hook": "PostToolUse", "file": after, "payload": {"tool_use_id": "t"}}]
        [step] = [s for s in upload._tool_steps("t", "Write", {}, {r["hook"]: r for r in records}, None)
                  if s["type"] == "state.checkpoint"]
        return step["payload"]["state"]["complete"]
    assert complete(missing, text) and complete(text, link)
    assert not complete(large, text) and not complete(text, large)
    # Neither a file nor a link: a FIFO, a socket or a device has nothing to restore from.
    assert not complete(other, text) and not complete(text, other)


def entry_at(kind: str, content, stamp: str, message_id: str = "msg_f", session: str = SESSION) -> dict:
    return {"type": kind, "version": SUPPORTED_CLAUDE_CODE, "sessionId": session, "timestamp": stamp,
            "message": {"id": message_id, "model": "m", "role": kind, "content": content}}


def test_a_forked_session_records_only_what_follows_its_session_start(tmp_path):
    """A fork has a new session ID and a new transcript that starts with a copy of the history."""
    fork = "5f0c7a52-3a1e-4d2a-9d6e-00000000f0f0"
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        work, transcript = tmp_path / "work", tmp_path / "fork.jsonl"
        work.mkdir()
        # Claude Code writes the fork's transcript only after its SessionStart.
        hooks.record(hook("SessionStart", work, transcript, source="fork", session_id=fork), env, str(HOOK))
        copied = [dict(e, timestamp="2026-01-01T00:00:00.000Z", sessionId=fork)
                  for e in transcript_entries(work) if e.get("type") in ("user", "assistant")]
        own = [entry_at("user", "fork", "2999-01-01T00:00:00.000Z", session=fork),
               entry_at("assistant", [{"type": "text", "text": "forked"}], "2999-01-01T00:00:00.001Z",
                        session=fork)]
        transcript.write_text("".join(json.dumps(e) + "\n" for e in copied + own))
        buffer = hooks.data_dir(env) / "sessions" / f"{fork}.jsonl"
        claimed = hooks.data_dir(env) / "uploading" / f"{fork}.1.jsonl"
        hooks.private_dir(claimed.parent)
        os.rename(buffer, claimed)
        result = upload_buffer(claimed, env)
    [run_id] = anvil.runs
    assert result["run_id"] == run_id and anvil.runs[run_id]["status"] == "sealed_complete"
    stored = anvil.events(run_id)
    assert [e["type"] for e in stored] == ["run.started", "state.checkpoint", "message.created",
                                           "message.created", "state.checkpoint", "run.completed"]
    started = stored[0]["payload"]["input"]
    assert (started["session_id"], started["source"], started["model"]) == (fork, "fork", "m")
    assert stored[2]["payload"]["content"] == "fork"


def test_copied_history_ends_at_the_first_call_this_session_has_hook_evidence_for():
    early = "2026-01-01T00:00:00.000Z"
    call = {"type": "tool_use", "id": "toolu_own", "name": "Bash", "input": {}}
    entries = [entry_at("user", "copied", early), entry_at("user", "mine", early),
               entry_at("assistant", [call], early), entry_at("user", "later", early)]
    records = [{"hook": "SessionStart", "recorded_at": 1.9e9, "payload": {}},
               {"hook": "PreToolUse", "payload": {"tool_use_id": "toolu_own"}}]
    # A clock that went backwards cannot drop a call the hooks saw, or anything after it.
    assert upload.own_entries(records, entries) == entries[2:]
    assert upload.own_entries(records[:1], entries) == []
    assert upload.own_entries([], entries) == entries


def test_copied_history_is_measured_from_the_sessions_first_start_not_a_compaction():
    # Compaction fires SessionStart again inside the same session, later on.
    records = [{"hook": "SessionStart", "recorded_at": 1000.0, "payload": {"source": "startup"}},
               {"hook": "SessionStart", "recorded_at": 2000.0, "payload": {"source": "compact"}}]
    before_compaction = [entry_at("user", "early", "1970-01-01T00:25:00.000Z"),
                         entry_at("assistant", [{"type": "text", "text": "early done"}],
                                  "1970-01-01T00:25:00.001Z")]
    after_compaction = [entry_at("user", "late", "1970-01-01T00:40:00.000Z")]
    entries = before_compaction + after_compaction
    assert upload.own_entries(records, entries) == entries


def test_a_dead_sessions_end_tree_is_the_one_recorded_when_its_resume_started(tmp_path, monkeypatch):
    started: list[Path] = []
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda args, **_: started.append(Path(args[-1])))
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        record_session(tmp_path, env, claim=False)
        work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
        hooks.record(hook("SessionStart", work, transcript, source="resume"), env, str(HOOK))
        [dead] = started
        # The resumed session is live and changes the tree before the dead one is uploaded.
        (work / "resumed.txt").write_text("written by the resume\n")
        (work / "a.txt").unlink()
        upload_buffer(dead, env)
    [run_id] = anvil.runs
    [end] = checkpoints(anvil, run_id, "claude_code.working_tree.end")
    paths = [f["path"] for f in end["state"]["files"]]
    assert "resumed.txt" not in paths and "a.txt" in paths
    assert end["state"]["unattributed_changes"] == []


def test_a_session_that_died_before_session_end_is_recorded_apart_from_its_resume(tmp_path, monkeypatch):
    started: list[Path] = []
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda args, **_: started.append(Path(args[-1])))
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        # Claude Code was killed: no SessionEnd, so the buffer was never handed off.
        leftover = record_session(tmp_path, env, claim=False)
        work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
        hooks.record(hook("SessionStart", work, transcript, source="resume"), env, str(HOOK))
        # The resume hands the dead session's buffer off and starts a fresh one.
        [dead] = started
        assert dead.parent.name == "uploading" and leftover.exists()
        assert [json.loads(line)["hook"] for line in leftover.read_text().splitlines()] == ["SessionStart"]
        with open(transcript, "a") as handle:
            for entry in (entry_at("user", "again", "2999-01-01T00:00:00.000Z"),
                          entry_at("assistant", [{"type": "text", "text": "again done"}],
                                   "2999-01-01T00:00:00.001Z")):
                handle.write(json.dumps(entry) + "\n")
        hooks.record(hook("SessionEnd", work, transcript, reason="other"), env, str(HOOK))
        _, resumed = started
        first, second = upload_buffer(dead, env), upload_buffer(resumed, env)
    assert (first["run_id"], second["run_id"]) == tuple(anvil.runs)
    dead_run = anvil.events(first["run_id"])
    assert anvil.runs[first["run_id"]]["status"] == "sealed_incomplete"
    assert [e["payload"]["detail"] for e in dead_run if e["type"] == "capture.gap"] == [
        "session ended without SessionEnd"]
    assert [e["payload"]["tool_name"] for e in dead_run if e["type"] == "tool.requested"] == ["Write", "Bash"]
    assert "again" not in json.dumps(dead_run)
    assert [e["type"] for e in dead_run][-2:] == ["state.checkpoint", "run.completed"]
    resumed_run = anvil.events(second["run_id"])
    assert anvil.runs[second["run_id"]]["status"] == "sealed_complete"
    assert [e["type"] for e in resumed_run] == ["run.started", "state.checkpoint", "message.created",
                                                "message.created", "state.checkpoint", "run.completed"]
    assert resumed_run[2]["payload"]["content"] == "again"


def test_compaction_inside_a_session_neither_splits_nor_refuses_its_run(tmp_path, monkeypatch):
    started: list[Path] = []
    monkeypatch.setattr(hooks.subprocess, "Popen", lambda args, **_: started.append(Path(args[-1])))
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env, claim=False)
        work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
        # Claude Code fires SessionStart again, in the same session, after compacting it.
        hooks.record(hook("SessionStart", work, transcript, source="compact"), env, str(HOOK))
        assert started == []
        claimed = hooks.private_dir(hooks.data_dir(env) / "uploading") / f"{SESSION}.1.jsonl"
        os.rename(buffer, claimed)
        result = upload_buffer(claimed, env)
    assert result["state"] == "seal_requested" and not result["acknowledged_incomplete"]
    assert anvil.runs[result["run_id"]]["status"] == "sealed_complete"


def test_a_buffer_holding_two_session_starts_is_a_gap_not_a_replay(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env)
        lines = buffer.read_text().splitlines()
        again = json.loads(lines[0])
        again["transcript_offset"] = 1
        buffer.write_text("\n".join([*lines, json.dumps(again)]) + "\n")
        result = upload_buffer(buffer, env)
    assert anvil.requests == [] and result["state"] == "capture_gap"
    assert [g["detail"] for g in gaps(env)] == ["session buffer holds more than one session"]


def test_an_event_the_schema_refuses_becomes_a_gap_in_a_sealed_run(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env)
        # A hook payload holding 1e999 is buffered as Infinity, which no event may carry.
        lines = [line.replace('"duration_ms":3', '"duration_ms":3,"tool_response":{"n":Infinity}')
                 if '"PostToolUse"' in line and '"toolu_2"' in line else line
                 for line in buffer.read_text().splitlines()]
        buffer.write_text("\n".join(lines) + "\n")
        result = upload_buffer(buffer, env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested" and result["acknowledged_incomplete"]
    assert anvil.runs[run_id]["status"] == "sealed_incomplete"
    [gap] = [e["payload"] for e in anvil.events(run_id) if e["type"] == "capture.gap"]
    assert gap["detail"] == "a tool.completed event could not be recorded"
    assert gaps(env) == []


def test_file_tool_results_drop_the_unbounded_original_file():
    entries = [{"type": "assistant", "message": {"id": "m", "content": [
        {"type": "tool_use", "id": "t1", "name": "Edit", "input": {}}]}}]
    snapshot = {"path": "x", "exists": True}
    records = [
        {"hook": "PreToolUse", "file": snapshot,
         "payload": {"tool_use_id": "t1", "tool_name": "Edit", "tool_input": {}}},
        {"hook": "PostToolUse", "file": snapshot, "payload": {
            "tool_use_id": "t1", "tool_name": "Edit", "tool_input": {},
            "tool_response": {"filePath": "x", "oldString": "a", "originalFile": "a" * 300_000}}}]
    [completed] = [s for s in plan(records, entries) if s["type"] == "tool.completed"]
    assert completed["payload"]["result"] == {"filePath": "x", "oldString": "a"}


def test_subagent_tool_calls_are_not_placed_on_the_main_thread():
    entries = [{"type": "assistant", "message": {"id": "m", "content": [
        {"type": "text", "text": "done"}]}}]
    records = [{"hook": kind, "payload": {"tool_use_id": "t9", "tool_name": "Bash", "tool_input": {},
                                          "agent_id": "a1", "agent_type": "general-purpose"}}
               for kind in ("PreToolUse", "PostToolUse")]
    described = [(s["type"], s["payload"].get("detail")) for s in plan(records, entries)]
    assert described == [("capture.gap", "session start was not recorded"),
                         ("message.created", None),
                         ("capture.gap", "subagent tool calls are not recorded")]


def test_unreachable_anvil_records_a_local_capture_gap_without_content(tmp_path):
    env = config(tmp_path, closed_url())
    buffer = record_session(tmp_path, env)
    result = upload_buffer(buffer, env)
    assert result["state"] == "capture_gap" and result["run_id"] is None
    [gap] = gaps(env)
    assert gap["session_id"] == SESSION and gap["reason"] == "exporter_failure"
    # A local record, not a v1 capture gap: it has no run, stream or sequence.
    assert "schema_version" not in gap and gap["format"] == "anvil-claude-code.local-gap.v1"
    assert not buffer.exists()
    stored = "".join(p.read_text() for p in hooks.data_dir(env).rglob("*") if p.is_file())
    assert SECRET not in stored


def test_the_verified_list_starts_at_the_minimum_and_is_ordered():
    assert VERIFIED_CLAUDE_CODE[0] == MINIMUM_CLAUDE_CODE == SUPPORTED_CLAUDE_CODE == "2.1.348"
    numbers = [tuple(int(part) for part in v.split(".")) for v in VERIFIED_CLAUDE_CODE]
    assert numbers == sorted(set(numbers))


@pytest.mark.parametrize("version", VERIFIED_CLAUDE_CODE)
def test_version_support_verified(version):
    assert version_support(version) == "verified"


@pytest.mark.parametrize("version", ["2.1.352", "2.1.1000", "2.2.0", "3.0.0", "10.0.0"])
def test_version_support_newer_unverified(version):
    assert version not in VERIFIED_CLAUDE_CODE
    assert version_support(version) == "unverified"


@pytest.mark.parametrize("version", ["2.1.347", "2.1.0", "2.0.999", "1.9.400", "0.0.0"])
def test_version_support_older(version):
    assert version_support(version) == "unsupported"


@pytest.mark.parametrize("version", [
    None, "", "2.1", "2", "2.1.348.1", "v2.1.348", "2.1.348-beta.1", "2.1.348+build", " 2.1.348",
    "2.1.348\n", "2.1.x", "2.1.0349", "02.1.349", "\uff12.1.349", "2.1.\u0663\u0665\u0660", "latest",
    2.1, 21348, ["2.1.348"], {"version": "2.1.348"}])
def test_version_support_malformed(version):
    assert version_support(version) == "unsupported"


LONG_DIGITS = "9" * 5000  # past Python's 4300-digit int conversion limit


def short_id(value: object) -> str:
    return repr(value)[:24]


@pytest.mark.parametrize("version", [
    "2.1." + LONG_DIGITS, LONG_DIGITS + ".0.0", "2." + LONG_DIGITS + ".0", "1." + LONG_DIGITS + ".0",
    "..", "2..348", ".1.348", "2.1.", "+2.1.348", "-2.1.348", "2.-1.348", "2.1.+349", "2.1.348 ",
    "\t2.1.348", "2 .1.348", "\uff12.1.0", "2.\u0661.349", "2.2.0-beta.1", "3.0.0-rc.1", "2.2.0+build.5",
    b"2.1.348", bytearray(b"2.1.348"), True, object()], ids=short_id)
def test_version_support_never_raises_on_odd_input(version):
    assert version_support(version) == "unsupported"


@pytest.mark.parametrize("version", ["2.1.999999999", "999999999.0.0", "2.999999999.0"])
def test_version_support_accepts_parts_of_up_to_nine_digits(version):
    assert version_support(version) == "unverified"


@pytest.mark.parametrize("version", ["2.1.1000000000", "1000000000.0.0", "2.1000000000.0"])
def test_version_support_refuses_parts_of_ten_digits_or_more(version):
    assert version_support(version) == "unsupported"


@pytest.mark.parametrize("version", VERIFIED_CLAUDE_CODE)
def test_a_verified_version_uploads_a_complete_run_without_a_version_gap(tmp_path, version):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, version=version), env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested" and not result["acknowledged_incomplete"]
    assert result["gaps"] == 0 and anvil.runs[run_id]["status"] == "sealed_complete"
    stored = anvil.events(run_id)
    assert stored[0]["payload"]["input"]["claude_code_version"] == version
    assert "capture.gap" not in [e["type"] for e in stored]
    assert gaps(env) == []


@pytest.mark.parametrize("version", ["2.1.352", "3.0.0"])
def test_a_newer_unverified_version_uploads_with_a_version_gap_and_seals_incomplete(tmp_path, version):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, version=version), env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested" and result["run_id"] == run_id
    assert result["acknowledged_incomplete"] and result["gaps"] == 1
    run = anvil.runs[run_id]
    assert run["status"] == "sealed_incomplete", run.get("seal_error")
    stored = anvil.events(run_id)
    # Everything a verified version records is still recorded; the gap comes
    # first, right after run.started, and qualifies the whole run.
    assert [e["type"] for e in stored] == [
        "run.started", "capture.gap", "state.checkpoint", "message.created", "tool.requested",
        "tool.completed", "state.checkpoint", "tool.requested", "tool.completed", "message.created",
        "state.checkpoint", "run.completed"]
    assert stored[0]["payload"]["input"]["claude_code_version"] == version
    gap = stored[1]["payload"]
    assert gap["reason"] == "unknown" and gap["after_sequence"] == 0
    assert gap["detail"] == (f"Claude Code {version} is not a verified version: its hook and "
                             "transcript formats are unverified")
    assert SECRET not in json.dumps(stored)
    # Nothing was lost locally: the run itself says what is unverified.
    assert gaps(env) == []


@pytest.mark.parametrize("version", ["2.1.347", "2.0.0", "1.0.0"])
def test_a_version_older_than_the_minimum_is_not_uploaded(tmp_path, version):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, version=version), env)
    assert anvil.requests == []
    assert result["state"] == "capture_gap" and result["run_id"] is None
    assert [g["detail"] for g in gaps(env)] == ["unsupported Claude Code version"]


@pytest.mark.parametrize("version", ["9.9", "v2.1.351", "2.1.351-beta.1", "\uff12.1.351"])
def test_a_malformed_version_is_not_uploaded(tmp_path, version):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, version=version), env)
    assert anvil.requests == []
    assert result["state"] == "capture_gap"
    [gap] = gaps(env)
    assert gap["detail"] == "unsupported Claude Code version"
    # The local gap holds no transcript content, not even the version string. Its
    # timestamp is left out: "19.953" contains "9.9", which made this test flaky.
    assert version not in json.dumps({k: v for k, v in gap.items() if k != "detected_at"})


@pytest.mark.parametrize("version", ["2.1." + LONG_DIGITS, LONG_DIGITS + ".0.0", "2..348",
                                     "+2.1.348", " 2.1.348", "\uff12.1.0", "2.2.0-beta.1"], ids=short_id)
def test_an_odd_version_takes_the_unsupported_path_not_a_crash(tmp_path, version):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        result = upload_buffer(record_session(tmp_path, env, version=version), env)
    assert anvil.requests == []
    assert result["state"] == "capture_gap" and result["run_id"] is None
    [gap] = gaps(env)
    assert gap["reason"] != "sdk_crash"
    assert gap["detail"] == "unsupported Claude Code version"


def test_missing_hook_evidence_becomes_a_gap_and_seals_incomplete(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env)
        # Drop the Bash call's PostToolUse record, as a hook that timed out would.
        lines = [line for line in buffer.read_text().splitlines()
                 if not ('"PostToolUse"' in line and '"toolu_2"' in line)]
        buffer.write_text("\n".join(lines) + "\n")
        result = upload_buffer(buffer, env)
    [run_id] = anvil.runs
    assert result["acknowledged_incomplete"] and result["gaps"] == 1
    assert anvil.runs[run_id]["status"] == "sealed_incomplete"
    [gap] = [e for e in anvil.events(run_id) if e["type"] == "capture.gap"]
    assert gap["payload"]["detail"] == "Bash call has no recorded outcome"
    assert gap["payload"]["after_sequence"] == gap["sequence"] - 1


def test_plan_never_invents_tool_events():
    entries = [
        {"type": "assistant", "message": {"id": "m", "content": [
            {"type": "tool_use", "id": "t1", "name": "Bash", "input": {}},
            {"type": "tool_use", "id": "t2", "name": "Read", "input": {}},
            {"type": "tool_use", "id": "t3", "name": "Edit", "input": {}}]}},
        {"type": "user", "message": {"content": [
            {"type": "tool_result", "tool_use_id": "t2", "content": "denied", "is_error": True}]}},
    ]
    def pre(call, name, **extra):
        return {"hook": "PreToolUse", "payload": {"tool_use_id": call, "tool_name": name,
                                                  "tool_input": {}}, **extra}
    records = [pre("t2", "Read"), pre("t3", "Edit", file={"path": "x", "exists": False}),
               {"hook": "PostToolUse", "payload": {"tool_use_id": "t3", "tool_name": "Edit",
                                                   "tool_response": {}}}]
    steps = plan(records, entries)
    described = [(s["type"], s["payload"].get("tool_name") or s["payload"].get("detail")) for s in steps]
    assert described == [
        ("capture.gap", "session start was not recorded"),
        ("capture.gap", "Bash call has no hook evidence"),
        ("tool.requested", "Read"), ("tool.failed", "Read"),
        ("tool.requested", "Edit"), ("tool.completed", "Edit"),
        ("capture.gap", "Edit call is missing file restore data"),
    ]


def test_snapshot_and_manifest_are_bounded_and_never_follow_links(tmp_path):
    (tmp_path / "big.bin").write_bytes(b"x" * (files.MAX_INLINE_BYTES + 1))
    (tmp_path / "blob").write_bytes(b"\xff\xfe")
    (tmp_path / "link").symlink_to("/etc/passwd")
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git" / "HEAD").write_text("ref")
    assert files.snapshot("big.bin", str(tmp_path))["omitted"] == "size"
    assert files.snapshot("blob", str(tmp_path))["omitted"] == "binary"
    assert files.snapshot("link", str(tmp_path)) == {
        "path": "link", "exists": True, "kind": "symlink", "target": "/etc/passwd"}
    assert files.snapshot("../outside", str(tmp_path))["outside_workspace"] is True
    tree = files.manifest(str(tmp_path))
    assert [f["path"] for f in tree["files"]] == ["big.bin", "blob"] and tree["complete"]


def test_hooks_do_nothing_unless_configured(tmp_path):
    env = config(tmp_path, closed_url())
    del env["ANVIL_API_KEY"]
    hooks.record(hook("SessionStart", tmp_path, tmp_path / "t.jsonl"), env, str(HOOK))
    assert list((tmp_path / "plugin-data").iterdir()) == []


def test_hooks_refuse_a_data_directory_others_can_read(tmp_path):
    env = config(tmp_path, closed_url())
    (tmp_path / "plugin-data" / "recorder").mkdir(mode=0o755)
    os.chmod(tmp_path / "plugin-data" / "recorder", 0o755)
    with pytest.raises(hooks.Unsafe):
        hooks.record(hook("SessionStart", tmp_path, tmp_path / "t.jsonl"), env, str(HOOK))


@pytest.mark.parametrize("stdin", [b"", b"not json", b"[]", json.dumps({"hook_event_name": "PreToolUse",
                                                                         "session_id": "../escape"}).encode()])
def test_hook_entry_point_prints_nothing_and_exits_zero(tmp_path, stdin):
    env = {"PATH": "/usr/bin:/bin", **config(tmp_path, closed_url())}
    done = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, env=env,
                          timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert list((tmp_path / "plugin-data").iterdir()) == []


def test_main_swallows_errors(monkeypatch):
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(b"{")))
    assert hooks.main(["anvil_hook.py"]) == 0


# /anvil-flag: a UserPromptSubmit hook records the flag and blocks the prompt.


def prompt(work: Path, transcript: Path, text: str) -> dict:
    return hook("UserPromptSubmit", work, transcript, prompt=text, prompt_id="p-1",
                permission_mode="default")


@pytest.mark.parametrize("text, reason", [
    ('/anvil-flag "broke the migration"', "broke the migration"),
    ("/anvil-flag broke the migration", "broke the migration"),
    ("  /anvil-flag   'single quoted'  ", "single quoted"),
    ("/anvil-recorder:anvil-flag namespaced", "namespaced"),
    ("/anvil-flag line one\nline two", "line one\nline two"),
    ('/anvil-flag "unbalanced', '"unbalanced'),
    ("/anvil-flag", ""),
    ('/anvil-flag ""', ""),
])
def test_flag_command_reason(text, reason):
    assert hooks.flag_reason(text) == reason


@pytest.mark.parametrize("text", ["go", "/anvil-flagger x", "please /anvil-flag x", "/other:anvil-flag x",
                                  "/anvil-recorder:anvil-flags x", "", None, 3])
def test_other_prompts_are_not_flags(text):
    assert hooks.flag_reason(text) is None


def test_other_prompts_pass_through_and_record_nothing(tmp_path):
    env = config(tmp_path, closed_url())
    assert hooks.prompt_submit(prompt(tmp_path, tmp_path / "t.jsonl", "go"), env) is None
    assert list((tmp_path / "plugin-data").iterdir()) == []


def test_a_flag_is_recorded_with_its_reason_time_and_transcript_position(tmp_path):
    env = config(tmp_path, closed_url())
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('{"type": "user"}\n')
    before = time.time()
    reply = hooks.prompt_submit(prompt(tmp_path, transcript, '/anvil-flag "broke the migration"'), env)
    # The prompt is blocked: it never reaches the model, and the user sees why.
    assert reply == {"decision": "block", "reason": "Anvil flag recorded: broke the migration"}
    [line] = (hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl").read_text().splitlines()
    item = json.loads(line)
    assert item["hook"] == hooks.FLAG and item["flag"] == {"reason": "broke the migration"}
    assert item["transcript_offset"] == transcript.stat().st_size
    assert before <= item["recorded_at"] <= time.time()
    assert item["payload"] == {"hook_event_name": hooks.FLAG, "session_id": SESSION,
                               "transcript_path": str(transcript)}


def test_a_long_flag_reason_is_cut_and_says_so(tmp_path):
    env = config(tmp_path, closed_url())
    hooks.prompt_submit(prompt(tmp_path, tmp_path / "t.jsonl", "/anvil-flag " + "x" * 10000), env)
    item = json.loads((hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl").read_text())
    assert item["flag"] == {"reason": "x" * hooks.MAX_FLAG_REASON, "reason_truncated": True}


def test_a_flag_without_a_reason_records_nothing_and_says_how_to_flag(tmp_path):
    env = config(tmp_path, closed_url())
    reply = hooks.prompt_submit(prompt(tmp_path, tmp_path / "t.jsonl", "/anvil-flag"), env)
    assert reply["decision"] == "block" and "nothing was recorded" in reply["reason"]
    assert "/anvil-flag <reason>" in reply["reason"]
    assert list((tmp_path / "plugin-data").iterdir()) == []


@pytest.mark.parametrize("missing", ["ANVIL_URL", "ANVIL_API_KEY", "ANVIL_PROJECT_ID", "CLAUDE_PLUGIN_DATA"])
def test_flagging_without_a_configured_recorder_says_nothing_was_recorded(tmp_path, missing):
    env = config(tmp_path, closed_url())
    del env[missing]
    reply = hooks.prompt_submit(prompt(tmp_path, tmp_path / "t.jsonl", "/anvil-flag broke"), env)
    assert reply == {"decision": "block",
                     "reason": "Anvil recorder is not configured, so nothing was recorded."}
    assert list((tmp_path / "plugin-data").iterdir()) == []


def test_a_flag_that_cannot_be_written_says_nothing_was_recorded(tmp_path):
    env = config(tmp_path, closed_url())
    # A recorder directory that is not a directory is refused, as every hook refuses it.
    (tmp_path / "plugin-data" / "recorder").write_text("")
    reply = hooks.prompt_submit(prompt(tmp_path, tmp_path / "t.jsonl", "/anvil-flag broke"), env)
    failed = {"decision": "block", "reason": "Anvil could not record this flag, so nothing was recorded."}
    assert reply == failed
    (tmp_path / "plugin-data" / "recorder").unlink()
    escape = dict(prompt(tmp_path, tmp_path / "t.jsonl", "/anvil-flag broke"), session_id="../escape")
    assert hooks.prompt_submit(escape, env) == failed
    assert list((tmp_path / "plugin-data").iterdir()) == []


@pytest.mark.parametrize("configured", [True, False])
def test_hook_entry_point_blocks_a_flag_prompt_and_exits_zero(tmp_path, configured):
    env = {"PATH": "/usr/bin:/bin", **config(tmp_path, closed_url())}
    if not configured:
        del env["ANVIL_URL"]
    stdin = json.dumps(prompt(tmp_path, tmp_path / "t.jsonl", "/anvil-flag broke it")).encode()
    done = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, env=env,
                          timeout=30)
    assert (done.returncode, done.stderr) == (0, b"")
    reply = json.loads(done.stdout)
    assert reply["decision"] == "block"
    assert ("flag recorded" in reply["reason"]) is configured


def test_hook_entry_point_prints_nothing_for_an_ordinary_prompt(tmp_path):
    env = {"PATH": "/usr/bin:/bin", **config(tmp_path, closed_url())}
    stdin = json.dumps(prompt(tmp_path, tmp_path / "t.jsonl", "go")).encode()
    done = subprocess.run([sys.executable, str(HOOK)], input=stdin, capture_output=True, env=env,
                          timeout=30)
    assert (done.returncode, done.stdout, done.stderr) == (0, b"", b"")
    assert list((tmp_path / "plugin-data").iterdir()) == []


def flag_record(reason: str, position: int, at: float = 1_700_000_000.0) -> dict:
    return {"hook": hooks.FLAG, "recorded_at": at, "flag": {"reason": reason}, "position": position,
            "payload": {"hook_event_name": hooks.FLAG, "session_id": SESSION}}


def test_plan_places_each_flag_after_the_transcript_entries_written_before_it(tmp_path):
    entries = transcript_entries(tmp_path)
    start = {"hook": "SessionStart", "recorded_at": 1.0, "tree": {"files": [], "complete": True},
             "payload": {"hook_event_name": "SessionStart", "cwd": str(tmp_path)}}
    absent = {"path": "a.txt", "exists": False}
    records = [start, *[{"hook": kind, "file": absent,
                         "payload": {"tool_use_id": call, "tool_name": name, "tool_input": {}}}
                        for call, name in (("toolu_1", "Write"), ("toolu_2", "Bash"))
                        for kind in ("PreToolUse", "PostToolUse")],
               # After the Write call and its result, then twice after the last reply.
               flag_record("after write", 5), flag_record("first", len(entries), 1_700_000_001.5),
               flag_record("second", len(entries)), flag_record("at start", 0)]
    steps = plan(records, entries)
    summary = [(s["type"], s["payload"].get("label") or s["payload"].get("tool_name")
                or s["payload"].get("role")) for s in steps]
    assert summary == [
        ("state.checkpoint", "claude_code.working_tree.start"),
        ("state.checkpoint", "claude_code.flag"),
        ("message.created", "user"),
        ("tool.requested", "Write"), ("tool.completed", "Write"),
        ("state.checkpoint", "claude_code.file_change"),
        ("state.checkpoint", "claude_code.flag"),
        ("tool.requested", "Bash"), ("tool.completed", "Bash"),
        ("message.created", "assistant"),
        ("state.checkpoint", "claude_code.flag"), ("state.checkpoint", "claude_code.flag")]
    flags = [s for s in steps if s["payload"].get("label") == "claude_code.flag"]
    assert [f["payload"]["state"]["reason"] for f in flags] == ["at start", "after write", "first", "second"]
    assert all("call" not in f for f in flags)
    assert flags[0]["payload"]["state"] == {
        "reason": "at start", "flagged_at": "2023-11-14T22:13:20.000Z",
        "last_message_id": None, "last_tool_use_id": None}
    assert flags[1]["payload"]["state"]["last_message_id"] == "msg_1"
    assert flags[1]["payload"]["state"]["last_tool_use_id"] == "toolu_1"
    assert flags[2]["payload"]["state"] == {
        "reason": "first", "flagged_at": "2023-11-14T22:13:21.500Z",
        "last_message_id": "msg_3", "last_tool_use_id": "toolu_2"}


def test_flags_are_uploaded_in_transcript_order_with_their_reasons_redacted(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        buffer = record_session(tmp_path, env, claim=False)
        work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
        # Flag after the first reply, by cutting the transcript back to it, then
        # twice at the end: the second reason names a credential.
        full = transcript.read_text()
        lines = full.splitlines(keepends=True)
        transcript.write_text("".join(lines[:5]))
        hooks.prompt_submit(prompt(work, transcript, '/anvil-flag "wrote the wrong file"'), env)
        transcript.write_text(full)
        hooks.prompt_submit(prompt(work, transcript, "/anvil-flag broke the migration"), env)
        hooks.prompt_submit(prompt(work, transcript, f"/anvil-flag leaked DB_PASSWORD={SECRET}"), env)
        claimed = hooks.private_dir(hooks.data_dir(env) / "uploading") / f"{SESSION}.1.jsonl"
        os.rename(buffer, claimed)
        result = upload_buffer(claimed, env)
    [run_id] = anvil.runs
    assert result["state"] == "seal_requested" and not result["acknowledged_incomplete"]
    assert anvil.runs[run_id]["status"] == "sealed_complete"
    stored = anvil.events(run_id)
    kinds = [e["payload"].get("label") or e["type"] for e in stored]
    assert kinds == [
        "run.started", "claude_code.working_tree.start", "message.created", "tool.requested",
        "tool.completed", "claude_code.file_change", "claude_code.flag", "tool.requested",
        "tool.completed", "message.created", "claude_code.flag", "claude_code.flag",
        "claude_code.working_tree.end", "run.completed"]
    flags = [e["payload"] for e in stored if e["payload"].get("label") == "claude_code.flag"]
    assert [f["state"]["reason"] for f in flags] == [
        "wrote the wrong file", "broke the migration", "leaked DB_PASSWORD=[REDACTED]"]
    assert [(f["state"]["last_message_id"], f["state"]["last_tool_use_id"]) for f in flags] == [
        ("msg_1", "toolu_1"), ("msg_3", "toolu_2"), ("msg_3", "toolu_2")]
    assert flags[2]["redactions"] == ["/state/reason"]
    assert all(f["replay_safe"] is False and "invocation_id" not in f for f in flags)
    assert SECRET.encode() not in b"".join(anvil.bodies)


def test_a_flag_in_a_resumed_session_is_placed_within_that_sessions_transcript(tmp_path):
    with LocalAnvil(KEY) as anvil:
        env = config(tmp_path, anvil.url)
        upload_buffer(record_session(tmp_path, env), env)
        work, transcript = tmp_path / "work", tmp_path / "transcript.jsonl"
        hooks.record(hook("SessionStart", work, transcript, source="resume"), env, str(HOOK))
        hooks.prompt_submit(prompt(work, transcript, "/anvil-flag before anything"), env)
        with open(transcript, "a") as handle:
            for kind, content in (("user", "again"), ("assistant", [{"type": "text", "text": "done"}])):
                handle.write(json.dumps({"type": kind, "version": SUPPORTED_CLAUDE_CODE, "sessionId": SESSION,
                                         "message": {"id": "msg_9", "model": "m", "role": kind,
                                                     "content": content}}) + "\n")
        hooks.prompt_submit(prompt(work, transcript, "/anvil-flag after again"), env)
        claimed = hooks.data_dir(env) / "uploading" / f"{SESSION}.2.jsonl"
        os.rename(hooks.data_dir(env) / "sessions" / f"{SESSION}.jsonl", claimed)
        upload_buffer(claimed, env)
    stored = anvil.events(list(anvil.runs)[1])
    assert [e["payload"].get("label") or e["type"] for e in stored] == [
        "run.started", "claude_code.working_tree.start", "claude_code.flag", "message.created",
        "message.created", "claude_code.flag", "claude_code.working_tree.end", "run.completed"]
