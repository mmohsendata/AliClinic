import pytest
from werkzeug.security import generate_password_hash

from app import create_app


@pytest.fixture
def app(tmp_path):
    return create_app({"TESTING": True, "SECRET_KEY": "test-key-not-for-production",
                       "DATA_FILE": str(tmp_path / "store.json"), "WTF_CSRF_ENABLED": False,
                       "ALLOW_INSECURE_WEBHOOKS": True})


@pytest.fixture
def make_user(app):
    store = app.extensions["json_store"]

    def make(username, role, password="long-test-password"):
        user = {"id": f"id-{username}", "username": username, "role": role, "active": True,
                "password_hash": generate_password_hash(password), "must_change_password": False,
                "approval_status": "approved", "display_name": username, "org_id": None}
        store.update(lambda data: data["users"].append(user))
        return user
    return make


@pytest.fixture
def login(app):
    def do(username, password="long-test-password"):
        client = app.test_client()
        response = client.post("/login", data={"username": username, "password": password})
        assert response.status_code == 302
        return client
    return do
