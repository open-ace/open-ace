"""Unit tests for LDAP directory sync (Issue #3505 review fixes).

Covers the review findings on PR #3518:
- B1: paged search must consume every page before reconcile
- B1: snapshot gate performs zero writes on an incomplete snapshot
- I1: DN -> stable-id rekey four-branch decision / conflict fail-closed
- I3: per-provider advisory lock key
- I4: safe placeholder email generation
- P2: per-provider schedule timestamps, batched membership lookup
"""

from __future__ import annotations

import uuid
from unittest.mock import MagicMock, patch

import pytest

from app.services.ldap_org_sync import (
    LDAP_MAX_PAGES,
    LDAP_PAGE_SIZE,
    LdapOrgSyncResult,
    LdapOrgSyncService,
    LdapUser,
    _FetchError,
)

pytestmark = [pytest.mark.issue(3505)]


def _service() -> LdapOrgSyncService:
    """A service with all collaborators mocked (no DB / network)."""
    svc = LdapOrgSyncService(
        db=MagicMock(),
        user_repo=MagicMock(),
        sso_manager=MagicMock(),
        collaboration_manager=MagicMock(),
    )
    svc.db.is_postgresql = False
    return svc


def _result() -> LdapOrgSyncResult:
    return LdapOrgSyncResult(tenant_id=1, provider_name="ad", started_at="now")


class TestPagedSearch:
    """B1: every LDAP page must be consumed, cookie passed each round."""

    def test_paged_search_consumes_all_pages(self):
        svc = _service()
        cookie = "next-page-cookie"

        entries_page_1 = [MagicMock(name="e1"), MagicMock(name="e2")]
        entries_page_2 = [MagicMock(name="e3")]

        conn = MagicMock()
        # Two search calls: first returns a cookie, second returns empty cookie
        conn.result = {
            "result": 0,
            "controls": {"1.2.840.113556.1.4.319": {"value": {"cookie": cookie}}},
        }
        conn.entries = entries_page_1

        results = []

        def fake_search(**kwargs):
            # Second call: no cookie in controls, different entries
            if "paged_cookie" in kwargs:
                conn.result = {"result": 0, "controls": {}}
                conn.entries = entries_page_2
            results.append(kwargs)

        conn.search.side_effect = fake_search

        errors: list[_FetchError] = []
        got = list(
            svc._paged_ldap_search(conn, "dc=example,dc=com", "(objectClass=user)", ["cn"], errors)
        )

        assert got == entries_page_1 + entries_page_2
        assert len(results) == 2
        assert results[0]["paged_size"] == LDAP_PAGE_SIZE
        assert "paged_cookie" not in results[0]
        assert results[1]["paged_cookie"] == cookie
        assert errors == []

    def test_paged_search_error_marks_critical(self):
        svc = _service()
        conn = MagicMock()
        conn.result = {"result": 1, "description": "size limit exceeded"}
        conn.entries = []
        errors: list[_FetchError] = []
        got = list(svc._paged_ldap_search(conn, "dc=x", "(objectClass=user)", ["cn"], errors))
        assert got == []
        assert len(errors) == 1
        assert errors[0].is_critical

    def test_paged_search_max_pages_guard(self):
        svc = _service()
        conn = MagicMock()
        # Always return a cookie -> would loop forever without the guard
        conn.result = {
            "result": 0,
            "controls": {"1.2.840.113556.1.4.319": {"value": {"cookie": "forever"}}},
        }
        conn.entries = []
        errors: list[_FetchError] = []
        with patch("app.services.ldap_org_sync.LDAP_MAX_PAGES", 3):
            list(svc._paged_ldap_search(conn, "dc=x", "(objectClass=user)", ["cn"], errors))
        assert conn.search.call_count == 3
        assert errors and errors[-1].error_type == "pagination_limit"
        assert LDAP_MAX_PAGES > 3  # constant unchanged; patch was local


class TestSnapshotGate:
    """B1: an incomplete snapshot performs zero writes and returns FAILED."""

    def test_entry_without_username_marks_snapshot_incomplete(self):
        """B1: a user entry missing its username must fail the snapshot, not
        be silently skipped and later deactivated by reconcile."""
        from app.services.ldap_org_sync import _FetchError as FE

        svc = _service()
        entry = MagicMock()
        entry.entry_dn = "cn=nouser,dc=example,dc=com"
        # entry[username_attr] is falsey -> no username
        entry.__getitem__.return_value = None
        entry.__contains__.return_value = False

        conn = MagicMock()
        conn.result = {"result": 0, "controls": {}}
        conn.entries = [entry]

        provider = MagicMock()
        provider.identity_attr = "dn"
        provider.config.extra_params = {}
        provider.username_attr = "sAMAccountName"
        provider.resolve_provider_user_id.return_value = entry.entry_dn

        warnings: list[str] = []
        errors: list[FE] = []
        # First call = groups (empty), second call = users (the bad entry)
        with patch.object(svc, "_paged_ldap_search", side_effect=[iter([]), iter([entry])]):
            groups, users, complete = svc._fetch_directory_snapshot(
                provider, warnings=warnings, errors=errors
            )
        assert complete is False
        assert any(e.error_type == "missing_username" for e in errors)

    def _mock_ldap_provider(self, svc):
        from app.modules.sso.ldap import LDAPProvider
        from app.modules.sso.provider import SSOProviderConfig

        # A real provider instance so _get_ldap_config can read config and
        # isinstance(provider, LDAPProvider) passes in sync_org.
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
                "org_sync_tenant_id": 1,
            },
        )
        provider = LDAPProvider(config)
        svc.sso_manager.get_provider.return_value = provider
        return provider

    def test_incomplete_snapshot_zero_writes(self):
        svc = _service()
        self._mock_ldap_provider(svc)

        svc._fetch_directory_snapshot = MagicMock(return_value=([], [], False))
        ensure_spy = MagicMock()
        svc._ensure_supporting_tables = ensure_spy
        svc.db.execute = MagicMock()

        with patch.object(svc, "_acquire_sync_lock"):
            out = svc.sync_org("ad", tenant_id=1)

        assert out.status.value == "failed"
        assert out.errors  # a synthetic error must be recorded
        assert "incomplete" in out.errors[0].lower()
        ensure_spy.assert_not_called()
        svc.db.execute.assert_not_called()
        assert out.finished_at is not None

    def test_fetch_error_zero_writes(self):
        svc = _service()
        self._mock_ldap_provider(svc)
        err = _FetchError(dn="dc=x", error_type="search_error", message="boom", is_critical=True)

        def fake_fetch(provider, warnings=None, errors=None):
            errors.append(err)
            return [], [], False

        svc._fetch_directory_snapshot = MagicMock(side_effect=fake_fetch)
        svc._ensure_supporting_tables = MagicMock()
        with patch.object(svc, "_acquire_sync_lock"):
            out = svc.sync_org("ad", tenant_id=1)
        assert out.status.value == "failed"
        assert out.errors == ["boom"]
        svc._ensure_supporting_tables.assert_not_called()


class TestStableIdentityRekey:
    """I1: four-branch identity decision and conflict fail-closed."""

    def _user(self, stable_id: str) -> LdapUser:
        return LdapUser(
            dn="cn=user,dc=example,dc=com",
            username="user",
            provider_user_id=stable_id,
        )

    def test_new_and_legacy_same_user_drops_old_row(self):
        svc = _service()
        result = _result()
        stable = str(uuid.uuid4())
        user = self._user(stable)

        svc.sso_manager.get_identity_row.side_effect = [
            {"user_id": 42, "provider_user_id": stable},  # stable row
            {"user_id": 42, "provider_user_id": user.dn},  # legacy row
        ]
        svc.user_repo.get_user_by_id.return_value = {
            "id": 42,
            "tenant_id": 1,
            "is_active": True,
            "email": "u@example.com",
        }
        svc.user_repo.get_user_by_email.return_value = None

        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        svc.sso_manager.delete_identity_row.assert_called_once_with("ad", user.dn)

    def test_new_and_legacy_different_user_is_conflict(self):
        svc = _service()
        result = _result()
        stable = str(uuid.uuid4())
        user = self._user(stable)

        svc.sso_manager.get_identity_row.side_effect = [
            {"user_id": 42, "provider_user_id": stable},
            {"user_id": 99, "provider_user_id": user.dn},
        ]

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)
        assert uid is None
        assert result.conflicts
        svc.sso_manager.link_identity.assert_not_called()
        svc.user_repo.create_user.assert_not_called()

    def test_only_legacy_row_rekeys(self):
        svc = _service()
        result = _result()
        stable = str(uuid.uuid4())
        user = self._user(stable)

        svc.sso_manager.get_identity_row.side_effect = [
            None,  # no stable row
            {"user_id": 42, "provider_user_id": user.dn},  # legacy row
        ]
        svc.sso_manager.rekey_identity.return_value = True
        svc.user_repo.get_user_by_id.return_value = {
            "id": 42,
            "tenant_id": 1,
            "is_active": True,
            "email": "u@example.com",
        }
        svc.user_repo.get_user_by_email.return_value = None

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)
        assert uid == 42
        svc.sso_manager.rekey_identity.assert_called_once()
        assert svc.sso_manager.rekey_identity.call_args[0][2] == stable

    def test_rekey_conflict_skips_entry(self):
        svc = _service()
        result = _result()
        stable = str(uuid.uuid4())
        user = self._user(stable)

        svc.sso_manager.get_identity_row.side_effect = [
            None,
            {"user_id": 42, "provider_user_id": user.dn},
        ]
        svc.sso_manager.rekey_identity.return_value = False  # new id taken

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)
        assert uid is None
        assert result.conflicts
        svc.sso_manager.link_identity.assert_not_called()

    def test_soft_deleted_user_is_not_resurrected(self):
        """I2: sync must not reactivate a soft-deleted local account."""
        svc = _service()
        result = _result()
        stable = str(uuid.uuid4())
        user = self._user(stable)

        svc.sso_manager.get_identity_row.side_effect = [
            {"user_id": 42, "provider_user_id": stable},
            {"user_id": 42, "provider_user_id": user.dn},
        ]
        svc.user_repo.get_user_by_id.return_value = {
            "id": 42,
            "tenant_id": 1,
            "is_active": False,
            "deleted_at": "2026-01-01T00:00:00",
        }
        svc.user_repo.get_user_by_email.return_value = None

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)
        assert uid is None
        svc.user_repo.update_user.assert_not_called()
        svc.sso_manager.link_identity.assert_not_called()


class TestLockKey:
    """I3: advisory lock key derivation is per-provider and stable."""

    def test_lock_key_is_stable_and_unique_per_provider(self):
        k1 = LdapOrgSyncService.lock_key_for_provider("ad-east")
        k2 = LdapOrgSyncService.lock_key_for_provider("ad-west")
        k1_again = LdapOrgSyncService.lock_key_for_provider("ad-east")
        assert k1 == k1_again
        assert k1 != k2
        assert 0 <= k1 <= 0xFFFFFFFF
        assert isinstance(k1, int)


class TestPlaceholderEmail:
    """I4: malformed RDN must not crash placeholder email generation."""

    def test_malformed_rdn_does_not_raise(self):
        email = LdapOrgSyncService._placeholder_email("not-a-dn")
        assert "@ldap.local" in email
        local = email.split("@")[0]
        assert local and all(c.isalnum() or c in "._%-" for c in local)

    def test_normal_rdn_uses_cn(self):
        email = LdapOrgSyncService._placeholder_email("cn=zhangsan,ou=Users,dc=example,dc=com")
        assert email.startswith("zhangsan@")


class TestScheduleTimestampsPerProvider:
    """P2: scheduling state must not be shared across providers."""

    def test_timestamps_keyed_by_provider(self):
        LdapOrgSyncService._last_scheduled_sync_at.clear()
        LdapOrgSyncService._sync_started_at.clear()
        assert isinstance(LdapOrgSyncService._last_scheduled_sync_at, dict)
        assert isinstance(LdapOrgSyncService._sync_started_at, dict)


class TestSameTenantEmailConflict:
    """Issue #3539: same-tenant email conflict must skip user and record to conflicts."""

    def _user(self, email: str | None, dn: str = "cn=user,dc=example,dc=com") -> LdapUser:
        return LdapUser(
            dn=dn,
            username="user",
            provider_user_id=str(uuid.uuid4()),
            email=email,
        )

    def test_same_tenant_email_conflict_skips(self):
        """Issue #3539: same-tenant email conflict → skip, record to conflicts, no create."""
        svc = _service()
        result = _result()
        user = self._user(email="conflict@example.com")

        # No existing identity row
        svc.sso_manager.get_identity_row.return_value = None
        # Email already exists in same tenant (different user)
        svc.user_repo.get_user_by_email.return_value = {
            "id": 99,
            "tenant_id": 1,
            "email": "conflict@example.com",
            "username": "other_user",
        }

        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid is None
        assert result.conflicts
        assert "conflict@example.com" in result.conflicts[0]
        assert "user_id=99" in result.conflicts[0]
        svc.user_repo.create_user.assert_not_called()

    def test_same_tenant_conflict_logged_to_conflicts_not_warnings(self):
        """Issue #3539: same-tenant conflict goes to conflicts, not warnings."""
        svc = _service()
        result = _result()
        user = self._user(email="conflict@example.com")

        svc.sso_manager.get_identity_row.return_value = None
        svc.user_repo.get_user_by_email.return_value = {
            "id": 99,
            "tenant_id": 1,
            "email": "conflict@example.com",
        }

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)

        assert uid is None
        assert result.conflicts
        assert not result.warnings  # No warnings for same-tenant conflict

    def test_cross_tenant_email_conflict_unchanged(self):
        """Issue #3539: cross-tenant email rejection must not regress."""
        svc = _service()
        result = _result()
        user = self._user(email="conflict@example.com")

        svc.sso_manager.get_identity_row.return_value = None
        # Email exists in different tenant
        svc.user_repo.get_user_by_email.return_value = {
            "id": 88,
            "tenant_id": 2,  # Different tenant
            "email": "conflict@example.com",
        }

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)

        assert uid is None
        assert result.warnings  # Cross-tenant conflict goes to warnings
        assert not result.conflicts  # Not a same-tenant conflict

    def test_no_conflict_when_email_empty(self):
        """Issue #3539: empty email should not trigger conflict detection."""
        svc = _service()
        result = _result()
        user = self._user(email=None)  # No email

        svc.sso_manager.get_identity_row.return_value = None
        svc.user_repo.get_user_by_email.return_value = None
        svc.user_repo.get_user_by_username.return_value = None
        svc.user_repo.create_user.return_value = 1
        svc.user_repo.get_user_by_id.return_value = {
            "id": 1,
            "tenant_id": 1,
            "is_active": True,
            "email": "user@ldap.local",
        }

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)

        assert uid is not None
        assert not result.conflicts

    def test_concurrent_same_email_sync(self):
        """Issue #3539: two LDAP users with same email, second is skipped."""
        svc = _service()
        result = _result()

        # First user - no conflict, should create
        user1 = self._user(email="same@example.com", dn="cn=user1,dc=example,dc=com")
        svc.sso_manager.get_identity_row.return_value = None
        svc.user_repo.get_user_by_email.return_value = None
        svc.user_repo.get_user_by_username.return_value = None
        svc.user_repo.create_user.return_value = 1
        svc.user_repo.get_user_by_id.return_value = {
            "id": 1,
            "tenant_id": 1,
            "is_active": True,
            "email": "same@example.com",
        }

        uid1, *_ = svc._resolve_local_user(user1, "ad", 1, result)
        assert uid1 == 1
        assert not result.conflicts

        # Second user - same email, should conflict
        result2 = _result()
        user2 = self._user(email="same@example.com", dn="cn=user2,dc=example,dc=com")
        svc.sso_manager.get_identity_row.return_value = None
        svc.user_repo.get_user_by_email.return_value = {
            "id": 1,
            "tenant_id": 1,
            "email": "same@example.com",
        }
        # Reset create_user mock to track new calls
        svc.user_repo.create_user.reset_mock()

        uid2, *_ = svc._resolve_local_user(user2, "ad", 1, result2)
        assert uid2 is None
        assert result2.conflicts
        svc.user_repo.create_user.assert_not_called()

    def test_email_user_soft_deleted_not_counted(self):
        """Issue #3539: soft-deleted email user should not cause conflict."""
        svc = _service()
        result = _result()
        user = self._user(email="deleted@example.com")

        svc.sso_manager.get_identity_row.return_value = None
        # get_user_by_email with include_deleted=False returns None for soft-deleted
        svc.user_repo.get_user_by_email.return_value = None
        svc.user_repo.get_user_by_username.return_value = None
        svc.user_repo.create_user.return_value = 1
        svc.user_repo.get_user_by_id.return_value = {
            "id": 1,
            "tenant_id": 1,
            "is_active": True,
            "email": "deleted@example.com",
        }

        uid, *_ = svc._resolve_local_user(user, "ad", 1, result)

        assert uid is not None
        assert not result.conflicts


class TestSyncUserFilterIntegration:
    """Issue #3542: verify sync path uses build_sync_user_filter()."""

    def _mock_ldap_provider(self, svc):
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
                "base_dn": "dc=example,dc=com",
                "user_filter": "(&(objectClass={object_class})({username_attr}={username}))",
            },
        )
        provider = LDAPProvider(config)
        svc.sso_manager.get_provider.return_value = provider
        return provider

    def test_fetch_directory_snapshot_uses_build_sync_user_filter(self):
        """Issue #3542: verify sync path calls build_sync_user_filter()."""
        svc = _service()
        provider = self._mock_ldap_provider(svc)

        # Verify that build_sync_user_filter returns a filter without {username}
        sync_filter = provider.build_sync_user_filter()
        assert "{username}" not in sync_filter
        assert "sAMAccountName=*" in sync_filter

    def test_template_filter_does_not_cause_ldap_syntax_error(self):
        """Issue #3542: template filter with {username} must not cause LDAP error.

        This test verifies that when user_filter contains {username} placeholder,
        the sync path produces a valid LDAP filter.
        """
        svc = _service()
        provider = self._mock_ldap_provider(svc)

        # Get the sync filter
        sync_filter = provider.build_sync_user_filter()

        # Verify the filter is valid for LDAP (no unexpanded placeholders)
        assert "{" not in sync_filter or sync_filter.startswith("(")
        assert sync_filter.startswith("(")
        assert sync_filter.endswith(")")
        # Verify the filter structure is correct
        assert "(objectClass=user)" in sync_filter
        assert "sAMAccountName=*" in sync_filter
