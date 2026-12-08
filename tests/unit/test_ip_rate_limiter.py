"""Unit tests for IP rate limiting functionality (Issue #3546).

Tests cover:
- IP rate limiter core logic
- IPv6 normalization
- IP retrieval with reverse proxy support
- Whitelist exemption
"""

import time
from unittest.mock import MagicMock, patch

import pytest


class TestIPRateLimiter:
    """Tests for _IPLoginRateLimiter class."""

    def test_new_ip_allowed(self):
        """New IP should be allowed initially."""
        from app.services.auth_service import _IPLoginRateLimiter

        limiter = _IPLoginRateLimiter(max_failures=5, window_seconds=60)
        assert limiter.is_allowed("192.168.1.1")

    def test_ip_blocked_after_max_failures(self):
        """IP should be blocked after reaching max failures."""
        from app.services.auth_service import _IPLoginRateLimiter

        limiter = _IPLoginRateLimiter(max_failures=3, window_seconds=60)
        limiter.record_failure("192.168.1.1")
        limiter.record_failure("192.168.1.1")
        assert limiter.is_allowed("192.168.1.1")  # 2 failures, still allowed
        limiter.record_failure("192.168.1.1")
        assert not limiter.is_allowed("192.168.1.1")  # 3 failures, blocked

    def test_window_expiry_allows_again(self):
        """IP should be allowed again after window expires."""
        from app.services.auth_service import _IPLoginRateLimiter

        # Use a very short window for testing
        limiter = _IPLoginRateLimiter(max_failures=2, window_seconds=1)
        limiter.record_failure("192.168.1.1")
        limiter.record_failure("192.168.1.1")
        assert not limiter.is_allowed("192.168.1.1")

        # Wait for window to expire
        time.sleep(1.1)
        assert limiter.is_allowed("192.168.1.1")

    def test_multiple_ips_independent(self):
        """Different IPs should have independent counters."""
        from app.services.auth_service import _IPLoginRateLimiter

        limiter = _IPLoginRateLimiter(max_failures=2, window_seconds=60)
        limiter.record_failure("192.168.1.1")
        limiter.record_failure("192.168.1.1")
        assert not limiter.is_allowed("192.168.1.1")

        # Different IP should still be allowed
        assert limiter.is_allowed("192.168.1.2")
        limiter.record_failure("192.168.1.2")
        limiter.record_failure("192.168.1.2")
        assert not limiter.is_allowed("192.168.1.2")

    def test_whitelist_exempt(self):
        """Whitelisted IPs should be exempt from rate limiting."""
        from app.services.auth_service import _IPLoginRateLimiter

        limiter = _IPLoginRateLimiter(max_failures=2, window_seconds=60, whitelist=["10.0.0.0/8"])

        # Non-whitelisted IP
        limiter.record_failure("192.168.1.1")
        limiter.record_failure("192.168.1.1")
        assert not limiter.is_allowed("192.168.1.1")

        # Whitelisted IP
        assert limiter.is_in_whitelist("10.0.0.1")
        assert limiter.is_allowed("10.0.0.1")
        # Even after many failures
        for _ in range(10):
            limiter.record_failure("10.0.0.1")
        assert limiter.is_allowed("10.0.0.1")

    def test_lru_cleanup(self):
        """Cache should clean up when exceeding max entries."""
        from app.services.auth_service import _IPLoginRateLimiter

        limiter = _IPLoginRateLimiter(max_failures=100, window_seconds=60)
        # Clear any existing entries
        limiter.clear()

        # Add many unique IPs
        for i in range(10001):
            limiter.record_failure(f"192.168.{i // 256}.{i % 256}")

        # Cache should have been cleaned up (less than max entries)
        with limiter._lock:
            assert len(limiter._cache) < 10001


class TestIPv6Normalization:
    """Tests for IPv6 address normalization."""

    def test_ipv4_unchanged(self):
        """IPv4 addresses should not be normalized."""
        from app.services.auth_service import _normalize_ip_for_rate_limit

        assert _normalize_ip_for_rate_limit("192.168.1.1") == "192.168.1.1"
        assert _normalize_ip_for_rate_limit("10.0.0.1") == "10.0.0.1"
        assert _normalize_ip_for_rate_limit("127.0.0.1") == "127.0.0.1"

    def test_ipv6_normalized_to_64_prefix(self):
        """IPv6 addresses should be normalized to /64 prefix."""
        from app.services.auth_service import _normalize_ip_for_rate_limit

        # Full IPv6 address
        normalized = _normalize_ip_for_rate_limit("2001:0db8:85a3:0000:0000:8a2e:0370:7334")
        assert normalized.endswith("::/64")
        assert normalized.startswith("2001:db8:85a3::")

    def test_ipv6_short_form(self):
        """IPv6 short form should also be normalized."""
        from app.services.auth_service import _normalize_ip_for_rate_limit

        normalized = _normalize_ip_for_rate_limit("2001:db8::1:2:3:4")
        assert normalized.endswith("::/64")

    def test_ipv6_loopback(self):
        """IPv6 loopback should be normalized."""
        from app.services.auth_service import _normalize_ip_for_rate_limit

        normalized = _normalize_ip_for_rate_limit("::1")
        assert normalized.endswith("::/64")


class TestIPCIDRCheck:
    """Tests for IP CIDR range checking."""

    def test_ip_in_cidr(self):
        """Test IP is in CIDR range."""
        from app.services.auth_service import _is_ip_in_cidr

        assert _is_ip_in_cidr("10.0.0.1", "10.0.0.0/8")
        assert _is_ip_in_cidr("10.255.255.255", "10.0.0.0/8")
        assert _is_ip_in_cidr("192.168.1.100", "192.168.0.0/16")

    def test_ip_not_in_cidr(self):
        """Test IP is not in CIDR range."""
        from app.services.auth_service import _is_ip_in_cidr

        assert not _is_ip_in_cidr("10.0.0.1", "192.168.0.0/16")
        assert not _is_ip_in_cidr("172.16.0.1", "10.0.0.0/8")

    def test_ipv6_in_cidr(self):
        """Test IPv6 CIDR matching."""
        from app.services.auth_service import _is_ip_in_cidr

        assert _is_ip_in_cidr("2001:db8::1", "2001:db8::/32")
        assert not _is_ip_in_cidr("2001:db9::1", "2001:db8::/32")

    def test_invalid_ip(self):
        """Invalid IP should return False."""
        from app.services.auth_service import _is_ip_in_cidr

        assert not _is_ip_in_cidr("invalid", "10.0.0.0/8")

    def test_invalid_cidr(self):
        """Invalid CIDR should return False."""
        from app.services.auth_service import _is_ip_in_cidr

        assert not _is_ip_in_cidr("10.0.0.1", "invalid")


class TestGetClientIP:
    """Tests for client IP retrieval with reverse proxy support."""

    def test_direct_access(self):
        """Without trusted proxies, should use remote_addr."""
        from app.services.auth_service import _get_client_ip

        mock_request = MagicMock()
        mock_request.remote_addr = "192.168.1.1"
        mock_request.headers = {}

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={
                "trusted_proxies": [],
                "max_ip_failures": 20,
                "window_seconds": 300,
                "whitelist": [],
            },
        ):
            ip = _get_client_ip(mock_request)
            assert ip == "192.168.1.1"

    def test_trusted_proxy_x_forwarded_for(self):
        """With trusted proxy, should use X-Forwarded-For."""
        from app.services.auth_service import _get_client_ip

        mock_request = MagicMock()
        mock_request.remote_addr = "10.0.0.1"  # Trusted proxy
        mock_request.headers = {"X-Forwarded-For": "203.0.113.1, 10.0.0.1"}

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={
                "trusted_proxies": ["10.0.0.0/8"],
                "max_ip_failures": 20,
                "window_seconds": 300,
                "whitelist": [],
            },
        ):
            ip = _get_client_ip(mock_request)
            assert ip == "203.0.113.1"

    def test_untrusted_proxy_ignores_header(self):
        """Untrusted proxy should have its header ignored."""
        from app.services.auth_service import _get_client_ip

        mock_request = MagicMock()
        mock_request.remote_addr = "203.0.113.1"  # Not a trusted proxy
        mock_request.headers = {"X-Forwarded-For": "10.0.0.1, 203.0.113.1"}

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={
                "trusted_proxies": ["10.0.0.0/8"],
                "max_ip_failures": 20,
                "window_seconds": 300,
                "whitelist": [],
            },
        ):
            ip = _get_client_ip(mock_request)
            assert ip == "203.0.113.1"

    def test_x_real_ip_fallback(self):
        """Should use X-Real-IP if X-Forwarded-For is missing."""
        from app.services.auth_service import _get_client_ip

        mock_request = MagicMock()
        mock_request.remote_addr = "10.0.0.1"
        mock_request.headers = {"X-Real-IP": "203.0.113.2"}

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={
                "trusted_proxies": ["10.0.0.0/8"],
                "max_ip_failures": 20,
                "window_seconds": 300,
                "whitelist": [],
            },
        ):
            ip = _get_client_ip(mock_request)
            assert ip == "203.0.113.2"


class TestCheckIPRateLimit:
    """Tests for IP rate limit check function."""

    def test_allowed_ip(self):
        """Allowed IP should return (True, None)."""
        import app.services.auth_service as auth_module
        from app.services.auth_service import _check_ip_rate_limit

        # Reset global limiter to ensure clean state
        auth_module._ip_login_rate_limiter = None

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={"max_ip_failures": 20, "window_seconds": 300, "whitelist": []},
        ):
            # Clear the limiter
            from app.services.auth_service import _get_ip_rate_limiter

            _get_ip_rate_limiter().clear()

            is_allowed, error = _check_ip_rate_limit("192.168.1.1")
            assert is_allowed is True
            assert error is None

    def test_blocked_ip(self):
        """Blocked IP should return (False, error_message)."""
        # Reset global limiter to ensure clean state
        import app.services.auth_service as auth_module
        from app.services.auth_service import (
            _check_ip_rate_limit,
            _get_ip_rate_limiter,
            _ip_login_rate_limiter,
            _record_ip_login_failure,
        )

        auth_module._ip_login_rate_limiter = None

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={"max_ip_failures": 2, "window_seconds": 300, "whitelist": []},
        ):
            limiter = _get_ip_rate_limiter()
            limiter.clear()

            # Record failures
            _record_ip_login_failure("192.168.1.1")
            _record_ip_login_failure("192.168.1.1")

            # Should be blocked now
            is_allowed, error = _check_ip_rate_limit("192.168.1.1")
            assert is_allowed is False
            assert "Too many" in error


class TestCheckLoginLockoutWithIP:
    """Tests for combined lockout check."""

    def test_both_checks_pass(self):
        """Should return (True, None, None) when both checks pass."""
        import app.services.auth_service as auth_module
        from app.services.auth_service import _check_login_lockout_with_ip

        # Reset global limiter to ensure clean state
        auth_module._ip_login_rate_limiter = None

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={"max_ip_failures": 20, "window_seconds": 300, "whitelist": []},
        ):
            from app.services.auth_service import _get_ip_rate_limiter

            _get_ip_rate_limiter().clear()

            with patch(
                "app.services.auth_service._check_login_lockout",
                return_value=(False, None),
            ):
                is_allowed, error, denied_reason = _check_login_lockout_with_ip(
                    "testuser", "192.168.1.1"
                )
                assert is_allowed is True
                assert error is None
                assert denied_reason is None

    def test_ip_rate_limit_triggered(self):
        """Should return (False, error, 'ip_rate_limit') when IP rate limit triggers."""
        import app.services.auth_service as auth_module
        from app.services.auth_service import (
            _check_login_lockout_with_ip,
            _get_ip_rate_limiter,
            _record_ip_login_failure,
        )

        # Reset global limiter to ensure clean state
        auth_module._ip_login_rate_limiter = None

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={"max_ip_failures": 2, "window_seconds": 300, "whitelist": []},
        ):
            limiter = _get_ip_rate_limiter()
            limiter.clear()

            # Record failures
            _record_ip_login_failure("192.168.1.1")
            _record_ip_login_failure("192.168.1.1")

            is_allowed, error, denied_reason = _check_login_lockout_with_ip(
                "testuser", "192.168.1.1"
            )
            assert is_allowed is False
            assert "Too many" in error
            assert denied_reason == "ip_rate_limit"

    def test_username_lockout_triggered(self):
        """Should return (False, error, 'username_locked') when username lockout triggers."""
        import app.services.auth_service as auth_module
        from app.services.auth_service import _check_login_lockout_with_ip

        # Reset global limiter to ensure clean state
        auth_module._ip_login_rate_limiter = None

        with patch(
            "app.services.auth_service._get_ip_rate_limit_settings",
            return_value={"max_ip_failures": 20, "window_seconds": 300, "whitelist": []},
        ):
            from app.services.auth_service import _get_ip_rate_limiter

            _get_ip_rate_limiter().clear()

            with patch(
                "app.services.auth_service._check_login_lockout",
                return_value=(True, "Account temporarily locked"),
            ):
                is_allowed, error, denied_reason = _check_login_lockout_with_ip(
                    "lockeduser", "192.168.1.1"
                )
                assert is_allowed is False
                assert "locked" in error.lower()
                assert denied_reason == "username_locked"
