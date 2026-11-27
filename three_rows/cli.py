"""Command-line entry points."""

import argparse
import json
import math
import os
from pathlib import Path
import sqlite3
import sys
import tempfile

from . import demo
from .core import ReductionError, literal, reduce_snapshot


def key_scalar(raw):
    try:
        value = json.loads(raw)
    except ValueError:
        return raw
    if value is None or isinstance(value, str):
        return value
    if type(value) is int and -(2**63) <= value < 2**63:
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise argparse.ArgumentTypeError("Use a text, signed 64-bit integer, finite real, or null key")


def publish(path, content):
    # Linking a finished temporary file keeps concurrent invocations from
    # replacing one another's output, and hides partial output from readers.
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as staged:
        stage_path = Path(staged.name)
    try:
        stage_path.write_text(content, encoding="utf-8")
        try:
            os.link(stage_path, path)
        except FileExistsError as error:
            raise ReductionError(f"Output already exists: {path}. Choose a new file.") from error
    finally:
        stage_path.unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="three-rows", description="Shrink a SQL discrepancy to a runnable fixture.")
    commands = parser.add_subparsers(dest="command", required=True)
    sample = commands.add_parser("demo", help="Reduce the built-in double-counted order")
    shrink = commands.add_parser("shrink", help="Reduce two SELECTs over a SQLite database")
    shrink.add_argument("database", type=Path)
    shrink.add_argument("--before", type=Path, required=True, metavar="SQL_FILE")
    shrink.add_argument("--after", type=Path, required=True, metavar="SQL_FILE")
    shrink.add_argument("--key", required=True, help="Result column identifying the affected record")
    shrink.add_argument("--equals", required=True, type=key_scalar, help="Key value as text or a JSON scalar")
    shrink.add_argument("--column", required=True, help="Result column whose two values must survive")
    for subparser in (sample, shrink):
        subparser.add_argument("--out", type=Path, help="Write the SQL fixture to a new file (default: stdout)")
        subparser.add_argument("--seconds", type=float, default=10, help="Reduction search budget (default: 10)")
    args = parser.parse_args(argv)
    scratch = sqlite3.connect(":memory:")
    try:
        if args.out and os.path.lexists(args.out):
            raise ReductionError(f"Output already exists: {args.out}. Choose a new file.")
        if args.command == "demo":
            demo.populate(scratch)
            before, after = demo.BEFORE, demo.AFTER
            key, key_value, column = "order_id", 418, "total_cents"
        else:
            before, after = (p.read_text(encoding="utf-8-sig") for p in (args.before, args.after))
            source = sqlite3.connect(args.database.resolve().as_uri() + "?mode=ro", uri=True)
            try:
                source.backup(scratch)
            finally:
                source.close()
            key, key_value, column = args.key, args.equals, args.column
        result = reduce_snapshot(scratch, before, after, key, key_value, column, args.seconds)
        if args.out:
            publish(args.out, result.sql)
        else:
            sys.stdout.write(result.sql)
        print(f"{sum(result.initial.values()):,} rows → {sum(result.survivors.values()):,} rows", file=sys.stderr)
        print(f"{key} = {literal(key_value)} | {column}: {literal(result.before)} → {literal(result.after)}",
              file=sys.stderr)
        for name, count in result.initial.items():
            print(f"  {name}: {count:,} → {result.survivors[name]:,}", file=sys.stderr)
        status = "search budget reached" if result.timed_out else "search complete"
        print(f"{result.attempts} candidate subsets · {status} · replay verified", file=sys.stderr)
        if args.out:
            print(f"Fixture: {args.out}", file=sys.stderr)
        return 0
    except (OSError, ValueError, sqlite3.Error) as error:
        print(f"three-rows: {error}", file=sys.stderr)
        return 1
    finally:
        scratch.close()
