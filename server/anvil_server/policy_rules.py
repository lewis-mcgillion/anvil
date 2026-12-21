"""Strict parser for tool policies: ordered allow, ask and deny rules (schemas/policy/v1).

A policy is checked completely before anything evaluates it. Beyond the published
schema, the parser rejects duplicate JSON keys and rule sets whose meaning depends on
something other than the written order: repeated rule ids, a rule that can never apply
because an earlier rule has the same match, repeated argument conditions, and rules
that match every call (that is what `default` is for). docs/policy-rules.md describes
the language.
"""

from __future__ import annotations

import json
import re
from functools import cached_property
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

MAX_POLICY_BYTES = 1024 * 1024

Effect = Literal["allow", "ask", "deny"]
Glob = Annotated[str, Field(min_length=1, max_length=1024, pattern=r"^([^\\]|\\[*?\\])*$")]
Pointer = Annotated[str, Field(max_length=1024, pattern=r"^(/([^~/]|(~[01]))*)*$")]
RuleId = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]


_GLOB_MESSAGE = "invalid glob: a backslash must escape *, ? or another backslash"
_PATTERN_MESSAGES = {
    "tool": _GLOB_MESSAGE, "mcp_server": _GLOB_MESSAGE, "glob": _GLOB_MESSAGE,
    "pointer": "not an RFC 6901 JSON Pointer (empty, or /-separated with ~0 and ~1 escapes)",
    "id": "a rule id is 1 to 64 of a-z, 0-9, '.', '_' and '-', starting with a letter or digit",
}


class PolicyError(ValueError):
    """The policy is malformed or ambiguous; the message names the offending location."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


def _not_null(value: object) -> object:
    # Optional fields default to None, but the schema allows no null: omit the field instead.
    # Defaults are not validated, so this sees only a null written in the document.
    if value is None:
        raise ValueError("must not be null; omit the field instead")
    return value


class ArgumentMatch(_Strict):
    pointer: Pointer
    glob: Glob

    @cached_property
    def pattern(self) -> re.Pattern[str]:
        return compile_glob(self.glob)


class Match(_Strict):
    tool: Glob | None = None
    mcp_server: Glob | None = None
    arguments: tuple[ArgumentMatch, ...] | None = Field(default=None, min_length=1, max_length=32)

    _no_null = field_validator("tool", "mcp_server", "arguments")(_not_null)

    # Compiled once per parsed policy, so evaluation never recompiles a glob per call.
    @cached_property
    def tool_pattern(self) -> re.Pattern[str] | None:
        return None if self.tool is None else compile_glob(self.tool)

    @cached_property
    def mcp_server_pattern(self) -> re.Pattern[str] | None:
        return None if self.mcp_server is None else compile_glob(self.mcp_server)

    @model_validator(mode="after")
    def _constrains_something(self) -> Match:
        if self.tool is None and self.mcp_server is None and self.arguments is None:
            raise ValueError("a match needs at least one of tool, mcp_server or arguments")
        return self


class Rule(_Strict):
    id: RuleId
    effect: Effect
    description: Annotated[str, Field(max_length=1024)] | None = None
    match: Match

    _no_null = field_validator("description")(_not_null)


class Policy(_Strict):
    schema_version: Literal["1"]
    default: Effect
    rules: tuple[Rule, ...] = Field(max_length=1000)


def compile_glob(glob: str) -> re.Pattern[str]:
    """Compile a policy glob; use ``fullmatch``. Runs of ``*`` compile to one ``.*``."""
    parts: list[str] = []
    escaped = False
    for char in glob:
        if escaped:
            parts.append(re.escape(char))
            escaped = False
        elif char == "\\":
            escaped = True
        elif char == "*":
            if parts[-1:] != [".*"]:
                parts.append(".*")
        elif char == "?":
            parts.append(".")
        else:
            parts.append(re.escape(char))
    return re.compile("".join(parts), re.DOTALL)


def _location(loc: tuple) -> str:
    path = ""
    for part in loc:
        path += f"[{part}]" if isinstance(part, int) else f".{part}" if path else str(part)
    return path or "policy"


def _unique_keys(pairs: list[tuple[str, object]]) -> dict:
    result: dict = {}
    for key, value in pairs:
        if key in result:
            raise PolicyError(f"duplicate key {key!r} in a JSON object")
        result[key] = value
    return result


def _non_finite(constant: str) -> None:
    raise PolicyError(f"{constant} is not valid JSON")


def _match_key(match: Match) -> tuple:
    def canonical(glob: str | None) -> str | None:
        return None if glob is None else compile_glob(glob).pattern

    arguments = frozenset((argument.pointer, canonical(argument.glob)) for argument in match.arguments or ())
    return canonical(match.tool), canonical(match.mcp_server), arguments


def _check_unambiguous(policy: Policy) -> None:
    ids: dict[str, int] = {}
    matches: dict[tuple, int] = {}
    for index, rule in enumerate(policy.rules):
        where = f"rules[{index}]"
        if rule.id in ids:
            raise PolicyError(f"{where}.id: duplicate rule id {rule.id!r} (first at rules[{ids[rule.id]}])")
        ids[rule.id] = index
        match = rule.match
        if match.mcp_server is None and match.arguments is None and set(match.tool) == {"*"}:
            raise PolicyError(f"{where}: rule {rule.id!r} matches every call; set default instead")
        seen: dict[tuple, int] = {}
        for position, argument in enumerate(match.arguments or ()):
            condition = (argument.pointer, compile_glob(argument.glob).pattern)
            if condition in seen:
                raise PolicyError(f"{where}.match.arguments[{position}]: repeats arguments[{seen[condition]}]")
            seen[condition] = position
        key = _match_key(match)
        if key in matches:
            earlier = policy.rules[matches[key]]
            raise PolicyError(f"{where}: rule {rule.id!r} has the same match as rule {earlier.id!r} "
                              f"(rules[{matches[key]}]), so it can never apply")
        matches[key] = index


def parse_policy(source: str | bytes) -> Policy:
    """Parse and check a JSON policy document, or raise :class:`PolicyError`."""
    try:
        if isinstance(source, str):
            source = source.encode()
        if len(source) > MAX_POLICY_BYTES:
            raise PolicyError(f"policy exceeds {MAX_POLICY_BYTES} bytes")
        text = source.decode()
        json.loads(text, object_pairs_hook=_unique_keys, parse_constant=_non_finite)
    except UnicodeError as exc:
        # Undecodable bytes, or a str holding a lone surrogate that no UTF-8 can carry.
        raise PolicyError("policy is not UTF-8") from exc
    except json.JSONDecodeError as exc:
        raise PolicyError(f"invalid JSON: {exc}") from exc
    except RecursionError as exc:
        raise PolicyError("policy nests JSON too deeply") from exc
    except PolicyError:
        raise
    except ValueError as exc:
        # json.loads refuses integer literals past Python's digit limit with a plain ValueError.
        raise PolicyError(f"invalid JSON: {exc}") from exc
    try:
        policy = Policy.model_validate_json(text)
    except ValidationError as exc:
        error = exc.errors()[0]
        message = error["msg"].removeprefix("Value error, ")
        if error["type"] == "string_pattern_mismatch":
            message = _PATTERN_MESSAGES[str(error["loc"][-1])]
        raise PolicyError(f"{_location(error['loc'])}: {message}") from exc
    _check_unambiguous(policy)
    return policy
