"""Command line for pgwitness."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import psycopg2

from . import __version__, servers
from .builtin import BuiltIn
from .engine import hunt, install, investigate, run_steps
from .live import hunt_live
from .report import save, summary
from .textsearch import TextSearch
from .vectorscale import VectorScale

TARGETS = {target.name: target for target in (BuiltIn(), TextSearch(), VectorScale())}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="pgwitness", description="Finds Postgres indexes that give wrong answers."
    )
    parser.add_argument("--version", action="version", version=f"pgwitness {__version__}")
    commands = parser.add_subparsers(dest="command", required=True)

    hunting = commands.add_parser("hunt", help="run random changes and check the index each time")
    hunting.add_argument("target", choices=sorted(TARGETS))
    hunting.add_argument("--version", help="version to check (default: the newest one known)")
    hunting.add_argument("--seconds", type=float, default=45, help="how long to look")
    hunting.add_argument("--seed", type=int, default=1, help="another seed gives other changes")
    hunting.add_argument("--workers", type=int, default=2, help="runs at the same time")
    hunting.add_argument(
        "--out", type=Path, default=Path("findings"), help="where to save what it finds"
    )

    live = commands.add_parser("live", help="rebuild a normal index while many users write")
    live.add_argument("--image", default="postgres:18-alpine")
    live.add_argument("--seconds", type=float, default=40)

    replay = commands.add_parser("replay", help="run a saved finding again")
    replay.add_argument("file", type=Path)

    commands.add_parser("clean", help="remove leftover pgwitness containers")

    args = parser.parse_args(argv)
    try:
        return {"hunt": _hunt, "live": _live, "replay": _replay, "clean": _clean}[args.command](
            args
        )
    except (servers.ServerError, psycopg2.OperationalError) as error:
        print(f"Could not run: {error}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("Stopped.", file=sys.stderr)
        return 130


def _hunt(args) -> int:
    target = TARGETS[args.target]
    version = args.version or target.latest
    with servers.running(target.image(version)) as server:
        print(f"Checking {target.title} {version} for {args.seconds:.0f}s...", file=sys.stderr)
        tally, found = hunt(server, target, version, args.seconds, args.seed, args.workers)
        print(
            f"{target.title} {version}: {tally.checks} checks in {tally.rounds} rounds "
            f"({tally.empty} had no matching rows, {tally.index_unused} skipped because "
            "Postgres did not use the index)"
        )
        first_of_each_kind = {
            failure.kind: (seed, failure, steps) for seed, failure, steps in reversed(found)
        }
        for seed, failure, steps in first_of_each_kind.values():
            finding = investigate(server, target, version, seed, failure, steps)
            print(summary(finding))
            print(f"  saved in {save(target, finding, args.out)}")
    if tally.checks == 0:
        print("Nothing was really checked, so this is not a pass.")
        return 2
    if not found:
        print("No wrong answers.")
    return 1 if found else 0


def _live(args) -> int:
    with servers.running(args.image) as server:
        print(f"Checking {args.image} for {args.seconds:.0f}s...", file=sys.stderr)
        result = hunt_live(server, args.seconds)
    print(
        f"{args.image}: {result.checks} checks, {result.rebuilds} rebuilds, "
        f"{result.updates} updates ({result.index_unused} checks skipped, index not used)"
    )
    for error in sorted(result.errors):
        print(f"  error seen: {error}")
    if result.first:
        print(f"WRONG ANSWER after {result.first_after:.1f}s: {result.first.kind}")
        print(f"  {result.first.detail}")
        lasting = "yes" if result.still_wrong_at_rest else "no"
        print(f"  still wrong once everyone stopped: {lasting}")
        print(f"  Postgres's own checker: {result.postgres_checker}")
        return 1
    if result.checks == 0:
        print("Nothing was really checked, so this is not a pass.")
        return 2
    print("No wrong answers.")
    return 1 if result.errors else 0


def _replay(args) -> int:
    try:
        saved = json.loads(args.file.read_text(encoding="utf-8"))
        target = TARGETS[saved["target"]]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise servers.ServerError(f"{args.file} is not a saved finding ({error})") from error
    with servers.running(target.image(saved["version"])) as server:
        conn = server.connect()
        install(conn, target)
        failure = run_steps(conn, target, saved["steps"], "replay")
        conn.close()
    if failure:
        print(f"WRONG ANSWER again: {failure.kind}\n  {failure.detail}")
        return 1
    print("This finding did not happen again.")
    return 0


def _clean(args) -> int:
    names = servers.clean()
    print(f"Removed {len(names)} containers." if names else "Nothing to remove.")
    return 0
