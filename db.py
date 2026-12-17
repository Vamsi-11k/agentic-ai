
"""SQLite helpers: connections, schema, migrations and transactions."""

import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(
    os.getenv("SHOPEASE_DB", Path(__file__).with_name("shopease.db"))
)


# --------------------------------------------------
# DATABASE SCHEMA
# --------------------------------------------------

# Index creation is intentionally excluded here.
# Indexes are created AFTER migrations in init_db().

SCHEMA = """
CREATE TABLE IF NOT EXISTS customers (
    customer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    email TEXT NOT NULL UNIQUE COLLATE NOCASE,
    city TEXT,
    tier TEXT NOT NULL DEFAULT 'standard',
    joined TEXT
);

CREATE TABLE IF NOT EXISTS orders (
    order_id TEXT PRIMARY KEY,
    customer_id TEXT NOT NULL REFERENCES customers(customer_id),
    total REAL NOT NULL,
    order_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (
        status IN (
            'processing', 'shipped', 'delivered',
            'cancelled', 'returned'
        )
    ),
    delivered_date TEXT,
    tracking TEXT,
    payment_method TEXT,
    payment_status TEXT NOT NULL CHECK (
        payment_status IN ('paid', 'failed', 'refunded')
    ),
    warranty_status TEXT NOT NULL DEFAULT 'none'
        CHECK (warranty_status IN ('none', 'claimed'))
);

CREATE TABLE IF NOT EXISTS order_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    product_id TEXT NOT NULL,
    name TEXT NOT NULL,
    price REAL NOT NULL,
    qty INTEGER NOT NULL,
    warranty_months INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS tickets (
    ticket_id TEXT PRIMARY KEY,
    customer_id TEXT REFERENCES customers(customer_id),
    order_id TEXT REFERENCES orders(order_id),
    category TEXT NOT NULL,
    subject TEXT NOT NULL,
    message TEXT NOT NULL,
    priority TEXT NOT NULL DEFAULT 'medium',
    status TEXT NOT NULL DEFAULT 'open'
        CHECK (status IN ('open', 'closed', 'cancelled')),
    resolution TEXT,
    created_at TEXT NOT NULL,
    closed_at TEXT
);

CREATE TABLE IF NOT EXISTS refunds (
    refund_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
    amount REAL NOT NULL,
    ticket_id TEXT REFERENCES tickets(ticket_id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cancellations (
    cancellation_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL UNIQUE REFERENCES orders(order_id),
    ticket_id TEXT REFERENCES tickets(ticket_id),
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS warranty_claims (
    claim_id INTEGER PRIMARY KEY AUTOINCREMENT,
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    product_id TEXT NOT NULL,
    ticket_id TEXT REFERENCES tickets(ticket_id),
    created_at TEXT NOT NULL,
    UNIQUE (order_id, product_id)
);

CREATE TABLE IF NOT EXISTS escalations (
    handoff_id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id TEXT REFERENCES tickets(ticket_id),
    reason TEXT NOT NULL,
    priority TEXT NOT NULL,
    summary TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS feedback (
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    rating INTEGER NOT NULL,
    feedback TEXT,
    created_at TEXT NOT NULL
);
"""


# --------------------------------------------------
# DATABASE CONNECTION
# --------------------------------------------------

def connect():
    """Open a new SQLite database connection."""

    conn = sqlite3.connect(
        DB_PATH,
        timeout=10,
        isolation_level=None
    )

    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")

    return conn


# --------------------------------------------------
# MIGRATION HELPER
# --------------------------------------------------

def add_missing_columns(conn, table, columns):
    """Add columns that do not already exist."""

    existing = {
        row["name"]
        for row in conn.execute(
            f"PRAGMA table_info({table})"
        ).fetchall()
    }

    for column, definition in columns.items():

        if column not in existing:

            conn.execute(
                f"ALTER TABLE {table} "
                f"ADD COLUMN {column} {definition}"
            )

            print(f"Migration: Added {table}.{column}")


# --------------------------------------------------
# DATABASE MIGRATIONS
# --------------------------------------------------

def migrate_db(conn):
    """Migrate older databases without deleting existing records."""

    # Migrate the old orders table.
    add_missing_columns(
        conn,
        "orders",
        {
            "customer_id": "TEXT REFERENCES customers(customer_id)",
            "total": "REAL NOT NULL DEFAULT 0",
            "order_date": "TEXT NOT NULL DEFAULT ''",
            "delivered_date": "TEXT",
            "tracking": "TEXT",
            "payment_method": "TEXT",
            "payment_status": "TEXT NOT NULL DEFAULT 'paid'",
            "warranty_status": "TEXT NOT NULL DEFAULT 'none'"
        }
    )

    # Copy information from old order columns.
    conn.execute(
        """
        UPDATE orders
        SET total = COALESCE(total_amount, 0)
        WHERE total = 0
        """
    )

    conn.execute(
        """
        UPDATE orders
        SET order_date = COALESCE(created_at, '')
        WHERE order_date = ''
        """
    )

    # Associate old orders with existing customers by email.
    conn.execute(
        """
        UPDATE orders
        SET customer_id = (
            SELECT c.customer_id
            FROM customers c
            WHERE LOWER(TRIM(c.email)) =
                  LOWER(TRIM(orders.email))
            LIMIT 1
        )
        WHERE customer_id IS NULL
        """
    )

    # Migrate old tickets.
    add_missing_columns(
        conn,
        "tickets",
        {
            "customer_id": "TEXT REFERENCES customers(customer_id)",
            "order_id": "TEXT REFERENCES orders(order_id)",
            "category": "TEXT NOT NULL DEFAULT 'general'",
            "subject": "TEXT NOT NULL DEFAULT 'Support request'",
            "message": "TEXT NOT NULL DEFAULT ''",
            "priority": "TEXT NOT NULL DEFAULT 'medium'",
            "resolution": "TEXT"
        }
    )

    # Associate existing tickets with customers using email.
    conn.execute(
        """
        UPDATE tickets
        SET customer_id = (
            SELECT c.customer_id
            FROM customers c
            WHERE LOWER(TRIM(c.email)) =
                  LOWER(TRIM(tickets.email))
            LIMIT 1
        )
        WHERE customer_id IS NULL
        """
    )

    # Fill missing ticket subjects and messages from old data.
    conn.execute(
        """
        UPDATE tickets
        SET subject = COALESCE(
            NULLIF(subject, ''),
            'Support request'
        )
        """
    )

    conn.execute(
        """
        UPDATE tickets
        SET message = COALESCE(message, '')
        """
    )

    # Existing feedback table may have an additional feedback_id
    # and email column. Those columns are preserved.
    print("Database migrations completed.")


# --------------------------------------------------
# INITIALIZE DATABASE
# --------------------------------------------------

def init_db():
    """Create tables, migrate old databases and create indexes."""

    conn = connect()

    try:
        conn.execute("PRAGMA journal_mode = WAL")

        # First create any missing tables.
        conn.executescript(SCHEMA)

        # Next migrate existing tables.
        migrate_db(conn)

        # Create indexes only after the columns exist.
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_orders_customer
            ON orders(customer_id)
            """
        )

        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_tickets_order
            ON tickets(order_id)
            """
        )

        print("ShopEase database initialized successfully.")

        # Report old orders that could not be linked.
        unmatched = conn.execute(
            """
            SELECT COUNT(*)
            FROM orders
            WHERE customer_id IS NULL
            """
        ).fetchone()[0]

        if unmatched:
            print(
                f"Warning: {unmatched} order(s) "
                "could not be linked to customers by email."
            )

    finally:
        conn.close()


# --------------------------------------------------
# READ OPERATIONS
# --------------------------------------------------

@contextmanager
def read():
    """Provide a connection for read operations."""

    conn = connect()

    try:
        yield conn
    finally:
        conn.close()


# --------------------------------------------------
# WRITE TRANSACTIONS
# --------------------------------------------------

@contextmanager
def transaction():
    """Execute database operations atomically."""

    conn = connect()

    try:
        conn.execute("BEGIN IMMEDIATE")

        yield conn

        conn.commit()

    except BaseException:

        if conn.in_transaction:
            conn.rollback()

        raise

    finally:
        conn.close()


# --------------------------------------------------
# QUERY HELPERS
# --------------------------------------------------

def query(sql, params=()):
    """Execute a SELECT query and return all rows as dictionaries."""

    with read() as conn:
        return [
            dict(row)
            for row in conn.execute(sql, params)
        ]


def query_one(sql, params=()):
    """Return the first matching row or None."""

    rows = query(sql, params)

    return rows[0] if rows else None


# --------------------------------------------------
# OPTIONAL DATABASE INITIALIZATION
# --------------------------------------------------

if __name__ == "__main__":

    init_db()

    with read() as conn:

        for table in (
            "customers",
            "orders",
            "order_items",
            "tickets",
            "refunds",
            "cancellations",
            "warranty_claims",
            "escalations",
            "feedback"
        ):

            columns = conn.execute(
                f"PRAGMA table_info({table})"
            ).fetchall()

            print(f"\n{table}:")

            for column in columns:
                print(f"- {column['name']}: {column['type']}")
