"""Reduce a SQLite snapshot while preserving one observed result from each query."""

from __future__ import annotations

import math
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import dataclass


class ReductionError(ValueError):
    """The inputs cannot produce a reproducible fixture."""


def identifier(name):
    return '"' + name.replace('"', '""') + '"'


def literal(value):
    if value is None:
        return "NULL"
    if isinstance(value, bytes):
        return "X'" + value.hex() + "'"
    if isinstance(value, str):
        if "\0" in value:
            return "CAST(X'" + value.encode("utf-8").hex() + "' AS TEXT)"
        return "'" + value.replace("'", "''") + "'"
    if isinstance(value, float) and math.isinf(value):
        return "-9e999" if value < 0 else "9e999"
    return repr(value)


@dataclass(frozen=True)
class Table:
    name: str
    columns: tuple[str, ...]
    identity: tuple[str, ...]
    parents: frozenset[str]


@dataclass
class Result:
    initial: dict[str, int]
    survivors: dict[str, int]
    before: object
    after: object
    attempts: int
    timed_out: bool
    sql: str


def schema(db):
    if sqlite3.sqlite_version_info < (3, 37):
        raise ReductionError("SQLite 3.37 or newer is required")
    objects = db.execute(
        "SELECT type, name, sql FROM sqlite_schema WHERE sql IS NOT NULL "
        "AND lower(substr(name, 1, 7)) <> 'sqlite_' ORDER BY rowid"
    ).fetchall()
    if any(kind == "trigger" for kind, _, _ in objects):
        raise ReductionError("Export an input snapshot without triggers")
    tables = {}
    entries = db.execute(
        "SELECT name, type, wr FROM pragma_table_list WHERE schema = 'main' "
        "AND lower(substr(name, 1, 7)) <> 'sqlite_' ORDER BY name"
    )
    for name, kind, without_rowid in entries:
        if kind == "view":
            continue
        if kind != "table":
            raise ReductionError(f"Unsupported {kind} table {name!r}")
        info = db.execute(
            "SELECT name, pk, hidden FROM pragma_table_xinfo(?) ORDER BY cid", (name,)
        ).fetchall()
        columns = tuple(col for col, _, hidden in info if not hidden)
        if without_rowid:
            identity = tuple(col for col, pk, _ in sorted(info, key=lambda row: row[1]) if pk)
        else:
            names = {col.lower() for col, _, _ in info}
            rowid = next((n for n in ("rowid", "_rowid_", "oid") if n not in names), None)
            if rowid is None:
                raise ReductionError(f"All SQLite rowid aliases are shadowed in {name!r}")
            identity = (rowid,)
            primary_key = [col for col, pk, _ in info if pk]
            # An INTEGER PRIMARY KEY aliases rowid unless SQLite creates a
            # separate primary-key index (including the historical DESC case).
            aliases_rowid = len(primary_key) == 1 and not db.execute(
                "SELECT 1 FROM pragma_index_list(?) WHERE origin = 'pk'", (name,)
            ).fetchone()
            if not aliases_rowid:
                columns = (rowid, *columns)
        parents = frozenset(row[2].lower() for row in db.execute(
            "SELECT * FROM pragma_foreign_key_list(?)", (name,)
        ))
        tables[name] = Table(name, columns, identity, parents)
    # Referencing tables go first so discarded children free up their parents.
    ordered = []
    remaining = dict(tables)
    while remaining:
        referenced = {p for t in remaining.values() for p in t.parents if p != t.name.lower()}
        leaves = [t for t in remaining.values() if t.name.lower() not in referenced]
        for table in leaves or [next(iter(remaining.values()))]:
            ordered.append(table)
            del remaining[table.name]
    return ordered, objects


@contextmanager
def reads_only(db):
    # SQLite exposes function flags for scalar functions. Aggregate/window functions
    # often lack SQLITE_DETERMINISTIC even when their result is repeatable.
    functions = {
        name.lower() for name, in db.execute(
            "SELECT name FROM pragma_function_list WHERE builtin AND (flags & 2048) <> 0"
        )
    }
    functions.update({"avg", "count", "max", "min", "sum", "total", "group_concat",
                      "string_agg", "json_group_array", "json_group_object",
                      "row_number", "rank", "dense_rank", "lag", "lead"})
    functions.difference_update({"date", "time", "datetime", "strftime", "julianday",
                                 "unixepoch", "timediff", "load_extension"})
    relations = {name.lower() for name, in db.execute(
        "SELECT name FROM sqlite_schema WHERE type IN ('table', 'view') "
        "AND lower(substr(name, 1, 7)) <> 'sqlite_'"
    )}

    def authorize(action, first, second, database, source):
        if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_READ and (first or "").lower() in relations:
            return sqlite3.SQLITE_OK
        if action == sqlite3.SQLITE_FUNCTION and (second or "").lower() in functions:
            return sqlite3.SQLITE_OK
        return sqlite3.SQLITE_DENY

    db.set_authorizer(authorize)
    try:
        yield
    finally:
        # Python 3.10 requires a callable even when restoring full access.
        db.set_authorizer(lambda *args: sqlite3.SQLITE_OK)


def trim_query(sql):
    # Wrapping a SELECT in a subquery requires removing its terminating semicolon.
    # SQLite itself determines whether a semicolon is inside a string or comment.
    for i, char in enumerate(sql):
        if char == ";" and sqlite3.complete_statement(sql[:i + 1]):
            return sql[:i]
    return sql


def observed_query(db, sql, key, key_value, column):
    try:
        with reads_only(db):
            # execute rejects multiple statements, including after a valid SELECT.
            cursor = db.execute(sql)
            if cursor.description is None:
                raise ReductionError("Both queries must return result columns")
            names = [item[0] for item in cursor.description]
            cursor.close()
    except (sqlite3.Error, sqlite3.Warning) as error:
        raise ReductionError(f"Cannot run read-only, repeatable SELECT: {error}") from error
    for name in (key, column):
        if names.count(name) != 1:
            raise ReductionError(f"Expected one result column named {name!r}; found {names!r}")
    storage_type = {str: "text", int: "integer", float: "real", type(None): "null"}[type(key_value)]
    key_name = "q." + identifier(key)
    return (
        f"SELECT q.{identifier(column)} AS observed\nFROM (\n{trim_query(sql).strip()}\n) AS q\n"
        f"WHERE typeof({key_name}) = '{storage_type}'\n"
        f"  AND {key_name} COLLATE BINARY IS {literal(key_value)}"
    )


def observations(db, queries):
    with reads_only(db):
        return tuple(db.execute(query).fetchmany(2) for query in queries)


@contextmanager
def bounded_sql(db, seconds):
    deadline = time.monotonic() + seconds
    db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
    try:
        yield
    finally:
        db.set_progress_handler(None, 0)


def signature(values):
    # Distinguish INTEGER 1 from REAL 1.0 as well as a NULL from a missing row.
    return tuple(tuple((type(value), value) for value, in rows) for rows in values)


def fixture_sql(db, tables, objects, queries, expected):
    chunks = ["-- Three Rows | replay in an empty SQLite database",
              "PRAGMA foreign_keys = ON;", "BEGIN;", "PRAGMA defer_foreign_keys = ON;"]
    chunks.extend(sql + ";" for kind, _, sql in objects if kind == "table")
    chunks.extend(sql + ";" for kind, _, sql in objects if kind == "index")
    counts = {}
    for table in reversed(tables):
        name = identifier(table.name)
        columns = ", ".join(map(identifier, table.columns))
        order = ", ".join(map(identifier, table.identity))
        count = 0
        for row in db.execute(f"SELECT {columns} FROM {name} ORDER BY {order}"):
            values = ", ".join(map(literal, row))
            chunks.append(f"INSERT INTO {name} ({columns}) VALUES ({values});")
            count += 1
        counts[table.name] = count
    chunks.extend(sql + ";" for kind, _, sql in objects if kind == "view")
    chunks.append("COMMIT;")
    setup = "\n".join(chunks) + "\n"
    report = []
    for label, query, value in zip(("before", "after"), queries, expected):
        report.append(f"SELECT '{label}' AS revision, result.observed, {literal(value)} AS expected\n"
                      f"FROM (\n{query}\n) AS result;")
    return setup, report, counts


def shrink_table(db, table, accepts, deadline):
    if time.monotonic() >= deadline:
        return 0, 0, True
    name = identifier(table.name)
    keys = ", ".join(map(identifier, table.identity))
    remaining = db.execute(f"SELECT {keys} FROM {name} ORDER BY {keys}").fetchall()
    delete = f"DELETE FROM {name} WHERE " + " AND ".join(
        identifier(col) + " = ?" for col in table.identity
    )
    # On rejection, bisect this chunk. Accepting it commits the smaller snapshot.
    chunks = [remaining] if remaining else []
    removed = 0
    attempts = 0
    while chunks:
        if time.monotonic() >= deadline:
            return removed, attempts, True
        chunk = chunks.pop()
        attempts += 1
        db.execute("SAVEPOINT candidate")
        keep = False
        try:
            # Interrupting a SQLite write can roll back its whole transaction.
            # Poll between short batches so we can always undo this candidate.
            for start in range(0, len(chunk), 128):
                if time.monotonic() >= deadline:
                    break
                db.executemany(delete, chunk[start:start + 128])
            else:
                db.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
                keep = db.execute("PRAGMA foreign_key_check").fetchone() is None and accepts()
        except sqlite3.Error as error:
            if time.monotonic() < deadline and not isinstance(error, (sqlite3.DataError, sqlite3.OperationalError)):
                raise
            # A subset may make a previously valid expression fail (e.g. integer overflow).
        finally:
            db.set_progress_handler(None, 0)
            if not keep:
                db.execute("ROLLBACK TO candidate")
            db.execute("RELEASE candidate")
        if keep:
            removed += len(chunk)
        elif time.monotonic() >= deadline:
            return removed, attempts, True
        elif len(chunk) > 1:
            mid = len(chunk) // 2
            chunks.extend((chunk[mid:], chunk[:mid]))
    return removed, attempts, False


def reduce_snapshot(db, before, after, key, key_value, column, seconds=10.0):
    """Reduce a private SQLite connection. Callers provide an isolated scratch copy."""
    if not math.isfinite(seconds) or seconds < 0:
        raise ReductionError("Search seconds must be finite and nonnegative")
    db.commit()
    db.execute("PRAGMA foreign_keys = OFF")
    tables, objects = schema(db)
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise ReductionError("The input violates a declared foreign key")
    with bounded_sql(db, max(30, seconds)):
        queries = tuple(observed_query(db, sql, key, key_value, column) for sql in (before, after))
        baseline = observations(db, queries)
        if any(len(rows) != 1 for rows in baseline):
            raise ReductionError("The selected key must occur exactly once in each query result")
        expected = signature(baseline)
        if expected[0] == expected[1]:
            raise ReductionError("Both queries return the same typed value for the selected key")
        if signature(observations(db, queries)) != expected:
            raise ReductionError("The observed values changed between baseline runs")
    initial = {t.name: db.execute(f"SELECT count(*) FROM {identifier(t.name)}").fetchone()[0]
               for t in tables}
    deadline = time.monotonic() + seconds
    attempts = 0
    timed_out = False
    while tables:
        progress = 0
        for table in tables:
            removed, count, timed_out = shrink_table(
                db, table, lambda: signature(observations(db, queries)) == expected, deadline
            )
            progress += removed
            attempts += count
            if timed_out:
                break
        if timed_out or not progress:
            break
    values = tuple(rows[0][0] for rows in baseline)
    setup, reports, counts = fixture_sql(db, tables, objects, queries, values)
    verify = sqlite3.connect(":memory:")
    try:
        verify.executescript(setup)
        with bounded_sql(verify, max(30, seconds)), reads_only(verify):
            replay = [verify.execute(query).fetchmany(2) for query in reports]
        observed = tuple([(row[1],) for row in rows] for rows in replay)
        if verify.execute("PRAGMA foreign_key_check").fetchone() or signature(observed) != expected:
            raise ReductionError("Fresh replay failed to reproduce the selected values")
    finally:
        verify.close()
    artifact = setup + "\n" + "\n\n".join(reports) + "\n"
    return Result(initial, counts, *values, attempts, timed_out, artifact)
