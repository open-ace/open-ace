"""
LDAP injection escaping tests (Issue #3541).

Tests for LDAP DN and filter value escaping functions per RFC 4514 and RFC 4515.
These functions are the sole defense against LDAP injection attacks.
"""

import re
from unittest.mock import MagicMock, patch

import pytest

from app.modules.sso.ldap import (
    _escape_ldap_dn_value,
    _escape_ldap_filter_value,
    LDAPProvider,
)
from app.modules.sso.provider import SSOProviderConfig

pytestmark = [pytest.mark.issue(3541), pytest.mark.security]


# =============================================================================
# DN Escaping Tests (RFC 4514)
# =============================================================================


class TestEscapeLDAPDNValue:
    """Test _escape_ldap_dn_value per RFC 4514 Section 2.4."""

    @pytest.mark.parametrize(
        "input_value,expected_output,description",
        [
            # RFC 4514 special characters
            (",", "\\2c", "comma"),
            ("=", "\\3d", "equals sign"),
            ("+", "\\2b", "plus sign"),
            ("<", "\\3c", "less than"),
            (">", "\\3e", "greater than"),
            ("#", "\\23", "hash/number sign"),
            (";", "\\3b", "semicolon"),
            ('"', "\\22", "double quote"),
            # Backslash must be escaped first (double backslash in output)
            ("\\", "\\\\", "backslash"),
            # Leading/trailing spaces
            (" leading", "\\20leading", "leading space"),
            ("trailing ", "trailing\\20", "trailing space"),
            (" both ", "\\20both\\20", "both leading and trailing spaces"),
            # Empty string
            ("", "", "empty string"),
            # Combined scenarios
            ("John, Doe", "John\\2c Doe", "comma in name"),
            ("O'Reilly", "O'Reilly", "apostrophe is not special"),
            ("CN=Test", "CN\\3dTest", "equals in value"),
            # Non-ASCII characters (should pass through unchanged)
            ("用户", "用户", "Chinese characters"),
            ("日本語", "日本語", "Japanese characters"),
            ("😊", "😊", "emoji"),
        ],
    )
    def test_dn_escape_special_characters(self, input_value, expected_output, description):
        """Test DN value escaping for RFC 4514 special characters."""
        result = _escape_ldap_dn_value(input_value)
        assert result == expected_output, f"Failed for {description}: {input_value!r}"

    def test_dn_escape_output_format_is_single_backslash(self):
        """Verify output format uses single backslash + hex, not double backslash + hex."""
        # Test that comma becomes \2c (single backslash, 2, c)
        result = _escape_ldap_dn_value(",")
        # The result should be exactly 4 characters: \, 2, c (but \ needs escaping in string)
        assert result == "\\2c"
        # Verify it doesn't match double backslash pattern like \\2c
        assert not re.match(r"\\\\[0-9a-f]{2}", result)

    def test_dn_escape_preserves_normal_characters(self):
        """Test that normal characters pass through unchanged."""
        normal = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789"
        result = _escape_ldap_dn_value(normal)
        assert result == normal

    def test_dn_escape_injection_payload(self):
        """Test that common LDAP injection payloads are properly escaped."""
        # Attempt to inject additional RDN
        payload = "admin,ou=admins,dc=example,dc=com"
        result = _escape_ldap_dn_value(payload)
        # The comma should be escaped
        assert "\\2c" in result
        # Verify no unescaped comma remains
        assert result.count(",") == 0

    def test_dn_escape_backslash_first(self):
        """Test that backslash is escaped before other characters (per RFC 4514)."""
        # Input with backslash followed by special character
        payload = "\\,"
        result = _escape_ldap_dn_value(payload)
        # Backslash becomes \\, comma becomes \2c
        assert result == "\\\\\\2c"


# =============================================================================
# Filter Escaping Tests (RFC 4515)
# =============================================================================


class TestEscapeLDAPFilterValue:
    """Test _escape_ldap_filter_value per RFC 4515 Section 3."""

    @pytest.mark.parametrize(
        "input_value,expected_output,description",
        [
            # RFC 4515 special characters
            ("*", "\\2a", "asterisk"),
            ("(", "\\28", "opening parenthesis"),
            (")", "\\29", "closing parenthesis"),
            ("\\", "\\5c", "backslash"),
            # NUL character
            ("\x00", "\\00", "NUL character"),
            # Empty string
            ("", "", "empty string"),
            # Normal characters pass through
            ("username", "username", "normal text"),
            ("test@example.com", "test@example.com", "email address"),
            # Non-ASCII characters (should pass through unchanged)
            ("用户", "用户", "Chinese characters"),
        ],
    )
    def test_filter_escape_special_characters(self, input_value, expected_output, description):
        """Test filter value escaping for RFC 4515 special characters."""
        result = _escape_ldap_filter_value(input_value)
        assert result == expected_output, f"Failed for {description}: {input_value!r}"

    @pytest.mark.parametrize(
        "input_value,expected_output,description",
        [
            # Classic injection payloads
            ("*)(uid=*", "\\2a\\29\\28uid=\\2a", "wildcard injection"),
            ("*)(objectClass=*", "\\2a\\29\\28objectClass=\\2a", "objectClass injection"),
            ("))(cn=(", "\\29\\29\\28cn=\\28", "nested parentheses"),
            ("admin)(|(uid=*", "admin\\29\\28|\\28uid=\\2a", "OR bypass attempt"),
            ("*)(|(cn=*)(cn=*", "\\2a\\29\\28|\\28cn=\\2a\\29\\28cn=\\2a", "complex bypass"),
            # NUL injection
            ("admin\x00", "admin\\00", "NUL truncation attempt"),
            # Combined special characters
            ("test*)\\(", "test\\2a\\29\\5c\\28", "multiple special chars"),
        ],
    )
    def test_filter_escape_injection_payloads(self, input_value, expected_output, description):
        """Test that common LDAP filter injection payloads are properly escaped."""
        result = _escape_ldap_filter_value(input_value)
        assert result == expected_output, f"Failed for {description}: {input_value!r}"

    def test_filter_escape_preserves_normal_characters(self):
        """Test that normal characters pass through unchanged."""
        normal = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-@"
        result = _escape_ldap_filter_value(normal)
        assert result == normal

    def test_filter_escape_output_format(self):
        r"""Verify filter escape uses correct \xx format."""
        result = _escape_ldap_filter_value("*")
        assert result == "\\2a"
        # Verify no unescaped special characters remain
        assert "*" not in result
        assert "(" not in _escape_ldap_filter_value("(")
        assert ")" not in _escape_ldap_filter_value(")")


# =============================================================================
# Injection Prevention Tests
# =============================================================================


class TestLDAPInjectionPrevention:
    """Test that escaped values are safe for embedding in LDAP constructs."""

    def test_escaped_dn_value_safe_in_dn(self):
        """Verify escaped DN value doesn't corrupt DN structure."""
        malicious = "admin,ou=admins,dc=evil,dc=com"
        escaped = _escape_ldap_dn_value(malicious)
        dn = f"cn={escaped},ou=users,dc=example,dc=com"

        # Count commas - should be exactly 3 (structural separators from base DN)
        # The commas in the malicious input should be escaped, not counted as separators
        assert dn.count(",") == 3
        # Verify the injected OU is not present
        assert "ou=admins" not in dn
        assert "dc=evil" not in dn

    def test_escaped_filter_value_safe_in_filter(self):
        """Verify escaped filter value doesn't corrupt filter structure."""
        malicious = "admin*)(objectClass=*"
        escaped = _escape_ldap_filter_value(malicious)
        search_filter = f"(uid={escaped})"
        
        # Verify the filter structure is preserved
        assert search_filter.startswith("(uid=")
        assert search_filter.endswith(")")
        # Verify no unescaped special characters in the value portion
        inner = search_filter[5:-1]  # Extract value between (uid= and )
        assert "*" not in inner
        assert "(" not in inner
        assert ")" not in inner

    def test_combined_attack_payload_dn(self):
        """Test complex attack payloads against DN escaping."""
        # Try to escape the DN and inject a new RDN
        payload = "cn=hacker+objectClass=*,ou=users,dc=example,dc=com"
        escaped = _escape_ldap_dn_value(payload)
        
        # Verify equals and plus are escaped
        assert "\\3d" in escaped or "=" not in escaped
        assert "\\2b" in escaped or "+" not in escaped

    def test_combined_attack_payload_filter(self):
        """Test complex attack payloads against filter escaping."""
        # Try to bypass authentication with filter injection
        payload = "admin)(&(objectClass=*"
        escaped = _escape_ldap_filter_value(payload)
        
        # Verify filter structure characters are escaped
        assert "\\29" in escaped or ")" not in escaped
        assert "\\28" in escaped or "(" not in escaped


# =============================================================================
# Call Chain Tests
# =============================================================================


class TestBuildUserDnUsesEscaping:
    """Test that _build_user_dn uses the escaping function correctly."""

    @pytest.fixture
    def ldap_provider(self):
        """Create a basic LDAP provider for testing."""
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "ou=users,dc=example,dc=com",
                "username_attr": "uid",
            },
        )
        return LDAPProvider(config)

    def test_build_user_dn_escapes_special_characters(self, ldap_provider):
        """Test that _build_user_dn escapes special characters in username."""
        # Username with comma (injection attempt)
        malicious = "admin,ou=admins,dc=evil"
        dn = ldap_provider._build_user_dn(malicious)
        
        # Verify the comma is escaped
        assert "\\2c" in dn
        # Verify DN structure is correct
        assert dn.startswith("uid=")
        assert dn.endswith(",ou=users,dc=example,dc=com")
        # Verify no unescaped comma in the username portion
        username_portion = dn.split(",ou=users")[0].replace("uid=", "")
        assert "," not in username_portion or "\\2c" in username_portion

    def test_build_user_dn_normal_username(self, ldap_provider):
        """Test that _build_user_dn works correctly for normal usernames."""
        username = "johndoe"
        dn = ldap_provider._build_user_dn(username)
        
        assert dn == f"uid={username},ou=users,dc=example,dc=com"


class TestSearchForUserUsesEscaping:
    """Test that _search_for_user uses the escaping function correctly."""

    @pytest.fixture
    def ldap_provider(self):
        """Create a basic LDAP provider for testing."""
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
                "bind_password": "pw",
                "username_attr": "uid",
                "user_filter": "(&(objectClass={object_class})({username_attr}={username}))",
            },
        )
        provider = LDAPProvider(config)
        return provider

    def test_search_for_user_escapes_filter_value(self, ldap_provider):
        """Test that _search_for_user escapes the username in the filter."""
        # Username with injection attempt
        malicious = "admin*)(uid=*"
        
        mock_server = MagicMock()
        mock_connection = MagicMock()
        mock_connection.entries = []
        mock_connection.unbind = MagicMock()
        
        with patch("ldap3.Server", return_value=mock_server):
            with patch.object(ldap_provider, "open_connection", return_value=mock_connection):
                ldap_provider._search_for_user(mock_server, malicious)
                
                # Verify search was called
                assert mock_connection.search.called
                # Get the filter used in the search
                call_args = mock_connection.search.call_args
                search_filter = call_args[1]["search_filter"]
                
                # Verify the injection payload was escaped
                assert "\\2a" in search_filter  # * escaped
                assert "\\29" in search_filter  # ) escaped
                assert "\\28" in search_filter  # ( escaped

    def test_search_for_user_normal_username(self, ldap_provider):
        """Test that _search_for_user works correctly for normal usernames."""
        username = "johndoe"
        
        mock_server = MagicMock()
        mock_entry = MagicMock()
        mock_entry.entry_dn = f"uid={username},ou=users,dc=example,dc=com"
        mock_connection = MagicMock()
        mock_connection.entries = [mock_entry]
        mock_connection.unbind = MagicMock()
        
        with patch("ldap3.Server", return_value=mock_server):
            with patch.object(ldap_provider, "open_connection", return_value=mock_connection):
                user_dn, entry = ldap_provider._search_for_user(mock_server, username)
                
                assert user_dn == mock_entry.entry_dn
                assert entry == mock_entry
