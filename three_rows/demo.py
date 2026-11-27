"""The order that acquired a second price tag."""

BEFORE = """SELECT id AS order_id, cents AS total_cents
FROM orders"""

AFTER = """SELECT o.id AS order_id, SUM(o.cents) AS total_cents
FROM orders AS o
LEFT JOIN tags AS t ON t.order_id = o.id
GROUP BY o.id"""


def populate(db):
    db.executescript("""
        CREATE TABLE orders (id INTEGER PRIMARY KEY, cents INTEGER NOT NULL);
        CREATE TABLE tags (
            order_id INTEGER REFERENCES orders(id),
            label TEXT NOT NULL,
            PRIMARY KEY (order_id, label)
        ) WITHOUT ROWID;
    """)
    db.executemany("INSERT INTO orders VALUES (?, ?)", (
        (i, 2400 if i == 418 else 100 + i) for i in range(1, 5001)
    ))
    db.executemany("INSERT INTO tags VALUES (?, 'standard')", ((i,) for i in range(1, 5001)))
    db.execute("INSERT INTO tags VALUES (418, 'gift')")
    db.commit()
