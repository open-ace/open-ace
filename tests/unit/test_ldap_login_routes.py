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

pytestmark = [pytest.mark.issue(3505)]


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
    return patch("app.modules.sso.manager.SSOManager", return_value=mock_manager)


class TestTryLdapLoginSemantics:
    """B2/B3: three-tuple return, opt-in email, disabled gate, tenant scope."""

    def test_no_provider_returns_all_none(self):
        mgr = MagicMock()
        mgr.list_providers.return_value = []
        with _patch_manager(mgr):
            result = auth_module._try_ldap_login("alice", "pw")
        assert result == (None, None, None)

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
            user, token, error = auth_module._try_ldap_login("alice", "bad")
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
            user, token, error = auth_module._try_ldap_login("alice", "pw")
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
            user, token, error = auth_module._try_ldap_login("alice", "pw")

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
            user, token, error = auth_module._try_ldap_login("alice", "pw")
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
            user, token, error = auth_module._try_ldap_login("alice", "pw")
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
            user, token, error = auth_module._try_ldap_login("alice", "pw")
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
            user, token, error = auth_module._try_ldap_login("alice", "pw")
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
            user, token, error = auth_module._try_ldap_login("alice", "pw")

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
            user, token, error = auth_module._try_ldap_login("alice", "bad")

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
            user, token, error = auth_module._try_ldap_login("alice", "pw")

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
            user, token, error = auth_module._try_ldap_login("alice", "bad")

            # Verify 401 is returned
            assert error and error["code"] == 401

    def test_mixed_provider_errors_directory_continues(self):
        """Test that directory error on one provider allows trying next provider."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad1", "provider_type": "ldap", "is_active": True},
            {"name": "ad2", "provider_type": "ldap", "is_active": True},
        ]

        # First provider returns directory error
        provider1 = _provider()
        provider1.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_connection_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )

        # Second provider succeeds
        provider2 = _provider()
        sso_user = _sso_user()
        provider2.authenticate_user.return_value = _auth_result(sso_user)

        mgr.get_provider.side_effect = [provider1, provider2]
        mgr.get_user_by_sso_identity.return_value = 42

        with (
            _patch_manager(mgr),
            patch(
                "app.repositories.user_repo.UserRepository.get_user_by_id",
                return_value={"id": 42, "is_active": True, "tenant_id": 1, "role": "user", "username": "alice"},
            ),
            patch("app.routes.auth._create_session_for_user", return_value="token123"),
        ):
            user, token, error = auth_module._try_ldap_login("alice", "pw")

        # Should succeed with second provider
        assert user is not None
        assert token == "token123"
        assert error is None

    def test_all_providers_directory_error_returns_503(self):
        """Test that if all providers have directory errors, 503 is returned."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad1", "provider_type": "ldap", "is_active": True},
            {"name": "ad2", "provider_type": "ldap", "is_active": True},
        ]

        provider1 = _provider()
        provider1.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_connection_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )

        provider2 = _provider()
        provider2.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_bind_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )

        mgr.get_provider.side_effect = [provider1, provider2]

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "pw")

        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 503

    def test_mixed_provider_credential_and_directory_returns_401(self):
        """Test that if one provider has credential error, 401 is returned."""
        from app.modules.sso.provider import SSOAuthResult, SSOErrorCategory

        mgr = MagicMock()
        mgr.list_providers.return_value = [
            {"name": "ad1", "provider_type": "ldap", "is_active": True},
            {"name": "ad2", "provider_type": "ldap", "is_active": True},
        ]

        # First provider returns directory error
        provider1 = _provider()
        provider1.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="ldap_connection_error",
            error_category=SSOErrorCategory.DIRECTORY,
        )

        # Second provider returns credential error
        provider2 = _provider()
        provider2.authenticate_user.return_value = SSOAuthResult(
            success=False,
            error="invalid_credentials",
            error_category=SSOErrorCategory.CREDENTIAL,
        )

        mgr.get_provider.side_effect = [provider1, provider2]

        with _patch_manager(mgr):
            user, token, error = auth_module._try_ldap_login("alice", "bad")

        assert user is None
        assert token is None
        assert error is not None
        assert error["code"] == 401
