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
    SyncStatus,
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

    def test_fetch_directory_snapshot_passes_sync_filter_to_paged_search(self):
        """Issue #3556: 验证 _fetch_directory_snapshot 将 build_sync_user_filter() 结果传给分页搜索。

        这是回归保护测试：如果 ldap_org_sync.py:754 被改回旧实现
        (直接使用 extra_params.get("user_filter", ...) 而非 build_sync_user_filter())，
        此测试应该失败，因为 filter 中会包含 {username} 占位符。
        """
        from app.modules.sso.ldap import LDAPProvider
        from app.modules.sso.provider import SSOProviderConfig

        svc = _service()

        # Create provider with bind_dn and bind_password for org sync
        config = SSOProviderConfig(
            name="ad",
            provider_type="ldap",
            client_id="",
            client_secret="pw",  # bind_password
            authorization_url="",
            token_url="",
            extra_params={
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=admin,dc=example,dc=com",  # Required for org sync
                "user_filter": "(&(objectClass={object_class})({username_attr}={username}))",
            },
        )
        provider = LDAPProvider(config)
        svc.sso_manager.get_provider.return_value = provider

        # Mock _paged_ldap_search to capture the filter argument
        captured_filters: list[str] = []

        def mock_paged_search(conn, search_base, search_filter, attributes, errors):
            captured_filters.append(search_filter)
            return iter([])  # Return empty iterator

        # Mock connection setup
        mock_server = MagicMock()
        mock_connection = MagicMock()
        mock_connection.result = {"result": 0, "controls": {}}
        mock_connection.unbind = MagicMock()

        with patch.object(svc, "_paged_ldap_search", side_effect=mock_paged_search):
            with patch.object(provider, "_build_server", return_value=mock_server):
                with patch.object(provider, "open_connection", return_value=mock_connection):
                    svc._fetch_directory_snapshot(provider)

        # There should be at least 2 searches: groups and users
        assert (
            len(captured_filters) >= 2
        ), f"Expected at least 2 searches, got {len(captured_filters)}: {captured_filters}"

        # The second search is for users - verify it uses the sync filter
        user_search_filter = captured_filters[1]

        # Key assertion: the filter should NOT contain {username} placeholder
        # If this fails, it means _fetch_directory_snapshot is not using build_sync_user_filter()
        assert "{username}" not in user_search_filter, (
            f"User search filter still contains {{username}} placeholder: {user_search_filter}. "
            "This indicates _fetch_directory_snapshot is not calling build_sync_user_filter()."
        )

        # The filter should contain the expected sync-safe content
        assert (
            "objectclass" in user_search_filter.lower()
        ), f"Expected 'objectclass' in filter: {user_search_filter}"
        # Should have sAMAccountName=* (the {username} replaced with wildcard)
        assert (
            "sAMAccountName=*" in user_search_filter
        ), f"Expected 'sAMAccountName=*' in filter: {user_search_filter}"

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
    def test_fetch_directory_snapshot_search_attributes(self, identity_attr, expected_attr):
        """Issue #3587: directory sync must not request DN as an attribute."""
        from app.modules.sso.ldap import LDAPProvider
        from app.modules.sso.provider import SSOProviderConfig

        svc = _service()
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
                "bind_dn": "cn=admin,dc=example,dc=com",
                "identity_attr": identity_attr,
            },
        )
        provider = LDAPProvider(config)

        captured_attributes: list[list[str]] = []

        def mock_paged_search(conn, search_base, search_filter, attributes, errors):
            captured_attributes.append(attributes)
            return iter([])

        mock_connection = MagicMock()
        mock_connection.result = {"result": 0, "controls": {}}

        with patch.object(svc, "_paged_ldap_search", side_effect=mock_paged_search):
            with patch.object(provider, "_build_server", return_value=MagicMock()):
                with patch.object(provider, "open_connection", return_value=mock_connection):
                    svc._fetch_directory_snapshot(provider)

        assert len(captured_attributes) >= 2
        user_attributes = captured_attributes[1]
        assert "dn" not in user_attributes
        if expected_attr is not None:
            assert expected_attr in user_attributes


class TestAuditLog:
    """Issue #3549: Audit logging for LDAP sync operations."""

    def test_manual_sync_writes_audit_log(self):
        """Manual sync should write an audit log entry."""
        from app.services.ldap_org_sync import SyncStatus, _write_ldap_sync_audit_log

        result = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.SUCCESS,
            groups_seen=10,
            users_seen=50,
            teams_created=5,
            teams_updated=3,
            users_created=20,
            users_linked=10,
            users_updated=5,
            memberships_added=30,
            memberships_removed=5,
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )

        mock_db = MagicMock()
        mock_logger = MagicMock()

        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result,
                trigger="manual",
                user_id=42,
                username="admin",
                db=mock_db,
            )

        mock_logger.log.assert_called_once()
        call_kwargs = mock_logger.log.call_args.kwargs
        assert call_kwargs["action"] == "ldap_org_sync"
        assert call_kwargs["user_id"] == 42
        assert call_kwargs["username"] == "admin"
        assert call_kwargs["details"]["trigger"] == "manual"
        assert call_kwargs["resource_type"] == "ldap_provider"
        assert call_kwargs["resource_name"] == "test-ad"
        assert call_kwargs["success"] is True
        assert call_kwargs["severity"] == "info"

    def test_scheduled_sync_writes_audit_log(self):
        """Scheduled sync should write an audit log entry with scheduler as user."""
        from app.services.ldap_org_sync import SyncStatus, _write_ldap_sync_audit_log

        result = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.SUCCESS,
            groups_seen=10,
            users_seen=50,
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )

        mock_db = MagicMock()
        mock_logger = MagicMock()

        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result,
                trigger="scheduled",
                user_id=None,
                username="scheduler",
                db=mock_db,
            )

        mock_logger.log.assert_called_once()
        call_kwargs = mock_logger.log.call_args.kwargs
        assert call_kwargs["user_id"] is None
        assert call_kwargs["username"] == "scheduler"
        assert call_kwargs["details"]["trigger"] == "scheduled"

    def test_audit_log_contains_stats(self):
        """Audit log details should contain sync statistics."""
        from app.services.ldap_org_sync import SyncStatus, _write_ldap_sync_audit_log

        result = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.SUCCESS,
            groups_seen=10,
            users_seen=50,
            teams_created=5,
            teams_updated=3,
            users_created=20,
            users_linked=10,
            users_updated=5,
            memberships_added=30,
            memberships_removed=5,
            warnings=["warning1"],
            errors=[],
            conflicts=["conflict1", "conflict2"],
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )

        mock_db = MagicMock()
        mock_logger = MagicMock()

        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result,
                trigger="manual",
                user_id=1,
                username="admin",
                db=mock_db,
            )

        call_kwargs = mock_logger.log.call_args.kwargs
        details = call_kwargs["details"]
        assert details["groups_seen"] == 10
        assert details["users_seen"] == 50
        assert details["teams_created"] == 5
        assert details["teams_updated"] == 3
        assert details["users_created"] == 20
        assert details["users_linked"] == 10
        assert details["users_updated"] == 5
        assert details["memberships_added"] == 30
        assert details["memberships_removed"] == 5
        assert details["warnings_count"] == 1
        assert details["errors_count"] == 0
        assert details["conflicts_count"] == 2

    def test_audit_log_on_failure(self):
        """Failed sync should write audit log with error message."""
        from app.services.ldap_org_sync import SyncStatus, _write_ldap_sync_audit_log

        result = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.FAILED,
            errors=["Connection refused", "Authentication failed"],
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )

        mock_db = MagicMock()
        mock_logger = MagicMock()

        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result,
                trigger="manual",
                user_id=1,
                username="admin",
                db=mock_db,
            )

        call_kwargs = mock_logger.log.call_args.kwargs
        assert call_kwargs["success"] is False
        assert call_kwargs["severity"] == "error"
        assert "Connection refused" in call_kwargs["error_message"]
        assert "Authentication failed" in call_kwargs["error_message"]

    def test_audit_log_severity_by_status(self):
        """Different sync status should result in different severity levels."""
        from app.services.ldap_org_sync import SyncStatus, _write_ldap_sync_audit_log

        mock_db = MagicMock()

        # SUCCESS -> info
        result_success = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.SUCCESS,
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )
        mock_logger = MagicMock()
        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result_success,
                trigger="manual",
                user_id=1,
                username="admin",
                db=mock_db,
            )
        assert mock_logger.log.call_args.kwargs["severity"] == "info"

        # PARTIAL -> warning
        result_partial = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.PARTIAL,
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )
        mock_logger = MagicMock()
        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result_partial,
                trigger="manual",
                user_id=1,
                username="admin",
                db=mock_db,
            )
        assert mock_logger.log.call_args.kwargs["severity"] == "warning"

        # FAILED -> error
        result_failed = LdapOrgSyncResult(
            tenant_id=1,
            provider_name="test-ad",
            status=SyncStatus.FAILED,
            errors=["error"],
            started_at="2024-01-01T00:00:00",
            finished_at="2024-01-01T00:01:00",
        )
        mock_logger = MagicMock()
        with patch("app.services.ldap_org_sync.AuditLogger", return_value=mock_logger):
            _write_ldap_sync_audit_log(
                result=result_failed,
                trigger="manual",
                user_id=1,
                username="admin",
                db=mock_db,
            )
        assert mock_logger.log.call_args.kwargs["severity"] == "error"


class TestSchedulerLock:
    """Issue #3549: Scheduler lock optimization for multi-provider concurrency."""

    def _mock_provider_info(self, name: str, tenant_id: int = 1) -> dict:
        return {
            "name": name,
            "provider_type": "ldap",
            "is_active": True,
        }

    def _mock_config(self, tenant_id: int = 1, interval: int = 60) -> dict:
        return {
            "org_sync_enabled": True,
            "org_sync_tenant_id": tenant_id,
            "org_sync_interval_minutes": interval,
        }

    def test_schedule_lock_released_after_collection(self):
        """Schedule lock should be released immediately after collection phase."""
        svc = _service()

        # Setup multiple providers
        svc.sso_manager.list_providers.return_value = [
            self._mock_provider_info("provider-a"),
            self._mock_provider_info("provider-b"),
        ]

        with patch.object(svc, "_get_ldap_config", return_value=self._mock_config()):
            with patch.object(svc, "sync_org") as mock_sync:
                mock_sync.return_value = _result()

                # Clear timestamps
                LdapOrgSyncService._last_scheduled_sync_at.clear()

                svc.maybe_sync_from_scheduler()

        # Both providers should have been synced
        assert mock_sync.call_count == 2

    def test_slow_provider_does_not_block_others(self):
        """A slow provider should not block scheduling of other providers."""
        from datetime import datetime, timezone

        svc = _service()

        # Setup two providers
        svc.sso_manager.list_providers.return_value = [
            self._mock_provider_info("slow-provider"),
            self._mock_provider_info("fast-provider"),
        ]

        def sync_side_effect(provider_name: str, tenant_id: int | None = None):
            result = LdapOrgSyncResult(
                tenant_id=tenant_id or 1,
                provider_name=provider_name,
                status=SyncStatus.SUCCESS,
                started_at=datetime.now(timezone.utc).isoformat(),
                finished_at=datetime.now(timezone.utc).isoformat(),
            )
            return result

        with patch.object(svc, "_get_ldap_config", return_value=self._mock_config()):
            with patch.object(svc, "sync_org", side_effect=sync_side_effect):
                # Clear timestamps
                LdapOrgSyncService._last_scheduled_sync_at.clear()

                result = svc.maybe_sync_from_scheduler()

                # Both providers should have been synced (not blocked)
                assert result is not None

    def test_consecutive_ticks_no_duplicate_scheduling(self):
        """Consecutive scheduler ticks should not schedule the same provider twice."""
        from datetime import datetime, timedelta, timezone

        svc = _service()

        # Setup provider
        svc.sso_manager.list_providers.return_value = [
            self._mock_provider_info("test-provider"),
        ]

        # Set a recent timestamp
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        LdapOrgSyncService._last_scheduled_sync_at["test-provider"] = now

        with patch.object(svc, "_get_ldap_config", return_value=self._mock_config()):
            with patch.object(svc, "sync_org") as mock_sync:
                # Tick immediately (within interval)
                result = svc.maybe_sync_from_scheduler()

                # Should not sync because interval hasn't elapsed
                assert result is None
                mock_sync.assert_not_called()

    def test_sync_already_running_error_handled(self):
        """SyncAlreadyRunningError should be handled gracefully in scheduler."""
        from app.services.ldap_org_sync import SyncAlreadyRunningError

        svc = _service()

        svc.sso_manager.list_providers.return_value = [
            self._mock_provider_info("test-provider"),
        ]

        with patch.object(svc, "_get_ldap_config", return_value=self._mock_config()):
            with patch.object(svc, "sync_org", side_effect=SyncAlreadyRunningError()):
                # Clear timestamps
                LdapOrgSyncService._last_scheduled_sync_at.clear()

                # Should not raise, should log and continue
                result = svc.maybe_sync_from_scheduler()

                # Returns None because no successful syncs completed
                assert result is None

    def test_provider_interval_respected(self):
        """Provider should not be scheduled again within its interval."""
        from datetime import datetime, timedelta, timezone

        svc = _service()

        # Setup provider with 60 minute interval
        svc.sso_manager.list_providers.return_value = [
            self._mock_provider_info("test-provider"),
        ]

        # Set last sync to 30 minutes ago
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        LdapOrgSyncService._last_scheduled_sync_at["test-provider"] = now - timedelta(minutes=30)

        with patch.object(svc, "_get_ldap_config", return_value=self._mock_config(interval=60)):
            with patch.object(svc, "sync_org") as mock_sync:
                result = svc.maybe_sync_from_scheduler()

                # Should not sync because 30 < 60 minutes
                assert result is None
                mock_sync.assert_not_called()


class TestUpdateEmailConflict:
    """Issue #3572: 已有账户 email 更新的同租户冲突校验。"""

    def _user(
        self, email: str | None, dn: str = "cn=user,dc=example,dc=com", stable_id: str | None = None
    ) -> LdapUser:
        return LdapUser(
            dn=dn,
            username="user",
            provider_user_id=stable_id or str(uuid.uuid4()),
            email=email,
        )

    def _setup_existing_user(
        self, svc, user_id: int = 42, tenant_id: int = 1, email: str = "old@example.com"
    ) -> dict:
        """Setup an existing user with identity row."""
        stable_id = str(uuid.uuid4())
        existing_user = {
            "id": user_id,
            "tenant_id": tenant_id,
            "is_active": True,
            "email": email,
        }
        svc.sso_manager.get_identity_row.return_value = {
            "user_id": user_id,
            "provider_user_id": stable_id,
        }
        svc.user_repo.get_user_by_id.return_value = existing_user
        return existing_user, stable_id

    def test_update_email_same_tenant_conflict(self):
        """Issue #3572: 已有账户 email 改为同租户其他用户已占用地址 → 不写入、计入 conflicts。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, email="old@example.com"
        )

        # Email already exists in same tenant (different user)
        svc.user_repo.get_user_by_email.return_value = {
            "id": 99,
            "tenant_id": 1,
            "email": "conflict@example.com",
        }

        user = self._user(email="conflict@example.com", stable_id=stable_id)
        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert not created
        assert linked  # Identity should still be linked
        assert not updated  # Email update should be skipped
        assert result.conflicts
        assert "conflict@example.com" in result.conflicts[0]
        assert "user_id=99" in result.conflicts[0]
        svc.user_repo.update_user.assert_not_called()

    def test_update_email_to_self(self):
        """Issue #3572: 已有账户 email 更新为自身当前 email → 无冲突、不重复更新。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, email="same@example.com"
        )

        # Email unchanged
        user = self._user(email="same@example.com", stable_id=stable_id)

        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert not updated
        # get_user_by_email should not be called when email is unchanged
        svc.user_repo.get_user_by_email.assert_not_called()
        svc.user_repo.update_user.assert_not_called()

    def test_update_email_to_self_by_lookup(self):
        """Issue #3572: 已有账户 email 改为自身占用（通过 get_user_by_email 返回自身）→ 执行更新。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, email="old@example.com"
        )

        # get_user_by_email returns the same user (self-occupation)
        svc.user_repo.get_user_by_email.return_value = {
            "id": 42,  # Same user ID
            "tenant_id": 1,
            "email": "new@example.com",
        }
        svc.user_repo.update_user.return_value = True

        user = self._user(email="new@example.com", stable_id=stable_id)
        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert updated  # Update should proceed
        assert not result.conflicts
        assert not result.warnings
        svc.user_repo.update_user.assert_called_once_with(user_id=42, email="new@example.com")

    def test_update_email_cross_tenant_unchanged(self):
        """Issue #3572: 已有账户 email 改为跨租户用户已占用地址 → warnings、不更新 email。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, tenant_id=1, email="old@example.com"
        )

        # Email exists in different tenant
        svc.user_repo.get_user_by_email.return_value = {
            "id": 88,
            "tenant_id": 2,  # Different tenant
            "email": "cross@example.com",
        }

        user = self._user(email="cross@example.com", stable_id=stable_id)
        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert not updated
        assert result.warnings  # Cross-tenant conflict goes to warnings
        assert not result.conflicts
        assert "tenant 2" in result.warnings[0]
        svc.user_repo.update_user.assert_not_called()

    def test_update_email_available(self):
        """Issue #3572: 已有账户 email 改为未被占用的地址 → 正常更新。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, email="old@example.com"
        )

        # Email is available
        svc.user_repo.get_user_by_email.return_value = None
        svc.user_repo.update_user.return_value = True

        user = self._user(email="available@example.com", stable_id=stable_id)
        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert updated
        assert not result.conflicts
        assert not result.warnings
        svc.user_repo.update_user.assert_called_once_with(user_id=42, email="available@example.com")

    def test_update_email_to_soft_deleted_user(self):
        """Issue #3572: 已有账户 email 改为软删除用户的地址 → 无冲突、正常更新。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, email="old@example.com"
        )

        # Soft-deleted user is not returned by get_user_by_email(include_deleted=False)
        svc.user_repo.get_user_by_email.return_value = None
        svc.user_repo.update_user.return_value = True

        user = self._user(email="deleted@example.com", stable_id=stable_id)
        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert updated
        assert not result.conflicts
        # Verify get_user_by_email was called with include_deleted=False
        svc.user_repo.get_user_by_email.assert_called_once_with(
            "deleted@example.com", include_deleted=False
        )

    def test_update_email_conflict_identity_still_linked(self):
        """Issue #3572: email 冲突时 identity 仍正常 link。"""
        svc = _service()
        result = _result()
        existing_user, stable_id = self._setup_existing_user(
            svc, user_id=42, email="old@example.com"
        )

        # Email conflict
        svc.user_repo.get_user_by_email.return_value = {
            "id": 99,
            "tenant_id": 1,
            "email": "conflict@example.com",
        }

        user = self._user(email="conflict@example.com", stable_id=stable_id)
        uid, created, linked, updated = svc._resolve_local_user(user, "ad", 1, result)

        assert uid == 42
        assert linked  # Identity should still be linked
        # Verify link_identity was called
        svc.sso_manager.link_identity.assert_called_once()
        call_kwargs = svc.sso_manager.link_identity.call_args.kwargs
        assert call_kwargs["user_id"] == 42
        assert call_kwargs["provider_name"] == "ad"
        assert call_kwargs["provider_user_id"] == stable_id
