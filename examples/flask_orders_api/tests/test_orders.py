import pytest

from app import app
from seed import seed


@pytest.fixture(autouse=True)
def _temp_db(tmp_path, monkeypatch):
    db_file = str(tmp_path / "orders.db")
    monkeypatch.setattr("app.DB_PATH", db_file)
    monkeypatch.setattr("app.API_TOKEN", "dev-secret-token")
    seed(db_file)


def test_health():
    r = app.test_client().get("/health")
    assert r.status_code == 200
    assert r.get_json() == {"status": "ok"}


def test_orders_requires_bearer_token():
    r = app.test_client().get("/orders")
    assert r.status_code == 401


def test_list_orders_authenticated():
    r = app.test_client().get("/orders", headers={"Authorization": "Bearer dev-secret-token"})
    assert r.status_code == 200
    assert len(r.get_json()) == 1


def test_create_and_get_order_and_validation_edges():
    hdrs = {"Authorization": "Bearer dev-secret-token"}
    client = app.test_client()

    created = client.post("/orders", json={"item": "mouse", "quantity": 2}, headers=hdrs)
    assert created.status_code == 201
    order = created.get_json()
    assert order["item"] == "mouse" and order["quantity"] == 2

    fetched = client.get(f"/orders/{order['id']}", headers=hdrs)
    assert fetched.status_code == 200
    assert fetched.get_json() == order

    # Fuzzing edge cases must return 400/404, never 500
    assert client.post("/orders", json=["not-an-object"], headers=hdrs).status_code == 400
    assert client.post("/orders", json={"item": "pen", "quantity": True}, headers=hdrs).status_code == 400
    assert client.post("/orders", json={"item": "pen", "quantity": 2**63}, headers=hdrs).status_code == 400
    assert client.get("/orders/999", headers=hdrs).status_code == 404
    assert client.get(f"/orders/{2**63}", headers=hdrs).status_code == 404
