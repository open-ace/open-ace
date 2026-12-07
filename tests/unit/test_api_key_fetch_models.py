"""Unit tests for upstream model fetching (Issue #3510, #3523, #3533)."""

import socket
from ipaddress import IPv4Address
from unittest.mock import MagicMock, patch

import pytest

from app.modules.workspace.api_key_proxy import APIKeyProxyService, build_models_url
from app.utils import llm_proxy_url_validator
from tests.unit._dns_resolver_stub import make_resolver


@pytest.fixture
def service():
    instance = APIKeyProxyService.__new__(APIKeyProxyService)
    return instance


@pytest.fixture(autouse=True)
def _clean_llm_proxy_env(monkeypatch):
    """Keep allowlist env and DNS cache isolated for the #3523 regressions."""
    monkeypatch.delenv("OPENACE_LLM_PROXY_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("OPENACE_LLM_PROXY_TENANT_ALLOWLISTS", raising=False)
    llm_proxy_url_validator._DNS_CACHE.clear()
    yield
    llm_proxy_url_validator._DNS_CACHE.clear()


def _key_info(provider="openai", base_url="https://api.openai.com"):
    return {
        "id": 1,
        "provider": provider,
        "api_key": "secret-not-returned",
        "base_url": base_url,
    }


def test_not_found(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=None)
    result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["ok"] is False
    assert result["error_type"] == "not_found"


def test_invalid_key(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value={"api_key": None})
    result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["error_type"] == "invalid_key"


def test_unsupported_protocol(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info(provider="zai"))
    result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["ok"] is False
    assert result["supported"] is False
    assert result["error_type"] == "unsupported_protocol"


def _setup_request(mock_validate, mock_request, status=200, payload=None):
    mock_validate.return_value = MagicMock(allowed=True)
    resp = MagicMock()
    resp.status_code = status
    resp.json.return_value = payload or {"data": []}
    mock_request.return_value = resp
    return resp


def test_success_returns_whitelist_only(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(
            mock_validate,
            mock_request,
            payload={
                "data": [{"id": "gpt-4o", "name": "GPT-4o", "owned_by": "openai"}, {"id": "gpt-4o"}]
            },
        )
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)

    assert result["ok"] is True
    assert result["models"] == [{"id": "gpt-4o", "name": "GPT-4o"}]
    assert "secret-not-returned" not in str(result)
    assert mock_request.call_args.kwargs["method"] == "GET"
    assert mock_request.call_args.kwargs["url"].endswith("/v1/models")
    assert mock_request.call_args.kwargs["headers"]["Authorization"].startswith("Bearer ")
    assert mock_validate.call_args.args[2] == "api-key-models"


def test_base_url_with_v1_suffix(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(
        return_value=_key_info(base_url="https://example.com/v1")
    )
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request)
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["ok"] is True
    assert mock_request.call_args.kwargs["url"] == "https://example.com/v1/models"


# Issue #3533: versioned base URLs and inline (unsaved) key support.
@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (None, "https://api.openai.com/v1/models"),
        ("https://example.com", "https://example.com/v1/models"),
        ("https://example.com/", "https://example.com/v1/models"),
        ("https://example.com/v1", "https://example.com/v1/models"),
        ("https://example.com/v2", "https://example.com/v2/models"),
        ("https://example.com/v4", "https://example.com/v4/models"),
        ("https://example.com/paas/v4/", "https://example.com/paas/v4/models"),
        ("https://example.com/v1/models", "https://example.com/v1/models"),
        ("https://example.com/v1/models?x=1", "https://example.com/v1/models?x=1"),
        ("https://example.com/v1?x=1", "https://example.com/v1/models?x=1"),
        ("https://example.com/paas/v4?x=1", "https://example.com/paas/v4/models?x=1"),
    ],
)
def test_build_models_url(base_url, expected):
    assert build_models_url(base_url, "https://api.openai.com") == expected


def test_build_models_url_with_model():
    assert (
        build_models_url("https://example.com/paas/v4", "https://api.openai.com", with_model="m1")
        == "https://example.com/paas/v4/models/m1"
    )


@pytest.mark.parametrize("base_url", ["https://example.com/paas/v4", "https://example.com/v4/"])
def test_fetch_models_versioned_base_url(service, base_url):
    """A /vN base URL must not get a second /v1 appended (Issue #3533)."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info(base_url=base_url))
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request)
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["ok"] is True
    assert mock_request.call_args.kwargs["url"] == f"{base_url.rstrip('/')}/models"


def test_inline_key_fetches_without_db_lookup(service):
    """Unsaved form values are used in memory and never read from the DB."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=None)
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(
            mock_validate,
            mock_request,
            payload={"data": [{"id": "m1", "name": "Model 1"}]},
        )
        result = service.fetch_upstream_models(
            key_id=0,
            tenant_id=7,
            inline={
                "api_key": "inline-secret",
                "base_url": "https://example.com/paas/v4",
                "provider": "openai",
            },
        )
    assert result["ok"] is True
    assert result["models"] == [{"id": "m1", "name": "Model 1"}]
    assert "inline-secret" not in str(result)
    service.get_key_by_id_with_decrypted_key.assert_not_called()
    assert mock_request.call_args.kwargs["url"] == "https://example.com/paas/v4/models"
    assert mock_request.call_args.kwargs["headers"]["Authorization"] == "Bearer inline-secret"


def test_empty_inline_key_falls_back_to_saved_key(service):
    """Leaving the form key blank keeps the original saved-key behavior."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request)
        result = service.fetch_upstream_models(
            key_id=1, tenant_id=7, inline={"api_key": "", "base_url": "", "provider": "openai"}
        )
    assert result["ok"] is True
    service.get_key_by_id_with_decrypted_key.assert_called_once_with(7, 1)
    assert mock_request.call_args.kwargs["url"] == "https://api.openai.com/v1/models"


def test_inline_key_unsupported_provider_still_rejected(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=None)
    result = service.fetch_upstream_models(
        key_id=0,
        tenant_id=7,
        inline={"api_key": "inline-secret", "base_url": "", "provider": "anthropic"},
    )
    assert result["ok"] is False
    assert result["supported"] is False
    assert result["error_type"] == "unsupported_protocol"
    assert "inline-secret" not in str(result)


def test_ssrf_blocked(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.llm_proxy_url_validator.audit_blocked_url") as mock_audit,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        mock_validate.return_value = MagicMock(allowed=False, error="blocked private address")
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["error_type"] == "ssrf_blocked"
    mock_audit.assert_called_once()
    mock_request.assert_not_called()


def test_inline_key_ssrf_blocked(service):
    """Issue #3533: inline values must not bypass the SSRF guard."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=None)
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.llm_proxy_url_validator.audit_blocked_url") as mock_audit,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        mock_validate.return_value = MagicMock(allowed=False, error="blocked private address")
        result = service.fetch_upstream_models(
            key_id=0,
            tenant_id=7,
            inline={
                "api_key": "inline-secret",
                "base_url": "https://internal.example.com/v4",
                "provider": "openai",
            },
        )
    assert result["error_type"] == "ssrf_blocked"
    assert "inline-secret" not in str(result)
    mock_audit.assert_called_once()
    mock_request.assert_not_called()


def test_inline_key_not_echoed_on_upstream_error(service):
    """Issue #3533: a failing upstream must not leak the inline key."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=None)
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request, status=401)
        result = service.fetch_upstream_models(
            key_id=0,
            tenant_id=7,
            inline={
                "api_key": "inline-secret",
                "base_url": "https://example.com/v4",
                "provider": "openai",
            },
        )
    assert result["ok"] is False
    assert result["error_type"] == "auth_failed"
    assert "inline-secret" not in str(result)


@pytest.mark.parametrize(
    ("status", "error_type"),
    [
        (401, "auth_failed"),
        (403, "forbidden"),
        (404, "not_found"),
        (429, "rate_limited"),
        (500, "unknown_error"),
    ],
)
def test_http_errors(service, status, error_type):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request, status=status)
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["error_type"] == error_type
    assert result["ok"] is False


def test_invalid_response(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request, payload={"unexpected": True})
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert result["error_type"] == "invalid_response"


def test_truncation_and_char_limits(service):
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())
    models = [{"id": f"model-{i}", "name": "x" * 300} for i in range(501)]
    with (
        patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        _setup_request(mock_validate, mock_request, payload={"data": models})
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)
    assert len(result["models"]) == 500
    assert result["truncated"] is True
    assert all(len(m["id"]) <= 256 and len(m["name"]) <= 200 for m in result["models"])


# ─────────────────────────────────────────────────────────────────────
# Issue #3523 regressions: real validator must run without a resolver
# ─────────────────────────────────────────────────────────────────────


def test_default_resolver_does_not_500(service, monkeypatch):
    """Route callers pass no resolver; the real validator must not raise TypeError."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())

    stub_resolver = make_resolver("93.184.216.34")
    monkeypatch.setattr(socket, "getaddrinfo", stub_resolver)

    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": [{"id": "gpt-4o"}]}

    with patch("app.utils.outbound_url_guard.safe_request", return_value=resp) as mock_request:
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)

    assert result["ok"] is True
    assert result["models"] == [{"id": "gpt-4o", "name": "gpt-4o"}]
    assert mock_request.call_args.kwargs["resolver"] is socket.getaddrinfo


def test_allowlist_private_ip_hit_caches_dns(service, monkeypatch):
    """allowlist hostname path resolves and caches DNS through the real validator."""
    monkeypatch.setenv("OPENACE_LLM_PROXY_ALLOWED_HOSTS", "api.openai.com")
    llm_proxy_url_validator._DNS_CACHE.clear()
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())

    stub_resolver = make_resolver("10.0.1.5")
    monkeypatch.setattr(socket, "getaddrinfo", stub_resolver)
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"data": [{"id": "m1"}]}

    with (patch("app.utils.outbound_url_guard.safe_request", return_value=resp) as mock_request,):
        # No resolver passed: exercise the same default path as the route (Issue #3523).
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)

    assert result["ok"] is True
    assert mock_request.call_args.kwargs["resolver"] is socket.getaddrinfo
    cached = llm_proxy_url_validator._DNS_CACHE.get("api.openai.com")
    assert cached is not None
    assert cached[0] == (IPv4Address("10.0.1.5"),)


def test_private_dns_blocked_without_audit_db_write(service, monkeypatch):
    """Private DNS resolution is blocked without writing to the audit database."""
    service.get_key_by_id_with_decrypted_key = MagicMock(return_value=_key_info())

    stub_resolver = make_resolver("10.0.1.5")
    monkeypatch.setattr(socket, "getaddrinfo", stub_resolver)

    with (
        patch("app.utils.llm_proxy_url_validator.audit_blocked_url") as mock_audit,
        patch("app.utils.outbound_url_guard.safe_request") as mock_request,
    ):
        result = service.fetch_upstream_models(key_id=1, tenant_id=7)

    assert result["ok"] is False
    assert result["error_type"] == "ssrf_blocked"
    assert "non-public" in result["message"]
    mock_audit.assert_called_once()
    assert mock_audit.call_args.kwargs["provider"] == "api-key-models"
    mock_request.assert_not_called()
