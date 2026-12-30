"""Allow invoking the CLI via `python -m sfart`."""

from __future__ import annotations

import sys

from sfart.cli import main

if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
