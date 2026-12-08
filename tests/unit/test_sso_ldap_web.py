#!/usr/bin/env python3
"""Tests for LDAP web-config registration safety (Issue #3536)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

project_root = str(Path(__file__).resolve().parent.parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import app.utils.smtp_crypto as smtp_crypto
from app.modules.sso.manager import RegisterResult, SSOManager
from app.repositories.database import Database
from app.repositories.schema_init import load_schema_from_file
from app.routes.sso import (
    _validate_effective_tenant_for_ldap,
    _validate_ldap_bind_pair,
    _validate_ldap_group_mappings,
    _validate_ldap_target_tenants,
)
from app.utils.encryption_key_registry import reset_registry


@pytest.fixture
def manager(tmp_path, monkeypatch):
    reset_registry()
    monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", "test-ldap-web-key")
    smtp_crypto._password_manager_instance = None
    db = Database(db_url=f"sqlite:///{tmp_path / 'ldap-web.db'}")
    result = SSOManager(db=db)
    load_schema_from_file(db_url=result.db.db_url, dialect="sqlite")
    with patch("app.repositories.database.is_postgresql", return_value=False):
        try:
            yield result
        finally:
            smtp_crypto._password_manager_instance = None
            reset_registry()


def _register(manager, name: str, tenant_id: int, enforce: bool) -> RegisterResult:
    return manager.register_provider(
        name=name,
        provider_type="ldap",
        client_id="",
        client_secret="bind-password",
        authorization_url="",
        token_url="",
        tenant_id=tenant_id,
        extra_params={"server_url": "ldaps://ad.example.com", "base_dn": "dc=example,dc=com"},
        enforce_tenant_scope=enforce,
    )


def test_register_result_keeps_truthiness_contract():
    assert bool(RegisterResult.SUCCESS) is True
    assert bool(RegisterResult.CONFLICT) is False
    assert bool(RegisterResult.FAILED) is False


def test_ldap_registration_rejects_cross_tenant_name(manager):
    assert _register(manager, "corporate-ad", 1, True) is RegisterResult.SUCCESS
    assert _register(manager, "corporate-ad", 2, True) is RegisterResult.CONFLICT
    row = manager.db.fetch_one(
        "SELECT tenant_id FROM sso_providers WHERE name = ?", ("corporate-ad",)
    )
    assert row["tenant_id"] == 1


def test_ldap_registration_allows_same_tenant_upsert(manager):
    assert _register(manager, "corporate-ad", 1, True) is RegisterResult.SUCCESS
    assert _register(manager, "corporate-ad", 1, True) is RegisterResult.SUCCESS
    row = manager.db.fetch_one("SELECT config FROM sso_providers WHERE name = ?", ("corporate-ad",))
    assert row is not None


def test_register_result_states_are_distinct():
    assert RegisterResult.FAILED is not RegisterResult.CONFLICT
    assert len(list(RegisterResult)) == 3


def _register_oauth(manager, tenant_id: int, client_secret: str) -> RegisterResult:
    return manager.register_provider(
        name="google",
        provider_type="oauth2",
        client_id="client-id",
        client_secret=client_secret,
        authorization_url="https://example.com/authorize",
        token_url="https://example.com/token",
        tenant_id=tenant_id,
    )


def test_oauth_registration_with_tenant_id_keeps_unscoped_upsert(manager):
    assert _register_oauth(manager, 1, "first-secret") is RegisterResult.SUCCESS
    assert _register_oauth(manager, 1, "second-secret") is RegisterResult.SUCCESS

    row = manager.db.fetch_one("SELECT config FROM sso_providers WHERE name = ?", ("google",))
    config = manager.deserialize_provider_config(row["config"])
    assert config["client_secret"].get() == "second-secret"


def test_oauth_registration_can_overwrite_other_tenant_provider(manager):
    assert _register_oauth(manager, 1, "first-secret") is RegisterResult.SUCCESS
    assert _register_oauth(manager, 2, "second-secret") is RegisterResult.SUCCESS

    row = manager.db.fetch_one("SELECT tenant_id FROM sso_providers WHERE name = ?", ("google",))
    assert row["tenant_id"] == 2


def test_ldap_target_tenant_validation():
    app = Flask(__name__)
    with app.test_request_context():
        g.user_id = 1
        ok, error = _validate_ldap_target_tenants({"default_tenant_id": "abc"}, 1)
        assert not ok
        assert "positive integer" in error

        with (
            patch(
                "app.routes.sso.user_repo.get_user_by_id",
                return_value={"role": "tenant_admin"},
            ),
            patch("app.routes.sso.get_sso_manager"),
        ):
            ok, error = _validate_ldap_target_tenants({"default_tenant_id": 2}, 1)
            assert not ok
            assert "无权" in error

        manager_mock = MagicMock()
        manager_mock.db.fetch_one.return_value = None
        with (
            patch(
                "app.routes.sso.user_repo.get_user_by_id",
                return_value={"role": "platform_admin"},
            ),
            patch("app.routes.sso.get_sso_manager", return_value=manager_mock),
        ):
            ok, error = _validate_ldap_target_tenants({"org_sync_tenant_id": 99}, 1)
            assert not ok
            assert "does not exist" in error

            manager_mock.db.fetch_one.return_value = {"id": 2}
            ok, error = _validate_ldap_target_tenants({"org_sync_tenant_id": 2}, 1)
            assert ok
            assert error is None


def test_ldap_group_mapping_validation_rejects_unknown_target_type():
    ok, error = _validate_ldap_group_mappings(
        {
            "group_mappings": [
                {
                    "group_dn": "cn=Admins,dc=example,dc=com",
                    "target_type": "org",
                    "target_value": "1",
                }
            ]
        }
    )
    assert not ok
    assert "role" in error

    for invalid_target in ([], {}, None):
        ok, error = _validate_ldap_group_mappings(
            {
                "group_mappings": [
                    {
                        "group_dn": "cn=Admins,dc=example,dc=com",
                        "target_type": invalid_target,
                        "target_value": "1",
                    }
                ]
            }
        )
        assert not ok
        assert "role" in error

    ok, error = _validate_ldap_group_mappings(
        {
            "group_mappings": [
                {
                    "group_dn": "cn=Admins,dc=example,dc=com",
                    "target_type": "role",
                    "target_value": "tenant_admin",
                }
            ]
        }
    )
    assert ok
    assert error is None


def test_tenant_admin_cannot_manage_ldap_in_another_tenant():
    app = Flask(__name__)
    with app.test_request_context():
        g.user_id = 1
        with patch(
            "app.routes.sso.user_repo.get_user_by_id",
            return_value={"role": "tenant_admin", "tenant_id": 1},
        ):
            ok, error = _validate_effective_tenant_for_ldap(2)
            assert not ok
            assert "无权" in error

            ok, error = _validate_effective_tenant_for_ldap(1)
            assert ok
            assert error is None


# =============================================================================
# Issue #3543: bind_dn and password pair validation tests
# =============================================================================


class TestValidateLdapBindPair:
    """Test _validate_ldap_bind_pair function for Issue #3543."""

    def test_both_set_is_valid(self):
        """bind_dn and password both set is valid."""
        ok, error = _validate_ldap_bind_pair(
            {"bind_dn": "cn=admin,dc=example,dc=com"},
            "password123",
        )
        assert ok is True
        assert error is None

    def test_both_empty_is_valid(self):
        """Both bind_dn and password empty is valid (direct bind mode)."""
        ok, error = _validate_ldap_bind_pair({}, "")
        assert ok is True
        assert error is None

    def test_both_none_is_valid(self):
        """Both bind_dn and password None is valid."""
        ok, error = _validate_ldap_bind_pair({}, None)
        assert ok is True
        assert error is None

    def test_bind_dn_only_is_invalid(self):
        """bind_dn set without password is invalid."""
        ok, error = _validate_ldap_bind_pair(
            {"bind_dn": "cn=admin,dc=example,dc=com"},
            "",
        )
        assert ok is False
        assert "must be configured together" in error

    def test_bind_dn_with_none_password_is_invalid(self):
        """bind_dn set with None password is invalid."""
        ok, error = _validate_ldap_bind_pair(
            {"bind_dn": "cn=admin,dc=example,dc=com"},
            None,
        )
        assert ok is False
        assert "must be configured together" in error

    def test_password_only_is_invalid(self):
        """Password set without bind_dn is invalid."""
        ok, error = _validate_ldap_bind_pair({}, "password123")
        assert ok is False
        assert "must be configured together" in error

    def test_whitespace_bind_dn_is_treated_as_set(self):
        """Whitespace-only bind_dn is still treated as set.

        The validation function checks for presence, not validity.
        bind_dn with whitespace and password present is considered valid.
        """
        ok, error = _validate_ldap_bind_pair(
            {"bind_dn": "   "},
            "password123",
        )
        # bind_dn is truthy (non-empty string), password is present
        assert ok is True
        assert error is None

    def test_whitespace_password_is_treated_as_set(self):
        """Whitespace-only password is still treated as set.

        The validation function checks for presence, not validity.
        bind_dn and password with whitespace are both considered present.
        """
        ok, error = _validate_ldap_bind_pair(
            {"bind_dn": "cn=admin,dc=example,dc=com"},
            "   ",
        )
        # Both are considered set (non-empty strings)
        assert ok is True
        assert error is None
