"""Claude Agent SDK capture adapter for Anvil (Apache-2.0)."""

from importlib.metadata import PackageNotFoundError, version

SUPPORTED_SDK = "0.2.197"
SUPPORTED_CLI = "2.1.350"
ADAPTER_VERSION = "0.1.0"


class Ineligible(ValueError):
    """The run cannot be captured safely by this adapter."""


def check_version() -> None:
    """Reject any claude-agent-sdk or bundled Claude Code that was not verified."""
    try:
        installed = version("claude-agent-sdk")
    except PackageNotFoundError as exc:
        raise Ineligible(f"claude-agent-sdk {SUPPORTED_SDK} is required") from exc
    if installed != SUPPORTED_SDK:
        raise Ineligible(f"unsupported claude-agent-sdk version: {installed}; expected {SUPPORTED_SDK}")
    from claude_agent_sdk._cli_version import __cli_version__

    if __cli_version__ != SUPPORTED_CLI:
        raise Ineligible(f"unsupported bundled Claude Code {__cli_version__}; expected {SUPPORTED_CLI}")


# Reject unverified versions before importing any version-specific SDK APIs.
check_version()
