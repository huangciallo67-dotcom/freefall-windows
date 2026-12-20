"""Single Windows executable for the capsule and CLI."""
import argparse
import multiprocessing
import os
import sys


def _restore_pipes():
    # Windowed bootloaders may leave stdio unset, even for redirected MCP pipes.
    for fd, name in enumerate(("stdin", "stdout", "stderr")):
        if getattr(sys, name) is None:
            mode = "r" if fd == 0 else "w"
            try:
                stream = open(fd, mode, encoding="utf-8", closefd=False, buffering=1)
            except (OSError, ValueError):
                stream = open(os.devnull, mode, encoding="utf-8")
            setattr(sys, name, stream)


def main(argv=None):
    multiprocessing.freeze_support()
    _restore_pipes()
    from freefall._win32 import ensure_dpi_aware

    ensure_dpi_aware()
    args = sys.argv[1:] if argv is None else argv
    if args and args[0] not in ("--guide", "--cwd") and not args[0].startswith("--cwd="):
        from freefall import cli

        return cli.main(args)

    parser = argparse.ArgumentParser()
    parser.add_argument("--cwd")
    parser.add_argument("--guide", action="store_true")
    options = parser.parse_args(args)
    from freefall import win_app

    return win_app.main(workspace=options.cwd, guide=options.guide)


if __name__ == "__main__":
    sys.exit(main())
