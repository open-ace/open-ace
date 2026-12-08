#!/usr/bin/env python3
"""
Route tests for Issue #3547: SSO Providers endpoint information masking.

Tests for security hardening:
- Unauthenticated responses should not expose tenant_id
- Unauthenticated requests should only return active providers
- Unauthenticated requests should return empty predefined array
- Support for tenant_slug parameter for tenant filtering
- Backward compatibility for authenticated requests
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from flask import g, Flask

project_root = str(Path(__file__).resolve().parent.parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import app.utils.smtp_crypto as smtp_crypto
from app.modules.sso.manager import SSOManager
from app.repositories.database import Database, adapt_boolean_value
from app.repositories.schema_init import load_schema_from_file
from app.routes.sso import sso_bp

ADMIN_SESSION = {
    "user_id": 1,
    "username": "admin",
    "email": "admin@example.com",
    "role": "admin",
}


@pytest.fixture
def sso_manager(tmp_path, monkeypatch):
    """Isolated SSO manager for route tests."""
    from app.utils.encryption_key_registry import reset_registry

    reset_registry()
    monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", "test-sso-masking-key-3547-long-enough")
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
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        # No authentication patch - simulate unauthenticated request
        patch("app.repositories.database.is_postgresql", return_value=False),
    ):
        yield app.test_client()


@pytest.fixture
def client_authenticated(sso_manager):
    """Flask client with authentication for testing authenticated access."""
    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    admin_user = {"id": 1, "username": "admin", "role": "admin", "tenant_id": None}

    @app.before_request
    def set_authenticated_user():
        """Set g.user_id for all requests to simulate authenticated user."""
        g.user_id = 1
        g.user = {"id": 1, "username": "admin", "role": "admin", "tenant_id": None}
        g.user_role = "admin"

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.routes.sso.user_repo.get_user_by_id", return_value=admin_user),
        patch("app.repositories.database.is_postgresql", return_value=False),
    ):
        yield app.test_client()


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
    tenant.is_active.return_value = (status == "active")
    return tenant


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
    # SQLite returns 1 for True, so check truthiness
    assert provider["is_enabled"]
    # Key assertion: tenant_id should NOT be in the response
    assert "tenant_id" not in provider


def test_unauthenticated_tenant_slug_filter_no_tenant_id(
    client_unauthenticated, sso_manager
):
    """Issue #3547: Unauthenticated tenant_slug filter should not expose tenant_id."""
    mock_tenant = _make_mock_tenant(1, "acme-corp", "active")

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        _create_provider(sso_manager, "acme-provider", tenant_id=1, is_active=True)

        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=acme-corp")
        assert resp.status_code == 200

        data = resp.get_json()
        assert len(data["registered"]) == 1

        provider = data["registered"][0]
        assert provider["name"] == "acme-provider"
        assert "tenant_id" not in provider


def test_unauthenticated_only_returns_active_providers(
    client_unauthenticated, sso_manager
):
    """Issue #3547: Unauthenticated requests should only return active providers."""
    _create_provider(sso_manager, "active-provider", is_active=True)
    _create_provider(sso_manager, "inactive-provider", is_active=False)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert "registered" in data

    provider_names = [p["name"] for p in data["registered"]]
    assert "active-provider" in provider_names
    assert "inactive-provider" not in provider_names


def test_unauthenticated_returns_empty_predefined(client_unauthenticated, sso_manager):
    """Issue #3547: Unauthenticated requests should return empty predefined array."""
    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert "predefined" in data
    assert data["predefined"] == []


def test_unauthenticated_no_params_returns_platform_only(
    client_unauthenticated, sso_manager
):
    """Issue #3547: Unauthenticated no params should return only platform-level providers."""
    _create_provider(sso_manager, "platform-provider", tenant_id=None, is_active=True)
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "platform-provider" in provider_names
    assert "tenant-provider" not in provider_names


def test_unauthenticated_tenant_slug_not_found_returns_empty(
    client_unauthenticated, sso_manager
):
    """Issue #3547: Unauthenticated with invalid tenant_slug should return empty list."""
    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=None,
    ):
        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=nonexistent")
        assert resp.status_code == 200

        data = resp.get_json()
        assert data["registered"] == []


def test_unauthenticated_tenant_slug_inactive_returns_empty(
    client_unauthenticated, sso_manager
):
    """Issue #3547: Unauthenticated with inactive tenant should return empty list."""
    mock_tenant = _make_mock_tenant(1, "inactive-tenant", "suspended")

    with patch(
        "app.services.tenant_service.TenantService.get_tenant_by_slug",
        return_value=mock_tenant,
    ):
        resp = client_unauthenticated.get("/api/sso/providers?tenant_slug=inactive-tenant")
        assert resp.status_code == 200

        data = resp.get_json()
        assert data["registered"] == []


def test_authenticated_response_includes_tenant_id(client_authenticated, sso_manager):
    """Issue #3547: Authenticated response should include tenant_id for backward compatibility."""
    _create_provider(sso_manager, "tenant-provider", tenant_id=1, is_active=True)

    resp = client_authenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert len(data["registered"]) >= 1

    tenant_provider = next(
        (p for p in data["registered"] if p["name"] == "tenant-provider"), None
    )
    assert tenant_provider is not None
    assert "tenant_id" in tenant_provider
    assert tenant_provider["tenant_id"] == 1


def test_authenticated_returns_predefined(client_authenticated, sso_manager):
    """Issue #3547: Authenticated requests should return predefined providers."""
    resp = client_authenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    assert "predefined" in data
    assert isinstance(data["predefined"], list)


def test_authenticated_tenant_id_filter_works(client_authenticated, sso_manager):
    """Issue #3547: Authenticated tenant_id parameter should work for backward compatibility."""
    _create_provider(sso_manager, "provider-a", tenant_id=1, is_active=True)
    _create_provider(sso_manager, "provider-b", tenant_id=2, is_active=True)

    resp = client_authenticated.get("/api/sso/providers?tenant_id=1")
    assert resp.status_code == 200

    data = resp.get_json()
    provider_names = [p["name"] for p in data["registered"]]

    assert "provider-a" in provider_names
    assert "provider-b" not in provider_names


def test_ldap_provider_returned_correctly(client_unauthenticated, sso_manager):
    """Issue #3547: LDAP providers should be returned correctly."""
    _create_provider(sso_manager, "ldap-provider", provider_type="ldap", is_active=True)

    resp = client_unauthenticated.get("/api/sso/providers")
    assert resp.status_code == 200

    data = resp.get_json()
    ldap_provider = next(
        (p for p in data["registered"] if p["name"] == "ldap-provider"), None
    )
    assert ldap_provider is not None
    assert ldap_provider["type"] == "ldap"
    assert ldap_provider["is_enabled"]  # Check truthiness
    assert "tenant_id" not in ldap_provider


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
