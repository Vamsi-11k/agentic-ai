"""ShopAssist - simple Streamlit UI.   Run:  streamlit run app.py
Enter a ticket ID (e.g. T00042) to resolve it, or just chat. Type 0 to start over."""
import re

import streamlit as st

import agent
import tools
from db import query_one

st.title("ShopAssist")
st.caption("Enter a ticket ID like T00042 to resolve it, or just chat. "
           "Every chat is logged as a ticket. Type 0 to start over.")

st.session_state.setdefault("shown", [])                    # messages displayed on screen
st.session_state.setdefault("session", agent.ChatSession())  # chat conversation + its ticket


def snapshot(ticket_id):
    """Current ticket status and its order, read fresh from the database."""
    ticket = tools.get_ticket(ticket_id)
    if "error" in ticket:
        return None, None
    order = query_one("SELECT * FROM orders WHERE order_id = ?", (ticket["order_id"],))
    return ticket["status"], order


def handle_ticket(ticket_id):
    before_ticket, before_order = snapshot(ticket_id)
    reply = agent.ticket_reply(ticket_id)
    after_ticket, after_order = snapshot(ticket_id)
    if before_ticket is None:
        return reply
    lines = [f"**Ticket {ticket_id}:** {before_ticket} → {after_ticket}"]
    if before_order and after_order:
        lines += [
            f"**Order {after_order['order_id']}:** {before_order['status']} → {after_order['status']}",
            f"**Payment:** {before_order['payment_status']} → {after_order['payment_status']}",
            f"**Warranty:** {before_order['warranty_status']} → {after_order['warranty_status']}",
        ]
    return "\n\n".join(lines) + "\n\n---\n\n" + reply


for m in st.session_state.shown:
    with st.chat_message(m["role"]):
        st.markdown(m["content"].replace("$", "\\$"))
#tihs jsut displays the content on frontend chat screen
if text := st.chat_input("Ticket ID or message"):
    text = text.strip()
    if text == "0":
        st.session_state.shown, st.session_state.session = [], agent.ChatSession()
        st.rerun()
    st.session_state.shown.append({"role": "user", "content": text})
    with st.spinner("Working..."):
        try:
            if re.fullmatch(r"T\d+", text, re.I): #re.I is used to ignore case
                reply = handle_ticket(text.upper()) #converting if t is there in text we convert it to T
            else:
                reply = st.session_state.session.send(text)
        except Exception as e:  # e.g. missing API key
            reply = f"Something went wrong: {e}"
    st.session_state.shown.append({"role": "assistant", "content": reply})
    st.rerun()
