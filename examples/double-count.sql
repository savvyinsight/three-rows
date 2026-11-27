-- Three Rows | replay in an empty SQLite database
PRAGMA foreign_keys = ON;
BEGIN;
PRAGMA defer_foreign_keys = ON;
CREATE TABLE orders (id INTEGER PRIMARY KEY, cents INTEGER NOT NULL);
CREATE TABLE tags (
            order_id INTEGER REFERENCES orders(id),
            label TEXT NOT NULL,
            PRIMARY KEY (order_id, label)
        ) WITHOUT ROWID;
INSERT INTO "orders" ("id", "cents") VALUES (418, 2400);
INSERT INTO "tags" ("order_id", "label") VALUES (418, 'gift');
INSERT INTO "tags" ("order_id", "label") VALUES (418, 'standard');
COMMIT;

SELECT 'before' AS revision, result.observed, 2400 AS expected
FROM (
SELECT q."total_cents" AS observed
FROM (
SELECT id AS order_id, cents AS total_cents
FROM orders
) AS q
WHERE typeof(q."order_id") = 'integer'
  AND q."order_id" COLLATE BINARY IS 418
) AS result;

SELECT 'after' AS revision, result.observed, 4800 AS expected
FROM (
SELECT q."total_cents" AS observed
FROM (
SELECT o.id AS order_id, SUM(o.cents) AS total_cents
FROM orders AS o
LEFT JOIN tags AS t ON t.order_id = o.id
GROUP BY o.id
) AS q
WHERE typeof(q."order_id") = 'integer'
  AND q."order_id" COLLATE BINARY IS 418
) AS result;
