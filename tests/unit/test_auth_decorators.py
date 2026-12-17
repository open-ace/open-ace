#!/usr/bin/env python3
"""
Unit tests for app.auth.decorators module.

Tests the unified auth decorator framework:
- Token extraction from cookie, header, and query param
- @auth_required: accepts any authenticated user
- @admin_required: rejects non-admin users
- @public_endpoint: marks route as intentionally public
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


@pytest.fixture(autouse=True)
def _active_webui_token_user(monkeypatch):
    """Issue #3379 PR-A: token validation checks the named user is active;
    unit tests without a seeded DB default the lookup to an active user."""
    import app.services.webui_manager as wm

    monkeypatch.setattr(wm, "_webui_token_user", lambda uid: {"id": uid, "is_active": True})


# Ensure project root is on path
project_root = str(Path(__file__).resolve().parent.parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_app():
    """Create a minimal Flask app with test routes."""
    from flask import Flask, g, jsonify

    from app.auth.decorators import admin_required, auth_required, public_endpoint

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.config["SECRET_KEY"] = "test-secret-key"

    @app.route("/api/public")
    @public_endpoint
    def public_route():
        return jsonify({"ok": True})

    @app.route("/api/user")
    @auth_required
    def user_route():
        return jsonify({"user_id": g.user_id, "role": g.user_role})

    @app.route("/api/admin")
    @admin_required
    def admin_route():
        return jsonify({"user_id": g.user_id, "role": g.user_role})

    @app.route("/api/auth/change-password", methods=["POST"])
    @auth_required
    def change_password_route():
        return jsonify({"ok": True})

    @app.route("/api/password-policy")
    @auth_required
    def password_policy_route():
        return jsonify({"password_min_length": 8})

    return app


MOCK_USER = {
    "id": 42,
    "username": "testuser",
    "email": "test@example.com",
    "role": "user",
}

MOCK_ADMIN = {
    "id": 1,
    "username": "admin",
    "email": "admin@example.com",
    "role": "admin",
}

MOCK_SESSION = {
    "user_id": 42,
    "username": "testuser",
    "email": "test@example.com",
    "role": "user",
    "must_change_password": False,
}

MOCK_ADMIN_SESSION = {
    "user_id": 1,
    "username": "admin",
    "email": "admin@example.com",
    "role": "admin",
    "must_change_password": False,
}

MOCK_MUST_CHANGE_SESSION = {
    **MOCK_SESSION,
    "must_change_password": True,
}

MOCK_MUST_CHANGE_ADMIN_SESSION = {
    **MOCK_ADMIN_SESSION,
    "must_change_password": True,
}


# ---------------------------------------------------------------------------
# Token extraction tests
# ---------------------------------------------------------------------------


class TestExtractToken:
    """Test _extract_token helper."""

    def test_cookie_token(self):
        from app.auth.decorators import _extract_token

        app = _make_app()

        with app.test_request_context("/"):
            # Simulate cookie
            from flask import request

            with patch.object(request, "cookies", {"session_token": "tok-cookie"}):
                assert _extract_token() == "tok-cookie"

    def test_header_bearer_token(self):
        from app.auth.decorators import _extract_token

        app = _make_app()

        with app.test_request_context("/", headers={"Authorization": "Bearer tok-header"}):
            assert _extract_token() == "tok-header"

    def test_query_param_token(self):
        from app.auth.decorators import _extract_token

        app = _make_app()

        with app.test_request_context("/?token=tok-query"):
            assert _extract_token() == "tok-query"

    def test_no_token(self):
        from app.auth.decorators import _extract_token

        app = _make_app()

        with app.test_request_context("/"):
            assert _extract_token() == ""


# ---------------------------------------------------------------------------
# Decorator tests
# ---------------------------------------------------------------------------


class TestAuthRequired:
    """Test @auth_required decorator."""

    def _mock_auth(self, user_session):
        """Return a patcher that mocks _authenticate."""
        return patch(
            "app.auth.decorators._authenticate",
            return_value=(True, user_session),
        )

    def test_authenticated_user_gets_access(self):
        app = _make_app()

        with self._mock_auth(MOCK_SESSION):
            with app.test_client() as client:
                resp = client.get("/api/user", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 200
                data = resp.get_json()
                assert data["user_id"] == 42
                assert data["role"] == "user"

    def test_no_token_returns_401(self):
        app = _make_app()

        with app.test_client() as client:
            resp = client.get("/api/user")
            assert resp.status_code == 401

    def test_invalid_token_returns_401(self):
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            with app.test_client() as client:
                resp = client.get("/api/user", headers={"Authorization": "Bearer bad"})
                assert resp.status_code == 401

    def test_must_change_password_blocks_protected_route(self):
        app = _make_app()

        with self._mock_auth(MOCK_MUST_CHANGE_SESSION):
            with app.test_client() as client:
                resp = client.get("/api/user", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 403
                data = resp.get_json()
                assert data["code"] == "password_change_required"
                assert data["must_change_password"] is True

    def test_must_change_password_allows_change_password_route(self):
        app = _make_app()

        with self._mock_auth(MOCK_MUST_CHANGE_SESSION):
            with app.test_client() as client:
                resp = client.post(
                    "/api/auth/change-password", headers={"Authorization": "Bearer t"}
                )
                assert resp.status_code == 200

    def test_must_change_password_allows_password_policy_route(self):
        app = _make_app()

        with self._mock_auth(MOCK_MUST_CHANGE_SESSION):
            with app.test_client() as client:
                resp = client.get("/api/password-policy", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 200


class TestAdminRequired:
    """Test @admin_required decorator."""

    def test_admin_gets_access(self):
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_ADMIN_SESSION),
        ):
            with app.test_client() as client:
                resp = client.get("/api/admin", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 200
                data = resp.get_json()
                assert data["role"] == "admin"

    def test_non_admin_gets_403(self):
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_SESSION),
        ):
            with app.test_client() as client:
                resp = client.get("/api/admin", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 403

    def test_no_token_returns_401(self):
        app = _make_app()

        with app.test_client() as client:
            resp = client.get("/api/admin")
            assert resp.status_code == 401

    def test_must_change_password_admin_gets_blocked(self):
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_MUST_CHANGE_ADMIN_SESSION),
        ):
            with app.test_client() as client:
                resp = client.get("/api/admin", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 403
                data = resp.get_json()
                assert data["code"] == "password_change_required"


class TestPublicEndpoint:
    """Test @public_endpoint decorator."""

    def test_public_no_auth_needed(self):
        app = _make_app()

        with app.test_client() as client:
            resp = client.get("/api/public")
            assert resp.status_code == 200

    def test_public_endpoint_has_marker(self):
        """Verify the _is_public_endpoint attribute is set."""
        from app.auth.decorators import public_endpoint

        @public_endpoint
        def my_route():
            pass

        assert my_route._is_public_endpoint is True


# ---------------------------------------------------------------------------
# g.user attributes tests
# ---------------------------------------------------------------------------


class TestGUserAttributes:
    """Verify that decorators set g.user, g.user_id, g.user_role correctly."""

    def test_g_attributes_set(self):
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_SESSION),
        ):
            with app.test_client() as client:
                resp = client.get("/api/user", headers={"Authorization": "Bearer t"})
                assert resp.status_code == 200
                data = resp.get_json()
                assert data["user_id"] == 42
                assert data["role"] == "user"


# ---------------------------------------------------------------------------
# WebUI token fallback tests
# ---------------------------------------------------------------------------


class TestAdminRequiredWebuiToken:
    """Test @admin_required decorator with WebUI token fallback."""

    def test_webui_token_admin_gets_access(self):
        """Admin user with valid WebUI token should get access."""
        app = _make_app()

        # Mock session token authentication to fail
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            # Mock WebUI manager
            mock_manager = MagicMock()
            mock_manager.validate_token_with_user.return_value = (
                True,
                1,
                None,
                MOCK_ADMIN.copy(),
            )  # admin user_id=1 (R-12: row comes with the validation)

            # Mock user repo to return admin user
            mock_user_repo = MagicMock()
            mock_user_repo.get_user_by_id.return_value = MOCK_ADMIN.copy()

            # Patch at the source module since imports are inside the function
            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=mock_manager,
            ):
                with patch(
                    "app.repositories.user_repo.UserRepository",
                    return_value=mock_user_repo,
                ):
                    with app.test_client() as client:
                        resp = client.get("/api/admin?token=webui-token")
                        assert resp.status_code == 200
                        data = resp.get_json()
                        assert data["role"] == "admin"

    def test_webui_token_non_admin_gets_403(self):
        """Non-admin user with valid WebUI token should get 403."""
        app = _make_app()

        # Mock session token authentication to fail
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            # Mock WebUI manager
            mock_manager = MagicMock()
            mock_manager.validate_token_with_user.return_value = (
                True,
                42,
                None,
                {**MOCK_ADMIN, "id": 42, "role": "user"},
            )  # non-admin user_id=42 (R-12)

            # Mock user repo to return non-admin user
            mock_user_repo = MagicMock()
            mock_user_repo.get_user_by_id.return_value = MOCK_USER.copy()

            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=mock_manager,
            ):
                with patch(
                    "app.repositories.user_repo.UserRepository",
                    return_value=mock_user_repo,
                ):
                    with app.test_client() as client:
                        resp = client.get("/api/admin?token=webui-token")
                        assert resp.status_code == 403
                        data = resp.get_json()
                        assert data["error"] == "Admin access required"

    def test_webui_token_invalid_returns_401(self):
        """Invalid WebUI token should return 401."""
        app = _make_app()

        # Mock session token authentication to fail
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            # Mock WebUI manager with invalid token
            mock_manager = MagicMock()
            mock_manager.validate_token_with_user.return_value = (
                False,
                None,
                "Invalid signature",
                None,
            )

            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=mock_manager,
            ):
                with app.test_client() as client:
                    resp = client.get("/api/admin?token=invalid-webui-token")
                    assert resp.status_code == 401

    def test_webui_token_no_manager_returns_401(self):
        """When WebUI manager is not available, should return 401."""
        app = _make_app()

        # Mock session token authentication to fail
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            # Mock WebUI manager to return None (not configured)
            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=None,
            ):
                with app.test_client() as client:
                    resp = client.get("/api/admin?token=some-token")
                    assert resp.status_code == 401

    def test_webui_token_user_not_found_returns_401(self):
        """When user is not found in database, should return 401."""
        app = _make_app()

        # Mock session token authentication to fail
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            # Mock WebUI manager
            mock_manager = MagicMock()
            mock_manager.validate_token_with_user.return_value = (
                True,
                999,
                None,
                None,
            )  # unknown user_id (R-12: no row -> 401)

            # Mock user repo to return None (user not found)
            mock_user_repo = MagicMock()
            mock_user_repo.get_user_by_id.return_value = None

            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=mock_manager,
            ):
                with patch(
                    "app.repositories.user_repo.UserRepository",
                    return_value=mock_user_repo,
                ):
                    with app.test_client() as client:
                        resp = client.get("/api/admin?token=webui-token")
                        assert resp.status_code == 401

    def test_session_token_preferred_over_webui_token(self):
        """Session token should be preferred when both are valid."""
        app = _make_app()

        # Mock session token authentication to succeed
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_ADMIN_SESSION),
        ):
            # WebUI manager should NOT be called when session token is valid
            mock_manager = MagicMock()

            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=mock_manager,
            ):
                # Use both session token (in header) and WebUI token (in query)
                with app.test_client() as client:
                    resp = client.get(
                        "/api/admin?token=webui-token",
                        headers={"Authorization": "Bearer session-token"},
                    )
                    assert resp.status_code == 200
                    # WebUI manager should not have been called since session token succeeded
                    mock_manager.validate_token_with_user.assert_not_called()

    def test_webui_token_fallback_when_session_invalid(self):
        """WebUI token should be used when session token is invalid."""
        app = _make_app()

        # Mock session token authentication to fail
        with patch(
            "app.auth.decorators._authenticate",
            return_value=(False, {"error": "Invalid"}),
        ):
            # Mock WebUI manager
            mock_manager = MagicMock()
            mock_manager.validate_token_with_user.return_value = (
                True,
                1,
                None,
                MOCK_ADMIN.copy(),
            )

            # Mock user repo
            mock_user_repo = MagicMock()
            mock_user_repo.get_user_by_id.return_value = MOCK_ADMIN.copy()

            with patch(
                "app.services.webui_manager.get_webui_manager",
                return_value=mock_manager,
            ):
                with patch(
                    "app.repositories.user_repo.UserRepository",
                    return_value=mock_user_repo,
                ):
                    with app.test_client() as client:
                        # Provide both invalid session token and valid WebUI token
                        resp = client.get(
                            "/api/admin?token=webui-token",
                            headers={"Authorization": "Bearer invalid-session"},
                        )
                        assert resp.status_code == 200
                        data = resp.get_json()
                        assert data["role"] == "admin"


# ---------------------------------------------------------------------------
# Issue #1896: Query session token security tests
# ---------------------------------------------------------------------------


class TestQuerySessionTokenSecurity:
    """Test Issue #1896: Query session token rejection."""

    def test_session_token_from_cookie_accepted(self):
        """Session token from cookie should be accepted."""
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_SESSION),
        ):
            with app.test_client() as client:
                client.set_cookie("session_token", "session-token")
                resp = client.get("/api/user")
                assert resp.status_code == 200
                data = resp.get_json()
                assert data["user_id"] == 42

    def test_session_token_from_header_accepted(self):
        """Session token from Authorization header should be accepted."""
        app = _make_app()

        with patch(
            "app.auth.decorators._authenticate",
            return_value=(True, MOCK_SESSION),
        ):
            with app.test_client() as client:
                resp = client.get("/api/user", headers={"Authorization": "Bearer session-token"})
                assert resp.status_code == 200
                data = resp.get_json()
                assert data["user_id"] == 42

    def test_session_token_from_query_rejected_in_reject_mode(self):
        """Session token from query param should be rejected when policy is 'reject'."""
        app = _make_app()

        with patch("app.config.feature_flags.get_query_token_policy", return_value="reject"):
            with patch("app.auth.decorators._authenticate", return_value=(True, MOCK_SESSION)):
                with patch("app.auth.decorators._log_query_session_token_rejected"):
                    with app.test_client() as client:
                        resp = client.get("/api/user?token=session-token")
                        # Should return 401 because no cookie/header token
                        assert resp.status_code == 401

    def test_extract_session_token_only_cookie_header(self):
        """_extract_session_token should only extract from cookie and header."""
        from app.auth.decorators import _extract_session_token

        app = _make_app()

        with app.test_request_context("/?token=query-token"):
            # Query token should not be extracted
            assert _extract_session_token() == ""

        with app.test_request_context("/", headers={"Authorization": "Bearer header-token"}):
            assert _extract_session_token() == "header-token"

    def test_feature_flag_observe_mode(self):
        """In observe mode, query session token should be logged but not rejected."""
        from app.auth.decorators import _extract_token

        app = _make_app()

        with patch("app.config.feature_flags.get_query_token_policy", return_value="observe"):
            with app.test_request_context("/?token=query-token"):
                # Token should be extracted in observe mode
                token = _extract_token()
                assert token == "query-token"


class TestWebuiTokenV2:
    """Test WebUI token v2 format with TTL."""

    def test_v2_token_generation(self):
        """Test that generate_token produces v2 format."""
        from app.services.webui_manager import WebUIManager, WorkspaceConfig

        # Issue #3377: injected config keeps the manager off the host config
        # dir (the secret is overwritten right below either way).
        manager = WebUIManager(WorkspaceConfig())
        manager.config.token_secret = "test-secret"

        token = manager.generate_token(user_id=1, port=3100)

        # Should start with v2:
        assert token.startswith("v2:")
        parts = token.split(":")
        assert len(parts) == 6  # v2, user_id, port, timestamp, random, signature

    def test_v2_token_validation(self):
        """Test v2 token validation with TTL."""
        from app.services.webui_manager import WebUIManager, WorkspaceConfig

        # Issue #3377: injected config keeps the manager off the host config
        # dir (the secret is overwritten right below either way).
        manager = WebUIManager(WorkspaceConfig())
        manager.config.token_secret = "test-secret"

        # Generate token
        token = manager.generate_token(user_id=1, port=3100)

        # Should validate successfully
        valid, user_id, error = manager.validate_token(token)
        assert valid is True
        assert user_id == 1
        assert error is None

    def test_v1_token_still_valid(self):
        """Test that v1 format tokens are still accepted (legacy support)."""
        import hashlib

        from app.services.webui_manager import WebUIManager, WorkspaceConfig

        # Issue #3377: injected config keeps the manager off the host config
        # dir (the secret is overwritten right below either way).
        manager = WebUIManager(WorkspaceConfig())
        manager.config.token_secret = "test-secret"

        # Generate v1 format token manually
        user_id = 1
        port = 3100
        random_part = "abc123"
        signature = hashlib.sha256(
            f"{user_id}:{port}:{random_part}:{manager.config.token_secret}".encode()
        ).hexdigest()[:16]
        v1_token = f"{user_id}:{port}:{random_part}:{signature}"

        # Should validate successfully
        valid, user_id_result, error = manager.validate_token(v1_token)
        assert valid is True
        assert user_id_result == 1


class TestQueryParamSanitizer:
    """Test query parameter sanitization."""

    def test_sanitize_token_param(self):
        """Test that token parameter is sanitized."""
        from app.middleware.query_param_sanitizer import sanitize_query_string

        result = sanitize_query_string("token=secret123&other=value")
        assert result == "token=[REDACTED]&other=value"

    def test_sanitize_session_token_param(self):
        """Test that session_token parameter is sanitized."""
        from app.middleware.query_param_sanitizer import sanitize_query_string

        result = sanitize_query_string("session_token=secret123&id=1")
        assert result == "session_token=[REDACTED]&id=1"

    def test_sanitize_multiple_params(self):
        """Test that multiple sensitive params are sanitized."""
        from app.middleware.query_param_sanitizer import sanitize_query_string

        result = sanitize_query_string("token=secret&api_key=key123&normal=value")
        assert result == "token=[REDACTED]&api_key=[REDACTED]&normal=value"

    def test_sanitize_url(self):
        """Test URL sanitization."""
        from app.middleware.query_param_sanitizer import sanitize_url

        result = sanitize_url("https://example.com/path?token=secret&id=1")
        assert result == "https://example.com/path?token=[REDACTED]&id=1"

    def test_empty_query_string(self):
        """Test empty query string handling."""
        from app.middleware.query_param_sanitizer import sanitize_query_string

        result = sanitize_query_string("")
        assert result == ""


class TestPlatformAdminRequired:
    """
    Unit tests for @platform_admin_required decorator.

    Issue #2276: Verify admin and platform_admin roles are both accepted.
    """

    def _make_app_with_platform_admin_route(self):
        """Create a minimal Flask app with platform_admin_required route."""
        from flask import Flask, g, jsonify

        from app.auth.decorators import platform_admin_required

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.config["SECRET_KEY"] = "test-secret-key"

        @app.route("/api/platform-admin-only")
        @platform_admin_required
        def platform_admin_route():
            return jsonify({"user_id": g.user_id, "role": g.user_role})

        return app

    def test_platform_admin_can_access(self):
        """Test that platform_admin role can access platform_admin_required routes."""
        app = self._make_app_with_platform_admin_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value={
                "id": 1,
                "username": "platform_admin",
                "email": "platform@example.com",
                "role": "platform_admin",
                "tenant_id": None,
                "must_change_password": False,
            },
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get(
                        "/api/platform-admin-only",
                        headers={"Authorization": "Bearer valid-token"},
                    )
                    assert response.status_code == 200
                    data = response.get_json()
                    assert data["role"] == "platform_admin"

    def test_admin_can_access_backward_compatible(self):
        """
        Test that admin role can access platform_admin_required routes.

        Issue #2276: Backward compatibility for legacy admin role.
        """
        app = self._make_app_with_platform_admin_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value={
                "id": 2,
                "username": "admin",
                "email": "admin@example.com",
                "role": "admin",
                "tenant_id": None,
                "must_change_password": False,
            },
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get(
                        "/api/platform-admin-only",
                        headers={"Authorization": "Bearer valid-token"},
                    )
                    assert response.status_code == 200
                    data = response.get_json()
                    assert data["role"] == "admin"

    def test_tenant_admin_cannot_access(self):
        """Test that tenant_admin role cannot access platform_admin_required routes."""
        app = self._make_app_with_platform_admin_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value={
                "id": 3,
                "username": "tenant_admin",
                "email": "tenant@example.com",
                "role": "tenant_admin",
                "tenant_id": 1,
                "must_change_password": False,
            },
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get(
                        "/api/platform-admin-only",
                        headers={"Authorization": "Bearer valid-token"},
                    )
                    assert response.status_code == 403

    def test_regular_user_cannot_access(self):
        """Test that regular user role cannot access platform_admin_required routes."""
        app = self._make_app_with_platform_admin_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value={
                "id": 4,
                "username": "user",
                "email": "user@example.com",
                "role": "user",
                "tenant_id": 1,
                "must_change_password": False,
            },
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get(
                        "/api/platform-admin-only",
                        headers={"Authorization": "Bearer valid-token"},
                    )
                    assert response.status_code == 403

    def test_unauthenticated_returns_401(self):
        """Test that unauthenticated requests return 401."""
        app = self._make_app_with_platform_admin_route()

        with app.test_client() as client:
            response = client.get("/api/platform-admin-only")
            assert response.status_code == 401


class TestPoolErrorHandling:
    """Test PoolError exception handling in authentication decorators."""

    def test_pool_error_returns_503(self):
        """Test PoolError returns 503 Service Unavailable with Retry-After header."""
        from flask import Flask, jsonify

        from app.auth.decorators import auth_required

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.config["SECRET_KEY"] = "test-secret-key"

        @app.route("/api/test")
        @auth_required
        def protected_route():
            return jsonify({"message": "success"})

        with patch("app.auth.decorators._authenticate") as mock_auth:
            # Import PoolError
            try:
                from psycopg2.pool import PoolError

                mock_auth.side_effect = PoolError("connection pool exhausted")
            except ImportError:
                # Skip test if psycopg2 is not available
                pytest.skip("psycopg2 not installed")

            with app.test_client() as client:
                with patch("app.auth.decorators._extract_session_token", return_value="test-token"):
                    response = client.get("/api/test", headers={"Cookie": "session_token=test"})
                    assert response.status_code == 503
                    assert response.headers.get("Retry-After") == "5"
                    assert "temporarily unavailable" in response.json["error"].lower()

    def test_other_db_error_returns_401(self):
        """Test non-PoolError database errors still return 401."""
        from flask import Flask, jsonify

        from app.auth.decorators import auth_required

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.config["SECRET_KEY"] = "test-secret-key"

        @app.route("/api/test")
        @auth_required
        def protected_route():
            return jsonify({"message": "success"})

        with patch("app.auth.decorators._authenticate") as mock_auth:
            mock_auth.side_effect = Exception("database error")

            with app.test_client() as client:
                with patch("app.auth.decorators._extract_session_token", return_value="test-token"):
                    response = client.get("/api/test", headers={"Cookie": "session_token=test"})
                    assert response.status_code == 401
                    assert "Invalid or expired session" in response.json["error"]


class TestOptionalSessionAuth:
    """
    Unit tests for @optional_session_auth decorator.

    Issue #3591: Soft authentication that sets g variables if valid token,
    but continues without error if no token or invalid token.
    """

    def _make_app_with_optional_auth_route(self):
        """Create a minimal Flask app with optional_session_auth route."""
        from flask import Flask, g, jsonify

        from app.auth.decorators import optional_session_auth, public_endpoint

        app = Flask(__name__)
        app.config["TESTING"] = True
        app.config["SECRET_KEY"] = "test-secret-key"

        @app.route("/api/optional-auth")
        @public_endpoint
        @optional_session_auth
        def optional_auth_route():
            is_authenticated = hasattr(g, "user_id") and g.user_id is not None
            return jsonify(
                {
                    "authenticated": is_authenticated,
                    "user_id": getattr(g, "user_id", None),
                    "role": getattr(g, "user_role", None),
                }
            )

        return app

    def test_valid_token_sets_g_variables(self):
        """Test that valid token sets g.user_id, g.user_role, g.tenant_id."""
        app = self._make_app_with_optional_auth_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value={
                "id": 1,
                "username": "test_user",
                "role": "platform_admin",
                "tenant_id": None,
                "must_change_password": False,
            },
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get("/api/optional-auth")
                    assert response.status_code == 200
                    data = response.get_json()
                    assert data["authenticated"] is True
                    assert data["user_id"] == 1
                    assert data["role"] == "platform_admin"

    def test_no_token_continues_without_g_variables(self):
        """Test that no token continues without setting g variables."""
        app = self._make_app_with_optional_auth_route()

        with patch("app.auth.decorators._extract_session_token", return_value=""):
            with app.test_client() as client:
                response = client.get("/api/optional-auth")
                assert response.status_code == 200
                data = response.get_json()
                assert data["authenticated"] is False
                assert data["user_id"] is None

    def test_invalid_token_continues_without_g_variables(self):
        """Test that invalid token continues without setting g variables."""
        app = self._make_app_with_optional_auth_route()

        with patch("app.auth.decorators._load_user_from_token", return_value=None):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="invalid-token"
                ):
                    response = client.get("/api/optional-auth")
                    assert response.status_code == 200
                    data = response.get_json()
                    assert data["authenticated"] is False

    def test_service_unavailable_continues_without_g_variables(self):
        """Test that 503 error continues without setting g variables."""
        app = self._make_app_with_optional_auth_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value=(503, "Service temporarily unavailable"),
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get("/api/optional-auth")
                    assert response.status_code == 200
                    data = response.get_json()
                    assert data["authenticated"] is False

    def test_must_change_password_degrades_to_unauthenticated(self):
        """Test that must_change_password=True degrades to unauthenticated view."""
        app = self._make_app_with_optional_auth_route()

        with patch(
            "app.auth.decorators._load_user_from_token",
            return_value={
                "id": 1,
                "username": "must_change_pwd_user",
                "role": "platform_admin",
                "tenant_id": 1,
                "must_change_password": True,  # This should cause degradation
            },
        ):
            with app.test_client() as client:
                with patch(
                    "app.auth.decorators._extract_session_token", return_value="valid-token"
                ):
                    response = client.get("/api/optional-auth")
                    assert response.status_code == 200
                    data = response.get_json()
                    # Should NOT be authenticated because must_change_password=True
                    assert data["authenticated"] is False
                    assert data["user_id"] is None

    def test_decorator_marker_preserved(self):
        """Test that public_endpoint marker is preserved when stacking decorators."""
        from app.auth.decorators import optional_session_auth, public_endpoint

        @public_endpoint
        @optional_session_auth
        def sample_route():
            pass

        # Both markers should be present
        assert hasattr(sample_route, "_is_public_endpoint")
