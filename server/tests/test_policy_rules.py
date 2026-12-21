"""The policy-rule parser and the published schema (schemas/policy/v1).

Every fixture in fixtures/policy/v1 is checked by both. `*.valid.json` passes both,
`*.invalid.json` fails both, and `*.ambiguous.json` is schema-valid but the parser
refuses it, because duplicate keys and ambiguous rule sets cannot be expressed in JSON
Schema.
"""

from __future__ import annotations

import json
import random
import re
import time
from pathlib import Path

import jsonschema
import pytest
import yaml

from anvil_server.policy_rules import (MAX_POLICY_BYTES, Policy, PolicyError, compile_glob,
                                       parse_policy)

from openapi_schema import published_validator

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "fixtures/policy/v1"
SCHEMA = json.loads((ROOT / "schemas/policy/v1/policy.schema.json").read_text())
VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
KINDS = ("valid", "invalid", "ambiguous")


def fixtures(kind: str) -> list[Path]:
    return sorted(FIXTURES.glob(f"*.{kind}.json"))


PUBLISHED = published_validator("ToolPolicy")


def schema_accepts(document: object) -> bool:
    """The policy schema and the API's ToolPolicy agree on every document they are shown."""
    accepted = VALIDATOR.is_valid(document)
    assert PUBLISHED.is_valid(document) == accepted, document
    return accepted


def test_the_published_schema_is_well_formed():
    jsonschema.Draft202012Validator.check_schema(SCHEMA)


def _inlined(node: object, definitions: dict, prefix: str) -> object:
    """The schema with every $ref inlined, as a comparable shape: no prose, `const` as a one-value enum,
    and a string enum typed as string."""
    if isinstance(node, list):
        return [_inlined(item, definitions, prefix) for item in node]
    if not isinstance(node, dict):
        return node
    if "$ref" in node:
        return _inlined(definitions[node["$ref"].removeprefix(prefix)], definitions, prefix)
    shape = {key: _inlined(value, definitions, prefix) for key, value in node.items()
             if key not in {"description", "title", "$schema", "$id", "$defs"}}
    if "const" in shape:
        shape["enum"] = [shape.pop("const")]
    if all(isinstance(value, str) for value in shape.get("enum", [None])):
        shape["type"] = "string"
    return shape


def test_the_api_tool_policy_is_the_policy_schema():
    components = yaml.safe_load((ROOT / "api/openapi.yaml").read_text())["components"]["schemas"]
    published = _inlined(components["ToolPolicy"], components, "#/components/schemas/")
    assert published == _inlined(SCHEMA, SCHEMA["$defs"], "#/$defs/")


def test_every_fixture_has_a_known_kind():
    assert {path.name for path in FIXTURES.iterdir()} == {
        path.name for kind in KINDS for path in fixtures(kind)}
    assert all(fixtures(kind) for kind in KINDS)


@pytest.mark.parametrize("path", fixtures("valid"), ids=lambda path: path.name)
def test_valid_fixtures_pass_both(path: Path):
    assert schema_accepts(json.loads(path.read_bytes()))
    assert isinstance(parse_policy(path.read_bytes()), Policy)


@pytest.mark.parametrize("path", fixtures("invalid"), ids=lambda path: path.name)
def test_invalid_fixtures_fail_both(path: Path):
    assert not schema_accepts(json.loads(path.read_bytes()))
    with pytest.raises(PolicyError):
        parse_policy(path.read_bytes())


@pytest.mark.parametrize("path", fixtures("ambiguous"), ids=lambda path: path.name)
def test_ambiguous_fixtures_are_refused_only_by_the_parser(path: Path):
    assert schema_accepts(json.loads(path.read_bytes()))
    with pytest.raises(PolicyError):
        parse_policy(path.read_bytes())


MESSAGES = {
    "bad-glob-escape": "rules[0].match.tool: invalid glob: a backslash must escape *, ? or another backslash",
    "trailing-glob-escape": "rules[0].match.tool: invalid glob: a backslash must escape *, ? or another backslash",
    "bad-pointer": "rules[0].match.arguments[0].pointer: not an RFC 6901 JSON Pointer "
                   "(empty, or /-separated with ~0 and ~1 escapes)",
    "bad-pointer-escape": "rules[0].match.arguments[0].pointer: not an RFC 6901 JSON Pointer "
                          "(empty, or /-separated with ~0 and ~1 escapes)",
    "bad-rule-id": "rules[0].id: a rule id is 1 to 64 of a-z, 0-9, '.', '_' and '-', "
                   "starting with a letter or digit",
    "empty-match": "rules[0].match: a match needs at least one of tool, mcp_server or arguments",
    "unknown-top-level-field": "mode: Extra inputs are not permitted",
    "unknown-rule-field": "rules[0].priority: Extra inputs are not permitted",
    "unknown-match-field": "rules[0].match.server: Extra inputs are not permitted",
    "unknown-effect": "rules[0].effect: Input should be 'allow', 'ask' or 'deny'",
    "missing-default": "default: Field required",
    "wrong-schema-version": "schema_version: Input should be '1'",
    "catch-all-rule": "rules[0]: rule 'a' matches every call; set default instead",
    "duplicate-argument": "rules[0].match.arguments[1]: repeats arguments[0]",
    "duplicate-key": "duplicate key 'default' in a JSON object",
    "duplicate-rule-id": "rules[1].id: duplicate rule id 'a' (first at rules[0])",
    "identical-match": "rules[1]: rule 'b' has the same match as rule 'a' (rules[0]), so it can never apply",
}


@pytest.mark.parametrize(("name", "message"), MESSAGES.items())
def test_errors_name_the_location_and_the_problem(name: str, message: str):
    [path] = [path for kind in ("invalid", "ambiguous") for path in fixtures(kind)
              if path.name.split(".")[0] == name]
    with pytest.raises(PolicyError) as error:
        parse_policy(path.read_bytes())
    assert str(error.value) == message


def policy(*rules: dict, default: str = "deny") -> str:
    return json.dumps({"schema_version": "1", "default": default, "rules": list(rules)})


def rule(rule_id: str, **match: object) -> dict:
    return {"id": rule_id, "effect": "deny", "match": match}


class TestAmbiguity:
    def test_star_runs_count_as_the_same_match(self):
        with pytest.raises(PolicyError, match=r"^rules\[1\]: rule 'b' has the same match as rule 'a'"):
            parse_policy(policy(rule("a", tool="get_*"), rule("b", tool="get_**")))

    def test_different_matches_are_fine_in_any_order(self):
        parsed = parse_policy(policy(rule("a", tool="Bash"), rule("b", tool="Bash", mcp_server="x"),
                                     rule("c", mcp_server="x"), rule("d", tool="Bash\\*")))
        assert [item.id for item in parsed.rules] == ["a", "b", "c", "d"]

    def test_an_mcp_wildcard_is_not_a_catch_all(self):
        parse_policy(policy(rule("a", tool="*", mcp_server="*")))

    def test_an_argument_condition_is_not_a_catch_all(self):
        parse_policy(policy(rule("a", tool="*", arguments=[{"pointer": "", "glob": "*"}])))

    def test_a_star_tool_alone_is_a_catch_all(self):
        with pytest.raises(PolicyError, match="matches every call"):
            parse_policy(policy(rule("a", tool="*")))

    def test_conditions_on_one_pointer_may_differ(self):
        parse_policy(policy(rule("a", arguments=[{"pointer": "/x", "glob": "a*"},
                                                  {"pointer": "/x", "glob": "*b"}])))

    def test_equivalent_argument_globs_repeat(self):
        with pytest.raises(PolicyError, match=r"^rules\[0\]\.match\.arguments\[1\]: repeats arguments\[0\]$"):
            parse_policy(policy(rule("a", arguments=[{"pointer": "/x", "glob": "a*"},
                                                      {"pointer": "/x", "glob": "a***"}])))

    def test_duplicate_keys_are_refused_at_any_depth(self):
        text = policy(rule("a", tool="Bash")).replace('"tool": "Bash"', '"tool": "Bash", "tool": "Read"')
        with pytest.raises(PolicyError, match="^duplicate key 'tool' in a JSON object$"):
            parse_policy(text)


class TestNull:
    """The schema has no null anywhere: an optional field is omitted, never null."""

    @pytest.mark.parametrize(("document", "message"), [
        ({"schema_version": "1", "default": "deny",
          "rules": [rule("a", tool=None, mcp_server="github")]},
         "rules[0].match.tool: must not be null; omit the field instead"),
        ({"schema_version": "1", "default": "deny",
          "rules": [rule("a", tool="Bash", mcp_server=None)]},
         "rules[0].match.mcp_server: must not be null; omit the field instead"),
        ({"schema_version": "1", "default": "deny",
          "rules": [rule("a", tool="Bash", arguments=None)]},
         "rules[0].match.arguments: must not be null; omit the field instead"),
        ({"schema_version": "1", "default": "deny",
          "rules": [rule("a", tool="Bash") | {"description": None}]},
         "rules[0].description: must not be null; omit the field instead"),
    ])
    def test_explicit_null_is_refused_like_the_schema(self, document: dict, message: str):
        assert not schema_accepts(document)
        with pytest.raises(PolicyError) as error:
            parse_policy(json.dumps(document))
        assert str(error.value) == message

    def test_absent_optional_fields_are_fine(self):
        document = {"schema_version": "1", "default": "deny", "rules": [rule("a", tool="Bash")]}
        assert schema_accepts(document)
        assert parse_policy(json.dumps(document)).rules[0].description is None


class TestInput:
    def test_bytes_and_text_parse_alike(self):
        source = (FIXTURES / "coding-agent.valid.json").read_text()
        assert parse_policy(source) == parse_policy(source.encode())

    @pytest.mark.parametrize("source", [
        "9" * 5000,
        policy().replace('"rules": []', '"rules": [], "description": ' + "9" * 5000),
    ], ids=["bare", "nested"])
    def test_an_integer_too_long_to_parse_is_refused(self, source: str):
        with pytest.raises(PolicyError, match="^invalid JSON: "):
            parse_policy(source)

    def test_non_utf8_is_refused(self):
        with pytest.raises(PolicyError, match="^policy is not UTF-8$"):
            parse_policy(b'{"schema_version": "1", "default": "\xff", "rules": []}')

    @pytest.mark.parametrize("constant", ["NaN", "Infinity", "-Infinity"])
    def test_non_finite_numbers_are_refused(self, constant: str):
        with pytest.raises(PolicyError, match=f"^{constant} is not valid JSON$"):
            parse_policy(policy().replace('"rules": []', f'"rules": [], "x": {constant}'))

    def test_malformed_json_is_refused(self):
        with pytest.raises(PolicyError, match="^invalid JSON: "):
            parse_policy('{"schema_version": "1",')

    def test_a_non_object_is_refused(self):
        with pytest.raises(PolicyError, match="^policy: "):
            parse_policy("[]")

    def test_the_size_limit(self):
        padded = policy().replace("{", "{" + " " * (MAX_POLICY_BYTES - len(policy())), 1)
        assert len(padded.encode()) == MAX_POLICY_BYTES
        parse_policy(padded)
        with pytest.raises(PolicyError, match=f"^policy exceeds {MAX_POLICY_BYTES} bytes$"):
            parse_policy(padded + " ")

    @pytest.mark.parametrize("source", [
        "[" * 100_000 + "]" * 100_000,
        '{"a":' * 100_000 + "0" + "}" * 100_000,
    ], ids=["arrays", "objects"])
    def test_deep_nesting_is_refused(self, source: str):
        with pytest.raises(PolicyError, match="^policy nests JSON too deeply$"):
            parse_policy(source)

    def test_many_keys_are_checked_in_linear_time(self):
        keys = ", ".join(f'"k{index}": 0' for index in range(60_000))
        source = policy().replace('"rules": []', '"rules": [], ' + keys)
        started = time.perf_counter()
        with pytest.raises(PolicyError, match="^k0: Extra inputs are not permitted$"):
            parse_policy(source)
        # Quadratic checking took tens of seconds here; linear takes well under one.
        assert time.perf_counter() - started < 10

    def test_a_duplicate_among_many_keys_is_found(self):
        keys = ", ".join(f'"k{index}": 0' for index in range(5_000))
        with pytest.raises(PolicyError, match="^duplicate key 'k4999' in a JSON object$"):
            parse_policy("{" + keys + ', "k4999": 1}')

    def test_a_lone_surrogate_in_text_is_refused(self):
        with pytest.raises(PolicyError, match="^policy is not UTF-8$"):
            parse_policy(policy()[:-1] + ', "description": "\ud800"}')

    def test_a_parsed_policy_round_trips(self):
        parsed = parse_policy((FIXTURES / "coding-agent.valid.json").read_bytes())
        assert parse_policy(parsed.model_dump_json(exclude_none=True)) == parsed


class TestGlobs:
    @pytest.mark.parametrize(("glob", "text", "matches"), [
        ("Bash", "Bash", True), ("Bash", "bash", False), ("Bash", "Bash ", False),
        ("get_*", "get_", True), ("get_*", "get_issue", True), ("get_*", "list_get_x", False),
        ("*", "", True), ("*", "a/b\nc", True),
        ("?", "a", True), ("?", "", False), ("?", "ab", False), ("?", "\n", True),
        ("a\\*", "a*", True), ("a\\*", "ab", False), ("a\\?", "a?", True), ("a\\?", "ab", False),
        ("a\\\\", "a\\", True), ("a.b", "a.b", True), ("a.b", "axb", False),
        ("(x)+", "(x)+", True), ("**a", "ba", True),
    ])
    def test_matching(self, glob: str, text: str, matches: bool):
        assert (compile_glob(glob).fullmatch(text) is not None) is matches

    def test_star_runs_compile_alike(self):
        assert compile_glob("a***b").pattern == compile_glob("a*b").pattern == "a.*b"
        assert compile_glob("a\\**").pattern == "a\\*.*"


def mutate(value: object, rng: random.Random) -> object:
    """One random structural change somewhere in a JSON value."""
    replacements = [None, True, 0, -1, 1.5, "", "*", "\\", "x" * 70, "/a~2", [], {}, ["deny"],
                    {"id": "z", "effect": "deny", "match": {"tool": "T"}}]
    if isinstance(value, dict) and value and rng.random() < 0.8:
        key = rng.choice(sorted(value))
        choice = rng.random()
        if choice < 0.2:
            return {k: v for k, v in value.items() if k != key}
        if choice < 0.3:
            return value | {rng.choice(["extra", "Tool", "priority"]): rng.choice(replacements)}
        return value | {key: mutate(value[key], rng)}
    if isinstance(value, list) and value and rng.random() < 0.8:
        index = rng.randrange(len(value))
        choice = rng.random()
        if choice < 0.2:
            return value[:index] + value[index + 1:]
        if choice < 0.35:
            return value + [value[index]]
        return value[:index] + [mutate(value[index], rng)] + value[index + 1:]
    return rng.choice(replacements)


AMBIGUITY = re.compile(r"duplicate rule id|matches every call|repeats arguments|can never apply")


def test_fuzzed_policies_fail_only_with_policy_errors_and_never_widen_the_schema():
    rng = random.Random(351)
    seeds = [json.loads(path.read_bytes()) for kind in KINDS for path in fixtures(kind)
             if path.name != "duplicate-key.ambiguous.json"]
    accepted = refused = 0
    for _ in range(3000):
        document = rng.choice(seeds)
        for _ in range(rng.randint(1, 3)):
            document = mutate(document, rng)
        try:
            parsed = parse_policy(json.dumps(document))
        except PolicyError as error:
            refused += 1
            # Where the schema and the parser disagree, the parser saw an ambiguity.
            assert not schema_accepts(document) or AMBIGUITY.search(str(error)), (document, error)
            continue
        accepted += 1
        assert schema_accepts(document), document
        assert parse_policy(parsed.model_dump_json(exclude_none=True)) == parsed
    assert accepted > 20 and refused > 1000


def test_fuzzed_bytes_fail_only_with_policy_errors():
    rng = random.Random(92)
    source = bytearray((FIXTURES / "coding-agent.valid.json").read_bytes())
    for _ in range(2000):
        damaged = bytearray(source)
        for _ in range(rng.randint(1, 4)):
            damaged[rng.randrange(len(damaged))] = rng.randrange(256)
        try:
            parse_policy(bytes(damaged))
        except PolicyError:
            pass
