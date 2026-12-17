"""Which captured calls a replay can substitute, decided from capture evidence alone.

A replay of a Claude Code agent substitutes two things, in configuration: the
model endpoint and every MCP server, under its own name
(docs/claude-agent-sdk.md, "Substitution boundaries"). Built-in tools cannot
be substituted. These pure functions decide, for one call, whether the
adapter can prove the call falls inside that boundary. Anything they cannot
prove is not substitutable, so its payload stays ``replay_safe: false``.

``arguments_schema_digest`` is ``anvil_schema.canonical.tool_schema_digest``
of the ``input_schema`` Claude Code offered the model for the tool, which is
the MCP server's ``inputSchema`` passed through unchanged (pinned by the
conformance tests for Claude Code 2.1.350).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from anvil_schema.canonical import CanonicalizationError, tool_schema_digest

# Names the MCP fixture generator accepts: a server name Claude Code uses
# unchanged in ``mcp__<server>__<tool>``, and a plain tool name.
_SERVER = re.compile(r"[A-Za-z0-9_-]{1,64}")
_TOOL = re.compile(r"[A-Za-z0-9_.-]{1,128}")


def configured_servers(mcp_servers: object) -> frozenset[str]:
    """The MCP server names the agent's own options configure.

    Only these can be substituted by ``replay_sdk_options``. A path or JSON
    string (which the adapter does not read) configures none it can prove.
    """
    if not isinstance(mcp_servers, Mapping):
        return frozenset()
    return frozenset(name for name in mcp_servers if isinstance(name, str) and _SERVER.fullmatch(name))


def mcp_server(tool_name: object, servers: frozenset[str]) -> str | None:
    """The configured server whose tool ``tool_name`` is, if exactly one is.

    ``None`` for built-in tools, tools of servers the options do not
    configure (user or project scope, plugins) and names that more than one
    configured server could own.
    """
    if not isinstance(tool_name, str) or not tool_name.startswith("mcp__"):
        return None
    owners = [server for server in servers
              if tool_name.startswith(f"mcp__{server}__")
              and _TOOL.fullmatch(tool_name[len(server) + 7:])]
    return owners[0] if len(owners) == 1 else None


def offered_tools(body: Mapping[str, Any], servers: frozenset[str]) -> tuple[bool, dict[str, str | None]]:
    """Whether a Messages request offers the model only substitutable tools,
    and the schema digest of each configured MCP tool it offers.

    A replayed response may call any tool its request offered, so one
    built-in, server-side or unknown tool makes the model call unsafe. So does
    a request that asks the provider to call MCP servers itself
    (``mcp_servers``). A digest is ``None`` when the schema has no canonical
    form.
    """
    tools = body.get("tools", [])
    safe = isinstance(tools, list) and "mcp_servers" not in body
    digests: dict[str, str | None] = {}
    for tool in tools if isinstance(tools, list) else ():
        if not isinstance(tool, Mapping) or tool.get("type", "custom") != "custom":
            safe = False
            continue
        name, schema = tool.get("name"), tool.get("input_schema")
        if mcp_server(name, servers) is None or not isinstance(schema, dict):
            safe = False
            continue
        try:
            digests[name] = tool_schema_digest(schema)
        except (CanonicalizationError, RecursionError):
            digests[name] = None
            safe = False
    return safe, digests


def servable_result(result: object) -> bool:
    """Whether a recorded MCP result is a non-empty list of content blocks.

    The fixture server serves such a list as the ``CallToolResult`` content
    unchanged. Any other shape would be re-framed, so the agent could see
    something other than what it was recorded seeing.
    """
    return (isinstance(result, list) and bool(result)
            and all(isinstance(block, dict) and isinstance(block.get("type"), str) for block in result))
