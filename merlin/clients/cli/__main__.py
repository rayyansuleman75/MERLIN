"""Enables `python -m merlin.clients.cli`."""

from __future__ import annotations

from merlin.clients.cli.app import main

if __name__ == "__main__":
    raise SystemExit(main())