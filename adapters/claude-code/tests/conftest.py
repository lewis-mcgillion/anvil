"""Make the plugin's own source, the repository's server and the SDK importable."""

import sys
from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[1]
for path in (PACKAGE / "plugin" / "src", REPO / "server", REPO / "sdk" / "python", Path(__file__).parent):
    if str(path) not in sys.path:
        sys.path.insert(0, str(path))
