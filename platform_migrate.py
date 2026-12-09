#!/usr/bin/env python3
"""Export, import or restore a versioned QQBot data directory."""

import argparse
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent / "scripts"))

from qq_platform_data import restore, snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["export", "import", "restore"])
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--replace", action="store_true", help="replace existing data on restore")
    args = parser.parse_args()
    try:
        if args.action == "export":
            copied = snapshot(args.source, args.destination)
        elif args.action == "restore":
            copied = restore(args.source, args.destination, replace=args.replace)
        else:
            with tempfile.TemporaryDirectory() as directory:
                path = Path(directory) / "snapshot"
                snapshot(args.source, path)
                copied = restore(path, args.destination, replace=False)
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")
    print(f"{args.action}: {len(copied)} data paths")


if __name__ == "__main__":
    main()
