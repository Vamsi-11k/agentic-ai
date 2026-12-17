"""Generate sample ShopEase orders data in shopease.db."""

from datetime import datetime, timedelta, timezone
import random

from db import DB_PATH, init_db, transaction

CUSTOMERS = [
    ("Aarav Sharma", "aarav@example.com"),
    ("Priya Patel", "priya@example.com"),
    ("Rohan Verma", "rohan@example.com"),
    ("Neha Gupta", "neha@example.com"),
    ("Vikram Rao", "vikram@example.com"),
]

STATUSES = ("processing", "shipped", "delivered", "cancelled", "returned")


def generate_orders(count=25, seed=42):
    """Rebuild shopease.db and populate sample orders across all statuses."""
    rng = random.Random(seed)
    if DB_PATH.exists():
        DB_PATH.unlink()

    init_db()

    # Guarantee at least one order per status, then randomize the rest.
    order_statuses = list(STATUSES) + [rng.choice(STATUSES) for _ in range(max(0, count - len(STATUSES)))]
    rng.shuffle(order_statuses)

    now = datetime.now(timezone.utc)
    rows = []
    for idx, status in enumerate(order_statuses, start=1):
        name, email = rng.choice(CUSTOMERS)
        order_id = f"ORD-{idx:05d}"
        total_amount = round(rng.uniform(15.0, 450.0), 2)
        created_at = (now - timedelta(days=rng.randint(1, 30))).isoformat()
        rows.append((order_id, name, email, status, total_amount, created_at))

    with transaction() as conn:
        conn.executemany(
            """
            INSERT INTO orders (order_id, customer_name, email, status, total_amount, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            rows,
        )

    # Seed sample feedback on delivered orders while keeping each status's
    # MIN(order_id) unrated so feedback_test.py can test it cleanly.
    sample_comments = [
        (5, "Fast delivery and great packaging!"),
        (4, "Product works well, arrived on time."),
        (5, "Very happy with the order."),
    ]
    delivered_rows = [r for r in rows if r[3] == "delivered"]
    # Sort by order_id and skip the first one (MIN(order_id))
    delivered_rows.sort(key=lambda r: r[0])
    feedback_rows = []
    for row, (rating, comment) in zip(delivered_rows[1:], sample_comments):
        order_id, _, email, _, _, order_created = row
        feedback_rows.append((order_id, email, rating, comment, now.isoformat()))

    if feedback_rows:
        with transaction() as conn:
            conn.executemany(
                """
                INSERT INTO feedback (order_id, email, rating, feedback, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                feedback_rows,
            )

    print(f"Rebuilt {DB_PATH.name} with {len(rows)} orders and {len(feedback_rows)} sample feedback rows.")


if __name__ == "__main__":
    generate_orders()
