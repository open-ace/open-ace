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
    # Issue #3533: no inline key in the body -> original key_id path unchanged.
    assert service.fetch_upstream_models.call_args.kwargs["key_id"] == 5
    assert service.fetch_upstream_models.call_args.kwargs["inline"] is None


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


def test_fetch_models_route_with_default_resolver_returns_200(auth_client, monkeypatch):
    """Issue #3523: the route must return 200 (not 500) with the default resolver."""
    import socket

    from app.modules.workspace.api_key_proxy import APIKeyProxyService
    from tests.unit._dns_resolver_stub import make_resolver

    real_service = APIKeyProxyService.__new__(APIKeyProxyService)
    real_service.get_key_by_id_with_decrypted_key = MagicMock(
        return_value={
            "id": 5,
            "provider": "openai",
            "api_key": "secret-not-returned",
            "base_url": "https://api.openai.com",
        }
    )

    monkeypatch.setattr(socket, "getaddrinfo", make_resolver("93.184.216.34"))

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": [{"id": "m1", "name": "Model 1"}]}

    with (
        patch("app.routes.api_keys.get_api_key_proxy_service", return_value=real_service),
        patch("app.utils.outbound_url_guard.safe_request", return_value=resp),
    ):
        response = auth_client.post("/api/api-keys/5/models", json={"tenant_id": 1})

    assert response.status_code == 200
    payload = response.get_json()
    assert payload["success"] is True
    assert payload["data"]["ok"] is True
    assert payload["data"]["models"] == [{"id": "m1", "name": "Model 1"}]


# Issue #3533: inline (unsaved) key contracts.
def test_inline_models_route_without_key_id(auth_client):
    service = MagicMock()
    service.fetch_upstream_models.return_value = {
        "ok": True,
        "models": [{"id": "m1", "name": "Model 1"}],
    }
    with patch("app.routes.api_keys.get_api_key_proxy_service", return_value=service):
        response = auth_client.post(
            "/api/api-keys/models",
            json={
                "tenant_id": 1,
                "api_key": "inline-secret",
                "base_url": "https://example.com/paas/v4",
                "provider": "openai",
            },
        )

    assert response.status_code == 200
    assert response.get_json()["data"]["models"] == [{"id": "m1", "name": "Model 1"}]
    kwargs = service.fetch_upstream_models.call_args.kwargs
    assert kwargs["key_id"] == 0
    assert kwargs["inline"] == {
        "api_key": "inline-secret",
        "base_url": "https://example.com/paas/v4",
        "provider": "openai",
    }
    assert "inline-secret" not in response.get_data(as_text=True)


def test_inline_body_on_saved_key_route_takes_precedence(auth_client):
    service = MagicMock()
    service.fetch_upstream_models.return_value = {"ok": True, "models": []}
    with patch("app.routes.api_keys.get_api_key_proxy_service", return_value=service):
        response = auth_client.post(
            "/api/api-keys/5/models",
            json={"tenant_id": 1, "api_key": "new-key", "base_url": "", "provider": "openai"},
        )

    assert response.status_code == 200
    kwargs = service.fetch_upstream_models.call_args.kwargs
    assert kwargs["key_id"] == 5
    assert kwargs["inline"]["api_key"] == "new-key"


def test_non_string_body_values_are_ignored(auth_client):
    service = MagicMock()
    service.fetch_upstream_models.return_value = {"ok": True, "models": []}
    with patch("app.routes.api_keys.get_api_key_proxy_service", return_value=service):
        response = auth_client.post(
            "/api/api-keys/models",
            json={"tenant_id": 1, "api_key": 123, "base_url": None, "provider": []},
        )

    assert response.status_code == 200
    assert service.fetch_upstream_models.call_args.kwargs["inline"] is None


def test_non_dict_json_body_does_not_500(auth_client):
    """Issue #3533: a JSON array body must be rejected cleanly, not 500."""
    service = MagicMock()
    service.fetch_upstream_models.return_value = {"ok": True, "models": []}
    with patch("app.routes.api_keys.get_api_key_proxy_service", return_value=service):
        response = auth_client.post("/api/api-keys/models", json=[1, 2, 3])

    # The admin decorator validates the body shape and returns 400 before the
    # route runs; the route's own isinstance guard keeps it safe regardless.
    assert response.status_code == 400
    service.fetch_upstream_models.assert_not_called()
