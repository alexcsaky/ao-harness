"""Command line: ao run | verify | reconstruct | cost | ui."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path


def cmd_verify(args: argparse.Namespace) -> int:
    from ao.store.eventstore import verify

    rep = verify(Path(args.run_dir))
    print(rep.summary())
    return 0 if rep.ok else 1


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ao", description="AO harness")
    sub = p.add_subparsers(dest="cmd", required=True)

    v = sub.add_parser("verify", help="check hash chain, JSONL mirror and blobs of a run")
    v.add_argument("run_dir")
    v.set_defaults(func=cmd_verify)
    return p


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
