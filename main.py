"""Sandbox entrypoint: hand the bind receipt to the grader.

The live bot is bot.py and runs on the entrant's own machine; this
program only copies PREDICTED.json from the repository root (/bot in
the sandbox) to /output/PREDICTED.json, byte for byte.
"""

import os
import sys
from pathlib import Path


def main():
    here = Path(__file__).resolve().parent
    src_dir = Path(os.environ.get("MAKEFUN_BOT_DIR", "/bot"))
    if not (src_dir / "PREDICTED.json").exists():
        src_dir = here
    out_dir = Path(os.environ.get("MAKEFUN_OUTPUT_DIR", "/output"))
    try:
        payload = (src_dir / "PREDICTED.json").read_bytes()
        out_dir.mkdir(parents=True, exist_ok=True)
        (out_dir / "PREDICTED.json").write_bytes(payload)
    except OSError as exc:
        print(f"could not copy PREDICTED.json: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
