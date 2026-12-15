"""Repository for external issuer policy management.

Issue #3500: Provide external issuer policy management UI/API.
"""

import json
from datetime import datetime, timezone
from typing import cast

from app.models.external_issuer import ExternalIdentityMapping, ExternalIssuer
from app.repositories.database import Database, adapt_boolean_value, get_param_placeholder


class ExternalIssuerRepository:
    """Repository for external issuer CRUD operations."""

    def __init__(self, db: Database | None = None):
        self.db = db or Database()

    def list_all(self, enabled_only: bool = False) -> list[ExternalIssuer]:
        """List all issuers."""
        if enabled_only:
            rows = self.db.fetch_all(
                f"SELECT * FROM external_issuers WHERE enabled = {get_param_placeholder()} ORDER BY issuer_id",
                (adapt_boolean_value(True),),
            )
        else:
            rows = self.db.fetch_all("SELECT * FROM external_issuers ORDER BY issuer_id")
        return [ExternalIssuer.from_dict(row) for row in rows]

    def get_by_id(self, issuer_pk: int) -> ExternalIssuer | None:
        """Get issuer by primary key."""
        row = self.db.fetch_one(
            f"SELECT * FROM external_issuers WHERE id = {get_param_placeholder()}",
            (issuer_pk,),
        )
        return ExternalIssuer.from_dict(row) if row else None

    def get_by_issuer_id(self, issuer_id: str) -> ExternalIssuer | None:
        """Get issuer by issuer_id field."""
        row = self.db.fetch_one(
            f"SELECT * FROM external_issuers WHERE issuer_id = {get_param_placeholder()}",
            (issuer_id,),
        )
        return ExternalIssuer.from_dict(row) if row else None

    def create(
        self,
        issuer_id: str,
        audience: str,
        secret_hash: str,
        allowed_providers: list[str] | None = None,
        allowed_models: list[str] | None = None,
        max_ttl_seconds: int = 900,
        filter_mode: str = "off",
        enabled: bool = True,
    ) -> ExternalIssuer:
        """Create a new issuer."""
        placeholder = get_param_placeholder()
        now = datetime.now(timezone.utc)

        sql = f"""
            INSERT INTO external_issuers
                (issuer_id, audience, secret_hash, allowed_providers, allowed_models, max_ttl_seconds, enabled, created_at, updated_at, filter_mode)
            VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})
        """
        params = (
            issuer_id,
            audience,
            secret_hash,
            json.dumps(allowed_providers) if allowed_providers else None,
            json.dumps(allowed_models) if allowed_models else None,
            max_ttl_seconds,
            adapt_boolean_value(enabled),
            now,
            now,
            filter_mode,
        )

        self.db.execute(sql, params)
        created = self.get_by_issuer_id(issuer_id)
        if created is None:
            raise RuntimeError(f"Failed to create external issuer '{issuer_id}'")
        return created

    def update(
        self,
        id: int,
        audience: str | None = None,
        secret_hash: str | None = None,
        allowed_providers: list[str] | None = None,
        allowed_models: list[str] | None = None,
        max_ttl_seconds: int | None = None,
        enabled: bool | None = None,
        filter_mode: str | None = None,
    ) -> ExternalIssuer | None:
        """Update an existing issuer."""
        placeholder = get_param_placeholder()

        updates: list[str] = []
        params: list[object] = []

        if audience is not None:
            updates.append(f"audience = {placeholder}")
            params.append(audience)
        if secret_hash is not None:
            updates.append(f"secret_hash = {placeholder}")
            params.append(secret_hash)
        if allowed_providers is not None:
            updates.append(f"allowed_providers = {placeholder}")
            params.append(json.dumps(allowed_providers))
        if allowed_models is not None:
            updates.append(f"allowed_models = {placeholder}")
            params.append(json.dumps(allowed_models))
        if max_ttl_seconds is not None:
            updates.append(f"max_ttl_seconds = {placeholder}")
            params.append(max_ttl_seconds)
        if enabled is not None:
            updates.append(f"enabled = {placeholder}")
            params.append(adapt_boolean_value(enabled))
        if filter_mode is not None:
            updates.append(f"filter_mode = {placeholder}")
            params.append(filter_mode)

        if not updates:
            return self.get_by_id(id)

        updates.append(f"updated_at = {placeholder}")
        params.append(datetime.now(timezone.utc))
        params.append(id)

        sql = f"UPDATE external_issuers SET {', '.join(updates)} WHERE id = {placeholder}"
        self.db.execute(sql, tuple(params))

        return self.get_by_id(id)

    def delete(self, id: int) -> bool:
        """Delete an issuer."""
        cursor = self.db.execute(
            f"DELETE FROM external_issuers WHERE id = {get_param_placeholder()}",
            (id,),
        )
        return bool(cursor.rowcount > 0)

    def update_allowed_models(self, id: int, allowed_models: list[str]) -> ExternalIssuer | None:
        """Update allowed_models for an issuer."""
        return self.update(id, allowed_models=allowed_models)


class ExternalIdentityMappingRepository:
    """Repository for external identity mapping CRUD operations."""

    def __init__(self, db: Database | None = None):
        self.db = db or Database()

    def list_by_issuer(self, issuer_id: str) -> list[ExternalIdentityMapping]:
        """List all mappings for an issuer."""
        rows = self.db.fetch_all(
            f"SELECT * FROM external_identity_mappings WHERE issuer_id = {get_param_placeholder()} "
            "ORDER BY external_org, external_user",
            (issuer_id,),
        )
        return [ExternalIdentityMapping.from_dict(row) for row in rows]

    def get_by_id(self, mapping_id: int) -> ExternalIdentityMapping | None:
        """Get a mapping by primary key."""
        row = self.db.fetch_one(
            f"SELECT * FROM external_identity_mappings WHERE id = {get_param_placeholder()}",
            (mapping_id,),
        )
        return ExternalIdentityMapping.from_dict(row) if row else None

    def list_all(self) -> list[ExternalIdentityMapping]:
        """List all mappings."""
        rows = self.db.fetch_all(
            "SELECT * FROM external_identity_mappings ORDER BY issuer_id, external_org, external_user"
        )
        return [ExternalIdentityMapping.from_dict(row) for row in rows]

    def get_by_identity(
        self,
        issuer_id: str,
        external_org: str,
        external_user: str,
        external_login: str,
    ) -> ExternalIdentityMapping | None:
        """Get mapping by external identity."""
        placeholder = get_param_placeholder()
        row = self.db.fetch_one(
            f"""
            SELECT * FROM external_identity_mappings
            WHERE issuer_id = {placeholder}
              AND external_org = {placeholder}
              AND external_user = {placeholder}
              AND external_login = {placeholder}
            """,
            (issuer_id, external_org, external_user, external_login),
        )
        return ExternalIdentityMapping.from_dict(row) if row else None

    def create(
        self,
        issuer_id: str,
        external_org: str,
        external_user: str,
        external_login: str,
        tenant_id: int,
        user_id: int,
    ) -> ExternalIdentityMapping:
        """Create a new mapping."""
        placeholder = get_param_placeholder()
        now = datetime.now(timezone.utc)

        sql = f"""
            INSERT INTO external_identity_mappings
                (issuer_id, external_org, external_user, external_login, tenant_id, user_id, created_at, updated_at)
            VALUES ({placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder}, {placeholder})
        """
        params = (
            issuer_id,
            external_org,
            external_user,
            external_login,
            tenant_id,
            user_id,
            now,
            now,
        )

        self.db.execute(sql, params)
        created = self.get_by_identity(issuer_id, external_org, external_user, external_login)
        if created is None:
            raise RuntimeError(
                f"Failed to create external identity mapping for '{issuer_id}/{external_user}'"
            )
        return created

    def update(
        self,
        id: int,
        tenant_id: int | None = None,
        user_id: int | None = None,
    ) -> ExternalIdentityMapping | None:
        """Update an existing mapping."""
        placeholder = get_param_placeholder()

        updates: list[str] = []
        params: list[object] = []

        if tenant_id is not None:
            updates.append(f"tenant_id = {placeholder}")
            params.append(tenant_id)
        if user_id is not None:
            updates.append(f"user_id = {placeholder}")
            params.append(user_id)

        if not updates:
            return None

        updates.append(f"updated_at = {placeholder}")
        params.append(datetime.now(timezone.utc))
        params.append(id)

        sql = f"UPDATE external_identity_mappings SET {', '.join(updates)} WHERE id = {placeholder}"
        self.db.execute(sql, tuple(params))

        row = self.db.fetch_one(
            f"SELECT * FROM external_identity_mappings WHERE id = {placeholder}", (id,)
        )
        return ExternalIdentityMapping.from_dict(row) if row else None

    def delete(self, id: int) -> bool:
        """Delete a mapping."""
        cursor = self.db.execute(
            f"DELETE FROM external_identity_mappings WHERE id = {get_param_placeholder()}",
            (id,),
        )
        return bool(cursor.rowcount > 0)

    def delete_by_issuer(self, issuer_id: str) -> int:
        """Delete all mappings for an issuer."""
        cursor = self.db.execute(
            f"DELETE FROM external_identity_mappings WHERE issuer_id = {get_param_placeholder()}",
            (issuer_id,),
        )
        return cast("int", cursor.rowcount)
