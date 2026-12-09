#!/usr/bin/env python3
"""
Route tests for SSO provider secret migration and encrypted storage.
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

project_root = str(Path(__file__).resolve().parent.parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import app.utils.smtp_crypto as smtp_crypto
from app.modules.sso.manager import SSOManager
from app.modules.sso.secret_holder import SecretHolder
from app.repositories.database import Database, adapt_boolean_value
from app.repositories.schema_init import load_schema_from_file
from app.routes.sso import _test_url_accessible, sso_bp
from app.utils.outbound_url_guard import OutboundUrlBlockedError

ADMIN_SESSION = {
    "user_id": 1,
    "username": "admin",
    "email": "admin@example.com",
    "role": "admin",
}


@pytest.fixture
def sso_manager(tmp_path, monkeypatch):
    """Isolated SSO manager for route tests."""
    # Issue #1820: Reset EncryptionKeyRegistry before setting new key
    # to ensure the singleton picks up the test-specific encryption key
    from app.utils.encryption_key_registry import reset_registry

    reset_registry()
    monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", "test-route-sso-encryption-key")
    smtp_crypto._password_manager_instance = None

    db = Database(db_url=f"sqlite:///{tmp_path / 'route-sso.db'}")
    manager = SSOManager(db=db)
    load_schema_from_file(db_url=manager.db.db_url, dialect="sqlite")

    try:
        yield manager
    finally:
        smtp_crypto._password_manager_instance = None
        # Issue #1820: Reset EncryptionKeyRegistry after test to avoid
        # contaminating other tests with the test-specific key
        reset_registry()


@pytest.fixture
def client(sso_manager):
    """Flask client with auth and shared SSO manager patched in."""
    from flask import Flask

    app = Flask(__name__)
    app.config["TESTING"] = True
    app.register_blueprint(sso_bp)

    audit_logger = MagicMock()
    admin_user = {"id": 1, "username": "admin", "role": "admin", "tenant_id": None}

    with (
        patch("app.routes.sso.get_sso_manager", return_value=sso_manager),
        patch("app.routes.sso.get_audit_logger", return_value=audit_logger),
        patch("app.routes.sso.user_repo.get_user_by_id", return_value=admin_user),
        patch("app.auth.decorators._authenticate", return_value=(True, ADMIN_SESSION)),
        # Issue #1826: Mock is_postgresql for SQLite tests
        patch("app.repositories.database.is_postgresql", return_value=False),
    ):
        yield app.test_client()


def test_update_provider_rewrites_legacy_plaintext_secret_as_encrypted(client, sso_manager):
    """Updating a legacy provider should preserve the secret without storing plaintext."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "google",
            "oauth2",
            json.dumps(
                {
                    "name": "google",
                    "provider_type": "oauth2",
                    "client_id": "legacy-client",
                    "client_secret": "legacy-secret",
                    "authorization_url": "https://example.com/oauth/authorize",
                    "token_url": "https://example.com/oauth/token",
                    "redirect_uri": "https://app.example.com/callback",
                    "scope": ["openid", "profile", "email"],
                }
            ),
            None,
            adapt_boolean_value(True),
            now,
        ),
    )

    resp = client.put(
        "/api/sso/providers/google",
        headers={"Authorization": "Bearer t"},
        json={
            "client_id": "updated-client",
            "authorization_url": "https://example.com/oauth2/authorize",
        },
    )

    assert resp.status_code == 200

    row = sso_manager.db.fetch_one(
        "SELECT config FROM sso_providers WHERE name = ?",
        ("google",),
    )
    assert row is not None

    raw_config = row["config"]
    stored = json.loads(raw_config)
    restored = sso_manager.deserialize_provider_config(raw_config)

    assert "client_secret" not in stored
    assert stored["client_secret_encrypted"]
    assert "legacy-secret" not in raw_config

    # Issue #2174 F5: client_secret is now wrapped in SecretHolder
    assert isinstance(restored["client_secret"], SecretHolder)
    assert restored["client_secret"].get() == "legacy-secret"

    assert restored["client_id"] == "updated-client"
    assert restored["authorization_url"] == "https://example.com/oauth2/authorize"


def test_test_url_accessible_blocks_metadata_url_before_request():
    # ``_test_url_accessible`` resolves+validates and sends via ``safe_request``.
    # A metadata target fails the single pinned resolution, so the request is
    # refused before any dial.
    with patch("app.routes.sso.requests.head") as mock_head:
        with patch("app.routes.sso.safe_request") as mock_safe:
            mock_safe.side_effect = OutboundUrlBlockedError(
                "Blocked non-public address: 169.254.169.254"
            )
            result = _test_url_accessible("http://169.254.169.254/latest/meta-data/")

    assert not result["success"]
    assert "安全策略" in result["error"]
    # No raw requests call is ever made — the pinned guard refuses first.
    mock_head.assert_not_called()


def test_test_url_accessible_blocks_redirect_to_private_address():
    first_response = MagicMock()
    first_response.status_code = 302
    first_response.headers = {"Location": "http://127.0.0.1/admin"}

    # First hop succeeds (public), redirect target is private -> second
    # ``safe_request`` call fails the pinned resolution and is refused.
    with patch("app.routes.sso.safe_request") as mock_safe:
        mock_safe.side_effect = [
            first_response,
            OutboundUrlBlockedError("blocked non-public address"),
        ]
        result = _test_url_accessible("https://sso.example.com/authorize")

    assert not result["success"]
    assert "blocked non-public address" in result["error"]
    assert mock_safe.call_count == 2


# Issue #3175: Test updated_at timestamp format compatibility


def test_get_provider_detail_returns_iso8601_format(client, sso_manager):
    """GET endpoint should return updated_at in ISO 8601 format."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "test-iso",
            "oauth2",
            json.dumps(
                {
                    "name": "test-iso",
                    "provider_type": "oauth2",
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "authorization_url": "https://example.com/oauth/authorize",
                    "token_url": "https://example.com/oauth/token",
                    "scope": ["openid"],
                }
            ),
            None,
            adapt_boolean_value(True),
            now,
        ),
    )

    resp = client.get("/api/sso/providers/test-iso", headers={"Authorization": "Bearer t"})
    assert resp.status_code == 200

    data = resp.get_json()
    assert "updated_at" in data
    # Should be ISO 8601 format, not RFC 1123
    updated_at = data["updated_at"]
    assert "T" in updated_at  # ISO 8601 contains 'T' separator
    assert "GMT" not in updated_at  # RFC 1123 contains 'GMT'


def test_update_provider_accepts_rfc1123_timestamp(client, sso_manager):
    """PUT endpoint should accept RFC 1123 format for optimistic lock check."""
    # Use time without microseconds - RFC 1123 doesn't support microseconds
    now = datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "test-rfc",
            "oauth2",
            json.dumps(
                {
                    "name": "test-rfc",
                    "provider_type": "oauth2",
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "authorization_url": "https://example.com/oauth/authorize",
                    "token_url": "https://example.com/oauth/token",
                    "scope": ["openid"],
                }
            ),
            None,
            adapt_boolean_value(True),
            now,
        ),
    )

    # Simulate frontend sending RFC 1123 format (legacy Flask jsonify behavior)
    rfc1123_time = now.strftime("%a, %d %b %Y %H:%M:%S GMT")

    resp = client.put(
        "/api/sso/providers/test-rfc",
        headers={"Authorization": "Bearer t"},
        json={
            "client_id": "updated-client",
            "updated_at": rfc1123_time,
        },
    )

    # Should succeed (200), not return 409
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.get_json()}"


def test_update_provider_accepts_iso8601_timestamp(client, sso_manager):
    """PUT endpoint should accept ISO 8601 format for optimistic lock check."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "test-iso-update",
            "oauth2",
            json.dumps(
                {
                    "name": "test-iso-update",
                    "provider_type": "oauth2",
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "authorization_url": "https://example.com/oauth/authorize",
                    "token_url": "https://example.com/oauth/token",
                    "scope": ["openid"],
                }
            ),
            None,
            adapt_boolean_value(True),
            now,
        ),
    )

    # Simulate frontend sending ISO 8601 format (current GET endpoint behavior)
    iso_time = now.isoformat()

    resp = client.put(
        "/api/sso/providers/test-iso-update",
        headers={"Authorization": "Bearer t"},
        json={
            "client_id": "updated-client",
            "updated_at": iso_time,
        },
    )

    # Should succeed (200), not return 409
    assert resp.status_code == 200, f"Expected 200, got {resp.status_code}: {resp.get_json()}"


def test_update_provider_returns_409_on_real_conflict(client, sso_manager):
    """PUT endpoint should return 409 when there's a real concurrent modification."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "test-conflict",
            "oauth2",
            json.dumps(
                {
                    "name": "test-conflict",
                    "provider_type": "oauth2",
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "authorization_url": "https://example.com/oauth/authorize",
                    "token_url": "https://example.com/oauth/token",
                    "scope": ["openid"],
                }
            ),
            None,
            adapt_boolean_value(True),
            now,
        ),
    )

    # Use an old timestamp to simulate concurrent modification
    old_time = (now - timedelta(hours=1)).isoformat()

    resp = client.put(
        "/api/sso/providers/test-conflict",
        headers={"Authorization": "Bearer t"},
        json={
            "client_id": "updated-client",
            "updated_at": old_time,
        },
    )

    # Should return 409 for real conflict
    assert resp.status_code == 409
    assert "已被他人修改" in resp.get_json()["error"]


def test_update_provider_returns_400_on_invalid_timestamp(client, sso_manager):
    """PUT endpoint should return 400 for invalid timestamp format."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "test-invalid",
            "oauth2",
            json.dumps(
                {
                    "name": "test-invalid",
                    "provider_type": "oauth2",
                    "client_id": "test-client",
                    "client_secret": "test-secret",
                    "authorization_url": "https://example.com/oauth/authorize",
                    "token_url": "https://example.com/oauth/token",
                    "scope": ["openid"],
                }
            ),
            None,
            adapt_boolean_value(True),
            now,
        ),
    )

    resp = client.put(
        "/api/sso/providers/test-invalid",
        headers={"Authorization": "Bearer t"},
        json={
            "client_id": "updated-client",
            "updated_at": "not-a-valid-timestamp",
        },
    )

    # Should return 400 for invalid format
    assert resp.status_code == 400
    assert "无效的时间戳格式" in resp.get_json()["error"]


def test_ldap_provider_detail_masks_sensitive_extra_params(client, sso_manager):
    """LDAP detail responses must not echo sensitive extra_params values."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        (
            "ldap",
            "ldap",
            json.dumps(
                {
                    "name": "ldap",
                    "provider_type": "ldap",
                    "extra_params": {
                        "server_url": "ldaps://ad.example.com",
                        "base_dn": "dc=example,dc=com",
                        "api_key": "sensitive-value",
                    },
                }
            ),
            1,
            adapt_boolean_value(True),
            now,
        ),
    )

    resp = client.get(
        "/api/sso/providers/ldap",
        headers={"Authorization": "Bearer t"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["extra_params"]["api_key"] == "***"
    assert "client_secret" not in resp.get_json()


def test_ldap_provider_reset_is_rejected(client, sso_manager):
    """Resetting an LDAP provider must not clear its extra_params."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "ldap",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("ldap", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    resp = client.post(
        "/api/sso/providers/ldap/reset",
        headers={"Authorization": "Bearer t"},
    )
    assert resp.status_code == 409
    row = sso_manager.db.fetch_one("SELECT config FROM sso_providers WHERE name = ?", ("ldap",))
    assert json.loads(row["config"])["extra_params"]["base_dn"] == "dc=example,dc=com"


def test_custom_named_ldap_provider_reset_is_rejected(client, sso_manager):
    """Custom-named LDAP providers must also return 409 on reset."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "ldap-1",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("ldap-1", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    resp = client.post(
        "/api/sso/providers/ldap-1/reset",
        headers={"Authorization": "Bearer t"},
    )
    assert resp.status_code == 409


def test_ldap_test_connection_skips_oauth_only_checks(client, sso_manager):
    """LDAP test results must not fail on missing OAuth fields."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "corporate-ad",
            "provider_type": "ldap",
            "client_id": "",
            "scope": [],
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("corporate-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    # Issue #3548: FakeLDAPProvider needs bind_dn, bind_password, search_bind_mode attributes
    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = None
            self.bind_password = None
            self.search_bind_mode = False

        def test_connection(self):  # allow-no-assert: internal mock method
            return (True, None)

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/corporate-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    checks = {item["check"]: item for item in body["results"]}
    assert checks["authorization_url"]["skipped"] is True
    assert checks["client_id"]["skipped"] is True
    assert checks["scope"]["skipped"] is True
    assert checks["ldap_connection"]["success"] is True
    # Issue #3548: Direct bind mode should have skipped=True
    assert checks["ldap_connection"].get("skipped") is True
    assert checks["base_dn"]["success"] is True


def test_ldap_registration_requires_bind_secret_for_service_account(client, sso_manager):
    """Service-account search cannot work without a bind password."""
    resp = client.post(
        "/api/sso/providers",
        headers={"Authorization": "Bearer t"},
        json={
            "name": "corporate-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "search_bind_mode": True,
            },
        },
    )
    assert resp.status_code == 400
    assert "bind password" in resp.get_json()["error"]


def test_ldap_update_requires_bind_secret_when_enabling_group_mapping(client, sso_manager):
    """Enabling group mapping on an existing LDAP provider needs a bind secret."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "corporate-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("corporate-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    resp = client.put(
        "/api/sso/providers/corporate-ad",
        headers={"Authorization": "Bearer t"},
        json={
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "group_mapping_enabled": True,
            }
        },
    )
    assert resp.status_code == 400
    assert "bind password" in resp.get_json()["error"]


def test_predefined_ldap_registration_cannot_bypass_ldap_validation(client, sso_manager):
    """A false provider_type must not skip predefined LDAP validation."""
    resp = client.post(
        "/api/sso/providers",
        headers={"Authorization": "Bearer t"},
        json={"name": "ldap", "predefined": True, "provider_type": "oauth2"},
    )
    assert resp.status_code == 400
    assert "server_url" in resp.get_json()["error"]


def test_predefined_ldap_spoof_still_runs_group_mapping_validation(client, sso_manager):
    """Predefined LDAP validation runs even when provider_type is disguised."""
    resp = client.post(
        "/api/sso/providers",
        headers={"Authorization": "Bearer t"},
        json={
            "name": "ldap",
            "predefined": True,
            "provider_type": "oauth2",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "group_mappings": [
                    {
                        "group_dn": "cn=Admins,dc=example,dc=com",
                        "target_type": ["role"],
                        "target_value": "1",
                    }
                ],
            },
        },
    )
    assert resp.status_code == 400
    assert "target_type" in resp.get_json()["error"]


def test_ldap_registration_rejects_invalid_group_mapping_target(client, sso_manager):
    resp = client.post(
        "/api/sso/providers",
        headers={"Authorization": "Bearer t"},
        json={
            "name": "corporate-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "group_mappings": [
                    {
                        "group_dn": "cn=Admins,dc=example,dc=com",
                        "target_type": "org",
                        "target_value": "1",
                    }
                ],
            },
        },
    )
    assert resp.status_code == 400
    assert "target_type" in resp.get_json()["error"]


def test_tenant_admin_cannot_register_ldap_for_another_tenant(client, sso_manager):
    with patch(
        "app.routes.sso.user_repo.get_user_by_id",
        return_value={"role": "tenant_admin", "tenant_id": 1},
    ):
        resp = client.post(
            "/api/sso/providers",
            headers={"Authorization": "Bearer t"},
            json={
                "name": "corporate-ad",
                "provider_type": "ldap",
                "tenant_id": 2,
                "extra_params": {
                    "server_url": "ldaps://ad.example.com",
                    "base_dn": "dc=example,dc=com",
                },
            },
        )
    assert resp.status_code == 403
    assert "无权" in resp.get_json()["error"]


def test_tenant_admin_cannot_update_ldap_provider_in_another_tenant(client, sso_manager):
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "corporate-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("corporate-ad", "ldap", config, 2, adapt_boolean_value(True), now),
    )

    with patch(
        "app.routes.sso.user_repo.get_user_by_id",
        return_value={"role": "tenant_admin", "tenant_id": 1},
    ):
        resp = client.put(
            "/api/sso/providers/corporate-ad",
            headers={"Authorization": "Bearer t"},
            json={"extra_params": {"server_url": "ldaps://new.example.com"}},
        )
    assert resp.status_code == 403
    assert "无权" in resp.get_json()["error"]


# Issue #3548: LDAP test_connection behavior tests


def test_ldap_test_connection_direct_bind_mode_server_reachable(client, sso_manager):
    """Direct bind mode (no service account) should return skipped=true when server reachable."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "direct-bind-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("direct-bind-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    # Mock provider with test_connection returning success
    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = None
            self.bind_password = None
            self.search_bind_mode = False

        def test_connection(self):  # allow-no-assert: internal mock method
            # Direct bind mode: socket reachable
            return (True, None)

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/direct-bind-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    ldap_check = next(item for item in body["results"] if item["check"] == "ldap_connection")
    assert ldap_check["success"] is True
    assert ldap_check.get("skipped") is True
    assert ldap_check.get("details", {}).get("reachable") is True


def test_ldap_test_connection_direct_bind_mode_server_unreachable(client, sso_manager):
    """Direct bind mode should return success=false when server unreachable."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "unreachable-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://nonexistent.example.com",
                "base_dn": "dc=example,dc=com",
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("unreachable-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = None
            self.bind_password = None
            self.search_bind_mode = False

        def test_connection(self):  # allow-no-assert: internal mock method
            # Server unreachable
            return (False, "Server unreachable: connection refused")

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/unreachable-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is False
    ldap_check = next(item for item in body["results"] if item["check"] == "ldap_connection")
    assert ldap_check["success"] is False
    assert "Server unreachable" in ldap_check.get("error", "")


def test_ldap_test_connection_service_account_bind_and_search_success(client, sso_manager):
    """Service account mode (search_bind_mode=True) should test bind + search."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "service-account-ad",
            "provider_type": "ldap",
            "client_secret": "bind-password",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=service,ou=Service Accounts,dc=example,dc=com",
                "search_bind_mode": True,
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("service-account-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = "cn=service,ou=Service Accounts,dc=example,dc=com"
            self.bind_password = "bind-password"
            self.search_bind_mode = True

        def test_connection(self):  # allow-no-assert: internal mock method
            # Service account bind + search success
            return (True, None)

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/service-account-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    ldap_check = next(item for item in body["results"] if item["check"] == "ldap_connection")
    assert ldap_check["success"] is True
    # Service account mode should NOT have skipped=true
    assert ldap_check.get("skipped") is not True


def test_ldap_test_connection_service_account_search_failed(client, sso_manager):
    """Service account mode should return failure when search permission denied."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "no-search-ad",
            "provider_type": "ldap",
            "client_secret": "bind-password",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=limited,ou=Service Accounts,dc=example,dc=com",
                "search_bind_mode": True,
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("no-search-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = "cn=limited,ou=Service Accounts,dc=example,dc=com"
            self.bind_password = "bind-password"
            self.search_bind_mode = True

        def test_connection(self):  # allow-no-assert: internal mock method
            # Bind succeeded but search failed
            return (False, "Service account search failed: insufficient access rights")

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/no-search-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is False
    ldap_check = next(item for item in body["results"] if item["check"] == "ldap_connection")
    assert ldap_check["success"] is False
    assert "search failed" in ldap_check.get("error", "").lower()


def test_ldap_test_connection_search_bind_mode_false_with_service_account(client, sso_manager):
    """When search_bind_mode=False with service account, should still skip permission tests."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    config = json.dumps(
        {
            "name": "direct-mode-ad",
            "provider_type": "ldap",
            "client_secret": "bind-password",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=service,ou=Service Accounts,dc=example,dc=com",
                "search_bind_mode": False,  # Explicitly disabled
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("direct-mode-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = "cn=service,ou=Service Accounts,dc=example,dc=com"
            self.bind_password = "bind-password"
            self.search_bind_mode = False  # Explicitly false

        def test_connection(self):  # allow-no-assert: internal mock method
            # Direct mode: only socket test
            return (True, None)

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/direct-mode-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is True
    ldap_check = next(item for item in body["results"] if item["check"] == "ldap_connection")
    assert ldap_check["success"] is True
    # Should have skipped=true because search_bind_mode=False
    assert ldap_check.get("skipped") is True


def test_ldap_test_connection_mixed_config_error(client, sso_manager):
    """Mixed config (only bind_dn or only bind_password) should return error."""
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    # Only bind_dn, no bind_password
    config = json.dumps(
        {
            "name": "mixed-config-ad",
            "provider_type": "ldap",
            "extra_params": {
                "server_url": "ldaps://ad.example.com",
                "base_dn": "dc=example,dc=com",
                "bind_dn": "cn=service,ou=Service Accounts,dc=example,dc=com",
                # No client_secret / bind_password
            },
        }
    )
    sso_manager.db.execute(
        """
        INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """,
        ("mixed-config-ad", "ldap", config, 1, adapt_boolean_value(True), now),
    )

    class FakeLDAPProvider:
        def __init__(self):
            self.bind_dn = "cn=service,ou=Service Accounts,dc=example,dc=com"
            self.bind_password = None  # Missing
            self.search_bind_mode = False

        def test_connection(self):  # allow-no-assert: internal mock method
            # Should return mixed config error
            return (False, "bind_dn and bind_password must be configured together")

    fake_provider = FakeLDAPProvider()
    with (
        patch("app.modules.sso.manager.get_provider_class", return_value=FakeLDAPProvider),
        patch("app.modules.sso.ldap.LDAPProvider", FakeLDAPProvider),
        patch.object(sso_manager, "get_provider", return_value=fake_provider),
    ):
        resp = client.post(
            "/api/sso/providers/mixed-config-ad/test",
            headers={"Authorization": "Bearer t"},
        )

    assert resp.status_code == 200
    body = resp.get_json()
    assert body["success"] is False
    ldap_check = next(item for item in body["results"] if item["check"] == "ldap_connection")
    assert ldap_check["success"] is False
    assert "bind_dn and bind_password" in ldap_check.get("error", "")
