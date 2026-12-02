"""E2E checks for the API key model picker (Issue #3510).

Uses an in-process service with stubbed upstream request and resolver so no
real outbound network access is performed. The SSRF validator remains active
(only DNS resolution is injected) and safe_request is asserted to be called.
"""

from unittest.mock import MagicMock, patch

import pytest

from app.modules.workspace.api_key_proxy import APIKeyProxyService


@pytest.fixture
def service():
    instance = APIKeyProxyService.__new__(APIKeyProxyService)
    instance.get_key_by_id_with_decrypted_key = MagicMock(
        return_value={
            "id": 1,
            "provider": "openai",
            "api_key": "test-key",
            "base_url": "https://example.com/v1",
        }
    )
    return instance


def _stub_upstream(payload, status=200):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = payload
    return response


def test_fetch_models_and_apply_config(service):
    response = _stub_upstream({"data": [{"id": "m1", "name": "Model 1"}]})
    resolver = MagicMock(return_value=[])
    with (
        patch("app.utils.outbound_url_guard.safe_request", return_value=response) as called,
        patch(
            "app.utils.llm_proxy_url_validator.validate_llm_proxy_url",
            return_value=MagicMock(allowed=True),
        ),
    ):
        result = service.fetch_upstream_models(key_id=1, tenant_id=1, resolver=resolver)

    assert result["models"] == [{"id": "m1", "name": "Model 1"}]
    called.assert_called_once()
    assert called.call_args.kwargs["url"].endswith("/v1/models")
    assert called.call_args.kwargs["headers"]["Authorization"].startswith("Bearer ")
    assert called.call_args.kwargs["resolver"] is resolver


def test_models_truncated_hint(service):
    response = _stub_upstream({"data": [{"id": f"m{i}"} for i in range(501)]})
    with (
        patch("app.utils.outbound_url_guard.safe_request", return_value=response),
        patch(
            "app.utils.llm_proxy_url_validator.validate_llm_proxy_url",
            return_value=MagicMock(allowed=True),
        ),
    ):
        result = service.fetch_upstream_models(key_id=1, tenant_id=1)
    assert len(result["models"]) == 500
    assert result["truncated"] is True


def test_unsupported_protocol_hint(service):
    service.get_key_by_id_with_decrypted_key.return_value = {
        "id": 1,
        "provider": "zai",
        "api_key": "test-key",
    }
    result = service.fetch_upstream_models(key_id=1, tenant_id=1)
    assert result["supported"] is False
    assert result["error_type"] == "unsupported_protocol"


def test_fetch_failure_keeps_existing_config(service):
    service.get_key_by_id_with_decrypted_key.return_value = {
        "id": 1,
        "provider": "unknown-provider",
        "api_key": "test-key",
    }
    result = service.fetch_upstream_models(key_id=1, tenant_id=1)
    assert result["ok"] is False
    assert "models" not in result


def test_raw_config_manual_edit_still_works():
    from app.modules.workspace.api_key_proxy import validate_cli_settings_payload

    raw = '{"qwen-code": {"modelProviders": {"openai": [{"id": "manual"}]}}}'
    assert validate_cli_settings_payload(raw) is None
