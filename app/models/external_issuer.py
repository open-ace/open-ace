"""External issuer model for database-backed policy management.

Issue #3500: Provide external issuer policy management UI/API.
"""

from datetime import datetime
from typing import Any


class ExternalIssuer:
    """Represents an external identity issuer configuration."""

    def __init__(
        self,
        id: int,
        issuer_id: str,
        audience: str,
        secret_hash: str,
        allowed_providers: str | None,
        allowed_models: str | None,
        max_ttl_seconds: int,
        enabled: bool,
        created_at: datetime,
        updated_at: datetime,
        filter_mode: str = "off",
    ):
        self.id = id
        self.issuer_id = issuer_id
        self.audience = audience
        self.secret_hash = secret_hash
        self.allowed_providers = allowed_providers
        self.allowed_models = allowed_models
        self.max_ttl_seconds = max_ttl_seconds
        self.enabled = enabled
        # Issue #3582: per-issuer content-filter mode ("off" / "enforce").
        self.filter_mode = filter_mode
        self.created_at = created_at
        self.updated_at = updated_at

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "ExternalIssuer":
        return ExternalIssuer(
            id=data["id"],
            issuer_id=data["issuer_id"],
            audience=data["audience"],
            secret_hash=data["secret_hash"],
            allowed_providers=data.get("allowed_providers"),
            allowed_models=data.get("allowed_models"),
            max_ttl_seconds=data.get("max_ttl_seconds", 900),
            enabled=bool(data.get("enabled", True)),
            filter_mode=data.get("filter_mode", "off"),
            created_at=data["created_at"],
            updated_at=data["updated_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "issuer_id": self.issuer_id,
            "audience": self.audience,
            "secret_hash": self.secret_hash,
            "allowed_providers": self.allowed_providers,
            "allowed_models": self.allowed_models,
            "max_ttl_seconds": self.max_ttl_seconds,
            "filter_mode": self.filter_mode,
            "enabled": self.enabled,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class ExternalIdentityMapping:
    """Represents an external identity to local user mapping."""

    def __init__(
        self,
        id: int,
        issuer_id: str,
        external_org: str,
        external_user: str,
        external_login: str,
        tenant_id: int,
        user_id: int,
        created_at: datetime,
        updated_at: datetime,
    ):
        self.id = id
        self.issuer_id = issuer_id
        self.external_org = external_org
        self.external_user = external_user
        self.external_login = external_login
        self.tenant_id = tenant_id
        self.user_id = user_id
        self.created_at = created_at
        self.updated_at = updated_at

    @staticmethod
    def from_dict(data: dict[str, Any]) -> "ExternalIdentityMapping":
        return ExternalIdentityMapping(
            id=data["id"],
            issuer_id=data["issuer_id"],
            external_org=data["external_org"],
            external_user=data["external_user"],
            external_login=data["external_login"],
            tenant_id=data["tenant_id"],
            user_id=data["user_id"],
            created_at=data["created_at"],
            updated_at=data["updated_at"],
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "issuer_id": self.issuer_id,
            "external_org": self.external_org,
            "external_user": self.external_user,
            "external_login": self.external_login,
            "tenant_id": self.tenant_id,
            "user_id": self.user_id,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
