from fastapi.testclient import TestClient

from app.main import _DB, app

client = TestClient(app)


def setup_function():
    _DB.clear()


def test_create_and_get():
    r = client.post("/items", json={"name": "pen", "price": 1.5})
    assert r.status_code == 201
    item_id = r.json()["id"]
    assert client.get(f"/items/{item_id}").json()["name"] == "pen"


def test_missing_item():
    assert client.get("/items/999").status_code == 404
