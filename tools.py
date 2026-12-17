"""Tool functions for ShopEase customer support operations."""

from datetime import datetime, timezone
import sqlite3

from db import close_ticket, transaction

BLOCKED_STATUSES = ("processing", "shipped")


def add_feedback(order_id, email, rating, feedback="", ticket_id=None):
    """Validate and store a one-time 1-5 star rating for an eligible order."""
    if not isinstance(rating, int) or isinstance(rating, bool) or rating < 1 or rating > 5:
        return {"error": "Rating must be between 1 and 5."}

    with transaction() as conn:
        order = conn.execute(
            "SELECT status FROM orders WHERE order_id = ?",
            (order_id,),
        ).fetchone()
        if order is None:
            return {"error": f"Order {order_id} not found."}

        status = order["status"]
        if status in BLOCKED_STATUSES:
            return {
                "error": f"Feedback is not allowed for {status} orders.",
                "status": status,
            }

        created_at = datetime.now(timezone.utc).isoformat()
        try:
            conn.execute(
                """
                INSERT INTO feedback (order_id, email, rating, feedback, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (order_id, email, rating, feedback, created_at),
            )
        except sqlite3.IntegrityError:
            return {"error": "Feedback was already given for this order."}

        if ticket_id is not None:
            close_ticket(ticket_id, conn=conn)

    result = {
        "success": True,
        "order_id": order_id,
        "status": status,
        "rating": rating,
    }
    if ticket_id is not None:
        result["ticket_id"] = ticket_id
    return result
