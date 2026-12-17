"""ShopAssist: a customer-support agent built on Groq's hosted models.

Setup:
    pip install -r requirements.txt
    python generate_data.py                  # creates shopease.db
    put your key in a .env file next to this script:  GROQ_API_KEY=gsk_...
    (get a key at https://console.groq.com/keys)
Usage:
    python agent.py                 # interactive chat (every chat is logged as a ticket)
    python agent.py --ticket T00042 # auto-process one ticket from the data
Override the model:  SHOPASSIST_MODEL=openai/gpt-oss-20b python agent.py
"""
import argparse # This module helps us parse the arguments passedd via command-line when we run the script.

import json
import os
from datetime import date
from pathlib import Path

from dotenv import load_dotenv
from groq import Groq

from tools import (TOOL_SCHEMAS, lookup_order, cancel_order, check_refund_eligibility, claim_warranty,
                   close_ticket, create_ticket, escalate_to_human, get_customer_email, get_ticket,
                   issue_refund, run_tool)

load_dotenv(Path(__file__).with_name(".env"))
MODEL ="openai/gpt-oss-120b"
MAX_STEPS = 8 #the agent loop iterates up to this many times before giving up and escalating to a human agent.

SYSTEM  = """You are ShopAssist, the customer
 support agent for ShopEase, an online electronics store.

Rules:
- Be concise, warm and professional.
- Ask for the customer's email and order ID if you don't have them. Never reveal order details without a matching email.
- Always use tools for facts about orders, refunds and warranty. Never guess or invent order data, policy or tracking info.
- Call search_policy before answering policy questions.
- For refunds: call check_refund_eligibility first, then issue_refund only if eligible and requires_human is false.
- Cancel orders only when their verified status is processing; shipped and delivered orders cannot be cancelled.
- For warranty claims use claim_warranty (ask which product if the order has several). Each product's own warranty period applies.
- Each order allows one refund and one cancellation, and each product one warranty claim; if a tool says it was already done
  or is not allowed, tell the customer why and do not retry.
- issue_refund, cancel_order and claim_warranty close the customer's ticket themselves. If you answer a question without
  needing any of them, call resolve_ticket once the issue is fully answered.
- Escalate with escalate_to_human when: the tool says requires_human, a double charge or fraud is reported,
  the customer is abusive or threatens legal action, asks for a human, or the policy doesn't clearly cover the case.
- Never ask for or repeat card numbers or passwords.
- For order feedback, collect the order ID and a whole-number rating from 1 to 5,
  and an optional written comment. Use the add_feedback tool to save it. Do not say feedback was saved
  unless the tool returns success; explain any error returned by the tool.
- After taking an action, tell the customer exactly what you did and what happens next."""

# Groq uses the OpenAI-style tool format, so convert our schemas once.
GROQ_TOOLS = [
    {"type": "function",
     "function": {"name": t["name"], "description": t["description"], "parameters": t["input_schema"]}}
    for t in TOOL_SCHEMAS
]



_CLIENT = None


def _client():
    """Create the Groq client on first use so a missing key gives a clear message."""
    global _CLIENT
    if _CLIENT is None:
        key = os.getenv("GROQ_API_KEY") or os.getenv("groq_api_key")
        if not key:
            raise RuntimeError("GROQ_API_KEY not found. Add the line GROQ_API_KEY=gsk_... to the .env file "
                               "next to agent.py (create a key at https://console.groq.com/keys).")
        _CLIENT = Groq(api_key=key)
    return _CLIENT


def run_turn(messages, ticket_id=None):
    """Run the tool-use loop until the model gives a final text answer."""
    system = SYSTEM
    if ticket_id:
        system += (f"\n\nThis conversation is logged as ticket {ticket_id}. The system attaches it to your tool calls automatically, so never ask the customer for it.")
    for _ in range(MAX_STEPS):
        resp = _client().chat.completions.create(
            model=MODEL, 
            messages=[{"role": "system", "content": system}] + messages,
              #we add messages to the system prompt so the model sees the conversation history.
            tools=GROQ_TOOLS, tool_choice="auto", temperature=0.2)
        msg = resp.choices[0].message
#         msg = {
#     "role": "assistant",
#     "content":  something returned by the model,
#     "tool_calls": [
#         {
#             "id": "call_123",
#             "type": "function",
#             "function": {
#                 "name": "get_order_status",
#                 "arguments": '{"order_id": "12345"}'
#             }
#         }
#     ]
# }
        entry = {"role": "assistant", "content": msg.content or ""}
        if msg.tool_calls:
            entry["tool_calls"] = [
                {"id": c.id, "type": "function",
                 "function": {"name": c.function.name, "arguments": c.function.arguments}}
                for c in msg.tool_calls] #holds list of tool calls reqquested by the model 
        messages.append(entry) #adding the model's response to the conversation history
        if not msg.tool_calls:
            return msg.content
        for call in msg.tool_calls:
            try:
                args = json.loads(call.function.arguments or "{}")
            except json.JSONDecodeError:
                args = {}
            out = run_tool(call.function.name, args, ticket_id)
            print(f"  [tool] {call.function.name}({json.dumps(args)}) -> {json.dumps(out)[:150]}")
            messages.append({"role": "tool", "tool_call_id": call.id, "content": json.dumps(out)}) 
            #adding the tool's output to the conversation history

    if ticket_id:
        escalate_to_human("The agent could not finish this request.", "Agent step limit reached.",
                          ticket_id=ticket_id)
    return "I'm having trouble finishing this, so I'm handing you to a human agent."


# ---------- chat: every conversation is a ticket ----------
class ChatSession:
    """One customer conversation. It logs a ticket, and tells the customer its number and when it closes."""

    def __init__(self):
        self.messages = []
        self.ticket_id = None #stores ticket id returned by create_ticket when the first message is sent. It is used to attach all tool calls to the ticket.

    def _has_open_ticket(self):
        return self.ticket_id is not None and get_ticket(self.ticket_id)["status"] == "open"

    def send(self, text):
        intro = ""
        if not self._has_open_ticket():          # first message, or the last issue was already closed
            self.ticket_id = create_ticket(text)["ticket_id"]
            intro = f"I've logged ticket {self.ticket_id} for your issue.\n\n"

        self.messages.append({"role": "user", "content": text})
        reply = run_turn(self.messages, self.ticket_id)

        status = get_ticket(self.ticket_id)["status"]
        if status != "open":
            reply += f"\n\nYour ticket {self.ticket_id} is now {status}."
        return intro + reply


def chat():
    session = ChatSession() #we are defining a object of Chatsession class
    print(f"ShopAssist ready (model: {MODEL}). Type 0 (or 'quit') to exit.\n")
    try:
        while (user := input("You: ").strip()).lower() not in ("0", "quit", "exit"):
            if user:
                print(f"\nShopAssist: {session.send(user)}\n")
    except (KeyboardInterrupt, EOFError):
        pass
    print("\nGoodbye!")


# ---------- tickets from the data: routine categories are handled by code, the rest by the model ----------
def _handle_refund(t, email):
    ticket_id, order_id, as_of = t["ticket_id"], t["order_id"], t["created_at"]
    check = check_refund_eligibility(order_id, email, as_of=as_of)
    if "error" in check:
        return f"I couldn't verify refund eligibility: {check['error']} The ticket remains open."

    if check["requires_human"]:
        handoff = escalate_to_human(summary=f"Refund request for {order_id}: {check['explanation']}",
                                    reason=check["explanation"], priority=t["priority"], ticket_id=ticket_id)
        return f"This refund needs human review. {handoff['message']} The ticket remains open."

    if check["eligible"]:
        refund = issue_refund(order_id, email, check["amount"], as_of=as_of, ticket_id=ticket_id)
        if refund.get("success"):
            return (f"Your refund of ${refund['amount']:.2f} for order {order_id} has been issued to the "
                    "original payment method. It should arrive within 5-7 business days. "
                    "This ticket is now closed.")
        if refund.get("reason_code") != "already_refunded":
            return (f"I couldn't issue the refund: {refund.get('details', refund['error'])} "
                    "The ticket remains open.")
        check["reason_code"] = "already_refunded"    # another request refunded it first

    code = check["reason_code"]
    if code == "outside_return_window":
        close_ticket(ticket_id)
        return (f"I'm unable to issue a refund for order {order_id}: the request was made "
                f"{check['days_since_delivery']} days after delivery, outside the 30-day return window. "
                "This ticket is now closed.")
    if code == "already_refunded":
        close_ticket(ticket_id)
        return (f"Order {order_id} has already been refunded, so no additional refund was issued. "
                "This ticket is now closed.")
    if code in ("not_delivered", "payment_failed"):      # refunds are not possible / not applicable
        close_ticket(ticket_id)
        return f"I can't refund order {order_id}. {check['explanation']} This ticket is now closed."
    return f"I couldn't issue a refund for order {order_id}: {check['explanation']} The ticket remains open."


def _handle_cancellation(t, email):
    ticket_id, order_id = t["ticket_id"], t["order_id"]
    result = cancel_order(order_id, email, ticket_id=ticket_id)
    if result.get("success"):
        return (f"Order {order_id} was cancelled while it was still processing, and its payment is marked "
                "as refunded. The order and this ticket are now marked as cancelled.")
    if result.get("no_action_needed"):
        return f"{result['message']} This ticket is now closed."
    if result.get("reason_code") in ("already_cancelled", "not_cancellable", "already_refunded"):
        close_ticket(ticket_id)                     # a final answer: the order can't be cancelled
        return f"{result['error']} This ticket is now closed."
    return f"I couldn't cancel order {order_id}: {result.get('error', 'Unknown error.')} The ticket remains open."


def _handle_warranty(t, email):
    ticket_id, order_id = t["ticket_id"], t["order_id"]
    claim = claim_warranty(order_id, email, ticket_id=ticket_id, as_of=t["created_at"])
    if claim.get("success"):
        return ("Your warranty claim is valid. A support agent will call you; "
                "the refund amount will be credited after the call. This ticket is now closed.")
    if claim.get("reason_code") == "product_required":     # tickets don't say which product; a human asks
        handoff = escalate_to_human(
            summary=f"Warranty claim for order {order_id}, which has several products: confirm which one.",
            reason="The ticket does not say which product the claim is for.",
            priority=t["priority"], ticket_id=ticket_id)
        return f"Your order has several products, so a person needs to confirm which one. {handoff['message']}"
    if claim.get("reason_code") in ("already_claimed", "warranty_expired", "not_delivered"):
        close_ticket(ticket_id)                      # a final answer: the claim is rejected
        return f"{claim['error']} This ticket is now closed."
    return f"{claim['error']} The ticket remains open."


def _handle_delivery(t, email):
    ticket_id, order_id = t["ticket_id"], t["order_id"]
    order = lookup_order(order_id, email)
    if "error" in order:
        return f"I couldn't verify the order status: {order['error']} The ticket remains open."

    if order["status"] == "shipped":
        age = (date.fromisoformat(t["created_at"]) - date.fromisoformat(order["order_date"])).days
        if age > 10:
            handoff = escalate_to_human(
                summary=f"Delivery investigation needed for order {order_id}.",
                reason="Shipped order has had no movement for more than 10 days.",
                priority=t["priority"], ticket_id=ticket_id)
            return f"Your order is still in transit and appears delayed. {handoff['message']}"
        reply = f"Order {order_id} is in transit and is expected to arrive within the next few days."
    elif order["status"] == "delivered":
        reply = f"Order {order_id} was delivered on {order['delivered_date']}."
    elif order["status"] == "processing":
        reply = (f"Order {order_id} is being prepared and has not shipped yet. "
                 "Standard delivery usually takes 3-7 days after dispatch.")
    else:
        reply = f"Order {order_id} currently has status '{order['status']}'."

    close_ticket(ticket_id)
    return reply + " This ticket is now closed."


def _handle_with_model(t, email):
    prompt = (f"Ticket {t['ticket_id']} (priority {t['priority']}, category {t['category']}).\n"
              f"Customer email (verified via account login): {email}\n"
              f"Customer message: {t['message']}\n\n"
              "Resolve it if routine; otherwise escalate. Write the reply to send to the customer.")
    return run_turn([{"role": "user", "content": prompt}], ticket_id=t["ticket_id"])

def _handle_feedback(t):
    order_context = (f"Order ID: {t['order_id']}" if t["order_id"]
                     else "The order ID is not yet known.")
    prompt = (f"Ticket {t['ticket_id']} is an order feedback request.\n"
              f"{order_context}\n"
              f"Customer message: {t['message']}\n\n"
              "Use the add_feedback tool if the message gives a whole-number rating from 1 to 5. "
              "Include any written comment the customer provided. Do not invent a rating. "
              "Ask the customer for any missing order ID or valid rating and leave the ticket open. "
              "Do not ask for details that are already provided above.")
    return run_turn([{"role": "user", "content": prompt}], ticket_id=t["ticket_id"])

def ticket_reply(ticket_id):
    """Handle one ticket and return the reply text (used by the CLI and the web UI)."""
    t = get_ticket(ticket_id)
    if "error" in t:
        return t["error"]
    if t["status"] != "open":
        return f"Ticket {ticket_id} is already {t['status']}."

    email = get_customer_email(t["customer_id"])
    category = t["category"].lower()
    if category == "refund":
        return _handle_refund(t, email)
    if category in ("cancellation", "cancel", "cancel_order") or "cancel" in t["message"].lower():
        return _handle_cancellation(t, email)
    if category == "warranty":
        return _handle_warranty(t, email)
    if category in ("delivery", "order_status"):
        return _handle_delivery(t, email)
    if category == "feedback":
        return _handle_feedback(t)
    return _handle_with_model(t, email)


def process_ticket(ticket_id):
    print(f"\nShopAssist reply:\n{ticket_reply(ticket_id)}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser() #to read inputs of command line arguments
    ap.add_argument("--ticket")
    args = ap.parse_args()
    process_ticket(args.ticket) if args.ticket else chat()
