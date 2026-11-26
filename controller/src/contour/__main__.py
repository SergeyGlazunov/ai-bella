"""``python -m contour`` entry point (same as the ``contour`` console script)."""

from __future__ import annotations

from contour.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
