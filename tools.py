"""Tools ShopAssist can call. Business rules are enforced here in code, not just in the prompt.

Every action (refund, cancel, warranty claim) runs in ONE database transaction that
  1. re-reads the order,  2. checks the rules,  3. records the action,
  4. updates the order,   5. updates the ticket.
Either all of it happens or none of it does, and a second attempt is rejected (see db.py).
"""
import calendar
import re
import sqlite3
from datetime import date, datetime
from pathlib import Path

from db import query, query_one, read, transaction

BASE = Path(__file__).parent
print(BASE)
AUTOAUTO_REFUND_LIMIT = 300.00
RETURN_WINDOW_DAYS = 30


def _now():
    return datetime.now().isoformat(timespec="seconds")


# ---------- tickets ----------
def create_ticket(message, category="general", priority="medium", customer_id=None, order_id=None):
    """Log a new open ticket and return it. Ids are T00001, T00002, ..."""
    with transaction() as conn:
        number = conn.execute(
            "SELECT COALESCE(MAX(CAST(SUBSTR(ticket_id, 2) AS INTEGER)), 0) + 1 FROM tickets").fetchone()[0]
         #we collect max ticket number and add 1 to it to get the next ticket number
        ticket_id = f"T{number:05d}"
        conn.execute(
            "INSERT INTO tickets (ticket_id, customer_id, order_id, category, subject, message, "
            "priority, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (ticket_id, customer_id, order_id, category, message[:80], message, priority,
             date.today().isoformat()))
        #we insert the new ticket into the tickets table with the generated ticket_id,
        #  customer_id, order_id, category, subject, message, priority, and created_at timestamp.
    return get_ticket(ticket_id)


def get_ticket(ticket_id):
    ticket = query_one("SELECT * FROM tickets WHERE ticket_id = ?", (ticket_id,))
    return ticket or {"error": f"Ticket {ticket_id} not found."}
#to check whether the ticket exists or not, we use the get_ticket function. 
# It queries the database for a ticket with the given ticket_id.
#  If a matching ticket is found, it returns the ticket details; otherwise, 
# it returns an error message indicating that the ticket was not found.


def get_customer_email(customer_id):
    row = query_one("SELECT email FROM customers WHERE customer_id = ?", (customer_id,))
    return row["email"] if row else None
#we verify the customer's email address by using the get_customer_email function.
#  to check if the customer exists in the customers table.


def _close_ticket(conn, ticket_id, status="closed", resolution=None):
    """Set a ticket's final status inside an existing transaction."""
    if ticket_id:
        conn.execute("UPDATE tickets SET status = ?, resolution = COALESCE(?, resolution), closed_at = ? "
                     "WHERE ticket_id = ?", (status, resolution, _now(), ticket_id))


def _link_ticket(conn, ticket_id, order):
    """Remember which customer and order a chat ticket is about."""
    if ticket_id:
        conn.execute("UPDATE tickets SET order_id = COALESCE(order_id, ?), "
                     "customer_id = COALESCE(customer_id, ?) WHERE ticket_id = ?",
                     (order["order_id"], order["customer_id"], ticket_id))


def close_ticket(ticket_id, status="closed", resolution=None):
    with transaction() as conn:
        if conn.execute("SELECT 1 FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone() is None:
            return {"error": f"Ticket {ticket_id} not found."}
        _close_ticket(conn, ticket_id, status, resolution)
    return {"success": True, "ticket_id": ticket_id, "status": status}


# ---------- shared helpers ----------
def _verified_order(conn, order_id, email):
    """Return (order, None) if the email owns the order, else (None, error)."""
    row = conn.execute(
        "SELECT o.*, c.email FROM orders o JOIN customers c ON c.customer_id = o.customer_id "
        "WHERE o.order_id = ?", (order_id.strip().upper(),)).fetchone()
    if row is None:
        return None, {"error": f"Order {order_id} not found."}
    order = dict(row)
    if order.pop("email").lower() != email.strip().lower():
        return None, {"error": "Email does not match this order. Cannot share details or act on it."}
    return order, None
#to check if the order exists and 
# if the provided email matches the email associated with the order,
#  we use the _verified_order function.


def _add_escalation(conn, summary, reason, priority, ticket_id):
    """Record a handoff to a human. A ticket is only escalated once."""
    if ticket_id:
        existing = conn.execute("SELECT handoff_id FROM escalations WHERE ticket_id = ?",
                                (ticket_id,)).fetchone()
        if existing:
            return f"ESC-{existing[0]:05d}"
    cursor = conn.execute(
        "INSERT INTO escalations (ticket_id, reason, priority, summary, created_at) VALUES (?, ?, ?, ?, ?)",
        (ticket_id, reason, priority, summary, _now()))
    return f"ESC-{cursor.lastrowid:05d}"
#if there is existing escalation for the ticket, we return the existing handoff_id.
#orelse we will insert a new escalation record into the escalations table with the provided 
# ticket_id, reason, priority, summary, and created_at timestamp.


def _add_months(day, months):
    index = day.month - 1 + months #we are converting months to 0-based index by subtracting 1 from the current month and adding the number of months to be added.
    year, month = day.year + index // 12, index % 12 + 1  
    #we calculate whether the new month exceeds December (month 12) and adjust the year accordingly
    return day.replace(year=year, month=month, day=min(day.day, calendar.monthrange(year, month)[1]))
#we need _add_months function to calculate the expiration date of a product's warranty.

def _as_date(as_of):
    return date.fromisoformat(as_of) if as_of else date.today()
#this function converts a string representation of a date (in ISO format) to a date object.


# ---------- rules (pure functions: order in, decision out) ----------
def _refund_decision(order, reason="changed_mind", as_of=None):
    """Refunds are only for delivered orders, within the return window and under the auto-approval limit."""
    total, status = order["total"], order["status"]
    result = {"order_id": order["order_id"], "amount": total, "eligible": False,
              "requires_human": False, "explanation": "", "reason_code": "not_eligible"}

    if order["payment_status"] == "refunded" or status in ("returned", "cancelled"):
        result.update(reason_code="already_refunded",
                      explanation="Refund already processed for this order; no second refund.")
    elif order["payment_status"] == "failed":
        result.update(reason_code="payment_failed",
                      explanation="Payment failed, so there is nothing to refund.")
    elif status != "delivered":
        result.update(reason_code="not_delivered",
                      explanation=f"Refunds are only allowed for delivered orders (this order is {status}).")
    else:
        days = (_as_date(as_of) - date.fromisoformat(order["delivered_date"])).days
        result["days_since_delivery"] = days
        if 0 <= days < RETURN_WINDOW_DAYS:
            result.update(eligible=True, reason_code="eligible",
                          explanation=f"Delivered {days} days ago, within the {RETURN_WINDOW_DAYS}-day window.")
        elif days < 0:
            result.update(reason_code="delivery_after_request",
                          explanation="Delivery date is after the eligibility date.")
        elif reason == "defective":
            result.update(reason_code="warranty_review",
                          explanation="Outside return window. Use claim_warranty for defective items.")
        else:
            result.update(reason_code="outside_return_window",
                          explanation=f"Delivered {days} days ago, outside the {RETURN_WINDOW_DAYS}-day return window.")

    if result["eligible"] and total >= AUTO_REFUND_LIMIT:
        result.update(eligible=False, reason_code="approval_required", requires_human=True)
        result["explanation"] += f" Amount must be below ${AUTO_REFUND_LIMIT:.0f} for automatic approval: escalate."
    return result


def _warranty_decision(order, item, as_of):
    """Is this product still under ITS OWN warranty period (counted from delivery) on `as_of`?
    Returns (ok, reason_code, explanation)."""
    if order["status"] != "delivered" or not order["delivered_date"]:
        return False, "not_delivered", f"A warranty claim requires a delivered order (this order is {order['status']})."
    delivered = date.fromisoformat(order["delivered_date"])
    expires = _add_months(delivered, item["warranty_months"])
    if as_of < delivered:
        return False, "not_eligible", "The claim date is before the delivery date."
    if as_of > expires:
        return False, "warranty_expired", (f"The {item['warranty_months']}-month warranty on {item['name']} "
                                           f"expired on {expires}.")
    return True, "eligible", (f"{item['name']} is under its {item['warranty_months']}-month warranty "
                              f"until {expires}.")


def _distinct_products(conn, order_id):
    """The order's products, one row per product_id (an order can list the same product twice)."""
    return [dict(r) for r in conn.execute(
        "SELECT product_id, name, MAX(warranty_months) AS warranty_months FROM order_items "
        "WHERE order_id = ? GROUP BY product_id ORDER BY product_id", (order_id,))]


# ---------- read-only tools ----------
def lookup_order(order_id, email):
    with read() as conn:
        order, err = _verified_order(conn, order_id, email)
        if err:
            return err
        order["items"] = [dict(r) for r in conn.execute(
            "SELECT product_id, name, price, qty, warranty_months FROM order_items WHERE order_id = ?",
            (order["order_id"],))]
        return order
#intially we verify the order using the _verified_order function, 
# which checks if the order exists and 
# if the provided email matches the email associated with the order.
#and in the begining we separated order items 
# now in the variable orders we are adding order items 
# nothing but multiple products under same order_id

def list_customer_orders(email):
    customer = query_one("SELECT customer_id, name FROM customers WHERE email = ?", (email.strip(),))
    if not customer:
        return {"error": "No customer with that email."}
    orders = query("SELECT order_id, order_date AS date, status, total FROM orders "
                   "WHERE customer_id = ? ORDER BY order_date DESC LIMIT 10", (customer["customer_id"],))
    return {"customer": customer["name"], "orders": orders}

#here we are fetching customer details based on the provided email address. 
# and returnig name of customer and the order detials as well


def search_policy(topic):
    text = (BASE / "policy.md").read_text()
    sections = re.split(r"\n(?=## )", text)
    words = set(re.findall(r"\w+", topic.lower()))
    scored = sorted(sections, key=lambda s: -len(words & set(re.findall(r"\w+", s.lower()))))
    return {"policy_sections": scored[:2]}
#scored = sorted(sections, key=lambda s: -len(words & set(re.findall(r"\w+", s.lower())))) 
# ranks the sections. For each section it builds the same kind of word set,
#  then counts how many words it shares with the query (words & ... is set intersection). 
# The minus sign flips the count so sorted puts the highest overlap first.


def check_refund_eligibility(order_id, email, reason="changed_mind", as_of=None):
    """reason: changed_mind | defective | not_delivered"""
    with read() as conn:
        order, err = _verified_order(conn, order_id, email)
    return err or _refund_decision(order, reason, as_of)


def check_warranty(order_id, email, product_id):
    """Informational: is this product still under warranty? (Does not file a claim.)"""
    with read() as conn:
        order, err = _verified_order(conn, order_id, email)
        if err:
            return err
        item = next((p for p in _distinct_products(conn, order["order_id"]) if p["product_id"] == product_id), None)
    if not item:
        return {"error": f"Product {product_id} is not in this order."}
    ok, code, explanation = _warranty_decision(order, item, date.today())
    return {"product": item["name"], "warranty_months": item["warranty_months"], "in_warranty": ok,
            "reason_code": code, "explanation": explanation}


# ---------- action tools (each is one atomic transaction) ----------
def issue_refund(order_id, email, amount, as_of=None, ticket_id=None):
    already = {"error": "A refund has already been issued for this order.", "reason_code": "already_refunded"}
    with transaction() as conn:
        order, err = _verified_order(conn, order_id, email)
        if err:
            return err
        decision = _refund_decision(order, as_of=as_of)
        if decision["reason_code"] == "already_refunded":
            return already
        if not decision["eligible"] or decision["requires_human"]:
            return {"error": "Refund not permitted automatically.", "details": decision["explanation"]}
        if abs(amount - decision["amount"]) > 0.01:
            return {"error": f"Amount must equal order total {decision['amount']}."}

        try:   # UNIQUE(order_id): a second refund for the same order is rejected by the database
            conn.execute("INSERT INTO refunds (order_id, amount, ticket_id, created_at) VALUES (?, ?, ?, ?)",
                         (order["order_id"], amount, ticket_id, _now()))
        except sqlite3.IntegrityError:
            return already
        updated = conn.execute("UPDATE orders SET payment_status = 'refunded', status = 'returned' "
                               "WHERE order_id = ? AND payment_status = 'paid'", (order["order_id"],)).rowcount
        if updated != 1:
            raise RuntimeError("Order changed during refund")       # rolls back the whole transaction
        _link_ticket(conn, ticket_id, order)
        _close_ticket(conn, ticket_id, "closed", f"Refund of ${amount:.2f} issued")
    return {"success": True, "order_id": order["order_id"], "amount": amount, "ticket_id": ticket_id,
            "message": "Refund issued to original payment method in 5-7 business days."}
#the checks performed in the issue_refund are:
#1. Verify the order using _verified_order function.
#2.

def cancel_order(order_id, email, ticket_id=None):
    with transaction() as conn:
        order, err = _verified_order(conn, order_id, email)
        if err:
            return err
        status = order["status"]
        if status == "cancelled":
            return {"error": "This order is already cancelled and cannot be cancelled again.",
                    "reason_code": "already_cancelled", "status": status}
        if status in ("shipped", "delivered", "returned"):
            return {"error": f"Orders that are {status} cannot be cancelled.",
                    "reason_code": "not_cancellable", "status": status}
        if order["payment_status"] == "failed":      # nothing was charged, so there is nothing to undo
            _link_ticket(conn, ticket_id, order)
            _close_ticket(conn, ticket_id, "closed", "Payment failed; no cancellation needed")
            return {"no_action_needed": True, "reason_code": "payment_failed", "ticket_id": ticket_id,
                    "message": "The payment for this order failed, so no cancellation is necessary."}
        has_refund = conn.execute("SELECT 1 FROM refunds WHERE order_id = ?", (order["order_id"],)).fetchone()
        if has_refund or order["payment_status"] == "refunded":
            return {"error": "This order already has a refund, so it cannot be cancelled.",
                    "reason_code": "already_refunded", "status": status}

        # Only changes the row if it is STILL processing, so two requests can't both cancel it.
        # A paid order is marked refunded, as in the dataset (cancelled orders are refunded).
        updated = conn.execute(
            "UPDATE orders SET status = 'cancelled', "
            "payment_status = CASE WHEN payment_status = 'paid' THEN 'refunded' ELSE payment_status END "
            "WHERE order_id = ? AND status = 'processing'", (order["order_id"],)).rowcount
        if updated != 1:
            raise RuntimeError("Order changed during cancellation")
        conn.execute("INSERT INTO cancellations (order_id, ticket_id, created_at) VALUES (?, ?, ?)",
                     (order["order_id"], ticket_id, _now()))
        _link_ticket(conn, ticket_id, order)
        _close_ticket(conn, ticket_id, "cancelled", "Order cancelled while processing")
    return {"success": True, "order_id": order["order_id"], "status": "cancelled", "ticket_id": ticket_id}


def claim_warranty(order_id, email, product_id=None, ticket_id=None, as_of=None):
    """File a warranty claim for one product of a delivered order, using that product's warranty period."""
    with transaction() as conn:
        order, err = _verified_order(conn, order_id, email)
        if err:
            return err
        if order["status"] != "delivered":
            return {"error": f"A warranty claim requires a delivered order (this order is {order['status']}).",
                    "reason_code": "not_delivered"}

        products = _distinct_products(conn, order["order_id"])
        if product_id is None and len(products) == 1:
            product_id = products[0]["product_id"]
        if product_id is None:
            return {"error": "This order has several products; say which product the claim is for.",
                    "reason_code": "product_required", "products": products}
        item = next((p for p in products if p["product_id"] == product_id), None)
        if item is None:
            return {"error": f"Product {product_id} is not in this order.", "reason_code": "product_not_in_order"}

        already = {"error": f"A warranty claim has already been filed for {item['name']} in this order.",
                   "reason_code": "already_claimed"}
        if conn.execute("SELECT 1 FROM warranty_claims WHERE order_id = ? AND product_id = ?",
                        (order["order_id"], product_id)).fetchone():
            return already
        ok, code, explanation = _warranty_decision(order, item, _as_date(as_of))
        if not ok:
            return {"error": explanation, "reason_code": code}

        try:   # UNIQUE(order_id, product_id): the database rejects a second claim for the same product
            conn.execute("INSERT INTO warranty_claims (order_id, product_id, ticket_id, created_at) "
                         "VALUES (?, ?, ?, ?)", (order["order_id"], product_id, ticket_id, _now()))
        except sqlite3.IntegrityError:
            return already
        conn.execute("UPDATE orders SET warranty_status = 'claimed' WHERE order_id = ?", (order["order_id"],))

        priority = "medium"
        if ticket_id:
            row = conn.execute("SELECT priority FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone()
            priority = row["priority"] if row else priority
        _add_escalation(conn, f"Valid warranty claim for {item['name']} ({product_id}) in order "
                              f"{order['order_id']}; call the customer.",
                        f"{explanation} Follow up by phone.", priority, ticket_id)
        _link_ticket(conn, ticket_id, order)
        _close_ticket(conn, ticket_id, "closed", f"Warranty claim filed for {item['name']}; support call arranged")
    return {"success": True, "order_id": order["order_id"], "product_id": product_id, "ticket_id": ticket_id,
            "message": "Claim is valid. A support agent will call the customer; "
                       "the amount is credited after the call."}


def add_feedback(order_id, rating, feedback="", ticket_id=None):
    """Save feedback for an order, unless it is still shipped or processing."""
    if  not order_id.strip():
        return {"error": "An order ID is required."}
    if  isinstance(rating, int) and not 1 <= rating <= 5:
        return {"error": "Rating must be a whole number from 1 to 5."}
    if feedback is not None and not isinstance(feedback, str):
        return {"error": "Feedback must be text."}

    with transaction() as conn:
        order = conn.execute(
            "SELECT o.order_id, o.status  FROM orders o WHERE o.order_id = ?",
            (order_id.strip().upper(),)).fetchone()
        if order is None:
            return {"error": f"Order {order_id} not found."}
        if order["status"] in ("shipped", "processing"):
            return {"error": f"Feedback cannot be submitted for an order that is {order['status']}.",
                    "status": order["status"]}
        if ticket_id and conn.execute(
                "SELECT 1 FROM tickets WHERE ticket_id = ?", (ticket_id,)).fetchone() is None:
            return {"error": f"Ticket {ticket_id} not found."}

        conn.execute("INSERT INTO feedback (order_id, rating, feedback, created_at) "
                     "VALUES (?, ?, ?, ?)",
                     (order["order_id"], rating, feedback or None, _now()))
        if ticket_id:
            _link_ticket(conn, ticket_id, dict(order))
            _close_ticket(conn, ticket_id, resolution=f"Feedback submitted for order {order['order_id']}")
    return {"success": True, "order_id": order["order_id"], "status": order["status"],
            "rating": rating, "ticket_id": ticket_id}


def escalate_to_human(summary, reason, priority="medium", ticket_id=None):
    with transaction() as conn:
        handoff = _add_escalation(conn, summary, reason, priority, ticket_id)
    return {"success": True, "handoff_id": handoff, "message": "A human agent will follow up within 24 hours."}


def resolve_ticket(resolution, ticket_id=None):
    """Close the conversation's ticket when the issue was solved without a refund/cancel/claim."""
    if not ticket_id:
        return {"error": "No ticket is attached to this conversation."}
    return close_ticket(ticket_id, "closed", resolution)


# ---------- what the model sees ----------
# ticket_id and as_of are NOT in these schemas: run_tool fills them in so the model can't get them wrong.
TOOLS = {f.__name__: f for f in [lookup_order, list_customer_orders, search_policy, check_refund_eligibility,
                                 issue_refund, cancel_order, check_warranty, claim_warranty,
                                 escalate_to_human, resolve_ticket, add_feedback]}
TICKET_TOOLS = {"issue_refund", "cancel_order", "claim_warranty", "escalate_to_human",
                "resolve_ticket", "add_feedback"}
HIDDEN_ARGS = {"ticket_id", "as_of"}

_EMAIL = {"type": "string", "description": "Customer's email address, used to verify identity"}
_ORDER = {"type": "string", "description": "Order ID like ORD-10042"}

TOOL_SCHEMAS = [
    {"name": "lookup_order", "description": "Get order details (status, items, delivery, payment). Requires matching email.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER, "email": _EMAIL}, "required": ["order_id", "email"]}},
    {"name": "list_customer_orders", "description": "List a customer's recent orders when they don't know the order ID.",
     "input_schema": {"type": "object", "properties": {"email": _EMAIL}, "required": ["email"]}},
    {"name": "search_policy", "description": "Look up ShopEase policy (refunds, delivery, warranty, payments, escalation). Use before answering policy questions.",
     "input_schema": {"type": "object", "properties": {"topic": {"type": "string"}}, "required": ["topic"]}},
    {"name": "check_refund_eligibility", "description": "Check whether an order qualifies for refund and whether a human must approve.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER, "email": _EMAIL,
                      "reason": {"type": "string", "enum": ["changed_mind", "defective", "not_delivered"]}},
                      "required": ["order_id", "email"]}},
    {"name": "issue_refund", "description": "Issue a full refund and close the ticket. Only works if eligible and under the auto-approval limit. Call check_refund_eligibility first. A refund can only be issued once per order.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER, "email": _EMAIL, "amount": {"type": "number"}},
                      "required": ["order_id", "email", "amount"]}},
    {"name": "cancel_order", "description": "Cancel an order only while its status is processing, and mark the ticket cancelled. Shipped and delivered orders cannot be cancelled.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER, "email": _EMAIL},
                      "required": ["order_id", "email"]}},
    {"name": "check_warranty", "description": "Check whether one product in an order is still under its own warranty period. Informational only; does not file a claim.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER, "email": _EMAIL,
                      "product_id": {"type": "string", "description": "e.g. P07"}}, "required": ["order_id", "email", "product_id"]}},
    {"name": "claim_warranty", "description": "File a warranty claim for one product of a delivered order, valid while that product is inside its own warranty period, and close the ticket. One claim per product. If the order has several products, product_id is required.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER, "email": _EMAIL,
                      "product_id": {"type": "string", "description": "e.g. P07; required when the order has several products"}},
                      "required": ["order_id", "email"]}},
    {"name": "escalate_to_human", "description": "Hand the case to a human agent with a clear summary. The ticket stays open.",
     "input_schema": {"type": "object", "properties": {"summary": {"type": "string"}, "reason": {"type": "string"},
                      "priority": {"type": "string", "enum": ["low", "medium", "high"]}},
                      "required": ["summary", "reason"]}},
    {"name": "resolve_ticket", "description": "Close this conversation's ticket once the customer's issue is fully answered without a refund, cancellation or warranty claim. Not for escalated cases.",
     "input_schema": {"type": "object", "properties": {"resolution": {"type": "string", "description": "One-line summary of how it was resolved"}},
                      "required": ["resolution"]}},
    {
"name": "add_feedback", "description": "Save feedback for an order, unless it is still shipped or processing. A rating from 1 to 5 is required.",
     "input_schema": {"type": "object", "properties": {"order_id": _ORDER,
                      "rating": {"type": "integer", "minimum": 1, "maximum": 5},
                      "feedback": {"type": "string", "description": "Optional text feedback"}},
                      "required": ["order_id", "rating"]}
    }
]


def run_tool(name, args, ticket_id=None):
    """Run a model-requested tool. The conversation's ticket is attached by us, not by the model."""
    fn = TOOLS.get(name)
    if not fn:
        return {"error": f"Unknown tool {name}"}
    args = {k: v for k, v in args.items() if k not in HIDDEN_ARGS}
    if name in TICKET_TOOLS:
        args["ticket_id"] = ticket_id
    try:
        return fn(**args)
    except TypeError as e:
        return {"error": f"Bad arguments: {e}"}
    except sqlite3.OperationalError:
        return {"error": "The system is busy right now. Please try again in a moment."}