#!/usr/bin/env python3
"""Tests for LDAP web-config registration safety (Issue #3536)."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

import pytest

project_root = str(Path(__file__).resolve().parent.parent.parent)
if project_root not in sys.path:
    sys.path.insert(0, project_root)

import app.utils.smtp_crypto as smtp_crypto
from app.modules.sso.manager import RegisterResult, SSOManager
from app.repositories.database import Database
from app.repositories.schema_init import load_schema_from_file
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
