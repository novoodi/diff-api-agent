"""Initialize the SQLite schema and seed a sample order before starting the server."""
from __future__ import annotations

import os
import sqlite3

DB_PATH = os.environ.get("ORDERS_DB", "orders.db")


def seed(db_path: str = DB_PATH) -> None:
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                item TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                status TEXT NOT NULL
            )
            """
        )
        count = conn.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
        if count == 0:
            conn.execute(
                "INSERT INTO orders (item, quantity, status) VALUES (?, ?, ?)",
                ("keyboard", 1, "pending"),
            )
        conn.commit()


if __name__ == "__main__":
    seed()
    print(f"Seeded {DB_PATH}")
