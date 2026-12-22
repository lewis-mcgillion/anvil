"""The mandatory capture policy (``anvil_schema.capture_policy``).

The server applies this policy on every write path, and a recorder sealing a
run without a server (the Claude Code plugin's local mode) applies it too.
These cases are the pure ``enforce`` cases of the server's
``server/tests/test_capture_policy.py``, run here against the package itself,
plus direct cases for the helpers. The server's batch path and its
linear-time checks stay in the server suite.

The canary is a single recognisable string. Every test asserts it is absent
from whatever surface is under examination, so a regression shows up as the
secret itself appearing somewhere, which is the failure that actually matters.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from anvil_schema.capture_policy import (CREDENTIAL_PAIRS, CREDENTIAL_SUFFIXES, CREDENTIAL_WORDS,
                                         MARKER, MAX_DEPTH, PolicyError, enforce, is_credential_key)

from linear_time import assert_linear_time, repeated

CANARY = "sk-canary0123456789abcdefghij"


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
        "AKIA" "IOSFODNN7EXAMPLE",
        "ghp_abcdefghijklmnopqrstuvwxyz0123",
        "xoxb-1234567890-abcdefghij",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.dBjftJeZ4CVPmB92K27u",
        "-----BEGIN RSA PRIVATE " "KEY-----\nMIIEow==\n-----END RSA PRIVATE " "KEY-----",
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





class TestErrorsDoNotLeak:
    def test_a_policy_error_never_quotes_the_payload(self):
        # An error that quotes what it rejected leaks the exact secret the
        # policy exists to remove, into logs and into the client's response.
        with pytest.raises(PolicyError) as raised:
            enforce("tool.requested", {"arguments": {"api_key": CANARY}, "redactions": CANARY})
        assert CANARY not in str(raised.value)


class TestPrivateKeyBlocks:
    """The private-key pattern must stay linear on adversarial input."""

    HEADER = "-----BEGIN PRIVATE " "KEY-----"


    def test_a_complete_block_inside_prose_is_redacted(self):
        text = ("before -----BEGIN RSA PRIVATE " "KEY----- MIIEow== "
                "-----END RSA PRIVATE " "KEY----- after")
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
        block = "-----BEGIN EC PRIVATE " "KEY-----\nabc\n-----END EC PRIVATE " "KEY-----"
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


class TestCredentialKeyRule:
    """``is_credential_key`` directly: words, glued suffixes and word pairs."""

    @pytest.mark.parametrize("key", sorted(CREDENTIAL_WORDS))
    def test_every_credential_word_is_a_credential_name(self, key):
        assert is_credential_key(key) is True
        assert is_credential_key(key.upper()) is True
        assert is_credential_key(f"x_{key}") is True

    @pytest.mark.parametrize("pair", sorted(CREDENTIAL_PAIRS))
    def test_every_word_pair_is_a_credential_name_in_each_spelling(self, pair):
        left, right = pair.split()
        for spelling in (f"{left}_{right}", f"{left}-{right}", f"{left}{right.capitalize()}",
                         f"{left.upper()}_{right.upper()}", f"my {left} {right} here"):
            assert is_credential_key(spelling) is True, spelling

    @pytest.mark.parametrize("pair", sorted(
        pair for pair in CREDENTIAL_PAIRS
        if not any(word in CREDENTIAL_WORDS or word.endswith(CREDENTIAL_SUFFIXES)
                   for word in pair.split())))
    def test_a_pair_split_by_another_word_is_not(self, pair):
        # Pairs with a word that is a credential on its own are left out.
        left, right = pair.split()
        assert is_credential_key(f"{left}_other_{right}") is False
        assert is_credential_key(f"{right}_{left}") is False

    @pytest.mark.parametrize("suffix", CREDENTIAL_SUFFIXES)
    def test_a_word_ending_in_a_suffix_is_a_credential_name(self, suffix):
        assert is_credential_key(f"PG{suffix.upper()}") is True
        assert is_credential_key(f"pg{suffix}") is True

    @pytest.mark.parametrize("key", [
        "", "key", "monkey", "oauth", "sort_key", "tokenizer", "max_tokens", "passwordless",
        "secretariat", "keyboard", "authority", "cookbook", "api", "private", "session",
        "Content-Type", "x-request-id", "123", "_", "set", "access",
    ])
    def test_ordinary_names_are_not(self, key):
        assert is_credential_key(key) is False

    def test_camel_case_is_split_into_words(self):
        assert is_credential_key("apiKey") is True
        assert is_credential_key("privateKey") is True
        assert is_credential_key("setCookie") is True
        assert is_credential_key("XApiKey") is False  # one word: `xapi` then `key`
        assert is_credential_key("x2ApiKey") is True
        assert is_credential_key("x2Api3Key") is False  # `api3` is not `api`


class TestEnforceShape:
    """What ``enforce`` returns, field by field."""

    def test_nothing_redacted_adds_no_bookkeeping(self):
        payload = {"tool_name": "t", "arguments": {"n": 1, "f": 1.5, "b": True, "z": None}}
        result, redacted = enforce("tool.requested", payload)
        assert result == payload and result is not payload
        assert redacted == [] and "redactions" not in result and "replay_safe" not in result

    def test_redaction_without_a_declared_flag_marks_the_payload_unsafe(self):
        result, redacted = enforce("tool.requested", {"api_key": CANARY})
        assert result == {"api_key": MARKER, "redactions": ["/api_key"], "replay_safe": False}
        assert redacted == ["/api_key"]

    def test_a_declared_flag_is_coerced_to_a_boolean(self):
        result, _ = enforce("tool.requested", {"a": "b", "replay_safe": 1})
        assert result["replay_safe"] is True
        result, _ = enforce("tool.requested", {"a": "b", "replay_safe": 0})
        assert result["replay_safe"] is False

    def test_a_declared_empty_redaction_list_is_dropped(self):
        result, redacted = enforce("tool.requested", {"a": "b", "redactions": []})
        assert result == {"a": "b"} and redacted == []

    def test_declared_none_redactions_are_treated_as_absent(self):
        result, _ = enforce("tool.requested", {"a": "b", "redactions": None})
        assert result == {"a": "b"}

    def test_a_declared_null_flag_is_dropped(self):
        result, _ = enforce("tool.requested", {"a": "b", "replay_safe": None})
        assert result == {"a": "b"}
        result, _ = enforce("tool.requested", {"api_key": "x", "replay_safe": None})
        assert result["replay_safe"] is False

    def test_redacted_pointers_are_sorted_and_unique(self):
        payload = {"z": {"token": "x"}, "a": {"password": "y"}, "m": [CANARY, CANARY]}
        result, redacted = enforce("tool.requested", payload)
        assert redacted == ["/a/password", "/m/0", "/m/1", "/z/token"]
        assert result["redactions"] == redacted
        result, _ = enforce("tool.requested", {**payload, "redactions": ["/z/token", "/b"]})
        assert result["redactions"] == ["/a/password", "/b", "/m/0", "/m/1", "/z/token"]

    def test_list_items_and_non_strings_are_scrubbed_in_place(self):
        payload = {"items": [1, None, True, 2.5, CANARY, {"secret": 3}, ["x", CANARY]]}
        result, redacted = enforce("tool.requested", payload)
        assert result["items"] == [1, None, True, 2.5, MARKER, {"secret": MARKER}, ["x", MARKER]]
        assert redacted == ["/items/4", "/items/5/secret", "/items/6/1"]

    def test_a_root_credential_key_is_replaced_whatever_its_value(self):
        result, redacted = enforce("tool.requested", {"token": {"nested": [1, 2]}, "n": 1})
        assert result["token"] == MARKER and result["n"] == 1
        assert redacted == ["/token"]

    def test_a_nested_credential_key_is_replaced_whatever_its_value(self):
        result, redacted = enforce("tool.requested", {"a": {"password": {"deep": CANARY}}})
        assert result["a"]["password"] == MARKER and redacted == ["/a/password"]

    def test_a_root_non_string_key_is_refused(self):
        with pytest.raises(PolicyError, match="^payload object keys must be strings$"):
            enforce("tool.requested", {1: "value"})

    def test_a_nested_non_string_key_is_refused(self):
        with pytest.raises(PolicyError, match="^payload object keys must be strings$"):
            enforce("tool.requested", {"a": {"b": {2: "x"}}})

    @pytest.mark.parametrize("key, pointer", [
        ("a/b", "/a~1b"), ("a~b", "/a~0b"), ("~/", "/~0~1"), ("~1", "/~01"), ("plain", "/plain"),
    ])
    def test_pointer_tokens_escape_tilde_before_slash(self, key, pointer):
        _, redacted = enforce("tool.requested", {key: CANARY})
        assert redacted == [pointer]
        _, nested = enforce("tool.requested", {"x": {key: CANARY}})
        assert nested == ["/x" + pointer]

    def test_a_header_pair_needs_a_string_name_and_a_value(self):
        for pair in ({"name": "Authorization"}, {"name": 1, "value": CANARY[3:]},
                     {"name": None, "value": "x" * 12}):
            result, redacted = enforce("tool.requested", {"h": pair})
            assert result["h"] == pair and redacted == []
        result, redacted = enforce("tool.requested", {"h": {"name": "Cookie", "value": 7}})
        assert result["h"] == {"name": "Cookie", "value": MARKER} and redacted == ["/h/value"]

    def test_an_innocent_root_header_pair_keeps_its_value(self):
        payload = {"name": "Accept", "value": "application/json"}
        assert enforce("tool.requested", payload) == (payload, [])


class TestNestingLimit:
    """``MAX_DEPTH`` is the deepest a value may sit below a root field."""

    @staticmethod
    def nested(levels: int, leaf):
        node = leaf
        for _ in range(levels):
            node = {"n": node}
        return {"root": node}

    def test_the_limit_itself_is_accepted(self):
        payload = self.nested(MAX_DEPTH, "leaf")
        result, _ = enforce("tool.requested", payload)
        assert result == payload

    def test_one_level_past_the_limit_is_refused(self):
        with pytest.raises(PolicyError, match="^payload exceeds maximum nesting depth$"):
            enforce("tool.requested", self.nested(MAX_DEPTH + 1, "leaf"))

    def test_lists_count_towards_the_limit(self):
        node = "leaf"
        for _ in range(MAX_DEPTH + 1):
            node = [node]
        with pytest.raises(PolicyError, match="^payload exceeds maximum nesting depth$"):
            enforce("tool.requested", {"root": node})
        node = "leaf"
        for _ in range(MAX_DEPTH):
            node = [node]
        assert enforce("tool.requested", {"root": node})[0] == {"root": node}


class TestDeclaredRedactionErrors:
    def test_a_non_list_is_refused_with_the_pointer_message(self):
        with pytest.raises(PolicyError, match="^redactions must be a list of JSON pointers$"):
            enforce("tool.requested", {"redactions": {"/a": 1}})

    def test_a_non_pointer_entry_is_refused_with_the_pointer_message(self):
        with pytest.raises(PolicyError, match="^redactions must be a list of JSON pointers$"):
            enforce("tool.requested", {"redactions": ["/a", "b"]})

    def test_a_credential_shaped_pointer_is_refused_with_its_own_message(self):
        with pytest.raises(PolicyError,
                           match="^redactions must not contain credential-shaped values$"):
            enforce("tool.requested", {"redactions": ["/x/api_key=abcdefghijk"]})

    @pytest.mark.parametrize("pointer", ["/", "//", "/a/b", "/~0", "/~1", "/a~0b~1c", "/0/1"])
    def test_well_formed_pointers_are_kept(self, pointer):
        result, _ = enforce("tool.requested", {"redactions": [pointer]})
        assert result["redactions"] == [pointer]


class TestStringRules:
    """Exact outputs for each rule in ``_redact_values``, one at a time."""

    @pytest.mark.parametrize("text, expected", [
        ("Bearer abcdefgh", MARKER),
        ("bearer   abcdefgh==", MARKER),
        ("Bearer abcdefg", "Bearer abcdefg"),
        ("sk-" + "a" * 16, MARKER),
        ("sk-" + "a" * 15, "sk-" + "a" * 15),
        ("AKIA" + "A" * 16, MARKER),
        ("ASIA" + "7" * 16, MARKER),
        ("AKIA" + "A" * 15, "AKIA" + "A" * 15),
        ("gho_" + "a" * 16, MARKER),
        ("ghx_" + "a" * 16, "ghx_" + "a" * 16),
        ("xoxp-" + "a" * 10, MARKER),
        ("xoxp-" + "a" * 9, "xoxp-" + "a" * 9),
        ("eyJ" + "a" * 8 + "." + "b" * 8 + "." + "c" * 8, MARKER),
        ("eyJ" + "a" * 7 + "." + "b" * 8 + "." + "c" * 8, "eyJ" + "a" * 7 + "." + "b" * 8 + "." + "c" * 8),
    ])
    def test_credential_value_patterns(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ('"token": "abcdef"', f'"token": "{MARKER}"'),
        ('"token":"a\\"bcdef"', f'"token":"{MARKER}"'),
        ('"tokenizer": "abcdef"', '"tokenizer": "abcdef"'),
        ('"token": "a"', f'"token": "{MARKER}"'),
        ("token=abcdef", f"token={MARKER}"),
        ("token=abcde", "token=abcde"),
        ("token = abcdef, next", f"token = {MARKER}, next"),
        ("token: abcdef;x", f"token: {MARKER};x"),
        ("xtoken=abcdef", f"xtoken={MARKER}"),
        ("a.token=abcdef", f"a.token={MARKER}"),
        ("token='abcdef'", f"token='{MARKER}'"),
        ('token="abcdef"', f'token="{MARKER}"'),
        ("token='abc\ndef'", "token='abc\ndef'"),
        # #484: `''` is one `'`; a value with no clear end runs to the line end.
        ("token='ab''cdef'", f"token='{MARKER}'"),
        ("token='ab''c'", "token='ab''c'"),
        ("token='abcdef'''", f"token='{MARKER}'"),
        ("token='abcdef\nx'", f"token='{MARKER}\nx'"),
        ("token='abcdef''\nx", f"token='{MARKER}\nx"),
        ("token='abc'' de\r\nx", f"token='{MARKER}\r\nx"),
        ("token='ab'cdefgh", "token='ab'cdefgh"),
        ("tokenizer='ab''cdef'", "tokenizer='ab''cdef'"),
        ("token='" + "a" * 4095 + "'", f"token='{MARKER}'"),
        ("token='" + "a" * 4096 + "' x\ny", f"token='{MARKER}' x\ny"),
        ("token='" + "a" * 4097 + "' x\ny", f"token='{MARKER}\ny"),
    ])
    def test_assignment_rules(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("https://u:p@h", f"https://u:{MARKER}@h"),
        ("postgresql+psycopg://user:pa ss@h", f"postgresql+psycopg://user:{MARKER}@h"),
        ("git+ssh://u:secretvalue@h/r", f"git+ssh://u:{MARKER}@h/r"),
        ("1https://u:pw@h", "1https://u:pw@h"),
        ("https://:pw@h", f"https://:{MARKER}@h"),
    ])
    def test_url_password_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("Authorization=Basic dXNlcjpw", f"Authorization=Basic {MARKER}"),
        ('authorization: "Basic dXNlcjpw==', f'authorization: "Basic {MARKER}'),
        ("Authorization:Basic  dXNlcjpw=", f"Authorization:Basic  {MARKER}"),
        ("Authorization: Basic dXNlcjpw=== x", f"Authorization: Basic {MARKER}= x"),
        ("WWW-Authenticate: Basic dXNlcjpw", "WWW-Authenticate: Basic dXNlcjpw"),
    ])
    def test_basic_authorization_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    def test_a_crlf_yaml_block_keeps_its_line_endings(self):
        text = "password: |\r\n  abcdefgh\r\nport: 1\r\n"
        assert enforce("x", {"v": text})[0]["v"] == f"password: |\r\n  {MARKER}\r\nport: 1\r\n"

    def test_a_yaml_header_without_a_line_break_is_left_alone(self):
        assert enforce("x", {"v": "password: |"})[0]["v"] == "password: |"

    def test_yaml_trailing_blank_lines_stay_outside_the_block(self):
        text = "password: |\n  abcdefgh\n\n\nport: 1\n"
        assert enforce("x", {"v": text})[0]["v"] == f"password: |\n  {MARKER}\n\n\nport: 1\n"

    def test_yaml_content_indent_is_the_first_lines(self):
        text = "password: >\n\t\tabc\n    defgh\nx: 1\n"
        assert enforce("x", {"v": text})[0]["v"] == f"password: >\n\t\t{MARKER}\nx: 1\n"

    @pytest.mark.parametrize("text, redacted_expected", [
        # Only line breaks end a line: other trailing characters are value.
        ("password: |\n  abcdeX\n", True),
        ("password: |\n  abcde\n  \x0c\n", True),
        # Only spaces and tabs indent: a form feed is value, not indentation,
        # so this line is not indented past the name and ends the block.
        ("password: |\n\x0cabcdefgh\n", False),
        # Indentation is spaces and tabs only: every other character counts.
        ("password: |\n  Xabcde\n", True),
    ])
    def test_yaml_lines_split_on_line_breaks_and_indent_on_blanks(self, text, redacted_expected):
        result, redacted = enforce("x", {"v": text})
        assert (redacted == ["/v"]) is redacted_expected
        assert (result["v"] != text) is redacted_expected

    def test_two_yaml_blocks_are_both_redacted(self):
        text = "password: |\n  abcdefgh\ntoken: |\n  ijklmnop\nx: 1\n"
        assert enforce("x", {"v": text})[0]["v"] == (
            f"password: |\n  {MARKER}\ntoken: |\n  {MARKER}\nx: 1\n")

    def test_a_short_credential_block_before_a_long_one(self):
        text = "password: |\n  ab\ntoken: |\n  abcdefgh\n"
        assert enforce("x", {"v": text})[0]["v"] == f"password: |\n  ab\ntoken: |\n  {MARKER}\n"

    def test_an_innocent_yaml_block_before_a_credential_block(self):
        text = "notes: |\n  abcdefgh\npassword: |\n  ijklmnop\n"
        assert enforce("x", {"v": text})[0]["v"] == f"notes: |\n  abcdefgh\npassword: |\n  {MARKER}\n"

    def test_two_private_key_blocks_and_the_text_between(self):
        block = "-----BEGIN PRIVATE " "KEY-----x-----END PRIVATE " "KEY-----"
        assert enforce("x", {"v": f"a{block}b{block}c"})[0]["v"] == f"a{MARKER}b{MARKER}c"

    @pytest.mark.parametrize("text, expected", [
        ("env: token=abcdefgh", f"env: token={MARKER}"),
        ("env: token='abcdefgh' tail", f"env: token='{MARKER}' tail"),
        ('env: token="abcdefgh" tail', f'env: token="{MARKER}" tail'),
        ("env: token=abc", "env: token=abc"),
        ("env: token=", "env: token="),
        ("u=https://x/?a=b#token=abcdefgh&c=d", f"u=https://x/?a=b#token={MARKER}&c=d"),
        ("u=s://token=abcdefgh@host", f"u=s://token={MARKER}@host"),
        ("u=s://token=abc@defgh", f"u=s://token={MARKER}"),
        ("u=s://token=abcdefgh", f"u=s://token={MARKER}"),
        ("e: a=b token=abcdefgh c=d token=ijklmnop", f"e: a=b token={MARKER} c=d token={MARKER}"),
        # A credential name with no value does not end the scan.
        ("e: token=; u=https://h/?password=abcdefgh", f"e: token=; u=https://h/?password={MARKER}"),
        # #484: a quoted value nested in a credential's value goes with it.
        ("e: token=k='abcd' x", f"e: token={MARKER} x"),
        ("e: token=k=\"ab cd\";x", f"e: token={MARKER};x"),
        ("e: token=k:  'ab cd',x", f"e: token={MARKER},x"),
        ("e: token=k='ab'cd x\ny", f"e: token={MARKER}\ny"),
        ("e: token=k='abc\r\ny", f"e: token={MARKER}\r\ny"),
        ("e: token=k=''", "e: token=k=''"),
        ("e: token=k='a'", "e: token=k='a'"),
        ("e: token=k='ab'", f"e: token={MARKER}"),
        ("e: tokenizer=k='ab cd' x", "e: tokenizer=k='ab cd' x"),
        ("e: token='it''s ok'", f"e: token='{MARKER}'"),
    ])
    def test_hidden_assignment_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("curl -u a:b", f"curl -u a:{MARKER}"),
        ("curl -u :pw", f"curl -u :{MARKER}"),
        ("curl -u a: x", "curl -u a: x"),
        ("curl -u\ta:pw", f"curl -u\ta:{MARKER}"),
        ("curl --usera:pw", "curl --usera:pw"),
        ("curl x-u a:pw", "curl x-u a:pw"),
        ("curlx -u a:pw", "curlx -u a:pw"),
        ("libcurl -u a:pw", "libcurl -u a:pw"),
        ("curl.exe -u a:pw", f"curl.exe -u a:{MARKER}"),
        ("curl x || y -u a:pw", f"curl x || y -u a:{MARKER}"),
        ("curl x && y -u a:pw", f"curl x && y -u a:{MARKER}"),
        ("curl x \\\r\n -u a:pw", f"curl x \\\r\n -u a:{MARKER}"),
        ("curl x\r\ny -u a:pw", "curl x\r\ny -u a:pw"),
        ("curl -u a:b -u c:d", f"curl -u a:{MARKER} -u c:{MARKER}"),
        ("curl x\ncurl -u a:pw", f"curl x\ncurl -u a:{MARKER}"),
        ("curl -u 'a:b\nc'", f"curl -u 'a:{MARKER}\nc'"),
        ("curl -u 'a:'", "curl -u 'a:'"),
        ("curl --user= a:pw", "curl --user= a:pw"),
        ("curl -u \"a:b\\\"c d\" x", f"curl -u \"a:{MARKER}\" x"),
        ("curl -u a:'b'c'd' x", f"curl -u a:{MARKER} x"),
        ("curl -u a:p\\ w x", f"curl -u a:{MARKER} x"),
        ("curl x and -u a:pw", f"curl x and -u a:{MARKER}"),
        ("curl x\\\ny -u a:pw", f"curl x\\\ny -u a:{MARKER}"),
        ("curl x. -u a:pw", f"curl x. -u a:{MARKER}"),
        ("curl x.\tY -u a:pw", f"curl x.\tY -u a:{MARKER}"),
        ("curl -ou a:pw", "curl -ou a:pw"),
        ("curl -xu a:pw", "curl -xu a:pw"),
        ("curl -u a:pw\\\\\ny -u b:pw", f"curl -u a:{MARKER}\ny -u b:{MARKER}"),
        ("curl -u a:pw\r -u b:pw", f"curl -u a:{MARKER}\r -u b:{MARKER}"),
        ("curl --user\\\n a:pw", f"curl --user\\\n a:{MARKER}"),
        ("curl -u\\\n a:pw", f"curl -u\\\n a:{MARKER}"),
        # #484: any run of backslashes before an encoded blank is skipped.
        ("curl -u " + "\\" * 12 + "n a:pw", "curl -u " + "\\" * 12 + f"n a:{MARKER}"),
        ("curl -u " + "\\" * 9 + "t" + "\\" * 30 + "r a:pw",
         "curl -u " + "\\" * 9 + "t" + "\\" * 30 + f"r a:{MARKER}"),
        ("curl --user=\\\na:pw", f"curl --user=\\\na:{MARKER}"),
        ("-u a:pw curl x", "-u a:pw curl x"),
        ("curl x\n-u a:pw", "curl x\n-u a:pw"),
    ])
    def test_curl_user_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("'token': 'abcdef'", f"'token': '{MARKER}'"),
        ("'token':\"abcdef\"", f"'token':\"{MARKER}\""),
        ("'token': 'abcde'", "'token': 'abcde'"),
        ("'token': 'abc\ndef'", "'token': 'abc\ndef'"),
        ("'tokenizer': 'abcdef'", "'tokenizer': 'abcdef'"),
        ("'authorization': 'Basic dXNlcjpw'", f"'authorization': 'Basic {MARKER}'"),
        ("'authorization': 'Token abcdefgh'", f"'authorization': '{MARKER}'"),
        ("'token': 'ab''cdef'", f"'token': '{MARKER}'"),
        ("'token': 'ab''c'", "'token': 'ab''c'"),
        ("'token': 'abcdef\n'x'", f"'token': '{MARKER}\n'x'"),
        ("'authorization': 'Basic dXNlcjpw\nx", f"'authorization': 'Basic {MARKER}\nx"),
    ])
    def test_dict_repr_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ('\\"token\\": \\"a\\"', f'\\"token\\": \\"{MARKER}\\"'),
        ('\\"token\\":\\"a\\\\nb\\"', f'\\"token\\":\\"{MARKER}\\"'),
        ('\\"token\\": \\"\\"', '\\"token\\": \\"\\"'),
        ('\\"tokenizer\\": \\"abcdef\\"', '\\"tokenizer\\": \\"abcdef\\"'),
    ])
    def test_escaped_json_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ('h["Authorization"]="Basic dXNl"', f'h["Authorization"]="Basic {MARKER}"'),
        ("h['authorization'] : 'basic dXNl'", f"h['authorization'] : 'basic {MARKER}'"),
        ('h["Accept"] = "Basic dXNl"', 'h["Accept"] = "Basic dXNl"'),
    ])
    def test_indexed_basic_authorization_rule(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("key", ["MYSQL_PWD", "mysql_pwd", "mysqlPwd"])
    def test_mysql_pwd_is_a_credential_name(self, key):
        assert is_credential_key(key) is True

    @pytest.mark.parametrize("key", ["PWD", "OLDPWD", "pwd", "pwd_file", "mysql_host"])
    def test_a_working_directory_name_is_not(self, key):
        assert is_credential_key(key) is False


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
        "cfg=password=https://h:8:\t'SECAxhttps://u:pppppp@h" + "AKIA" + "A" * 16
        + "SECBtoken: 'q'' 'tail'",
        "note Authorization: abcdef: 'SECBBearer abcdefghijk;'x https://u:pppppp@h",
        "api_key=abcdef=\"SECA\tBearer abcdefghijkit''s,",
        "cfg=token: u.v-w:\t\"SECAhttps://u:pppppp@h=  Bearer abcdefghijk sk-aaaaaaaaaaaaaaaaaaaa",
        "abc x: secret: u.v-w:\t\"SECAhttps://u:pppppp@h,\",",
        "cfg=Authorization=https://h:8: 'SECB[REDACTED]sk-aaaaaaaaaaaaaaaaaaaapassword=abcdefgh:"
        "password=abcdefgh'\nnext",
        "api_key=https://h:8:' Bearer abcdefghijk SECBSECB[REDACTED] token: 'abcdefgh'",
        "{'k': 'api_key: abcdef:\t\"sk-aaaaaaaaaaaaaaaaaaaa\\:SECB" + "AKIA" + "A" * 16
        + "=x password=abcdefgh",
        "cfg=PGPASSWORD=abcdef:\"sk-aaaaaaaaaaaaaaaaaaaatoken: 'q';\\SECAit''s\"x",
        "a='secret=token: 'SECB" + "AKIA" + "A" * 16 + "= {'password': 'abcdefgh'}",
        "x\nnote password=token: '" + "AKIA" + "A" * 16
        + "SECAhttps://u:pppppp@hx password=abcdefgh",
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
        ("token: 'Xsecretvalue', api_key: k='-----BEGIN RSA " "PRIVATE KEY-----'\n"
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


def _redact_values_without_shortcuts(value: str) -> str:
    """`_redact_values` with every stage run on every input: the nested values
    (stage 0), every rule as it ran before #484 (stage 1), the `''`
    readings (stage 2) and the strict quoted readings (stage 3, #496)."""
    from anvil_schema import capture_policy as policy

    spans = policy._nested_value_spans(value)
    for rule in policy._FIRST_STAGE:
        edits = rule(value)
        if edits:
            if spans:
                spans = policy._map_spans(spans, policy._narrowed(value, edits))
            value = policy._apply_edits(value, edits)
    if spans:
        value = policy._replace_spans(value, spans)
    return policy._third_stage(policy._redact_doubled_quotes(value), True)


def _selectable_id(text):
    """A test id pytest can select again by node id. mutmut runs each mutant's
    tests by node id, and pytest cannot find an id that holds a backslash
    escape such as `repr()` writes for a newline or a non-ASCII letter."""
    return re.sub(r"[^A-Za-z0-9_=:'\" -]", "?", text)


class TestOrdinaryTextSkipsTheReadingsThatCannotMatch:
    """The SDK gives the server one second to take a batch, and #484's
    readings made ordinary text, which they can never match, about 30% slower
    to check. A nested value and every `''` reading need a credential name
    followed by `:` or `=`, and the `''` assignment readings need a `'`, so
    text without them skips those readings. The result is the same."""

    ORDINARY = [
        "000001" + "x" * 10000,
        json.dumps({"query": "latest quarterly revenue", "limit": 20,
                    "filters": {"region": "emea", "tags": ["finance", "q3"]}}),
        "2026-12-18T10:22:31Z INFO request_id=4f1c2a9b method=GET path=/v1/runs status=200 "
        "duration_ms=41 user_agent=Mozilla/5.0 (X11; Linux x86_64) cache=hit",
        "Here is a summary: the agent read the files and it's done. Next steps: run the tests.\n"
        "1. Check the logs.\n2. Don't deploy on Friday, it's 'risky'.",
    ]
    ORDINARY_IDS = ["large-event", "tool-arguments", "log-line", "model-response"]

    @pytest.mark.parametrize("text", ORDINARY, ids=ORDINARY_IDS)
    def test_text_without_a_credential_name_skips_the_nested_and_doubled_quote_readings(
            self, text, monkeypatch):
        from anvil_schema import capture_policy as policy
        expected = _redact_values_without_shortcuts(text)

        def unreachable(value):
            raise AssertionError("a reading that cannot match ran")

        monkeypatch.setattr(policy, "_nested_value_spans", unreachable)
        monkeypatch.setattr(policy, "_redact_doubled_quotes", unreachable)
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == expected == text and redacted == []

    @pytest.mark.parametrize("text", [
        "password=abcdefgh and token: Xsecretvalue",
        '{"api_key": "Xsecretvalue", "user": "bob", "note": "token=Xsecretvalue"}',
        "export PGPASSWORD=Xsecretvalue; curl -u admin:Xsecretvalue https://x",
    ])
    def test_text_without_a_single_quote_skips_the_doubled_quote_assignments(self, text,
                                                                           monkeypatch):
        from anvil_schema import capture_policy as policy
        expected = _redact_values_without_shortcuts(text)

        class Unreachable:
            def sub(self, replace, value):
                raise AssertionError("a `''` reading ran on text without `'`")

        monkeypatch.setattr(policy, "_DOUBLED_QUOTE_ASSIGNMENT", Unreachable())
        monkeypatch.setattr(policy, "_DOUBLED_QUOTE_REPR_ASSIGNMENT", Unreachable())
        result = enforce("x", {"v": text})[0]["v"]
        assert result == expected and "Xsecretvalue" not in result

    @pytest.mark.parametrize("name", [
        *sorted(CREDENTIAL_WORDS), *(pair.replace(" ", "_") for pair in sorted(CREDENTIAL_PAIRS)),
        *(f"MY{suffix.upper()}" for suffix in CREDENTIAL_SUFFIXES),
        "PGPASSWORD", "MYSQL_PWD", "X-Api-Key", "setCookie", "SessionKey", "AUTH", "client_secret",
        "Proxy-Authorization", "AWS_SECRET_ACCESS_KEY", "Passphrase", "\u212aey_api",
    ])
    def test_every_credential_name_still_gets_the_doubled_quote_reading(self, name):
        # The value holds no credential word, so only the name can let the
        # prefilter through: dropping any word from its list fails this test.
        text = f"note: x\n{name}: 'it''s hunter2xyz'"
        result = enforce("x", {"v": text})[0]["v"]
        if is_credential_key(name):
            assert "hunter2xyz" not in result
        assert result == _redact_values_without_shortcuts(text)

    @pytest.mark.parametrize("text", [
        *ORDINARY,
        "password: 'it''s Xsecretvalue'", "api_key: 'don''t-leak-me'",
        "a='api_key: token='chbsecret'", "{'password': 'it''s Xsecretvalue'}",
        "api_key: token=\"Xsecretvalue\" tail", "token: " + "y" * 5000 + " tail",
        "token: " + "y" * 5000 + "\ntoken: '" + "z" * 5000, "tokenizer: 'it''s fine'",
        "{\"log\": \"line1\\napi_key: hunter22xyz\"}", "PASSWORD=abcdefgh ''",
        "secret=\"abc\" 'x''y'",
        "https://h/p?access_token=abcdefghij&page=2", "Authorization: Basic dXNlcjpwYXNz",
        "token= [REDACTED]" + "q" * 4100, "\u212aEY=abcdefgh", "api\u212aey: 'it''s Xsecretvalue'",
    ], ids=lambda text: _selectable_id(text[:40]))
    def test_the_result_is_the_same_as_running_every_reading(self, text):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == _redact_values_without_shortcuts(text)


class TestTheFirstStageHelpersPinned:
    """The helpers `_redact_values` uses to follow nested values through the
    first stage, each pinned to exact outputs on its edge cases: where an
    edit is narrowed to, where a span moves and when spans merge, where a
    line ends, and what a quoted value becomes."""

    @pytest.mark.parametrize("start, text, replacement, expected", [
        (10, "abcXYZdef", "abcMdef", (13, 16, "M")),
        (10, "Xab", "Yab", (10, 11, "Y")),
        (10, "abX", "abY", (12, 13, "Y")),
        (10, "ab", "aXYb", (11, 11, "XY")),
        (10, "aXYb", "ab", (11, 13, "")),
        # The prefix and suffix do not overlap: `aXa` to `a` deletes `Xa`.
        (10, "aXa", "a", (11, 13, "")),
        (10, "aaa", "aa", (12, 13, "")),
        (10, "ab", "ab", (12, 12, "")),
        (10, "", "M", (10, 10, "M")),
        (10, "abc", "", (10, 13, "")),
        (0, "key=secret", "key=[REDACTED]", (4, 10, "[REDACTED]")),
    ])
    def test_an_edit_is_narrowed_to_what_it_changes(self, start, text, replacement, expected):
        from anvil_schema import capture_policy as policy
        assert policy._narrowed_edit(start, text, replacement) == expected

    def test_narrowing_drops_only_the_edits_that_change_nothing(self):
        from anvil_schema import capture_policy as policy
        value = "a=[REDACTED] b=secret c=xyz d"
        edits = [(0, 12, "a=[REDACTED]"), (13, 21, "b=[REDACTED]"), (22, 25, "c="),
                 (26, 26, "!"), (28, 29, "d")]
        assert policy._narrowed(value, edits) == [(15, 21, "[REDACTED]"), (24, 25, ""),
                                                  (26, 26, "!")]
        assert policy._narrowed(value, []) == []
        assert policy._narrowed(value, [(0, 1, "a")]) == []

    @pytest.mark.parametrize("value, starts, expected", [
        ("ab\r\ncd\nef", [0, 1, 4, 7], [2, 2, 6, 9]),
        ("\nab", [0, 1], [0, 3]),
        ("\r\nx", [0, 1, 2], [0, 1, 3]),
        ("\n\nab", [0, 1, 2], [0, 1, 4]),
        ("ab\r", [0], [3]),
        ("a\rb\nc", [0, 4], [3, 5]),
        ("abc", [0, 3], [3, 3]),
        ("", [0], [0]),
        ("x\r\n\r\ny", [0, 3, 5], [1, 3, 6]),
    ])
    def test_a_line_ends_before_its_line_break(self, value, starts, expected):
        from anvil_schema import capture_policy as policy
        line_end = policy._LineEnds(value)
        assert [line_end(start) for start in starts] == expected

    @pytest.mark.parametrize("value, quote, expected", [
        ("k='abcdef' tail", 2, 10),
        ("k='abcdef'", 2, 10),
        ("k='abcdef'\ttail", 2, 10),
        ("k='abcdef'\r\ntail", 2, 10),
        ("k='abcdef'\ntail", 2, 10),
        ("k='abcdef',tail", 2, 10),
        ("k='abcdef';tail", 2, 10),
        ("k='it''s' x", 2, 9),
        ('k="abcdef" x', 2, 10),
        ('k="a\'b" x', 2, 7),
        # Text glued after the closing quote, or no closing quote: to the line end.
        ("k='abcdef'x tail\nnext", 2, 16),
        ("k='abcdef'X tail\nnext", 2, 16),
        ("k='abcdef'x tail\r\nnext", 2, 16),
        ("k='abc\nmore", 2, 6),
        ("k='abc", 2, 6),
        ("k='\n", 2, 3),
        ("k='", 2, 3),
        ('k="abc\'', 2, 7),
    ])
    def test_a_nested_value_ends_at_its_quote_or_its_line(self, value, quote, expected):
        from anvil_schema import capture_policy as policy
        assert policy._nested_value_end(value, quote, policy._LineEnds(value)) == expected

    @pytest.mark.parametrize("text, expected", [
        ("'abcdef' x", "'[REDACTED]'"),
        ("'it''s ok' x", "'[REDACTED]'"),
        ("'abcdefg", "'[REDACTED]"),
        ("'abcdefg\r\nnext", "'[REDACTED]\r"),
        ("'abc\rdefg", "'[REDACTED]"),
    ])
    def test_a_quoted_value_keeps_its_quotes(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._quoted_marker(policy._DOUBLED_QUOTE_VALUE.match(text)) == expected

    @pytest.mark.parametrize("text, expected", [
        ('"abcdefg"', '"[REDACTED]"'),
        ("'abcdefg'", "'[REDACTED]'"),
    ])
    def test_a_double_quoted_value_keeps_its_double_quotes(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._quoted_marker(policy._QUOTED_VALUE.match(text)) == expected

    @pytest.mark.parametrize("text, expected", [
        ("'password': 'it''s secret' tail", "'password': '[REDACTED]' tail"),
        ("'password' :  'abcdefgh'", "'password' :  '[REDACTED]'"),
        ("'password': 'abcdefgh\r\nnext", "'password': '[REDACTED]\r\nnext"),
        ("'password': 'abcdefgh", "'password': '[REDACTED]"),
        ("'username': 'it''s secret'", "'username': 'it''s secret'"),
        ("'authorization': 'Basic [REDACTED]'", "'authorization': 'Basic [REDACTED]'"),
        ("'authorization': 'basic\t[REDACTED]\r\nnext",
         "'authorization': 'basic\t[REDACTED]\r\nnext"),
        ("'authorization': 'Basic [REDACTED] x'", "'authorization': '[REDACTED]'"),
        ("'authorization': 'Bearer [REDACTED]'", "'authorization': '[REDACTED]'"),
        # Only a `\r` is taken off the end of the value before it is compared.
        ("'authorization': 'Basic [REDACTED]  '", "'authorization': '[REDACTED]'"),
        ("'authorization': 'Basic [REDACTED]X'", "'authorization': '[REDACTED]'"),
    ])
    def test_a_repr_value_read_with_doubled_quotes(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._DOUBLED_QUOTE_REPR_ASSIGNMENT.sub(
            policy._redact_doubled_quote_repr_value, text) == expected

    @pytest.mark.parametrize("spans, edits, expected", [
        ([(10, 20)], [], [(10, 20)]),
        ([], [(0, 2, "abcd")], []),
        # Before the span: it moves by what the edit adds or removes.
        ([(10, 20)], [(0, 2, "abcd")], [(12, 22)]),
        ([(10, 20)], [(5, 10, "")], [(5, 15)]),
        ([(10, 20)], [(3, 3, "xyz"), (5, 6, "")], [(12, 22)]),
        # Starting before the span and ending inside it: the span grows to hold it.
        ([(10, 20)], [(8, 12, "XY")], [(8, 18)]),
        ([(10, 20)], [(10, 12, "")], [(10, 18)]),
        ([(10, 20)], [(9, 10, "AB")], [(11, 21)]),
        # Starting inside the span and ending after it: the span holds the replacement.
        ([(10, 20)], [(15, 25, "ABC")], [(10, 18)]),
        ([(10, 20)], [(19, 21, "")], [(10, 19)]),
        ([(10, 20)], [(19, 21, "WXYZ")], [(10, 23)]),
        ([(10, 20)], [(20, 25, "Q")], [(10, 20)]),
        ([(10, 20)], [(0, 2, "abcd"), (15, 25, "ABC")], [(12, 20)]),
        ([(10, 20)], [(0, 5, ""), (15, 25, "ABC")], [(5, 13)]),
        # An insertion right at the end of the span goes into it.
        ([(10, 20)], [(20, 20, "abc")], [(10, 23)]),
        ([(10, 20), (30, 40)], [(20, 20, "abc")], [(10, 23), (33, 43)]),
        ([(10, 20)], [(5, 25, "M")], [(5, 6)]),
        ([(10, 20)], [(12, 14, "abcdef"), (16, 17, "")], [(10, 23)]),
        # Several spans and edits, each list walked once.
        ([(2, 4), (10, 12)], [(0, 1, "xx"), (5, 6, ""), (7, 7, "abc")], [(3, 5), (13, 15)]),
        ([(2, 4), (10, 12), (30, 31)], [(3, 11, ""), (20, 21, "qqqq")], [(2, 4), (25, 26)]),
        # Spans that come to touch or overlap are merged.
        ([(0, 5), (5, 10)], [], [(0, 10)]),
        ([(0, 5), (6, 10)], [], [(0, 5), (6, 10)]),
        ([(0, 5), (6, 10)], [(4, 7, "")], [(0, 7)]),
        ([(0, 5), (6, 10)], [(5, 6, "")], [(0, 9)]),
        ([(0, 5), (6, 8)], [(3, 10, "LONGREPLACEMENT")], [(0, 18)]),
        ([(0, 2), (4, 6), (8, 10)], [(1, 9, "")], [(0, 2)]),
    ])
    def test_spans_follow_the_edits(self, spans, edits, expected):
        from anvil_schema import capture_policy as policy
        assert policy._map_spans(spans, edits) == expected

    @pytest.mark.parametrize("value, spans, expected", [
        ("abc XYZ def", [(4, 7)], "abc [REDACTED] def"),
        ("abc XYZ def", [], "abc XYZ def"),
        ("XYZ", [(0, 3)], "[REDACTED]"),
        ("aXbYc", [(1, 2), (3, 4)], "a[REDACTED]b[REDACTED]c"),
        ("[REDACTED]XYZ tail", [(10, 13)], "[REDACTED] tail"),
        ("x[REDACTED]XYZ", [(11, 14)], "x[REDACTED]"),
        ("XYZ[REDACTED] tail", [(0, 3)], "[REDACTED] tail"),
        ("XYZ[REDACTED]", [(0, 3)], "[REDACTED]"),
        ("a [REDACTED] XYZ [REDACTED] b", [(13, 16)], "a [REDACTED] [REDACTED] [REDACTED] b"),
        ("REDACTED]XYZ", [(9, 12)], "REDACTED][REDACTED]"),
        ("XYZ[REDACTED", [(0, 3)], "[REDACTED][REDACTED"),
        ("ab", [(1, 1)], "a[REDACTED]b"),
    ])
    def test_a_span_becomes_one_marker(self, value, spans, expected):
        from anvil_schema import capture_policy as policy
        assert policy._replace_spans(value, spans) == expected

    TEXTS = [
        "password=abcdefgh token: 'Xsecretvalue' AKIA" + "A" * 16,
        "curl -u admin:s3cr3tpass https://h",
        "data:\n  password: |\n    s3cr3tline\n",
        "{'password': 'Xsecretvalue'} https://u:pppppp@h",
        "nothing to see here",
    ]

    def test_a_regex_rule_runs_as_its_own_substitution(self):
        from anvil_schema import capture_policy as policy
        import functools
        rules = [rule for rule in policy._FIRST_STAGE
                 if isinstance(rule, functools.partial) and rule.func is policy._sub_edits]
        assert len(rules) == len(policy._FIRST_STAGE) - 4
        for rule in rules:
            pattern, replace = rule.args
            text_rule = policy._as_text_rule(rule)
            assert isinstance(text_rule, functools.partial)
            assert text_rule.func == pattern.sub and text_rule.args == (replace,)
            assert text_rule.keywords == {}
            for text in self.TEXTS:
                assert text_rule(text) == policy._apply_edits(text, rule(text))

    def test_an_edit_rule_runs_as_its_edits_applied(self):
        from anvil_schema import capture_policy as policy
        import functools
        rules = [policy._private_key_edits, policy._curl_user_edits, policy._yaml_block_edits,
                 policy._hidden_assignment_edits]
        assert [rule for rule in policy._FIRST_STAGE
                if not isinstance(rule, functools.partial)] == rules
        expected = {
            policy._curl_user_edits: "curl -u admin:[REDACTED] https://h",
            policy._yaml_block_edits: "data:\n  password: |\n    [REDACTED]\n",
        }
        for rule in rules:
            text_rule = policy._as_text_rule(rule)
            assert not isinstance(text_rule, functools.partial)
            for text in self.TEXTS:
                assert text_rule(text) == policy._apply_edits(text, rule(text))
        assert policy._as_text_rule(policy._curl_user_edits)(self.TEXTS[1]) == expected[
            policy._curl_user_edits]
        assert policy._as_text_rule(policy._yaml_block_edits)(self.TEXTS[2]) == expected[
            policy._yaml_block_edits]


def _param_id(value):
    """`_selectable_id` for a parameter of any type, cut to 48 characters."""
    return _selectable_id(str(value)[:48])


ISSUE_496_CASES = [
    ('password: "abc\\"defghij"', f'password: "{MARKER}"'),
    ('password: "abcdefgh', f'password: "{MARKER}'),
    ('password: "abcdefgh\r\nnext: line', f'password: "{MARKER}\r\nnext: line'),
    ("password: 'it's a long secret phrase'", f"password: '{MARKER}'"),
    ("password: 'it's a long secret phrase", f"password: '{MARKER}"),
    ("password='abcdef'ghi", f"password='{MARKER}"),
    ("password='abcdef'ghi\r\nnext", f"password='{MARKER}\r\nnext"),
    ('password="abcdef"ghi', f'password="{MARKER}'),
    ('PASSWORD="abcdefgh\\"ijkl"', f'PASSWORD="{MARKER}'),
    ('"line\\napi_key=abcdefghijkl"', f'"line\\napi_key={MARKER}"'),
    ('"line\\tapi_key: \'abcdefgh\'ijk"', f'"line\\tapi_key: \'{MARKER}'),
    ('"\\x0capi_key=abcdefghijkl"', f'"\\x0capi_key={MARKER}"'),
    ("\x1b[32mapi_key=abcdefghijkl", f"\x1b[32mapi_key={MARKER}"),
    ("\x1b[1;32mapi_key=abcdefghijkl", f"\x1b[1;32mapi_key={MARKER}"),
    ("\\u001b[32mapi_key=abcdefghijkl", f"\\u001b[32mapi_key={MARKER}"),
    ("\x1b[32mcurl -u admin:hunter2secret https://x", f"\x1b[32mcurl -u admin:{MARKER} https://x"),
    ("\\e[0mcurl -u admin:hunter2secret https://x", f"\\e[0mcurl -u admin:{MARKER} https://x"),
    ("echo\\u000acurl -u admin:hunter2secret https://x",
     f"echo\\u000acurl -u admin:{MARKER} https://x"),
    ("echo\\fcurl -u admin:hunter2secret https://x", f"echo\\fcurl -u admin:{MARKER} https://x"),
    ("echo\\vcurl -u admin:hunter2secret x", f"echo\\vcurl -u admin:{MARKER} x"),
    ("echo\\x20curl -u admin:hunter2secret x", f"echo\\x20curl -u admin:{MARKER} x"),
    ('["curl",\n  "-u",\n  "admin:hunter2secret"]', f'["curl",\n  "-u",\n  "admin:{MARKER}'),
    ('["curl",\n  "-u",\n  "admin:hunter2secret"]\nnext: "-u a:b"',
     f'["curl",\n  "-u",\n  "admin:{MARKER}\nnext: "-u a:b"'),
    ("- curl\n- -u\n- admin:hunter2secret", f"- curl\n- -u\n- admin:{MARKER}"),
    ("- 'curl'\n- -u\n- admin:hunter2secret\nx: -u a:bcdefgh",
     f"- 'curl'\n- -u\n- admin:{MARKER}\nx: -u a:bcdefgh"),
    ("  - curl\r\n  - --user\r\n  - \"admin:hunter2secret\"\r\n",
     f"  - curl\r\n  - --user\r\n  - \"admin:{MARKER}\"\r\n"),
    ('{"auth": "token=YWJjZGVmZ2g=", "note": "keep this text"}',
     f'{{"auth": "{MARKER}", "note": "keep this text"}}'),
    ('{"note": "token=YWJjZGVmZ2g=", "keep": "keep this text"}',
     f'{{"note": "token={MARKER}", "keep": "keep this text"}}'),
    ('["token=YWJjZGVmZ2g="]', f'["token={MARKER}"]'),
    ('"token=YWJjZGVmZ2g="', f'"token={MARKER}"'),
    ("{'auth': 'token=YWJjZGVmZ2g==', 'note': 'keep this text'}",
     f"{{'auth': '{MARKER}', 'note': 'keep this text'}}"),
    ("password: 'abcdef'. Then more prose here", f"password: '{MARKER}'. Then more prose here"),
    ('password: "abcdef"\'', f'password: "{MARKER}"\''),
    ('password: "abcdef"\\n', f'password: "{MARKER}"\\n'),
    ('authorization: "Basic dXNlcjpw==', f'authorization: "Basic {MARKER}'),
]

ISSUE_496_KEPT = [
    '{"data": "aGVsbG8gd29ybGQ=", "note": "keep this text"}',
    '{"note": "token=", "x": "keep this text"}',
    "{'note': 'token=', 'x': 'keep this text'}",
    "token: 'it's here'",
    "password: 'it's'",
    "password: 'it's a word' x",
    'password: "ab"',
    'password: "abc',
    "password='ab'cd",
    'password="ab"cdefgh',
    "\x1b[32mnote: hello world\x1b[0m",
    "[32mapi_key=abcdefghijkl",
    '"line\\nmonkey=abcdefghijkl"',
    '"line\\nn=abcdefghijkl"',
    "echo\\u000aps -u root:abcdefgh",
    "xcurl -u admin:abcdefgh",
    "- echo\n- -u\n- admin:hunter2secret",
    "- curl -s\n- -u\n- admin:hunter2secret",
    '["docker",\n "run",\n "-u",\n "1000:1000"]',
    '["curl",\n "-u",\n "admin:hunter2secret"',
    "curl\n-u admin:hunter2secret",
]


class TestEscapedQuotesEncodedBreaksAndArgvLists:
    """#496: escaped and unclosed quotes, text glued after a closing quote, a
    name or `curl` glued to an encoded break or an ANSI code, curl argv lists
    over several lines, and a base64 value's `=` padding before the quote
    that closes its field. Each case pins the whole output."""

    @pytest.mark.parametrize("text, expected", ISSUE_496_CASES,
                             ids=[_selectable_id(text[:48]) for text, _ in ISSUE_496_CASES])
    def test_the_value_is_replaced_and_the_rest_kept(self, text, expected):
        result, redacted = enforce("tool.requested", {"v": text, "replay_safe": True})
        assert result["v"] == expected
        assert redacted == ["/v"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text", ISSUE_496_KEPT,
                             ids=[_selectable_id(text[:48]) for text in ISSUE_496_KEPT])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("text", [text for text, _ in ISSUE_496_CASES] + ISSUE_496_KEPT,
                             ids=[_selectable_id(text[:48]) for text, _ in ISSUE_496_CASES]
                             + [_selectable_id(text[:48]) for text in ISSUE_496_KEPT])
    def test_the_result_is_the_same_as_running_every_reading(self, text):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == _redact_values_without_shortcuts(text)

    @pytest.mark.parametrize("unit", [
        '\\"', "a'", "password: 'it's ", "password='ab'c ", "\x1b[32mcurl ", "\\u000acurl -u a",
        '["curl",\n', "- curl\n- -u\n", '{"a": "token=x=", ', "\\napi_key=", "password: \"a\\\"b",
    ], ids=["escaped-dq", "apostrophes", "contractions", "glued", "ansi-curl", "encoded-curl",
            "json-argv", "yaml-argv", "base64", "encoded-name", "unclosed-dq"])
    def test_the_third_stage_is_linear(self, unit):
        assert_linear_time(scan, repeated("password: ", unit))


class TestTheThirdStageHelpersPinned:
    """The #496 helpers, each pinned to exact outputs on its edge cases."""

    @pytest.mark.parametrize("text, expected", [
        ('{"a": "token=YWJj=", "b": 1}', [(13, 18)]),
        ('{"a": "token=YWJj=" , "b": 1}', [(13, 29)]),
        ('{"a": "token=YWJj="}', [(13, 18)]),
        ('["token=YWJj="]', [(8, 13)]),
        ('"token=YWJj="', [(7, 12)]),
        ('"token=YWJj=";', [(7, 14)]),
        ('{"a": "token==", "b": 1}', [(13, 24)]),
        ("x: token=YWJj=', 'b'", [(9, 20)]),
        ('x: token=YWJj=", "b"', [(9, 20)]),
        ("'x: token=YWJj=', 'b'", [(10, 15)]),
        ('"a" "b" "token=YWJj=", "c"', [(15, 20)]),
        ('"a" "token=YWJj=", "c"', [(11, 16)]),
        ('"a" token=YWJj=", "c"', [(10, 21)]),
        ('"a"\n"token=YWJj=", "c"', [(11, 16)]),
        ("\"a\" 'token=YWJj=', 'c'", [(11, 16)]),
        ('{"a": "token=YWJj= ", "b": 1}', [(13, 29)]),
        ('{"a": "token=YWJj:", "b": 1}', [(13, 28)]),
    ], ids=_param_id)
    def test_a_base64_value_before_a_closing_quote_is_its_own_span(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._nested_value_spans(text) == expected

    def test_quote_counts_restart_on_each_line(self):
        from anvil_schema import capture_policy as policy
        counts = policy._QuoteCounts("a\"b'c\"\nd\"e'f\n'")
        assert counts(0, '"') == 0
        assert counts(3, '"') == 1 and counts(3, "'") == 0
        assert counts(6, '"') == 2 and counts(6, "'") == 1
        assert counts(7, '"') == 0 and counts(7, "'") == 0
        assert counts(9, '"') == 1
        assert counts(14, "'") == 1 and counts(14, '"') == 0

    @pytest.mark.parametrize("text, expected", [
        ("curl x", 0), ("xcurl x", None), ("-curl x", None), ("\\ncurl x", 2),
        ("\\fcurl x", 2), ("\\vcurl x", 2), ("\\u000acurl x", 6), ("\\u000Dcurl x", 6),
        ("\\u0009curl x", 6), ("\\u0020curl x", 6), ("\\u000ecurl x", None), ("\\x0ccurl x", 4),
        ("\\x20curl x", 4), ("\\x0ecurl x", None), ("\x1b[mcurl x", 3), ("\x1b[1;32mcurl x", 7),
        ("\\u001B[32mcurl x", 10), ("\\x1b[0mcurl x", 7), ("\\033[0mcurl x", 7),
        ("\\e[0mcurl x", 5), ("[32mcurl x", None), ("\x1b[32xcurl x", None),
        ("\x1b[" + "1;" * 20 + "mcurl x", None), ("xcurl \\ncurl x", 8), ("curling x", None),
    ], ids=_param_id)
    def test_a_curl_word_may_follow_an_encoded_break(self, text, expected):
        from anvil_schema import capture_policy as policy
        found = policy._next_curl(text, 0)
        assert (None if found is None else found.start()) == expected

    @pytest.mark.parametrize("text, expected", [
        ('["curl",\n "-u",\n "a:b"]\nnext', (23, False)),
        ('["curl", "-u", "a:b"]\nnext', (21, False)),
        ('[ "curl" ,\n "-u"]', (17, False)),
        ('["sudo",\n "curl",\n "-u"\n]\nx', (25, False)),
        ('["curl",\n "-u"', None),
        ('"curl",\n "-u"]', None),
        ("x curl\n", None),
        ("- curl\n- -u\n- a:b\nnext", (17, True)),
        ("- curl\n- -u\n- a:b", (17, True)),
        ("  -  'curl' \n  - -u\n\n- a", (19, True)),
        ("- curl\r\n- -u\r\n", (13, True)),
        ("- curl -s\n- -u", None),
        ("-- curl\n- -u", None),
        ("x - curl\n- -u", None),
    ], ids=_param_id)
    def test_an_argv_list_runs_to_its_end(self, text, expected):
        from anvil_schema import capture_policy as policy
        curl = policy._next_curl(text, 0)
        assert policy._ArgvEnds(text)(curl, policy._line_end(text, curl.end())) == expected

    def test_a_missing_bracket_is_looked_for_once(self):
        from anvil_schema import capture_policy as policy
        text = '["curl",\n"-u"\n["curl",\n"-u"'
        ends = policy._ArgvEnds(text)
        first = policy._next_curl(text, 0)
        assert ends(first, policy._line_end(text, first.end())) is None
        assert ends.bracket == len(text)
        second = policy._next_curl(text, first.end())
        assert ends(second, policy._line_end(text, second.end())) is None

    def test_a_bracket_found_is_reused_and_then_looked_for_again(self):
        from anvil_schema import capture_policy as policy
        text = '["curl",\n"curl",\n"-u"]\n["curl",\n"-u",\n"a:bc"]'
        ends = policy._ArgvEnds(text)
        first = policy._next_curl(text, 0)
        assert ends(first, policy._line_end(text, first.end())) == (22, False)
        second = policy._next_curl(text, first.end())
        assert ends(second, policy._line_end(text, second.end())) == (22, False)
        third = policy._next_curl(text, 23)
        assert ends(third, policy._line_end(text, third.end())) == (len(text), False)
        assert ends.bracket == len(text) - 1

    @pytest.mark.parametrize("text, expected", [
        ("curl -u a:bcdef x", []),
        ("\\ncurl -u a:bcdef x", []),
        ("\\fcurl -u a:bcdef x", [(12, 17, MARKER)]),
        ("\\fcurl -u a:bcdef x\ncurl -u c:defgh", [(12, 17, MARKER)]),
        ("\\fcurl -u a:bc\\\n -u d:efgh\nx -u g:h", [(12, 16, MARKER), (22, 26, MARKER)]),
        ('["curl",\n"-u",\n"a:bc"]\n-u d:ef', [(18, 22, MARKER)]),
        ("- curl\n- -u\n- 'a:bc'\n-u d:ef", [(17, 20, f"{MARKER}'")]),
        ("- curl\n- -u\n  - a:bc", [(18, 20, MARKER)]),
        ("- curl\n- -u\n- a\n- -u\n- b:c", [(25, 26, MARKER)]),
        ("- curl\n- --user=a:bc", [(18, 20, MARKER)]),
    ], ids=_param_id)
    def test_late_curl_edits(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._late_curl_edits(text) == expected

    @pytest.mark.parametrize("text, expected", [
        ("curl -u a:b", False), ("CURL -u a:b", False), ("xcurl", True), ("-curl", True),
        ("_curl", True), ("\"curl", True), ("'curl", True), ("curl\"", True), ("curl'", True),
        ("curl", True), ("curl\n", True), ("curl\r\n", True), ("curl  \t\n", True),
        ("curl  \t", True), ("curl  x\n", False), ("cUrL", True), ("no word here", False),
        ("curl x curl", True), ("curls", False), ("curl-x", False), ("- curl -s", False),
    ], ids=_param_id)
    def test_a_late_curl_needs_a_glued_or_listed_word(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._may_hold_late_curl(text) is expected

    @pytest.mark.parametrize("text, start, expected", [
        ("\\napi_key=x", 1, True), ("\\rpassword=x", 1, True), ("\\ttoken=x", 1, True),
        ("\\fsecret=x", 1, True), ("\\vauth=x", 1, True), ("\\u000aapi_key=x", 1, True),
        ("\\u0020api_key=x", 1, True), ("\\x0capi_key=x", 1, True), ("\\x20api_key=x", 1, True),
        ("\\napi=x", 1, False), ("\\nkey=x", 1, False), ("\\bapi_key=x", 1, False),
        ("\\n=x", 1, False), ("x\\napi_key=x", 2, True), ("napi_key=x", 0, False),
        ("\x1b[32mapi_key=x", 2, True), ("\x1b[1;32mapi_key=x", 4, True),
        ("\x1b[mapi_key=x", 2, True), ("\\u001b[0mapi_key=x", 7, True),
        ("\\033[0mapi_key=x", 5, True), ("[32mapi_key=x", 1, False),
        ("\x1b[32mapi=x", 2, False), ("\x1b[32xapi_key=x", 2, False),
        ("\x1b[123456789mapi_key=x", 2, False),
    ], ids=_param_id)
    def test_a_name_glued_to_an_encoded_break(self, text, start, expected):
        from anvil_schema import capture_policy as policy
        head = policy._ASSIGNMENT_HEAD.match(text, start)
        assert policy._encoded_name(text, head) is expected

    @pytest.mark.parametrize("text, expected", [
        ("'abcdef' x", f"'{MARKER}'"), ("'abcdef'", f"'{MARKER}'"), ("'abcdef'\r\n", f"'{MARKER}'"),
        ("'abcde' x", None), ("'it''s a'", f"'{MARKER}'"), ("'abcdef'x", f"'{MARKER}"),
        ("'abcdef'x\r\ny", f"'{MARKER}\r"), ("'abcdef'\"x", f"'{MARKER}'"),
        (f"'abcdef'{MARKER}", f"'{MARKER}'"), ("'abcdef'[x", f"'{MARKER}"),
        ("'it's a long one'", f"'{MARKER}'"), ("'it's a long'", None), ("'it's a long1'", f"'{MARKER}'"),
        ("'it's a long one", f"'{MARKER}"), ("'it's a long", None), ("'it'S a long one'", f"'{MARKER}'"),
        ("'it'3 a long one'", None), ("'a 'b a long one'", None), ("' it's a long one'", f"'{MARKER}'"),
        ("'ab\nabcdef'", None), ('"abcdef" x', f'"{MARKER}"'), ('"ab\\"cd"', None), ('"ab\\"cde"', f'"{MARKER}"'),
        ('"abcde\\\\"fg"', f'"{MARKER}'), ('"ab\\\\"cd"', None), ('"abcde"', None), ('"abcdef"x', f'"{MARKER}'),
        ('"abcdef"\'', f'"{MARKER}"'), ('"abcdef', f'"{MARKER}'), ('"abcde', None),
        ('"abcdef\r\nx', f'"{MARKER}\r'), ('"abc\\\ndef"', None), ("x", None),
        ("'" + "a" * 4096 + "' x", f"'{MARKER}'"), ("'" + "a" * 4097 + "' x\ny", f"'{MARKER}"),
        ('"' + "a" * 4096 + '" x', f'"{MARKER}"'), ('"' + "a" * 4097 + '" x\ny', f'"{MARKER}'),
    ], ids=_param_id)
    def test_the_strict_reading_of_a_quoted_value(self, text, expected):
        from anvil_schema import capture_policy as policy
        quoted = policy._STRICT_QUOTED_VALUE.match(text)
        assert (None if quoted is None else policy._strict_marker(quoted)) == expected

    @pytest.mark.parametrize("text, start, closed, expected", [
        ("x 'abcdef' y", 2, True, True), ("x 'abcdef'", 2, True, True),
        ("x 'abcdef'\"", 2, True, True), ("x 'abcdef'g", 2, True, False),
        ("x 'abcdef'[", 2, True, False), ("x 'abcdef'\\", 2, True, True),
        (f'x "{MARKER}" y', 2, False, True), (f'x "{MARKER}"', 2, False, True),
        (f'x "{MARKER}"\'', 2, False, True), (f'x "{MARKER}"g', 2, False, False),
        (f'x "{MARKER}x"', 2, False, False), ('x "abcdef" y', 2, False, False),
        ("x 'ab", 2, False, False),
    ], ids=_param_id)
    def test_a_value_read_the_same_strictly_is_left(self, text, start, closed, expected):
        from anvil_schema import capture_policy as policy
        quoted = policy._DOUBLED_QUOTE_VALUE.match(text, start) if closed else None
        assert policy._read_the_same_strictly(text, start, quoted) is expected

    @pytest.mark.parametrize("text, expected_value, expected_heads", [
        ("password: 'abcdef' x", f"password: '{MARKER}' x", []),
        ("password: 'abcdef'x", f"password: '{MARKER}'x", [0]),
        ('password: "abcdef" x', 'password: "abcdef" x', [0]),
        (f'password: "{MARKER}" x', f'password: "{MARKER}" x', []),
        ("password: abcdefgh 'x'", f"password: {MARKER} 'x'", []),
        ("note: 'x' \\napi_key: 'y'", "note: 'x' \\napi_key: 'y'", [11]),
        ("a=password: abcdefgh token: 'x'", f"a=password: {MARKER} token: 'x'", [23]),
        ("tokenizer: 'abcdefgh'g", "tokenizer: 'abcdefgh'g", []),
    ], ids=_param_id)
    def test_the_second_stage_notes_where_the_third_may_differ(self, text, expected_value,
                                                                expected_heads):
        from anvil_schema import capture_policy as policy
        heads = []
        assert policy._redact_doubled_quote_hidden_assignments(text, heads) == expected_value
        assert heads == expected_heads

    @pytest.mark.parametrize("text, expected_heads", [
        ("password: 'ab' x", [0]), ('password: "ab"', [0]), ("password: ab", []),
        ("note: 'x' \\napi_key: ab", [11]), ("tokenizer: 'ab'", []), ("note: \\x", []),
    ], ids=_param_id)
    def test_the_first_stage_notes_where_the_third_may_differ(self, text, expected_heads):
        from anvil_schema import capture_policy as policy
        heads = []
        assert policy._hidden_assignment_edits(text, heads) == []
        assert heads == expected_heads

    @pytest.mark.parametrize("text, starts, expected", [
        ("password: 'abcdef'g", [0], f"password: '{MARKER}"),
        ("password: 'abcdef'g", [], "password: 'abcdef'g"),
        ("password: 'abcdef'g", None, f"password: '{MARKER}"),
        ("password: 'abcdef' g", None, f"password: '{MARKER}' g"),
        (f"password: '{MARKER}' g", None, f"password: '{MARKER}' g"),
        ("\\napi_key: abcdefgh", None, f"\\napi_key: {MARKER}"),
        ("api_key: abcdefgh", None, "api_key: abcdefgh"),
        ("api_key: 'abcdef'g token: 'x'y", None, f"api_key: '{MARKER}"),
        ("api_key: 'ab'g token: 'abcdef'y", None, f"api_key: '{MARKER}"),
        ("api_key: 'ab' token: 'abcdef'y", None, f"api_key: 'ab' token: '{MARKER}"),
        ("api_key: 'abcdef'g\ntoken: 'abcdef'y", [0, 19], f"api_key: '{MARKER}\ntoken: '{MARKER}"),
        ("api_key: 'abcdef'g\ntoken: 'abcdef'y", [0, 18], f"api_key: '{MARKER}\ntoken: 'abcdef'y"),
        ("Authorization: 'Basic [REDACTED]'x", None, f"Authorization: '{MARKER}"),
        ("Authorization: 'Basic [REDACTED]' x", None, "Authorization: 'Basic [REDACTED]' x"),
        ('Authorization: "Basic [REDACTED]', None, 'Authorization: "Basic [REDACTED]'),
        ("Authorization: 'basic [REDACTED]", None, "Authorization: 'basic [REDACTED]"),
        ("Authorization: 'Bearer abcdef", None, f"Authorization: '{MARKER}"),
        ("tokenizer: 'abcdef'g", None, "tokenizer: 'abcdef'g"),
        ("note: x", [0], "note: x"),
    ], ids=_param_id)
    def test_the_strict_reading_at_each_name(self, text, starts, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_strict_quotes(text, starts) == expected

    @pytest.mark.parametrize("text, may_match, heads, expected", [
        ("password: 'abcdef'g", True, None, f"password: '{MARKER}"),
        ("password: 'abcdef'g", False, None, "password: 'abcdef'g"),
        ("password: 'abcdef'g", True, [], "password: 'abcdef'g"),
        ("password: 'abcdef'g", True, [0], f"password: '{MARKER}"),
        ("\\ncurl -u a:bcdef", False, None, "\\ncurl -u a:bcdef"),
        ("\\fcurl -u a:bcdef", False, None, f"\\fcurl -u a:{MARKER}"),
        ("\\fcurl -u abcdef", False, None, "\\fcurl -u abcdef"),
        ("\\fcurl -u a\\:bcdef", False, None, f"\\fcurl -u a\\:{MARKER}"),
    ], ids=_param_id)
    def test_the_third_stage_runs_where_it_can_find_something(self, text, may_match, heads,
                                                              expected):
        from anvil_schema import capture_policy as policy
        assert policy._third_stage(text, may_match, heads) == expected

    def test_text_without_a_quote_backslash_or_escape_skips_the_strict_reading(self,
                                                                                monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value, starts=None):
            raise AssertionError("the strict reading ran")

        monkeypatch.setattr(policy, "_redact_strict_quotes", unreachable)
        assert policy._redact_values("password=abcdefgh token: x") == (
            f"password={MARKER} token: x")
        assert policy._third_stage("password: x", True, None) == "password: x"

    def test_a_curl_without_a_colon_skips_the_late_curl_scan(self, monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value):
            raise AssertionError("the late curl scan ran")

        monkeypatch.setattr(policy, "_late_curl_edits", unreachable)
        assert policy._third_stage("\\fcurl -u abc", False, None) == "\\fcurl -u abc"


ISSUE_497_CASES = [
    ('["curl",\n "-H",\n "Authorization: Bearer abcdefghijklmnop",\n "-u",\n'
     ' "admin:hunter2secretXYZ"]',
     f'["curl",\n "-H",\n "Authorization: {MARKER}",\n "-u",\n "admin:{MARKER}'),
    ('["curl",\n "-d",\n "token=YWJjZGVmZ2g=",\n "-u",\n "admin:hunter2secretXYZ"]',
     f'["curl",\n "-d",\n "token={MARKER}",\n "-u",\n "admin:{MARKER}'),
    ('["curl",\n "-d",\n "[1,2]",\n "-u",\n "admin:hunter2secretXYZ"]',
     f'["curl",\n "-d",\n "[1,2]",\n "-u",\n "admin:{MARKER}'),
    ('["curl",\n "-d",\n "[3]",\n "-u",\n "admin:hunter2secretXYZ"]\nnext line',
     f'["curl",\n "-d",\n "[3]",\n "-u",\n "admin:{MARKER}\nnext line'),
    ('["curl",\n "-d",\n "a\\"]b",\n "-u",\n "admin:hunter2secretXYZ"]\nnext: "-u a:b"',
     f'["curl",\n "-d",\n "a\\"]b",\n "-u",\n "admin:{MARKER}\nnext: "-u a:b"'),
]

ISSUE_497_KEPT = [
    '["curl",\n "-d",\n "[1,2]"]\n"-u", "admin:hunter2secretXYZ"',
    '["docker",\n "-d",\n "[1,2]",\n "-u",\n "1000:1000"]',
]


class TestAJsonArgvListRunsToTheBracketThatClosesIt:
    """#497: a `]` inside an earlier argument, or in the `[REDACTED]` marker an
    earlier stage wrote, does not end a pretty-printed JSON argv list."""

    @pytest.mark.parametrize("text, expected", ISSUE_497_CASES,
                             ids=[_selectable_id(text[:48]) for text, _ in ISSUE_497_CASES])
    def test_a_later_curl_password_is_replaced(self, text, expected):
        result, redacted = enforce("tool.requested", {"v": text, "replay_safe": True})
        assert result["v"] == expected
        assert redacted == ["/v"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text", ISSUE_497_KEPT,
                             ids=[_selectable_id(text[:48]) for text in ISSUE_497_KEPT])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("text", [text for text, _ in ISSUE_497_CASES] + ISSUE_497_KEPT,
                             ids=[_selectable_id(text[:48]) for text, _ in ISSUE_497_CASES]
                             + [_selectable_id(text[:48]) for text in ISSUE_497_KEPT])
    def test_the_result_is_the_same_as_running_every_reading(self, text):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == _redact_values_without_shortcuts(text)

    @pytest.mark.parametrize("text, index, expected", [
        (', "-u", "a:b"]\nx', 0, (13, 13)),
        (', "[1,2]", "-u"]', 0, (15, 15)),
        (', "a\\"]b"]', 0, (9, 9)),
        (', "a\\\\"]', 0, (7, 7)),
        (', 1, null, "-u"]', 0, (15, 15)),
        (', "-u"', 0, (-1, 6)),
        (', "-u', 0, (-1, 5)),
        (', "a\\', 0, (-1, 5)),
        (', ["a"]]', 0, (-1, 2)),
        (', {"a": 1}]', 0, (-1, 2)),
        ('x"]"]', 1, (4, 4)),
    ], ids=_param_id)
    def test_the_closing_bracket_skips_strings(self, text, index, expected):
        from anvil_schema import capture_policy as policy
        assert policy._json_argv_close(text, index) == expected

    @pytest.mark.parametrize("text, expected", [
        ('["curl",\n "[1,2]",\n "-u"]\nnext', (25, False)),
        ('["curl",\n "[REDACTED]",\n "-u",\n "a:b"]', (38, False)),
        ('["curl",\n ["a"],\n "-u"]', (16, False)),
        ('["curl",\n "]",\n "-u"', (14, False)),
    ], ids=_param_id)
    def test_an_argv_list_runs_to_its_closing_bracket(self, text, expected):
        from anvil_schema import capture_policy as policy
        curl = policy._next_curl(text, 0)
        assert policy._ArgvEnds(text)(curl, policy._line_end(text, curl.end())) == expected

    def test_a_failed_scan_is_not_repeated(self):
        from anvil_schema import capture_policy as policy
        text = '["curl",\n"]",\n"curl",\n"]",\n{'
        ends = policy._ArgvEnds(text)
        first = policy._next_curl(text, 0)
        assert ends(first, policy._line_end(text, first.end())) == (13, False)
        assert ends.scanned == len(text) - 1 and ends.bracket == 10
        second = policy._next_curl(text, 14)
        assert ends(second, policy._line_end(text, second.end())) == (26, False)
        assert ends.scanned == len(text) - 1 and ends.bracket == 23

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


ISSUE_498_CASES = [
    ("[curl, -u, admin:hunter2secret]", f"[curl, -u, admin:{MARKER}]"),
    ('args: [curl, -u, "admin:hunter2secret"]', f'args: [curl, -u, "admin:{MARKER}"]'),
    ("{'password': \"abc\\\"defghij\"}", f"{{'password': \"{MARKER}\"}}"),
    ("[curl, --user, admin:hunter2secret, https://x.io]",
     f"[curl, --user, admin:{MARKER}, https://x.io]"),
    ("cmd: [curl, -s, -u, admin:hunter2secret, https://x.io]\nnext: line",
     f"cmd: [curl, -s, -u, admin:{MARKER}, https://x.io]\nnext: line"),
    ("[curl,-u,admin:hunter2secret]", f"[curl,-u,admin:{MARKER}"),
    ("[sudo, curl, -u, admin:hunter2secret]", f"[sudo, curl, -u, admin:{MARKER}]"),
    ("[curl, -u, admin:hunter2secret ]", f"[curl, -u, admin:{MARKER} ]"),
    ("args: [curl,\n  -u, admin:hunter2secret,\n  https://x]",
     f"args: [curl,\n  -u, admin:{MARKER},\n  https://x]"),
    ("args: [curl,\n  --user=admin:hunter2secret, https://x]",
     f"args: [curl,\n  --user=admin:{MARKER}, https://x]"),
    ("args: [curl,\n  -uadmin:hunter2secret, https://x]",
     f"args: [curl,\n  -uadmin:{MARKER}, https://x]"),
    ("args: [curl,\n  -sSu, admin:hunter2secret]", f"args: [curl,\n  -sSu, admin:{MARKER}]"),
    ("args: [curl,\n  '-u', 'admin:hunter2secret', x]",
     f"args: [curl,\n  '-u', 'admin:{MARKER}', x]"),
    ("args: [curl,\n  \"--user=admin:hunter2secret\", x]",
     f"args: [curl,\n  \"--user=admin:{MARKER}\", x]"),
    ("args: [curl,\n  \"-u admin:hunter2secret\", x]",
     f"args: [curl,\n  \"-u admin:{MARKER}\", x]"),
    ("[curl, -u, \"admin:pa\\\"ss2secret\", x]", f"[curl, -u, \"admin:{MARKER}\", x]"),
    ("[curl, -u, 'admin:it''s2secret', x]", f"[curl, -u, 'admin:{MARKER}', x]"),
    ("[curl, -d, \"[1,2]\", -u, admin:hunter2secret]",
     f"[curl, -d, \"[1,2]\", -u, admin:{MARKER}]"),
    ("['curl', '-u', 'admin:hunter2secret']", f"['curl', '-u', 'admin:{MARKER}"),
    ("[curl, -u, \"admin:hunter2secret]", f"[curl, -u, \"admin:{MARKER}]"),
    ("[curl, -uadmin:hunter2secret,\n -u, bob:secondsecret]",
     f"[curl, -uadmin:{MARKER}\n -u, bob:{MARKER}]"),
    ("{'password': \"abc\\\"defghij\", 'user': 'bob'}",
     f"{{'password': \"{MARKER}\", 'user': 'bob'}}"),
    ("{'api_key': \"abcdefgh\\\"ij\"}", f"{{'api_key': \"{MARKER}"),
    ("{'password': \"abcdefgh", f"{{'password': \"{MARKER}"),
    ("{'password' : \"abcdef\"ghi}", f"{{'password' : \"{MARKER}"),
]

ISSUE_498_KEPT = [
    "[docker, run, -u, 1000:1000]",
    "[curl, -u, admin]",
    "[curl, -s]\n-u, admin:hunter2secret",
    "use wget, curl, then -u, admin:hunter2secret",
    "[curl, [x], -u, admin:hunter2secret",
    "{'note': \"abc\\\"defghij\"}",
    "{'password': \"ab\\\"c\"}",
    "{'password': \"[REDACTED]\"}",
]


class TestFlowListsAndEscapedQuotesInReprs:
    """#498: curl argv written as a YAML flow list, and a dict repr's
    double-quoted value with an escaped quote. Each case pins the whole
    output."""

    @pytest.mark.parametrize("text, expected", ISSUE_498_CASES,
                             ids=[_selectable_id(text[:48]) for text, _ in ISSUE_498_CASES])
    def test_the_value_is_replaced_and_the_rest_kept(self, text, expected):
        result, redacted = enforce("tool.requested", {"v": text, "replay_safe": True})
        assert result["v"] == expected
        assert redacted == ["/v"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text", ISSUE_498_KEPT,
                             ids=[_selectable_id(text[:48]) for text in ISSUE_498_KEPT])
    def test_ordinary_text_is_kept(self, text):
        result, redacted = enforce("message.created", {"role": "user", "content": text})
        assert result["content"] == text and redacted == []

    @pytest.mark.parametrize("text", [text for text, _ in ISSUE_498_CASES] + ISSUE_498_KEPT,
                             ids=[_selectable_id(text[:48]) for text, _ in ISSUE_498_CASES]
                             + [_selectable_id(text[:48]) for text in ISSUE_498_KEPT])
    def test_the_result_is_the_same_as_running_every_reading(self, text):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == _redact_values_without_shortcuts(text)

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
    def test_the_new_readings_are_linear(self, prefix, unit, suffix):
        assert_linear_time(scan, repeated(prefix, unit, suffix))


class TestTheFlowListAndReprHelpersPinned:
    """The #498 helpers, each pinned to exact outputs on its edge cases."""

    @pytest.mark.parametrize("text, index, expected", [
        (", -u, [REDACTED], x]", 0, (19, 19)),
        (", [REDACTED", 0, (-1, 2)),
        (", [x]]", 0, (-1, 2)),
    ], ids=_param_id)
    def test_the_closing_bracket_skips_a_marker(self, text, index, expected):
        from anvil_schema import capture_policy as policy
        assert policy._json_argv_close(text, index, markers=True) == expected

    @pytest.mark.parametrize("text, index, expected", [
        (", -u, [REDACTED], x]", 0, (-1, 6)),
        ('", [REDACTED]"]', 1, (-1, 3)),
        ('"a", "[REDACTED]"]', 0, (17, 17)),
    ], ids=_param_id)
    def test_the_json_reading_does_not_skip_a_marker(self, text, index, expected):
        from anvil_schema import capture_policy as policy
        assert policy._json_argv_close(text, index) == expected

    @pytest.mark.parametrize("text, expected", [
        ("[curl, -u, a:b]", 14),
        ("['curl', -u, a:b]", 16),
        ("x: [sudo, curl,\n -u, a:b]\nnext", 24),
        ("[curl, \"]\", -u, a:b]", 19),
        ("[curl, [x], -u, a:b]", 9),
        ("[curl, \"-u, a:b]", 15),
        ("[curl, -u, a:b", None),
        ("[curl -u, a:b]", None),
        ("[curl , -u, a:b]", 15),
        ("[curl\t , -u, a:b]", 16),
        ("[curl\n, -u, a:b]", None),
        ("wget, curl, -u, a:b]", None),
        ("[x]curl, -u, a:b]", None),
        ("[x], curl, -u, a:b]", None),
        ("[\"curl\", -u, a:b]", None),
    ], ids=_param_id)
    def test_a_flow_list_runs_to_its_closing_bracket(self, text, expected):
        from anvil_schema import capture_policy as policy
        curl = policy._next_curl(text, 0)
        assert policy._ArgvEnds(text).flow(curl) == expected

    def test_a_flow_list_shares_the_failed_scan(self):
        from anvil_schema import capture_policy as policy
        text = "[curl, -d, \"x], [curl, -u, a:b]"
        ends = policy._ArgvEnds(text)
        first = policy._next_curl(text, 0)
        assert ends.flow(first) == 13
        assert ends.scanned == len(text) and ends.bracket == 13
        second = policy._next_curl(text, 14)
        assert ends.flow(second) == len(text) - 1
        assert ends.scanned == len(text) and ends.bracket == len(text) - 1
        assert policy._redact_values(text) == f"[curl, -d, \"x], [curl, -u, a:{MARKER}]"

    @pytest.mark.parametrize("text, end, expected", [
        (", -u, a:bc, x", 13, [(8, 10, MARKER)]),
        (", -u, a:bc ", 11, [(8, 10, MARKER)]),
        (", -u,\n a:bc", 11, [(9, 11, MARKER)]),
        (", --user, a:bc", 14, [(12, 14, MARKER)]),
        (", --user=a:bc, x", 16, [(11, 13, MARKER)]),
        (", -ua:bc, x", 11, [(6, 8, MARKER)]),
        (", -u a:bc, x", 12, [(7, 9, MARKER)]),
        (", '-u', 'a:bc', x", 17, [(11, 13, MARKER)]),
        (", '-ua:bc', x", 13, [(7, 9, MARKER)]),
        (", \"-u a:bc\", x", 14, [(8, 10, MARKER)]),
        (", -u, \"a:b\\\"c\", x", 17, [(9, 13, MARKER)]),
        (", -u, 'a:b''c', x", 17, [(9, 13, MARKER)]),
        (", -u, \"a:bc", 11, [(9, 11, MARKER)]),
        (", -u, 'a:bc", 11, [(9, 11, MARKER)]),
        (", -u, a:b c, x", 14, [(8, 11, MARKER)]),
        (", -u, abc, x", 12, []),
        (", -u, a:, x", 11, []),
        (", -u, a: , x", 12, []),
        (", -u, \"a:\", x", 13, []),
        (", -u, a:[REDACTED], x", 21, []),
        (", -u, a:b, -u, c:d", 18, [(8, 9, MARKER), (17, 18, MARKER)]),
        (", -o, -u, a:b", 13, [(12, 13, MARKER)]),
        (", -ou, a:b", 10, []),
        (", -u, a:b, x", 9, [(8, 9, MARKER)]),
    ], ids=_param_id)
    def test_a_flow_list_flag_reads_the_next_item(self, text, end, expected):
        from anvil_schema import capture_policy as policy
        assert policy._flow_flag_edits(text, 0, end) == expected

    @pytest.mark.parametrize("text, start, end, quote, expected", [
        ("ab, c", 0, 5, "", 2),
        ("ab c", 0, 4, "", 4),
        ("ab  , c", 0, 7, "", 2),
        ("ab\n, c", 0, 6, "", 2),
        ("ab", 0, 2, "", 2),
        ('a"b, c', 0, 6, "", 3),
        ('ab", c', 0, 6, '"', 2),
        ('a\\"b", c', 0, 8, '"', 4),
        ('a\\\\", c', 0, 7, '"', 3),
        ('ab', 0, 2, '"', 2),
        ('a\\', 0, 2, '"', 2),
        ("ab', c", 0, 6, "'", 2),
        ("a''b', c", 0, 8, "'", 4),
        ("ab''", 0, 4, "'", 4),
        ("ab'", 0, 3, "'", 2),
        ("ab", 0, 2, "'", 2),
    ], ids=_param_id)
    def test_a_flow_item_ends_at_its_comma_or_closing_quote(self, text, start, end, quote,
                                                           expected):
        from anvil_schema import capture_policy as policy
        assert policy._flow_item_end(text, start, end, quote) == expected

    @pytest.mark.parametrize("text, expected", [
        ("{'password': \"abc\\\"defghij\"}", f"{{'password': \"{MARKER}\"}}"),
        ("{'password':\"abc\\\"defghij\"}", f"{{'password':\"{MARKER}\"}}"),
        ("{'password'\n:\n\"abc\\\"defghij\"}", f"{{'password'\n:\n\"{MARKER}\"}}"),
        ("{'password': \"abcdefgh\r\nx", f"{{'password': \"{MARKER}\r\nx"),
        ("{'password': \"[REDACTED]\"}", "{'password': \"[REDACTED]\"}"),
        ("{'password': \"[REDACTED]\"x}", f"{{'password': \"{MARKER}"),
        ("{'authorization': \"Basic [REDACTED]\"}", "{'authorization': \"Basic [REDACTED]\"}"),
        ("{'authorization': \"Basic [REDACTED]",
         "{'authorization': \"Basic [REDACTED]"),
        ("{'note': \"abc\\\"defghij\"}", "{'note': \"abc\\\"defghij\"}"),
        ("{'password': 'abc\\'defghij'}", "{'password': 'abc\\'defghij'}"),
        ("{'password': \"ab\\\"c\"}", "{'password': \"ab\\\"c\"}"),
        ("{password: \"abc\\\"defghij\"}", "{password: \"abc\\\"defghij\"}"),
        ("{'password': \"abc\\\"defghij\", 'token': \"klm\\\"nopqrs\"}",
         f"{{'password': \"{MARKER}\", 'token': \"{MARKER}\"}}"),
        ("{'password': \"abc\\\"de 'token': \"x\"}",
         f"{{'password': \"{MARKER}"),
    ], ids=_param_id)
    def test_a_repr_value_is_read_strictly(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_strict_repr_values(text) == expected

    def test_text_without_both_quotes_skips_the_repr_reading(self, monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value):
            raise AssertionError("the repr reading ran")

        monkeypatch.setattr(policy, "_redact_strict_repr_values", unreachable)
        assert policy._third_stage("password: \"abc\\\"defghij\"", True, None) == (
            f"password: \"{MARKER}\"")
        assert policy._third_stage("{'password': 'abcdefgh'}", True, None) == (
            "{'password': 'abcdefgh'}")
        assert policy._third_stage("{'password': \"abc\\\"de\"}", False, None) == (
            "{'password': \"abc\\\"de\"}")

    @pytest.mark.parametrize("text, expected", [
        ("[curl, -u, a:b]", True),
        ("['CURL', -u, a:b]", True),
        ("[x] curl, y: z", True),
        ("x curl, y: z", False),
        ("[x] curl. y: z", False),
        ("[x] curl ,y: z", True),
        ("[x] curl \t,y: z", True),
        ("[x] curl \n,y: z", False),
        ("[x] xcurl, y: z", False),
        ("[x] -curl, y: z", False),
    ], ids=_param_id)
    def test_a_curl_before_a_comma_may_be_a_flow_list_item(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._may_hold_flow_list(text) is expected

    def test_text_without_a_flow_list_skips_the_flow_list_scan(self, monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value):
            raise AssertionError("the flow list scan ran")

        monkeypatch.setattr(policy, "_flow_list_edits", unreachable)
        assert policy._third_stage("curl, -u, a:b", False, None) == "curl, -u, a:b"
        assert policy._third_stage("[curl, -u, ab]", False, None) == "[curl, -u, ab]"
        assert policy._third_stage("[x] curl -u, a:b", False, None) == "[x] curl -u, a:b"

    @pytest.mark.parametrize("text, expected", [
        ("[curl, -u, a:b] [curl, --user, c:d]", [(13, 14, MARKER), (33, 34, MARKER)]),
        ("[curl, [curl, -u, a:b]", [(20, 21, MARKER)]),
        ("curl, -u, a:b]", []),
        ("[curl, -u, a:b", []),
        ("[x, curl, -u, a:b, [y], curl, -u, c:d]", [(16, 17, MARKER)]),
    ], ids=_param_id)
    def test_each_flow_list_is_read_once(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._flow_list_edits(text) == expected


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


_FROZEN = json.loads((Path(__file__).parent / "data" / "capture_policy_frozen.json").read_text())["cases"]


class TestRedactionIsUnchangedByItsShortcuts:
    """#500: redaction skips the scans that cannot change a text, and finds
    credential names without stopping at every name, with no change in what
    it returns.

    `data/capture_policy_frozen.json` holds what `_redact_values` and
    `enforce` returned before #500 (at 751d923) for a sample of the inputs
    that change was checked against: the #491 corpus, generated texts of
    credential-shaped and ordinary fragments, and the event kinds of
    `benchmarks/redaction.py`. Some of its strings spell a character as a
    JSON escape, so the secret scan does not read them as credentials.
    """

    @pytest.mark.parametrize("case", _FROZEN, ids=[case["id"] for case in _FROZEN])
    def test_the_output_is_what_it_was_before(self, case):
        from anvil_schema import capture_policy as policy
        text = case["text"]
        assert policy._redact_values(text) == case["redacted"]
        payload = {"content": text, "arguments": {"note": text, "items": [text]}}
        result, pointers = enforce("x", payload)
        redacted = case["redacted"]
        assert result == {"content": redacted, "arguments": {"note": redacted, "items": [redacted]},
                          **({"redactions": pointers, "replay_safe": False} if pointers else {})}
        assert pointers == case["pointers"]

    RULES = ["bearer", "openai", "aws", "github", "slack", "jwt", "private_key", "basic", "curl",
             "repr", "escaped", "yaml", "json_pair", "quoted", "bare", "url_password"]
    NAMED = ["repr", "escaped", "json_pair", "quoted", "bare"]

    @pytest.mark.parametrize("text, expected", [
        ("the agent asked the search tool for recent results", []),
        ("run curl -s example.com", ["curl"]),
        ("a: b, c=d", []),
        ("token: abc", NAMED),
        ("MAX_TOKENS=12", NAMED),
        ("Pwd= x", NAMED),
        ("key: |", ["repr", "escaped", "yaml", "json_pair", "quoted", "bare"]),
        ("key: >", ["repr", "escaped", "yaml", "json_pair", "quoted", "bare"]),
        ("key | x", []),
        ("see https://example.com/a", ["url_password"]),
        ("BEARER", ["bearer"]),
        ("a sk- b", ["openai"]),
        ("ASIA", ["aws"]),
        ("AKIA", ["aws"]),
        ("ghs_", ["github"]),
        ("ghx_", []),
        ("xox", ["slack"]),
        ("eyJ", ["jwt"]),
        ("RSA PRIVATE KEY-----", ["private_key"]),
        ("AUTHORIZATION", ["basic"]),
        ("authoriSation", []),
        ("CURL", ["curl"]),
    ], ids=["prose", "curl", "innocent-names", "credential-name", "upper-case-name", "pwd-name",
            "yaml-literal", "yaml-folded", "yaml-without-name", "url", "bearer", "openai", "aws-asia",
            "aws-akia", "github", "not-github", "slack", "jwt", "private-key", "basic",
            "not-authorization", "upper-case-curl"])
    def test_a_first_stage_rule_runs_only_on_text_it_may_change(self, text, expected, monkeypatch):
        from anvil_schema import capture_policy as policy
        ran = []

        def recording(name, rule):
            def run(value):
                ran.append(name)
                return rule(value)
            return run

        assert len(policy._FIRST_STAGE_TEXT) == len(self.RULES)
        monkeypatch.setattr(policy, "_FIRST_STAGE_TEXT", tuple(
            recording(name, rule) for name, rule in zip(self.RULES, policy._FIRST_STAGE_TEXT)))
        assert policy._redact_values(text) == text
        assert ran == expected

    @pytest.mark.parametrize("text", ["a: b, c=d", "see https://example.com/a?x=1", "MAX = 3"],
                             ids=["innocent-names", "url", "upper-case"])
    def test_the_last_first_stage_rule_runs_only_on_text_with_a_credential_name(
            self, text, monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value, heads=None):
            raise AssertionError("a rule that cannot change the text ran")

        monkeypatch.setattr(policy, "_hidden_assignment_edits", unreachable)
        assert policy._redact_values(text) == text

    def test_names_are_not_searched_for_one_at_a_time(self, monkeypatch):
        from anvil_schema import capture_policy as policy
        heads = policy._ASSIGNMENT_HEAD

        class NoSearch:
            def search(self, *args):
                raise AssertionError("every name was searched for")

            def __getattr__(self, name):
                return getattr(heads, name)

        monkeypatch.setattr(policy, "_ASSIGNMENT_HEAD", NoSearch())
        text = "a: b, api_key: k='xyzxyzxyz' x, note=it's here, \\npassword=hunter22 'token': \"abc\\\"defghij\""
        assert policy._redact_values(text) == (
            f"a: b, api_key: {MARKER} x, note=it's here, \\npassword={MARKER} "
            f"'token': \"{MARKER}\"")

    @staticmethod
    def _heads_holding_a_part(text):
        from anvil_schema import capture_policy as policy
        return [head.start() for head in policy._ASSIGNMENT_HEAD.finditer(text)
                if any(part in head["name"].lower() for part in policy._CREDENTIAL_NAME_PARTS)]

    @pytest.mark.parametrize("text", [
        "a: b token: c max_tokens=1 monkey: x sort_key=y",
        "secretoken: x passkey: y cookieauth= z",
        "Set-Cookie: a; X-Api-Key: b; MYSQL_PWD=c; AUTH: d",
        "k" * 125 + "key: x",
        "key" + "a" * 125 + ": x",
        "a" * 126 + "key: x token: y",
        "x " + "a" * 126 + "key: y",
        "a" * 400 + "key: x, token=y",
        "\\napi_key=x [32mtoken: y \\u000apassword: z",
        "key key: token tokenx=1 auth\n:2",
        "",
    ], ids=["names", "overlapping-parts", "header-names", "name-of-128", "part-first-128",
            "name-of-129", "name-of-129-after-blank", "long-run", "encoded-names", "repeated-parts",
            "empty"])
    def test_credential_heads_are_the_heads_whose_name_holds_a_part(self, text):
        from anvil_schema import capture_policy as policy
        assert [head.start() for head in policy._credential_heads(text)] == \
            self._heads_holding_a_part(text)

    @pytest.mark.parametrize("text", [
        "\u212aey: x token: y",
        "\u0130 token: y a: b",
        "pas\u017f: x passkey: y",
    ], ids=["kelvin-sign", "dotted-capital-i", "long-s"])
    def test_credential_heads_hold_every_head_whose_name_holds_a_part(self, text):
        from anvil_schema import capture_policy as policy
        found = [head.start() for head in policy._credential_heads(text)]
        every = [head.start() for head in policy._ASSIGNMENT_HEAD.finditer(text)]
        assert set(self._heads_holding_a_part(text)) <= set(found) <= set(every)
        assert found == sorted(found)

    @pytest.mark.parametrize("key, expected", [
        ("", False), ("note", False), ("AUTH", True), ("x-api-key", True), ("monkey", False),
        ("mysql_pwd", True), ("PWD", False),
    ], ids=["empty", "note", "auth", "api-key", "monkey", "mysql-pwd", "pwd"])
    def test_a_key_without_a_part_is_no_credential(self, key, expected):
        assert is_credential_key(key) is expected


ISSUE_524_CASES = [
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
    ("{b'authorization': b'Basic ZmFrZTpmYWtlcGFzcw==', b'x-api-key': b'FAKE-not-a-real-key-123'}",
     f"{{b'authorization': b'Basic {MARKER}', b'x-api-key': b'{MARKER}'}}"),
]
ISSUE_524_IDS = ["control", "token-bytes", "password-bytes", "bytes-key", "named-bytes",
                 "call-keyword", "unicode-prefix", "f-prefix", "raw-prefix", "two-values",
                 "double-quoted", "bytes-headers"]


class TestPrefixedStringLiterals:
    """#524: a string prefix (`b`, `r`, `u`, `f`, `rb`, `br`, `fr`, `rf`, any
    letter case) right before the quote that opens a credential's value is
    part of the quoting. The prefix and quotes are kept and the value goes."""

    @pytest.mark.parametrize("text, expected", ISSUE_524_CASES, ids=ISSUE_524_IDS)
    def test_the_value_is_replaced_and_the_prefix_kept(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == expected
        result, redacted = enforce("tool.result", {"output": text, "replay_safe": True})
        assert result["output"] == expected
        assert redacted == ["/output"] and result["replay_safe"] is False

    @pytest.mark.parametrize("text, expected", [
        ("{'token': B'hunter2secret'}", f"{{'token': B'{MARKER}'}}"),
        ("{'token': BR'hunter2secret'}", f"{{'token': BR'{MARKER}'}}"),
        ("{'token': Rb'hunter2secret'}", f"{{'token': Rb'{MARKER}'}}"),
        ("{'token': fR'hunter2secret'}", f"{{'token': fR'{MARKER}'}}"),
        ("{'token': rF'hunter2secret'}", f"{{'token': rF'{MARKER}'}}"),
        ("{'token': U\"hunter2secret\"}", f"{{'token': U\"{MARKER}\"}}"),
        ("password = b'hunter2secret'", f"password = b'{MARKER}'"),
        ("PGPASSWORD: br'hunter2secret'", f"PGPASSWORD: br'{MARKER}'"),
        ("{'secret':b'hunter2secret'}", f"{{'secret':b'{MARKER}'}}"),
        ("Authorization: b'Basic ZmFrZTpmYWtlcGFzcw=='", f"Authorization: b'Basic {MARKER}'"),
        ('headers[b"Authorization"] = b"Basic ZmFrZTpmYWtlcGFzcw=="',
         f'headers[b"Authorization"] = b"Basic {MARKER}"'),
        ("{'Proxy-Authorization': rb'Basic ZmFrZTpmYWtlcGFzcw=='}",
         f"{{'Proxy-Authorization': rb'Basic {MARKER}'}}"),
        ("{b'authorization': b'Basic abcd efgh'}", f"{{b'authorization': b'{MARKER}'}}"),
        ("{'password': b'Basic ZmFrZTpmYWtlcGFzcw=='}", f"{{'password': b'{MARKER}'}}"),
        ("{'password': b'hunter2secret\nnext line'}", f"{{'password': b'{MARKER}\nnext line'}}"),
        ("{'password': b'hunter2secret'x, 'a': 1}", f"{{'password': b'{MARKER}"),
        ("{'password': b\"abc\\\"defghij\"}", f"{{'password': b\"{MARKER}\"}}"),
    ], ids=["upper-b", "upper-br", "mixed-rb", "mixed-fr", "mixed-rf", "upper-u-double",
            "spaced-equals", "glued-name", "no-blank", "basic-bare-name", "basic-subscript",
            "basic-proxy", "basic-with-more", "basic-under-password", "unclosed-line",
            "glued-after-quote", "escaped-double-quote"])
    def test_every_prefix_and_reading_is_covered(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == expected

    @pytest.mark.parametrize("text", [
        "{'token': b'abc'}",
        "password=b'abcde'",
        "{'tokenizer': b'hunter2secret'}",
        "{'note': b'hunter2secret'}",
        "data=b'hunter2secret'",
        "print(b'hunter2secret', r'C:/x/y', f'{name}x')",
        "{'token': x'hunter2secret'}",
        "{'token': bb'hunter2secret'}",
        "{'token': ub'hunter2secret'}",
        "{'token': ab'hunter2secret'}",
        "{'token' b'hunter2secret'}",
        "{'token\": b'hunter2secret'}",
        "{'" + "a" * 125 + "key': b'hunter2secret'}",
        "a" * 125 + "key=b'hunter2secret'",
        "{'token':" + " " * 17 + "b'hunter2secret'}",
        "{'Authorization': b'Basic [REDACTED]'}",
        f"{{'token': b'{MARKER}'}}",
    ], ids=["short", "short-named", "tokenizer", "innocent-name", "innocent-bytes",
            "no-names", "not-a-prefix", "doubled-prefix", "u-before-b", "word-before-b",
            "no-separator", "mismatched-key-quotes", "key-of-129", "name-of-129",
            "seventeen-blanks", "basic-marker", "marker"])
    def test_other_text_is_kept(self, text):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == text
        result, redacted = enforce("tool.result", {"output": text})
        assert result == {"output": text} and redacted == []

    def test_a_bearer_value_an_earlier_rule_replaced_is_not_changed_again(self):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values("{'Authorization': b'Bearer hunter2secret'}") == (
            f"{{'Authorization': b'{MARKER}'}}")

    @pytest.mark.parametrize("text, expected", [
        ("{'token': b'x'}", "token"),
        ("{b'token': b'x'}", "token"),
        ('{"token": b"x"}', "token"),
        ("token = b'x'", "token"),
        ("a.b-c_d=b'x'", "a.b-c_d"),
        ("{'token'=b'x'}", None),
        ("{token': b'x'}", None),
        ("'': b'x'", None),
        ("{'" + "k" * 128 + "': b'x'}", "k" * 128),
        ("{'" + "k" * 129 + "': b'x'}", None),
        ("k" * 128 + "=b'x'", "k" * 128),
        ("k" * 129 + "=b'x'", None),
        ("token" + " " * 16 + "=b'x'", "token"),
        ("token" + " " * 17 + "=b'x'", None),
        (" =b'x'", None),
    ], ids=["repr", "bytes-key", "json", "spaced", "name-chars", "quoted-name-equals",
            "unopened-quote", "empty-quoted", "quoted-128", "quoted-129", "bare-128", "bare-129",
            "sixteen-blanks", "seventeen-blanks", "no-name"])
    def test_the_name_before_a_prefixed_literal(self, text, expected):
        from anvil_schema import capture_policy as policy
        head = policy._PREFIXED_LITERAL.search(text)
        assert head is not None
        assert policy._prefixed_literal_name(text, head.start()) == expected

    def test_text_without_a_prefixed_literal_skips_the_reading(self, monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value):
            raise AssertionError("the prefixed literal reading ran")

        monkeypatch.setattr(policy, "_redact_prefixed_literals", unreachable)
        assert policy._third_stage("{'password': 'abcdefgh'}", True, None) == (
            "{'password': 'abcdefgh'}")
        assert policy._third_stage("password: x'abcdefgh'", True, None) == (
            "password: x'abcdefgh'")
        assert policy._third_stage("{'password': b'abcdefgh'}", False, None) == (
            "{'password': b'abcdefgh'}")

    @pytest.mark.parametrize("text, expected", [
        ("a: b'x' token=b'hunter2secret' c: b'y'", f"a: b'x' token=b'{MARKER}' c: b'y'"),
        ("token=b'note=b'hunter2secret'", f"token=b'{MARKER}'"),
        ("token=b'abc' password=b'hunter2secret'",
         f"token=b'abc' password=b'{MARKER}'"),
        (f"{{'token': b'{MARKER}', 'password': b'hunter2secret'}}",
         f"{{'token': b'{MARKER}', 'password': b'{MARKER}'}}"),
        ("token=b'password':b'hunter2secret'", f"token=b'{MARKER}':b'{MARKER}'"),
    ], ids=["innocent-around", "name-inside-value", "short-then-long", "marker-then-value",
            "head-at-value-end"])
    def test_each_literal_is_read_once(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_prefixed_literals(text) == expected

    def test_text_without_an_authorization_name_skips_the_basic_reading(self, monkeypatch):
        from anvil_schema import capture_policy as policy

        class NoSub:
            def sub(self, *args):
                raise AssertionError("the Basic reading ran")

        monkeypatch.setattr(policy, "_PREFIXED_BASIC_AUTHORIZATION", NoSub())
        assert policy._redact_prefixed_literals("auth: b'Basic abcdefgh'") == (
            f"auth: b'{MARKER}'")
        assert policy._redact_prefixed_literals("authoriSation: b'Basic abcdefgh'") == (
            "authoriSation: b'Basic abcdefgh'")
        assert policy._redact_prefixed_literals("zat: b'Basic abcdefgh'") == (
            "zat: b'Basic abcdefgh'")


def _json_escaped(text: str) -> str:
    """`text` as a JSON string inside a JSON document, without its outer
    quotes: each `"` becomes a backslash and a quote."""
    return json.dumps(text)[1:-1]


class TestPrefixedLiteralsInEncodedText:
    """#524 review: a prefixed literal inside a JSON-escaped dict repr, and
    one after a name glued to an encoded break or ANSI code, loses its value
    as the same text without the prefix does."""

    @pytest.mark.parametrize("inner, expected", [
        ('{"password": b"hunter2secret"}', f'{{"password": b"{MARKER}"}}'),
        ('{"token": rb"hunter2secret"}', f'{{"token": rb"{MARKER}"}}'),
        ('{"api_key": U"hunter2secret", "x": 1}', f'{{"api_key": U"{MARKER}", "x": 1}}'),
        ('{b"password": b"hunter2secret"}', f'{{b"password": b"{MARKER}"}}'),
        ('{"password":Rb"abc"}', f'{{"password":Rb"{MARKER}"}}'),
        ('{"password" : f"hunter2secret"}', f'{{"password" : f"{MARKER}"}}'),
        ('{"password": b"a\\\\x00bcdefgh"}', f'{{"password": b"{MARKER}"}}'),
        ('{"password": b"it\'s secret"}', f'{{"password": b"{MARKER}"}}'),
        ('{"Authorization": b"Basic ZmFrZTpmYWtlcGFzcw=="}',
         f'{{"Authorization": b"{MARKER}"}}'),
        ('{"password": b"hunter2secret", "token": br"faketoken123"}',
         f'{{"password": b"{MARKER}", "token": br"{MARKER}"}}'),
    ], ids=["review-case", "raw-bytes", "upper-u", "bytes-key", "short-glued", "spaced",
            "escaped-bytes", "single-quote-inside", "basic", "two-values"])
    def test_a_json_escaped_dict_repr_loses_the_value(self, inner, expected):
        from anvil_schema import capture_policy as policy
        text = '{"content": "' + _json_escaped(inner) + '"}'
        want = '{"content": "' + _json_escaped(expected) + '"}'
        assert policy._redact_values(text) == want
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == want and redacted == ["/output"]

    def test_the_review_input_is_redacted(self):
        text = '{"content": "{\\"password\\": b\\"hunter2secret\\"}"}'
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == '{"content": "{\\"password\\": b\\"' + MARKER + '\\"}"}'
        assert redacted == ["/output"]

    @pytest.mark.parametrize("inner", [
        '{"password": b""}',
        '{"tokenizer": b"hunter2secret"}',
        '{"note": rb"hunter2secret"}',
        '{"password": x"hunter2secret"}',
        '{"password": bb"hunter2secret"}',
        '{"password" b"hunter2secret"}',
        '{"password": b"hunter2secret}',
        '{"' + "k" * 126 + 'key": b"hunter2secret"}',
        '{"password":' + " " * 17 + 'b"hunter2secret"}',
        f'{{"password": b"{MARKER}"}}',
    ], ids=["empty", "tokenizer", "innocent-name", "not-a-prefix", "doubled-prefix",
            "no-separator", "unclosed", "name-of-129", "seventeen-blanks", "marker"])
    def test_other_json_escaped_text_is_kept(self, inner):
        from anvil_schema import capture_policy as policy
        text = '{"content": "' + _json_escaped(inner) + '"}'
        assert policy._redact_values(text) == text

    @pytest.mark.parametrize("text, expected", [
        ('b\\"content\\":  br\\"C:/x\', \\"password\\" : \\"hunter2secret\\"',
         'b\\"content\\":  br\\"C:/x\', \\"password\\" : \\"' + MARKER + '\\"'),
        ('\\"note\\": b\\"x, \\"token\\": b\\"hunter2secret\\"',
         '\\"note\\": b\\"x, \\"token\\": b\\"' + MARKER + '\\"'),
        ('\\"note\\": b\\"password\\": b\\"hunter2secret\\"',
         '\\"note\\": b\\"password\\": b\\"' + MARKER + '\\"'),
    ], ids=["innocent-value-before-unprefixed", "innocent-value-before-prefixed",
            "innocent-value-is-a-head"])
    def test_an_innocent_escaped_value_hides_no_credential(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == expected

    def test_the_escaped_reading_is_bounded_by_sixteen_blanks(self):
        from anvil_schema import capture_policy as policy
        text = '\\"token\\"' + " " * 16 + ":" + " " * 16 + 'b\\"hunter2secret\\"'
        assert policy._redact_values(text) == (
            '\\"token\\"' + " " * 16 + ":" + " " * 16 + 'b\\"' + MARKER + '\\"')

    @pytest.mark.parametrize("name", ["api_key", "apiKey", "private_key", "credentials",
                                      "password", "token"])
    @pytest.mark.parametrize("glue", ["\n", "\t", "\r"], ids=["newline", "tab", "return"])
    def test_a_name_glued_to_an_encoded_break_is_read(self, name, glue):
        from anvil_schema import capture_policy as policy
        text = json.dumps({"log": f"start{glue}{name}=b'hunter2secret'{glue}end"})
        want = json.dumps({"log": f"start{glue}{name}=b'{MARKER}'{glue}end"})
        assert policy._redact_values(text) == want
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == want and redacted == ["/output"]

    @pytest.mark.parametrize("text, expected", [
        ("start\\u000aapi_key=b'hunter2secret'", f"start\\u000aapi_key=b'{MARKER}'"),
        ("\\u001b[32mapi_key=b'hunter2secret'", f"\\u001b[32mapi_key=b'{MARKER}'"),
        ("\x1b[32mapiKey: rb'hunter2secret'", f"\x1b[32mapiKey: rb'{MARKER}'"),
        ("\\x1b[1;32mprivate_key=u'hunter2secret'", f"\\x1b[1;32mprivate_key=u'{MARKER}'"),
        ("\\x0ccredentials=b\"hunter2secret\"", f"\\x0ccredentials=b\"{MARKER}\""),
        ("x\\napi_key = B'hunter2secret' y", f"x\\napi_key = B'{MARKER}' y"),
    ], ids=["unicode-break", "ansi-encoded", "ansi-raw", "ansi-two-codes", "form-feed",
            "spaced"])
    def test_a_name_glued_to_an_encoding_is_read(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == expected

    @pytest.mark.parametrize("text", [
        "start\\nnote=b'hunter2secret'",
        "start\\ntokenizer=b'hunter2secret'",
        "[32mapi_key_no=b'hunter2secret'",
        "x[32mapi_key=b'hunter2secret'",
        "start\\qapi_key=b'hunter2secret'",
        "start\\napi_key: b'abc'",
    ], ids=["innocent", "tokenizer", "no-escape-before-ansi", "bracket-only",
            "not-an-encoding", "short"])
    def test_other_glued_names_are_kept(self, text):
        from anvil_schema import capture_policy as policy
        assert policy._redact_values(text) == text


class TestPrefixedLiteralBounds:
    """#524 review: the scan-consumption guards and the 16-blank limits."""

    @pytest.mark.parametrize("text, expected", [
        ("token=b'abc password=b'hunter2secret' x", f"token=b'{MARKER}' x"),
        ("token=b'hunter2secret' password=b'hunter2secret'",
         f"token=b'{MARKER}' password=b'{MARKER}'"),
    ], ids=["value-holds-a-name", "two-values"])
    def test_a_name_inside_a_read_value_is_not_read_again(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_prefixed_literals(text) == expected
        assert policy._redact_values(text) == expected

    def test_sixteen_blanks_after_the_separator_are_read(self):
        from anvil_schema import capture_policy as policy
        text = "token=" + " " * 16 + "b'hunter2secret'"
        assert policy._redact_prefixed_literals(text) == (
            "token=" + " " * 16 + f"b'{MARKER}'")

    @pytest.mark.parametrize("text, expected", [
        ("{'Authorization': b'Basic abcd'}", f"{{'Authorization': b'Basic {MARKER}'}}"),
        ("{'Authorization': b'Basic abc'}", f"{{'Authorization': b'{MARKER}'}}"),
        ("{'Authorization': b'Basic" + " " * 16 + "abcdefgh'}",
         "{'Authorization': b'Basic" + " " * 16 + f"{MARKER}'}}"),
        ("{'Authorization': b'Basic" + " " * 17 + "abcdefgh'}",
         f"{{'Authorization': b'{MARKER}'}}"),
        ("Authorization" + " " * 16 + ":" + " " * 16 + "b'Basic abcdefgh'",
         "Authorization" + " " * 16 + ":" + " " * 16 + f"b'Basic {MARKER}'"),
    ], ids=["four-characters", "three-characters", "sixteen-blanks", "seventeen-blanks",
            "spaced-separator"])
    def test_the_basic_reading_bounds(self, text, expected):
        from anvil_schema import capture_policy as policy
        assert policy._redact_prefixed_literals(text) == expected


class TestTheEscapedPrefixedReadingOnlyAdds:
    """#524 re-review: the JSON-escaped prefixed reading runs last, on the
    output of every other rule, so it only replaces more text. A credential's
    value that ends at a `\\"` inside a later credential's value never hides
    that credential's name from the rules that read it."""

    @pytest.mark.parametrize("inner, expected", [
        ("{\"token\": b\"abc password='hunter2\"secret99'}",
         f"{{\"token\": b\"abc password='{MARKER}'}}"),
        ("{\"token\": b\"abc password: 'hunter2\"secret99'\", \"x\": 1}",
         f"{{\"token\": b\"{MARKER}\", \"x\": 1}}"),
        ("{\"note\": b\"abc\", \"token\": b\"x secret='hunter2\"secret99'\"}",
         f"{{\"note\": b\"abc\", \"token\": b\"{MARKER}\"}}"),
        ("{\"token\": b\"abc\", \"password\": 'hunter2\"secret99'}",
         f"{{\"token\": b\"{MARKER}\", \"password\": 'hunter2\"secret99'}}"),
        ("{\"api_key\": rb\"faketoken123\", \"password\": b\"hunter2secret\", "
         "\"token\": U\"faketoken456\"}",
         f"{{\"api_key\": rb\"{MARKER}\", \"password\": b\"{MARKER}\", \"token\": U\"{MARKER}\"}}"),
        ("{\"token\": b\"faketoken123\", \"note\": b\"x password='a\"bcdefgh99'\"}",
         f"{{\"token\": b\"{MARKER}\", \"note\": b\"x password='{MARKER}'\"}}"),
        ("{\"note\": b\"hello\", \"password\": b\"hunter2secret\"}",
         f"{{\"note\": b\"hello\", \"password\": b\"{MARKER}\"}}"),
        ("{\"note\": b\"abc password='hunter2\"secret99'\"}",
         f"{{\"note\": b\"abc password='{MARKER}'\"}}"),
    ], ids=["review-case", "later-name-in-value", "later-name-after-innocent",
            "later-value-holds-quote", "three-on-one-line", "credential-then-innocent",
            "innocent-then-credential", "innocent-holds-credential"])
    def test_a_later_credential_keeps_its_redaction(self, inner, expected):
        from anvil_schema import capture_policy as policy
        text = json.dumps({"output": inner})
        want = json.dumps({"output": expected})
        assert policy._redact_values(text) == want
        result, redacted = enforce("tool.result", {"output": text})
        assert result["output"] == want and redacted == ["/output"]

    def test_the_review_case_keeps_no_part_of_the_secret(self):
        text = json.dumps({"output": "{\"token\": b\"abc password='hunter2\"secret99'}"})
        result, _ = enforce("tool.result", {"output": text})
        assert "secret99" not in result["output"] and "hunter2" not in result["output"]

    def test_a_settings_call_after_an_escaped_authorization_is_read(self):
        from anvil_schema import capture_policy as policy
        text = '\\"Authorization\\":U\\"zz, settings(auth=\'hunter2\\\\\\"secret99\')'
        assert policy._redact_values(text) == (
            '\\"Authorization\\":U\\"zz, settings(auth=\'' + MARKER + '\')')

    def test_the_reading_is_not_a_first_stage_rule(self):
        from anvil_schema import capture_policy as policy
        assert policy._escaped_prefixed_edits not in policy._FIRST_STAGE

    def test_a_read_value_is_not_read_again_as_a_name(self):
        from anvil_schema import capture_policy as policy
        text = '\\"token\\": b\\"password\\": b\\"hunter2secret\\"'
        assert policy._redact_values(text) == (
            '\\"token\\": b\\"' + MARKER + '\\": b\\"hunter2secret\\"')

    @pytest.mark.parametrize("length, read", [(200, True), (4096, True), (4097, False)],
                             ids=["200", "4096", "4097"])
    def test_a_value_is_read_up_to_4096_characters(self, length, read):
        from anvil_schema import capture_policy as policy
        text = '\\"token\\": b\\"' + "a" * length + '\\"'
        expected = '\\"token\\": b\\"' + MARKER + '\\"' if read else text
        assert policy._redact_values(text) == expected

    def test_text_without_an_escaped_quote_skips_the_reading(self, monkeypatch):
        from anvil_schema import capture_policy as policy

        def unreachable(value):
            raise AssertionError("the escaped prefixed reading ran")

        monkeypatch.setattr(policy, "_escaped_prefixed_edits", unreachable)
        assert policy._third_stage("{'password': 'abcdefgh'}", True, None) == (
            "{'password': 'abcdefgh'}")
        assert policy._third_stage('\\"password\\": b\\"abcdefgh\\"', False, None) == (
            '\\"password\\": b\\"abcdefgh\\"')


class TestUserinfoToTheLastAtSignAndNestedYamlLists:
    """#540: the server's cases, run against the package, and each bound."""

    @pytest.mark.parametrize("text, expected", [
        ("postgres://admin:P@ssw0rd!@db:5432/app", f"postgres://admin:{MARKER}@db:5432/app"),
        ("redis://:My@Secret#Pass@cache:6379", f"redis://:{MARKER}@cache:6379"),
        ("https://bob:correct horse battery@host/", f"https://bob:{MARKER}@host/"),
        ("https://bob:my p@ss word@host/x", f"https://bob:{MARKER}@host/x"),
        ("postgres://u:it's@me@db/app", f"postgres://u:{MARKER}@db/app"),
        ("postgres://app:pw@db:5432 user=bob@example.com", f"postgres://app:{MARKER}@example.com"),
        ("https://bob:123 horse@host/", "https://bob:123 horse@host/"),
        ("see http://localhost:3000 or mail admin@example.com",
         "see http://localhost:3000 or mail admin@example.com"),
        ("http://h:8080\nmail admin@example.com", "http://h:8080\nmail admin@example.com"),
        ('{"url": "http://h:80", "to": "a@b.c"}', '{"url": "http://h:80", "to": "a@b.c"}'),
        ("https://u:" + "a b" * 85 + "c@h", f"https://u:{MARKER}@h"),
        ("https://u:" + "a b" * 85 + "cd@h", "https://u:" + "a b" * 85 + "cd@h"),
    ], ids=["at-sign", "empty-user", "blanks", "blanks-and-at", "quote-and-at", "later-at-sign",
            "port-like-start", "port", "line-break", "quote", "256-characters", "257-characters"])
    def test_url_userinfo(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected

    @pytest.mark.parametrize("text, expected", [
        ("- - password: |\n      s3cr3tvalue\n", f"- - password: |\n      {MARKER}\n"),
        ("- - password: >\n      s3cr3tvalue\n", f"- - password: >\n      {MARKER}\n"),
        ("- - - token: |-\n        abcdefghijkl\n      role: admin\n",
         f"- - - token: |-\n        {MARKER}\n      role: admin\n"),
        ("- - password: |\n    s3cr3tvalue\n", "- - password: |\n    s3cr3tvalue\n"),
        (" " * 64 + "- " * 64 + "password: |\n" + " " * 200 + "s3cr3tvalue\n",
         " " * 64 + "- " * 64 + "password: |\n" + " " * 200 + MARKER + "\n"),
        ("- " * 65 + "password: |\n" + " " * 200 + "s3cr3tvalue\n",
         "- " * 65 + "password: |\n" + " " * 200 + "s3cr3tvalue\n"),
    ], ids=["literal", "folded", "three-deep", "not-past-the-key", "64-markers", "65-markers"])
    def test_a_yaml_block_under_nested_list_items(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected


class TestUserinfoPasswordHoldingASlash:
    """#558: the server's cases, run against the package."""

    @pytest.mark.parametrize("text, expected", [
        ("postgresql+asyncpg://u:Zx9+/Kq2w==@db:5432/anvil",
         f"postgresql+asyncpg://u:{MARKER}@db:5432/anvil"),
        ("scheme://:pa/ss@host", f"scheme://:{MARKER}@host"),
        ("postgres://u:pa/ss@word@db/app", f"postgres://u:{MARKER}@db/app"),
        ("postgres://u:pa/ss@db/users/@alice", f"postgres://u:{MARKER}@db/users/@alice"),
        ("http://host:8080/path", "http://host:8080/path"),
        ("https://example.com/a@b", "https://example.com/a@b"),
        ("http://host/x?u=a@b", "http://host/x?u=a@b"),
        ("http://host:8080/users/@alice", "http://host:8080/users/@alice"),
        ("http://[::1]:8080/a@b", "http://[::1]:8080/a@b"),
        ("postgres://u:/Kq2w==@db/app", f"postgres://u:{MARKER}@db/app"),
        ("postgres://u://Kq2w==@db/app", "postgres://u://Kq2w==@db/app"),
        ("https://example.com?next=https://foo.com/@user", "https://example.com?next=https://foo.com/@user"),
        ("file://C:/proj/node_modules/@babel/core", "file://C:/proj/node_modules/@babel/core"),
        ("http://host:?q=a/b@c", "http://host:?q=a/b@c"),
        ("postgres://u:ab/cd@ef/gh@db/app", f"postgres://u:{MARKER}@ef/gh@db/app"),
        ("https://x.com?u=mailto:a/b@c.com", f"https://x.com?u=mailto:{MARKER}@c.com"),
        ("http://host:/a@b", f"http://host:{MARKER}@b"),
        ("http://host:{port}/api/@me", f"http://host:{MARKER}@me"),
        ("git+ssh://host:org/repo.git@v1.0", f"git+ssh://host:{MARKER}@v1.0"),
        ("docker://registry:latest/image@sha256:abc", f"docker://registry:{MARKER}@sha256:abc"),
    ], ids=["issue", "empty-user", "slash-then-at", "at-in-path", "port-and-path", "at-in-path-only",
            "at-in-query", "port-then-at", "ipv6", "slash-first", "double-slash-first", "url-in-query",
            "windows-file", "empty-port-query", "at-after-a-second-slash", "colon-in-query", "empty-port",
            "templated-port", "scp-style-git", "registry-tag"])
    def test_url_userinfo(self, text, expected):
        assert enforce("x", {"v": text})[0]["v"] == expected


class TestTheSlicesTheScrubReplaces:
    """`_redacted_spans` (#588): where in the input `_redact_values` replaced
    text, so a caller with rules of its own can replace those slices and its
    own in one pass."""

    @pytest.mark.parametrize("text, spans", [
        ("note: plain text", []),
        ("password: hunter22 ok", [(10, 18)]),
        # The quotes a rule writes around the marker were not in the input.
        ('"password": "abc def"', [(13, 20)]),
        ("Authorization: Basic dXNlcjpwYXNz", [(21, 33)]),
        # `]` before the `@` reads like the end of the marker, and is still replaced.
        ("postgres://bob:hunter2]@db", [(15, 23)]),
        # A marker the input already holds is not replaced.
        ("{'note': abcdefgh, password='[REDACTED]'}", []),
        # A nested value next to a marker is removed without a marker of its own.
        ("Authorization: \nBasic dXNlcjpwYXNzpassword=password=''", [(22, 54)]),
    ])
    def test_the_slices_of_a_text(self, text, spans):
        from anvil_schema import capture_policy as policy
        assert policy._redacted_spans(text) == spans

    @pytest.mark.parametrize("case", _FROZEN, ids=[case["id"] for case in _FROZEN])
    def test_the_text_between_the_slices_is_the_output_in_order(self, case):
        from anvil_schema import capture_policy as policy
        text, redacted = case["text"], case["redacted"]
        spans = policy._redacted_spans(text)
        assert all(start < end for start, end in spans)
        assert all(end < start for (_, end), (start, _) in zip(spans, spans[1:]))
        if not spans:
            assert redacted == text
            return
        kept = [text[end:start] for (_, end), (start, _) in zip([(0, 0), *spans], [*spans, (len(text), 0)])]
        assert redacted.startswith(kept[0]) and redacted.endswith(kept[-1])
        position = 0
        for piece in kept:
            position = redacted.index(piece, position) + len(piece)

    @pytest.mark.parametrize("unit", ["password=abcdefgh ", "Bearer abcdefghij ", "{'password': 'ab''cdefgh'}, ",
                                      "api_key: token='abcdefgh' ", "postgres://bob:hunter2]@db "])
    def test_the_slices_take_linear_time(self, unit):
        from anvil_schema import capture_policy as policy
        assert_linear_time(policy._redacted_spans, repeated("", unit))
