"""Task 3: add a ``--json`` flag (see tasks.json)."""

import argparse
import sys
from pathlib import Path


def counts(text: str) -> tuple[int, int, int]:
    return len(text.splitlines()), len(text.split()), len(text)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="wc")
    parser.add_argument("path")
    args = parser.parse_args(argv)
    lines, words, chars = counts(Path(args.path).read_text(encoding="utf-8"))
    sys.stdout.write(f"{lines} {words} {chars}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
