"""Run inside the new terminal so cmux supplies its own CLI wrappers and hooks."""

import json
import os
import sys
from pathlib import Path

if __name__ == "__main__":
    payload = Path(sys.argv[1])
    root, args = json.loads(payload.read_text())
    payload.unlink()
    if os.getcwd() != root:
        sys.exit("The terminal is outside the requested project.")
    # agy needs cmux's launch metadata even when the real CLI comes first on PATH.
    if args[0] == "agy" and (bundled := os.getenv("CMUX_BUNDLED_CLI_PATH")):
        wrapper = Path(bundled).with_name("agy")
        if wrapper.is_absolute() and os.access(wrapper, os.X_OK):
            args[0] = str(wrapper)
    os.execvp(args[0], args)
