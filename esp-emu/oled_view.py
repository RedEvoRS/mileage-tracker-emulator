#!/usr/bin/env python3
"""Watch board_sim's pixel-exact half-block oled.txt in a local terminal."""

import argparse
from pathlib import Path
import sys
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="directory containing the board state")
    parser.add_argument("--once", action="store_true", help="print the latest frame and exit")
    args = parser.parse_args()
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    previous = None
    try:
        while True:
            try:
                frame = (args.directory / "oled.txt").read_text(encoding="utf-8")
            except FileNotFoundError:
                frame = "Waiting for the OLED frame...\n"
            if frame != previous:
                if not args.once:
                    print("\x1b[2J\x1b[H", end="")
                print(frame, end="", flush=True)
                previous = frame
            if args.once:
                return 0
            time.sleep(0.1)
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
