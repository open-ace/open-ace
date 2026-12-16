"""
Tests for LDAP provider functionality.

Issue #3505: Active Directory / LDAP integration
Issue #3544: LDAP group-to-role mapping demotion support
"""

import datetime
from unittest.mock import MagicMock, call, patch

import pytest

from app.modules.sso.ldap import (
    LDAP_ATTR_EMAIL,
    LDAP_ATTR_MEMBER_OF,
    LDAP_ATTR_USERNAME,
    LDAP_PORT,
    LDAPS_PORT,
    LdapGroupMapping,
    LDAPProvider,
    RoleMappingResult,
    dn_matches,
    identity_search_attributes,
)
from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory, SSOProviderConfig, SSOUser

pytestmark = [pytest.mark.issue(3505), pytest.mark.issue(3541), pytest.mark.issue(3544)]


class MockLDAPEntry:
    """Mock LDAP entry for testing."""

    def __init__(self, dn: str, attributes: dict):
        self.entry_dn = dn
        self._attributes = attributes

    def __getitem__(self, key):
        if key not in self._attributes:
            raise KeyError(key)
        return MockLDAPValue(self._attributes[key])

    def __contains__(self, key):
        return key in self._attributes

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        if name in self._attributes:
            return MockLDAPValue(self._attributes[name])
        raise AttributeError(name)


class MockLDAPValue:
    """Mock LDAP attribute value."""

    def __init__(self, value):
        if isinstance(value, list):
            self._values = value
            self.value = value[0] if value else None
        else:
            self._values = [value] if value else []
            self.value = value

    @property
    def values(self):
        return self._values


@pytest.fixture
def ldap_config():
    """Basic LDAP provider configuration."""
    return SSOProviderConfig(
        name="test_ldap",
        provider_type="ldap",
        client_id="",
        client_secret="bind_password",
        authorization_url="",
        token_url="",
        extra_params={
            "server_url": "ldap://ldap.example.com",
            "base_dn": "dc=example,dc=com",
            "bind_dn": "cn=admin,dc=example,dc=com",
            "username_attr": "sAMAccountName",
            "use_ssl": False,
            "verify_cert": True,
            "group_mappings": [
                {
                    "group_dn": "cn=admins,ou=groups,dc=example,dc=com",
                    "target_type": "role",
                    "target_value": "tenant_admin",
                    "priority": 10,
                },
                {
                    "group_dn": "cn=users,ou=groups,dc=example,dc=com",
                    "target_type": "team",
                    "target_value": "team-123",
                    "priority": 5,
                },
            ],
        },
    )


@pytest.fixture
def ldap_provider(ldap_config):
    """Create an LDAP provider instance."""
    return LDAPProvider(ldap_config)


class TestLDAPProviderProperties:
    """Test LDAP provider property accessors."""

    def test_server_url(self, ldap_provider):
        assert ldap_provider.server_url == "ldap://ldap.example.com"

    def test_base_dn(self, ldap_provider):
        assert ldap_provider.base_dn == "dc=example,dc=com"

    def test_bind_dn(self, ldap_provider):
        assert ldap_provider.bind_dn == "cn=admin,dc=example,dc=com"

    def test_bind_password(self, ldap_provider):
        assert ldap_provider.bind_password == "bind_password"

    def test_username_attr(self, ldap_provider):
        assert ldap_provider.username_attr == "sAMAccountName"

    def test_use_ssl_default_for_ldap_url(self, ldap_provider):
        # ldap:// URL defaults to no SSL
        assert ldap_provider.use_ssl is False

    def test_use_ssl_default_for_ldaps_url(self):
        config = SSOProviderConfig(
            name="test_ldaps",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        # ldaps:// URL defaults to SSL
        assert provider.use_ssl is True

    def test_verify_cert_default(self, ldap_provider):
        assert ldap_provider.verify_cert is True

    def test_timeout_default(self, ldap_provider):
        assert ldap_provider.timeout == 30

    def test_group_mapping_enabled_default(self, ldap_provider):
        assert ldap_provider.group_mapping_enabled is True


class TestLDAPGroupMappings:
    """Test LDAP group-to-role/team mappings."""

    def test_get_group_mappings(self, ldap_provider):
        mappings = ldap_provider.get_group_mappings()

        assert len(mappings) == 2

        # Sorted by priority (highest first)
        assert mappings[0].group_dn == "cn=admins,ou=groups,dc=example,dc=com"
        assert mappings[0].target_type == "role"
        assert mappings[0].target_value == "tenant_admin"
        assert mappings[0].priority == 10

        assert mappings[1].group_dn == "cn=users,ou=groups,dc=example,dc=com"
        assert mappings[1].target_type == "team"
        assert mappings[1].target_value == "team-123"

    def test_get_group_mappings_empty(self):
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        mappings = provider.get_group_mappings()
        assert mappings == []

    def test_map_groups_to_role(self, ldap_provider):
        member_of = [
            "cn=admins,ou=groups,dc=example,dc=com",
            "cn=users,ou=groups,dc=example,dc=com",
        ]

        # Non-admin user cannot get admin role via group mapping (privilege escalation prevention)
        result = ldap_provider.map_groups_to_role(member_of, current_role="user")
        assert result.role is None  # Blocked because tenant_admin is an admin role
        assert result.action == "keep"

    def test_map_groups_to_role_non_admin_role(self, ldap_provider):
        """Non-admin role can be assigned to non-admin user."""
        # Create a config with a non-admin role mapping
        # Issue #3543: bind_dn and client_secret must both be configured for group mapping
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="bind_password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for group mapping
                "group_mappings": [
                    {
                        "group_dn": "cn=managers,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",  # Non-admin role
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        member_of = ["cn=managers,ou=groups,dc=example,dc=com"]
        result = provider.map_groups_to_role(member_of, current_role="user")
        assert result.role == "manager"  # Non-admin role is allowed
        assert result.action == "upgrade"

    def test_map_groups_to_role_no_match(self, ldap_provider):
        member_of = ["cn=other,ou=groups,dc=example,dc=com"]
        result = ldap_provider.map_groups_to_role(member_of, current_role="user")
        assert result.role is None
        assert result.action == "keep"

    def test_map_groups_to_role_prevents_privilege_escalation(self, ldap_provider):
        """Non-admin user cannot get admin role via group mapping."""
        # Mapping for tenant_admin role
        member_of = ["cn=admins,ou=groups,dc=example,dc=com"]

        # Current role is user (not admin)
        result = ldap_provider.map_groups_to_role(member_of, current_role="user")

        # Should refuse to grant admin role
        assert result.role is None
        assert result.action == "keep"

    def test_map_groups_to_role_allows_admin_to_admin(self, ldap_provider):
        """Admin user can get admin role via group mapping."""
        member_of = ["cn=admins,ou=groups,dc=example,dc=com"]

        # Current role is already tenant_admin
        result = ldap_provider.map_groups_to_role(member_of, current_role="tenant_admin")

        # Should allow
        assert result.role == "tenant_admin"
        assert result.action == "upgrade"

    def test_map_groups_to_teams(self, ldap_provider):
        member_of = [
            "cn=admins,ou=groups,dc=example,dc=com",
            "cn=users,ou=groups,dc=example,dc=com",
        ]

        teams = ldap_provider.map_groups_to_teams(member_of)
        assert teams == ["team-123"]

    # Issue #3541: Additional boundary tests for group mapping

    def test_map_groups_to_role_substring_match(self, ldap_provider):
        """Test that group_dn matching uses RDN-boundary-safe suffix matching.

        Issue #3545: DN matching now uses exact match or suffix match with RDN boundary.
        The suffix match ensures that "ou=admins,dc=example,dc=com" matches
        "cn=john,ou=admins,dc=example,dc=com" because the memberOf DN ends with
        ",ou=admins,dc=example,dc=com" (comma ensures RDN component boundary).

        This prevents false matches like "cn=x" matching "cn=xy,ou=groups".

        Issue #3543: bind_dn and client_secret must both be configured for group mapping.
        """
        # Create a config where group_dn is a valid suffix of member_of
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
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for group mapping
                "group_mappings": [
                    {
                        # This is a valid suffix of the full member_of DN
                        # "cn=john,ou=admins,dc=example,dc=com" ends with ",ou=admins,dc=example,dc=com"
                        "group_dn": "ou=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        # member_of contains the full DN, which ends with the group_dn suffix
        member_of = ["cn=john,ou=admins,dc=example,dc=com"]
        result = provider.map_groups_to_role(member_of, current_role="user")
        # The valid suffix match should work
        assert result.role == "manager"
        assert result.action == "upgrade"

    def test_map_groups_to_role_no_substring_match(self, ldap_provider):
        """Test that unrelated group DNs do not match."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=admin,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        # member_of contains a completely different group
        member_of = ["cn=other,ou=groups,dc=example,dc=com"]
        result = provider.map_groups_to_role(member_of, current_role="user")
        assert result.role is None
        assert result.action == "keep"

    def test_map_groups_to_role_priority_ordering(self):
        """Test that mappings are processed in priority order (highest first)."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=users,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "user",
                        "priority": 1,  # Lower priority
                    },
                    {
                        "group_dn": "cn=managers,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                        "priority": 10,  # Higher priority
                    },
                ],
            },
        )
        provider = LDAPProvider(config)
        mappings = provider.get_group_mappings()

        # Should be sorted by priority (highest first)
        assert mappings[0].priority == 10
        assert mappings[0].target_value == "manager"
        assert mappings[1].priority == 1
        assert mappings[1].target_value == "user"

    def test_map_groups_to_role_negative_priority(self):
        """Test that negative priority values work correctly."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=users,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "user",
                        "priority": -10,  # Negative priority
                    },
                    {
                        "group_dn": "cn=managers,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                        "priority": 0,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)
        mappings = provider.get_group_mappings()

        # 0 is higher than -10
        assert mappings[0].priority == 0
        assert mappings[0].target_value == "manager"
        assert mappings[1].priority == -10
        assert mappings[1].target_value == "user"


class TestRoleDemotionPolicy:
    """Issue #3544: Test role demotion policy configuration and behavior."""

    def test_role_demotion_policy_default(self):
        """Test that role_demotion_policy defaults to 'never'."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                    },
                ],
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_policy == "never"

    def test_role_demotion_policy_on_login(self):
        """Test that role_demotion_policy can be set to 'on_login'."""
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
                "role_demotion_policy": "on_login",
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_policy == "on_login"

    def test_role_demotion_policy_invalid_defaults_to_never(self):
        """Test that invalid role_demotion_policy defaults to 'never' with warning."""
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
                "role_demotion_policy": "invalid_value",
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_policy == "never"

    def test_role_demotion_policy_wrong_type_defaults_to_never(self):
        """Test that non-string role_demotion_policy defaults to 'never'."""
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
                "role_demotion_policy": 123,  # Wrong type
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_policy == "never"

    def test_role_demotion_default_defaults_to_user(self):
        """Test that role_demotion_default defaults to 'user'."""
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
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_default == "user"

    def test_role_demotion_default_can_be_null(self):
        """Test that role_demotion_default can be set to null."""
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
                "role_demotion_default": None,
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_default is None

    def test_role_demotion_default_invalid_defaults_to_user(self):
        """Test that invalid role_demotion_default defaults to 'user'."""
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
                "role_demotion_default": "invalid_role",
            },
        )
        provider = LDAPProvider(config)
        assert provider.role_demotion_default == "user"

    def test_no_match_policy_never_returns_keep(self):
        """Test that with policy=never, no match returns keep action."""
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
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for group_mapping_enabled=True
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "tenant_admin",
                    },
                ],
                "role_demotion_policy": "never",
            },
        )
        provider = LDAPProvider(config)

        # User not in any mapped group
        result = provider.map_groups_to_role(["cn=other,dc=example,dc=com"], current_role="manager")
        assert result.role is None
        assert result.action == "keep"

    def test_no_match_policy_on_login_returns_demote(self):
        """Test that with policy=on_login, no match returns demote action."""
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
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for group_mapping_enabled=True
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "tenant_admin",
                    },
                ],
                "role_demotion_policy": "on_login",
                "role_demotion_default": "user",
            },
        )
        provider = LDAPProvider(config)

        # User not in any mapped group
        result = provider.map_groups_to_role(["cn=other,dc=example,dc=com"], current_role="manager")
        assert result.role == "user"
        assert result.action == "demote"

    def test_no_match_policy_on_login_null_default_returns_keep(self):
        """Test that with policy=on_login and default=null, no match returns keep."""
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
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for group_mapping_enabled=True
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "tenant_admin",
                    },
                ],
                "role_demotion_policy": "on_login",
                "role_demotion_default": None,
            },
        )
        provider = LDAPProvider(config)

        # User not in any mapped group
        result = provider.map_groups_to_role(["cn=other,dc=example,dc=com"], current_role="manager")
        assert result.role is None
        assert result.action == "keep"

    def test_no_group_mappings_returns_keep(self):
        """Test that with no group mappings, result is keep action."""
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
                "role_demotion_policy": "on_login",
            },
        )
        provider = LDAPProvider(config)

        result = provider.map_groups_to_role(["cn=other,dc=example,dc=com"], current_role="manager")
        assert result.role is None
        assert result.action == "keep"

    def test_admin_demotion_protection(self):
        """Test that admin users cannot be demoted to non-admin role."""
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
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for group_mapping_enabled=True
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "tenant_admin",
                    },
                ],
                "role_demotion_policy": "on_login",
                "role_demotion_default": "user",
            },
        )
        provider = LDAPProvider(config)

        # Admin user not in any mapped group - should not be demoted
        result = provider.map_groups_to_role(
            ["cn=other,dc=example,dc=com"], current_role="tenant_admin"
        )
        assert result.role is None
        assert result.action == "keep"

    def test_group_mapping_disabled_returns_keep(self):
        """Test that with group_mapping_enabled=False, result is keep action."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                    },
                ],
                "group_mapping_enabled": False,
                "role_demotion_policy": "on_login",
            },
        )
        provider = LDAPProvider(config)

        result = provider.map_groups_to_role(["cn=admins,dc=example,dc=com"], current_role="user")
        assert result.role is None
        assert result.action == "keep"

    def test_role_mapping_result_dataclass(self):
        """Test RoleMappingResult dataclass behavior."""
        # Test default values
        result1 = RoleMappingResult()
        assert result1.role is None
        assert result1.action == "keep"

        # Test explicit values
        result2 = RoleMappingResult(role="manager", action="upgrade")
        assert result2.role == "manager"
        assert result2.action == "upgrade"

        result3 = RoleMappingResult(role="user", action="demote")
        assert result3.role == "user"
        assert result3.action == "demote"


class TestLDAPBuildServer:
    """Test LDAP server building."""

    def test_build_server_ldap_url(self, ldap_provider):
        with patch("ldap3.Server") as mock_server:
            ldap_provider._build_server()

            mock_server.assert_called_once()
            # ldap3.Server is called with positional args, not kwargs
            call_args = mock_server.call_args[0]
            assert call_args[0] == "ldap.example.com"  # host is first positional arg

    def test_build_server_ldaps_url(self):
        config = SSOProviderConfig(
            name="test_ldaps",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com:636",
                "base_dn": "dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)

        with patch("ldap3.Server") as mock_server:
            provider._build_server()

            call_kwargs = mock_server.call_args[1]
            assert call_kwargs["use_ssl"] is True
            assert call_kwargs["port"] == LDAPS_PORT

    def test_build_server_with_ca_cert(self):
        config = SSOProviderConfig(
            name="test_ldaps",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "ca_cert_path": "/path/to/ca.crt",
            },
        )
        provider = LDAPProvider(config)

        with patch("ldap3.Server") as _mock_server, patch("ldap3.Tls") as mock_tls:
            provider._build_server()

            mock_tls.assert_called()
            tls_call_kwargs = mock_tls.call_args[1]
            assert tls_call_kwargs["ca_certs_file"] == "/path/to/ca.crt"


class TestLDAPAuthentication:
    """Test LDAP user authentication."""

    def test_authenticate_user_not_configured(self):
        """Test authentication when LDAP is not configured."""
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={},  # Missing server_url and base_dn
        )
        provider = LDAPProvider(config)

        result = provider.authenticate_user("testuser", "password")

        assert result.success is False
        assert result.error == "ldap_not_configured"

    def test_authenticate_user_ldap3_not_installed(self, ldap_provider):
        """Test authentication when ldap3 is not installed."""
        with patch.dict("sys.modules", {"ldap3": None}):
            result = ldap_provider.authenticate_user("testuser", "password")

            assert result.success is False
            assert result.error == "ldap_not_configured"

    def test_authenticate_user_success(self, ldap_provider):
        """Test successful LDAP authentication."""
        mock_connection = MagicMock()
        mock_entry = MockLDAPEntry(
            "cn=testuser,ou=users,dc=example,dc=com",
            {
                "sAMAccountName": ["testuser"],
                "mail": ["test@example.com"],
                "displayName": ["Test User"],
                "givenName": ["Test"],
                "sn": ["User"],
                "memberOf": ["cn=users,ou=groups,dc=example,dc=com"],
            },
        )
        mock_connection.entries = [mock_entry]
        mock_connection.unbind = MagicMock()

        with patch("ldap3.Server") as mock_server, patch("ldap3.Connection") as mock_conn_class:

            mock_server.return_value = MagicMock()
            mock_conn_class.return_value = mock_connection

            result = ldap_provider.authenticate_user("testuser", "password")

            assert result.success is True
            assert result.user is not None
            assert result.user.username == "testuser"
            assert result.user.email == "test@example.com"
            assert result.user.name == "Test User"

    def test_authenticate_user_invalid_credentials(self, ldap_provider):
        """Test LDAP authentication with invalid credentials during service account bind.

        Issue #3538: Service account bind failures are DIRECTORY errors, not CREDENTIAL errors,
        because they indicate a directory/service problem, not user credential problem.
        """
        import ldap3

        with patch("ldap3.Server") as mock_server, patch("ldap3.Connection") as mock_conn_class:

            mock_server.return_value = MagicMock()
            # When bind fails with invalid credentials during search (service account bind)
            # This is a directory error, not a user credential error
            mock_conn_class.side_effect = ldap3.core.exceptions.LDAPInvalidCredentialsResult()

            result = ldap_provider.authenticate_user("testuser", "wrongpassword")

            # Issue #3538: Service account bind failure = DIRECTORY error (not CREDENTIAL)
            assert result.success is False
            assert result.error_category == SSOErrorCategory.DIRECTORY
            # Should return an error indicating directory/service issue
            assert result.error in ["ldap_bind_error", "ldap_unexpected_error", "ldap_error"]


class TestLDAPBuildSSOUser:
    """Test building SSOUser from LDAP attributes."""

    def test_build_sso_user_with_all_attributes(self, ldap_provider):
        user_dn = "cn=testuser,ou=users,dc=example,dc=com"
        entry = MockLDAPEntry(
            user_dn,
            {
                "sAMAccountName": ["testuser"],
                "mail": ["test@example.com"],
                "displayName": ["Test User"],
                "givenName": ["Test"],
                "sn": ["User"],
                "memberOf": ["cn=users,ou=groups,dc=example,dc=com"],
            },
        )

        user = ldap_provider._build_sso_user("testuser", entry, user_dn)

        assert user.provider == "test_ldap"
        assert user.provider_user_id == user_dn
        assert user.username == "testuser"
        assert user.email == "test@example.com"
        assert user.name == "Test User"
        assert user.first_name == "Test"
        assert user.last_name == "User"
        assert user.email_verified is True
        assert user.raw_data["user_dn"] == user_dn
        assert user.raw_data["member_of"] == ["cn=users,ou=groups,dc=example,dc=com"]

    def test_build_sso_user_with_minimal_attributes(self, ldap_provider):
        user_dn = "cn=testuser,ou=users,dc=example,dc=com"
        entry = MockLDAPEntry(user_dn, {})

        user = ldap_provider._build_sso_user("testuser", entry, user_dn)

        assert user.username == "testuser"
        assert user.email is None
        assert user.name == "testuser"  # Falls back to username


class TestLDAPTestConnection:
    """Test LDAP connection testing."""

    def test_test_connection_success(self, ldap_provider):
        """Test successful connection test."""
        mock_connection = MagicMock()
        mock_connection.search = MagicMock()
        mock_connection.unbind = MagicMock()

        with patch("ldap3.Server") as mock_server, patch("ldap3.Connection") as mock_conn_class:

            mock_server.return_value = MagicMock()
            mock_conn_class.return_value = mock_connection

            success, error = ldap_provider.test_connection()

            assert success is True
            assert error is None

    def test_test_connection_missing_config(self):
        """Test connection test with missing configuration."""
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={},  # Missing server_url and base_dn
        )
        provider = LDAPProvider(config)

        success, error = provider.test_connection()

        assert success is False
        assert "must be configured" in error


class TestLDAPProviderOAuthMethods:
    """Test that OAuth methods raise NotImplementedError."""

    def test_get_authorization_url_raises(self, ldap_provider):
        with pytest.raises(NotImplementedError):
            ldap_provider.get_authorization_url("state")

    def test_exchange_code_raises(self, ldap_provider):
        with pytest.raises(NotImplementedError):
            ldap_provider.exchange_code("code")

    def test_get_user_info_raises(self, ldap_provider):
        with pytest.raises(NotImplementedError):
            ldap_provider.get_user_info("token")

    def test_refresh_token_raises(self, ldap_provider):
        with pytest.raises(NotImplementedError):
            ldap_provider.refresh_token("refresh")


class TestLDAPStableIdentity:
    """Issue #3505 review I1: stable identity attributes (objectGUID)."""

    def test_identity_attr_defaults_to_dn(self, ldap_provider):
        assert ldap_provider.identity_attr == "dn"

    def test_identity_attr_configurable(self):
        import uuid

        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "identity_attr": "objectGUID",
            },
        )
        provider = LDAPProvider(config)
        assert provider.identity_attr == "objectGUID"

        # bytes objectGUID (AD uses little-endian) -> canonical GUID text
        guid = uuid.uuid4()
        entry = MockLDAPEntry("cn=u,dc=example,dc=com", {"objectGUID": guid.bytes_le})
        resolved = provider.resolve_provider_user_id(entry, entry.entry_dn, "objectGUID")
        assert resolved == str(guid)

        # {GUID} text -> normalised lowercase GUID
        entry2 = MockLDAPEntry(
            "cn=u,dc=example,dc=com", {"objectGUID": "{" + str(guid).upper() + "}"}
        )
        assert provider.resolve_provider_user_id(entry2, entry2.entry_dn, "objectGUID") == str(guid)

        # missing attribute -> DN fallback
        entry3 = MockLDAPEntry("cn=u,dc=example,dc=com", {})
        assert (
            provider.resolve_provider_user_id(entry3, entry3.entry_dn, "objectGUID")
            == entry3.entry_dn
        )


class TestLDAPTransportSecurity:
    """Issue #3505 review P2: StartTLS and plaintext-bind validation."""

    def test_validate_transport_rejects_plaintext_by_default(self):
        err = LDAPProvider.validate_transport(
            {"server_url": "ldap://ldap.example.com", "base_dn": "dc=example,dc=com"}
        )
        assert err is not None
        assert "cleartext" in err

    def test_validate_transport_allows_explicit_plaintext(self):
        err = LDAPProvider.validate_transport(
            {
                "server_url": "ldap://ldap.example.com",
                "allow_plaintext_bind": True,
            }
        )
        assert err is None

    def test_validate_transport_allows_start_tls(self):
        err = LDAPProvider.validate_transport(
            {"server_url": "ldap://ldap.example.com", "start_tls": True}
        )
        assert err is None

    def test_validate_transport_rejects_start_tls_with_ldaps(self):
        err = LDAPProvider.validate_transport(
            {"server_url": "ldaps://ldap.example.com", "start_tls": True}
        )
        assert err is not None
        assert "start_tls" in err

    def test_start_tls_property(self):
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "start_tls": True,
            },
        )
        assert LDAPProvider(config).start_tls is True


class TestLDAPIPv6Url:
    """Issue #3505 review P2: IPv6 literals must not be split by ':'."""

    def test_build_server_ipv6_literal(self):
        config = SSOProviderConfig(
            name="ad6",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://[::1]:3890",
                "base_dn": "dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        with patch("ldap3.Server") as mock_server:
            provider._build_server()
            call_args = mock_server.call_args[0]
            assert call_args[0] == "::1"
            assert mock_server.call_args[1]["port"] == 3890


class TestLDAPRoleWhitelist:
    """Issue #3505 review P2: invalid role mappings must be filtered."""

    def test_invalid_role_mapping_is_dropped(self, ldap_provider):
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "group_mappings": [
                    {"group_dn": "cn=bad,dc=x", "target_type": "role", "target_value": "superuser"},
                    {"group_dn": "cn=good,dc=x", "target_type": "role", "target_value": "manager"},
                ],
            },
        )
        provider = LDAPProvider(config)
        roles = {m.target_value for m in provider.get_group_mappings() if m.target_type == "role"}
        assert roles == {"manager"}
        assert "superuser" not in roles


class TestBuildSyncUserFilter:
    """Issue #3542: user_filter template handling for directory sync."""

    def test_simple_filter_with_username_placeholder(self):
        """Test that {username} is replaced with wildcard for sync."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "user_filter": "(&(objectClass={object_class})({username_attr}={username}))",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        # {username} should be replaced with *, {object_class} with user, {username_attr} with sAMAccountName
        assert result == "(&(objectClass=user)(sAMAccountName=*))"

    def test_complex_filter_or_syntax(self):
        """Test complex filter with OR syntax."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "user_filter": "(|({username_attr}={username})(cn={username}))",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        # Both {username} should be replaced with *
        assert result == "(|(sAMAccountName=*)(cn=*))"

    def test_filter_without_placeholders(self):
        """Test filter without placeholders is returned unchanged."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "user_filter": "(objectClass=person)",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        assert result == "(objectClass=person)"

    def test_default_filter(self):
        """Test default filter when user_filter is not configured."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        # Default filter template filled with defaults
        assert result == "(&(objectClass=user)(sAMAccountName=*))"

    def test_custom_object_class(self):
        """Test that custom object_class is used."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "object_class": "person",
                "user_filter": "(objectClass={object_class})",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        assert result == "(objectClass=person)"

    def test_custom_username_attr(self):
        """Test that custom username_attr is used."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "username_attr": "uid",
                "user_filter": "({username_attr}={username})",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        assert result == "(uid=*)"

    def test_unsupported_placeholder_falls_back(self):
        """Test that unsupported placeholders cause fallback to default."""
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "user_filter": "(objectClass={unknown_placeholder})",
            },
        )
        provider = LDAPProvider(config)
        result = provider.build_sync_user_filter()
        # Should fall back to default filter
        assert result == "(objectClass=user)"

    def test_format_empty_brace_falls_back(self, caplog):
        """Issue #3556: {} 空花括号应回退默认 filter 并记录警告。

        Python str.format() 对空花括号 {} 会抛出 IndexError，
        应被捕获并回退到默认 filter。
        """
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "user_filter": "(cn={})",  # 触发 IndexError
            },
        )
        provider = LDAPProvider(config)
        with caplog.at_level("WARNING"):
            result = provider.build_sync_user_filter()
        assert result == "(objectClass=user)"
        assert "Failed to format user_filter" in caplog.text

    def test_format_numeric_index_falls_back(self, caplog):
        """Issue #3556: {0} 数字索引应回退默认 filter 并记录警告。

        Python str.format() 对数字索引 {0} 会抛出 IndexError，
        应被捕获并回退到默认 filter。
        """
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "user_filter": "(cn={0})",  # 触发 IndexError
            },
        )
        provider = LDAPProvider(config)
        with caplog.at_level("WARNING"):
            result = provider.build_sync_user_filter()
        assert result == "(objectClass=user)"
        assert "Failed to format user_filter" in caplog.text


class TestValidateUserFilterTemplate:
    """Issue #3542: user_filter template validation."""

    def test_no_warnings_for_simple_filter(self):
        """Test that simple filter without placeholders has no warnings."""
        warnings = LDAPProvider.validate_user_filter_template("(objectClass=user)")
        assert warnings == []

    def test_warning_for_username_placeholder(self):
        """Test that {username} placeholder generates a warning."""
        warnings = LDAPProvider.validate_user_filter_template(
            "(&(objectClass=user)(sAMAccountName={username}))"
        )
        assert len(warnings) == 1
        assert "wildcard" in warnings[0].lower()

    def test_warning_for_unsupported_placeholder(self):
        """Test that unsupported placeholders generate warnings."""
        warnings = LDAPProvider.validate_user_filter_template("(cn={unknown})")
        assert len(warnings) == 1
        assert "unsupported" in warnings[0].lower()

    def test_multiple_warnings(self):
        """Test that multiple issues generate multiple warnings."""
        warnings = LDAPProvider.validate_user_filter_template(
            "(&(objectClass=user)(sAMAccountName={username})(cn={unknown}))"
        )
        assert len(warnings) == 2

    def test_empty_filter_no_warnings(self):
        """Test that empty filter has no warnings."""
        warnings = LDAPProvider.validate_user_filter_template("")
        assert warnings == []

    def test_supported_placeholders_no_warnings(self):
        """Test that all supported placeholders are recognized."""
        warnings = LDAPProvider.validate_user_filter_template(
            "(&(objectClass={object_class})({username_attr}={username}))"
        )
        # {username} generates a warning about wildcard replacement
        assert len(warnings) == 1
        assert "wildcard" in warnings[0].lower()


class TestLDAPErrorCategory:
    """Issue #3538: LDAP error category classification.

    Tests that directory errors (connection failure, bind failure, timeout)
    are distinguished from credential errors (user not found, wrong password)
    to prevent incorrect account lockout.
    """

    def test_sso_error_category_enum_values(self):
        """Test SSOErrorCategory enum has expected values."""
        from app.modules.sso.provider import SSOErrorCategory

        assert SSOErrorCategory.CREDENTIAL.value == "credential"
        assert SSOErrorCategory.DIRECTORY.value == "directory"
        assert SSOErrorCategory.POLICY.value == "policy"

    def test_ldap_search_result_dataclass(self):
        """Test LDAPSearchResult dataclass."""
        from app.modules.sso.ldap import LDAPSearchResult
        from app.modules.sso.provider import SSOErrorCategory

        # Success case
        result = LDAPSearchResult(
            user_dn="cn=test,dc=example,dc=com", user_attrs={"mail": ["test@example.com"]}
        )
        assert result.success is True
        assert result.error is None
        assert result.error_category is None

        # User not found case
        result = LDAPSearchResult(
            error="user_not_found", error_category=SSOErrorCategory.CREDENTIAL
        )
        assert result.success is False
        assert result.error == "user_not_found"
        assert result.error_category == SSOErrorCategory.CREDENTIAL

        # Directory error case
        result = LDAPSearchResult(
            error="ldap_bind_error", error_category=SSOErrorCategory.DIRECTORY
        )
        assert result.success is False
        assert result.error == "ldap_bind_error"
        assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_search_for_user_bind_error_returns_directory(self, ldap_provider):
        """Test _search_for_user returns DIRECTORY category on bind error."""
        import ldap3

        with patch.object(ldap_provider, "open_connection") as mock_open:
            mock_open.side_effect = ldap3.core.exceptions.LDAPBindError("bind failed")

            result = ldap_provider._search_for_user(MagicMock(), "testuser")

            assert result.success is False
            assert result.error == "ldap_bind_error"
            assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_search_for_user_connection_error_returns_directory(self, ldap_provider):
        """Test _search_for_user returns DIRECTORY category on connection error."""
        import ldap3

        with patch.object(ldap_provider, "open_connection") as mock_open:
            mock_open.side_effect = ldap3.core.exceptions.LDAPSocketOpenError("connection failed")

            result = ldap_provider._search_for_user(MagicMock(), "testuser")

            assert result.success is False
            assert result.error == "ldap_connection_error"
            assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_search_for_user_timeout_returns_directory(self, ldap_provider):
        """Test _search_for_user returns DIRECTORY category on timeout."""
        import ldap3

        with patch.object(ldap_provider, "open_connection") as mock_open:
            mock_open.side_effect = ldap3.core.exceptions.LDAPSocketReceiveError("timeout")

            result = ldap_provider._search_for_user(MagicMock(), "testuser")

            assert result.success is False
            assert result.error == "ldap_timeout_error"
            assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_search_for_user_user_not_found_returns_credential(self, ldap_provider):
        """Test _search_for_user returns CREDENTIAL category when user not found."""
        mock_connection = MagicMock()
        mock_connection.entries = []  # No entries found
        mock_connection.unbind = MagicMock()

        with patch.object(ldap_provider, "open_connection", return_value=mock_connection):
            result = ldap_provider._search_for_user(MagicMock(), "nonexistent")

            assert result.success is False
            assert result.error == "user_not_found"
            assert result.error_category == SSOErrorCategory.CREDENTIAL

    def test_search_for_user_starttls_error_returns_directory(self, ldap_provider):
        """Test _search_for_user returns DIRECTORY category on StartTLS error."""
        import ldap3

        with patch.object(ldap_provider, "open_connection") as mock_open:
            mock_open.side_effect = ldap3.core.exceptions.LDAPStartTLSError("StartTLS failed")

            result = ldap_provider._search_for_user(MagicMock(), "testuser")

            assert result.success is False
            assert result.error == "ldap_starttls_error"
            assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_authenticate_user_search_directory_error(self, ldap_provider):
        """Test authenticate_user returns DIRECTORY category on search error."""
        from app.modules.sso.ldap import LDAPSearchResult

        with patch.object(ldap_provider, "_build_server", return_value=MagicMock()):
            with patch.object(ldap_provider, "_search_for_user") as mock_search:
                mock_search.return_value = LDAPSearchResult(
                    error="ldap_bind_error",
                    error_category=SSOErrorCategory.DIRECTORY,
                )

                result = ldap_provider.authenticate_user("testuser", "password")

                assert result.success is False
                assert result.error == "ldap_bind_error"
                assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_authenticate_user_user_not_found_credential_error(self, ldap_provider):
        """Test authenticate_user returns CREDENTIAL category when user not found."""
        from app.modules.sso.ldap import LDAPSearchResult

        with patch.object(ldap_provider, "_build_server", return_value=MagicMock()):
            with patch.object(ldap_provider, "_search_for_user") as mock_search:
                mock_search.return_value = LDAPSearchResult(
                    error="user_not_found",
                    error_category=SSOErrorCategory.CREDENTIAL,
                )

                result = ldap_provider.authenticate_user("nonexistent", "password")

                assert result.success is False
                assert result.error == "user_not_found"
                assert result.error_category == SSOErrorCategory.CREDENTIAL

    def test_authenticate_user_invalid_credentials_credential_error(self, ldap_provider):
        """Test authenticate_user returns CREDENTIAL category on invalid credentials."""
        import ldap3

        mock_connection = MagicMock()
        mock_connection.entries = [
            MockLDAPEntry("cn=test,dc=example,dc=com", {"sAMAccountName": ["testuser"]})
        ]
        mock_connection.unbind = MagicMock()

        with patch.object(ldap_provider, "_build_server", return_value=MagicMock()):
            with patch.object(ldap_provider, "open_connection") as mock_open:
                # First call for search, second for user bind
                mock_open.side_effect = [
                    mock_connection,  # search bind
                    ldap3.core.exceptions.LDAPInvalidCredentialsResult(),  # user bind fails
                ]

                result = ldap_provider.authenticate_user("testuser", "wrongpassword")

                assert result.success is False
                assert result.error == "invalid_credentials"
                assert result.error_category == SSOErrorCategory.CREDENTIAL

    def test_authenticate_user_bind_connection_error_directory(self, ldap_provider):
        """Test authenticate_user returns DIRECTORY category on user bind connection error."""
        import ldap3

        mock_connection = MagicMock()
        mock_connection.entries = [
            MockLDAPEntry("cn=test,dc=example,dc=com", {"sAMAccountName": ["testuser"]})
        ]
        mock_connection.unbind = MagicMock()

        with patch.object(ldap_provider, "_build_server", return_value=MagicMock()):
            with patch.object(ldap_provider, "open_connection") as mock_open:
                # First call for search succeeds, second for user bind fails with connection error
                mock_open.side_effect = [
                    mock_connection,  # search bind
                    ldap3.core.exceptions.LDAPSocketOpenError(
                        "connection failed"
                    ),  # user bind fails
                ]

                result = ldap_provider.authenticate_user("testuser", "password")

                assert result.success is False
                assert result.error == "ldap_connection_error"
                assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_authenticate_user_non_search_bind_mode_credential_error(self):
        """Test authenticate_user in non-search_bind_mode returns CREDENTIAL on wrong password."""
        import ldap3

        # Configure provider without search_bind_mode
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "search_bind_mode": False,  # Direct bind mode
            },
        )
        provider = LDAPProvider(config)

        with patch.object(provider, "_build_server", return_value=MagicMock()):
            with patch.object(provider, "open_connection") as mock_open:
                mock_open.side_effect = ldap3.core.exceptions.LDAPInvalidCredentialsResult()

                result = provider.authenticate_user("testuser", "wrongpassword")

                assert result.success is False
                assert result.error == "invalid_credentials"
                assert result.error_category == SSOErrorCategory.CREDENTIAL

    def test_authenticate_user_non_search_bind_mode_directory_error(self):
        """Test authenticate_user in non-search_bind_mode returns DIRECTORY on connection error."""
        import ldap3

        # Configure provider without search_bind_mode
        config = SSOProviderConfig(
            name="test_ldap",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "search_bind_mode": False,  # Direct bind mode
            },
        )
        provider = LDAPProvider(config)

        with patch.object(provider, "_build_server", return_value=MagicMock()):
            with patch.object(provider, "open_connection") as mock_open:
                mock_open.side_effect = ldap3.core.exceptions.LDAPSocketOpenError(
                    "connection failed"
                )

                result = provider.authenticate_user("testuser", "password")

                assert result.success is False
                assert result.error == "ldap_connection_error"
                assert result.error_category == SSOErrorCategory.DIRECTORY

    def test_authenticate_user_bind_error_without_connection_context(self, ldap_provider):
        """Test LDAPBindError without connection context returns DIRECTORY (conservative).

        Issue #3538: When open_connection raises LDAPBindError, the connection variable
        is not yet assigned, so we cannot check result.description.
        In this case, we default to DIRECTORY category to avoid incorrect lockout.
        """
        import ldap3

        mock_search_connection = MagicMock()
        mock_search_connection.entries = [
            MockLDAPEntry("cn=test,dc=example,dc=com", {"sAMAccountName": ["testuser"]})
        ]
        mock_search_connection.unbind = MagicMock()

        with patch.object(ldap_provider, "_build_server", return_value=MagicMock()):
            with patch.object(ldap_provider, "open_connection") as mock_open:
                # First call for search succeeds, second for user bind raises exception
                mock_open.side_effect = [
                    mock_search_connection,  # search bind succeeds
                    ldap3.core.exceptions.LDAPBindError(
                        "bind failed"
                    ),  # user bind raises exception
                ]

                result = ldap_provider.authenticate_user("testuser", "wrongpassword")

                # When we can't determine the cause (no connection.result), we return DIRECTORY
                assert result.success is False
                assert result.error == "ldap_bind_error"
                assert result.error_category == SSOErrorCategory.DIRECTORY


class TestLDAPInferSearchBindMode:
    """Issue #3543: Test search_bind_mode inference logic."""

    def test_infer_explicit_true(self):
        """Explicitly set search_bind_mode=true returns True."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": True}, has_bind_dn=True, has_password=True
        )
        assert result is True

    def test_infer_explicit_false(self):
        """Explicitly set search_bind_mode=false returns False."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": False}, has_bind_dn=True, has_password=True
        )
        assert result is False

    def test_infer_implicit_with_credentials(self):
        """With bind_dn and password, implicit default is True."""
        result = LDAPProvider.infer_search_bind_mode({}, has_bind_dn=True, has_password=True)
        assert result is True

    def test_infer_implicit_without_credentials(self):
        """Without bind_dn and password, implicit default is False."""
        result = LDAPProvider.infer_search_bind_mode({}, has_bind_dn=False, has_password=False)
        assert result is False

    def test_infer_implicit_with_bind_dn_only(self):
        """With bind_dn but no password, implicit default is False."""
        result = LDAPProvider.infer_search_bind_mode({}, has_bind_dn=True, has_password=False)
        assert result is False

    def test_infer_implicit_with_password_only(self):
        """With password but no bind_dn, implicit default is False."""
        result = LDAPProvider.infer_search_bind_mode({}, has_bind_dn=False, has_password=True)
        assert result is False

    def test_infer_explicit_true_overrides_credentials(self):
        """Explicit true overrides the credential-based inference."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": True}, has_bind_dn=False, has_password=False
        )
        assert result is True

    def test_infer_explicit_false_overrides_credentials(self):
        """Explicit false overrides the credential-based inference."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": False}, has_bind_dn=True, has_password=True
        )
        assert result is False


class TestLDAPInferGroupMappingEnabled:
    """Issue #3543: Test group_mapping_enabled inference logic."""

    def test_infer_explicit_true(self):
        """Explicitly set group_mapping_enabled=true returns True."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mapping_enabled": True}, has_bind_dn=True, has_password=True
        )
        assert result is True

    def test_infer_explicit_false(self):
        """Explicitly set group_mapping_enabled=false returns False."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mapping_enabled": False}, has_bind_dn=True, has_password=True
        )
        assert result is False

    def test_infer_implicit_with_credentials_and_mappings(self):
        """With bind_dn, password, and group_mappings, implicit default is True."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {
                "group_mappings": [
                    {"group_dn": "cn=admin,dc=x", "target_type": "role", "target_value": "admin"}
                ]
            },
            has_bind_dn=True,
            has_password=True,
        )
        assert result is True

    def test_infer_implicit_without_mappings(self):
        """Without group_mappings, implicit default is False."""
        result = LDAPProvider.infer_group_mapping_enabled({}, has_bind_dn=True, has_password=True)
        assert result is False

    def test_infer_implicit_without_credentials(self):
        """Without bind_dn and password, implicit default is False."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {
                "group_mappings": [
                    {"group_dn": "cn=admin,dc=x", "target_type": "role", "target_value": "admin"}
                ]
            },
            has_bind_dn=False,
            has_password=False,
        )
        assert result is False

    def test_infer_implicit_partial_credentials(self):
        """With only bind_dn (no password), implicit default is False."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {
                "group_mappings": [
                    {"group_dn": "cn=admin,dc=x", "target_type": "role", "target_value": "admin"}
                ]
            },
            has_bind_dn=True,
            has_password=False,
        )
        assert result is False

    def test_infer_empty_mappings_is_false(self):
        """Empty group_mappings is treated as no mappings."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mappings": []}, has_bind_dn=True, has_password=True
        )
        assert result is False


class TestLDAPSearchBindModeProperty:
    """Issue #3543: Test search_bind_mode property uses inference logic."""

    def test_property_default_with_credentials(self):
        """Property returns True when bind_dn and password are configured."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        assert provider.search_bind_mode is True

    def test_property_default_without_credentials(self):
        """Property returns False when bind_dn and password are not configured."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        assert provider.search_bind_mode is False

    def test_property_explicit_true(self):
        """Property returns True when explicitly set to true."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
                "search_bind_mode": True,
            },
        )
        provider = LDAPProvider(config)
        assert provider.search_bind_mode is True

    def test_property_explicit_false(self):
        """Property returns False when explicitly set to false."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
                "search_bind_mode": False,
            },
        )
        provider = LDAPProvider(config)
        assert provider.search_bind_mode is False


class TestLDAPGroupMappingEnabledProperty:
    """Issue #3543: Test group_mapping_enabled property uses inference logic."""

    def test_property_default_with_credentials_and_mappings(self):
        """Property returns True when bind_dn, password, and group_mappings are configured."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
                "group_mappings": [
                    {"group_dn": "cn=admin,dc=x", "target_type": "role", "target_value": "admin"}
                ],
            },
        )
        provider = LDAPProvider(config)
        assert provider.group_mapping_enabled is True

    def test_property_default_without_mappings(self):
        """Property returns False when group_mappings is not configured."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
            },
        )
        provider = LDAPProvider(config)
        assert provider.group_mapping_enabled is False

    def test_property_default_without_credentials(self):
        """Property returns False when bind_dn and password are not configured."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "group_mappings": [
                    {"group_dn": "cn=admin,dc=x", "target_type": "role", "target_value": "admin"}
                ],
            },
        )
        provider = LDAPProvider(config)
        assert provider.group_mapping_enabled is False

    def test_property_explicit_true(self):
        """Property returns True when explicitly set to true."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "group_mapping_enabled": True,
            },
        )
        provider = LDAPProvider(config)
        assert provider.group_mapping_enabled is True

    def test_property_explicit_false(self):
        """Property returns False when explicitly set to false."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="password",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",
                "group_mappings": [
                    {"group_dn": "cn=admin,dc=x", "target_type": "role", "target_value": "admin"}
                ],
                "group_mapping_enabled": False,
            },
        )
        provider = LDAPProvider(config)
        assert provider.group_mapping_enabled is False


class TestDNMatches:
    """Tests for the dn_matches function.

    Issue #3545: DN matching with RDN boundary safety.
    """

    @pytest.mark.parametrize(
        "configured_dn,member_of_dn,expected_match,description",
        [
            # Exact match cases
            ("cn=x", "cn=x", True, "Exact match - simple DN"),
            (
                "CN=Admins,ou=Groups",
                "cn=admins,ou=groups,dc=example,dc=com",
                True,
                "Case insensitive prefix match",
            ),
            (
                "cn=admins,ou=groups,dc=example,dc=com",
                "CN=ADMINS,OU=GROUPS,DC=EXAMPLE,DC=COM",
                True,
                "Exact match - case insensitive",
            ),
            # Suffix match cases (valid RDN boundary)
            ("cn=x", "cn=x,ou=g,dc=example,dc=com", True, "Valid suffix match - single RDN"),
            (
                "cn=x,ou=g",
                "cn=user,cn=x,ou=g,dc=example,dc=com",
                True,
                "Valid suffix match - multiple RDNs",
            ),
            (
                "ou=admins,dc=example,dc=com",
                "cn=john,ou=admins,dc=example,dc=com",
                True,
                "Valid suffix match - partial DN",
            ),
            # Prefix false match cases (the core issue #3545)
            (
                "cn=x",
                "cn=xy,ou=g,dc=example,dc=com",
                False,
                "Prefix false match rejected - cn=x vs cn=xy",
            ),
            (
                "cn=adm",
                "cn=admin,ou=groups,dc=example,dc=com",
                False,
                "Prefix false match rejected - cn=adm vs cn=admin",
            ),
            (
                "cn=a",
                "cn=abc,ou=groups,dc=example,dc=com",
                False,
                "Prefix false match rejected - cn=a vs cn=abc",
            ),
            # Incomplete suffix cases
            (
                "cn=x,ou=g",
                "cn=x,ou=groups,dc=example,dc=com",
                False,
                "Incomplete suffix - ou=g vs ou=groups",
            ),
            (
                "ou=admins",
                "cn=user,ou=admins_group,dc=example,dc=com",
                False,
                "RDN value prefix - ou=admins vs ou=admins_group",
            ),
            # Boundary conditions
            ("", "cn=x,dc=example,dc=com", False, "Empty configured DN"),
            ("cn=x", "", False, "Empty memberOf DN"),
            ("   ", "cn=x,dc=example,dc=com", False, "Whitespace-only configured DN"),
            ("cn=x", "   ", False, "Whitespace-only memberOf DN"),
            (" cn=x ", "cn=x", True, "Whitespace trimmed - exact match"),
            (" cn=x ", "cn=x,ou=g,dc=example,dc=com", True, "Whitespace trimmed - suffix match"),
        ],
    )
    def test_dn_matches_parametrized(
        self, configured_dn: str, member_of_dn: str, expected_match: bool, description: str
    ):
        """Verify DN matching with RDN boundary safety."""
        result = dn_matches(configured_dn, member_of_dn)
        assert result == expected_match, f"Failed: {description}"

    def test_dn_matches_exact_equality(self):
        """Exact match works regardless of case."""
        assert dn_matches(
            "cn=admins,ou=groups,dc=example,dc=com", "CN=ADMINS,OU=GROUPS,DC=EXAMPLE,DC=COM"
        )
        assert dn_matches("cn=test", "cn=test")

    def test_dn_matches_suffix_with_rdn_boundary(self):
        """Suffix match requires RDN boundary (comma separator)."""
        # Valid suffix with RDN boundary
        assert dn_matches("ou=groups,dc=example,dc=com", "cn=user,ou=groups,dc=example,dc=com")
        # Invalid prefix match
        assert not dn_matches("cn=adm", "cn=admin,ou=groups,dc=example,dc=com")

    def test_dn_matches_prevents_privilege_escalation_scenario(self):
        """Core issue #3545: short group_dn should not match longer unrelated DNs."""
        # This is the key scenario from the issue
        assert not dn_matches("cn=x", "cn=xy,ou=groups,dc=example,dc=com")
        # But should match valid suffix
        assert dn_matches("cn=x", "cn=x,ou=groups,dc=example,dc=com")


class TestGroupMappingWithDNMatches:
    """Integration tests for group mapping with new DN matching logic.

    Issue #3545: Verify that map_groups_to_role and map_groups_to_teams
    use the new RDN-boundary-safe matching.
    """

    def test_map_groups_to_role_prefix_no_match(self):
        """Verify prefix false match is rejected in role mapping."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=adm",  # Should NOT match cn=admin
                        "target_type": "role",
                        "target_value": "manager",
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        # member_of contains "cn=admin" - should NOT match "cn=adm"
        member_of = ["cn=admin,ou=groups,dc=example,dc=com"]
        result = provider.map_groups_to_role(member_of, current_role="user")
        assert result.role is None
        assert result.action == "keep"

    def test_map_groups_to_role_valid_suffix_match(self):
        """Verify valid suffix match works in role mapping."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=x",  # Should match cn=x,ou=groups,...
                        "target_type": "role",
                        "target_value": "manager",
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        # member_of contains "cn=x" as part of the DN - should match
        member_of = ["cn=x,ou=groups,dc=example,dc=com"]
        result = provider.map_groups_to_role(member_of, current_role="user")
        assert result.role == "manager"
        assert result.action == "upgrade"

    def test_map_groups_to_teams_prefix_no_match(self):
        """Verify prefix false match is rejected in team mapping."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=x",  # Should NOT match cn=xy
                        "target_type": "team",
                        "target_value": "team-456",
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        # member_of contains "cn=xy" - should NOT match "cn=x"
        member_of = ["cn=xy,ou=groups,dc=example,dc=com"]
        teams = provider.map_groups_to_teams(member_of)
        assert teams == []

    def test_map_groups_to_teams_valid_suffix_match(self):
        """Verify valid suffix match works in team mapping."""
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
                "group_mappings": [
                    {
                        "group_dn": "cn=x",
                        "target_type": "team",
                        "target_value": "team-456",
                        "priority": 10,
                    },
                ],
            },
        )
        provider = LDAPProvider(config)

        # member_of contains "cn=x" as suffix - should match
        member_of = ["cn=x,ou=groups,dc=example,dc=com"]
        teams = provider.map_groups_to_teams(member_of)
        assert teams == ["team-456"]


class TestIsTruthyFlag:
    """Issue #3571: Test is_truthy_flag function for consistent boolean parsing."""

    @pytest.mark.parametrize(
        "value,expected",
        [
            # Python boolean values
            (True, True),
            (False, False),
            # String "true" variations
            ("true", True),
            ("True", True),
            ("TRUE", True),
            # String with whitespace is NOT truthy (str.lower doesn't strip)
            ("  true  ", False),
            # String "false" variations - the core bug
            ("false", False),
            ("False", False),
            ("FALSE", False),
            # Numeric strings that should NOT be truthy
            ("0", False),
            ("1", False),
            # Numbers that should NOT be truthy
            (0, False),
            (1, False),
            (-1, False),
            # Non-standard boolean representations that should NOT be truthy
            ("yes", False),
            ("no", False),
            ("on", False),
            ("off", False),
            # Empty/null values
            ("", False),
            (None, False),
            # Collections that should NOT be truthy
            ([], False),
            ({}, False),
            ([True], False),
            # String with boolean-like content but not exactly "true"
            ("tru", False),
            ("truee", False),
            (" enabled", False),
        ],
    )
    def test_is_truthy_flag_parametrized(self, value, expected):
        """Verify is_truthy_flag behavior matches frontend asBool."""
        from app.utils.helpers import is_truthy_flag

        assert is_truthy_flag(value) == expected

    def test_is_truthy_flag_true_only(self):
        """Verify only True or 'true' is truthy."""
        from app.utils.helpers import is_truthy_flag

        # Only these should be truthy
        assert is_truthy_flag(True) is True
        assert is_truthy_flag("true") is True
        assert is_truthy_flag("True") is True
        assert is_truthy_flag("TRUE") is True

        # Everything else should be falsy
        assert is_truthy_flag(False) is False
        assert is_truthy_flag("false") is False
        assert is_truthy_flag("1") is False
        assert is_truthy_flag(1) is False


class TestLDAPInferSearchBindModeStringValues:
    """Issue #3571: Test string boolean values in infer_search_bind_mode."""

    def test_infer_explicit_string_false(self):
        """String 'false' should NOT enable search_bind_mode."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": "false"}, has_bind_dn=True, has_password=True
        )
        assert result is False  # Before fix: this would be True (BUG)

    def test_infer_explicit_string_true(self):
        """String 'true' should enable search_bind_mode."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": "true"}, has_bind_dn=False, has_password=False
        )
        assert result is True

    def test_infer_explicit_string_uppercase_true(self):
        """String 'TRUE' (uppercase) should enable search_bind_mode."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": "TRUE"}, has_bind_dn=False, has_password=False
        )
        assert result is True

    def test_infer_explicit_string_uppercase_false(self):
        """String 'FALSE' (uppercase) should NOT enable search_bind_mode."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": "FALSE"}, has_bind_dn=True, has_password=True
        )
        assert result is False

    def test_infer_explicit_string_one_is_false(self):
        """String '1' should NOT enable search_bind_mode (not 'true')."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": "1"}, has_bind_dn=True, has_password=True
        )
        assert result is False

    def test_infer_explicit_string_zero_is_false(self):
        """String '0' should NOT enable search_bind_mode."""
        result = LDAPProvider.infer_search_bind_mode(
            {"search_bind_mode": "0"}, has_bind_dn=True, has_password=True
        )
        assert result is False


class TestLDAPInferGroupMappingEnabledStringValues:
    """Issue #3571: Test string boolean values in infer_group_mapping_enabled."""

    def test_infer_explicit_string_false(self):
        """String 'false' should NOT enable group_mapping_enabled."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mapping_enabled": "false"}, has_bind_dn=True, has_password=True
        )
        assert result is False  # Before fix: this would be True (BUG)

    def test_infer_explicit_string_true(self):
        """String 'true' should enable group_mapping_enabled."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mapping_enabled": "true"}, has_bind_dn=False, has_password=False
        )
        assert result is True

    def test_infer_explicit_string_uppercase_true(self):
        """String 'TRUE' (uppercase) should enable group_mapping_enabled."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mapping_enabled": "TRUE"}, has_bind_dn=False, has_password=False
        )
        assert result is True

    def test_infer_explicit_string_uppercase_false(self):
        """String 'FALSE' (uppercase) should NOT enable group_mapping_enabled."""
        result = LDAPProvider.infer_group_mapping_enabled(
            {"group_mapping_enabled": "FALSE"}, has_bind_dn=True, has_password=True
        )
        assert result is False


class TestLDAPBoolPropertiesStringValues:
    """Issue #3571: Test string boolean values in LDAP boolean properties."""

    def test_use_ssl_string_false(self):
        """String 'false' for use_ssl should be falsy, default to URL-based default."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",  # ldap:// defaults to no SSL
                "base_dn": "dc=example,dc=com",
                "use_ssl": "false",
            },
        )
        provider = LDAPProvider(config)
        # "false" is not truthy, so use_ssl should be False (the URL default)
        assert provider.use_ssl is False

    def test_use_ssl_string_true(self):
        """String 'true' for use_ssl should be truthy."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",  # ldap:// defaults to no SSL
                "base_dn": "dc=example,dc=com",
                "use_ssl": "true",
            },
        )
        provider = LDAPProvider(config)
        # "true" is truthy, so use_ssl should be True (explicit override)
        assert provider.use_ssl is True

    def test_verify_cert_string_false(self):
        """String 'false' for verify_cert should be falsy."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "verify_cert": "false",
            },
        )
        provider = LDAPProvider(config)
        # "false" is not truthy, so verify_cert should be False
        assert provider.verify_cert is False

    def test_verify_cert_string_true(self):
        """String 'true' for verify_cert should be truthy."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "verify_cert": "true",
            },
        )
        provider = LDAPProvider(config)
        assert provider.verify_cert is True

    def test_start_tls_string_false(self):
        """String 'false' for start_tls should be falsy."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "start_tls": "false",
            },
        )
        provider = LDAPProvider(config)
        assert provider.start_tls is False

    def test_start_tls_string_true(self):
        """String 'true' for start_tls should be truthy."""
        config = SSOProviderConfig(
            name="test",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "start_tls": "true",
            },
        )
        provider = LDAPProvider(config)
        assert provider.start_tls is True


class TestLDAPValidateTransportStringValues:
    """Issue #3571: Test string boolean values in validate_transport."""

    def test_allow_plaintext_bind_string_false(self):
        """String 'false' for allow_plaintext_bind should NOT allow plaintext."""
        # ldap:// without TLS should be rejected when allow_plaintext_bind="false"
        error = LDAPProvider.validate_transport(
            {
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "allow_plaintext_bind": "false",
            }
        )
        # Should return an error (not None)
        assert error is not None
        assert "cleartext" in error.lower()

    def test_allow_plaintext_bind_string_true(self):
        """String 'true' for allow_plaintext_bind should allow plaintext."""
        error = LDAPProvider.validate_transport(
            {
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "allow_plaintext_bind": "true",
            }
        )
        # Should be allowed
        assert error is None

    def test_start_tls_string_false_with_ldap_url(self):
        """String 'false' for start_tls should not enable StartTLS."""
        error = LDAPProvider.validate_transport(
            {
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "start_tls": "false",
                # No allow_plaintext_bind, so should be rejected
            }
        )
        assert error is not None

    def test_start_tls_string_true(self):
        """String 'true' for start_tls should enable StartTLS."""
        error = LDAPProvider.validate_transport(
            {
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "start_tls": "true",
            }
        )
        # StartTLS provides security, so should be allowed
        assert error is None

    def test_use_ssl_string_true(self):
        """String 'true' for use_ssl should enable SSL."""
        error = LDAPProvider.validate_transport(
            {
                "server_url": "ldap://ldap.example.com",
                "base_dn": "dc=example,dc=com",
                "use_ssl": "true",
            }
        )
        # SSL provides security, so should be allowed
        assert error is None

    def test_start_tls_string_true_with_ldaps_url_rejected(self):
        """StartTLS with ldaps:// should still be rejected."""
        error = LDAPProvider.validate_transport(
            {
                "server_url": "ldaps://ldap.example.com",
                "start_tls": "true",
            }
        )
        assert error is not None
        assert "start_tls" in error.lower()


class TestLDAPBoolFieldsConstant:
    """Issue #3571: Test LDAP_BOOL_FIELDS constant."""

    def test_ldap_bool_fields_contains_expected_fields(self):
        """Verify LDAP_BOOL_FIELDS contains all expected fields."""
        from app.modules.sso.ldap import LDAP_BOOL_FIELDS

        expected_fields = {
            "search_bind_mode",
            "group_mapping_enabled",
            "use_ssl",
            "verify_cert",
            "start_tls",
            "allow_plaintext_bind",
        }
        assert expected_fields == LDAP_BOOL_FIELDS

    def test_ldap_bool_fields_is_frozenset(self):
        """Verify LDAP_BOOL_FIELDS is a frozenset (immutable)."""
        from app.modules.sso.ldap import LDAP_BOOL_FIELDS

        assert isinstance(LDAP_BOOL_FIELDS, frozenset)


class TestIdentitySearchAttributes:
    """Issue #3587: DN must never be sent as an LDAP search attribute."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("dn", []),
            (" DN ", []),
            ("", []),
            (None, []),
            ("objectGUID", ["objectGUID"]),
            (" objectGUID ", ["objectGUID"]),
        ],
    )
    def test_helper_returns_queryable_attributes_only(self, value, expected):
        assert identity_search_attributes(value) == expected

    @staticmethod
    def _provider(identity_attr: str | None) -> LDAPProvider:
        extra_params: dict = {
            "server_url": "ldap://ldap.example.com",
            "base_dn": "dc=example,dc=com",
            "bind_dn": "cn=admin,dc=example,dc=com",
            "search_bind_mode": True,
        }
        if identity_attr is not None:
            extra_params["identity_attr"] = identity_attr
        return LDAPProvider(
            SSOProviderConfig(
                name="ad",
                provider_type="ldap",
                client_id="",
                client_secret="pw",
                authorization_url="",
                token_url="",
                extra_params=extra_params,
            )
        )

    @pytest.mark.parametrize(
        ("identity_attr", "expected_attr"),
        [
            ("dn", None),
            (" DN ", None),
            ("Dn", None),
            ("objectGUID", "objectGUID"),
            (" objectGUID ", "objectGUID"),
        ],
    )
    def test_test_connection_search_attributes(self, identity_attr, expected_attr):
        provider = self._provider(identity_attr)
        connection = MagicMock()

        with patch("ldap3.Server"), patch("ldap3.Connection", return_value=connection):
            success, error = provider.test_connection()

        assert success is True
        assert error is None
        attrs = connection.search.call_args.kwargs["attributes"]
        assert "dn" not in attrs
        if expected_attr is not None:
            assert expected_attr in attrs

    @pytest.mark.parametrize(
        ("identity_attr", "expected_attr"),
        [
            ("dn", None),
            (" DN ", None),
            ("Dn", None),
            ("objectGUID", "objectGUID"),
            (" objectGUID ", "objectGUID"),
        ],
    )
    def test_search_for_user_attributes(self, identity_attr, expected_attr):
        provider = self._provider(identity_attr)
        connection = MagicMock()
        connection.entries = []

        with patch.object(provider, "open_connection", return_value=connection):
            result = provider._search_for_user(MagicMock(), "testuser")

        assert result.success is False
        attrs = connection.search.call_args.kwargs["attributes"]
        assert "dn" not in attrs
        if expected_attr is not None:
            assert expected_attr in attrs

    @pytest.mark.parametrize(
        ("identity_attr", "expected_attr"),
        [
            ("dn", None),
            (" DN ", None),
            ("Dn", None),
            ("objectGUID", "objectGUID"),
            (" objectGUID ", "objectGUID"),
        ],
    )
    def test_authenticate_user_fallback_search_attributes(self, identity_attr, expected_attr):
        from app.modules.sso.ldap import LDAPSearchResult

        provider = self._provider(identity_attr)
        connection = MagicMock()
        connection.entries = []

        with (
            patch.object(provider, "_build_server", return_value=MagicMock()),
            patch.object(
                provider,
                "_search_for_user",
                return_value=LDAPSearchResult(user_dn="cn=user,dc=example,dc=com"),
            ),
            patch.object(provider, "open_connection", return_value=connection),
        ):
            result = provider.authenticate_user("testuser", "pw")

        assert result.success is True
        attrs = connection.search.call_args.kwargs["attributes"]
        assert "dn" not in attrs
        if expected_attr is not None:
            assert expected_attr in attrs
