# Three Rows

Turn a wrong SQL result into a tiny database that explains it.

A reviewer asks why order 418 went from **$24 to $48** after a query change. Three Rows takes the original 10,001 input rows and finds these three.

| Table | Order | Value |
| --- | ---: | --- |
| orders | 418 | 2,400 cents |
| tags | 418 | gift |
| tags | 418 | standard |

The new query joins the two tags before it sums the order. Remove either tag and both queries return $24. The entire example fits in a pull request. [Open the runnable SQL](examples/double-count.sql)

## Try it

With [uv](https://docs.astral.sh/uv/), run the demo directly from the repository tag.

```sh
uvx --from git+https://github.com/savvyinsight/three-rows@v0.1.0 three-rows demo --out witness.sql
```

From a checkout, the same command needs only Python 3.10+ with SQLite 3.37+.

```sh
python -m three_rows demo --out witness.sql
```

```text
10,001 rows → 3 rows
order_id = 418 | total_cents: 2400 → 4800
  tags: 5,001 → 2
  orders: 5,000 → 1
58 candidate subsets · search complete · replay verified
Fixture: witness.sql
```

Open the fixture to inspect the surviving rows and both queries. If you have the SQLite command-line shell, replay it in an empty database.

```sh
sqlite3 -header -column :memory: < witness.sql
```

```text
revision  observed  expected
--------  --------  --------
before    2400      2400
revision  observed  expected
--------  --------  --------
after     4800      4800
```

## Reduce your own query change

Save each version as a single SQLite `SELECT`. Both queries must return the named key column and value column. Choose a key that occurs exactly once in each result.

```sh
python -m three_rows shrink snapshot.sqlite \
  --before old.sql --after new.sql \
  --key order_id --equals 418 --column total_cents \
  --seconds 15 --out review.sql
```

- Pass ordinary text keys directly, as in `--equals invoice-418`. For a numeric-looking text key, use `--equals '"418"'`. Comparisons preserve SQLite storage types, including the difference between integer `1` and real `1.0`.
- Omit `--out` to stream the fixture to stdout. The summary goes to stderr. File output requires a fresh filename.
- Install with `python -m pip install .` to use the `three-rows` command from any directory.

## How the search works

Three Rows opens the input read-only and takes an in-memory snapshot. It records the selected values, tries deleting chunks of rows, and splits rejected chunks into smaller pieces. A deletion is accepted when both original values still occur for the selected key and the declared foreign keys remain valid. The search starts with referencing tables, then revisits the tables after successful removals.

When the time budget expires, the current candidate is rolled back and the best accepted snapshot is exported. Preparation and replay take additional time. Before writing the file, Three Rows rebuilds the schema in a second database and runs the actual report queries there. The resulting fixture contains real surviving values and the supplied SQL. Review it before attaching it to a public issue.

## Scope

- Designed for snapshots that fit in memory. Replayable SQL includes ordinary tables, row identities, indexes, views, and ordinary or generated columns. Composite primary keys on `WITHOUT ROWID` tables work.
- Queries must give repeatable answers. Add explicit ordering where results depend on row order. The command rejects writes, multiple statements, clock and random functions, and access to SQLite's internal tables. Queries using extension functions and custom collations are outside the supported subset.
- This release handles a single scalar key and a single changed value. A missing output row, virtual tables, or a schema containing triggers requires a different input snapshot.
- The search is heuristic. Cyclic references or rows that must be removed together can leave a larger fixture. Even a large partial result goes through the same replay check.

## Development

```sh
python -m unittest discover -s tests -v
```

The tests cover the 10,001-row demo, interrupted reductions, replay of binary and text values, foreign keys, and the read-only source file. Small synthetic examples where a query change is hard to explain make good contributions.

The idea builds on work on database counterexamples and delta debugging. [Explaining Wrong Queries Using Small Examples](https://users.cs.duke.edu/~sudeepa/papers/SIGMOD2019-ratest.pdf)

[MIT license](LICENSE)
