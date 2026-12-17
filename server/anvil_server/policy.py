"""Mandatory server-side capture policy (ANVIL-067).

The policy itself lives in ``anvil_schema.capture_policy``, so that a recorder
sealing a run without a server applies exactly the same rules. This module is
the server's name for it; every write path still applies it.
"""

from anvil_schema.capture_policy import (CREDENTIAL_PAIRS, CREDENTIAL_SUFFIXES, CREDENTIAL_VALUES,
                                         CREDENTIAL_WORDS, MARKER, MAX_DEPTH, PolicyError, enforce,
                                         is_credential_key)

__all__ = ["CREDENTIAL_PAIRS", "CREDENTIAL_SUFFIXES", "CREDENTIAL_VALUES", "CREDENTIAL_WORDS",
           "MARKER", "MAX_DEPTH", "PolicyError", "enforce", "is_credential_key"]
