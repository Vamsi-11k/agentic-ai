"""SQLite helpers: connections, schema and the transaction wrapper.

How double-processing is prevented
----------------------------------
SQLite has no row locks: it lets only one write transaction run at a time and makes
the others wait. We build on that with two rules:

1. Every action runs inside `transaction()` (BEGIN IMMEDIATE), so its checks and its
   writes happen as one atomic step. Nobody can change a row between "check" and "write".
2. The database itself rejects a second attempt: UNIQUE constraints allow one refund
   and one cancellation per order and one warranty claim per product in an order, and updates are conditional
   (`UPDATE ... WHERE status = 'processing'`), so a row is only changed if it is still
   in the state we expect.
"""
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(os.getenv("SHOPEASE_DB", Path(__file__).with_name("shopease.db")))
# we get final path as shopping assistant/shopease.db, if env var SHOPEASE_DB is not set.

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    email       TEXT NOT NULL UNIQUE COLLATE NOCASE,
    city        TEXT,
    tier        TEXT NOT NULL DEFAULT 'standard',
    joined      TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    order_id       TEXT PRIMARY KEY,
    customer_id    TEXT NOT NULL REFERENCES customers(customer_id),
    total          REAL NOT NULL,
    order_date     TEXT NOT NULL,
    status         TEXT NOT NULL CHECK (status IN
                   ('processing', 'shipped', 'delivered', 'cancelled', 'returned')),
    delivered_date TEXT,
    tracking       TEXT,
    payment_method TEXT,
    payment_status TEXT NOT NULL CHECK (payment_status IN ('paid', 'failed', 'refunded')),
    warranty_status TEXT NOT NULL DEFAULT 'none' CHECK (warranty_status IN ('none', 'claimed'))
);

CREATE TABLE IF NOT EXISTS order_items (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        TEXT NOT NULL REFERENCES orders(order_id),
    product_id      TEXT NOT NULL,
    name            TEXT NOT NULL,
    price           REAL NOT NULL,
    qty             INTEGER NOT NULL,
    warranty_months INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id   TEXT PRIMARY KEY,
    customer_id TEXT REFERENCES customers(customer_id),   -- unknown until the customer is verified
    order_id    TEXT REFERENCES orders(order_id),         -- unknown until an order is discussed
    category    TEXT NOT NULL,
    subject     TEXT NOT NULL,
    message     TEXT NOT NULL,
    priority    TEXT NOT NULL DEFAULT 'medium',
    status      TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'closed', 'cancelled')),
    resolution  TEXT,
    created_at  TEXT NOT NULL,
    closed_at   TEXT
);

-- One row per completed action. The UNIQUE order_id is what stops a second one.
CREATE TABLE IF NOT EXISTS refunds (
    refund_id  INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
    amount     REAL NOT NULL,
    ticket_id  TEXT REFERENCES tickets(ticket_id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cancellations (
    cancellation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id        TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
    ticket_id       TEXT REFERENCES tickets(ticket_id),
    created_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warranty_claims (
    claim_id   INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id   TEXT NOT NULL REFERENCES orders(order_id),
    product_id TEXT NOT NULL,
    ticket_id  TEXT REFERENCES tickets(ticket_id),
    created_at TEXT NOT NULL,
    UNIQUE (order_id, product_id)                  -- each product can be claimed once
);

CREATE TABLE IF NOT EXISTS escalations (
    handoff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id  TEXT REFERENCES tickets(ticket_id),
    reason     TEXT NOT NULL,
    priority   TEXT NOT NULL,
    summary    TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    order_id   TEXT NOT NULL REFERENCES orders(order_id),
    rating     INTEGER NOT NULL,
    feedback   TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_orders_customer ON orders(customer_id);
CREATE INDEX IF NOT EXISTS idx_tickets_order   ON tickets(order_id);
"""


def connect():
    """Open a new connection. We open one per operation, so threads never share one."""
    conn = sqlite3.connect(DB_PATH, timeout=10, isolation_level=None)  # we manage transactions
    conn.row_factory = sqlite3.Row
    #Setting conn.row_factory = sqlite3.Row changes the format
    #  of query results from plain tuples into sqlite3.Row objects,
    #  allowing you to access columns by their name (like a dictionary) as well as by index (like a tuple).
    conn.execute("PRAGMA foreign_keys = ON")
#     
# Why You Have to Run This Every Time

# Unlike most other relational databases (like PostgreSQL or MySQL), SQLite disables foreign key enforcement by default for backward compatibility.
# • Per-connection setting: This setting is not saved permanently in the database file. You must execute it every time you open a new connection (sqlite3.connect(...)).
# • Without it: SQLite still parses REFERENCES syntax when you create tables, so it won't throw an error—it simply ignores the rules when you insert, update, or delete data.
    return conn


def init_db():
    """Create all tables (safe to call repeatedly)."""
    conn = connect()
    try:
        conn.execute("PRAGMA journal_mode = WAL")   # readers don't block the writer
        conn.executescript(SCHEMA)
    finally:
        conn.close()


@contextmanager
def read():
    """A connection for read-only queries."""
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


@contextmanager
def transaction():
    """All-or-nothing write. Takes the write lock up front; commits on success, rolls back on error."""
    conn = connect()
    try:
        conn.execute("BEGIN IMMEDIATE") #ACQUIRE A WRITE LOCK IMMEDIATELY,
        # preventing other writes from starting until this transaction is complete.
        yield conn
        conn.commit()
    except BaseException:
        if conn.in_transaction:
            conn.rollback()
        raise
    finally:
        conn.close()
# Either all the required changes must happen successfully, or none of them should happen.

# This is called a transaction.

# transaction() function helps ShopEase safely update its database.


def query(sql, params=()):
    with read() as conn:
        return [dict(row) for row in conn.execute(sql, params)]
#This function takes an SQL query, runs it on the database, 
# collects the results, converts them into dictionaries, and returns them.

def query_one(sql, params=()):
    rows = query(sql, params)
    return rows[0] if rows else None
#We use this when we need first val like customer id or order id or ticket id. 
# It returns the first row of the query result or None if there are no results.

