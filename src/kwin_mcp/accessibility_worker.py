"""Start the AT-SPI worker with one package-owned reference table."""

import argparse
import sys

from kwin_mcp.accessibility import _serve


def _main(argv: list[str]) -> None:
    parser = argparse.ArgumentParser(prog="python -m kwin_mcp.accessibility_worker")
    parser.add_argument("--serve", action="store_true", required=True)
    parser.add_argument("--generation", type=int, default=1)
    args = parser.parse_args(argv)
    _serve(args.generation)


if __name__ == "__main__":
    _main(sys.argv[1:])
