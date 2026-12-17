"""Claude Code command hook entry point for the Anvil session recorder.

Claude Code runs this for every hook event the plugin registers. It never
prints and always exits 0, so Claude Code behaves the same whether or not
recording works. ``--upload BUFFER`` runs the detached uploader instead.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "src"))

if __name__ == "__main__":
    try:
        from anvil_claude_code.hooks import main
    except BaseException:  # A broken install must not change Claude Code's behavior.
        sys.exit(0)
    sys.exit(main(sys.argv))
