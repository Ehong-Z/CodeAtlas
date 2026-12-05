"""Deprecated compatibility entrypoint; use app.cli.codeatlas."""

import sys

from app.cli import codeatlas


if __name__ == "__main__":
    raise SystemExit(codeatlas.main())

sys.modules[__name__] = codeatlas
