"""Command-line interface entry point for the `mem` executable."""

import argparse
from collections.abc import Sequence

from mcpmemory import __version__


def build_parser() -> argparse.ArgumentParser:
    """Create the top-level CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="mem",
        description="MCPMemory — memória colaborativa para agentes de IA.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"mem {__version__}",
    )
    parser.add_subparsers(dest="command", metavar="<command>")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `mem` CLI and return a POSIX exit code."""
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 2
