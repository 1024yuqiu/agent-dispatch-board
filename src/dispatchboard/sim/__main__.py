"""``python -m dispatchboard.sim`` is the same as ``dispatch simulate``."""

import sys

from ..cli import main

if __name__ == "__main__":
    sys.exit(main(["simulate", *sys.argv[1:]]))
