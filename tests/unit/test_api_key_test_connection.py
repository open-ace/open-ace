"""Tests for API Key test connection functionality (Issue #3495)."""

from unittest.mock import MagicMock, patch

import pytest

from app.modules.workspace.api_key_proxy import APIKeyProxyService


class TestAPIKeyTestConnection:
    """Tests for APIKeyProxyService.test_connection method."""

    @pytest.fixture
    def mock_service(self):
        """Create a mock APIKeyProxyService instance."""
        service = APIKeyProxyService.__new__(APIKeyProxyService)
        service._get_connection = MagicMock()
        return service

    def test_key_not_found(self, mock_service):
        """Test when API key is not found."""
        mock_service.get_key_by_id_with_decrypted_key = MagicMock(return_value=None)

        result = mock_service.test_connection(key_id=999, tenant_id=1)

        assert result["ok"] is False
        assert result["error_type"] == "not_found"
        assert "not found" in result["message"].lower()

    def test_empty_api_key(self, mock_service):
        """Test when API key is empty or corrupted."""
        mock_service.get_key_by_id_with_decrypted_key = MagicMock(
            return_value={
                "id": 1,
                "provider": "openai",
                "api_key": None,
                "base_url": None,
            }
        )

        result = mock_service.test_connection(key_id=1, tenant_id=1)

        assert result["ok"] is False
        assert result["error_type"] == "invalid_key"

    def test_unsupported_protocol(self, mock_service):
        """Test when provider protocol is not supported."""
        mock_service.get_key_by_id_with_decrypted_key = MagicMock(
            return_value={
                "id": 1,
                "provider": "unknown_provider",
                "api_key": "test-key",
                "base_url": None,
            }
        )
        # Mock get_protocol_for_provider to return "unknown"
        with patch(
            "app.modules.workspace.api_key_proxy.get_protocol_for_provider",
            return_value="unknown",
        ):
            result = mock_service.test_connection(key_id=1, tenant_id=1)

        assert result["ok"] is False
        assert result["error_type"] == "unsupported_protocol"


class TestOpenAIConnectionTest:
    """Tests for _test_openai_connection method."""

    @pytest.fixture
    def mock_service(self):
        """Create a mock APIKeyProxyService instance."""
        service = APIKeyProxyService.__new__(APIKeyProxyService)
        return service

    def test_successful_connection(self, mock_service):
        """Test successful OpenAI connection."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)

            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"data": [{"id": "gpt-4o"}, {"id": "gpt-3.5-turbo"}]}
            mock_request.return_value = mock_response

            result = mock_service._test_openai_connection(
                base_url="https://api.openai.com",
                api_key="test-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is True
            assert result["status"] == 200
            assert result["protocol"] == "openai"

    def test_model_available(self, mock_service):
        """Test model availability check."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)

            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_response.json.return_value = {"data": [{"id": "gpt-4o"}, {"id": "gpt-3.5-turbo"}]}
            mock_request.return_value = mock_response

            result = mock_service._test_openai_connection(
                base_url="https://api.openai.com",
                api_key="test-key",
                tenant_id=1,
                model="gpt-4o",
            )

            assert result["ok"] is True
            assert result["model_available"] is True

    def test_auth_failed(self, mock_service):
        """Test authentication failure (401)."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)

            mock_response = MagicMock()
            mock_response.status_code = 401
            mock_request.return_value = mock_response

            result = mock_service._test_openai_connection(
                base_url="https://api.openai.com",
                api_key="invalid-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is False
            assert result["error_type"] == "auth_failed"
            assert result["status"] == 401

    def test_ssrf_blocked(self, mock_service):
        """Test SSRF URL blocking."""
        with patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate:
            mock_validate.return_value = MagicMock(allowed=False, error="ssrf_violation")

            result = mock_service._test_openai_connection(
                base_url="http://internal.local",
                api_key="test-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is False
            assert result["error_type"] == "ssrf_blocked"

    def test_connection_timeout(self, mock_service):
        """Test connection timeout."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)
            mock_request.side_effect = Exception("Connection timed out")

            result = mock_service._test_openai_connection(
                base_url="https://api.openai.com",
                api_key="test-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is False
            assert result["error_type"] == "connection_timeout"

    def test_connection_refused(self, mock_service):
        """Test connection refused."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)
            mock_request.side_effect = Exception("Connection refused")

            result = mock_service._test_openai_connection(
                base_url="https://unreachable.server",
                api_key="test-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is False
            assert result["error_type"] == "connection_refused"


class TestAnthropicConnectionTest:
    """Tests for _test_anthropic_connection method."""

    @pytest.fixture
    def mock_service(self):
        """Create a mock APIKeyProxyService instance."""
        service = APIKeyProxyService.__new__(APIKeyProxyService)
        return service

    def test_successful_connection(self, mock_service):
        """Test successful Anthropic connection."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)

            mock_response = MagicMock()
            mock_response.status_code = 200
            mock_request.return_value = mock_response

            result = mock_service._test_anthropic_connection(
                base_url="https://api.anthropic.com",
                api_key="test-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is True
            assert result["status"] == 200
            assert result["protocol"] == "anthropic"

    def test_auth_failed(self, mock_service):
        """Test authentication failure (401)."""
        with (
            patch("app.utils.llm_proxy_url_validator.validate_llm_proxy_url") as mock_validate,
            patch("app.utils.outbound_url_guard.safe_request") as mock_request,
        ):
            mock_validate.return_value = MagicMock(allowed=True)

            mock_response = MagicMock()
            mock_response.status_code = 401
            mock_request.return_value = mock_response

            result = mock_service._test_anthropic_connection(
                base_url="https://api.anthropic.com",
                api_key="invalid-key",
                tenant_id=1,
                model=None,
            )

            assert result["ok"] is False
            assert result["error_type"] == "auth_failed"
            assert result["status"] == 401
