
"""Tools ShopAssist can call.

Business rules are enforced here in code, not just in the prompt.

Every action runs inside one database transaction:
1. Re-reads the order.
2. Checks business rules.
3. Records the action.
4. Updates the order.
5. Updates the ticket.

Either all changes happen or none of them do.
"""

import calendar
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

from db import query, query_one, read, transaction


BASE = Path(__file__).parent

AUTO_REFUND_LIMIT = 300.00
RETURN_WINDOW_DAYS = 30


def _now():
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------
# TICKET FUNCTIONS
# --------------------------------------------------

def create_ticket(
    message,
    category="general",
    priority="medium",
    customer_id=None,
    order_id=None,
    email=None
):
    """Create a new support ticket."""

    with transaction() as conn:

        # Retrieve customer email if not provided.
        if not email and customer_id:
            customer = conn.execute(
                """
                SELECT email
                FROM customers
                WHERE customer_id = ?
                """,
                (customer_id,)
            ).fetchone()

            if customer:
                email = customer["email"]

        # Legacy tickets table requires a non-NULL email.
        email = email or ""

        number = conn.execute(
            """
            SELECT COALESCE(
                MAX(CAST(SUBSTR(ticket_id, 2) AS INTEGER)), 0
            ) + 1
            FROM tickets
            """
        ).fetchone()[0]

        ticket_id = f"T{number:05d}"

        conn.execute(
            """
            INSERT INTO tickets (
                ticket_id,
                email,
                customer_id,
                order_id,
                category,
                subject,
                message,
                priority,
                created_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ticket_id,
                email,
                customer_id,
                order_id,
                category,
                message[:80],
                message,
                priority,
                _now()
            )
        )

    return get_ticket(ticket_id)


def get_ticket(ticket_id):
    ticket = query_one(
        "SELECT * FROM tickets WHERE ticket_id = ?",
        (ticket_id,)
    )

    return ticket or {
        "error": f"Ticket {ticket_id} not found."
    }


def get_customer_email(customer_id):
    row = query_one(
        "SELECT email FROM customers WHERE customer_id = ?",
        (customer_id,)
    )

    return row["email"] if row else None


def _close_ticket(
    conn,
    ticket_id,
    status="closed",
    resolution=None
):
    """Close a ticket inside an existing transaction."""

    if ticket_id:
        conn.execute(
            """
            UPDATE tickets
            SET status = ?,
                resolution = COALESCE(?, resolution),
                closed_at = ?
            WHERE ticket_id = ?
            """,
            (status, resolution, _now(), ticket_id)
        )


def _link_ticket(conn, ticket_id, order):
    """Link a ticket to the customer and order."""

    if ticket_id:
        conn.execute(
            """
            UPDATE tickets
            SET order_id = COALESCE(order_id, ?),
                customer_id = COALESCE(customer_id, ?)
            WHERE ticket_id = ?
            """,
            (
                order["order_id"],
                order["customer_id"],
                ticket_id
            )
        )


def close_ticket(ticket_id, status="closed", resolution=None):

    with transaction() as conn:

        ticket = conn.execute(
            "SELECT 1 FROM tickets WHERE ticket_id = ?",
            (ticket_id,)
        ).fetchone()

        if ticket is None:
            return {
                "error": f"Ticket {ticket_id} not found."
            }

        _close_ticket(
            conn,
            ticket_id,
            status,
            resolution
        )

    return {
        "success": True,
        "ticket_id": ticket_id,
        "status": status
    }


# --------------------------------------------------
# SHARED HELPERS
# --------------------------------------------------

def _verified_order(conn, order_id, email):
    """Verify that the supplied email owns the order."""

    row = conn.execute(
        """
        SELECT o.*, c.email
        FROM orders o
        JOIN customers c
            ON c.customer_id = o.customer_id
        WHERE o.order_id = ?
        """,
        (order_id.strip().upper(),)
    ).fetchone()

    if row is None:
        return None, {
            "error": f"Order {order_id} not found."
        }

    order = dict(row)

    if order.pop("email").lower() != email.strip().lower():
        return None, {
            "error": (
                "Email does not match this order. "
                "Cannot share details or act on it."
            )
        }

    return order, None


def _add_escalation(
    conn,
    summary,
    reason,
    priority,
    ticket_id
):
    """Create a human handoff only once per ticket."""

    if ticket_id:

        existing = conn.execute(
            """
            SELECT handoff_id
            FROM escalations
            WHERE ticket_id = ?
            """,
            (ticket_id,)
        ).fetchone()

        if existing:
            return f"ESC-{existing[0]:05d}"

    cursor = conn.execute(
        """
        INSERT INTO escalations (
            ticket_id,
            reason,
            priority,
            summary,
            created_at
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        (
            ticket_id,
            reason,
            priority,
            summary,
            _now()
        )
    )

    return f"ESC-{cursor.lastrowid:05d}"


def _add_months(day, months):

    index = day.month - 1 + months

    year = day.year + index // 12
    month = index % 12 + 1

    return day.replace(
        year=year,
        month=month,
        day=min(
            day.day,
            calendar.monthrange(year, month)[1]
        )
    )


def _as_date(as_of):
    return date.fromisoformat(as_of) if as_of else date.today()


# --------------------------------------------------
# REFUND AND WARRANTY RULES
# --------------------------------------------------

def _refund_decision(order, reason="changed_mind", as_of=None):
    """Check refund eligibility."""

    total = order["total"]
    status = order["status"]

    result = {
        "order_id": order["order_id"],
        "amount": total,
        "eligible": False,
        "requires_human": False,
        "explanation": "",
        "reason_code": "not_eligible"
    }

    if (
        order["payment_status"] == "refunded"
        or status in ("returned", "cancelled")
    ):
        result.update(
            reason_code="already_refunded",
            explanation=(
                "Refund already processed for this order; "
                "no second refund."
            )
        )

    elif order["payment_status"] == "failed":

        result.update(
            reason_code="payment_failed",
            explanation=(
                "Payment failed, so there is nothing to refund."
            )
        )

    elif status != "delivered":

        result.update(
            reason_code="not_delivered",
            explanation=(
                f"Refunds are only allowed for delivered orders "
                f"(this order is {status})."
            )
        )

    elif not order.get("delivered_date"):

        result.update(
            reason_code="missing_delivery_date",
            explanation="Delivery date is missing."
        )

    else:

        days = (
            _as_date(as_of)
            - date.fromisoformat(order["delivered_date"])
        ).days

        result["days_since_delivery"] = days

        if 0 <= days < RETURN_WINDOW_DAYS:

            result.update(
                eligible=True,
                reason_code="eligible",
                explanation=(
                    f"Delivered {days} days ago, within the "
                    f"{RETURN_WINDOW_DAYS}-day window."
                )
            )

        elif days < 0:

            result.update(
                reason_code="delivery_after_request",
                explanation=(
                    "Delivery date is after the eligibility date."
                )
            )

        elif reason == "defective":

            result.update(
                reason_code="warranty_review",
                explanation=(
                    "Outside return window. "
                    "Use claim_warranty for defective items."
                )
            )

        else:

            result.update(
                reason_code="outside_return_window",
                explanation=(
                    f"Delivered {days} days ago, outside the "
                    f"{RETURN_WINDOW_DAYS}-day return window."
                )
            )

    if result["eligible"] and total >= AUTO_REFUND_LIMIT:

        result.update(
            eligible=False,
            reason_code="approval_required",
            requires_human=True
        )

        result["explanation"] += (
            f" Amount must be below ${AUTO_REFUND_LIMIT:.0f} "
            "for automatic approval: escalate."
        )

    return result


def _warranty_decision(order, item, as_of):
    """Check whether a product is within its warranty period."""

    if order["status"] != "delivered" or not order["delivered_date"]:

        return (
            False,
            "not_delivered",
            (
                "A warranty claim requires a delivered order "
                f"(this order is {order['status']})."
            )
        )

    delivered = date.fromisoformat(order["delivered_date"])

    expires = _add_months(
        delivered,
        item["warranty_months"]
    )

    if as_of < delivered:
        return (
            False,
            "not_eligible",
            "The claim date is before the delivery date."
        )

    if as_of > expires:
        return (
            False,
            "warranty_expired",
            (
                f"The {item['warranty_months']}-month warranty "
                f"on {item['name']} expired on {expires}."
            )
        )

    return (
        True,
        "eligible",
        (
            f"{item['name']} is under its "
            f"{item['warranty_months']}-month warranty "
            f"until {expires}."
        )
    )


def _distinct_products(conn, order_id):
    """Return one row per product in an order."""

    return [
        dict(row)
        for row in conn.execute(
            """
            SELECT
                product_id,
                name,
                MAX(warranty_months) AS warranty_months
            FROM order_items
            WHERE order_id = ?
            GROUP BY product_id
            ORDER BY product_id
            """,
            (order_id,)
        )
    ]


# --------------------------------------------------
# READ-ONLY TOOLS
# --------------------------------------------------

def lookup_order(order_id, email):

    with read() as conn:

        order, error = _verified_order(
            conn,
            order_id,
            email
        )

        if error:
            return error

        order["items"] = [
            dict(row)
            for row in conn.execute(
                """
                SELECT
                    product_id,
                    name,
                    price,
                    qty,
                    warranty_months
                FROM order_items
                WHERE order_id = ?
                """,
                (order["order_id"],)
            )
        ]

        return order


def list_customer_orders(email):

    customer = query_one(
        """
        SELECT customer_id, name
        FROM customers
        WHERE email = ?
        """,
        (email.strip(),)
    )

    if not customer:
        return {
            "error": "No customer with that email."
        }

    orders = query(
        """
        SELECT
            order_id,
            order_date AS date,
            status,
            total
        FROM orders
        WHERE customer_id = ?
        ORDER BY order_date DESC
        LIMIT 10
        """,
        (customer["customer_id"],)
    )

    return {
        "customer": customer["name"],
        "orders": orders
    }


def search_policy(topic):

    policy_file = BASE / "policy.md"

    if not policy_file.exists():
        return {
            "error": "Policy file policy.md was not found."
        }

    text = policy_file.read_text(encoding="utf-8")

    sections = re.split(r"\n(?=## )", text)

    words = set(
        re.findall(r"\w+", topic.lower())
    )

    scored = sorted(
        sections,
        key=lambda section: -len(
            words & set(
                re.findall(r"\w+", section.lower())
            )
        )
    )

    return {
        "policy_sections": scored[:2]
    }


def check_refund_eligibility(
    order_id,
    email,
    reason="changed_mind",
    as_of=None
):

    with read() as conn:

        order, error = _verified_order(
            conn,
            order_id,
            email
        )

    return error or _refund_decision(
        order,
        reason,
        as_of
    )


def check_warranty(order_id, email, product_id):

    with read() as conn:

        order, error = _verified_order(
            conn,
            order_id,
            email
        )

        if error:
            return error

        item = next(
            (
                product
                for product in _distinct_products(
                    conn,
                    order["order_id"]
                )
                if product["product_id"] == product_id
            ),
            None
        )

    if not item:
        return {
            "error": f"Product {product_id} is not in this order."
        }

    ok, code, explanation = _warranty_decision(
        order,
        item,
        date.today()
    )

    return {
        "product": item["name"],
        "warranty_months": item["warranty_months"],
        "in_warranty": ok,
        "reason_code": code,
        "explanation": explanation
    }


# --------------------------------------------------
# ACTION: REFUND
# --------------------------------------------------

def issue_refund(
    order_id,
    email,
    amount,
    as_of=None,
    ticket_id=None
):

    already = {
        "error": "A refund has already been issued for this order.",
        "reason_code": "already_refunded"
    }

    with transaction() as conn:

        order, error = _verified_order(
            conn,
            order_id,
            email
        )

        if error:
            return error

        decision = _refund_decision(
            order,
            as_of=as_of
        )

        if decision["reason_code"] == "already_refunded":
            return already

        if not decision["eligible"] or decision["requires_human"]:

            return {
                "error": "Refund not permitted automatically.",
                "details": decision["explanation"]
            }

        if abs(amount - decision["amount"]) > 0.01:

            return {
                "error": (
                    f"Amount must equal order total "
                    f"{decision['amount']}."
                )
            }

        try:

            conn.execute(
                """
                INSERT INTO refunds (
                    order_id,
                    amount,
                    ticket_id,
                    created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    order["order_id"],
                    amount,
                    ticket_id,
                    _now()
                )
            )

        except sqlite3.IntegrityError:
            return already

        updated = conn.execute(
            """
            UPDATE orders
            SET payment_status = 'refunded',
                status = 'returned'
            WHERE order_id = ?
              AND payment_status = 'paid'
            """,
            (order["order_id"],)
        ).rowcount

        if updated != 1:
            raise RuntimeError(
                "Order changed during refund"
            )

        _link_ticket(conn, ticket_id, order)

        _close_ticket(
            conn,
            ticket_id,
            "closed",
            f"Refund of ${amount:.2f} issued"
        )

    return {
        "success": True,
        "order_id": order["order_id"],
        "amount": amount,
        "ticket_id": ticket_id,
        "message": (
            "Refund issued to original payment method "
            "in 5-7 business days."
        )
    }


# --------------------------------------------------
# ACTION: CANCEL ORDER
# --------------------------------------------------

def cancel_order(order_id, email, ticket_id=None):

    with transaction() as conn:

        order, error = _verified_order(
            conn,
            order_id,
            email
        )

        if error:
            return error

        status = order["status"]

        if status == "cancelled":

            return {
                "error": (
                    "This order is already cancelled and "
                    "cannot be cancelled again."
                ),
                "reason_code": "already_cancelled",
                "status": status
            }

        if status in ("shipped", "delivered", "returned"):

            return {
                "error": f"Orders that are {status} cannot be cancelled.",
                "reason_code": "not_cancellable",
                "status": status
            }

        if order["payment_status"] == "failed":

            _link_ticket(conn, ticket_id, order)

            _close_ticket(
                conn,
                ticket_id,
                "closed",
                "Payment failed; no cancellation needed"
            )

            return {
                "no_action_needed": True,
                "reason_code": "payment_failed",
                "ticket_id": ticket_id,
                "message": (
                    "The payment for this order failed, "
                    "so no cancellation is necessary."
                )
            }

        has_refund = conn.execute(
            "SELECT 1 FROM refunds WHERE order_id = ?",
            (order["order_id"],)
        ).fetchone()

        if has_refund or order["payment_status"] == "refunded":

            return {
                "error": (
                    "This order already has a refund, "
                    "so it cannot be cancelled."
                ),
                "reason_code": "already_refunded",
                "status": status
            }

        updated = conn.execute(
            """
            UPDATE orders
            SET status = 'cancelled',
                payment_status = CASE
                    WHEN payment_status = 'paid'
                    THEN 'refunded'
                    ELSE payment_status
                END
            WHERE order_id = ?
              AND status = 'processing'
            """,
            (order["order_id"],)
        ).rowcount

        if updated != 1:
            raise RuntimeError(
                "Order changed during cancellation"
            )

        conn.execute(
            """
            INSERT INTO cancellations (
                order_id,
                ticket_id,
                created_at
            )
            VALUES (?, ?, ?)
            """,
            (
                order["order_id"],
                ticket_id,
                _now()
            )
        )

        _link_ticket(conn, ticket_id, order)

        _close_ticket(
            conn,
            ticket_id,
            "cancelled",
            "Order cancelled while processing"
        )

    return {
        "success": True,
        "order_id": order["order_id"],
        "status": "cancelled",
        "ticket_id": ticket_id
    }


# --------------------------------------------------
# ACTION: WARRANTY CLAIM
# --------------------------------------------------

def claim_warranty(
    order_id,
    email,
    product_id=None,
    ticket_id=None,
    as_of=None
):

    with transaction() as conn:

        order, error = _verified_order(
            conn,
            order_id,
            email
        )

        if error:
            return error

        if order["status"] != "delivered":

            return {
                "error": (
                    "A warranty claim requires a delivered order "
                    f"(this order is {order['status']})."
                ),
                "reason_code": "not_delivered"
            }

        products = _distinct_products(
            conn,
            order["order_id"]
        )

        if product_id is None and len(products) == 1:
            product_id = products[0]["product_id"]

        if product_id is None:

            return {
                "error": (
                    "This order has several products; "
                    "say which product the claim is for."
                ),
                "reason_code": "product_required",
                "products": products
            }

        item = next(
            (
                product
                for product in products
                if product["product_id"] == product_id
            ),
            None
        )

        if item is None:

            return {
                "error": (
                    f"Product {product_id} is not in this order."
                ),
                "reason_code": "product_not_in_order"
            }

        already = {
            "error": (
                f"A warranty claim has already been filed "
                f"for {item['name']} in this order."
            ),
            "reason_code": "already_claimed"
        }

        existing = conn.execute(
            """
            SELECT 1
            FROM warranty_claims
            WHERE order_id = ?
              AND product_id = ?
            """,
            (order["order_id"], product_id)
        ).fetchone()

        if existing:
            return already

        ok, code, explanation = _warranty_decision(
            order,
            item,
            _as_date(as_of)
        )

        if not ok:
            return {
                "error": explanation,
                "reason_code": code
            }

        try:

            conn.execute(
                """
                INSERT INTO warranty_claims (
                    order_id,
                    product_id,
                    ticket_id,
                    created_at
                )
                VALUES (?, ?, ?, ?)
                """,
                (
                    order["order_id"],
                    product_id,
                    ticket_id,
                    _now()
                )
            )

        except sqlite3.IntegrityError:
            return already

        conn.execute(
            """
            UPDATE orders
            SET warranty_status = 'claimed'
            WHERE order_id = ?
            """,
            (order["order_id"],)
        )

        priority = "medium"

        if ticket_id:

            row = conn.execute(
                """
                SELECT priority
                FROM tickets
                WHERE ticket_id = ?
                """,
                (ticket_id,)
            ).fetchone()

            priority = row["priority"] if row else priority

        _add_escalation(
            conn,
            (
                f"Valid warranty claim for {item['name']} "
                f"({product_id}) in order {order['order_id']}; "
                "call the customer."
            ),
            f"{explanation} Follow up by phone.",
            priority,
            ticket_id
        )

        _link_ticket(conn, ticket_id, order)

        _close_ticket(
            conn,
            ticket_id,
            "closed",
            (
                f"Warranty claim filed for {item['name']}; "
                "support call arranged"
            )
        )

    return {
        "success": True,
        "order_id": order["order_id"],
        "product_id": product_id,
        "ticket_id": ticket_id,
        "message": (
            "Claim is valid. A support agent will call the customer; "
            "the amount is credited after the call."
        )
    }


# --------------------------------------------------
# ACTION: CUSTOMER FEEDBACK
# --------------------------------------------------

def add_feedback(
    order_id,
    rating,
    feedback="",
    ticket_id=None
):

    if not isinstance(order_id, str) or not order_id.strip():
        return {
            "error": "An order ID is required."
        }

    if (
        isinstance(rating, bool)
        or not isinstance(rating, int)
        or not 1 <= rating <= 5
    ):
        return {
            "error": "Rating must be a whole number from 1 to 5."
        }

    if feedback is not None and not isinstance(feedback, str):
        return {
            "error": "Feedback must be text."
        }

    with transaction() as conn:

        order = conn.execute(
            """
            SELECT
                o.order_id,
                o.customer_id,
                o.status
            FROM orders o
            WHERE o.order_id = ?
            """,
            (order_id.strip().upper(),)
        ).fetchone()

        if order is None:
            return {
                "error": f"Order {order_id} not found."
            }

        if order["status"] in ("shipped", "processing"):

            return {
                "error": (
                    "Feedback cannot be submitted for an order "
                    f"that is {order['status']}."
                ),
                "status": order["status"]
            }

        if ticket_id:

            ticket = conn.execute(
                """
                SELECT 1
                FROM tickets
                WHERE ticket_id = ?
                """,
                (ticket_id,)
            ).fetchone()

            if ticket is None:
                return {
                    "error": f"Ticket {ticket_id} not found."
                }

        conn.execute(
            """
            INSERT INTO feedback (
                order_id,
                rating,
                feedback,
                created_at
            )
            VALUES (?, ?, ?, ?)
            """,
            (
                order["order_id"],
                rating,
                feedback or None,
                _now()
            )
        )

        if ticket_id:

            _link_ticket(
                conn,
                ticket_id,
                dict(order)
            )

            _close_ticket(
                conn,
                ticket_id,
                resolution=(
                    f"Feedback submitted for order "
                    f"{order['order_id']}"
                )
            )

    return {
        "success": True,
        "order_id": order["order_id"],
        "status": order["status"],
        "rating": rating,
        "ticket_id": ticket_id
    }


# --------------------------------------------------
# ACTION: ESCALATE TO HUMAN
# --------------------------------------------------

def escalate_to_human(
    summary,
    reason,
    priority="medium",
    ticket_id=None
):

    with transaction() as conn:

        handoff = _add_escalation(
            conn,
            summary,
            reason,
            priority,
            ticket_id
        )

    return {
        "success": True,
        "handoff_id": handoff,
        "message": (
            "A human agent will follow up within 24 hours."
        )
    }


# --------------------------------------------------
# ACTION: RESOLVE TICKET
# --------------------------------------------------

def resolve_ticket(resolution, ticket_id=None):

    if not ticket_id:
        return {
            "error": "No ticket is attached to this conversation."
        }

    return close_ticket(
        ticket_id,
        "closed",
        resolution
    )


# --------------------------------------------------
# TOOL REGISTRY
# --------------------------------------------------

TOOLS = {
    function.__name__: function
    for function in [
        lookup_order,
        list_customer_orders,
        search_policy,
        check_refund_eligibility,
        issue_refund,
        cancel_order,
        check_warranty,
        claim_warranty,
        escalate_to_human,
        resolve_ticket,
        add_feedback
    ]
}


TICKET_TOOLS = {
    "issue_refund",
    "cancel_order",
    "claim_warranty",
    "escalate_to_human",
    "resolve_ticket",
    "add_feedback"
}


HIDDEN_ARGS = {
    "ticket_id",
    "as_of"
}


_EMAIL = {
    "type": "string",
    "description": "Customer's email address, used to verify identity"
}

_ORDER = {
    "type": "string",
    "description": "Order ID like ORD-10042"
}


# --------------------------------------------------
# MODEL TOOL SCHEMAS
# --------------------------------------------------

TOOL_SCHEMAS = [

    {
        "name": "lookup_order",
        "description": (
            "Get order details (status, items, delivery, payment). "
            "Requires matching email."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "email": _EMAIL
            },
            "required": ["order_id", "email"]
        }
    },

    {
        "name": "list_customer_orders",
        "description": (
            "List a customer's recent orders when they don't know "
            "the order ID."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "email": _EMAIL
            },
            "required": ["email"]
        }
    },

    {
        "name": "search_policy",
        "description": (
            "Look up ShopEase policy (refunds, delivery, warranty, "
            "payments, escalation). Use before answering policy questions."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "topic": {
                    "type": "string"
                }
            },
            "required": ["topic"]
        }
    },

    {
        "name": "check_refund_eligibility",
        "description": (
            "Check whether an order qualifies for refund and "
            "whether a human must approve."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "email": _EMAIL,
                "reason": {
                    "type": "string",
                    "enum": [
                        "changed_mind",
                        "defective",
                        "not_delivered"
                    ]
                }
            },
            "required": ["order_id", "email"]
        }
    },

    {
        "name": "issue_refund",
        "description": (
            "Issue a full refund and close the ticket. "
            "Only works if eligible and under the auto-approval limit. "
            "Call check_refund_eligibility first. "
            "A refund can only be issued once per order."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "email": _EMAIL,
                "amount": {
                    "type": "number"
                }
            },
            "required": ["order_id", "email", "amount"]
        }
    },

    {
        "name": "cancel_order",
        "description": (
            "Cancel an order only while its status is processing. "
            "Shipped and delivered orders cannot be cancelled."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "email": _EMAIL
            },
            "required": ["order_id", "email"]
        }
    },

    {
        "name": "check_warranty",
        "description": (
            "Check whether one product in an order is still under "
            "its own warranty period. Informational only."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "email": _EMAIL,
                "product_id": {
                    "type": "string",
                    "description": "e.g. P07"
                }
            },
            "required": [
                "order_id",
                "email",
                "product_id"
            ]
        }
    },

    {
        "name": "claim_warranty",
        "description": (
            "File a warranty claim for one product of a delivered "
            "order. One claim per product."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "email": _EMAIL,
                "product_id": {
                    "type": "string",
                    "description": (
                        "e.g. P07; required when the order has "
                        "several products"
                    )
                }
            },
            "required": ["order_id", "email"]
        }
    },

    {
        "name": "escalate_to_human",
        "description": (
            "Hand the case to a human agent with a clear summary. "
            "The ticket stays open."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "summary": {
                    "type": "string"
                },
                "reason": {
                    "type": "string"
                },
                "priority": {
                    "type": "string",
                    "enum": ["low", "medium", "high"]
                }
            },
            "required": ["summary", "reason"]
        }
    },

    {
        "name": "resolve_ticket",
        "description": (
            "Close this conversation's ticket once the issue is "
            "fully answered without a refund, cancellation or claim."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "resolution": {
                    "type": "string"
                }
            },
            "required": ["resolution"]
        }
    },

    {
        "name": "add_feedback",
        "description": (
            "Save feedback for an order, unless it is still shipped "
            "or processing. A rating from 1 to 5 is required."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "order_id": _ORDER,
                "rating": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": 5
                },
                "feedback": {
                    "type": "string",
                    "description": "Optional text feedback"
                }
            },
            "required": ["order_id", "rating"]
        }
    }
]


# --------------------------------------------------
# TOOL EXECUTION
# --------------------------------------------------

def run_tool(name, args, ticket_id=None):
    """Run a model-requested tool."""

    function = TOOLS.get(name)

    if not function:
        return {
            "error": f"Unknown tool {name}"
        }

    args = {
        key: value
        for key, value in args.items()
        if key not in HIDDEN_ARGS
    }

    if name in TICKET_TOOLS:
        args["ticket_id"] = ticket_id

    try:

        return function(**args)

    except TypeError as error:

        return {
            "error": f"Bad arguments: {error}"
        }

    except sqlite3.OperationalError as error:

        return {
            "error": (
                "Database operation failed. "
                f"Check database schema and columns: {error}"
            )
        }
