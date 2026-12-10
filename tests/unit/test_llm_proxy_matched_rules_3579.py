#!/usr/bin/env python3
"""
Tests for Issue #3579: Include matched rule types in 403 error response
for external callers with redact_policy="deny".
"""

import json
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

from app.modules.workspace.llm_proxy_handler import _check_content_filter

pytestmark = [pytest.mark.regression, pytest.mark.issue(3579)]


@pytest.fixture
def flask_app():
    """Minimal Flask app for request-context tests."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    return app


class TestMatchedRulesInRedactDeny:
    """Test matched_rules is stored and retrieved for deny-on-redact."""

    def test_matched_rules_stored_in_request_context(self, flask_app):
        """When redact action occurs, matched_rules should be stored in g."""
        with flask_app.test_request_context():
            # Mock content filter to return redact action with matched_rules
            mock_result = MagicMock()
            mock_result.action = "redact"
            mock_result.matched_rules = [
                {"type": "pii_phone_intl", "count": 1, "risk": "medium"}
            ]
            mock_result.redacted_content = "redacted text"

            with patch(
                "app.modules.workspace.llm_proxy_handler.get_content_filter"
            ) as mock_get_filter:
                mock_filter = MagicMock()
                mock_filter.check_content.return_value = mock_result
                mock_get_filter.return_value = mock_filter

                with patch(
                    "app.modules.workspace.llm_proxy_handler._get_tenant_sensitive_keyword_config_wrapper"
                ) as mock_tenant_config:
                    mock_tenant_config.return_value = None

                    with patch(
                        "app.modules.workspace.llm_proxy_handler.AuditLogger"
                    ):
                        result = _check_content_filter(
                            user_id=1,
                            username="test_user",
                            request_body=b'{"messages":[{"role":"user","content":"test"}]}',
                        )

                        assert result == "redacted text"
                        assert hasattr(g, "_content_filter_matched_rules")
                        assert g._content_filter_matched_rules == mock_result.matched_rules

    def test_matched_rules_not_stored_outside_request_context(self):
        """Without request context, matched_rules should not cause error."""
        # Call _check_content_filter without Flask request context
        mock_result = MagicMock()
        mock_result.action = "redact"
        mock_result.matched_rules = [
            {"type": "pii_phone_intl", "count": 1, "risk": "medium"}
        ]
        mock_result.redacted_content = "redacted text"

        with patch(
            "app.modules.workspace.llm_proxy_handler.get_content_filter"
        ) as mock_get_filter:
            mock_filter = MagicMock()
            mock_filter.check_content.return_value = mock_result
            mock_get_filter.return_value = mock_filter

            with patch(
                "app.modules.workspace.llm_proxy_handler._get_tenant_sensitive_keyword_config_wrapper"
            ) as mock_tenant_config:
                mock_tenant_config.return_value = None

                with patch(
                    "app.modules.workspace.llm_proxy_handler.AuditLogger"
                ):
                    # Should not raise RuntimeError
                    result = _check_content_filter(
                        user_id=1,
                        username="test_user",
                        request_body=b'{"messages":[{"role":"user","content":"test"}]}',
                    )

                    assert result == "redacted text"

    def test_matched_rules_empty_list(self, flask_app):
        """When matched_rules is empty, should not store in g."""
        with flask_app.test_request_context():
            mock_result = MagicMock()
            mock_result.action = "redact"
            mock_result.matched_rules = []
            mock_result.redacted_content = "redacted text"

            with patch(
                "app.modules.workspace.llm_proxy_handler.get_content_filter"
            ) as mock_get_filter:
                mock_filter = MagicMock()
                mock_filter.check_content.return_value = mock_result
                mock_get_filter.return_value = mock_filter

                with patch(
                    "app.modules.workspace.llm_proxy_handler._get_tenant_sensitive_keyword_config_wrapper"
                ) as mock_tenant_config:
                    mock_tenant_config.return_value = None

                    with patch(
                        "app.modules.workspace.llm_proxy_handler.AuditLogger"
                    ):
                        _check_content_filter(
                            user_id=1,
                            username="test_user",
                            request_body=b'{"messages":[{"role":"user","content":"test"}]}',
                        )

                        # Should not store empty list
                        assert not hasattr(g, "_content_filter_matched_rules") or \
                               g._content_filter_matched_rules is None
