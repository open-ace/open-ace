"""External issuer management API routes.

Issue #3500: Provide external issuer policy management UI/API.

These endpoints allow administrators to manage external identity issuers
and their allowed_models configuration through a web interface.
"""

import json
import logging

from flask import Blueprint, g, jsonify, request

from app.auth.decorators import platform_admin_required
from app.modules.governance.audit_logger import AuditAction, AuditLogger
from app.repositories.external_issuer_repo import (
    ExternalIdentityMappingRepository,
    ExternalIssuerRepository,
)
from app.utils.external_issuer_crypto import encrypt_issuer_secret

logger = logging.getLogger(__name__)

external_issuer_admin_bp = Blueprint("external_issuer_admin", __name__)

# Valid identifier pattern (same as external_identity.py)
IDENTIFIER_PATTERN = r"[A-Za-z0-9][A-Za-z0-9_-]{0,79}"


def _validate_identifier(value: str) -> bool:
    """Validate identifier format."""
    import re

    if not isinstance(value, str):
        return False
    return bool(re.fullmatch(IDENTIFIER_PATTERN, value))


def _validate_models(models: list) -> tuple[bool, str | None]:
    """Validate allowed_models list."""
    if not isinstance(models, list):
        return False, "allowed_models must be a list"
    # An empty list is valid and means "no models allowed" (fail closed).
    for m in models:
        if not isinstance(m, str):
            return False, "each model must be a string"
        if not 1 <= len(m) <= 191:
            return False, "each model name must be 1-191 characters"
    return True, None


def _validate_providers(providers: list) -> tuple[bool, str | None]:
    """Validate allowed_providers list."""
    if not isinstance(providers, list):
        return False, "allowed_providers must be a list"
    if not providers:
        return False, "allowed_providers cannot be empty"
    for p in providers:
        if not isinstance(p, str):
            return False, "each provider must be a string"
        if not _validate_identifier(p):
            return False, f"invalid provider identifier: {p}"
    return True, None


# ═══════════════════════════════════════════════════════════════════════════════
# Issuer CRUD
# ═══════════════════════════════════════════════════════════════════════════════


@external_issuer_admin_bp.route("/admin/external-issuers", methods=["GET"])
@platform_admin_required
def list_issuers():
    """List all external identity issuers.

    Requires admin role. Returns issuer list with summary info.
    """
    repo = ExternalIssuerRepository()
    issuers = repo.list_all()

    return jsonify(
        {
            "success": True,
            "issuers": [
                {
                    "id": i.id,
                    "issuer_id": i.issuer_id,
                    "audience": i.audience,
                    "allowed_providers": (
                        json.loads(i.allowed_providers) if i.allowed_providers else []
                    ),
                    "allowed_models": json.loads(i.allowed_models) if i.allowed_models else [],
                    "max_ttl_seconds": i.max_ttl_seconds,
                    "enabled": i.enabled,
                    "created_at": i.created_at.isoformat() if i.created_at else None,
                    "updated_at": i.updated_at.isoformat() if i.updated_at else None,
                }
                for i in issuers
            ],
        }
    )


@external_issuer_admin_bp.route("/admin/external-issuers/<int:issuer_pk>", methods=["GET"])
@platform_admin_required
def get_issuer(issuer_pk: int):
    """Get a single external identity issuer by primary key."""
    repo = ExternalIssuerRepository()
    issuer = repo.get_by_id(issuer_pk)

    if not issuer:
        return jsonify({"error": "Issuer not found"}), 404

    # Load mappings for this issuer
    mapping_repo = ExternalIdentityMappingRepository()
    mappings = mapping_repo.list_by_issuer(issuer.issuer_id)

    return jsonify(
        {
            "success": True,
            "issuer": {
                "id": issuer.id,
                "issuer_id": issuer.issuer_id,
                "audience": issuer.audience,
                "allowed_providers": (
                    json.loads(issuer.allowed_providers) if issuer.allowed_providers else []
                ),
                "allowed_models": (
                    json.loads(issuer.allowed_models) if issuer.allowed_models else []
                ),
                "max_ttl_seconds": issuer.max_ttl_seconds,
                "enabled": issuer.enabled,
                "created_at": issuer.created_at.isoformat() if issuer.created_at else None,
                "updated_at": issuer.updated_at.isoformat() if issuer.updated_at else None,
                "mappings": [
                    {
                        "id": m.id,
                        "external_org": m.external_org,
                        "external_user": m.external_user,
                        "external_login": m.external_login,
                        "tenant_id": m.tenant_id,
                        "user_id": m.user_id,
                    }
                    for m in mappings
                ],
            },
        }
    )


@external_issuer_admin_bp.route("/admin/external-issuers", methods=["POST"])
@platform_admin_required
def create_issuer():
    """Create a new external identity issuer.

    Request body:
    - issuer_id: Unique identifier (required)
    - audience: Deployment audience (required)
    - secret: HMAC secret key (required, min 32 chars)
    - allowed_providers: List of provider identifiers (optional)
    - allowed_models: List of model names (optional)
    - max_ttl_seconds: Token TTL ceiling (optional, default 900)
    - enabled: Enable status (optional, default true)
    """
    data = request.get_json() or {}

    issuer_id = data.get("issuer_id")
    audience = data.get("audience")
    secret = data.get("secret")
    allowed_providers = data.get("allowed_providers")
    allowed_models = data.get("allowed_models")
    max_ttl_seconds = data.get("max_ttl_seconds", 900)
    enabled = data.get("enabled", True)

    # Validation
    if not issuer_id or not audience or not secret:
        return jsonify({"error": "issuer_id, audience, and secret are required"}), 400

    if not _validate_identifier(issuer_id):
        return jsonify({"error": "Invalid issuer_id format"}), 400

    if not _validate_identifier(audience):
        return jsonify({"error": "Invalid audience format"}), 400

    if not isinstance(secret, str) or len(secret) < 32:
        return jsonify({"error": "Secret must be at least 32 characters"}), 400

    if not isinstance(enabled, bool):
        return jsonify({"error": "enabled must be a boolean"}), 400

    if (
        not isinstance(max_ttl_seconds, int)
        or isinstance(max_ttl_seconds, bool)
        or not 1 <= max_ttl_seconds <= 3600
    ):
        return jsonify({"error": "max_ttl_seconds must be between 1 and 3600"}), 400

    if allowed_providers is not None:
        valid, err = _validate_providers(allowed_providers)
        if not valid:
            return jsonify({"error": err}), 400

    if allowed_models is not None:
        valid, err = _validate_models(allowed_models)
        if not valid:
            return jsonify({"error": err}), 400

    # Issue #3582: strict two-state filter mode validation.
    from app.modules.workspace.filter_mode import normalize_filter_mode

    filter_mode = data.get("filter_mode", "off")
    if normalize_filter_mode(filter_mode) is None:
        return jsonify({"error": 'filter_mode must be "off" or "enforce"'}), 400

    # Check for duplicate
    repo = ExternalIssuerRepository()
    existing = repo.get_by_issuer_id(issuer_id)
    if existing:
        return jsonify({"error": f"Issuer '{issuer_id}' already exists"}), 400

    # Create issuer
    issuer = repo.create(
        issuer_id=issuer_id,
        audience=audience,
        secret_hash=encrypt_issuer_secret(secret),
        allowed_providers=allowed_providers,
        allowed_models=allowed_models,
        max_ttl_seconds=max_ttl_seconds,
        enabled=enabled,
        filter_mode=filter_mode,
    )

    # Audit log
    AuditLogger().log_action(
        action=AuditAction.EXTERNAL_ISSUER_CREATE,
        user_id=g.user_id,
        resource_type="external_issuer",
        resource_id=issuer.id,
        resource_name=issuer_id,
        severity="medium",
        details={
            "issuer_id": issuer_id,
            "audience": audience,
            "max_ttl_seconds": max_ttl_seconds,
            "filter_mode": filter_mode,
        },
    )

    return (
        jsonify(
            {
                "success": True,
                "issuer": {
                    "id": issuer.id,
                    "issuer_id": issuer.issuer_id,
                    "audience": issuer.audience,
                    "allowed_providers": allowed_providers or [],
                    "allowed_models": allowed_models or [],
                    "max_ttl_seconds": issuer.max_ttl_seconds,
                    "enabled": issuer.enabled,
                    "filter_mode": issuer.filter_mode,
                },
            }
        ),
        201,
    )


@external_issuer_admin_bp.route("/admin/external-issuers/<int:issuer_pk>", methods=["PUT"])
@platform_admin_required
def update_issuer(issuer_pk: int):
    """Update an external identity issuer.

    Request body may contain any of:
    - audience: New audience
    - secret: New secret (min 32 chars)
    - allowed_providers: New provider list
    - allowed_models: New model list
    - max_ttl_seconds: New TTL ceiling
    - enabled: New enabled status
    - filter_mode: New content-filter mode ("off" / "enforce")
    """
    repo = ExternalIssuerRepository()
    issuer = repo.get_by_id(issuer_pk)

    if not issuer:
        return jsonify({"error": "Issuer not found"}), 404

    data = request.get_json() or {}

    audience = data.get("audience")
    secret = data.get("secret")
    allowed_providers = data.get("allowed_providers")
    allowed_models = data.get("allowed_models")
    max_ttl_seconds = data.get("max_ttl_seconds")
    enabled = data.get("enabled")
    filter_mode = data.get("filter_mode")

    # Validation
    if audience is not None and not _validate_identifier(audience):
        return jsonify({"error": "Invalid audience format"}), 400

    if secret is not None and (not isinstance(secret, str) or len(secret) < 32):
        return jsonify({"error": "Secret must be at least 32 characters"}), 400

    if enabled is not None and not isinstance(enabled, bool):
        return jsonify({"error": "enabled must be a boolean"}), 400

    if max_ttl_seconds is not None:
        if (
            not isinstance(max_ttl_seconds, int)
            or isinstance(max_ttl_seconds, bool)
            or not 1 <= max_ttl_seconds <= 3600
        ):
            return jsonify({"error": "max_ttl_seconds must be between 1 and 3600"}), 400

    if allowed_providers is not None:
        valid, err = _validate_providers(allowed_providers)
        if not valid:
            return jsonify({"error": err}), 400

    if allowed_models is not None:
        valid, err = _validate_models(allowed_models)
        if not valid:
            return jsonify({"error": err}), 400

    # Issue #3582: strict two-state filter mode validation.
    if filter_mode is not None:
        from app.modules.workspace.filter_mode import normalize_filter_mode

        if normalize_filter_mode(filter_mode) is None:
            return jsonify({"error": 'filter_mode must be "off" or "enforce"'}), 400

    # Issue #3582: audit old -> new per changed field (secrets masked).
    changes = {}
    if audience is not None and audience != issuer.audience:
        changes["audience"] = {"old": issuer.audience, "new": audience}
    if secret is not None:
        changes["secret"] = {"old": "***", "new": "***"}
    if allowed_providers is not None and allowed_providers != (
        json.loads(issuer.allowed_providers) if issuer.allowed_providers else []
    ):
        changes["allowed_providers"] = {
            "old": json.loads(issuer.allowed_providers) if issuer.allowed_providers else [],
            "new": allowed_providers,
        }
    if allowed_models is not None and allowed_models != (
        json.loads(issuer.allowed_models) if issuer.allowed_models else []
    ):
        changes["allowed_models"] = {
            "old": json.loads(issuer.allowed_models) if issuer.allowed_models else [],
            "new": allowed_models,
        }
    if max_ttl_seconds is not None and max_ttl_seconds != issuer.max_ttl_seconds:
        changes["max_ttl_seconds"] = {"old": issuer.max_ttl_seconds, "new": max_ttl_seconds}
    if enabled is not None and enabled != issuer.enabled:
        changes["enabled"] = {"old": issuer.enabled, "new": enabled}
    if filter_mode is not None and filter_mode != getattr(issuer, "filter_mode", "off"):
        changes["filter_mode"] = {
            "old": getattr(issuer, "filter_mode", "off"),
            "new": filter_mode,
        }

    # Update
    updated = repo.update(
        id=issuer_pk,
        audience=audience,
        secret_hash=encrypt_issuer_secret(secret) if secret is not None else None,
        allowed_providers=allowed_providers,
        allowed_models=allowed_models,
        max_ttl_seconds=max_ttl_seconds,
        enabled=enabled,
        filter_mode=filter_mode,
    )
    if updated is None:
        return jsonify({"error": "Issuer not found"}), 404

    # Audit log
    AuditLogger().log_action(
        action=AuditAction.EXTERNAL_ISSUER_UPDATE,
        user_id=g.user_id,
        resource_type="external_issuer",
        resource_id=issuer_pk,
        resource_name=issuer.issuer_id,
        severity="medium",
        details={
            "changes": changes or list(data.keys()),
        },
    )

    return jsonify(
        {
            "success": True,
            "issuer": {
                "id": updated.id,
                "issuer_id": updated.issuer_id,
                "audience": updated.audience,
                "allowed_providers": (
                    json.loads(updated.allowed_providers) if updated.allowed_providers else []
                ),
                "allowed_models": (
                    json.loads(updated.allowed_models) if updated.allowed_models else []
                ),
                "max_ttl_seconds": updated.max_ttl_seconds,
                "enabled": updated.enabled,
                "filter_mode": updated.filter_mode,
            },
            "changes": changes or {},
        }
    )


@external_issuer_admin_bp.route("/admin/external-issuers/<int:issuer_pk>", methods=["DELETE"])
@platform_admin_required
def delete_issuer(issuer_pk: int):
    """Delete an external identity issuer and all its mappings."""
    repo = ExternalIssuerRepository()
    issuer = repo.get_by_id(issuer_pk)

    if not issuer:
        return jsonify({"error": "Issuer not found"}), 404

    issuer_id = issuer.issuer_id

    # Delete mappings first
    mapping_repo = ExternalIdentityMappingRepository()
    mapping_repo.delete_by_issuer(issuer_id)

    # Delete issuer
    repo.delete(issuer_pk)

    # Audit log
    AuditLogger().log_action(
        action=AuditAction.EXTERNAL_ISSUER_DELETE,
        user_id=g.user_id,
        resource_type="external_issuer",
        resource_id=issuer_pk,
        resource_name=issuer_id,
        severity="high",
        details={
            "issuer_id": issuer_id,
        },
    )

    return jsonify({"success": True})


# ═══════════════════════════════════════════════════════════════════════════════
# Allowed Models Management
# ═══════════════════════════════════════════════════════════════════════════════


@external_issuer_admin_bp.route("/admin/external-issuers/<int:issuer_pk>/models", methods=["PUT"])
@platform_admin_required
def update_allowed_models(issuer_pk: int):
    """Update allowed_models for an issuer.

    This is the primary endpoint for managing model access.
    Changes take effect immediately on the next token exchange.

    Request body:
    - allowed_models: List of model names (required)
    """
    repo = ExternalIssuerRepository()
    issuer = repo.get_by_id(issuer_pk)

    if not issuer:
        return jsonify({"error": "Issuer not found"}), 404

    data = request.get_json() or {}
    allowed_models = data.get("allowed_models")

    if allowed_models is None:
        return jsonify({"error": "allowed_models is required"}), 400

    valid, err = _validate_models(allowed_models)
    if not valid:
        return jsonify({"error": err}), 400

    updated = repo.update_allowed_models(issuer_pk, allowed_models)
    if updated is None:
        return jsonify({"error": "Issuer not found"}), 404

    # Audit log
    AuditLogger().log_action(
        action=AuditAction.EXTERNAL_ISSUER_MODELS_UPDATE,
        user_id=g.user_id,
        resource_type="external_issuer",
        resource_id=issuer_pk,
        resource_name=issuer.issuer_id,
        severity="medium",
        details={
            "allowed_models": allowed_models,
        },
    )

    return jsonify(
        {
            "success": True,
            "issuer": {
                "id": updated.id,
                "issuer_id": updated.issuer_id,
                "allowed_models": allowed_models,
            },
        }
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Identity Mappings CRUD
# ═══════════════════════════════════════════════════════════════════════════════


@external_issuer_admin_bp.route("/admin/external-identity-mappings", methods=["GET"])
@platform_admin_required
def list_mappings():
    """List all identity mappings."""
    issuer_id = request.args.get("issuer_id")

    repo = ExternalIdentityMappingRepository()

    if issuer_id:
        mappings = repo.list_by_issuer(issuer_id)
    else:
        mappings = repo.list_all()

    return jsonify(
        {
            "success": True,
            "mappings": [
                {
                    "id": m.id,
                    "issuer_id": m.issuer_id,
                    "external_org": m.external_org,
                    "external_user": m.external_user,
                    "external_login": m.external_login,
                    "tenant_id": m.tenant_id,
                    "user_id": m.user_id,
                }
                for m in mappings
            ],
        }
    )


@external_issuer_admin_bp.route("/admin/external-identity-mappings", methods=["POST"])
@platform_admin_required
def create_mapping():
    """Create a new identity mapping.

    Request body:
    - issuer_id: Issuer identifier (required)
    - external_org: External organization (required)
    - external_user: External user (required)
    - external_login: External login (required)
    - tenant_id: Local tenant ID (required)
    - user_id: Local user ID (required)
    """
    data = request.get_json() or {}

    # Validation
    string_fields = ["issuer_id", "external_org", "external_user", "external_login"]
    int_fields = ["tenant_id", "user_id"]
    required = string_fields + int_fields
    missing = [f for f in required if data.get(f) is None or data.get(f) == ""]
    if missing:
        return jsonify({"error": f"Missing required fields: {', '.join(missing)}"}), 400
    if not all(isinstance(data[f], str) for f in string_fields):
        return (
            jsonify(
                {"error": "issuer_id/external_org/external_user/external_login must be strings"}
            ),
            400,
        )
    # Mirror file-policy validation (external_identity.py): no control chars,
    # bounded length, and positive local identity IDs.
    if any(
        not 1 <= len(data[f]) <= 191 or any(ord(c) < 32 for c in data[f]) for f in string_fields
    ):
        return jsonify({"error": "Invalid external identity: length 1-191, no control chars"}), 400
    if not all(isinstance(data[f], int) and not isinstance(data[f], bool) for f in int_fields):
        return jsonify({"error": "tenant_id/user_id must be integers"}), 400
    if any(data[f] <= 0 for f in int_fields):
        return jsonify({"error": "tenant_id/user_id must be positive"}), 400

    issuer_id = str(data["issuer_id"])
    external_org = str(data["external_org"])
    external_user = str(data["external_user"])
    external_login = str(data["external_login"])
    tenant_id = int(data["tenant_id"])
    user_id = int(data["user_id"])

    # Check issuer exists
    issuer_repo = ExternalIssuerRepository()
    if not issuer_repo.get_by_issuer_id(issuer_id):
        return jsonify({"error": f"Issuer '{issuer_id}' not found"}), 400

    # Check for duplicate mapping
    mapping_repo = ExternalIdentityMappingRepository()
    existing = mapping_repo.get_by_identity(issuer_id, external_org, external_user, external_login)
    if existing:
        return jsonify({"error": "Mapping already exists for this external identity"}), 400

    # Create mapping
    mapping = mapping_repo.create(
        issuer_id=issuer_id,
        external_org=external_org,
        external_user=external_user,
        external_login=external_login,
        tenant_id=tenant_id,
        user_id=user_id,
    )

    # Audit log
    AuditLogger().log_action(
        action=AuditAction.EXTERNAL_IDENTITY_MAPPING_CREATE,
        user_id=g.user_id,
        resource_type="external_identity_mapping",
        resource_id=mapping.id,
        resource_name=f"{issuer_id}:{external_user}",
        severity="medium",
        details={
            "issuer_id": issuer_id,
            "external_user": external_user,
            "tenant_id": tenant_id,
            "user_id": user_id,
        },
    )

    return (
        jsonify(
            {
                "success": True,
                "mapping": {
                    "id": mapping.id,
                    "issuer_id": mapping.issuer_id,
                    "external_org": mapping.external_org,
                    "external_user": mapping.external_user,
                    "external_login": mapping.external_login,
                    "tenant_id": mapping.tenant_id,
                    "user_id": mapping.user_id,
                },
            }
        ),
        201,
    )


@external_issuer_admin_bp.route(
    "/admin/external-identity-mappings/<int:mapping_id>", methods=["DELETE"]
)
@platform_admin_required
def delete_mapping(mapping_id: int):
    """Delete an identity mapping."""
    repo = ExternalIdentityMappingRepository()

    # Get mapping first for audit
    mapping = repo.get_by_id(mapping_id)

    if not mapping:
        return jsonify({"error": "Mapping not found"}), 404

    repo.delete(mapping_id)

    # Audit log
    AuditLogger().log_action(
        action=AuditAction.EXTERNAL_IDENTITY_MAPPING_DELETE,
        user_id=g.user_id,
        resource_type="external_identity_mapping",
        resource_id=mapping_id,
        resource_name=f"{mapping.issuer_id}:{mapping.external_user}",
        severity="medium",
        details={
            "issuer_id": mapping.issuer_id,
            "external_user": mapping.external_user,
        },
    )

    return jsonify({"success": True})
