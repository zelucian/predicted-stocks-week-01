"""Sandbox entrypoint for predicted-stocks-week-01.

Runs offline with no secrets. Copies the bind-by-receipt PREDICTED.json
(found beside this script, or at /bot/PREDICTED.json in the sandbox)
into the output directory for the grader. The live bot is bot.py and
runs on the entrant's own infrastructure, never in the sandbox.
MAKEFUN_OUTPUT_DIR overrides the default /output destination.
"""

import os
import shutil
import sys
from pathlib import Path


def find_receipt() -> Path | None:
    beside = Path(__file__).resolve().parent / "PREDICTED.json"
    if beside.is_file():
        return beside
    sandbox = Path("/bot/PREDICTED.json")
    return sandbox if sandbox.is_file() else None


def main() -> int:
    src = find_receipt()
    if src is None:
        print("error: PREDICTED.json not found beside main.py or in /bot",
              file=sys.stderr)
        return 1
    override = os.environ.get("MAKEFUN_OUTPUT_DIR", "").strip()
    dest_dir = Path(override) if override else Path("/output")
    dest_dir.mkdir(parents=True, exist_ok=True)
    dest = dest_dir / "PREDICTED.json"
    shutil.copyfile(src, dest)  # verbatim bytes, idempotent reruns
    print(f"copied {src} -> {dest} ({dest.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
