#!/usr/bin/env python3
"""
Route tests for Issue #3547: SSO Providers endpoint information masking.
Route tests for Issue #3591: Fix tenant-level providers not visible in admin UI.

Tests for security hardening:
- Unauthenticated responses should not expose tenant_id
- Unauthenticated requests should only return active providers
- Unauthenticated requests should return empty predefined array
- Support for tenant_slug parameter for tenant filtering
- Authenticated requests can see tenant-level providers
- Cross-tenant access control for non-platform-admin users

IMPORTANT: These tests use real authentication flow with optional_session_auth.
The tests patch _load_user_from_token to simulate authentication without
manually setting g.user_id (which was the root cause of the #3547 test gap).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from flask import Flask, g

project_root = str(Path(__file__).resolve().parent.parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import app.utils.smtp_crypto as smtp_crypto
from app.models.user import User
from app.modules.sso.manager import SSOManager
from app.repositories.database import Database, adapt_boolean_value
from app.repositories.schema_init import load_schema_from_file
from app.routes.sso import sso_bp

# ============================================================================
# Fixtures
# ============================================================================


@pytest.fixture
def sso_manager(tmp_path, monkeypatch):
    """Isolated SSO manager for route tests."""
    from app.utils.encryption_key_registry import reset_registry

    reset_registry()
    monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", "test-sso-masking-key-3547-long-enough")
    monkeypatch.setenv("SECRET_KEY", "test-secret-key-for-sso-tests-min-32-characters")
    smtp_crypto._password_manager_instance = None

    db = Database(db_url=f"sqlite:///{tmp_path / 'sso-masking-3547.db'}")
    manager = SSOManager(db=db)
    load_schema_from_file(db_url=manager.db.db_url, dialect="sqlite")

    try:
        yield manager
    finally:
        smtp_crypto._password_manager_instance = None
        reset_registry()


@pytest.fixture
def client_unauthenticated(sso_manager):
    """Flask client without authentication for testing unauthenticated access."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
    ):
        yield app.test_client()


@pytest.fixture
def client_platform_admin(sso_manager):
    """Flask client with platform admin authentication."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    admin_user = {
        "id": 1,
        "username": "platform_admin",
        "role": "platform_admin",
        "tenant_id": None,
        "must_change_password": False,
    }

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
        patch("app.auth.decorators._load_user_from_token", return_value=admin_user),
    ):
        client = app.test_client()
        client.set_cookie("session_token", "test-platform-admin-token")
        yield client


@pytest.fixture
def client_tenant_admin(sso_manager):
    """Flask client with tenant admin authentication."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    tenant_user = {
        "id": 2,
        "username": "tenant_admin",
        "role": "tenant_admin",
        "tenant_id": 1,
        "must_change_password": False,
    }

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
        patch("app.auth.decorators._load_user_from_token", return_value=tenant_user),
    ):
        client = app.test_client()
        client.set_cookie("session_token", "test-tenant-admin-token")
        yield client


@pytest.fixture
def client_user_no_tenant(sso_manager):
    """Flask client with regular user (no tenant) authentication."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    user = {
        "id": 3,
        "username": "user_no_tenant",
        "role": "user",
        "tenant_id": None,
        "must_change_password": False,
    }

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
        patch("app.auth.decorators._load_user_from_token", return_value=user),
    ):
        client = app.test_client()
        client.set_cookie("session_token", "test-user-no-tenant-token")
        yield client


@pytest.fixture
def client_must_change_password(sso_manager):
    """Flask client with user that must change password (degraded to public view)."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    user = {
        "id": 4,
        "username": "must_change_pwd",
        "role": "platform_admin",
        "tenant_id": 1,
        "must_change_password": True,  # This causes degradation to public view
    }

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
        patch("app.auth.decorators._load_user_from_token", return_value=user),
    ):
        client = app.test_client()
        client.set_cookie("session_token", "test-must-change-pwd-token")
        yield client


# ============================================================================
# Helper Functions
# ============================================================================


def _create_provider(
    sso_manager: SSOManager,
    name: str,
    provider_type: str = "oauth2",
    tenant_id: int | None = None,
    is_active: bool = True,
) -> None:
    """Helper to create a provider directly in the database."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            name,
            provider_type,
            json.dumps(
                {
                    "name": name,
                    "provider_type": provider_type,
                    "client_id": f"{name}-client",
                    "client_secret": f"{name}-secret",
                    "authorization_url": f"https://example.com/{name}/authorize",
                    "token_url": f"https://example.com/{name}/token",
                    "scope": ["openid", "profile", "email"],
                }
            ),
            tenant_id,
            adapt_boolean_value(is_active),
            now,
        ),
    )


def _make_mock_tenant(tenant_id: int, slug: str, status: str = "active"):
    """Create a mock Tenant object for testing."""
    from app.models.tenant import Tenant

    tenant = MagicMock(spec=Tenant)
    tenant.id = tenant_id
    tenant.slug = slug
    tenant.status = status
    tenant.is_active.return_value = status == "active"
    return tenant


# ============================================================================
# Test: Unauthenticated - Security Hardening
# ============================================================================


def test_unauthenticated_response_no_tenant_id(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated response should not expose tenant_id."""
    _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert "registered" in data
    assert len(data["registered"]) == 1

    provider = data["registered"][0]
    assert provider["name"] == "platform-provider"
    assert provider["type"] == "oauth2"
    assert provider["is_enabled"]
    # Key assertion: tenant_id should NOT be in the response
    assert "tenant_id" not in provider


def test_unauthenticated_tenant_slug_filter_no_tenant_id(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated tenant_slug filter should not expose tenant_id."""
    mock_tenant = _make_mock_tenant(1, "acme-corp", "active")
    _create_provider(sso_manager, "acme-provider", tenant_id=1, is_active=True)

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=acme-corp")
        assert resp.status_code == 200

        data = resp.get_json()
        assert len(data["registered"]) == 1

        provider = data["registered"][0]
        assert provider["name"] == "acme-provider"
        assert "tenant_id" not in provider


def test_unauthenticated_only_returns_active_providers(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated requests should only return active providers."""
    _create_provider(sso_manager, "active-provider", is_active=True)
    _create_provider(sso_manager, "inactive-provider", is_active=False)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "active-provider" in provider_names
    assert "inactive-provider" not in provider_names


def test_unauthenticated_returns_empty_predefined(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated requests should return empty predefined array."""
    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert data["predefined"] == []


def test_unauthenticated_no_params_returns_platform_only(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated no params should return only platform-level providers."""
    _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "platform-provider" in provider_names
    assert "tenant-provider" not in provider_names


def test_unauthenticated_tenant_slug_not_found_returns_empty(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated with invalid tenant_slug should return empty list."""
    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=None,
    ):
        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=nonexistent")
        assert resp.status_code == 200
        assert resp.get_json()["registered"] == []


def test_unauthenticated_tenant_slug_inactive_returns_empty(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated with inactive tenant should return empty list."""
    mock_tenant = _make_mock_tenant(1, "inactive-tenant", "suspended")

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=inactive-tenant")
        assert resp.status_code == 200
        assert resp.get_json()["registered"] == []


def test_unauthenticated_tenant_id_ignored(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated requests should ignore tenant_id parameter."""
    _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    # Request with tenant_id=1 should still return only platform-level
    resp = client_unauthenticated.get("/api/sso/providers?tenant_id=1")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "platform-provider" in provider_names
    assert "tenant-provider" not in provider_names


# ============================================================================
# Test: Issue #3591 - Tenant-level Providers Visible to Authenticated Users
# ============================================================================


def test_authenticated_tenant_provider_visible(client_platform_admin, sso_manager):
    """Issue #3591: Tenant-level providers should be visible to authenticated platform admins."""
    _create_provider(sso_manager, "tenant-ldap", provider_type="ldap", tenant_id=1, is_active=True)

    resp = client_platform_admin.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "tenant-ldap" in provider_names
    # Should include tenant_id for authenticated requests
    tenant_provider = next(p for p in data["registered"] if p["name"] == "tenant-ldap")
    assert "tenant_id" in tenant_provider
    assert tenant_provider["tenant_id"] == 1


def test_authenticated_includes_tenant_id(client_platform_admin, sso_manager):
    """Issue #3547: Authenticated response should include tenant_id."""
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_platform_admin.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    tenant_provider = next((p for p in data["registered"] if p["name"] == "tenant-provider"), None)
    assert tenant_provider is not None
    assert "tenant_id" in tenant_provider
    assert tenant_provider["tenant_id"] == 1


def test_authenticated_returns_predefined(client_platform_admin, sso_manager):
    """Issue #3547: Authenticated requests should return predefined providers."""
    resp = client_platform_admin.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert "predefined" in data
    assert isinstance(data["predefined"], list)


def test_authenticated_includes_inactive_providers(client_platform_admin, sso_manager):
    """Issue #3591: Authenticated requests should include inactive providers."""
    _create_provider(sso_manager, "active-provider", tenant_id=1, is_active=True)
    _create_provider(sso_manager, "inactive-provider", tenant_id=1, is_active=False)

    resp = client_platform_admin.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    # Both should be visible to authenticated users
    assert "active-provider" in provider_names
    assert "inactive-provider" in provider_names

    # Check is_enabled field
    active_p = next(p for p in data["registered"] if p["name"] == "active-provider")
    inactive_p = next(p for p in data["registered"] if p["name"] == "inactive-provider")
    # SQLite returns 1/0 instead of True/False, so check truthiness
    assert active_p["is_enabled"]
    assert not inactive_p["is_enabled"]


# ============================================================================
# Test: Issue #3591 - Cross-tenant Access Control
# ============================================================================


def test_tenant_admin_cannot_access_other_tenant_by_id(client_tenant_admin, sso_manager):
    """Issue #3591: tenant_admin should not access other tenant's providers by tenant_id."""
    _create_provider(sso_manager, "provider-b", tenant_id=2, is_active=True)

    resp = client_tenant_admin.get("/api/sso/providers?tenant_id=2")

    # Should return 403 for cross-tenant access
    assert resp.status_code == 403
    assert "无权" in resp.get_json()["error"]


def test_tenant_admin_cannot_access_other_tenant_by_slug(client_tenant_admin, sso_manager):
    """Issue #3591: tenant_admin should not access other tenant's providers by tenant_slug."""
    mock_tenant = _make_mock_tenant(2, "tenant-b", "active")

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        resp = client_tenant_admin.get("/api/sso/providers?tenant_slug=tenant-b")

        # Should return 403 for cross-tenant access
        assert resp.status_code == 403


def test_tenant_admin_can_see_own_tenant_providers(client_tenant_admin, sso_manager):
    """Issue #3591: tenant_admin should see providers in their own tenant."""
    _create_provider(sso_manager, "tenant-a-provider", tenant_id=1, is_active=True)

    resp = client_tenant_admin.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "tenant-a-provider" in provider_names


def test_platform_admin_can_access_any_tenant(client_platform_admin, sso_manager):
    """Issue #3591: Platform admin should see any tenant's providers."""
    _create_provider(sso_manager, "provider-a", tenant_id=1, is_active=True)
    _create_provider(sso_manager, "provider-b", tenant_id=2, is_active=True)

    # Access tenant 1
    resp = client_platform_admin.get("/api/sso/providers?tenant_id=1")
    assert resp.status_code == 200
    assert "provider-a" in [p["name"] for p in resp.get_json()["registered"]]

    # Access tenant 2
    resp = client_platform_admin.get("/api/sso/providers?tenant_id=2")
    assert resp.status_code == 200
    assert "provider-b" in [p["name"] for p in resp.get_json()["registered"]]


def test_legacy_admin_role_treated_as_platform_admin(sso_manager):
    """Issue #3591: Legacy admin role should be treated as platform admin."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    # Legacy admin role
    admin_user = {
        "id": 1,
        "username": "legacy_admin",
        "role": "admin",  # Legacy role
        "tenant_id": None,
        "must_change_password": False,
    }

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
        patch("app.auth.decorators._load_user_from_token", return_value=admin_user),
    ):
        client = app.test_client()
        client.set_cookie("session_token", "legacy-admin-token")

        _create_provider(sso_manager, "provider-a", tenant_id=1, is_active=True)

        resp = client.get("/api/sso/providers?tenant_id=1")
        assert resp.status_code == 200
        assert "provider-a" in [p["name"] for p in resp.get_json()["registered"]]


# ============================================================================
# Test: Issue #3591 - Parameter Consistency
# ============================================================================


def test_authenticated_tenant_id_slug_inconsistent_returns_400(client_platform_admin, sso_manager):
    """Issue #3591: Inconsistent tenant_id and tenant_slug should return 400."""
    mock_tenant = _make_mock_tenant(2, "tenant-b", "active")

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        # tenant_id=1, tenant_slug=tenant-b (resolves to id=2) - inconsistent
        resp = client_platform_admin.get("/api/sso/providers?tenant_id=1&tenant_slug=tenant-b")

        assert resp.status_code == 400
        assert "tenant_id and tenant_slug refer to different tenants" in resp.get_json()["error"]


def test_unauthenticated_tenant_id_slug_inconsistent_no_error(client_unauthenticated, sso_manager):
    """Issue #3591: Unauthenticated inconsistent params should not return error."""
    mock_tenant = _make_mock_tenant(2, "tenant-b", "active")
    _create_provider(sso_manager, "provider-b", tenant_id=2, is_active=True)

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        # Should use tenant_slug priority, ignore tenant_id mismatch
        resp = client_unauthenticated.get("/api/sso/providers?tenant_id=1&tenant_slug=tenant-b")

        # Should not return error status code (prevents tenant enumeration)
        assert resp.status_code == 200
        # Should return tenant-b's providers (slug priority)
        assert "provider-b" in [p["name"] for p in resp.get_json()["registered"]]


# ============================================================================
# Test: Issue #3591 - Edge Cases
# ============================================================================


def test_user_without_tenant_no_params_returns_platform_only(client_user_no_tenant, sso_manager):
    """Issue #3591: User with g.tenant_id=None should only see platform-level providers."""
    _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_user_no_tenant.get("/api/sso/providers")
    assert resp.status_code == 200

    provider_names = [p["name"] for p in resp.get_json()["registered"]]
    assert "platform-provider" in provider_names
    assert "tenant-provider" not in provider_names


def test_user_without_tenant_explicit_tenant_id_returns_403(client_user_no_tenant, sso_manager):
    """Issue #3591: User without tenant cannot access any specific tenant."""
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_user_no_tenant.get("/api/sso/providers?tenant_id=1")

    assert resp.status_code == 403


def test_must_change_password_user_falls_back_to_unauthenticated(
    client_must_change_password, sso_manager
):
    """Issue #3591: User with must_change_password should get degraded view."""
    _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_must_change_password.get("/api/sso/providers")
    assert resp.status_code == 200

    # Should fall back to unauthenticated behavior
    provider_names = [p["name"] for p in resp.get_json()["registered"]]
    assert "platform-provider" in provider_names
    assert "tenant-provider" not in provider_names


def test_invalid_token_falls_back_to_unauthenticated(client_unauthenticated, sso_manager):
    """Issue #3591: Invalid token should be treated as unauthenticated."""
    # Create an app with a token that will fail validation
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.secret_key = "test-secret-key-for-sso-tests-min-32-characters"
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.repositories.database.is_postgresql", return_value=False),
        # Return None to simulate invalid/expired token
        patch("app.auth.decorators._load_user_from_token", return_value=None),
    ):
        client = app.test_client()
        client.set_cookie("session_token", "invalid-token")

        _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)
        _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

        resp = client.get("/api/sso/providers")
        assert resp.status_code == 200

        # Should fall back to unauthenticated behavior
        provider_names = [p["name"] for p in resp.get_json()["registered"]]
        assert "platform-provider" in provider_names
        assert "tenant-provider" not in provider_names


# ============================================================================
# Test: Regression Guard - No Manual g.user_id Setting
# ============================================================================


def test_no_manual_g_user_id_setting_in_tests():
    """
    Regression guard: Ensure tests do NOT manually set g.user_id.

    The original #3547 tests manually set g.user_id in before_request,
    which did not catch the real authentication flow bug.
    """
    import ast

    test_file = Path(__file__).read_text()
    tree = ast.parse(test_file)

    found_manual_assignment = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Attribute):
                    if (
                        isinstance(target.value, ast.Name)
                        and target.value.id == "g"
                        and target.attr == "user_id"
                    ):
                        found_manual_assignment = True

    # Assert that no manual g.user_id assignment was found
    assert not found_manual_assignment, (
        "Test file contains manual g.user_id assignment - "
        "this bypasses real authentication flow."
    )


# ============================================================================
# Test: SSOManager List Providers
# ============================================================================


def test_list_providers_is_active_filter(sso_manager):
    """Issue #3547: SSOManager.list_providers should filter by is_active."""
    _create_provider(sso_manager, "active-provider", is_active=True)
    _create_provider(sso_manager, "inactive-provider", is_active=False)

    all_providers = sso_manager.list_providers()
    all_names = [p["name"] for p in all_providers]
    assert "active-provider" in all_names
    assert "inactive-provider" in all_names

    active_providers = sso_manager.list_providers(is_active=True)
    active_names = [p["name"] for p in active_providers]
    assert "active-provider" in active_names
    assert "inactive-provider" not in active_names

    inactive_providers = sso_manager.list_providers(is_active=False)
    inactive_names = [p["name"] for p in inactive_providers]
    assert "active-provider" not in inactive_names
    assert "inactive-provider" in inactive_names


def test_list_providers_tenant_id_and_is_active_combined(sso_manager):
    """Issue #3547: SSOManager.list_providers should support combined filters."""
    _create_provider(sso_manager, "platform-active", tenant_id=None, is_active=True)
    _create_provider(sso_manager, "platform-inactive", tenant_id=None, is_active=False)

    result = sso_manager.list_providers(is_active=True)
    platform_active = [p for p in result if p.get("tenant_id") is None]
    assert len(platform_active) == 1
    assert platform_active[0]["name"] == "platform-active"


def test_tenant_slug_parameter_priority(client_unauthenticated, sso_manager):
    """Issue #3547: tenant_slug should take priority over tenant_id for unauthenticated requests."""
    mock_tenant = _make_mock_tenant(2, "tenant-b", "active")
    _create_provider(sso_manager, "provider-a", tenant_id=1, is_active=True)
    _create_provider(sso_manager, "provider-b", tenant_id=2, is_active=True)

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        # Both parameters provided, tenant_slug should take priority
        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=tenant-b&tenant_id=1")
        assert resp.status_code == 200

        data = resp.get_json()
        provider_names = [p["name"] for p in data["registered"]]

        # Should return tenant-b's providers (tenant_slug priority)
        assert "provider-b" in provider_names
        assert "provider-a" not in provider_names


def test_ldap_provider_returned_correctly(client_unauthenticated, sso_manager):
    """Issue #3547: LDAP providers should be returned correctly."""
    _create_provider(sso_manager, "ldap-provider", provider_type="ldap", is_active=True)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    ldap_provider = next((p for p in data["registered"] if p["name"] == "ldap-provider"), None)
    assert ldap_provider is not None
    assert ldap_provider["type"] == "ldap"
    assert ldap_provider["is_enabled"]
    assert "tenant_id" not in ldap_provider
