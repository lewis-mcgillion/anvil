"""ANVIL-067: the server's mandatory capture policy.

The canary is a single recognisable string. Every test asserts it is absent
from whatever surface is under examination, so a regression shows up as the
secret itself appearing somewhere, which is the failure that actually matters.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

import pytest

from anvil_server.events import Event, apply_policy
from anvil_server.policy import MARKER, PolicyError, enforce

# The linear-time guard is shared with the SDK's copy of these tests.
sys.path.append(str(Path(__file__).resolve().parents[2] / "sdk" / "python" / "tests"))
from linear_time import assert_linear_time, repeated  # noqa: E402

CANARY = "sk-canary0123456789abcdefghij"
RUN = UUID("0199b167-0000-7000-8000-000000000021")
STREAM = UUID("0199b167-0000-7000-8000-000000000031")


def event(payload, *, event_type="tool.requested", replay_safe=True):
    return Event(schema_version="1", event_id=UUID("0199b167-0000-7000-8000-00000000e001"),
                 run_id=RUN, stream_id=STREAM, sequence=0, type=event_type,
                 occurred_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
                 payload=payload, replay_safe=replay_safe)


def scan(text):
    enforce("tool.requested", {"text": text})


class TestCredentialKeys:
    """A credential-named key is removed whatever its value looks like."""

    @pytest.mark.parametrize("key", [
        "authorization", "Authorization", "api_key", "apiKey", "API-KEY",
        "access_token", "refresh_token", "id_token", "client_secret", "secret",
        "password", "passwd", "passphrase", "private_key", "session_key",
        "cookie", "Set-Cookie", "credential", "bearer",
    ])
    def test_a_credential_named_field_never_survives(self, key):
        result, redacted = enforce("tool.requested", {"arguments": {key: CANARY}})
        assert CANARY not in json.dumps(result)
        assert result["arguments"][key] == MARKER
        assert redacted == [f"/arguments/{key}"]

    def test_a_redacted_field_is_replaced_not_dropped(self):
        # Dropping it would make a removed credential indistinguishable from
        # one that was never sent, which hides a real policy violation.
        result, _ = enforce("tool.requested", {"arguments": {"api_key": CANARY}})
        assert "api_key" in result["arguments"]

    def test_an_innocent_field_is_untouched(self):
        result, redacted = enforce("tool.requested",
                                   {"tool_name": "lookup", "arguments": {"sku": "ABC"}})
        assert result["arguments"]["sku"] == "ABC"
        assert redacted == []

    @pytest.mark.parametrize("key", ["tokenizer", "sort_key", "keyboard",
                                     "secretariat", "cookbook", "authority"])
    def test_a_key_that_merely_contains_a_credential_word_is_kept(self, key):
        # A false positive silently destroys real evidence, and nobody finds
        # out until they need the data, so matching is word-aware.
        result, redacted = enforce("tool.requested", {"arguments": {key: "value"}})
        assert result["arguments"][key] == "value"
        assert redacted == []


class TestCredentialValues:
    """A credential-shaped value is removed even under an innocent key."""

    @pytest.mark.parametrize("value", [
        "Bearer abcdefghijklmnop",
        "sk-abcdefghijklmnopqrstuvwx",
        "AKIAIOSFODNN7EXAMPLE",
        "ghp_abcdefghijklmnopqrstuvwxyz0123",
        "xoxb-1234567890-abcdefghij",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27u",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEow==\n-----END RSA PRIVATE KEY-----",
        "api_key=supersecretvalue",
    ])
    def test_a_credential_shaped_value_is_removed(self, value):
        result, redacted = enforce("tool.requested", {"arguments": {"note": value}})
        assert value not in json.dumps(result)
        assert redacted == ["/arguments/note"]

    def test_a_credential_inside_prose_is_removed_without_losing_the_prose(self):
        text = f"retrying with Bearer {'a' * 20} after a timeout"
        result, _ = enforce("tool.requested", {"arguments": {"note": text}})
        assert "a" * 20 not in result["arguments"]["note"]
        assert result["arguments"]["note"].startswith("retrying with ")
        assert result["arguments"]["note"].endswith(" after a timeout")

    def test_ordinary_text_is_not_mangled(self):
        prose = "looked up SKU ABC and returned 3 results"
        result, redacted = enforce("tool.requested", {"arguments": {"note": prose}})
        assert result["arguments"]["note"] == prose and redacted == []


class TestStructures:
    def test_credentials_are_found_at_any_depth(self):
        payload = {"arguments": {"a": [{"b": {"headers": {"authorization": CANARY}}}]}}
        result, redacted = enforce("tool.requested", payload)
        assert CANARY not in json.dumps(result)
        assert redacted == ["/arguments/a/0/b/headers/authorization"]

    def test_pointers_escape_reserved_characters(self):
        result, redacted = enforce("tool.requested", {"arguments": {"a/b~c": {"token": CANARY}}})
        assert redacted == ["/arguments/a~1b~0c/token"]
        assert CANARY not in json.dumps(result)

    def test_excessive_nesting_is_refused(self):
        payload: dict = {"arguments": {}}
        node = payload["arguments"]
        for _ in range(80):
            node["next"] = {}
            node = node["next"]
        with pytest.raises(PolicyError):
            enforce("tool.requested", payload)

    def test_the_callers_payload_is_never_mutated(self):
        # A rejected batch must not leave a half-scrubbed object behind.
        payload = {"arguments": {"api_key": CANARY}}
        enforce("tool.requested", payload)
        assert payload["arguments"]["api_key"] == CANARY

    def test_non_string_keys_are_refused(self):
        with pytest.raises(PolicyError):
            enforce("tool.requested", {"arguments": {1: "value"}})


class TestReplayEligibility:
    """Redacting removes replay eligibility, because the evidence is gone."""

    def test_server_redaction_marks_the_payload_unsafe(self):
        result, _ = enforce("tool.requested",
                            {"arguments": {"api_key": CANARY}, "replay_safe": True})
        assert result["replay_safe"] is False

    def test_an_untouched_payload_keeps_its_declared_eligibility(self):
        result, _ = enforce("tool.requested",
                            {"arguments": {"sku": "ABC"}, "replay_safe": True})
        assert result["replay_safe"] is True

    def test_the_policy_can_never_grant_eligibility(self):
        result, _ = enforce("tool.requested",
                            {"arguments": {"sku": "ABC"}, "replay_safe": False})
        assert result["replay_safe"] is False

    def test_client_declared_redactions_are_preserved(self):
        # The server cannot observe what was removed before export, and must
        # not drop that fact from the record.
        result, _ = enforce("tool.requested",
                            {"arguments": {"api_key": CANARY}, "redactions": ["/result"]})
        assert result["redactions"] == ["/arguments/api_key", "/result"]

    def test_a_malformed_redaction_list_is_refused(self):
        with pytest.raises(PolicyError):
            enforce("tool.requested", {"arguments": {}, "redactions": "/result"})


class TestDeclaredRedactions:
    """Declared redactions are JSON pointers, never a side channel for data."""

    SECRET = "sk-live-AAAAAAAAAAAAAAAAAAAA"

    @pytest.mark.parametrize("declared", [
        [SECRET],
        [f"/{SECRET}"],
        ["/messages/0", f"/note/{SECRET}"],
        ["/headers/Bearer abcdefghijklmnop"],
        [{"a": 1}],
        [1, "x"],
        [None],
        [["/a"]],
        ["messages/0"],
        [""],
        ["/bad~2escape"],
        ["/trailing~"],
    ])
    def test_a_declared_entry_that_is_not_a_clean_pointer_is_refused(self, declared):
        with pytest.raises(PolicyError) as raised:
            enforce("message.created", {"content": "hi", "redactions": declared})
        assert "sk-" not in str(raised.value)
        assert "Bearer" not in str(raised.value)

    def test_a_secret_declared_as_a_redaction_is_refused_without_quoting_it(self):
        with pytest.raises(PolicyError) as raised:
            enforce("message.created", {"redactions": [self.SECRET]})
        assert "sk-live-" not in str(raised.value)

    def test_the_batch_path_refuses_it_too(self):
        with pytest.raises(PolicyError):
            apply_policy([event({"content": "hi", "redactions": [{"a": 1}]},
                                event_type="message.created")])

    def test_a_valid_declared_pointer_is_kept(self):
        result, redacted = enforce("message.created",
                                   {"content": "hi", "redactions": ["/messages/0/content"]})
        assert result["redactions"] == ["/messages/0/content"]
        assert redacted == []

    def test_escaped_and_credential_named_pointers_are_kept(self):
        declared = ["/a~1b/c~0d", "/arguments/api_key"]
        result, _ = enforce("tool.requested", {"arguments": {}, "redactions": declared})
        assert result["redactions"] == sorted(declared)

    def test_declared_pointers_merge_with_the_servers_own(self):
        result, redacted = enforce("message.created", {
            "redactions": ["/messages/0/content"], "note": self.SECRET})
        assert result["redactions"] == ["/messages/0/content", "/note"]
        assert result["note"] == MARKER
        assert redacted == ["/note"]

    def test_without_declared_pointers_the_server_records_its_own(self):
        stored = apply_policy([event({"note": self.SECRET}, event_type="message.created")])[0]
        assert stored.payload["note"] == MARKER
        assert stored.payload["redactions"] == ["/note"]
        assert stored.replay_safe is False
        assert self.SECRET not in json.dumps(stored.payload)


class TestBatchEnforcement:
    """No write path reaches storage around the policy."""

    def test_every_event_in_a_batch_is_enforced(self):
        events = [event({"tool_name": "t", "arguments": {"api_key": CANARY}})]
        enforced = apply_policy(events)
        assert CANARY not in json.dumps(enforced[0].payload)
        assert enforced[0].replay_safe is False

    def test_enforcement_does_not_mutate_the_submitted_events(self):
        events = [event({"tool_name": "t", "arguments": {"api_key": CANARY}})]
        apply_policy(events)
        assert events[0].payload["arguments"]["api_key"] == CANARY

    def test_the_content_hash_commits_to_what_was_stored(self):
        from anvil_server.events import event_hash

        submitted = event({"tool_name": "t", "arguments": {"api_key": CANARY}})
        stored = apply_policy([submitted])[0]
        # Hashing the submitted payload would let a recording's identity
        # attest to bytes the server deliberately never kept.
        assert event_hash(stored) != event_hash(submitted)
        assert event_hash(stored) == event_hash(apply_policy([submitted])[0])

    def test_an_event_the_policy_cannot_make_safe_is_rejected(self):
        payload: dict = {"tool_name": "t", "arguments": {}}
        node = payload["arguments"]
        for _ in range(80):
            node["next"] = {}
            node = node["next"]
        with pytest.raises(PolicyError):
            apply_policy([event(payload)])


class TestErrorsDoNotLeak:
    def test_a_policy_error_never_quotes_the_payload(self):
        # An error that quotes what it rejected leaks the exact secret the
        # policy exists to remove, into logs and into the client's response.
        with pytest.raises(PolicyError) as raised:
            enforce("tool.requested", {"arguments": {"api_key": CANARY}, "redactions": CANARY})
        assert CANARY not in str(raised.value)


class TestPrivateKeyBlocks:
    """The private-key pattern must stay linear on adversarial input."""

    HEADER = "-----BEGIN PRIVATE KEY-----"

    def test_repeated_unterminated_headers_are_scanned_in_linear_time(self):
        def scan_content(text):
            enforce("message.created", {"role": "user", "content": text})

        assert_linear_time(scan_content, repeated("", self.HEADER))
        content = self.HEADER * (200 * 1024 // len(self.HEADER))
        result, redacted = enforce("message.created", {"role": "user", "content": content})
        assert result["content"] == content and redacted == []

    def test_a_complete_block_inside_prose_is_redacted(self):
        text = ("before -----BEGIN RSA PRIVATE KEY----- MIIEow== "
                "-----END RSA PRIVATE KEY----- after")
        result, redacted = enforce("message.created",
                                   {"role": "user", "content": text, "replay_safe": True})
        assert result["content"] == f"before {MARKER} after"
        assert "/content" in result["redactions"] and redacted == ["/content"]
        assert result["replay_safe"] is False

    def test_a_lone_unterminated_header_is_left_alone(self):
        text = f"{self.HEADER} hello"
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []
        assert "redactions" not in result

    def test_each_block_ends_at_its_own_footer(self):
        block = "-----BEGIN EC PRIVATE KEY-----\nabc\n-----END EC PRIVATE KEY-----"
        text = f"{self.HEADER} x {block} middle {block} tail {self.HEADER}"
        result, _ = enforce("message.created", {"content": text})
        assert result["content"] == f"{MARKER} middle {MARKER} tail {self.HEADER}"


class TestDocumentedCredentialShapes:
    """#278: credential shapes the policy documents but used to let through."""

    def test_assignments_with_a_credential_word_anywhere_in_the_name(self):
        payload = {"env": "client_secret=abc123def456 AWS_SECRET_ACCESS_KEY=abcdefghijkl",
                   "replay_safe": True}
        result, redacted = enforce("tool.requested", payload)
        assert "abc123def456" not in result["env"] and "abcdefghijkl" not in result["env"]
        assert f"client_secret={MARKER}" in result["env"]
        assert f"AWS_SECRET_ACCESS_KEY={MARKER}" in result["env"]
        assert redacted == ["/env"] and result["redactions"] == ["/env"]
        assert result["replay_safe"] is False

    @pytest.mark.parametrize("arguments, secret", [
        ('{"password": "hunter2hunter2"}', "hunter2hunter2"),
        ('{"api_key":"zzzz9999yyyy"}', "zzzz9999yyyy"),
        ('{"auth": {"clientSecret": "s3cr3tvalue"}}', "s3cr3tvalue"),
    ])
    def test_a_json_encoded_credential_inside_a_string(self, arguments, secret):
        result, redacted = enforce("tool.requested", {"arguments": arguments})
        assert secret not in result["arguments"]
        assert MARKER in result["arguments"]
        assert isinstance(result["arguments"], str)
        assert redacted == ["/arguments"]

    def test_the_redacted_string_keeps_its_shape(self):
        result, _ = enforce("tool.requested", {"a": '{"password": "hunter2hunter2", "n": 1}',
                                                "b": "user=bob password: hunter2hunter2 x"})
        assert result["a"] == f'{{"password": "{MARKER}", "n": 1}}'
        assert result["b"] == f"user=bob password: {MARKER} x"

    def test_a_credential_named_header_pair_loses_its_value_but_keeps_its_name(self):
        payload = {"headers": [{"name": "X-Api-Key", "value": "abcd1234efgh"}]}
        result, redacted = enforce("tool.requested", payload)
        assert result["headers"][0] == {"name": "X-Api-Key", "value": MARKER}
        assert redacted == ["/headers/0/value"]
        assert result["redactions"] == ["/headers/0/value"]

    def test_a_credential_named_pair_at_the_payload_root(self):
        result, redacted = enforce("tool.requested", {"name": "Authorization", "value": "x" * 12})
        assert result["value"] == MARKER and result["name"] == "Authorization"
        assert redacted == ["/value"]

    @pytest.mark.parametrize("name", ["Content-Type", "Accept", "X-Request-ID"])
    def test_an_innocent_header_pair_is_untouched(self, name):
        payload = {"headers": [{"name": name, "value": "application/json"}]}
        result, redacted = enforce("tool.requested", payload)
        assert result == payload and redacted == []

    def test_the_password_in_url_userinfo(self):
        result, redacted = enforce("tool.requested",
                                   {"url": "https://admin:s3cretpw99@db.internal/x"})
        assert "s3cretpw99" not in result["url"]
        assert result["url"].endswith("@db.internal/x")
        assert result["url"].startswith("https://admin:")
        assert redacted == ["/url"]

    @pytest.mark.parametrize("url", [
        "https://db.internal:5432/x?user=admin",
        "https://admin@db.internal/x",
        "mailto:someone@example.com",
    ])
    def test_a_url_without_a_password_is_untouched(self, url):
        result, redacted = enforce("tool.requested", {"url": url})
        assert result["url"] == url and redacted == []

    def test_innocent_names_stay_as_they_are(self):
        payload = {"tokenizer": "bpe", "sort_key": "a",
                   "cfg": "tokenizer=bpe-large-v2 sort_key=created_at_desc",
                   "replay_safe": True}
        result, redacted = enforce("tool.requested", payload)
        assert result == payload and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("", "a_secret_", ""),
        ("https://", "a", ""),
        ("x", ":", ""),
        ('"', 'password"', ""),
        ("", "a=", ""),
        ("", "/", "a"),
    ])
    def test_adversarial_strings_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))
        value = prefix + unit * 50_000 + suffix
        result, _ = enforce("tool.requested", {"text": value})
        if "=" not in value and ":" not in value:
            assert result["text"] == value


class TestMoreCredentialShapes:
    """#446: quoted values, glued names, Basic auth and YAML block scalars."""

    @pytest.mark.parametrize("text, kept, secret", [
        ('export AWS_SECRET_ACCESS_KEY="wJalrXUtnFEMIK7MDENG"', "export AWS_SECRET_ACCESS_KEY=",
         "wJalrXUtnFEMIK7MDENG"),
        ('DB_PASSWORD="correct horse battery staple"', "DB_PASSWORD=", "correct horse"),
        ("API_TOKEN='tok-1234567890'", "API_TOKEN=", "tok-1234567890"),
        ('password: "hunter2hunter2"', "password: ", "hunter2hunter2"),
        ("client_secret = 'abc def ghi'", "client_secret = ", "abc def ghi"),
    ])
    def test_a_quoted_value_after_a_credential_name(self, text, kept, secret):
        result, redacted = enforce("tool.requested", {"cmd": text, "replay_safe": True})
        assert secret not in result["cmd"]
        assert result["cmd"].startswith(kept)
        assert MARKER in result["cmd"]
        assert redacted == ["/cmd"] and result["replay_safe"] is False

    def test_the_quotes_and_the_rest_of_the_line_are_kept(self):
        result, _ = enforce("tool.requested",
                            {"cmd": "A_TOKEN='abcdefgh' B_PASSWORD=\"ijklmnop\" ./run.sh"})
        assert result["cmd"] == f"A_TOKEN='{MARKER}' B_PASSWORD=\"{MARKER}\" ./run.sh"

    @pytest.mark.parametrize("text", [
        'tokenizer="bpe-large-v2"', "sort_key='created_at_desc'",
        'max_tokens="409600"', 'model: "claude-opus-5"', 'password: "short"',
    ])
    def test_a_quoted_value_after_an_innocent_or_short_value_is_kept(self, text):
        result, redacted = enforce("tool.requested", {"cmd": text})
        assert result["cmd"] == text and redacted == []

    @pytest.mark.parametrize("text, kept", [
        ("PGPASSWORD=s3cretpw99 psql -h db", "PGPASSWORD="),
        ("MYSQLPASSWD=s3cretpw99", "MYSQLPASSWD="),
        ("GITHUBTOKEN=abcdefgh1234", "GITHUBTOKEN="),
        ("APPSECRET: abcdefgh1234", "APPSECRET: "),
        ('PGPASSWORD="s3cret pw99"', "PGPASSWORD="),
    ])
    def test_a_credential_word_glued_to_the_end_of_a_name(self, text, kept):
        result, redacted = enforce("tool.requested", {"env": text})
        assert "s3cret" not in result["env"] and "abcdefgh1234" not in result["env"]
        assert result["env"].startswith(kept + ("\"" if '"' in text else "") + MARKER)
        assert redacted == ["/env"]

    def test_a_glued_credential_key_is_redacted_too(self):
        result, redacted = enforce("tool.requested", {"env": {"PGPASSWORD": "s3cretpw99"}})
        assert result["env"]["PGPASSWORD"] == MARKER and redacted == ["/env/PGPASSWORD"]

    @pytest.mark.parametrize("name", [
        "max_tokens", "tokenizer", "tokens", "maxtokens", "num_tokens", "sort_key",
        "secretariat", "passwordless", "tokenize", "secrets_manager_region",
    ])
    def test_a_name_that_only_contains_a_credential_word_is_kept(self, name):
        payload = {"cfg": f"{name}=abcdefgh1234", name: "abcdefgh1234"}
        result, redacted = enforce("tool.requested", payload)
        assert result == payload and redacted == []

    @pytest.mark.parametrize("text, kept", [
        ("Authorization: Basic dXNlcjpwYXNzd29yZA==", "Authorization: Basic "),
        ("curl -H 'authorization: basic dXNlcjpwYXNzd29yZA==' x", "curl -H 'authorization: basic "),
        ("Proxy-Authorization: Basic dXNlcjpwYXNzd29yZA== next", "Proxy-Authorization: Basic "),
    ])
    def test_basic_authorization_credentials(self, text, kept):
        result, redacted = enforce("tool.requested", {"log": text})
        assert "dXNlcjpwYXNzd29yZA" not in result["log"]
        assert result["log"].startswith(kept + MARKER)
        assert redacted == ["/log"]

    @pytest.mark.parametrize("text", [
        "Basic information about the account",
        "the basic authorization model is described below",
        "WWW-Authenticate: Basic realm=example",
    ])
    def test_the_word_basic_on_its_own_is_kept(self, text):
        result, redacted = enforce("tool.requested", {"log": text})
        assert result["log"] == text and redacted == []

    @pytest.mark.parametrize("indicator", ["|", ">", "|-", ">+", "|2"])
    def test_a_yaml_block_scalar_under_a_credential_name(self, indicator):
        text = (f"db:\n  host: db.internal\n  password: {indicator}\n"
                "    correct horse\n\n    battery staple\n  port: 5432\n")
        result, redacted = enforce("tool.requested", {"config": text})
        assert "horse" not in result["config"] and "staple" not in result["config"]
        assert result["config"] == (f"db:\n  host: db.internal\n  password: {indicator}\n"
                                    f"    {MARKER}\n  port: 5432\n")
        assert redacted == ["/config"]

    def test_a_yaml_block_at_the_end_of_the_string(self):
        result, _ = enforce("tool.requested", {"config": "client_secret: |\n  abcdefgh\n  ijkl"})
        assert result["config"] == f"client_secret: |\n  {MARKER}"

    @pytest.mark.parametrize("text", [
        "description: |\n  a long multi-line\n  description\n",
        "tokenizer: >\n  bpe-large-v2\n",
        "password: |\n  short\nnext: 1\n",
        "password: |\nnot_indented: value\n",
    ])
    def test_an_innocent_short_or_empty_yaml_block_is_kept(self, text):
        result, redacted = enforce("tool.requested", {"config": text})
        assert result["config"] == text and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("", 'a="', ""),
        ("", "a='", ""),
        ('password="', "a", ""),
        ("", 'password="', ""),
        ("x", "a", "password="),
        ("", "password: |\n", ""),
        ("password: |\n", "  a\n", ""),
        ("", "  password: |\n", ""),
        ("", "".join(" " * (i % 60) + "password: |\n" for i in range(60)), ""),
        ("", "password: |\n" + "\n" * 50, ""),
        ("", "a=\" a=' ", ""),
        ("", 'password="\\', ""),
        ("", " ", "password: |"),
        ("", "authorization: Basic ", ""),
        ("Authorization: Basic ", "A", ""),
        ("", "a", "token=abcdefgh"),
    ])
    def test_new_shapes_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))


class TestCredentialShapeBoundaries:
    """#447 review: YAML list items, Basic across lines, and each floor pinned."""

    @pytest.mark.parametrize("text, expected", [
        ("users:\n  - password: |\n      supersecretvalue\n    role: admin\n    name: bob\n",
         f"users:\n  - password: |\n      {MARKER}\n    role: admin\n    name: bob\n"),
        ("apps:\n  - client_secret: >\n      abcdefghijkl\n    scope: read\n  - name: other\n",
         f"apps:\n  - client_secret: >\n      {MARKER}\n    scope: read\n  - name: other\n"),
        ("- password: |-\n    supersecretvalue\n  role: admin\n",
         f"- password: |-\n    {MARKER}\n  role: admin\n"),
    ])
    def test_a_yaml_list_item_block_ends_at_the_key_column(self, text, expected):
        result, redacted = enforce("tool.requested", {"config": text})
        assert result["config"] == expected and redacted == ["/config"]

    def test_a_yaml_block_in_a_nested_map_keeps_its_siblings(self):
        text = ("a:\n  b:\n    password: |\n      supersecretvalue\n"
                "    user: bob\n  c: 1\nd: 2\n")
        result, _ = enforce("tool.requested", {"config": text})
        assert result["config"] == ("a:\n  b:\n    password: |\n      "
                                    f"{MARKER}\n    user: bob\n  c: 1\nd: 2\n")

    def test_a_yaml_block_header_with_a_comment(self):
        result, _ = enforce("tool.requested",
                            {"config": "password: |  # database\n  supersecretvalue\nport: 1\n"})
        assert result["config"] == f"password: |  # database\n  {MARKER}\nport: 1\n"

    def test_a_walked_yaml_block_is_not_scanned_again(self):
        text = "password: |\n  api_token: |\n    abcdefghijkl\nport: 1\n"
        result, _ = enforce("tool.requested", {"config": text})
        assert result["config"] == f"password: |\n  {MARKER}\nport: 1\n"

    @pytest.mark.parametrize("text, redacted_expected", [
        ("password: |\n  ab\n  cd\n", False),
        ("password: |\n      ab\n\n      cd\n", False),
        ("password: |\n  abc\n  def\n", True),
        ("password: |\n  abcdef\n", True),
        ("password: |\n  abcde\n", False),
    ])
    def test_the_yaml_floor_counts_value_characters_only(self, text, redacted_expected):
        result, redacted = enforce("tool.requested", {"config": text})
        assert (redacted == ["/config"]) is redacted_expected
        assert (result["config"] != text) is redacted_expected

    @pytest.mark.parametrize("text, expected", [
        ('password: "abcdef"', f'password: "{MARKER}"'),
        ('password: "abcde"', 'password: "abcde"'),
        ("password: 'abcdef'", f"password: '{MARKER}'"),
    ])
    def test_the_quoted_value_floor_is_six_characters(self, text, expected):
        result, _ = enforce("tool.requested", {"cmd": text})
        assert result["cmd"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("Authorization: Basic dXNl", f"Authorization: Basic {MARKER}"),
        ("Authorization: Basic dXN", "Authorization: Basic dXN"),
    ])
    def test_the_basic_floor_is_four_characters(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected

    def test_a_quoted_basic_value_after_a_quoted_name(self):
        # A Python dict repr: no other rule matches a single-quoted name, so
        # only the optional quote before `Basic` removes this credential.
        text = "{'Authorization': 'Basic dXNlcjpwYXNz'}"
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == f"{{'Authorization': 'Basic {MARKER}'}}"

    @pytest.mark.parametrize("text", [
        "Authorization: Basic\nContent-Type: application/json",
        "Authorization: basic\nUsername: alice",
        "Authorization: Basic\r\nContent-Type: application/json",
    ])
    def test_basic_does_not_reach_the_next_line(self, text):
        result, redacted = enforce("tool.requested", {"log": text})
        assert result["log"] == text and redacted == []

    def test_basic_followed_by_a_tab_is_redacted(self):
        result, _ = enforce("tool.requested", {"log": "Authorization: Basic\tdXNlcjpwYXNz\nX: y"})
        assert result["log"] == f"Authorization: Basic\t{MARKER}\nX: y"

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("", "  - password: |\n", ""),
        ("- password: |\n", "    a\n", ""),
        ("", "".join(" " * (i % 60) + "- password: |\n" for i in range(60)), ""),
        ("", "authorization: Basic\n", ""),
        ("password: |\n" + "  " + " " * 60, "a\n", ""),
    ])
    def test_boundary_shapes_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))


class TestShieldedCredentials:
    """#448: a non-credential assignment's value must not hide a credential."""

    @pytest.mark.parametrize("text, expected", [
        ("curl https://h/p?access_token=SECRETVALUE123&x=1",
         f"curl https://h/p?access_token={MARKER}&x=1"),
        ("env: DB_PASSWORD=SECRETVALUE123", f"env: DB_PASSWORD={MARKER}"),
        ("see https://h/cb?client_secret=SECRETVALUE123",
         f"see https://h/cb?client_secret={MARKER}"),
        ("GET /cb?refresh_token=SECRETVALUE123", f"GET /cb?refresh_token={MARKER}"),
        ("redirect:https://h/#id_token=SECRETVALUE123", f"redirect:https://h/#id_token={MARKER}"),
    ])
    def test_a_credential_inside_an_innocent_value_is_redacted(self, text, expected):
        result, redacted = enforce("tool.requested", {"log": text, "replay_safe": True})
        assert result["log"] == expected
        assert redacted == ["/log"] and result["replay_safe"] is False

    def test_only_the_credential_parameters_of_a_query_string_are_redacted(self):
        text = ("https://h/cb?code=abcdef123&state=xyz987654&refresh_token=SECRETVALUE123"
                "&scope=openid+profile&id_token=OTHERSECRET99&page=2")
        result, _ = enforce("tool.requested", {"url": text})
        assert result["url"] == (f"https://h/cb?code=abcdef123&state=xyz987654"
                                 f"&refresh_token={MARKER}&scope=openid+profile"
                                 f"&id_token={MARKER}&page=2")

    @pytest.mark.parametrize("text, expected", [
        ("x=y=DB_PASSWORD=SECRETVALUE123", f"x=y=DB_PASSWORD={MARKER}"),
        ("cmd: env API_TOKEN=SECRETVALUE123 run", f"cmd: env API_TOKEN={MARKER} run"),
        ("args=--url=https://h/?api_key=SECRETVALUE123",
         f"args=--url=https://h/?api_key={MARKER}"),
        ("a='DB_PASSWORD=\"SECRETVALUE123\"'", f"a='DB_PASSWORD=\"{MARKER}\"'"),
    ])
    def test_a_credential_nested_in_an_assignment_chain_is_redacted(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected

    @pytest.mark.parametrize("text, expected", [
        # A credential that the plain assignment rule finds keeps its whole
        # value, `&` and all: `&x=1` may be part of the password.
        ("password=abcdefgh&x=1", f"password={MARKER}"),
        ("password=abc&defghij", f"password={MARKER}"),
        ("password=abcdefgh&&x", f"password={MARKER}"),
        ("password=abcdefgh& x=1", f"password={MARKER} x=1"),
        # Inside an innocent value, a query parameter's value ends at the
        # `&` that starts the next parameter, unless too little is left.
        ("see https://h/p?password=abcdefgh&x=1", f"see https://h/p?password={MARKER}&x=1"),
        ("see https://h/p?password=abc&defghij", f"see https://h/p?password={MARKER}"),
        ("see https://h/login?password=12345&user=bob", f"see https://h/login?password={MARKER}"),
        # Outside a query string, `&name=` stays in the value.
        ("env: DB_PASSWORD=pA5xyz&w0rd=Zx9q7", f"env: DB_PASSWORD={MARKER}"),
    ])
    def test_an_ampersand_ends_a_value_only_between_hidden_query_parameters(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected

    @pytest.mark.parametrize("text", [
        "https://h/search?q=tokenizer&sort_key=created_at_desc&page=2",
        "https://db.internal:5432/x?user=admin&sslmode=require",
        "env: TOKENIZER=bpe-large-v2 SORT_KEY=created_at_desc",
        "x=y=z=tokenizer=bpe-large-v2",
        "https://h/p?max_tokens=4096&auth=none",
    ])
    def test_innocent_query_strings_and_chains_are_kept(self, text):
        result, redacted = enforce("tool.requested", {"log": text})
        assert result["log"] == text and redacted == []

    def test_url_userinfo_with_a_credential_named_user_keeps_the_host(self):
        text = "https://oauth2accesstoken:ya29secretvalue@gcr.io/v2/x"
        result, _ = enforce("tool.requested", {"url": text})
        assert result["url"] == f"https://oauth2accesstoken:{MARKER}@gcr.io/v2/x"

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("https://h/p?", "a=b&", ""),
        ("?", "access_token=SECRETVALUE123&", ""),
        ("x=", "y=", "z"),
        ("", "x=y=", ""),
        ("", "a:", ""),
        ("https://h/p?", "abcdefgh=", ""),
        ("password=", "a&", ""),
        ("password=", "&" + "a" * 127, ""),
        ("password=abcdefgh", "&", ""),
        ("token=", "&a", "="),
        ("x=" + "&", "a", "="),
        ("a=", "/b=", ""),
        ("", "a=b ", ""),
        ("", "e:?token=ab&", ""),
        ("", "://token:ab@", ""),
        ("", "x:#password=", ""),
    ])
    def test_query_strings_and_chains_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))

    @pytest.mark.parametrize("unit", [
        "a=b&", "x=y=", "access_token=SECRETVALUE123&", "q=tokenizer&", "e:p=",
    ])
    def test_scan_time_scales_linearly_with_input_length(self, unit):
        assert_linear_time(scan, repeated("", unit))


class TestRedactionKeepsEverythingMainRedacted:
    """#449 review: finding hidden credentials must not lose any that the
    plain assignment rules already removed."""

    @pytest.mark.parametrize("text, secret", [
        ('credentials: DB_PASSWORD="correct horse battery staple"', "correct horse battery staple"),
        ("secret: API_TOKEN='abc def ghi jkl'", "abc def ghi jkl"),
        ('auth: password="hunter2 hunter2"', "hunter2 hunter2"),
        ('Authorization: password="quoted secret"', "quoted secret"),
    ])
    def test_a_quoted_value_after_a_bare_credential_value_is_redacted(self, text, secret):
        result, redacted = enforce("tool.requested", {"log": text})
        assert secret not in result["log"] and redacted == ["/log"]

    @pytest.mark.parametrize("text, expected", [
        ("redis://password='correct horse battery'", f"redis://password='{MARKER}'"),
        ("postgres://token: SECRETVALUE123", f"postgres://token: {MARKER}"),
        (" ://api_key: SECRETVALUE123", f" ://api_key: {MARKER}"),
        ("\u00e9://DB_PASSWORD:SECRETVALUE123", f"\u00e9://DB_PASSWORD:{MARKER}"),
        ("url= ://api_key=SECRETVALUE123", f"url= ://api_key={MARKER}"),
        ("redis://token=SECRETVALUE123/0", f"redis://token={MARKER}"),
    ])
    def test_a_credential_name_straight_after_a_scheme_is_judged(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("export DB_PASSWORD=pA5&w0rd=Zx9q7", f"export DB_PASSWORD={MARKER}"),
        ("?password=12345&user=bob", f"?password={MARKER}"),
        ("'token:abc12&page=2", f"'token:{MARKER}"),
        ("access_token=SECRETVALUE123&page=2", f"access_token={MARKER}"),
    ])
    def test_a_password_holding_an_ampersand_parameter_is_redacted_whole(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("env: password=abc:token=defghijk", f"env: password={MARKER}"),
        ("env: password=abcdef&token=ghijklmn", f"env: password={MARKER}"),
        ("env: DB_PASSWORD=x=api_key=abcdefgh", f"env: DB_PASSWORD={MARKER}"),
    ])
    def test_a_name_inside_a_credential_value_is_replaced_with_it(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("https://bob:token=abcdefgh@host/x", f"https://bob:{MARKER}@host/x"),
        ("env: https://oauth2accesstoken:ya29secretvalue@gcr.io/v2/x",
         f"env: https://oauth2accesstoken:{MARKER}@gcr.io/v2/x"),
        ("redis://token:abcdefgh@cache:6379/0", f"redis://token:{MARKER}@cache:6379/0"),
    ])
    def test_url_userinfo_keeps_its_host(self, text, expected):
        result, _ = enforce("tool.requested", {"log": text})
        assert result["log"] == expected


class TestCommandAndReprCredentials:
    """#479: credential shapes from shell commands, Python reprs, escaped
    JSON and indexed headers that the policy used to store verbatim."""

    @pytest.mark.parametrize("text, expected", [
        ("curl -u admin:s3cr3tpass https://x", f"curl -u admin:{MARKER} https://x"),
        ("curl --user admin:s3cr3tpass https://x", f"curl --user admin:{MARKER} https://x"),
        ("curl --user=admin:s3cr3tpass https://x", f"curl --user=admin:{MARKER} https://x"),
        ("curl -uadmin:s3cr3tpass https://x", f"curl -uadmin:{MARKER} https://x"),
        ("curl -s -X POST https://x -u 'admin:s3cr3t pass' -d @f",
         f"curl -s -X POST https://x -u 'admin:{MARKER}' -d @f"),
        ('run: curl -u "admin:s3cr3tpass" https://x', f'run: curl -u "admin:{MARKER}" https://x'),
        ("curl https://x \\\n  -u admin:s3cr3tpass \\\n  -d @f",
         f"curl https://x \\\n  -u admin:{MARKER} \\\n  -d @f"),
        ("/usr/bin/curl -u admin:pw https://x", f"/usr/bin/curl -u admin:{MARKER} https://x"),
        ("MYSQL_PWD=hunter2secret", f"MYSQL_PWD={MARKER}"),
        ("export MYSQL_PWD='hunter2 secret'", f"export MYSQL_PWD='{MARKER}'"),
        ("{'password': 'hunter2 secret'}", f"{{'password': '{MARKER}'}}"),
        ("{'user': 'bob', 'api_key': \"it's a secret\"}",
         f"{{'user': 'bob', 'api_key': \"{MARKER}\"}}"),
        ('{\\"password\\": \\"hunter2secret\\"}', f'{{\\"password\\": \\"{MARKER}\\"}}'),
        ('"{\\"user\\":\\"bob\\",\\"client_secret\\":\\"abcdefgh\\"}"',
         f'"{{\\"user\\":\\"bob\\",\\"client_secret\\":\\"{MARKER}\\"}}"'),
        ('headers["Authorization"] = "Basic dXNlcjpwYXNzd29yZA=="',
         f'headers["Authorization"] = "Basic {MARKER}"'),
        ("headers['Proxy-Authorization']='Basic dXNlcjpwYXNz'",
         f"headers['Proxy-Authorization']='Basic {MARKER}'"),
    ])
    def test_the_secret_is_replaced_and_the_text_around_it_kept(self, text, expected):
        result, redacted = enforce("message.created",
                                   {"role": "user", "content": text, "replay_safe": True})
        assert result["content"] == expected
        assert redacted == ["/content"] and result["redactions"] == ["/content"]
        assert result["replay_safe"] is False

    def test_a_mysql_pwd_key_is_redacted_too(self):
        result, redacted = enforce("tool.requested", {"env": {"MYSQL_PWD": "hunter2secret"}})
        assert result["env"]["MYSQL_PWD"] == MARKER and redacted == ["/env/MYSQL_PWD"]

    @pytest.mark.parametrize("text", [
        "curl -u admin https://x",
        "curl -u user https://x",
        "curl --user admin https://x",
        "docker run -u 1000:1000 alpine",
        "sort -u names.txt && ps -u postgres:admin",
        "curl -s https://x\ndocker run -u 1000:1000 alpine",
        "docker run -u 1000:1000 alpine && curl https://x",
        "{'password': 'xxx'}",
        "{'password': 'none', 'token': ''}",
        "{'tokenizer': 'bpe-large-v2', 'sort_key': 'created_at'}",
        '{\\"tokenizer\\": \\"bpe-large-v2\\"}',
        'headers["Accept"] = "application/json"',
        "headers['Accept'] = 'Basic dXNlcjpwYXNzd29yZA=='",
        "PWD=/home/user/project OLDPWD=/home/user",
        "mysql --host=db.internal --user=admin",
    ])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("", "curl -u ", ""),
        ("", "curl ", ""),
        ("curl -u a:", "b", ""),
        ("curl -u 'a:", "b", ""),
        ("curl ", "-u ", ""),
        ("", "curl \\\n", ""),
        ("curl ", "x ", "-u a:bcdefgh"),
        ("", "MYSQL_PWD=", ""),
        ("", "'password': '", ""),
        ("", "'a': '", ""),
        ("'password': '", "a", ""),
        ("", '\\"password\\": \\"', ""),
        ("", '\\"a\\": \\"', ""),
        ('\\"password\\": \\"', "\\x", ""),
        ("", 'headers["Authorization"] = "Basic ', ""),
        ("", '["authorization"]', ""),
        ('["Authorization"] = "Basic ', "A", ""),
    ])
    def test_new_rules_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))


class TestCurlCommandScope:
    """#483 review and the #479 amendment: a curl command spans from the
    `curl` word to the next line break that does not follow a backslash. No
    quoting, `;`, `|`, `&`, backtick, sentence end or connective ends it
    sooner, so every user flag on the rest of the line is redacted."""

    @pytest.mark.parametrize("text, expected", [
        ("curl -H 'Content-Type: application/json; charset=utf-8' -u admin:s3cr3tpass https://x",
         f"curl -H 'Content-Type: application/json; charset=utf-8' -u admin:{MARKER} https://x"),
        ('curl -H "Accept: text/html; q=0.9" -u admin:s3cr3tpass https://x',
         f'curl -H "Accept: text/html; q=0.9" -u admin:{MARKER} https://x'),
        ('curl -u "admin:p@ss;w0rd!" https://x', f'curl -u "admin:{MARKER}" https://x'),
        ("curl -u 'admin:p|ss&w0rd' https://x", f"curl -u 'admin:{MARKER}' https://x"),
        ("curl -u admin:p\\;ss https://x", f"curl -u admin:{MARKER} https://x"),
        ("curl -d 'a | b && c' -u admin:s3cr3tpass https://x",
         f"curl -d 'a | b && c' -u admin:{MARKER} https://x"),
        ("curl -u admin:'s3cr3t pass' https://x", f"curl -u admin:'{MARKER}' https://x"),
        ('curl -u admin:"s3cr3t pass" https://x', f'curl -u admin:"{MARKER}" https://x'),
        ("curl -u ad'min:s3cr3t pa'ss https://x", f"curl -u ad'min:{MARKER}' https://x"),
        ("curl --user='admin:s3cr3t pass' https://x", f"curl --user='admin:{MARKER}' https://x"),
        ("curl -su admin:s3cr3tpass https://x", f"curl -su admin:{MARKER} https://x"),
        ("curl -sSu admin:s3cr3tpass https://x", f"curl -sSu admin:{MARKER} https://x"),
        ("curl -sSuadmin:s3cr3tpass https://x", f"curl -sSuadmin:{MARKER} https://x"),
        ("curl -u \\\n admin:s3cr3tpass https://x", f"curl -u \\\n admin:{MARKER} https://x"),
        ("curl --user \\\n admin:s3cr3tpass https://x",
         f"curl --user \\\n admin:{MARKER} https://x"),
        ("curl -s x 2>&1 -u admin:s3cr3tpass", f"curl -s x 2>&1 -u admin:{MARKER}"),
        ("$(curl -u admin:s3cr3tpass https://x)", f"$(curl -u admin:{MARKER} https://x)"),
        # The `.` belongs to the shell word, so it goes with the password.
        ("I ran curl -u admin:s3cr3tpass. Then it worked",
         f"I ran curl -u admin:{MARKER} Then it worked"),
        # An apostrophe or quote after a curl word no longer hides a later curl.
        ("Using curl's -u flag: curl -u admin:s3cr3tpass https://x",
         f"Using curl's -u flag: curl -u admin:{MARKER} https://x"),
        ("## curl's basic auth\n\n```\ncurl -u admin:s3cr3tpass https://x\n```",
         f"## curl's basic auth\n\n```\ncurl -u admin:{MARKER} https://x\n```"),
        ("curl doesn't work when I run curl -u admin:s3cr3tpass https://api",
         f"curl doesn't work when I run curl -u admin:{MARKER} https://api"),
        ("echo 'testing curl'; curl -u admin:s3cr3tpass https://x",
         f"echo 'testing curl'; curl -u admin:{MARKER} https://x"),
        ('git commit -m "add curl" && curl -u admin:s3cr3tpass https://x',
         f'git commit -m "add curl" && curl -u admin:{MARKER} https://x'),
        # An `&` in an unquoted URL query does not end the command.
        ("curl https://x/api?page=1&limit=10 -u admin:s3cr3tpass",
         f"curl https://x/api?page=1&limit=10 -u admin:{MARKER}"),
        ("curl https://x/api?a=1&b=2 --user admin:s3cr3tpass",
         f"curl https://x/api?a=1&b=2 --user admin:{MARKER}"),
        # Prose connectives, sentence ends and backticks end nothing.
        ("Try curl https://api and add -u admin:s3cr3tpass",
         f"Try curl https://api and add -u admin:{MARKER}"),
        ("Run curl https://api. Use -u admin:s3cr3tpass for auth.",
         f"Run curl https://api. Use -u admin:{MARKER} for auth."),
        ("I called `curl` with -u admin:s3cr3tpass", f"I called `curl` with -u admin:{MARKER}"),
        ("curl --data and -u admin:s3cr3tpass", f"curl --data and -u admin:{MARKER}"),
        ("curl -H X-Mode: or -u admin:s3cr3tpass", f"curl -H X-Mode: or -u admin:{MARKER}"),
        ("curl -d then -u admin:s3cr3tpass", f"curl -d then -u admin:{MARKER}"),
        ("Run `curl https://x` with `-u admin:s3cr3tpass`",
         f"Run `curl https://x` with `-u admin:{MARKER}"),
        # A quote that does not close before the line ends is redacted to
        # the end of the line, and no further.
        ("Try curl -u 'admin:hunter2 and see.\n\nParagraph two ... It's fine here",
         f"Try curl -u 'admin:{MARKER}\n\nParagraph two ... It's fine here"),
        ('curl -u "admin:pw\nrest of the document\nmore',
         f'curl -u "admin:{MARKER}\nrest of the document\nmore'),
    ])
    def test_the_password_is_replaced(self, text, expected):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected
        assert redacted == ["/content"]

    @pytest.mark.parametrize("text", [
        'HEALTHCHECK CMD ["curl", "-f", "-u", "admin:s3cr3tpass", "http://localhost/health"]',
        'command: ["curl", "-u", "admin:s3cr3tpass", "http://svc"]',
        "I ran curl with '-u admin:s3cr3tpass' and it failed",
        'I ran curl with "-u admin:s3cr3tpass" and it failed',
        "Use curl (-u admin:s3cr3tpass) for auth",
        "curl **-u admin:s3cr3tpass**",
        "<code>curl</code> <code>-u admin:s3cr3tpass</code>",
        '{"tool": "curl", "flags": "-u admin:s3cr3tpass https://x"}',
        'curl "-u" admin:s3cr3tpass https://x',
        "curl '-uadmin:s3cr3tpass' https://x",
        'curl "--user=admin:s3cr3tpass" https://x',
        'curl "--user" admin:s3cr3tpass https://x',
        "curl --user'admin:s3cr3tpass' https://x",
        "curl $'-u' admin:s3cr3tpass https://x",
        "Curl -u admin:s3cr3tpass https://x",
        "CURL -u admin:s3cr3tpass https://x",
    ])
    def test_a_user_flag_after_punctuation_is_redacted(self, text):
        """#483 review 3: a flag counts wherever no word character or dash
        comes right before it, so quotes, brackets and markup do not hide it."""
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert "s3cr3tpass" not in result["content"] and "admin:" in result["content"]
        assert redacted == ["/content"]

    @pytest.mark.parametrize("command", [
        "cd /app\ncurl -u admin:s3cr3tpass https://x",
        "set -e\n\tcurl -fsS -u admin:s3cr3tpass https://x",
        "#!/bin/sh\ncurl --user admin:s3cr3tpass https://x",
        "curl https://x \\\n-u admin:s3cr3tpass",
        "curl https://x\t-u admin:s3cr3tpass",
        "echo hi\r\ncurl -u admin:s3cr3tpass https://x",
        "curl https://x \\\n  --user \\\n    admin:s3cr3tpass",
        "curl https://x -u \\\n admin:s3cr3tpass",
        "curl https://x -u \\\r\n admin:s3cr3tpass",
        "curl https://x -u\t admin:s3cr3tpass",
        "curl https://x -u\n admin:s3cr3tpass",
        "curl https://x --user\t\tadmin:s3cr3tpass",
    ])
    def test_a_multi_line_command_inside_an_encoded_string(self, command):
        """#483 review 4: in JSON or a repr a line break or tab before `curl`
        or `-u` is the two characters `\\n` or `\\t`, which do not hide it."""
        import json

        inner = json.dumps({"command": command})
        call = json.dumps({"name": "bash", "arguments": inner})
        # #484: encoded three times, a continuation is 12 backslashes and `n`.
        for encoded in (inner, repr(command), call, repr(inner),
                        json.dumps({"tool_calls": [call]})):
            result, redacted = enforce("tool.requested", {"arguments": encoded})
            assert "s3cr3tpass" not in result["arguments"], encoded
            assert "admin:" in result["arguments"] and redacted == ["/arguments"]

    @pytest.mark.parametrize("text, expected", [
        ("curl -u \radmin:s3cr3tpass https://x", f"curl -u \radmin:{MARKER} https://x"),
        ("curl -u \\\r\n admin:s3cr3tpass https://x",
         f"curl -u \\\r\n admin:{MARKER} https://x"),
        ("curl -u admin:s3cr\\\r\n3tpass https://x", f"curl -u admin:{MARKER} https://x"),
        ("curl -u admin\\:s3cr3tpass https://x", f"curl -u admin\\:{MARKER} https://x"),
        ("curl -u a\\:" + "b" * 5000 + " https://x",
         f"curl -u a\\:{MARKER}" + "b" * 904 + " https://x"),
    ])
    def test_escapes_and_crlf_continuations(self, text, expected):
        result, _ = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected

    @pytest.mark.parametrize("text", [
        "docker run -u 1000:1000 alpine && echo curl-like",
        "see recurl -u 1000:1000",
        "x-u admin:pw and curl",
    ])
    def test_a_flag_inside_a_word_or_before_curl_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("flag", list("#0123456aBfgGIijJklLMnNOpqRsSvVZ:"))
    def test_every_no_argument_short_flag_may_come_before_u(self, flag):
        text = f"curl -{flag}u admin:s3cr3tpass https://x"
        result, _ = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == f"curl -{flag}u admin:{MARKER} https://x"

    def test_a_curl_command_inside_tool_arguments(self):
        import json

        arguments = json.dumps({"description": "Use curl's basic auth",
                                "command": "curl -u admin:s3cr3tpass https://x"})
        result, redacted = enforce("tool.requested", {"arguments": arguments})
        assert result["arguments"] == arguments.replace("s3cr3tpass", MARKER)
        assert redacted == ["/arguments"]

    @pytest.mark.parametrize("text, expected", [
        # A documented false positive: another command's `-u` on the same
        # line after curl is redacted. It costs only replay eligibility.
        ("I ran curl and then ps -u root:wheel to check",
         f"I ran curl and then ps -u root:{MARKER} to check"),
        ("curl https://x & docker run -u 1000:1000 alpine",
         f"curl https://x & docker run -u 1000:{MARKER} alpine"),
        ("curl https://x && docker run -u 1000:1000 alpine",
         f"curl https://x && docker run -u 1000:{MARKER} alpine"),
        ("curl -s https://x; docker run -u 1000:1000 alpine",
         f"curl -s https://x; docker run -u 1000:{MARKER} alpine"),
        ("curl -s https://x | xargs docker run -u 1000:1000 alpine",
         f"curl -s https://x | xargs docker run -u 1000:{MARKER} alpine"),
        ("Run `curl https://x` then `docker run -u 1000:1000 img`",
         f"Run `curl https://x` then `docker run -u 1000:{MARKER} img`"),
        ("We use curl. In the next paragraph, docker run -u 1000:1000",
         f"We use curl. In the next paragraph, docker run -u 1000:{MARKER}"),
        ("$(curl https://x) && docker run -u 1000:1000 img",
         f"$(curl https://x) && docker run -u 1000:{MARKER} img"),
        ("(curl https://x) docker run -u 1000:1000 img",
         f"(curl https://x) docker run -u 1000:{MARKER} img"),
        ("curl 'https://x; docker' ; docker run -u 1000:1000 img",
         f"curl 'https://x; docker' ; docker run -u 1000:{MARKER} img"),
        ("I couldn't get curl's auth working, so I ran docker's run -u 1000:1000 instead",
         f"I couldn't get curl's auth working, so I ran docker's run -u 1000:{MARKER} instead"),
    ])
    def test_a_user_flag_later_on_the_curl_line_is_redacted(self, text, expected):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected and redacted == ["/content"]

    @pytest.mark.parametrize("text", [
        "curl -ou x:y https://x",
        "docker run -u 1000:1000 img && curl https://x",
        "ps -u root:wheel; curl https://x",
        "curl https://x\ndocker run -u 1000:1000 img",
        "curl https://x\r\ndocker run -u 1000:1000 img",
        "curl doesn't work.\n\nSecond paragraph here.\n\nThat's why docker run -u 1000:1000 alpine fails",
    ])
    def test_a_user_flag_off_the_curl_line_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    def test_a_user_flag_after_a_multi_line_quoted_argument_is_a_known_gap(self):
        # The line rule does not track quotes, so a quoted argument that spans
        # lines ends the command early. docs/capture-policy.md records this.
        text = "curl -d '{\n  \"a\": 1\n}' -u admin:s3cr3tpass https://x"
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    def test_an_unclosed_quote_redacts_at_most_4096_characters(self):
        text = "curl -u 'admin:" + "b" * 5000 + " -u admin:s3cr3tpass"
        result, _ = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == "curl -u 'admin:" + MARKER + "b" * 904 + f" -u admin:{MARKER}"

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("", "curl '", ""),
        ("", 'curl "', ""),
        ("", "curl ", ""),
        ("", "curl -u '", ""),
        ("", "curl -sSu ", ""),
        ("curl ", "\\\n", ""),
        ("curl ", "'a b' ", "-u a:bcdefgh"),
        ("curl -u a:'", "b", ""),
        ("curl .", " ", ""),
        ("curl ", ". ", ""),
        ("curl ", "\\", ""),
        ("", "curl\n", ""),
        ("", "curl \\\n", ""),
        ("curl ", "-u ", ""),
        ("curl ", "-u '", ""),
        ("curl -u ", "\\\n ", ""),
        ("curl -u ", "'a'", ""),
        ("curl -u \"", "\\\"", ""),
        ("", "-u a:bcdefgh ", ""),
        ("curl -", "s", ""),
        ("curl ", "-u a:bcdefgh ", ""),
    ])
    def test_the_command_scan_is_linear(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))

    def test_an_unclosed_quote_before_many_user_flags_is_scanned_in_linear_time(self):
        assert_linear_time(scan, lambda length: ("curl -u 'a:" + "b" * (length // 2) + "\n"
                                                 + "-u a:b " * (length // 14)))


class TestDoubledQuotesAndNestedAssignments:
    """#484: a single-quoted value holding the `''` escape, and a credential
    assignment nested in another quoted value, used to be stored whole."""

    @pytest.mark.parametrize("text, expected", [
        ("password: 'it''s Xsecretvalue'", f"password: '{MARKER}'"),
        ("x: 1\npassword: 'it''s Xsecretvalue'", f"x: 1\npassword: '{MARKER}'"),
        ("api_key: 'don''t-leak-me'", f"api_key: '{MARKER}'"),
        ("{'password': 'it''s Xsecretvalue'}", f"{{'password': '{MARKER}'}}"),
        ("env: DB_PASSWORD='it''s Xsecretvalue' ./run", f"env: DB_PASSWORD='{MARKER}' ./run"),
        ("password: 'a''''b Xsecretvalue' tail", f"password: '{MARKER}' tail"),
        ("a='api_key: token='chbsecret'", f"a='api_key: {MARKER}"),
        ("a='api_key: token='c h b'", f"a='api_key: {MARKER}"),
        ("a='api_key: token='c h b' tail", f"a='api_key: {MARKER} tail"),
        ("a='api_key: token=\"c h b\" tail", f"a='api_key: {MARKER} tail"),
        ("a='api_key: k='c h b'", f"a='api_key: {MARKER}"),
        ("api_key: token: 'c h b'", f"api_key: {MARKER}"),
        ("a='api_key: token=''c h b'", f"a='api_key: {MARKER}"),
    ])
    def test_the_secret_is_replaced_and_the_text_around_it_kept(self, text, expected):
        result, redacted = enforce("message.created",
                                   {"role": "user", "content": text, "replay_safe": True})
        assert result["content"] == expected
        assert redacted == ["/content"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text, expected", [
        # Where the quoted value ends cannot be told, so the rest of its line
        # is replaced, and the next line is kept.
        ("password: 'it''s Xsecretvalue\nnext: line", f"password: '{MARKER}\nnext: line"),
        ("password: 'abcdef''ghi jkl\r\nnext: line", f"password: '{MARKER}\r\nnext: line"),
        ("{'password': 'it''s Xsecret\n'x': 1}", f"{{'password': '{MARKER}\n'x': 1}}"),
        ("a='api_key: token='c h b\nnext: line", f"a='api_key: {MARKER}\nnext: line"),
        ("a='api_key: token=\"c h b\nnext: line", f"a='api_key: {MARKER}\nnext: line"),
        pytest.param("password: '" + "a" * 5000 + "' tail\nnext", f"password: '{MARKER}\nnext",
                     id="past-the-4096-bound"),
    ])
    def test_a_value_whose_end_is_unclear_is_redacted_to_the_end_of_the_line(self, text,
                                                                           expected):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected and redacted == ["/content"]

    @pytest.mark.parametrize("text", [
        "It's a nice day, isn't it? Don't worry, it''s fine.",
        "name: 'it''s fine and dandy'",
        "note: 'O''Brien said it''s here'",
        "title: 'it''s'\npassword: 'it''s'",
        "token: 'it's here'",
        "{'note': 'it''s a long story'}",
        "a='b: c='d e f'",
        "x='tokenizer: model='bpe large'",
        "summary: 'don''t panic, it''s only a test'",
    ])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("password: '", "''", ""),
        ("password: '", "''", "'"),
        ("", "''", ""),
        ("", "'''", ""),
        ("'password': '", "''", ""),
        ("", "password: 'x''", ""),
        ("", "a: 'x''y: '''", ""),
        ("", "a='b: c='", ""),
        ("", "a='api_key: c='", ""),
        ("api_key: ", "c=", "'"),
        ("", "api_key: c='", ""),
        ("", "api_key: token: '", ""),
        ("", "password: 'abcdefg", ""),
        ("curl -u ", "\\", ""),
        ("curl ", "-u " + "\\" * 40, ""),
        ("curl -u ", "\\", "n a:bcdefgh"),
    ])
    def test_the_changed_rules_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))

    @pytest.mark.parametrize("unit", [
        "''", "a='b: c='", "a: 'x''y: '''", "api_key: c='", "password: 'x''", "-u \\\\\\",
    ])
    def test_scan_time_scales_linearly_with_input_length(self, unit):
        assert_linear_time(scan, repeated("curl ", unit))


class TestDoubledQuotesKeepEverythingMainRedacted:
    """#484 review: reading `''` as an escape must only add redactions.

    An innocent dict-repr value ending in `''` used to run on through the
    quote that opens the next key, so the password after it was kept. And a
    closed single-quoted value of exactly 4096 characters is closed, as before.
    """

    @pytest.mark.parametrize("text, expected", [
        ("{'note': 'abcdef'', 'password': 'Xsecretvalue'}",
         f"{{'note': 'abcdef'', 'password': '{MARKER}'}}"),
        ("{'a': 'it''s', 'b': ''''''''', 'password': 'Xsecretvalue'}",
         f"{{'a': 'it''s', 'b': ''''''''', 'password': '{MARKER}'}}"),
        ("{'note': 'abcdef'', 'password': \"Xsecretvalue\"}",
         f"{{'note': 'abcdef'', 'password': \"{MARKER}\"}}"),
        ("{'note': '" + "a" * 4097 + "', 'token': 'Xsecretvalue'}",
         "{'note': '" + "a" * 4097 + f"', 'token': '{MARKER}'}}"),
        # The ticket's cases stay redacted.
        ("{'password': 'it''s Xsecretvalue'}", f"{{'password': '{MARKER}'}}"),
        ("{'password': 'abcdefgh''s Xsecretvalue'}", f"{{'password': '{MARKER}'}}"),
        # A credential's value read with `''` as an escape must not take in
        # the next name and leave that name's value.
        ("'password': 'Xsecretvalue''password: 'Ysecretvalue'",
         f"'password': '{MARKER}'{MARKER}'"),
        ("password: 'Xsecretvalue''abcdef''password: 'Ysecretvalue'",
         f"password: '{MARKER}'{MARKER}'"),
    ])
    def test_a_password_after_an_innocent_doubled_quote_is_redacted(self, text, expected):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected and redacted == ["/content"]

    @pytest.mark.parametrize("text, expected", [
        ("{'token': '" + "a" * 4096 + "', 'x': 1}", f"{{'token': '{MARKER}', 'x': 1}}"),
        ("token='" + "a" * 4096 + "' x", f"token='{MARKER}' x"),
        ("e: token='" + "a" * 4096 + "' x", f"e: token='{MARKER}' x"),
        # `''` counts as the one character it stands for.
        ("token='" + "''" * 4096 + "' x", f"token='{MARKER}' x"),
        # One character more and the end cannot be told: the line goes.
        ("token='" + "a" * 4097 + "' x\ny", f"token='{MARKER}\ny"),
        ("token='" + "''" * 4097 + "' x\ny", f"token='{MARKER}\ny"),
    ])
    def test_a_closed_value_of_4096_characters_is_closed(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    def test_a_corpus_keeps_the_secret_only_where_the_policy_before_484_did(self):
        """A fixed corpus of 6,664 texts: 14 templates x 17 innocent values
        x 14 credential forms x 2 names. Innocent values hold doubled quotes,
        unclosed values and values of 4096 characters and more. Templates and
        forms include chained credential names (`x=password: …`), a nested
        head before the credential (`a='api_key: k=…`), a credential value
        that is itself a nested head (`password: Xsecretvalue='x'`) and a
        separator that crosses a line (`password:\\nXsecretvalue='x'`).

        It checks the stored text only: the secret must be gone from every
        text except 12, where a credential's own quoted value (`' password:
        '`) takes in the next name. The policy before #484 (af90609) kept
        exactly those 12 too, which was checked against it when the corpus
        was written; this test does not run that policy. Since #496 the
        policy removes those 12 as well.
        """
        secret = "Xsecretvalue"
        innocent_values = [
            "'abcdef''", "'it''s'", "'''''''''", "'abcdef'", "'ab'", "\"ab'cd\"", "'x''y: '''",
            "abcdefgh", "'abc''def ghi'", "'", "''", "'''", "a='b'", "k: 'v''",
            "'" + "a" * 4096 + "'", "'" + "a" * 4095 + "''", "'" + "a" * 4097 + "'"]
        credential_forms = [
            "'{n}': '{s}'", "'{n}': \"{s}\"", "{n}: '{s}'", "{n}='{s}'", '{n}="{s}"',
            "{n}: {s}", "{n}={s}", '"{n}": "{s}"', '\\"{n}\\": \\"{s}\\"',
            "https://u:{s}@h/", "?{n}={s}&p=1", "{n}: '{s}''x'",
            "{n}: {s}='x'", "{n}:\n{s}='x'"]
        templates = [
            "{{'note': {iv}, {c}}}", "{{'a': {iv}, 'b': {iv}, {c}}}", "note: {iv}, {c}",
            "x={iv} {c}", "{iv}\n{c}", "{c} {iv}", "[{iv}, {c}]", "e: {iv} {c};",
            "'n': {iv},{c}", '"n": {iv}, {c}',
            "x=password: {iv} {c}", "x=password: {c} {iv}", "a='api_key: k={iv} {c}",
            "token: {iv} {c}"]
        names = ("password", "Authorization")
        kept = [text
                for template in templates
                for innocent in innocent_values
                for form in credential_forms
                for name in names
                if secret in enforce("x", {"v": (text := template.format(
                    iv=innocent, c=form.format(n=name, s=secret)))})[0]["v"]]
        kept_before = {f"{prefix}' {name}{separator}'{secret}'{tail}"
                       for prefix in ("x=password: ", "token: ")
                       for name in names
                       for separator, tail in ((": ", ""), ("=", ""), (": ", "'x'"))}
        assert len(templates) * len(innocent_values) * len(credential_forms) * 2 == 6664
        # #496: the closing quote of `' password: '` has the secret glued
        # after it, so where that value ends cannot be told and the rest of
        # the line is replaced. Those 12 are removed now too, and nothing
        # else is kept.
        assert set(kept) <= kept_before and kept == []


class TestTheSecondStageOnlyAddsRedactions:
    """#484 second review: the `''` reading used to run between the earlier
    rules, and kept secrets they had removed. The policy now runs every
    earlier rule first, unchanged, and the new readings after them, on their
    output (`_redact_values`).
    """

    @pytest.mark.parametrize("text, secrets", [
        # The second review's cases.
        ("x=password: api_key: Xsecretvalue='x'", ["Xsecretvalue"]),
        ("{\"log\": \"cfg=password: token: c2VjcmV0cGFzc3dvcmQ=\"}", ["c2VjcmV0cGFzc3dvcmQ="]),
        ("token: 'it''s abc password:\nXsecretvalue='x'", ["Xsecretvalue"]),
        ("note=password: password: Xsecretvalue='x'", ["Xsecretvalue"]),
        ("abcdef=password: password: Xsecretvalue='x'", ["Xsecretvalue"]),
        ("https://h/?password: token: Xsecretvalue='x'", ["Xsecretvalue"]),
        ("token: 'it''s here\npassword:\n  c2VjcmV0cGFzc3dvcmQ='", ["c2VjcmV0cGFzc3dvcmQ="]),
        ("{'note': 'it''s here, password:\n  c2VjcmV0cGFzc3dvcmQ=\"}", ["c2VjcmV0cGFzc3dvcmQ="]),
        ("token: 'it''s fine' and password:\nXsecretvalue='x'", ["Xsecretvalue"]),
        ("password: 'abc''def\npassword: Xsecretvalue='x'", ["Xsecretvalue"]),
        ("secret: 'unterminated value here\napi_key: dGhpc2lzYXNlY3JldA=='",
         ["dGhpc2lzYXNlY3JldA=="]),
        ("echo cfg=password: token: c2VjcmV0cGFzc3dvcmQ=\"", ["c2VjcmV0cGFzc3dvcmQ="]),
        ("note: 'it''s ok, see password:\n  c2VjcmV0cGFzc3dvcmQ='x'", ["c2VjcmV0cGFzc3dvcmQ="]),
        # The first review's cases.
        ("{'note': 'abcdef'', 'password': 'Xsecretvalue'}", ["Xsecretvalue"]),
        ("{'a': 'it''s', 'b': ''''''''', 'password': 'Xsecretvalue'}", ["Xsecretvalue"]),
        ("{'password': 'Xsecretvalue'', 'note': 'keep me please'}", ["Xsecretvalue"]),
        ("'password': 'Xsecretvalue''password: 'Ysecretvalue'", ["Xsecretvalue", "Ysecretvalue"]),
        # The second review's differential fuzz cases.
        ("]https://u:token: \"'password': ',password: \nSECBBBB2it\\ittoken: \"tokenapi_key: "
         "k=notetoken: \";k: 'api_key -u \\n", ["SECBBBB2"]),
        ("abcdef}abcdefabcdef=password: password: \\SECCCCC3=password: 'token=sa='b: c='it:",
         ["SECCCCC3"]),
        ("a='b: c=';'SECBBBB2''PASSWORD: api_keyabcdefgh:x='password\n=SECAAAA1a='b: c='",
         ["SECAAAA1"]),
        ("api_key: k=x='abcdefgh:k\tpassword: '''SECAAAA1''note'api_key\n=SECBBBB2a='b: "
         "c=''password': '#@k: 'SECCCCC3':\tPASSWORD -u ", ["SECBBBB2"]),
        ("|\n  'password'api_key{, abcdef'password': '   ?token=\n@SECBBBB2:SECCCCC3password: "
         "'abcdefgh:Basic ", ["SECBBBB2", "SECCCCC3"]),
        ("a='b: c='notetoken=#token: \"\"api_key, token=\r\nSECAAAA1=: 'password'|x=': "
         "password: '", ["SECAAAA1"]),
        ("'token'passwordAuthorizationpassword: 'token=, password: \r\n\\=SECBBBB2Authorization"
         "SECCCCC3=''", ["SECBBBB2", "SECCCCC3"]),
        ("s'password': '\tSECCCCC3 api_key\\ncurl note:password\r\n=SECAAAA1password: '",
         ["SECAAAA1"]),
        ("password: 'abcdefgh:  =SECAAAA1\\\"api_keycurl =token=\r\n[SECBBBB2|password: '|curl  "
         "|\n  SECCCCC3|", ["SECBBBB2"]),
        ("k: 'SECCCCC3:[password: [@=SECBBBB2passwordpassword: SECBBBB2@abcdefgh:''#password: "
         "''token'\r\n  api_key: k={'password': '", ["SECBBBB2"]),
        ("\"k\tSECCCCC3#\"SECCCCC3a='b: c='[abcdef=password: token=\r\nabcdefgh:SECBBBB2x="
         "'SECAAAA1:, ://}", ["SECBBBB2"]),
    ])
    def test_a_secret_the_earlier_rules_removed_stays_removed(self, text, secrets):
        result = enforce("x", {"v": text})[0]["v"]
        assert [secret for secret in secrets if secret in result] == []

    @pytest.mark.parametrize("text, expected", [
        # The earlier rules leave the marker straight before the nested value.
        ("x=password: api_key: Xsecretvalue='x'", f"x=password: {MARKER} {MARKER}"),
        ("a='api_key: token='chbsecret' tail", f"a='api_key: {MARKER} tail"),
        ("password='api_key: token='chbsecret'", f"password='{MARKER}"),
    ])
    def test_a_nested_value_after_the_marker_goes_with_it(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        # A quote after the marker that closes an outer value is kept: the
        # input holds no nested assignment there.
        ("curl -H 'Authorization: Bearer abcdefgh' https://api",
         f"curl -H 'Authorization: {MARKER}' https://api"),
        ("x='token=abcdefgh' y", f"x='token={MARKER}' y"),
        ("{'url': 'https://h/?token=abcdefgh', 'x': 1}",
         f"{{'url': 'https://h/?token={MARKER}', 'x': 1}}"),
        ("run 'export TOKEN=abcdefgh' now", f"run 'export TOKEN={MARKER}' now"),
        ("x='token=abcdefgh' y\na='api_key: k='v w'", f"x='token={MARKER}' y\na='api_key: {MARKER}"),
    ])
    def test_a_quote_closing_an_outer_value_after_the_marker_is_kept(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("unit", [
        "api_key: c=c='", "x=password: api_key: abcdef='", "token: 'it''s\npassword:\n",
        "a='api_key: token='abcdef' ", "[REDACTED]'x", "api_key: token='a''b",
    ])
    def test_the_second_stage_is_linear(self, unit):
        assert_linear_time(scan, repeated("", unit))

    @pytest.mark.parametrize("unit", ["'n': 'abcdef'', ", "'n': '''", "'n': 'abcdefgh', "])
    def test_the_dict_repr_scan_is_linear(self, unit):
        assert_linear_time(scan, repeated("", unit))


class TestNestedValuesAreFollowedThroughTheOtherRules:
    """#484 third review: the nested-value rule matched the first stage's
    output against quoted values collected from the input, so a nested value
    was kept whenever the first stage rewrote text inside it or later on its
    line. Nested values are now found in the input, followed through every
    rule of the first stage by position, and replaced in its output
    (`_nested_value_spans`, `_map_spans`)."""

    @pytest.mark.parametrize("text, expected", [
        # The review's cases: unclosed, text glued after the closing quote, a
        # token inside the value, and a doubled quote with glued text.
        ("a='api_key: token='c h b password=abcdefgh", f"a='api_key: {MARKER}"),
        ("a='api_key: token='chbsecret'x password=abcdefgh", f"a='api_key: {MARKER}"),
        ("a='api_key: token='hunter2 sk-aaaaaaaaaaaaaaaaaaaa'", f"a='api_key: {MARKER}"),
        ("api_key: token='it''s SECVAL'x password=abcdefgh", f"api_key: {MARKER}"),
        ("a='api_key: token='c h b password=abcdefgh\nnext: line",
         f"a='api_key: {MARKER}\nnext: line"),
        ("a='api_key: token='hunter2 sk-aaaaaaaaaaaaaaaaaaaa' tail",
         f"a='api_key: {MARKER} tail"),
    ])
    def test_the_nested_value_goes_whatever_the_rules_rewrite_in_it(self, text, expected):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected and redacted == ["/content"]

    @pytest.mark.parametrize("text", [
        # A sample of the review's targeted fuzzer's finds.
        "x: PGPASSWORD=token=\"SECB\"x password=abcdefgh",
        "cfg=password=https://h:8:\t'SECAxhttps://u:pppppp@hAKIAAAAAAAAAAAAAAAAASECBtoken: "
        "'q'' 'tail'",
        "note Authorization: abcdef: 'SECBBearer abcdefghijk;'x https://u:pppppp@h",
        "api_key=abcdef=\"SECA\tBearer abcdefghijkit''s,",
        "cfg=token: u.v-w:\t\"SECAhttps://u:pppppp@h=  Bearer abcdefghijk sk-aaaaaaaaaaaaaaaaaaaa",
        "abc x: secret: u.v-w:\t\"SECAhttps://u:pppppp@h,\",",
        "cfg=Authorization=https://h:8: 'SECB[REDACTED]sk-aaaaaaaaaaaaaaaaaaaapassword=abcdefgh:"
        "password=abcdefgh'\nnext",
        "api_key=https://h:8:' Bearer abcdefghijk SECBSECB[REDACTED] token: 'abcdefgh'",
        "{'k': 'api_key: abcdef:\t\"sk-aaaaaaaaaaaaaaaaaaaa\\:SECBAKIAAAAAAAAAAAAAAAAA=x "
        "password=abcdefgh",
        "cfg=PGPASSWORD=abcdef:\"sk-aaaaaaaaaaaaaaaaaaaatoken: 'q';\\SECAit''s\"x",
        "a='secret=token: 'SECBAKIAAAAAAAAAAAAAAAAA= {'password': 'abcdefgh'}",
        "x\nnote password=token: 'AKIAAAAAAAAAAAAAAAAASECAhttps://u:pppppp@hx password=abcdefgh",
    ])
    def test_a_secret_in_a_nested_value_is_removed(self, text):
        result = enforce("x", {"v": text})[0]["v"]
        assert "SECA" not in result and "SECB" not in result

    @pytest.mark.parametrize("text, secrets", [
        # Replacing the nested value in the input before the other rules ran
        # would hide from them what they read inside it: a curl word whose
        # line continues, a private key's first line, or the quote that
        # closes a credential's own value.
        ("api_key: k='curl x' \\\n  -u admin:s3cr3tpass", ["s3cr3tpass"]),
        ("token: 'Xsecretvalue', api_key: k='-----BEGIN RSA PRIVATE KEY-----'\n"
         "MIIEsecretbody\n-----END RSA PRIVATE KEY-----", ["Xsecretvalue", "MIIEsecretbody"]),
        ("token: \"password'password': ']a='b: c='SECBBBB2password: s?token: \">-\n  Basic ",
         ["SECBBBB2"]),
        ("x='token: \"'SECAAAA1token==token: \"&\r\ntoken= -u |'SECBBBB2'}\\ ", ["SECAAAA1"]),
        ("notetoken: \",=PASSWORD'SECCCCC3'token=passwordabcdefgh:\"SECBBBB2\"}curl -u ",
         ["SECCCCC3"]),
        ("token='password': '=SECCCCC3{:api_key: k='token'abcdef?@=SECBBBB2#api_key;   , ",
         ["SECCCCC3"]),
        ("token: \"]://:''SECAAAA1password: token: \"''://", ["SECAAAA1"]),
        (": token: \"?{api_keySECBBBB2=SECAAAA1tokentokenSECBBBB2:\\token: \", token: \"=k",
         ["SECAAAA1", "SECBBBB2"]),
    ])
    def test_what_the_earlier_rules_read_inside_a_nested_value_is_still_removed(self, text,
                                                                               secrets):
        result = enforce("x", {"v": text})[0]["v"]
        assert [secret for secret in secrets if secret in result] == []

    @pytest.mark.parametrize("unit", [
        "api_key: c='", "api_key: token='abcdef' ", "a='api_key: token='c h b password=abcdefgh\n",
        "api_key: k='x' sk-aaaaaaaaaaaaaaaaaaaa ",
        "api_key: token='hunter2 sk-aaaaaaaaaaaaaaaaaaaa'x",
        "password: k=\"Bearer abcdefghijk\", ", "api_key: " + "c" * 4096 + "='x' ",
        "api_key: c=c=c='",
    ])
    def test_finding_and_following_nested_values_is_linear(self, unit):
        assert_linear_time(scan, repeated("", unit))


class TestEscapedQuotesEncodedBreaksAndArgvLists:
    """#496: credential values that survived #483 and #491, and a base64 value
    whose `=` padding cut the rest of its line."""

    @pytest.mark.parametrize("text, expected", [
        # An escaped double quote inside the value.
        ('password: "abc\\"defghij"', f'password: "{MARKER}"'),
        # A double quote that never closes: the rest of the line goes.
        ('password: "abcdefgh', f'password: "{MARKER}'),
        ('password: "abcdefgh\nnext: line', f'password: "{MARKER}\nnext: line'),
        # A bare apostrophe inside a single-quoted value.
        ("password: 'it's a long secret phrase'", f"password: '{MARKER}'"),
        ("password: 'it's a long secret phrase' tail", f"password: '{MARKER}' tail"),
        # Text glued after the closing quote: where the value ends cannot be
        # told, so the rest of the line goes.
        ("password='abcdef'ghi", f"password='{MARKER}"),
        ("password='abcdef'ghi\nnext: line", f"password='{MARKER}\nnext: line"),
        ('password="abcdef"ghi', f'password="{MARKER}'),
        ('PASSWORD="abcdefgh\\"ijkl"', f'PASSWORD="{MARKER}'),
        # A JSON-encoded line break glued to the next name.
        ('"line\\napi_key=abcdefghijkl"', f'"line\\napi_key={MARKER}"'),
        ('"line\\r\\ntoken: abcdefghijkl"', f'"line\\r\\ntoken: {MARKER}"'),
        ('"a\\u000apassword=abcdefghijkl"', f'"a\\u000apassword={MARKER}"'),
        ("\x1b[32mpassword=abcdefghijkl\x1b[0m", f"\x1b[32mpassword={MARKER}"),
    ])
    def test_a_quoted_or_encoded_credential_value_is_replaced(self, text, expected):
        result, redacted = enforce("message.created",
                                   {"role": "user", "content": text, "replay_safe": True})
        assert result["content"] == expected
        assert redacted == ["/content"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text, expected", [
        # An ANSI colour code right before `curl`.
        ("\x1b[32mcurl -u admin:hunter2secret https://x",
         f"\x1b[32mcurl -u admin:{MARKER} https://x"),
        ("\x1b[1;32mCURL -u admin:hunter2secret https://x",
         f"\x1b[1;32mCURL -u admin:{MARKER} https://x"),
        ("\\u001b[32mcurl -u admin:hunter2secret https://x",
         f"\\u001b[32mcurl -u admin:{MARKER} https://x"),
        # An encoded blank right before `curl`.
        ("echo\\u000acurl -u admin:hunter2secret https://x",
         f"echo\\u000acurl -u admin:{MARKER} https://x"),
        ("echo\\fcurl -u admin:hunter2secret https://x",
         f"echo\\fcurl -u admin:{MARKER} https://x"),
        ("echo\\x0ccurl -u admin:hunter2secret https://x",
         f"echo\\x0ccurl -u admin:{MARKER} https://x"),
        # argv as a pretty-printed JSON array.
        ('["curl",\n  "-u",\n  "admin:hunter2secret"]', f'["curl",\n  "-u",\n  "admin:{MARKER}'),
        ('["sudo",\n "curl",\n "-u",\n "admin:hunter2secret",\n "https://x"\n]\nnext: line',
         f'["sudo",\n "curl",\n "-u",\n "admin:{MARKER}\nnext: line'),
        # argv as a YAML block list.
        ("- curl\n- -u\n- admin:hunter2secret", f"- curl\n- -u\n- admin:{MARKER}"),
        ("cmd:\n  - curl\n  - -u\n  - 'admin:hunter2secret'\n  - https://x\nnext: line",
         f"cmd:\n  - curl\n  - -u\n  - 'admin:{MARKER}'\n  - https://x\nnext: line"),
        ("- curl\n- --user\n- admin:hunter2secret\n", f"- curl\n- --user\n- admin:{MARKER}\n"),
    ])
    def test_a_curl_password_after_an_encoded_break_or_in_an_argv_list(self, text, expected):
        result, redacted = enforce("tool.requested", {"command": text})
        assert result["command"] == expected and redacted == ["/command"]

    @pytest.mark.parametrize("text, expected", [
        ('{"auth": "token=YWJjZGVmZ2g=", "note": "keep this text"}',
         f'{{"auth": "{MARKER}", "note": "keep this text"}}'),
        ('{"note": "token=YWJjZGVmZ2g=", "keep": "keep this text"}',
         f'{{"note": "token={MARKER}", "keep": "keep this text"}}'),
        ("{'auth': 'token=YWJjZGVmZ2g==', 'note': 'keep this text'}",
         f"{{'auth': '{MARKER}', 'note': 'keep this text'}}"),
    ])
    def test_base64_padding_before_a_closing_quote_keeps_the_next_field(self, text, expected):
        result, redacted = enforce("tool.requested", {"arguments": text})
        assert result["arguments"] == expected and redacted == ["/arguments"]

    @pytest.mark.parametrize("text", [
        '{"data": "aGVsbG8gd29ybGQ=", "note": "keep this text"}',
        '{"note": "token=", "x": "keep this text"}',
        "{'note': 'token=', 'x': 'keep this text'}",
        "token: 'it's here'",
        "password: 'it's'",
        'password: "ab"',
        "password='ab'cd",
        "\x1b[32mnote: hello world\x1b[0m",
        '"line\\nmonkey=abcdefghijkl"',
        "echo\\u000aps -u root:abcdefgh",
        "- echo\n- -u\n- admin:hunter2secret",
        '["docker",\n "run",\n "-u",\n "1000:1000"]',
    ])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ('password: "', '\\"', ""),
        ('password: "', '\\"', '"'),
        ("password: '", "a'", ""),
        ("password: 'it's ", "x'", ""),
        ("", "password: 'ab'", ""),
        ("", "\x1b[32mcurl ", ""),
        ("", "\x1b[32m", "curl -u a:bcdefgh"),
        ("", "\\u000acurl -u ", ""),
        ("", "\\u000a", "password=abcdefgh"),
        ("", '["curl",\n', ""),
        ("", '["curl",\n "-u",\n "', ""),
        ("", "- curl\n", ""),
        ("", "- curl\n- -u\n- ", ""),
        ("", '{"a": "token=x=", ', ""),
        ("", "\\napi_key=", ""),
        ("", "\\ntokenizer: x ", ""),
    ])
    def test_the_new_readings_are_scanned_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))

    @pytest.mark.parametrize("unit", [
        '\\"', "password: \"a\\\"b", "'", "password: 'it's ", "password='ab'c ",
        "\x1b[32mcurl ", "\x1b[32m", "\\u000acurl -u a", '["curl",\n', '"-u",\n "',
        "- curl\n- -u\n", '{"a": "token=x=", ', "\\napi_key=",
    ])
    def test_scan_time_scales_linearly_with_input_length(self, unit):
        assert_linear_time(scan, repeated("password: ", unit))


ARGV_LIST_CLOSING_CASES = [
    ('["curl",\n "-H",\n "Authorization: Bearer abcdefghijklmnop",\n "-u",\n'
     ' "admin:hunter2secretXYZ"]',
     f'["curl",\n "-H",\n "Authorization: {MARKER}",\n "-u",\n "admin:{MARKER}'),
    ('["curl",\n "-d",\n "token=YWJjZGVmZ2g=",\n "-u",\n "admin:hunter2secretXYZ"]',
     f'["curl",\n "-d",\n "token={MARKER}",\n "-u",\n "admin:{MARKER}'),
    ('["curl",\n "-d",\n "[1,2]",\n "-u",\n "admin:hunter2secretXYZ"]\nnext line',
     f'["curl",\n "-d",\n "[1,2]",\n "-u",\n "admin:{MARKER}\nnext line'),
    ('["curl",\n "-d",\n "a\\"]b",\n "-u",\n "admin:hunter2secretXYZ"]\nnext: "-u a:b"',
     f'["curl",\n "-d",\n "a\\"]b",\n "-u",\n "admin:{MARKER}\nnext: "-u a:b"'),
]


class TestAJsonArgvListRunsToTheBracketThatClosesIt:
    """#497: a `]` inside an earlier argument, or in the `[REDACTED]` marker an
    earlier stage wrote, does not end a pretty-printed JSON argv list, so a
    later `-u` password is replaced too."""

    @pytest.mark.parametrize("text, expected", ARGV_LIST_CLOSING_CASES,
                             ids=["bearer-header", "base64-data", "bracket-data",
                                  "escaped-quote-bracket"])
    def test_a_later_curl_password_is_replaced(self, text, expected):
        result, redacted = enforce("tool.requested", {"command": text})
        assert result["command"] == expected and redacted == ["/command"]

    def test_a_list_closed_before_the_flag_keeps_it(self):
        text = '["curl",\n "-d",\n "[1,2]"]\n"-u", "admin:hunter2secretXYZ"'
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ('["curl",\n', '"]",\n', ""),
        ('["curl",\n', '"a",', ""),
        ('["curl",\n', '"a",', "]"),
        ('["curl",\n', "]", ""),
        ("", '["curl",\n"]",\n', "{"),
        ("", '["curl",\n"a\\"]",\n', ""),
    ], ids=["bracket-strings", "short-args-open", "short-args-closed", "bare-brackets",
            "failed-scans", "escaped-brackets"])
    def test_the_closing_bracket_is_found_in_linear_time(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))


class TestFlowListsAndEscapedQuotesInReprs:
    """#498: curl argv written as a YAML flow list, and a dict repr's
    double-quoted value with an escaped quote."""

    @pytest.mark.parametrize("text, expected", [
        # The issue's rows.
        ("[curl, -u, admin:hunter2secret]", f"[curl, -u, admin:{MARKER}]"),
        ('args: [curl, -u, "admin:hunter2secret"]', f'args: [curl, -u, "admin:{MARKER}"]'),
        ("{'password': \"abc\\\"defghij\"}", f"{{'password': \"{MARKER}\"}}"),
        # Bare and quoted items, `--user`, `-uUSER:PW` and `--user=USER:PW`.
        ("[curl, --user, admin:hunter2secret, https://x.io]",
         f"[curl, --user, admin:{MARKER}, https://x.io]"),
        ("cmd: [curl, -s, -u, admin:hunter2secret, https://x.io]\nnext: line",
         f"cmd: [curl, -s, -u, admin:{MARKER}, https://x.io]\nnext: line"),
        ("[sudo, curl, -u, admin:hunter2secret]", f"[sudo, curl, -u, admin:{MARKER}]"),
        ("args: [curl,\n  -u, admin:hunter2secret,\n  https://x]",
         f"args: [curl,\n  -u, admin:{MARKER},\n  https://x]"),
        ("args: [curl,\n  --user=admin:hunter2secret, https://x]",
         f"args: [curl,\n  --user=admin:{MARKER}, https://x]"),
        ("args: [curl,\n  -uadmin:hunter2secret, https://x]",
         f"args: [curl,\n  -uadmin:{MARKER}, https://x]"),
        ("args: [curl,\n  '-u', 'admin:hunter2secret', x]",
         f"args: [curl,\n  '-u', 'admin:{MARKER}', x]"),
        ("args: [curl,\n  \"--user=admin:hunter2secret\", x]",
         f"args: [curl,\n  \"--user=admin:{MARKER}\", x]"),
        ("[curl, -u, \"admin:pa\\\"ss2secret\", x]", f"[curl, -u, \"admin:{MARKER}\", x]"),
        ("[curl, -u, 'admin:it''s2secret', x]", f"[curl, -u, 'admin:{MARKER}', x]"),
        # A `]` inside a quoted item does not end the list.
        ("[curl, -d, \"[1,2]\", -u, admin:hunter2secret]",
         f"[curl, -d, \"[1,2]\", -u, admin:{MARKER}]"),
        # An unclosed quote: the first `]` ends the list, as before.
        ("[curl, -u, \"admin:hunter2secret]", f"[curl, -u, \"admin:{MARKER}]"),
        # A marker an earlier stage wrote does not end the list.
        ("[curl, -uadmin:hunter2secret,\n -u, bob:secondsecret]",
         f"[curl, -uadmin:{MARKER}\n -u, bob:{MARKER}]"),
        # Dict reprs read strictly.
        ("{'password': \"abc\\\"defghij\", 'user': 'bob'}",
         f"{{'password': \"{MARKER}\", 'user': 'bob'}}"),
        ("{'api_key': \"abcdefgh\\\"ij\"}", f"{{'api_key': \"{MARKER}"),
        ("{'password': \"abcdefgh", f"{{'password': \"{MARKER}"),
    ])
    def test_the_credential_is_replaced_and_the_rest_kept(self, text, expected):
        result, redacted = enforce("tool.requested", {"command": text, "replay_safe": True})
        assert result["command"] == expected
        assert redacted == ["/command"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text", [
        "[docker, run, -u, 1000:1000]",
        "[curl, -u, admin]",
        "[curl, -s]\n-u, admin:hunter2secret",
        "use wget, curl, then -u, admin:hunter2secret",
        "{'note': \"abc\\\"defghij\"}",
        "{'password': \"ab\\\"c\"}",
    ])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("prefix, unit, suffix", [
        ("[curl, ", "-u, a:b, ", "]"),
        ("[curl, ", "-u, a:b, ", ""),
        ("", "[curl, -u, ", ""),
        ("", "[curl, -u, a:bcdefgh, ", "]"),
        ("[curl, ", "-u, 'a:b''", "]"),
        ("[curl, ", '-u, "a:b\\"', "]"),
        ("", "[x, curl, ", "]"),
        ("", "{'password': \"a\\\"b", ""),
        ("", "{'password': \"abcdef\\\"g\", ", ""),
        ("", "{'note': \"", ""),
    ], ids=["flow-flags-closed", "flow-flags-open", "flow-lists-open", "flow-lists-closed",
            "flow-single-quoted", "flow-escaped-quotes", "flow-curl-items", "repr-escaped-dq",
            "repr-values", "repr-innocent"])
    def test_scan_time_scales_linearly_with_input_length(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))


class TestAMarkerDoesNotMoveWhereAJsonArgvListEnds:
    """#498 review: a marker an earlier stage wrote in a JSON argv list does
    not change where #497's reading ends that list, so a second curl list on
    the same line is still read, and a flow list may have blanks before the
    `,` after its `curl` item."""

    @pytest.mark.parametrize("text, expected", [
        ('["curl",\n  password=hunter2,\n  "x"], ["curl",\n  "-u",\n  "admin:SECRETPW"]',
         f'["curl",\n  password={MARKER},\n  "x"], ["curl",\n  "-u",\n  "admin:{MARKER}'),
        ('["curl",\n  token=abc123456,\n  "x"], ["curl",\n  "--user",\n  "admin:SECRETPW"]',
         f'["curl",\n  token={MARKER},\n  "x"], ["curl",\n  "--user",\n  "admin:{MARKER}'),
        ('["curl",\n  password=hunter2,\n  "x"], ["curl",\n  "-u",\n  "admin:SECRETPW"]\nnext',
         f'["curl",\n  password={MARKER},\n  "x"], ["curl",\n  "-u",\n  "admin:{MARKER}\nnext'),
        ("args: [curl , -u, admin:hunter2secret]", f"args: [curl , -u, admin:{MARKER}]"),
        ("args: [curl\t, --user, admin:hunter2secret]",
         f"args: [curl\t, --user, admin:{MARKER}]"),
        ("args: ['curl' , -u, admin:hunter2secret]",
         f"args: ['curl' , -u, admin:{MARKER}]"),
    ], ids=["second-list-u", "second-list-user", "second-list-next-line",
            "flow-blank-before-comma", "flow-tab-before-comma", "flow-quoted-blank-comma"])
    def test_the_credential_is_replaced_and_the_rest_kept(self, text, expected):
        result, redacted = enforce("tool.requested", {"command": text, "replay_safe": True})
        assert result["command"] == expected
        assert redacted == ["/command"] and result["replay_safe"] is False


class TestPrefixedStringLiterals:
    """#524: a credential written as a Python string literal with a prefix
    (`b'…'`, `rb'…'`, `u'…'`, `r'…'`, `f'…'`), as Python prints bytes headers
    and settings objects, loses its value like the same text without the
    prefix. The prefix and quotes are kept."""

    @pytest.mark.parametrize("text, expected", [
        ("{'token': 'hunter2secret'}", f"{{'token': '{MARKER}'}}"),
        ("{'token': b'hunter2secret'}", f"{{'token': b'{MARKER}'}}"),
        ("{'password': b'hunter2secret'}", f"{{'password': b'{MARKER}'}}"),
        ("{b'password': b'hunter2secret'}", f"{{b'password': b'{MARKER}'}}"),
        ("password=b'hunter2secret'", f"password=b'{MARKER}'"),
        ("settings(password=b'fakepass123')", f"settings(password=b'{MARKER}')"),
        ("{'api_key': u'hunter2secret'}", f"{{'api_key': u'{MARKER}'}}"),
        ("{'api_key': f'hunter2secret'}", f"{{'api_key': f'{MARKER}'}}"),
        ("{'password': r'hunter2secret'}", f"{{'password': r'{MARKER}'}}"),
        ("{'password': rb'fakepass123', 'token': u'faketoken123'}",
         f"{{'password': rb'{MARKER}', 'token': u'{MARKER}'}}"),
        ('{"password": b"hunter2secret"}', f'{{"password": b"{MARKER}"}}'),
        ("{b'authorization': b'Basic ZmFrZTpmYWtlcGFzcw==', "
         "b'x-api-key': b'FAKE-not-a-real-key-123'}",
         f"{{b'authorization': b'Basic {MARKER}', b'x-api-key': b'{MARKER}'}}"),
        ("{'Authorization': b'Bearer hunter2secret'}", f"{{'Authorization': b'{MARKER}'}}"),
    ], ids=["control", "token-bytes", "password-bytes", "bytes-key", "named-bytes",
            "call-keyword", "unicode-prefix", "f-prefix", "raw-prefix", "two-values",
            "double-quoted", "bytes-headers", "bearer-bytes"])
    def test_the_value_is_replaced_and_the_prefix_kept(self, text, expected):
        result, redacted = enforce("tool.result", {"output": text, "replay_safe": True})
        assert result["output"] == expected
        assert redacted == ["/output"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text", [
        "{'token': b'abc'}",
        "{'tokenizer': b'hunter2secret'}",
        "data=b'hunter2secret' and {'note': b'hunter2secret'}",
        "print(b'hunter2secret', r'C:/x/y', u'plain text here')",
        "{'token': x'hunter2secret'}",
    ], ids=["short", "tokenizer", "innocent-names", "no-names", "not-a-prefix"])
    def test_other_text_is_kept(self, text):
        result, redacted = enforce("tool.result", {"output": text})
        assert result == {"output": text} and redacted == []

    def test_a_json_escaped_dict_repr_loses_the_value(self):
        text = '{"content": "{\\"password\\": b\\"hunter2secret\\"}"}'
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == '{"content": "{\\"password\\": b\\"' + MARKER + '\\"}"}'
        assert redacted == ["/output"]

    @pytest.mark.parametrize("name", ["api_key", "apiKey", "private_key", "credentials"])
    def test_a_name_glued_to_an_encoded_break_is_read(self, name):
        import json
        text = json.dumps({"log": f"start\n{name}=b'hunter2secret'\nend"})
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == json.dumps({"log": f"start\n{name}=b'{MARKER}'\nend"})
        assert redacted == ["/output"]
        text = f"\\u001b[32m{name}=b'hunter2secret'"
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == f"\\u001b[32m{name}=b'{MARKER}'"

    @pytest.mark.parametrize("unit", [
        "password=b'",
        "{'password': b'x', ",
        "{b'token': rb'abcdefgh'x",
        "token: b'abc' ",
        "a=b'",
        "=b'",
        "{'note': b'hunter2secret', ",
        "Authorization: b'Basic ",
        "headers[b\"Authorization\"] = b\"Basic abcd ",
        "'" + "k" * 120 + "': b'",
        "password=b'x'\n",
        "{'token': b'it's ",
        'token= b"abc\\"de" ',
        '{\\"password\\": b\\"',
        '{\\"token\\": rb\\"abc\\\\x00',
        "\\napi_key=b'",
        "\\u001b[32mapi_key=b'x' ",
        "\\n\\napiKey: rb'hunter2secret",
        "{\\\"token\\\": b\\\"abc password='x\\\"y' ",
        "\\\"token\\\": b\\\"" + "a" * 300 + " ",
    ], ids=["named-open", "repr-short", "glued-text", "short-values", "innocent-open",
            "separators", "innocent-repr", "basic-open", "basic-subscript", "long-keys",
            "short-lines", "contractions", "escaped-double-quotes", "json-escaped-open",
            "json-escaped-pairs", "encoded-break", "ansi-code", "encoded-open",
            "escaped-value-holds-a-credential", "escaped-long-open"])
    def test_scan_time_scales_linearly_with_input_length(self, unit):
        assert_linear_time(lambda text: enforce("tool.result", {"text": text}), repeated("", unit))


class TestUserinfoToTheLastAtSignAndNestedYamlLists:
    """#540: a URL password holding `@` or a blank, and a YAML block scalar
    under a nested list item, were stored partly or wholly in clear text."""

    @pytest.mark.parametrize("text, expected", [
        ("postgres://admin:P@ssw0rd!@db:5432/app", f"postgres://admin:{MARKER}@db:5432/app"),
        ("DATABASE_URL=postgres://admin:P@ssw0rd!@db:5432/app",
         f"DATABASE_URL=postgres://admin:{MARKER}@db:5432/app"),
        ("redis://:My@Secret#Pass@cache:6379", f"redis://:{MARKER}@cache:6379"),
        ("https://bob:correct horse battery@host/", f"https://bob:{MARKER}@host/"),
        ("https://bob:my p@ss word@host/x", f"https://bob:{MARKER}@host/x"),
        ("postgres://u:it's@me@db/app", f"postgres://u:{MARKER}@db/app"),
        ('engine("postgresql://bob:correct horse@db/app")', f'engine("postgresql://bob:{MARKER}@db/app")'),
        ("a://u:p@q@h1/x b://u:r@s@h2/y", f"a://u:{MARKER}@h1/x b://u:{MARKER}@h2/y"),
        ("https://token:P@ssw0rd@x@host", f"https://token:{MARKER}@host"),
        ("https://bob:1234!@host", f"https://bob:{MARKER}@host"),
    ], ids=["at-sign", "assignment", "empty-user", "blanks", "blanks-and-at", "quote-and-at",
            "quoted-url", "two-urls", "credential-user", "digits"])
    def test_the_password_runs_to_the_last_at_sign_before_the_host(self, text, expected):
        result, redacted = enforce("tool.requested", {"url": text})
        assert result["url"] == expected and redacted == ["/url"]

    @pytest.mark.parametrize("text", [
        "https://admin@db.internal/x",
        "http://h:8080\nmail admin@example.com",
        '{"url": "http://h:8080", "email": "admin@example.com"}',
        "http://h:8080/ping and mail admin@example.com",
        "see http://localhost:3000 or mail admin@example.com",
        "(http://localhost:3000), cc admin@example.com",
    ], ids=["no-password", "line-break", "quote", "path", "port", "port-punctuation"])
    def test_the_password_does_not_cross_a_line_quote_path_or_port(self, text):
        result, redacted = enforce("tool.requested", {"text": text})
        assert result["text"] == text and redacted == []

    @pytest.mark.parametrize("text, expected", [
        # Safe side: a password may hold blanks, so an `@` later on the line
        # of a URL with a password and no path takes the text before it too.
        ("postgres://app:pw@db:5432 user=bob@example.com", f"postgres://app:{MARKER}@example.com"),
        # The limit: a password with a blank that starts like a port is kept.
        ("https://bob:123 horse@host/", "https://bob:123 horse@host/"),
    ], ids=["later-at-sign", "port-like-start"])
    def test_the_documented_edges(self, text, expected):
        assert enforce("tool.requested", {"text": text})[0]["text"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("- - password: |\n      s3cr3tvalue\n", f"- - password: |\n      {MARKER}\n"),
        ("- - password: >\n      s3cr3tvalue\n", f"- - password: >\n      {MARKER}\n"),
        ("- - - token: |-\n        abcdefghijkl\n      role: admin\n",
         f"- - - token: |-\n        {MARKER}\n      role: admin\n"),
        ("matrix:\n  -\t- client_secret: >\n        abcdefghijkl\n      user: bob\n",
         f"matrix:\n  -\t- client_secret: >\n        {MARKER}\n      user: bob\n"),
    ], ids=["literal", "folded", "three-deep", "tab-under-a-key"])
    def test_a_yaml_block_under_nested_list_items_is_redacted(self, text, expected):
        result, redacted = enforce("tool.requested", {"config": text})
        assert result["config"] == expected and redacted == ["/config"]

    @pytest.mark.parametrize("unit", [
        "a://b:" + "c" * 300 + "@",
        "a://b:" + "c " * 150 + "@\n",
        "a://b:@",
        "a://b:x@",
        "a://b:" + "@" * 300 + " ",
        "a://b:c d@",
        "a://b:1234 x@",
        "a://b:p@q@",
        "- " * 40 + "password: |\n",
        "- " * 40 + "password: |\n" + " " * 90 + "a\n",
        "- - " * 30 + "\n",
    ], ids=["long-password", "blanks", "empty-passwords", "short-passwords", "at-signs",
            "blank-passwords", "ports", "two-at-signs", "nested-headers", "nested-blocks",
            "list-markers"])
    def test_scan_time_scales_linearly_with_input_length(self, unit):
        assert_linear_time(lambda text: enforce("tool.result", {"text": text}), repeated("", unit))


class TestUserinfoPasswordHoldingASlash:
    """#558: a URL password holding `/`, as base64 secrets often do, was stored
    in clear text."""

    @pytest.mark.parametrize("text, expected", [
        ("postgresql+asyncpg://u:Zx9+/Kq2w==@db:5432/anvil",
         f"postgresql+asyncpg://u:{MARKER}@db:5432/anvil"),
        ("scheme://user:pa/ss@host", f"scheme://user:{MARKER}@host"),
        ("scheme://:pa/ss@host", f"scheme://:{MARKER}@host"),
        ("redis://:a/b/c+d==@cache:6379/0", f"redis://:{MARKER}@cache:6379/0"),
        ("postgres://u:pa/ss@word@db/app", f"postgres://u:{MARKER}@db/app"),
        ("postgres://u:pa/ss@db/users/@alice", f"postgres://u:{MARKER}@db/users/@alice"),
        ('{"dsn": "scheme://user:pa/ss@host/x"}', f'{{"dsn": "scheme://user:{MARKER}@host/x"}}'),
        ('{\\"dsn\\": \\"scheme://user:pa/ss@host\\"}', f'{{\\"dsn\\": \\"scheme://user:{MARKER}@host\\"}}'),
        ("scheme://user:pa\\/ss@host", f"scheme://user:{MARKER}@host"),
        ("https://u:8080x/y@h", f"https://u:{MARKER}@h"),
        ("postgres://u:/Kq2w==@db/app", f"postgres://u:{MARKER}@db/app"),
        ("redis://:/a/b+c==@cache:6379/0", f"redis://:{MARKER}@cache:6379/0"),
        ('{"dsn": "postgres://u:/Kq2w==@db/app"}', f'{{"dsn": "postgres://u:{MARKER}@db/app"}}'),
        ("postgres://u:\\/Kq2w==@db/app", f"postgres://u:{MARKER}@db/app"),
    ], ids=["issue", "user", "empty-user", "slashes", "slash-then-at", "at-in-path", "json",
            "json-escaped", "escaped-slash", "digits-then-letters", "slash-first",
            "slash-first-empty-user", "slash-first-json", "escaped-slash-first"])
    def test_the_password_is_removed_and_the_host_kept(self, text, expected):
        result, redacted = enforce("tool.requested", {"url": text})
        assert result["url"] == expected and redacted == ["/url"]

    @pytest.mark.parametrize("text", [
        "http://host:8080/path",
        "https://example.com/a@b",
        "http://host/x?u=a@b",
        "https://example.com/a:b@c",
        "http://host:8080/users/@alice",
        "http://host:8080?next=/a@b",
        "http://[::1]:8080/a@b",
        "http://[2001:db8::1]/a@b",
        "see http://h:8080/x and mail a/b@example.com",
        '"http://h:8080/x", "a/b@example.com"',
        "https://example.com?next=https://foo.com/@user",
        "http://proxy/?u=http://x/a@b",
        "file://C:/proj/node_modules/@babel/core/lib/index.js",
        "FILE://c:/Users/me/icon@2x.png",
        "http://host:?q=a/b@c",
        "http://host:#a/b@c",
        "http://localhost:3000/@me",
        "https://registry.npmjs.org:443/@types/node",
        "ssh://git@github.com:org/repo.git@v1.0",
        "https://h/u/@alice and mailto:a/b@c.com",
    ], ids=["port-and-path", "at-in-path", "at-in-query", "colon-in-path", "port-then-at",
            "port-then-query", "ipv6-port", "ipv6", "blank", "quote", "url-in-query",
            "url-in-query-no-colon", "windows-file", "windows-file-upper", "empty-port-query",
            "empty-port-fragment", "numeric-port", "npm-scope", "git-user", "mailto"])
    def test_a_url_with_a_path_is_kept(self, text):
        result, redacted = enforce("tool.requested", {"text": text})
        assert result["text"] == text and redacted == []

    @pytest.mark.parametrize("text, expected", [
        # Safe side: a port that is not numeric reads as a password.
        ("ws://host:port/a@b", f"ws://host:{MARKER}@b"),
        # The limits: a password that starts like a port and a path, or holds
        # a blank, is kept, and one with an `@` before its first `/` keeps the
        # part after that `@`.
        ("https://bob:1234/xyz@host/", "https://bob:1234/xyz@host/"),
        ("a://u:pa/s s@h", "a://u:pa/s s@h"),
        ("postgres://u:P@ss/word@db", f"postgres://u:{MARKER}@ss/word@db"),
        ("a://u:" + "c" * 256 + "/d@h", f"a://u:{MARKER}@h"),
        ("a://u:" + "c" * 257 + "/d@h", "a://u:" + "c" * 257 + "/d@h"),
        ("a://u:c/" + "d" * 256 + "@h", f"a://u:{MARKER}@h"),
        ("a://u:c/" + "d" * 257 + "@h", "a://u:c/" + "d" * 257 + "@h"),
        ("a://u:c/d@" + "e" * 256 + "@h", f"a://u:{MARKER}@h"),
        ("a://u:c/d@" + "e" * 257 + "@h", f"a://u:{MARKER}@" + "e" * 257 + "@h"),
        # A second `@` after a second `/` ends the password at the first `@`,
        # so a host followed by a path holding `@` is kept.
        ("postgres://u:ab/cd@ef/gh@db/app", f"postgres://u:{MARKER}@ef/gh@db/app"),
        # The reading starts at the first `:` after `://` with no `/`, blank
        # or `@` before it, wherever that `:` is.
        ("https://x.com?u=mailto:a/b@c.com", f"https://x.com?u=mailto:{MARKER}@c.com"),
        ("https://example.com#sec:foo/bar@baz", f"https://example.com#sec:{MARKER}@baz"),
        # Safe side: an empty port, or one that is not a number, reads as a
        # password.
        ("http://host:/a@b", f"http://host:{MARKER}@b"),
        ("http://host:{port}/api/@me", f"http://host:{MARKER}@me"),
        ("http://${HOST}:${PORT}/a@b", f"http://${{HOST}}:{MARKER}@b"),
        ("http://host:PORT/path/to/file@2x.png", f"http://host:{MARKER}@2x.png"),
        ("git+ssh://host:org/repo.git@v1.0", f"git+ssh://host:{MARKER}@v1.0"),
        ("docker://registry:latest/image@sha256:abc", f"docker://registry:{MARKER}@sha256:abc"),
        ("s3://bucket:prefix/key@v2", f"s3://bucket:{MARKER}@v2"),
        # A password starting with `//` is kept.
        ("postgres://u://Kq2w==@db/app", "postgres://u://Kq2w==@db/app"),
    ], ids=["word-port", "port-and-path", "blank", "at-sign-first", "256-before-the-slash",
            "257-before-the-slash", "256-after-the-slash", "257-after-the-slash",
            "256-after-the-at-sign", "257-after-the-at-sign", "at-after-a-second-slash",
            "colon-in-query", "colon-in-fragment", "empty-port", "templated-port",
            "templated-host-and-port", "word-port-file", "scp-style-git", "registry-tag",
            "bucket-prefix", "double-slash-first"])
    def test_the_documented_edges(self, text, expected):
        assert enforce("tool.requested", {"text": text})[0]["text"] == expected

    @pytest.mark.parametrize("unit", [
        "a://b:" + "c/" * 150 + "@",
        "a://b:c/d@",
        "a://b:" + "c" * 300 + "/@",
        "a://b:/" + "c" * 300 + "@",
        "a://b:c/" + "@" * 300 + " ",
        "a://b:c/d@" + "e" * 300 + "@",
        "a://b:8080/c@",
        "a://b:c/d",
        "a://b:/" + "c/" * 150 + "@",
        "a://b://" + "c" * 300 + "@",
        "file://C:/" + "c" * 300 + "@",
        "a://b:/c",
    ], ids=["long-password", "short-passwords", "long-before-the-slash", "long-after-the-slash",
            "at-signs", "long-after-the-at-sign", "ports", "no-at-sign-after", "slash-first",
            "double-slash-first", "windows-file", "slash-first-no-at-sign-after"])
    def test_scan_time_scales_linearly_with_input_length(self, unit):
        # The leading `@` lets the reading run on text with no `@` after it.
        assert_linear_time(lambda text: enforce("tool.result", {"text": text}), repeated("@ ", unit))
