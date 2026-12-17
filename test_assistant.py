"""End-to-end test for the ShopAssist feedback ticket workflow."""

from datetime import datetime, timezone

from agent import format_turn_output, run_ticket_turn
from db import init_db, query, transaction

TEST_ORDER_ID = "ORD-10001"
TEST_CUSTOMER = "Lucas Smith"
TEST_EMAIL = "lucas.smith62@example.com"


def setup_test_order():
    """Ensure a clean delivered test order and fresh ticket numbering for repeatable runs."""
    init_db()
    now = datetime.now(timezone.utc).isoformat()
    with transaction() as conn:
        conn.execute("DELETE FROM feedback WHERE order_id = ?", (TEST_ORDER_ID,))
        conn.execute("DELETE FROM tickets WHERE email = ?", (TEST_EMAIL,))
        remaining = conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0]
        if remaining == 0:
            conn.execute("DELETE FROM sqlite_sequence WHERE name = 'tickets'")
        conn.execute(
            """
            INSERT OR REPLACE INTO orders (order_id, customer_name, email, status, total_amount, created_at)
            VALUES (?, ?, ?, 'delivered', 89.99, ?)
            """,
            (TEST_ORDER_ID, TEST_CUSTOMER, TEST_EMAIL, now),
        )


def main():
    setup_test_order()
    print(f"Test order: {TEST_ORDER_ID}")
    print(f"Customer email: {TEST_EMAIL}")

    print("\n--- TEST 1: Missing information ---")
    turn1 = run_ticket_turn(TEST_EMAIL, "I want to leave feedback for my recent order.")
    print(format_turn_output(turn1))
    assert turn1["ticket_status"] == "open", f"Expected open ticket, got {turn1['ticket_status']}"
    assert len(turn1["tool_calls"]) == 0, "Expected no tool calls when info is missing"

    print("\n--- TEST 2: Valid feedback ---")
    turn2 = run_ticket_turn(
        TEST_EMAIL,
        f"I'd like to rate order {TEST_ORDER_ID} 5 stars. Comment: Great service.",
    )
    print(format_turn_output(turn2))
    assert turn2["ticket_status"] == "closed", f"Expected closed ticket, got {turn2['ticket_status']}"
    assert len(turn2["tool_calls"]) == 1
    assert turn2["tool_calls"][0]["result"].get("success") is True

    saved = query("SELECT * FROM feedback WHERE order_id = ?", (TEST_ORDER_ID,))
    assert len(saved) == 1 and saved[0]["rating"] == 5 and saved[0]["feedback"] == "Great service."
    print("\nALL ASSISTANT TESTS PASSED")


if __name__ == "__main__":
    main()
