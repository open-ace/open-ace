"""
Open ACE - User Models

Data models for user management.
"""

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum

from app.utils.datetime_utils import ensure_utc_suffix, parse_utc


class UserRole(Enum):
    """User role enumeration."""

    ADMIN = "admin"
    PLATFORM_ADMIN = "platform_admin"
    TENANT_ADMIN = "tenant_admin"
    MANAGER = "manager"
    USER = "user"
    READONLY = "readonly"


# Admin roles that have system-wide access (includes legacy 'admin' for compatibility)
ADMIN_ROLES = frozenset({"admin", "platform_admin", "tenant_admin"})

# Roles that may operate across tenants. tenant_admin is deliberately excluded:
# it may administer its own tenant but must not target another tenant.
PLATFORM_ADMIN_ROLES = frozenset({"admin", "platform_admin"})

# Roles that can be persisted to the database (excludes legacy 'admin')
# These are the only roles accepted in create/update/restore operations
PERSISTABLE_ROLES = frozenset({"platform_admin", "tenant_admin", "manager", "user", "readonly"})


@dataclass
class Permission:
    """Permission data model."""

    resource: str
    action: str  # read, write, delete, admin


@dataclass
class User:
    """User data model."""

    id: int | None = None
    username: str = ""
    email: str = ""
    password_hash: str = ""
    role: str = "user"
    is_active: bool = True
    created_at: datetime | None = None
    last_login: datetime | None = None
    permissions: list[Permission] = field(default_factory=list)

    # Multi-tenant support
    tenant_id: int | None = None

    # Quota fields
    daily_token_quota: int | None = None
    monthly_token_quota: int | None = None
    daily_request_quota: int | None = None
    monthly_request_quota: int | None = None

    # Password change requirement
    must_change_password: bool = False

    # Avatar
    avatar_url: str | None = None

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "username": self.username,
            "email": self.email,
            "role": self.role,
            "is_active": self.is_active,
            "created_at": ensure_utc_suffix(self.created_at),
            "last_login": ensure_utc_suffix(self.last_login),
            "tenant_id": self.tenant_id,
            "daily_token_quota": self.daily_token_quota,
            "monthly_token_quota": self.monthly_token_quota,
            "daily_request_quota": self.daily_request_quota,
            "monthly_request_quota": self.monthly_request_quota,
            "must_change_password": self.must_change_password,
            "avatar_url": self.avatar_url,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "User":
        """Create from dictionary."""
        return cls(
            id=data.get("id"),
            username=data.get("username", ""),
            email=data.get("email", ""),
            password_hash=data.get("password_hash", ""),
            role=data.get("role", "user"),
            is_active=data.get("is_active", True),
            created_at=parse_utc(data.get("created_at")),
            last_login=parse_utc(data.get("last_login")),
            tenant_id=data.get("tenant_id"),
            daily_token_quota=data.get("daily_token_quota"),
            monthly_token_quota=data.get("monthly_token_quota"),
            daily_request_quota=data.get("daily_request_quota"),
            monthly_request_quota=data.get("monthly_request_quota"),
            must_change_password=data.get("must_change_password", False),
            avatar_url=data.get("avatar_url"),
        )

    def has_permission(self, resource: str, action: str) -> bool:
        """Check if user has a specific permission."""
        if self.is_admin():
            return True
        return any(
            p.resource == resource and p.action in [action, "admin"] for p in self.permissions
        )

    def is_admin(self) -> bool:
        """Check if user is an admin."""
        return self.role in ("admin", "platform_admin", "tenant_admin")

    def is_platform_admin(self, strict: bool | None = None) -> bool:
        """Check if user is a platform admin.

        Platform admins can access all tenants.

        Args:
            strict: If True, only accept 'platform_admin' role.
                    If False, accept 'platform_admin' or 'admin' (legacy).
                    If None (default), use cached feature flag value.

        Returns:
            bool: True if user is a platform admin per the strict mode setting.

        Issue #2286: Accept legacy 'admin' role alongside 'platform_admin'
        for backward compatibility.
        Issue #2332: Add strict parameter for strict mode support.
        """
        if strict is None:
            # Use cached feature flag value
            from app.auth.permissions import get_cached_strict_mode

            strict = get_cached_strict_mode()

        if strict:
            return self.role == "platform_admin"
        return self.role in ("platform_admin", "admin")

    def is_tenant_admin(self) -> bool:
        """Check if user is a tenant admin.

        Tenant admins must have a tenant_id.

        Returns:
            bool: True if user is a tenant admin with tenant_id
        """
        return self.role == "tenant_admin" and self.tenant_id is not None

    @staticmethod
    def is_admin_role(role: str | None) -> bool:
        """Check if a role string represents an admin role.

        This is a utility function for checking admin status from
        dictionary-based user data (e.g., from g.user or session).

        Args:
            role: The role string to check

        Returns:
            bool: True if the role is an admin role
        """
        return role in ADMIN_ROLES

    @staticmethod
    def is_platform_admin_role(role: str | None) -> bool:
        """Check whether a role may operate across tenant boundaries.

        Unlike :meth:`is_admin_role`, tenant admins are not included. This is
        used for fields that can redirect writes into another tenant (for
        example LDAP ``default_tenant_id`` / ``org_sync_tenant_id``).
        """
        return role in PLATFORM_ADMIN_ROLES

    def can_access_tenant(self, target_tenant_id: int | None) -> bool:
        """Check if user can access the specified tenant.

        Permission rules:
        - platform_admin: can access any tenant
        - tenant_admin: can only access own tenant
        - others: no access

        Args:
            target_tenant_id: The tenant ID to check access for

        Returns:
            bool: True if user can access the tenant
        """
        # Platform admins can access any tenant
        if self.is_platform_admin():
            return True

        # Tenant admins can only access their own tenant
        if self.is_tenant_admin():
            return self.tenant_id == target_tenant_id

        # Other roles cannot access tenants
        return False

    def validate_role_tenant_consistency(self) -> list[str]:
        """Validate role and tenant_id consistency.

        Returns:
            list[str]: List of error messages, empty if valid
        """
        errors = []

        # Tenant admins must have tenant_id
        if self.role == "tenant_admin" and self.tenant_id is None:
            errors.append("租户管理员必须有 tenant_id")

        # Empty string tenant_id should be normalized to None
        if self.tenant_id == "":
            errors.append("tenant_id 不应为空字符串，请使用 NULL")

        return errors


@dataclass
class UserQuota:
    """User quota usage data."""

    user_id: int
    date: str
    tokens_used: int = 0
    requests_made: int = 0
    daily_token_quota: int | None = None
    monthly_token_quota: int | None = None
    daily_request_quota: int | None = None
    monthly_request_quota: int | None = None

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "user_id": self.user_id,
            "date": self.date,
            "tokens_used": self.tokens_used,
            "requests_made": self.requests_made,
            "daily_token_quota": self.daily_token_quota,
            "monthly_token_quota": self.monthly_token_quota,
            "daily_request_quota": self.daily_request_quota,
            "monthly_request_quota": self.monthly_request_quota,
        }

    def is_over_daily_token_quota(self) -> bool:
        """Check if user is over daily token quota."""
        if self.daily_token_quota is None:
            return False
        return self.tokens_used > self.daily_token_quota

    def is_over_daily_request_quota(self) -> bool:
        """Check if user is over daily request quota."""
        if self.daily_request_quota is None:
            return False
        return self.requests_made > self.daily_request_quota
