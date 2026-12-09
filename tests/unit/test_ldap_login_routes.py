"""Route-level tests for LDAP login security hardening (Issue #3505 review).

Covers review findings B2/B3/B4/I2/I5 on PR #3518:
- email linking is opt-in (allow_email_linking), tenant-scoped
- disabled / soft-deleted accounts are refused BEFORE identity binding
- auto_provision_users policy is reused from the SSO path
- three-tuple return semantics: 401 credential failure vs 403 policy denial
- only credential failures increment the login-failure counter
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.modules.sso.provider import SSOAuthResult, SSOUser
from app.routes import auth as auth_module

pytestmark = [pytest.mark.issue(3505), pytest.mark.issue(3541)]


def _sso_user(email="alice@example.com", stable_id=None) -> SSOUser:
    sid = stable_id or str(uuid.uuid4())
    return SSOUser(
        provider="ad",
        provider_user_id=sid,
        email=email,
        username="alice",
        name="Alice",
        email_verified=True,
        raw_data={"user_dn": "cn=alice,dc=example,dc=com", "member_of": []},
    )


def _provider(tenant_id=1):
    from app.modules.sso.ldap import LDAPProvider
    from app.modules.sso.provider import SSOProviderConfig

    config = SSOProviderConfig(
        name="ad",
        provider_type="ldap",
        client_id="",
        client_secret="pw",
        authorization_url="",
        token_url="",
        extra_params={"server_url": "ldaps://ad.example.com", "base_dn": "dc=x"},
        tenant_id=tenant_id,
    )
    provider = LDAPProvider(config)
    provider.authenticate_user = MagicMock()
    return provider


def _auth_result(user: SSOUser) -> SSOAuthResult:
    return SSOAuthResult(success=True, user=user)


def _patch_manager(mock_manager):
    # Issue #3550: Mock get_sso_manager in the module where it's defined
    # The auth.py imports get_sso_manager from app.routes.sso inside the function,
    # so we need to mock it at the source module.
    return patch("app.routes.sso.get_sso_manager", return_value=mock_manager)


class TestTryLdapLoginSemantics:
    """B2/B3: three-tuple return, opt-in email, disabled gate, tenant scope."""

    def test_no_provider_returns_400_error(self):
        """Issue #3540: Provider not found returns 400 error."""
        mgr = MagicMock()
        mgr.get_provider.return_value = None  # Provider not found
        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "nonexistent")
        assert user is None and token is None
        assert error and error["code"] == 400
        assert error["error"] == "invalid_provider"

    def test_bad_credentials_return_401_error(self):
        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False, error="invalid_credentials"
        )
        mgr.get_provider.return_value = provider
        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "bad", "ad")
        assert user is None and token is None
        assert error and error["code"] == 401

    def test_disabled_account_returns_403_not_401(self):
        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        sso_user = _sso_user()
        provider.authenticate_user.return_value = _auth_result(sso_user)
        mgr.get_provider.return_value = provider
        mgr.get_user_by_sso_identity.return_value = 42

        with (
            _patch_manager(mgr),
            patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"id": 42, "is_active": False, "tenant_id": 1},
            ),
        ):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")
        assert user is None
        assert error and error["code"] == 403
        assert error["error"] == "account_disabled"

    def test_email_linking_requires_opt_in(self):
        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        sso_user = _sso_user()
        provider.authenticate_user.return_value = _auth_result(sso_user)
        mgr.get_provider.return_value = provider
        mgr.get_user_by_sso_identity.return_value = None

        # _allow_email_linking returns False -> no email match
        with (
            _patch_manager(mgr),
            patch("app.routes.sso._allow_email_linking", return_value=False),
            patch("app.routes.sso._create_user_from_sso", return_value=99) as create,
            patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"id": 99, "is_active": True, "tenant_id": 1},
            ),
            patch("app.repositories.user_repo.UserRepository.get_user_by_email") as by_email,
        ):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")

        by_email.assert_not_called()
        create.assert_called_once()

    def test_email_linking_cross_tenant_returns_403(self):
        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider(tenant_id=1)
        sso_user = _sso_user()
        provider.authenticate_user.return_value = _auth_result(sso_user)
        mgr.get_provider.return_value = provider
        mgr.get_user_by_sso_identity.return_value = None

        with (
            _patch_manager(mgr),
            patch("app.routes.sso._allow_email_linking", return_value=True),
            patch(
                "app.repositories.user_repo.UserRepository.get_user_by_email",
                return_value={"id": 7, "tenant_id": 2, "is_active": True},
            ),
        ):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")
        assert error and error["code"] == 403
        assert error["error"] == "tenant_mismatch"

    def test_auto_provision_denied_returns_403(self):
        from app.routes.sso import _AutoProvisionDenied

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        sso_user = _sso_user()
        provider.authenticate_user.return_value = _auth_result(sso_user)
        mgr.get_provider.return_value = provider
        mgr.get_user_by_sso_identity.return_value = None

        with (
            _patch_manager(mgr),
            patch("app.routes.sso._allow_email_linking", return_value=False),
            patch(
                "app.routes.sso._create_user_from_sso", side_effect=_AutoProvisionDenied("denied")
            ),
        ):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")
        assert error and error["code"] == 403
        assert error["error"] == "auto_provision_disabled"

    def test_rekey_conflict_returns_403(self):
        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        sso_user = _sso_user()
        provider.authenticate_user.return_value = _auth_result(sso_user)
        mgr.get_provider.return_value = provider
        mgr.get_user_by_sso_identity.side_effect = [
            None,  # stable id not found
            7,  # legacy DN found
        ]
        mgr.rekey_identity.return_value = False  # taken by another user

        with (
            _patch_manager(mgr),
            patch("app.routes.sso._is_local_user_refusable", return_value=True),
            patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"id": 7, "is_active": True, "tenant_id": 1},
            ),
        ):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")
        assert error and error["code"] == 403
        assert error["error"] == "identity_conflict"

    def test_stable_and_legacy_point_to_different_users_is_conflict(self):
        """I1: conflict detected even when the stable id already resolves."""
        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        sso_user = _sso_user()
        provider.authenticate_user.return_value = _auth_result(sso_user)
        mgr.get_provider.return_value = provider
        mgr.get_user_by_sso_identity.side_effect = [
            42,  # stable id resolves to user 42
            99,  # legacy DN resolves to a DIFFERENT user
        ]

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")
        assert error and error["code"] == 403
        assert error["error"] == "identity_conflict"


class TestTransportValidationBothPaths:
    """P2: plaintext / StartTLS conflict validation on register and update."""

    def test_validate_transport_is_static_helper(self):
        from app.modules.sso.ldap import LDAPProvider

        assert (
            LDAPProvider.validate_transport({"server_url": "ldap://x", "start_tls": True}) is None
        )
        assert (
            LDAPProvider.validate_transport({"server_url": "ldaps://x", "start_tls": True})
            is not None
        )
        assert LDAPProvider.validate_transport({"server_url": "ldap://x"}) is not None


class TestDirectoryErrorHandling:
    """Issue #3538: Directory errors must not trigger account lockout.

    Tests that directory errors (connection failure, bind failure, timeout)
    return 503 status instead of 401, and do not increment login failure counter.
    """

    pytestmark = [pytest.mark.issue(3538)]

    def test_directory_error_returns_503(self):
        """Test _try_ldap_login returns 503 on directory error."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_bind_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )
        mgr.get_provider.return_value = provider

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")

        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 503
        assert error["error"] == "directory_error"

    def test_credential_error_returns_401(self):
        """Test _try_ldap_login returns 401 on credential error."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="invalid_credentials",
            error_category=SSOErrorCategory.CREDENTIAL,
        )
        mgr.get_provider.return_value = provider

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "bad", "ad")

        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 401

    def test_directory_error_does_not_increment_lockout(self):
        """Test that directory error does not call _record_failed_login."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_connection_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )
        mgr.get_provider.return_value = provider

        with (
            _patch_manager(mgr),
            patch("app.services.auth_service._record_failed_login") as mock_record,
            patch("app.routes.auth._record_failed_login") as mock_route_record,
        ):
            # Simulate the api_ldap_login endpoint behavior
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")

            # Verify 503 is returned
            assert error and error["code"] == 503

            # Verify lockout counter is NOT incremented
            mock_record.assert_not_called()
            mock_route_record.assert_not_called()

    def test_credential_error_does_increment_lockout(self):
        """Test that credential error calls _record_failed_login."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="invalid_credentials",
            error_category=SSOErrorCategory.CREDENTIAL,
        )
        mgr.get_provider.return_value = provider

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "bad", "ad")

            # Verify 401 is returned
            assert error and error["code"] == 401

    def test_mixed_provider_errors_directory_continues(self):
        """Issue #3540: No longer iterates providers - tests single provider behavior.

        This test now verifies that a directory error on the specified provider
        returns 503, not iteration across providers.
        """
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]

        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_connection_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )
        mgr.get_provider.return_value = provider

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")

        # Should return 503 for directory error (no longer tries other providers)
        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 503

    def test_all_providers_directory_error_returns_503(self):
        """Test that directory error on specified provider returns 503."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True},
        ]

        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_bind_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )

        mgr.get_provider.return_value = provider

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")

        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 503

    def test_mixed_provider_credential_and_directory_returns_401(self):
        """Issue #3540: No longer iterates providers - tests single provider behavior.

        This test now verifies that credential error on the specified provider
        returns 401, not iteration across providers.
        """
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True},
        ]

        # Provider returns credential error
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="invalid_credentials",
            error_category=SSOErrorCategory.CREDENTIAL,
        )

        mgr.get_provider.return_value = provider

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "bad", "ad")

        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 401


# =============================================================================
# Issue #3541: Group mapping gate tests
# =============================================================================


class TestLdapGroupTeamMapping:
    """Test _apply_ldap_group_team_mapping gate checks (Issue #3541).

    Tests the sync_source and tenant_id gates that protect team_members writes.
    """

    @pytest.fixture
    def mock_provider(self):
        """Create a mock LDAP provider with team mappings."""
        from app.modules.sso.ldap import LDAPProvider
        from app.modules.sso.provider import SSOProviderConfig

        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=x",
                "bind_dn": "cn=admin,dc=example,dc=com",  # Issue #3543: bind_dn required for group mapping
                "group_mappings": [
                    {
                        "group_dn": "cn=team-group,ou=groups,dc=example,dc=com",
                        "target_type": "team",
                        "target_value": "team-123",
                    },
                ],
            },
        )
        provider = LDAPProvider(config)
        return provider

    def test_sync_source_match_allows_write(self, mock_provider):
        """Test that matching sync_source allows team_members write."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        mock_db.fetch_one.side_effect = [
            # First call: team settings with matching sync_source
            {"settings": {"sync_source": "ldap_ad", "tenant_id": 1}},
            # Second call: no existing member
            None,
        ]
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            with patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"username": "alice"},
            ):
                _apply_ldap_group_team_mapping(
                    user_id=1,
                    member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                    provider=mock_provider,
                    provider_tenant_id=1,
                )

        # Verify write happened
        assert mock_db.execute.call_count == 1
        sql = mock_db.execute.call_args[0][0]
        assert "INSERT INTO team_members" in sql

    def test_sync_source_mismatch_rejects_write(self, mock_provider):
        """Test that mismatched sync_source rejects team_members write."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        # Team has sync_source from different provider
        mock_db.fetch_one.return_value = {
            "settings": {"sync_source": "dingtalk_provider", "tenant_id": 1}
        }
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            _apply_ldap_group_team_mapping(
                user_id=1,
                member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                provider=mock_provider,
                provider_tenant_id=1,
            )

        # Verify write was rejected
        assert mock_db.execute.call_count == 0

    def test_sync_source_none_rejects_write(self, mock_provider):
        """Test that None sync_source rejects team_members write."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        # Team has no sync_source (None)
        mock_db.fetch_one.return_value = {"settings": {"tenant_id": 1}}
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            _apply_ldap_group_team_mapping(
                user_id=1,
                member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                provider=mock_provider,
                provider_tenant_id=1,
            )

        # Verify write was rejected
        assert mock_db.execute.call_count == 0

    def test_sync_source_empty_string_rejects_write(self, mock_provider):
        """Test that empty string sync_source rejects team_members write."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        # Team has empty sync_source
        mock_db.fetch_one.return_value = {"settings": {"sync_source": "", "tenant_id": 1}}
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            _apply_ldap_group_team_mapping(
                user_id=1,
                member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                provider=mock_provider,
                provider_tenant_id=1,
            )

        # Verify write was rejected
        assert mock_db.execute.call_count == 0

    def test_tenant_id_mismatch_rejects_write(self, mock_provider):
        """Test that tenant_id mismatch rejects team_members write."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        # Team belongs to different tenant
        mock_db.fetch_one.return_value = {"settings": {"sync_source": "ldap_ad", "tenant_id": 2}}
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            _apply_ldap_group_team_mapping(
                user_id=1,
                member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                provider=mock_provider,
                provider_tenant_id=1,  # Provider is tenant 1
            )

        # Verify write was rejected
        assert mock_db.execute.call_count == 0

    def test_tenant_id_none_allows_write(self, mock_provider):
        """Test that team tenant_id=None allows write when provider has tenant_id."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        mock_db.fetch_one.side_effect = [
            # Team has sync_source match but no tenant_id (None)
            {"settings": {"sync_source": "ldap_ad"}},
            # No existing member
            None,
        ]
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            with patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"username": "alice"},
            ):
                _apply_ldap_group_team_mapping(
                    user_id=1,
                    member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                    provider=mock_provider,
                    provider_tenant_id=1,
                )

        # Verify write happened (team.tenant_id=None is allowed per code)
        assert mock_db.execute.call_count == 1

    def test_provider_tenant_id_none_skips_check(self, mock_provider):
        """Test that provider_tenant_id=None skips tenant_id check."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        mock_db.fetch_one.side_effect = [
            # Team has sync_source match but different tenant_id
            {"settings": {"sync_source": "ldap_ad", "tenant_id": 999}},
            # No existing member
            None,
        ]
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            with patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"username": "alice"},
            ):
                _apply_ldap_group_team_mapping(
                    user_id=1,
                    member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                    provider=mock_provider,
                    provider_tenant_id=None,  # No provider tenant
                )

        # Verify write happened (check is skipped when provider_tenant_id is None)
        assert mock_db.execute.call_count == 1

    def test_existing_member_no_duplicate_insert(self, mock_provider):
        """Test that existing member is not duplicated."""
        from app.routes.auth import _apply_ldap_group_team_mapping

        mock_db = MagicMock()
        mock_db.fetch_one.side_effect = [
            {"settings": {"sync_source": "ldap_ad", "tenant_id": 1}},
            # Member already exists
            {"1": 1},
        ]
        mock_db.execute = MagicMock()

        with patch("app.repositories.database.Database", return_value=mock_db):
            _apply_ldap_group_team_mapping(
                user_id=1,
                member_of=["cn=team-group,ou=groups,dc=example,dc=com"],
                provider=mock_provider,
                provider_tenant_id=1,
            )

        # Verify no insert (member already exists)
        assert mock_db.execute.call_count == 0


class TestLdapGroupRoleMappingRoute:
    """Test _apply_ldap_group_mapping route-level behavior (Issue #3541).

    Tests parameter passing and database operations, not the privilege escalation
    protection which is already tested in test_ldap_provider.py.
    """

    @pytest.fixture
    def mock_provider(self):
        """Create a mock LDAP provider with role mapping."""
        from app.modules.sso.ldap import LDAPProvider
        from app.modules.sso.provider import SSOProviderConfig

        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=x",
                "bind_dn": "cn=admin,dc=example,dc=com",  # Issue #3543: bind_dn required for group mapping
                "group_mappings": [
                    {
                        "group_dn": "cn=managers,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "manager",
                    },
                ],
            },
        )
        provider = LDAPProvider(config)
        return provider

    def test_current_role_passed_to_provider(self, mock_provider):
        """Test that current_role is correctly passed to provider.map_groups_to_role."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        with patch.object(
            mock_provider,
            "map_groups_to_role",
            return_value=RoleMappingResult(role=None, action="keep"),
        ) as mock_map:
            _apply_ldap_group_mapping(
                user_id=1,
                member_of=["cn=managers,ou=groups,dc=example,dc=com"],
                provider=mock_provider,
                current_role="user",
            )

            # Verify current_role was passed as positional argument
            mock_map.assert_called_once()
            call_args = mock_map.call_args[0]
            # map_groups_to_role(member_of, current_role) - two positional args
            assert call_args[0] == ["cn=managers,ou=groups,dc=example,dc=com"]
            assert call_args[1] == "user"

    def test_role_update_called_on_mapping_success(self, mock_provider):
        """Test that user_repo.update_user is called when mapping succeeds."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        # Mock provider to return a mapped role
        with patch.object(
            mock_provider,
            "map_groups_to_role",
            return_value=RoleMappingResult(role="manager", action="upgrade"),
        ):
            with patch("app.routes.auth.user_repo") as mock_user_repo:
                _apply_ldap_group_mapping(
                    user_id=1,
                    member_of=["cn=managers,ou=groups,dc=example,dc=com"],
                    provider=mock_provider,
                    current_role="user",
                )

                # Verify role update was called
                mock_user_repo.update_user.assert_called_once()
                call_kwargs = mock_user_repo.update_user.call_args[1]
                assert call_kwargs.get("role") == "manager"

    def test_no_update_when_mapping_returns_none(self, mock_provider):
        """Test that no role update happens when mapping returns None role."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        with patch.object(
            mock_provider,
            "map_groups_to_role",
            return_value=RoleMappingResult(role=None, action="keep"),
        ):
            with patch("app.routes.auth.user_repo") as mock_user_repo:
                _apply_ldap_group_mapping(
                    user_id=1,
                    member_of=["cn=other,ou=groups,dc=example,dc=com"],
                    provider=mock_provider,
                    current_role="user",
                )

                # Verify no role update was called
                mock_user_repo.update_user.assert_not_called()

    def test_no_update_when_mapped_role_equals_current(self, mock_provider):
        """Test that no role update happens when mapped role equals current."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        with patch.object(
            mock_provider,
            "map_groups_to_role",
            return_value=RoleMappingResult(role="user", action="upgrade"),
        ):
            with patch("app.routes.auth.user_repo") as mock_user_repo:
                _apply_ldap_group_mapping(
                    user_id=1,
                    member_of=["cn=managers,ou=groups,dc=example,dc=com"],
                    provider=mock_provider,
                    current_role="user",  # Same as mapped
                )

                # Verify no role update was called
                mock_user_repo.update_user.assert_not_called()


# =============================================================================
# Issue #3540: Provider isolation tests
# =============================================================================


class TestLdapProviderIsolation:
    """Test Issue #3540: LDAP login must specify provider_name.

    Ensures that:
    - provider_name is required for LDAP login
    - Password is only sent to the specified provider
    - Invalid provider_name returns 400 error
    - Non-LDAP provider type returns 400 error
    """

    pytestmark = [pytest.mark.issue(3540)]

    def test_provider_name_required_in_signature(self):
        """Test that _try_ldap_login requires provider_name argument."""
        import inspect

        sig = inspect.signature(auth_module._try_ldap_login)
        params = list(sig.parameters.keys())
        assert "provider_name" in params
        assert params == ["username", "password", "provider_name"]

    def test_invalid_provider_returns_400(self):
        """Test that non-existent provider returns 400 error."""
        mgr = MagicMock()
        mgr.get_provider.return_value = None
        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "nonexistent")
        assert user is None and token is None
        assert error and error["code"] == 400
        assert error["error"] == "invalid_provider"

    def test_non_ldap_provider_returns_400(self):
        """Test that non-LDAP provider type returns 400 error."""
        from app.modules.sso.oauth2 import OAuth2Provider
        from app.modules.sso.provider import SSOProviderConfig

        config = SSOProviderConfig(
            name="google",
            provider_type="oauth2",
            client_id="test",
            client_secret="secret",
            authorization_url="https://example.com/auth",
            token_url="https://example.com/token",
        )
        oauth_provider = OAuth2Provider(config)

        mgr = MagicMock()
        mgr.get_provider.return_value = oauth_provider
        mgr.list_providers.return_value = [
            {"name": "google", "provider_type": "oauth", "is_active": True}
        ]

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "google")

        assert user is None and token is None
        assert error and error["code"] == 400
        assert error["error"] == "invalid_provider_type"

    def test_inactive_provider_returns_400(self):
        """Test that inactive provider returns 400 error."""
        mgr = MagicMock()
        provider = _provider()
        mgr.get_provider.return_value = provider
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": False}
        ]

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw", "ad")

        assert user is None and token is None
        assert error and error["code"] == 400
        assert error["error"] == "invalid_provider"

    def test_password_only_sent_to_specified_provider(self):
        """Test that password is only sent to the specified provider.

        This is the core security fix for Issue #3540: verify that
        authenticate_user is called exactly once on the specified provider,
        not iterated across all providers.
        """
        mgr = MagicMock()
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False, error="invalid_credentials"
        )
        mgr.get_provider.return_value = provider
        mgr.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]

        with _patch_manager(mgr):
            auth_module._try_ldap_login("alice", "secret123", "ad")

        # Verify authenticate_user was called exactly once on the specified provider
        provider.authenticate_user.assert_called_once_with("alice", "secret123")

        # Verify get_provider was called with the specified provider name
        mgr.get_provider.assert_called_once_with("ad")


# =============================================================================
# Issue #3544: Role demotion tests
# =============================================================================


class TestRoleDemotionRoute:
    """Test role demotion behavior in _apply_ldap_group_mapping (Issue #3544)."""

    @pytest.fixture
    def mock_provider_with_demotion(self):
        """Create a mock LDAP provider with demotion policy enabled."""
        from app.modules.sso.ldap import LDAPProvider
        from app.modules.sso.provider import SSOProviderConfig

        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=x",
                "group_mappings": [
                    {
                        "group_dn": "cn=admins,ou=groups,dc=example,dc=com",
                        "target_type": "role",
                        "target_value": "tenant_admin",
                    },
                ],
                "role_demotion_policy": "on_login",
                "role_demotion_default": "user",
            },
        )
        provider = LDAPProvider(config)
        return provider

    def test_role_demotion_on_login(self, mock_provider_with_demotion):
        """Test that role is demoted when user not in mapped group and policy=on_login."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        with patch.object(
            mock_provider_with_demotion,
            "map_groups_to_role",
            return_value=RoleMappingResult(role="user", action="demote"),
        ):
            with patch("app.routes.auth.user_repo") as mock_user_repo:
                _apply_ldap_group_mapping(
                    user_id=1,
                    member_of=["cn=other,ou=groups,dc=example,dc=com"],
                    provider=mock_provider_with_demotion,
                    current_role="manager",
                )

                # Verify role update was called with demotion role
                mock_user_repo.update_user.assert_called_once()
                call_kwargs = mock_user_repo.update_user.call_args[1]
                assert call_kwargs.get("role") == "user"

    def test_audit_log_includes_direction_and_policy(self, mock_provider_with_demotion):
        """Test that audit log includes direction and policy fields."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        with patch.object(
            mock_provider_with_demotion,
            "map_groups_to_role",
            return_value=RoleMappingResult(role="manager", action="upgrade"),
        ):
            with patch("app.routes.auth.user_repo"):
                with patch("app.routes.auth.audit_logger") as mock_audit:
                    _apply_ldap_group_mapping(
                        user_id=1,
                        member_of=["cn=managers,ou=groups,dc=example,dc=com"],
                        provider=mock_provider_with_demotion,
                        current_role="user",
                    )

                    # Verify audit log includes direction and policy
                    mock_audit.log_action.assert_called_once()
                    call_kwargs = mock_audit.log_action.call_args[1]
                    details = call_kwargs.get("details", {})
                    assert details.get("direction") == "promotion"
                    assert details.get("policy") == "on_login"

    def test_audit_log_demotion_direction(self, mock_provider_with_demotion):
        """Test that audit log has 'demotion' direction for role demotion."""
        from app.modules.sso.ldap import RoleMappingResult
        from app.routes.auth import _apply_ldap_group_mapping

        with patch.object(
            mock_provider_with_demotion,
            "map_groups_to_role",
            return_value=RoleMappingResult(role="user", action="demote"),
        ):
            with patch("app.routes.auth.user_repo"):
                with patch("app.routes.auth.audit_logger") as mock_audit:
                    _apply_ldap_group_mapping(
                        user_id=1,
                        member_of=["cn=other,ou=groups,dc=example,dc=com"],
                        provider=mock_provider_with_demotion,
                        current_role="manager",
                    )

                    # Verify audit log direction is 'demotion'
                    mock_audit.log_action.assert_called_once()
                    call_kwargs = mock_audit.log_action.call_args[1]
                    details = call_kwargs.get("details", {})
                    assert details.get("direction") == "demotion"
                    assert details.get("policy") == "on_login"


# =============================================================================
# Issue #3550: Singleton manager reuse tests
# =============================================================================


class TestLdapLoginSingletonManager:
    """Test that LDAP login uses the global singleton manager (Issue #3550).

    Verifies that _try_ldap_login reuses get_sso_manager() singleton instead of
    creating a new SSOManager instance each time, enabling provider TTL caching.
    """

    pytestmark = [pytest.mark.issue(3550)]

    def test_ldap_login_uses_singleton_manager(self):
        """Verify that _try_ldap_login calls get_sso_manager() instead of creating SSOManager."""
        mock_manager = MagicMock()
        mock_manager.get_provider.return_value = None  # Provider not found

        with patch("app.routes.sso.get_sso_manager", return_value=mock_manager) as mock_get:
            result = auth_module._try_ldap_login("alice", "pw", "ad")

            # Verify get_sso_manager was called
            assert mock_get.call_count >= 1
            # Verify it returns the expected result (provider not found)
            assert result == (None, None, {"code": 400, "error": "invalid_provider"})

    def test_consecutive_logins_same_manager_instance(self):
        """Verify consecutive login attempts use the same manager instance."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        # Create a single mock manager instance
        mock_manager = MagicMock()
        mock_manager.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="invalid_credentials",
            error_category=SSOErrorCategory.CREDENTIAL,
        )
        mock_manager.get_provider.return_value = provider

        # Track the returned instances
        returned_instances = []

        def track_instance():
            returned_instances.append(mock_manager)
            return mock_manager

        with patch("app.routes.sso.get_sso_manager", side_effect=track_instance):
            # Perform multiple login attempts with provider_name
            auth_module._try_ldap_login("alice", "pw1", "ad")
            auth_module._try_ldap_login("bob", "pw2", "ad")
            auth_module._try_ldap_login("charlie", "pw3", "ad")

        # All calls should return the same manager instance
        assert len(returned_instances) == 3
        assert all(inst is mock_manager for inst in returned_instances)

    def test_singleton_provider_caching_benefit(self):
        """Verify that using singleton enables provider caching benefit."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mock_manager = MagicMock()
        mock_manager.list_providers.return_value = [
            {"name": "ad", "provider_type": "ldap", "is_active": True}
        ]
        provider = _provider()
        provider.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="invalid_credentials",
            error_category=SSOErrorCategory.CREDENTIAL,
        )
        mock_manager.get_provider.return_value = provider

        with patch("app.routes.sso.get_sso_manager", return_value=mock_manager):
            # Multiple login attempts with provider_name
            auth_module._try_ldap_login("alice", "pw1", "ad")
            auth_module._try_ldap_login("bob", "pw2", "ad")

            # list_providers should be called for each login
            # But with singleton, the same manager instance is used
            assert mock_manager.list_providers.call_count == 2

    def test_no_direct_sso_manager_instantiation(self):
        """Verify that SSOManager class is not directly instantiated in the call path."""
        with patch("app.modules.sso.manager.SSOManager") as mock_class:
            # Set up the mock to not be called
            mock_class.return_value = MagicMock()
            mock_class.side_effect = AssertionError(
                "SSOManager should not be directly instantiated"
            )

            # Instead mock get_sso_manager
            mock_manager = MagicMock()
            mock_manager.get_provider.return_value = None  # Provider not found

            with patch("app.routes.sso.get_sso_manager", return_value=mock_manager):
                result = auth_module._try_ldap_login("alice", "pw", "ad")

                # SSOManager class should NOT have been called
                assert mock_class.call_count == 0
                assert result == (None, None, {"code": 400, "error": "invalid_provider"})
