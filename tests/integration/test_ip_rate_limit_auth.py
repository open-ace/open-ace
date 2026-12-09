"""Integration tests for IP rate limiting in authentication (Issue #3546).

Tests cover:
- Local login IP rate limiting
- LDAP login IP rate limiting
- Dual dimension independence
- Response code unification
"""

from unittest.mock import patch

import pytest


class TestLocalLoginIPRateLimit:
    """Integration tests for local login IP rate limiting."""

    def test_ip_rate_limit_blocks_login(self, tmp_db):
        """IP rate limit should block login after threshold."""
        from app.services import auth_service
        from app.services.auth_service import (
            _check_ip_rate_limit,
            _get_ip_rate_limiter,
            _record_ip_login_failure,
        )

        auth_service._security_settings_cache.clear()

        # Mock the settings to have low threshold
        with pytest.MonkeyPatch.context() as m:
            m.setattr(
                "app.services.auth_service._get_ip_rate_limit_settings",
                lambda: {
                    "max_ip_failures": 3,
                    "window_seconds": 300,
                    "whitelist": [],
                },
            )

            # Reset the global limiter to pick up new settings
            auth_service._ip_login_rate_limiter = None

            # Clear the rate limiter
            limiter = _get_ip_rate_limiter()
            limiter.clear()

            client_ip = "192.168.1.100"

            # Record 3 failures
            _record_ip_login_failure(client_ip)
            _record_ip_login_failure(client_ip)
            _record_ip_login_failure(client_ip)

            # Now check should fail
            is_allowed, error = _check_ip_rate_limit(client_ip)
            assert is_allowed is False
            assert "Too many" in error

    def test_ip_rate_limit_independent_of_username(self, tmp_db):
        """IP rate limit should be independent of username lockout."""
        from app.services import auth_service
        from app.services.auth_service import (
            _check_ip_rate_limit,
            _check_login_lockout,
            _get_ip_rate_limiter,
            _record_failed_login,
            _record_ip_login_failure,
        )

        auth_service._security_settings_cache.clear()

        with pytest.MonkeyPatch.context() as m:
            m.setattr(
                "app.services.auth_service._get_ip_rate_limit_settings",
                lambda: {
                    "max_ip_failures": 5,
                    "window_seconds": 300,
                    "whitelist": [],
                },
            )

            # Reset the global limiter to pick up new settings
            auth_service._ip_login_rate_limiter = None

            limiter = _get_ip_rate_limiter()
            limiter.clear()

            # Record IP failures for one IP
            for _ in range(5):
                _record_ip_login_failure("192.168.1.1")

            # Different IP should still be allowed
            assert _check_ip_rate_limit("192.168.1.2")[0] is True

            # Username lockout should not affect IP check
            _record_failed_login("testuser")
            assert _check_ip_rate_limit("192.168.1.2")[0] is True


class TestLDAPLoginIPRateLimit:
    """Integration tests for LDAP login IP rate limiting."""

    def test_ldap_credential_error_records_ip_failure(self):
        """LDAP credential error should record IP failure."""
        from app.services.auth_service import _get_ip_rate_limiter, _record_ip_login_failure

        limiter = _get_ip_rate_limiter()
        limiter.clear()

        # This is tested at the route level in unit tests
        # Here we just verify the function exists and works
        _record_ip_login_failure("192.168.1.1")
        _record_ip_login_failure("192.168.1.1")

        # Check internal state
        normalized = "192.168.1.1"  # IPv4 not normalized
        with limiter._lock:
            count = len(limiter._cache.get(normalized, []))
            assert count == 2


# Fixture for auth client with auth_bp registered
@pytest.fixture
def auth_app(tmp_db):
    """Create Flask app with auth blueprint registered and tmp_db patched."""
    from flask import Flask

    import app.repositories.database as db_mod
    from app.routes.auth import auth_bp

    orig_adapt_sql = db_mod.adapt_sql
    db_mod.adapt_sql = lambda q: q

    app = Flask(__name__)
    # auth_bp already has /auth prefix in its routes, so no url_prefix needed
    app.register_blueprint(auth_bp)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key"

    yield app, tmp_db

    db_mod.adapt_sql = orig_adapt_sql


class TestResponseCodeUnification:
    """Tests for response code unification to prevent enumeration."""

    def test_ip_rate_limit_returns_429(self, auth_app):
        """IP rate limit should return 429."""
        from app.services import auth_service
        from app.services.auth_service import _get_ip_rate_limiter, _record_ip_login_failure

        app, tmp_db = auth_app
        auth_service._security_settings_cache.clear()

        # Mock low threshold
        with pytest.MonkeyPatch.context() as m:
            m.setattr(
                "app.services.auth_service._get_ip_rate_limit_settings",
                lambda: {
                    "max_ip_failures": 2,
                    "window_seconds": 300,
                    "whitelist": [],
                },
            )
            auth_service._ip_login_rate_limiter = None

            limiter = _get_ip_rate_limiter()
            limiter.clear()

            # Record failures to trigger IP rate limit
            _record_ip_login_failure("127.0.0.1")
            _record_ip_login_failure("127.0.0.1")

            # Mock database for the login endpoint
            with patch("app.repositories.database.Database") as mock_db_class:
                mock_db_class.return_value = tmp_db
                with patch("app.services.auth_service._get_security_settings") as mock_settings:
                    mock_settings.return_value = {
                        "session_timeout": 30,
                        "max_login_attempts": 5,
                        "lockout_duration_minutes": 15,
                        "ip_rate_limit_max_failures": 20,
                        "ip_rate_limit_window_seconds": 300,
                        "ip_rate_limit_whitelist": [],
                        "trusted_proxies": [],
                    }

                    client = app.test_client()
                    # Try to login - should be rate limited
                    response = client.post(
                        "/auth/login",
                        json={"username": "testuser", "password": "testpass"},
                    )
                    assert response.status_code == 429
                    assert "Too many" in response.get_json()["error"]

    def test_credential_error_returns_401_status_code(self, auth_app):
        """Credential error should return 401 status code with generic error message.

        Issue #3570: HTTP endpoint test for wrong credentials.
        """
        from app.services import auth_service

        app, tmp_db = auth_app
        auth_service._security_settings_cache.clear()

        with pytest.MonkeyPatch.context() as m:
            # Mock lockout check to allow login attempt
            m.setattr(
                "app.routes.auth._check_login_lockout_with_ip",
                lambda username, ip: (True, None, None),
            )
            # Mock auth_service.login to return credential error
            m.setattr(
                "app.routes.auth.auth_service.login",
                lambda username, password, verify_func: (None, "Invalid username or password"),
            )

            with patch("app.repositories.database.Database") as mock_db_class:
                mock_db_class.return_value = tmp_db

                client = app.test_client()
                response = client.post(
                    "/auth/login",
                    json={"username": "testuser", "password": "wrongpass"},
                )
                assert response.status_code == 401
                assert response.get_json()["error"] == "Invalid username or password"

    def test_policy_denial_returns_401_not_403(self, auth_app):
        """Policy denial should return 401, not 403, to prevent enumeration.

        Issue #3570: Disabled account must return 401 with generic error message.
        """
        from app.services import auth_service

        app, tmp_db = auth_app
        auth_service._security_settings_cache.clear()

        with pytest.MonkeyPatch.context() as m:
            # Mock lockout check to allow login attempt
            m.setattr(
                "app.routes.auth._check_login_lockout_with_ip",
                lambda username, ip: (True, None, None),
            )
            # Mock auth_service.login to return account disabled (policy denial)
            m.setattr(
                "app.routes.auth.auth_service.login",
                lambda username, password, verify_func: (None, "Account is disabled"),
            )

            with patch("app.repositories.database.Database") as mock_db_class:
                mock_db_class.return_value = tmp_db

                client = app.test_client()
                response = client.post(
                    "/auth/login",
                    json={"username": "disableduser", "password": "anypass"},
                )
                # Key assertion: must be 401, not 403
                assert response.status_code == 401
                # Must NOT expose "Account is disabled"
                assert response.get_json()["error"] == "Invalid username or password"

    def test_username_lockout_returns_429(self, auth_app):
        """Username lockout should return 429 status code.

        Issue #3570: HTTP endpoint test for username-level lockout.
        This is distinct from IP rate limit (test_ip_rate_limit_returns_429).
        """
        from app.services import auth_service

        app, tmp_db = auth_app
        auth_service._security_settings_cache.clear()

        with pytest.MonkeyPatch.context() as m:
            # Mock lockout check to return username locked
            m.setattr(
                "app.routes.auth._check_login_lockout_with_ip",
                lambda username, ip: (
                    False,
                    "Account temporarily locked. Try again in 5 minutes.",
                    "username_locked",
                ),
            )

            with patch("app.repositories.database.Database") as mock_db_class:
                mock_db_class.return_value = tmp_db

                client = app.test_client()
                response = client.post(
                    "/auth/login",
                    json={"username": "lockeduser", "password": "anypass"},
                )
                assert response.status_code == 429
                error_msg = response.get_json()["error"].lower()
                assert "locked" in error_msg or "too many" in error_msg


class TestWhitelistExemption:
    """Tests for IP whitelist exemption."""

    def test_whitelist_ip_exempt_from_rate_limit(self):
        """Whitelisted IP should be exempt from IP rate limit."""
        from app.services.auth_service import _IPLoginRateLimiter

        limiter = _IPLoginRateLimiter(
            max_failures=2,
            window_seconds=60,
            whitelist=["10.0.0.0/8", "192.168.0.0/16"],
        )

        # Record many failures for whitelisted IP
        for _ in range(10):
            limiter.record_failure("10.0.0.1")

        # Should still be allowed
        assert limiter.is_allowed("10.0.0.1")

        # Non-whitelisted IP should be blocked
        limiter.record_failure("203.0.113.1")
        limiter.record_failure("203.0.113.1")
        assert not limiter.is_allowed("203.0.113.1")


# Helper function import for tests
def _check_ip_rate_limit(ip: str):
    """Import helper for tests."""
    from app.services.auth_service import _check_ip_rate_limit as _check

    return _check(ip)
