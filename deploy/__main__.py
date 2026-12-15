"""``python -m deploy <command>``. Every entry point in this repository is a module."""

from __future__ import annotations

from deploy.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
