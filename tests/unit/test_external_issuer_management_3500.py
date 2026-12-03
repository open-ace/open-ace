"""Tests for external issuer policy management (Issue #3500).

Covers the security-sensitive pieces introduced by the admin UI/API:
encrypted at-rest secrets, repository CRUD on the isolated SQLite DB,
platform-admin-only authorization, and database-first policy loading.
"""

import json
import os
from unittest.mock import patch

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.issue(3500)]

SECRET = "s" * 48


@pytest.fixture
def crypto(monkeypatch):
    from app.utils import encryption_key_registry as registry_module
    from app.utils.external_issuer_crypto import decrypt_issuer_secret, encrypt_issuer_secret

    monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", "t" * 64)
    registry_module.reset_registry()
    yield encrypt_issuer_secret, decrypt_issuer_secret
    registry_module.reset_registry()


class TestSecretEncryption:
    def test_round_trip(self, crypto):
        encrypt, decrypt = crypto
        stored = encrypt(SECRET)
        assert stored.startswith("enc:v1:")
        assert SECRET not in stored
        assert decrypt(stored) == SECRET

    def test_legacy_plaintext_still_readable(self, crypto):
        _, decrypt = crypto
        assert decrypt(SECRET) == SECRET

    def test_corrupted_ciphertext_fails_closed(self, crypto):
        _, decrypt = crypto
        assert decrypt("enc:v1:not-a-valid-fernet-token") == ""

    def test_create_encrypts_secret(self, crypto, app):
        encrypt, decrypt = crypto
        from app.repositories.external_issuer_repo import ExternalIssuerRepository

        with app.app_context():
            issuer = ExternalIssuerRepository().create(
                issuer_id="issuer-a",
                audience="openace",
                secret_hash=encrypt(SECRET),
            )
            assert issuer.secret_hash.startswith("enc:v1:")
            assert SECRET not in issuer.secret_hash
            assert decrypt(issuer.secret_hash) == SECRET


class TestRepository:
    def test_crud_and_rowcount(self, app):
        from app.repositories.external_issuer_repo import ExternalIssuerRepository

        with app.app_context():
            repo = ExternalIssuerRepository()
            created = repo.create("issuer-b", "openace", "k" * 40, allowed_models=["gpt-4"])
            assert created.id > 0
            assert repo.get_by_issuer_id("issuer-b").id == created.id
            assert repo.get_by_id(created.id).issuer_id == "issuer-b"

            updated = repo.update_allowed_models(created.id, ["gpt-4", "claude-3"])
            assert json.loads(updated.allowed_models) == ["gpt-4", "claude-3"]

            enabled = repo.list_all(enabled_only=True)
            assert any(i.id == created.id for i in enabled)

            assert repo.delete(created.id) is True
            assert repo.delete(created.id) is False
            assert repo.get_by_id(created.id) is None

    def test_mapping_crud_and_positive_ids(self, app):
        from app.repositories.external_issuer_repo import (
            ExternalIdentityMappingRepository,
            ExternalIssuerRepository,
        )

        with app.app_context():
            issuer = ExternalIssuerRepository().create("issuer-c", "openace", "k" * 40)
            repo = ExternalIdentityMappingRepository()
            mapping = repo.create(
                issuer_id=issuer.issuer_id,
                external_org="org-1",
                external_user="user-1",
                external_login="alice",
                tenant_id=3,
                user_id=9,
            )
            assert repo.get_by_id(mapping.id).user_id == 9
            assert len(repo.list_by_issuer("issuer-c")) == 1
            assert repo.get_by_identity("issuer-c", "org-1", "user-1", "alice").id == mapping.id
            assert repo.delete_by_issuer("issuer-c") == 1


@pytest.fixture
def admin_client_with_user(admin_client):
    """admin_client whose g.user is an object, as in production auth."""
    user = {"id": 1, "username": "admin", "role": "platform_admin", "tenant_id": None}
    with patch("app.auth.decorators._load_user_from_token", return_value=user):
        yield admin_client


class TestAdminAPI:
    def test_create_requires_platform_admin(self, client):
        response = client.post(
            "/api/admin/external-issuers",
            json={
                "issuer_id": "issuer-d",
                "audience": "openace",
                "secret": SECRET,
            },
        )
        assert response.status_code in (401, 403)

    def test_create_encrypts_and_never_returns_secret(self, admin_client_with_user):
        response = admin_client_with_user.post(
            "/api/admin/external-issuers",
            json={
                "issuer_id": "issuer-e",
                "audience": "openace",
                "secret": SECRET,
                "allowed_models": ["gpt-4"],
            },
        )
        assert response.status_code == 201, response.get_data(as_text=True)
        body = response.get_json()
        assert body["success"] is True
        assert SECRET not in json.dumps(body)

        from app.repositories.external_issuer_repo import ExternalIssuerRepository

        with admin_client_with_user.application.app_context():
            stored = ExternalIssuerRepository().get_by_issuer_id("issuer-e")
            assert stored.secret_hash.startswith("enc:v1:")
            assert SECRET not in stored.secret_hash

    def test_mapping_rejects_nonpositive_ids(self, admin_client_with_user):
        response = admin_client_with_user.post(
            "/api/admin/external-identity-mappings",
            json={
                "issuer_id": "issuer-f",
                "external_org": "org",
                "external_user": "user",
                "external_login": "login",
                "tenant_id": 0,
                "user_id": 0,
            },
        )
        assert response.status_code == 400

    def test_models_can_be_cleared(self, admin_client_with_user):
        created = admin_client_with_user.post(
            "/api/admin/external-issuers",
            json={
                "issuer_id": "issuer-g",
                "audience": "openace",
                "secret": SECRET,
                "allowed_models": ["gpt-4"],
            },
        )
        assert created.status_code == 201
        pk = created.get_json()["issuer"]["id"]
        response = admin_client_with_user.put(
            f"/api/admin/external-issuers/{pk}/models", json={"allowed_models": []}
        )
        assert response.status_code == 200, response.get_data(as_text=True)
        assert response.get_json()["issuer"]["allowed_models"] == []


class TestPolicyLoading:
    def test_db_first_then_file_fallback(self, app, tmp_path):
        from app.modules.workspace import external_identity as identity
        from app.repositories.external_issuer_repo import ExternalIssuerRepository

        secret_file = tmp_path / "secret"
        secret_file.write_text(SECRET)
        secret_file.chmod(0o600)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(
            json.dumps(
                {
                    "issuers": [
                        {
                            "id": "file-issuer",
                            "secret_file": str(secret_file),
                            "audience": "openace",
                        }
                    ],
                    "mappings": [],
                }
            )
        )
        policy_file.chmod(0o600)

        with (
            app.app_context(),
            patch.object(identity, "private_file", return_value=policy_file.read_bytes()),
        ):
            # No DB rows: falls back to file policy.
            issuers, _, _, _ = identity.load_policy_with_fallback(str(policy_file))
            assert "file-issuer" in issuers

            # DB row takes priority once present.
            ExternalIssuerRepository().create("db-issuer", "openace", "k" * 40)
            issuers, _, _, _ = identity.load_policy_with_fallback(str(policy_file))
            assert "db-issuer" in issuers
            assert "file-issuer" not in issuers


class TestFailClosedPolicySource:
    def test_all_db_issuers_invalid_does_not_fall_back_to_file(self, app, tmp_path):
        """When DB rows exist but all are unusable, never resurrect the file policy."""
        from app.modules.workspace import external_identity as identity
        from app.repositories.external_issuer_repo import ExternalIssuerRepository

        secret_file = tmp_path / "secret"
        secret_file.write_text(SECRET)
        secret_file.chmod(0o600)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(
            json.dumps(
                {
                    "issuers": [
                        {
                            "id": "file-issuer",
                            "secret_file": str(secret_file),
                            "audience": "openace",
                        }
                    ],
                    "mappings": [],
                }
            )
        )
        policy_file.chmod(0o600)

        with (
            app.app_context(),
            patch.object(identity, "private_file", return_value=policy_file.read_bytes()),
        ):
            # A DB row exists but its secret is corrupt ciphertext: the issuer
            # is skipped and the loader must return an empty policy, NOT the file.
            ExternalIssuerRepository().create(
                "db-issuer", "openace", "enc:v1:not-a-valid-fernet-token"
            )
            issuers, mappings, audiences, exchanges = identity.load_policy_with_fallback(
                str(policy_file)
            )
            assert issuers == {}
            assert mappings == {}
            assert audiences == {}
            assert exchanges == {}


class TestAuditAndAuthorization:
    def test_non_admin_gets_403(self, client):
        """An authenticated but non-platform admin cannot manage issuers."""
        user = {"id": 2, "username": "guest", "role": "user", "tenant_id": 1}
        with patch("app.auth.decorators._load_user_from_token", return_value=user):
            client.set_cookie("session_token", "guest-token")
            response = client.get("/api/admin/external-issuers")
        assert response.status_code == 403

    def test_create_writes_audit_log(self, admin_client_with_user):
        """Issuer creation emits an EXTERNAL_ISSUER_CREATE audit record."""
        with patch("app.routes.external_issuer_admin.AuditLogger.log_action") as log_action:
            response = admin_client_with_user.post(
                "/api/admin/external-issuers",
                json={
                    "issuer_id": "issuer-audit",
                    "audience": "openace",
                    "secret": SECRET,
                },
            )
        assert response.status_code == 201, response.get_data(as_text=True)
        assert log_action.called
        from app.modules.governance.audit_logger import AuditAction

        assert log_action.call_args.kwargs["action"] == AuditAction.EXTERNAL_ISSUER_CREATE
        assert log_action.call_args.kwargs["user_id"] == 1


class TestDisabledIssuersFailClosed:
    def test_all_disabled_issuers_do_not_fall_back_to_file(self, app, tmp_path):
        """Disabling every DB issuer revokes trust; file policy must not revive it."""
        from app.modules.workspace import external_identity as identity
        from app.repositories.external_issuer_repo import ExternalIssuerRepository

        secret_file = tmp_path / "secret"
        secret_file.write_text(SECRET)
        secret_file.chmod(0o600)
        policy_file = tmp_path / "policy.json"
        policy_file.write_text(
            json.dumps(
                {
                    "issuers": [
                        {
                            "id": "file-issuer",
                            "secret_file": str(secret_file),
                            "audience": "openace",
                        }
                    ],
                    "mappings": [],
                }
            )
        )
        policy_file.chmod(0o600)

        with (
            app.app_context(),
            patch.object(identity, "private_file", return_value=policy_file.read_bytes()),
        ):
            repo = ExternalIssuerRepository()
            issuer = repo.create("db-issuer", "openace", SECRET)
            repo.update(issuer.id, enabled=False)

            issuers, mappings, audiences, exchanges = identity.load_policy_with_fallback(
                str(policy_file)
            )
            assert issuers == {}
            assert mappings == {}
            assert audiences == {}
            assert exchanges == {}


class TestKeyRotationCompatibility:
    def test_multi_key_config_decrypts_old_ciphertext(self, app, monkeypatch):
        """Issuer secrets encrypted before a key rotation remain decryptable."""
        import json as json_module

        from app.utils import encryption_key_registry as registry_module
        from app.utils.external_issuer_crypto import decrypt_issuer_secret, encrypt_issuer_secret

        key_a = "a" * 64
        key_b = "b" * 64
        # Single-key era encryption.
        monkeypatch.setenv("OPENACE_ENCRYPTION_KEY", key_a)
        monkeypatch.delenv("OPENACE_ENCRYPTION_KEYS", raising=False)
        registry_module.reset_registry()
        stored = encrypt_issuer_secret(SECRET)

        # Rotate to a multi-key configuration: old key deprecated, new primary.
        monkeypatch.setenv(
            "OPENACE_ENCRYPTION_KEYS",
            json_module.dumps(
                {
                    "keys": [
                        {"id": 1, "value": key_a, "status": "deprecated"},
                        {"id": 2, "value": key_b, "status": "active"},
                    ],
                    "primary_key_id": 2,
                }
            ),
        )
        registry_module.reset_registry()
        assert decrypt_issuer_secret(stored) == SECRET
        registry_module.reset_registry()
