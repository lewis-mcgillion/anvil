"""Scope-limited bearer credentials for Anvil project operations."""

import base64
import hashlib
import secrets

SCOPES = frozenset({"capture:write", "runs:read", "replay:write", "suites:write", "suites:read", "admin", "metrics:read"})
# A capture key cannot read, replay or administer, so the only scope it may be
# combined with is one that does none of those. New scopes are refused by default.
CAPTURE_COMPANIONS = frozenset({"metrics:read"})


def issue_key() -> str:
    return "anv_" + base64.urlsafe_b64encode(secrets.token_bytes(32)).decode().rstrip("=")


def key_hash(secret: str) -> bytes:
    return hashlib.sha256(secret.encode()).digest()


def bearer_token(header: str | None) -> str:
    parts = header.split() if header else []
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].startswith("anv_"):
        raise ValueError("Invalid authorization scheme")
    return parts[1]


def validate_scopes(scopes: list[str]) -> frozenset[str]:
    if type(scopes) is not list or any(type(scope) is not str for scope in scopes):
        raise ValueError("Invalid scope list")
    unique = frozenset(scopes)
    if not unique or len(unique) != len(scopes) or not unique <= SCOPES:
        raise ValueError("Invalid or duplicate scope")
    if "capture:write" in unique and unique - {"capture:write"} - CAPTURE_COMPANIONS:
        raise ValueError("Capture keys may only add metrics:read")
    return unique


def allows(scopes: list[str], required: str) -> bool:
    try:
        return required in validate_scopes(scopes)
    except ValueError:
        return False
