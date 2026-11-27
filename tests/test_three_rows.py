import contextlib
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from three_rows import demo
from three_rows.cli import main
from three_rows.core import ReductionError, reduce_snapshot, schema, shrink_table


def reports(script):
    db = sqlite3.connect(":memory:")
    try:
        results = []
        chunk = ""
        for char in script:
            chunk += char
            if char == ";" and sqlite3.complete_statement(chunk):
                cur = db.execute(chunk)
                if cur.description:
                    results.append(cur.fetchall())
                chunk = ""
        assert not chunk.strip()
        return results
    finally:
        db.close()


class ThreeRowsTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:")
        self.addCleanup(self.db.close)

    def test_full_demo_and_replay(self):
        demo.populate(self.db)
        result = reduce_snapshot(self.db, demo.BEFORE, demo.AFTER, "order_id", 418, "total_cents")
        self.assertEqual(sum(result.initial.values()), 10001)
        self.assertEqual(result.survivors, {"orders": 1, "tags": 2})
        self.assertEqual(reports(result.sql), [[("before", 2400, 2400)], [("after", 4800, 4800)]])
        self.assertNotIn("INSERT INTO \"orders\" (\"rowid\"", result.sql)

    def test_zero_budget_exports_original_snapshot(self):
        demo.populate(self.db)
        result = reduce_snapshot(self.db, demo.BEFORE, demo.AFTER, "order_id", 418, "total_cents", 0)
        self.assertTrue(result.timed_out)
        self.assertEqual(result.initial, result.survivors)
        self.assertEqual(result.after, 4800)

    def test_deadline_mid_delete_preserves_last_accepted_candidate(self):
        self.db.execute("CREATE TABLE t (n INTEGER)")
        self.db.executemany("INSERT INTO t VALUES (?)", [(i,) for i in range(512)])
        self.db.commit()
        table, = schema(self.db)[0]
        # First reject removing everything. Accept removing the first half.
        # An artificial clock expires once 128 rows of the second half are gone.
        accepted = False
        expired = False

        def clock():
            nonlocal expired
            count, = self.db.execute("SELECT COUNT(*) FROM t").fetchone()
            expired = expired or (accepted and count == 128)
            return 10 if expired else 0

        def accepts():
            nonlocal accepted
            exists = self.db.execute("SELECT 1 FROM t WHERE n = 511").fetchone()
            accepted = accepted or bool(exists)
            return bool(exists)
        with patch("three_rows.core.time.monotonic", side_effect=clock):
            removed, _, timed_out = shrink_table(self.db, table, accepts, 5)
        self.assertTrue(timed_out)
        self.assertEqual(removed, 256)
        self.assertEqual(self.db.execute("SELECT min(n), max(n), count(*) FROM t").fetchone(),
                         (256, 511, 256))

    def test_storage_classes_rowids_and_generated_columns(self):
        self.db.executescript("""
          CREATE TABLE "a b" ("rowid" TEXT, value BLOB, doubled AS (length(value) * 2));
          CREATE VIEW sample AS SELECT _rowid_ AS k, value FROM "a b";
        """)
        self.db.execute('INSERT INTO "a b" (_rowid_, rowid, value) VALUES (81, ?, ?)', ("x", b"\0\xff"))
        before = "SELECT k, value AS v FROM sample; -- ends in a comment"
        after = """-- test a semicolon inside a string
          SELECT k, CAST(x'610062' AS TEXT) AS v FROM sample WHERE ';' = ';';"""
        result = reduce_snapshot(self.db, before, after, "k", 81, "v")
        self.assertEqual(reports(result.sql), [[("before", b"\0\xff", b"\0\xff")], [("after", "a\0b", "a\0b")]])

    def test_parent_unique_index_is_available_during_restore(self):
        self.db.executescript("""
          CREATE TABLE p (id TEXT);
          CREATE UNIQUE INDEX p_id ON p(id);
          CREATE TABLE c (id TEXT REFERENCES p(id));
          INSERT INTO p VALUES ('a');
          INSERT INTO c VALUES ('a');
        """)
        result = reduce_snapshot(self.db, "SELECT id, 1 AS n FROM c",
                                 "SELECT id, 2 AS n FROM c", "id", "a", "n")
        self.assertEqual(result.survivors, {"p": 1, "c": 1})
        self.assertEqual(reports(result.sql)[1], [("after", 2, 2)])

    def test_null_and_typed_values(self):
        result = reduce_snapshot(self.db, "SELECT NULL AS k, 1 AS v", "SELECT NULL AS k, 1.0 AS v", "k", None, "v")
        self.assertIs(type(result.before), int)
        self.assertIs(type(result.after), float)
        result = reduce_snapshot(self.db, "SELECT 1 AS k, NULL AS v", "SELECT 1 AS k, '' AS v", "k", 1, "v")
        self.assertEqual(reports(result.sql)[0], [("before", None, None)])

    def test_invalid_queries_and_keys(self):
        self.db.execute("CREATE TABLE t (n INTEGER)")
        valid = "SELECT 1 AS k, 'ok' AS v"
        for query in ("DELETE FROM t", valid + "; DELETE FROM t", "SELECT 1 AS k, random() AS v",
                      "SELECT 1 AS k, date('now') AS v", "SELECT n AS k, n AS v FROM t",
                      valid + " UNION ALL " + valid, "SELECT 1 AS k", valid):
            with self.subTest(query=query), self.assertRaises(ReductionError):
                reduce_snapshot(self.db, valid, query, "k", 1, "v")

    def test_cli_preserves_input_and_published_file(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "odd#?.db"
            db = sqlite3.connect(path)
            db.executescript("CREATE TABLE t(k INTEGER PRIMARY KEY, cents INTEGER); INSERT INTO t VALUES(1, 3), (2, 5);")
            db.close()
            snapshot = path.read_bytes()
            before, after = root / "before.sql", root / "after.sql"
            before.write_text("SELECT k, cents FROM t")
            after.write_text("SELECT k, cents + 1 AS cents FROM t")
            output = root / "fixture.sql"
            args = ["shrink", str(path), "--before", str(before), "--after", str(after),
                    "--key", "k", "--equals", "2", "--column", "cents", "--out", str(output)]
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(args), 0)
                fixture = output.read_text()
                self.assertEqual(main(args), 1)
            self.assertEqual(output.read_text(), fixture)
            self.assertEqual(path.read_bytes(), snapshot)
            self.assertEqual(reports(fixture), [[("before", 5, 5)], [("after", 6, 6)]])

    def test_triggers_rejected(self):
        self.db.executescript("CREATE TABLE t(x); CREATE TRIGGER tr AFTER DELETE ON t BEGIN SELECT 1; END;")
        with self.assertRaisesRegex(ReductionError, "without triggers"):
            reduce_snapshot(self.db, "SELECT 1", "SELECT 2", "k", 1, "v")
