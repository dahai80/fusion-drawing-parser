import argparse
import logging
import sys

from fusion_drawing_parser import __version__

logger = logging.getLogger(__name__)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="fusion-drawing-parser",
        description="Drawing/scanned-document parsing service",
    )
    parser.add_argument("--version", action="version", version=__version__)
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve", help="run the API server (default)")

    args = parser.parse_args(argv)
    if args.command in (None, "serve"):
        from fusion_drawing_parser.api.app import main as serve_main

        serve_main()
        return 0
    logger.error("unknown command: %s", args.command)
    return 2


if __name__ == "__main__":
    sys.exit(main())
