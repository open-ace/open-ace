"""Route contract tests for POST /api/api-keys/<id>/models (Issue #3510)."""

from unittest.mock import MagicMock, patch

import pytest
from flask import Flask

from app.routes.api_keys import api_keys_bp


@pytest.fixture
def client():
    app = Flask(__name__)
    app.register_blueprint(api_keys_bp, url_prefix="/api")
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret-key"
    return app.test_client()


class AuthClient:
    """Client that patches token extraction and user loading like other admin route tests."""

    def __init__(self, client):
        self._client = client

    def post(self, *args, **kwargs):
        with (
            patch("app.auth.decorators._extract_session_token", return_value="test-token"),
            patch(
                "app.auth.decorators._load_user_from_token",
                return_value={"id": 1, "role": "admin", "username": "test_admin"},
            ),
        ):
            return self._client.post(*args, **kwargs)


@pytest.fixture
def auth_client(client):
    return AuthClient(client)


def test_returns_models_payload(auth_client):
    service = MagicMock()
    service.fetch_upstream_models.return_value = {
        "ok": True,
        "supported": True,
        "models": [{"id": "m1", "name": "Model 1"}],
        "truncated": False,
    }
    with patch("app.routes.api_keys.get_api_key_proxy_service", return_value=service):
        response = auth_client.post("/api/api-keys/5/models", json={"tenant_id": 1})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["data"]["models"] == [{"id": "m1", "name": "Model 1"}]
    service.fetch_upstream_models.assert_called_once()


def test_unsupported_protocol_contract(auth_client):
    service = MagicMock()
    service.fetch_upstream_models.return_value = {
        "ok": False,
        "supported": False,
        "error_type": "unsupported_protocol",
        "message": "not supported",
    }
    with patch("app.routes.api_keys.get_api_key_proxy_service", return_value=service):
        response = auth_client.post("/api/api-keys/5/models", json={"tenant_id": 1})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is False
    assert payload["data"]["supported"] is False
