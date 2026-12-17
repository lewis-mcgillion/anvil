"""Pure completeness and safe replay-eligibility checks.

The seal lives in ``anvil_schema.sealing``, so that a recorder sealing a run
without a server seals it with the same code. This module is the server's
name for it.
"""

from anvil_schema.sealing import IncompleteCapture, seal

__all__ = ["IncompleteCapture", "seal"]
