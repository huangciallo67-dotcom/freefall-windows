"""Support python -m freefall with the same entry point as the console script."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
