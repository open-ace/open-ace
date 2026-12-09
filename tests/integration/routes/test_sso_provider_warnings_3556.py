#!/usr/bin/env python3
"""
Route tests for SSO provider user_filter template warnings.

Issue #3556: Validate that API returns warnings for user_filter templates
containing {username} placeholder.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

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
    monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", "test-route-sso-warnings-key-32chars")
    smtp_crypto._password_manager_instance = None

    db = Database(db_url=f"sqlite:///{tmp_path / 'route-sso-warnings.db'}")
    manager = SSOManager(db=db)
    load_schema_from_file(db_url=manager.db.db_url, dialect="sqlite")

    try:
        yield manager
    finally:
        smtp_crypto._password_manager_instance = None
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
        patch("app.repositories.database.is_postgresql", return_value=False),
    ):
        yield app.test_client()


@pytest.mark.issue(3556)
class TestUserFilterWarnings:
    """Issue #3556: Test API returns warnings for user_filter templates."""

    def test_register_ldap_provider_with_username_placeholder_returns_warning(self, client):
        """Test that registering LDAP provider with {username} in user_filter returns warning."""
        response = client.post(
            "/api/sso/providers",
            headers={"Authorization": "Bearer test"},
            json={
                "name": "test-ldap-warning",
                "provider_type": "ldap",
                "client_id": "",
                "client_secret": "bind_password",
                "extra_params": {
                    "server_url": "ldaps://ldap.example.com",
                    "base_dn": "dc=example,dc=com",
                    "bind_dn": "cn=admin,dc=example,dc=com",
                    "user_filter": "(&(objectClass={object_class})({username_attr}={username}))",
                },
            },
        )

        assert (
            response.status_code == 201
        ), f"Expected 201, got {response.status_code}: {response.json}"
        data = response.json
        assert "message" in data
        assert "warnings" in data, f"Expected 'warnings' in response: {data}"
        assert len(data["warnings"]) == 1
        assert "{username}" in data["warnings"][0] or "wildcard" in data["warnings"][0].lower()

    def test_register_ldap_provider_without_username_placeholder_no_warning(self, client):
        """Test that registering LDAP provider without {username} in user_filter returns no warning."""
        response = client.post(
            "/api/sso/providers",
            headers={"Authorization": "Bearer test"},
            json={
                "name": "test-ldap-no-warning",
                "provider_type": "ldap",
                "client_id": "",
                "client_secret": "bind_password",
                "extra_params": {
                    "server_url": "ldaps://ldap.example.com",
                    "base_dn": "dc=example,dc=com",
                    "bind_dn": "cn=admin,dc=example,dc=com",
                    "user_filter": "(objectClass=user)",  # No placeholders
                },
            },
        )

        assert response.status_code == 201
        data = response.json
        assert "message" in data
        # warnings should not be present if empty
        assert "warnings" not in data or len(data.get("warnings", [])) == 0

    def test_update_ldap_provider_with_username_placeholder_returns_warning(
        self, client, sso_manager
    ):
        """Test that updating LDAP provider with {username} in user_filter returns warning."""
        import json
        from datetime import datetime, timezone

        # First create a provider directly in DB
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        sso_manager.db.execute(
            """
            INSERT INTO sso_providers (name, provider_type, config, tenant_id, is_active, updated_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                "test-ldap-update-warning",
                "ldap",
                json.dumps(
                    {
                        "name": "test-ldap-update-warning",
                        "provider_type": "ldap",
                        "client_id": "",
                        "client_secret": "bind_password",
                        "authorization_url": "",
                        "token_url": "",
                        "extra_params": {
                            "server_url": "ldaps://ldap.example.com",
                            "base_dn": "dc=example,dc=com",
                            "bind_dn": "cn=admin,dc=example,dc=com",
                        },
                    }
                ),
                None,
                adapt_boolean_value(True),
                now,
            ),
        )

        # Now update with user_filter containing {username}
        response = client.put(
            "/api/sso/providers/test-ldap-update-warning",
            headers={"Authorization": "Bearer test"},
            json={
                "extra_params": {
                    "server_url": "ldaps://ldap.example.com",
                    "base_dn": "dc=example,dc=com",
                    "bind_dn": "cn=admin,dc=example,dc=com",
                    "user_filter": "(&(objectClass={object_class})({username_attr}={username}))",
                },
            },
        )

        assert (
            response.status_code == 200
        ), f"Expected 200, got {response.status_code}: {response.json}"
        data = response.json
        assert "message" in data
        assert "warnings" in data, f"Expected 'warnings' in response: {data}"
        assert len(data["warnings"]) == 1
        assert "{username}" in data["warnings"][0] or "wildcard" in data["warnings"][0].lower()

    def test_register_ldap_provider_with_unsupported_placeholder_returns_warning(self, client):
        """Test that registering LDAP provider with unsupported placeholder returns warning."""
        response = client.post(
            "/api/sso/providers",
            headers={"Authorization": "Bearer test"},
            json={
                "name": "test-ldap-unsupported-placeholder",
                "provider_type": "ldap",
                "client_id": "",
                "client_secret": "bind_password",
                "extra_params": {
                    "server_url": "ldaps://ldap.example.com",
                    "base_dn": "dc=example,dc=com",
                    "bind_dn": "cn=admin,dc=example,dc=com",
                    "user_filter": "(cn={unknown_placeholder})",
                },
            },
        )

        assert response.status_code == 201
        data = response.json
        assert "warnings" in data
        assert any(
            "unsupported" in w.lower() for w in data["warnings"]
        ), f"Expected unsupported warning: {data['warnings']}"
