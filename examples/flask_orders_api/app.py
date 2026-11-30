"""Flask + SQLite + Bearer Auth service with a hand-maintained OpenAPI spec."""
from __future__ import annotations

import os
import sqlite3
from functools import wraps
from typing import Callable

from flask import Flask, g, jsonify, request

app = Flask(__name__)

DB_PATH = os.environ.get("ORDERS_DB", "orders.db")
API_TOKEN = os.environ.get("API_TOKEN", "dev-secret-token")
MAX_SQLITE_INT = (1 << 63) - 1


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(_exc) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def require_bearer(fn: Callable):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {API_TOKEN}":
            return jsonify({"detail": "unauthorized"}), 401
        return fn(*args, **kwargs)

    return wrapper


@app.get("/health")
def health():
    return jsonify({"status": "ok"}), 200


@app.get("/orders")
@require_bearer
def list_orders():
    rows = get_db().execute("SELECT id, item, quantity, status FROM orders ORDER BY id").fetchall()
    return jsonify([dict(r) for r in rows]), 200


@app.post("/orders")
@require_bearer
def create_order():
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"detail": "invalid order payload"}), 400
    item = payload.get("item")
    quantity = payload.get("quantity")
    if (
        not isinstance(item, str)
        or not item.strip()
        or isinstance(quantity, bool)
        or not isinstance(quantity, int)
        or quantity < 1
        or quantity > MAX_SQLITE_INT
    ):
        return jsonify({"detail": "invalid order payload"}), 400
    db = get_db()
    cur = db.execute(
        "INSERT INTO orders (item, quantity, status) VALUES (?, ?, ?)",
        (item.strip(), quantity, "pending"),
    )
    db.commit()
    row = db.execute("SELECT id, item, quantity, status FROM orders WHERE id = ?", (cur.lastrowid,)).fetchone()
    return jsonify(dict(row)), 201


@app.get("/orders/<int:order_id>")
@require_bearer
def get_order(order_id: int):
    if order_id < 1 or order_id > MAX_SQLITE_INT:
        return jsonify({"detail": "order not found"}), 404
    row = get_db().execute("SELECT id, item, quantity, status FROM orders WHERE id = ?", (order_id,)).fetchone()
    if row is None:
        return jsonify({"detail": "order not found"}), 404
    return jsonify(dict(row)), 200


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8000)
