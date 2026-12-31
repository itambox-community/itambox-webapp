#!/usr/bin/env python3
"""Write the deterministic qualification canary environment and media fixture."""

from __future__ import annotations

import argparse
import shlex
from pathlib import Path

from canary_spec import ATTACHMENT_PATH, MEDIA_CONTENT, qualification_environment


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--format", choices=("shell", "dotenv"), default="shell")
    parser.add_argument("--media-root", type=Path)
    args = parser.parse_args()
    environment = qualification_environment()
    if args.format == "shell":
        lines = [f"export {name}={shlex.quote(value)}" for name, value in sorted(environment.items())]
    else:
        lines = [f"{name}={value}" for name, value in sorted(environment.items())]
    args.output.write_text("\n".join(lines) + "\n", encoding="utf-8")
    if args.media_root is not None:
        media_file = args.media_root / ATTACHMENT_PATH
        media_file.parent.mkdir(parents=True, exist_ok=True)
        media_file.write_bytes(MEDIA_CONTENT)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
