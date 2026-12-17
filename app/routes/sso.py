"""
Open ACE - SSO Routes

API endpoints for Single Sign-On authentication.
"""

import hashlib
import hmac
import json
import logging
import os
import threading
from datetime import datetime, timedelta, timezone
from typing import Any, cast
from urllib.parse import urlparse, urlunparse

import requests
from flask import Blueprint, Response, g, jsonify, make_response, redirect, request, url_for

from app.auth.decorators import (
    admin_required,
    auth_required,
    optional_session_auth,
    public_endpoint,
)
from app.models.user import User
from app.modules.governance.audit_logger import AuditAction, AuditLogger
from app.modules.sso.manager import RegisterResult, SSOManager
from app.modules.sso.provider import get_provider_config, list_providers
from app.modules.sso.saml import NSMAP, SAML_ASSERTION_NS, SAML_PROTOCOL_NS, SAML_SUCCESS_STATUS
from app.repositories.database import adapt_boolean_value
from app.repositories.user_repo import UserRepository
from app.services.auth_service import _get_session_timeout_hours
from app.utils.config import get_config_value
from app.utils.helpers import is_truthy_flag
from app.utils.outbound_url_guard import OutboundUrlBlockedError, safe_request

logger = logging.getLogger(__name__)


def _parse_timestamp(ts: str) -> datetime | None:
    """Parse RFC 1123, ISO 8601, or SQLite datetime string.

    Issue #3175: Accept multiple formats for optimistic lock comparison.
    GET endpoint now returns ISO 8601, but PUT must accept:
    - ISO 8601 (current GET endpoint format)
    - RFC 1123 (legacy Flask jsonify format)
    - SQLite datetime string (from SQLite databases)

    Args:
        ts: Timestamp string in various formats.

    Returns:
        datetime object with timezone info, or None if parsing fails.
    """
    from email.utils import parsedate_to_datetime

    # Try ISO 8601 first (current format from GET endpoint)
    try:
        # Handle both 'Z' suffix and explicit timezone offsets
        normalized = ts.replace("Z", "+00:00") if ts.endswith("Z") else ts
        return datetime.fromisoformat(normalized)
    except ValueError:
        pass

    # Try RFC 1123 (legacy format from Flask jsonify)
    try:
        return parsedate_to_datetime(ts)
    except (ValueError, TypeError):
        pass

    # Try SQLite datetime string format (e.g., "2026-08-28 06:55:31.973892")
    try:
        # Replace space with T to make it ISO 8601 compatible
        sqlite_normalized = ts.replace(" ", "T")
        return datetime.fromisoformat(sqlite_normalized)
    except ValueError:
        return None


# Issue #1826 F6: Transition warning for SSO_NULL_TENANT_POLICY=warn
# Check at module load time and emit deprecation notice if warn policy is configured
_null_tenant_policy = os.environ.get("SSO_NULL_TENANT_POLICY", "reject")
if _null_tenant_policy == "warn":
    logger.warning(
        "DEPRECATION NOTICE: SSO_NULL_TENANT_POLICY=warn currently rejects user creation. "
        "This behavior will continue in future versions. "
        "Please migrate to 'reject' or configure provider default_tenant_id."
    )

# Create blueprint
sso_bp = Blueprint("sso", __name__, url_prefix="/api/sso")

# Services
_sso_manager = None
_audit_logger = None

# Test connection concurrency limit
_test_connection_lock = threading.Lock()
_test_connection_counter = 0
MAX_CONCURRENT_TESTS = 3


def get_sso_manager():
    global _sso_manager
    if _sso_manager is None:
        _sso_manager = SSOManager()
    return _sso_manager


def get_audit_logger():
    global _audit_logger
    if _audit_logger is None:
        _audit_logger = AuditLogger()
    return _audit_logger


def _build_acs_url(provider_name: str) -> str:
    """Build the SAML ACS URL, preferring a configured canonical base URL.

    Issue #1832 F7: the three SAML ACS call sites (SP metadata, the SAML
    branch of ``start_login``, and the ``saml_acs`` callback) previously each
    called ``url_for("sso.saml_acs", ..., _external=True)``, which derives the
    host from the incoming request's ``Host`` / ``X-Forwarded-*`` headers. A
    spoofed Host header can then influence the ACS URL embedded in SP metadata
    / the AuthnRequest and the one compared against the SAML Response's
    Destination/Recipient — the three values MUST stay identical, so all three
    sites route through this single helper.

    When ``sso.canonical_base_url`` is configured (e.g.
    ``https://openace.example.com``) the ACS URL uses that fixed scheme+host,
    independent of request headers. When unset or invalid, behavior is
    unchanged (falls back to ``url_for``). This is a hardening measure, not a
    directly-exploitable fix; configure it only behind a trusted reverse proxy
    / fixed public domain.

    Scope (important for operators):
      * This affects ONLY the three SAML ACS URLs. The OAuth callback
        (``sso.callback``) is intentionally NOT converged here — its
        redirect_uri is still derived from the request host, because OAuth
        providers register redirect URIs out of band and a mismatch would
        break OAuth login. ``start_login`` calls this helper only on its
        ``is_saml`` branch.
      * A single global ``canonical_base_url`` is shared by every SAML
        provider. Deployments running multiple SAML IdPs behind different
        public domains are not fully served by this one setting; a
        per-provider override is left as a future extension.
    """
    default = url_for("sso.saml_acs", provider_name=provider_name, _external=True)
    canonical_base = get_config_value("sso", "canonical_base_url", None)
    if not canonical_base:
        return cast("str", default)

    canonical_base = str(canonical_base).strip().rstrip("/")
    parsed = urlparse(canonical_base)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        logger.error(
            "sso.canonical_base_url %r is not a valid http(s) URL; "
            "falling back to request-derived ACS URL",
            canonical_base,
        )
        return cast("str", default)

    # Keep the route-defined path/query, swap only scheme + host so the ACS
    # path can never drift from the blueprint registration.
    default_parsed = urlparse(default)
    return urlunparse(
        (parsed.scheme, parsed.netloc, default_parsed.path, "", default_parsed.query, "")
    )


# Issue #1826 F8: RelayState signing configuration
# Use HMAC-SHA256 from standard library (no new dependencies)


def _get_relaystate_signing_key() -> bytes:
    """Get signing key for RelayState.

    Issue #1826 F8: Use Fernet key or independent SSO_RELAYSTATE_SIGNING_KEY.
    """
    # Try dedicated key first
    key = os.environ.get("SSO_RELAYSTATE_SIGNING_KEY")
    if key:
        return key.encode("utf-8")

    # Fall back to encryption key (same as used by SMTPPasswordManager)
    from app.utils.security_env import get_encryption_key_material

    try:
        # Use same key derivation as SMTPPasswordManager
        key_material = get_encryption_key_material(purpose="RelayState signing")
        return hashlib.sha256(key_material.encode()).digest()
    except Exception:
        # Last resort: generate a stable key from app secret
        app_secret = os.environ.get("SECRET_KEY", "open-ace-default-secret")
        return hashlib.sha256(app_secret.encode()).digest()


def _encode_state(original_state: str, redirect_uri: str) -> str:
    """Encode redirect_uri into state parameter with HMAC signature.

    Issue #1826 F8: Add HMAC-SHA256 signature for integrity protection.

    Args:
        original_state: Original state for CSRF verification.
        redirect_uri: Frontend redirect URI.

    Returns:
        str: Base64 encoded state containing both values and signature.
    """
    import base64

    # New format with signature (v=2)
    state_data = {
        "v": 2,  # Version identifier
        "s": original_state,  # Original state for CSRF verification
        "r": redirect_uri,  # Frontend redirect URI
        "t": int(datetime.now(timezone.utc).timestamp()),  # Timestamp for replay protection
    }

    # Serialize and sign
    payload = json.dumps(state_data, sort_keys=True).encode()
    signing_key = _get_relaystate_signing_key()
    signature = hmac.new(signing_key, payload, hashlib.sha256).hexdigest()

    state_data["sig"] = signature

    return base64.urlsafe_b64encode(json.dumps(state_data).encode()).decode()


def _decode_state(encoded_state: str) -> tuple[str, str | None]:
    """Decode state parameter to get original state and redirect_uri.

    Issue #1826 F8: Verify HMAC signature, reject tampered states.

    Args:
        encoded_state: Base64 encoded state parameter.

    Returns:
        tuple: (original_state, redirect_uri or None)

    Note: Transition period ends 2027-01-31 (6 months from 2026-07-31).
    After that date, legacy format will be rejected with 400 error.
    """
    import base64

    try:
        state_data = json.loads(base64.urlsafe_b64decode(encoded_state).decode())

        # Check version
        if state_data.get("v") == 2:
            # New format with signature verification
            signature = state_data.get("sig", "")

            # Reconstruct payload for verification (without signature)
            verify_data = {k: v for k, v in state_data.items() if k != "sig"}
            payload = json.dumps(verify_data, sort_keys=True).encode()

            signing_key = _get_relaystate_signing_key()
            expected_signature = hmac.new(signing_key, payload, hashlib.sha256).hexdigest()

            if not hmac.compare_digest(signature, expected_signature):
                logger.warning("RelayState signature verification failed")
                # Issue #1826 F8: Reject tampered state instead of degrading
                return (encoded_state, None)

            # Signature valid, extract data
            return (state_data.get("s", encoded_state), state_data.get("r"))

        else:
            # Old format (no signature) - log warning during transition period
            # Issue #1826 F8: Transition period ends 2027-01-31
            # After that, this branch should be removed and legacy format rejected
            logger.warning(
                "RelayState using legacy format without signature. "
                "This format will be rejected after 2027-01-31. "
                "Count: relaystate_legacy_format_total"
            )
            return (state_data.get("s", encoded_state), state_data.get("r"))

    except (json.JSONDecodeError, Exception) as e:
        # Issue #1826 F8: Don't silently fall back to treating input as valid state
        logger.warning(f"Failed to decode RelayState: {e}")
        # Return (encoded_state, None) to allow legacy format during transition
        # After transition period, this should return error
        return (encoded_state, None)


def _get_allowed_redirect_domains() -> list[str]:
    """Get allowed redirect domains from environment variable.

    Returns:
        list: List of allowed domains.
    """
    domains = os.environ.get("SSO_ALLOWED_REDIRECT_DOMAINS", "")
    if domains:
        return [d.strip() for d in domains.split(",") if d.strip()]
    return []


def _validate_redirect_uri(redirect_uri: str) -> bool:
    """Validate redirect_uri against domain whitelist.

    Security: Prevent open redirect attacks.

    Args:
        redirect_uri: The frontend redirect URI to validate.

    Returns:
        bool: True if valid, False otherwise.
    """
    from urllib.parse import urlparse

    if not redirect_uri:
        return False

    try:
        parsed = urlparse(redirect_uri)
        if not parsed.scheme or not parsed.netloc:
            return False

        # 只允许 https（生产环境）或 http（开发环境 localhost）
        if parsed.scheme not in ("http", "https"):
            return False

        allowed_domains = _get_allowed_redirect_domains()

        # 如果没有配置白名单，只允许 localhost（开发环境）
        if not allowed_domains:
            hostname = parsed.netloc.split(":")[0]
            return hostname in ("localhost", "127.0.0.1", "[::1]")

        # 检查域名是否在白名单中
        for domain in allowed_domains:
            if parsed.netloc == domain or parsed.netloc.endswith(f".{domain}"):
                return True

        return False
    except Exception:
        return False


user_repo = UserRepository()


def validate_tenant_access(
    tenant_id: int | None = None, provider_name: str | None = None
) -> tuple[bool, int | None, str | None]:
    """
    Validate tenant access for the current user.

    Args:
        tenant_id: Target tenant ID (optional).
        provider_name: Provider name to check ownership (optional).

    Returns:
        tuple: (is_allowed, effective_tenant_id, error_message)
    """
    # Get current user info
    user_id = g.user_id
    if not user_id:
        return False, None, "Authentication required"

    user = user_repo.get_user_by_id(user_id)
    if not user:
        return False, None, "User not found"

    user_tenant_id = user.get("tenant_id")
    user_role = user.get("role")

    # Admin has cross-tenant access
    is_admin = User.is_admin_role(user_role)

    # If provider_name is given, check provider's tenant
    if provider_name:
        provider_row = get_sso_manager().db.fetch_one(
            "SELECT tenant_id FROM sso_providers WHERE name = ?",
            (provider_name,),
        )
        if not provider_row:
            return False, None, "Provider not found"

        provider_tenant_id = provider_row.get("tenant_id")

        # If admin, allow access
        if is_admin:
            return True, provider_tenant_id, None

        # Non-admin: must match user's tenant
        if provider_tenant_id != user_tenant_id:
            return False, None, "无权管理该租户的 Provider"

        return True, provider_tenant_id, None

    # If tenant_id is given
    if tenant_id is not None:
        # If admin, allow access
        if is_admin:
            return True, tenant_id, None

        # Non-admin: must match user's tenant
        if tenant_id != user_tenant_id:
            return False, None, "无权管理该租户的 Provider"

        return True, tenant_id, None

    # No tenant_id given, use user's tenant
    effective_tenant = user_tenant_id
    return True, effective_tenant, None


def sanitize_config_for_audit(config: dict[str, Any]) -> dict[str, Any]:
    """
    Sanitize provider configuration for audit logging.

    Issue #3573: Also mask sensitive fields at the top level, not just in extra_params.

    Args:
        config: Provider configuration dict.

    Returns:
        dict: Sanitized configuration with sensitive fields masked.
    """
    if not config:
        return {}

    sanitized = config.copy()

    # Mask client_secret (already handled, kept for clarity)
    if "client_secret" in sanitized:
        sanitized["client_secret"] = SANITIZED_PLACEHOLDER

    # Issue #3573: Mask sensitive fields at top level
    # Order: check whitelist first, then check sensitive keywords
    for key in list(sanitized.keys()):
        # Skip if already handled or in whitelist
        if key in NON_SENSITIVE_TOP_LEVEL_FIELDS:
            continue
        if key == "extra_params":
            continue

        value = sanitized[key]
        # Skip if value is None or empty string (no sensitive data to leak)
        if value is None or value == "":
            continue

        # Check if field is a certificate field
        if key in CERT_FIELDS:
            sanitized[key] = SANITIZED_PLACEHOLDER
            continue

        # Check if field name contains sensitive keywords
        if any(kw in key.lower() for kw in SENSITIVE_KEYWORDS):
            sanitized[key] = SANITIZED_PLACEHOLDER

    # Check extra_params for sensitive fields
    # Issue #3551: Also mask SAML certificate fields which are stored in extra_params
    extra_params = sanitized.get("extra_params", {})
    if isinstance(extra_params, dict):
        for key in list(extra_params.keys()):
            if any(kw in key.lower() for kw in SENSITIVE_KEYWORDS):
                extra_params[key] = SANITIZED_PLACEHOLDER
        # Issue #3551: Mask SAML certificate fields
        # These fields are not covered by sensitive_keywords but contain sensitive certificates
        for cert_field in CERT_FIELDS:
            if cert_field in extra_params:
                extra_params[cert_field] = SANITIZED_PLACEHOLDER
        sanitized["extra_params"] = extra_params

    return sanitized


# Issue #3573: Sensitive field constants for audit sanitization
# These constants are shared by sanitize_config_for_audit and _filter_sanitized_values
# to ensure consistent handling of sensitive fields.

# Sensitive keywords for partial matching in field names.
# Adding new keywords requires ensuring they won't accidentally match non-sensitive fields
# (e.g., "key" would match "api_key_id" incorrectly).
SENSITIVE_KEYWORDS = [
    "api_key",
    "private_key",
    "token",
    "secret",
    "password",
    "credential",
]

# Certificate fields for exact matching.
# SAML-related certificate fields; adding new fields requires exact field name match.
CERT_FIELDS = ["idp_certificate", "idp_x509_cert", "x509cert"]

# Non-sensitive top-level fields whitelist for false-positive prevention.
# Adding new fields requires: (1) no sensitive keywords in name (2) non-sensitive config
# (3) needed for audit log troubleshooting.
NON_SENSITIVE_TOP_LEVEL_FIELDS = [
    "client_id",
    "redirect_uri",
    "scope",
    "authorization_url",
    "token_url",
    "userinfo_url",
    "issuer_url",
    "name",
    "provider_type",
    "display_name",
    "is_enabled",
    "tenant_id",
    "extra_params",
]

# Issue #3551: Placeholder value used by sanitize_config_for_audit
SANITIZED_PLACEHOLDER = "***"


def _filter_sanitized_values(
    existing_config: dict[str, Any],
    submitted_data: dict[str, Any],
) -> tuple[dict[str, Any], list[str]]:
    """Filter out sanitized placeholder values from submitted data.

    Issue #3551: When a provider is edited, the GET detail endpoint returns
    sanitized values (e.g., "***" for sensitive fields). If the frontend
    submits these placeholder values unchanged, we should skip updating those
    fields to preserve the original values.

    Issue #3573: Also filter top-level sensitive fields.

    Args:
        existing_config: The existing provider configuration from database.
        submitted_data: The submitted update data from frontend.

    Returns:
        tuple: (filtered_data, skipped_fields) where filtered_data has placeholder
               values removed, and skipped_fields lists which fields were filtered.
    """
    filtered = submitted_data.copy()
    skipped_fields: list[str] = []

    # Issue #3573: Filter top-level sensitive fields
    keys_to_remove = []
    for key in list(filtered.keys()):
        if key == "extra_params":
            continue  # Handled separately below
        if key in NON_SENSITIVE_TOP_LEVEL_FIELDS:
            continue  # Non-sensitive field, keep as-is
        if filtered[key] != SANITIZED_PLACEHOLDER:
            continue  # Not a placeholder, keep as-is

        # Check if this field is sensitive
        is_sensitive = any(kw in key.lower() for kw in SENSITIVE_KEYWORDS)
        is_cert = key in CERT_FIELDS
        if is_sensitive or is_cert:
            keys_to_remove.append(key)
            if key in existing_config:
                skipped_fields.append(key)

    for key in keys_to_remove:
        del filtered[key]

    # Filter extra_params
    if "extra_params" in filtered and isinstance(filtered["extra_params"], dict):
        extra_params = filtered["extra_params"]
        existing_extra = existing_config.get("extra_params", {})
        if isinstance(existing_extra, dict):
            keys_to_remove = []
            for key in list(extra_params.keys()):
                if extra_params[key] == SANITIZED_PLACEHOLDER:
                    # Check if this field should be filtered
                    is_sensitive = any(kw in key.lower() for kw in SENSITIVE_KEYWORDS)
                    is_cert = key in CERT_FIELDS
                    if is_sensitive or is_cert:
                        # Skip this field - keep existing value
                        keys_to_remove.append(key)
                        if key in existing_extra:
                            skipped_fields.append(f"extra_params.{key}")
            for key in keys_to_remove:
                del extra_params[key]

    return filtered, skipped_fields


def _validate_ldap_target_tenants(
    extra_params: dict[str, Any] | None,
    effective_tenant_id: int | None,
    provider_tenant_id: int | None = None,
) -> tuple[bool, str | None]:
    """Validate LDAP fields that can redirect writes into another tenant.

    Only platform administrators (``admin`` / ``platform_admin``) may target
    an arbitrary existing tenant. Tenant admins are limited to their own
    tenant (or the provider's owning tenant during an update).
    """
    params = extra_params or {}
    values: list[tuple[str, int]] = []
    for key in ("default_tenant_id", "org_sync_tenant_id"):
        raw = params.get(key)
        if raw is None or raw == "":
            continue
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return False, f"{key} must be a positive integer"
        if value <= 0:
            return False, f"{key} must be a positive integer"
        values.append((key, value))

    if not values:
        return True, None

    user = user_repo.get_user_by_id(g.user_id)
    role = user.get("role") if user else None
    allowed_tenant = provider_tenant_id if provider_tenant_id is not None else effective_tenant_id

    for key, value in values:
        if User.is_platform_admin_role(role):
            row = get_sso_manager().db.fetch_one(
                "SELECT id FROM tenants WHERE id = ?",
                (value,),
            )
            if not row:
                return False, f"Tenant {value} does not exist"
            continue
        if allowed_tenant is None or value != int(allowed_tenant):
            return False, f"无权为 {key} 配置其他租户"
    return True, None


def _is_truthy_flag(value: Any) -> bool:
    """Interpret JSON booleans and legacy string booleans consistently.

    Issue #3571: This is now a wrapper around the public is_truthy_flag function
    in app.utils.helpers for backwards compatibility.
    """
    return is_truthy_flag(value)


def _secret_text(value: Any) -> str:
    """Read a plain-text secret from a string or SecretHolder-like object."""
    if hasattr(value, "get"):
        try:
            value = value.get()
        except Exception:
            return ""
    return value if isinstance(value, str) else ""


def _validate_ldap_bind_pair(
    extra_params: dict[str, Any] | None,
    client_secret: Any,
) -> tuple[bool, str | None]:
    """Validate that bind_dn and bind password are configured together.

    Issue #3543: bind_dn and bind password must be either both set or both empty.
    Configuring only one without the other is a configuration error.

    Args:
        extra_params: The extra_params dict from provider configuration.
        client_secret: The client_secret (bind password) value.

    Returns:
        tuple: (is_valid, error_message). error_message is None if valid.
    """
    params = extra_params or {}
    has_bind_dn = bool(params.get("bind_dn"))
    has_password = bool(_secret_text(client_secret))

    if has_bind_dn and not has_password:
        return False, "bind_dn and bind password must be configured together, or both left empty"
    if has_password and not has_bind_dn:
        return False, "bind_dn and bind password must be configured together, or both left empty"
    return True, None


def _ldap_needs_bind_secret(
    extra_params: dict[str, Any] | None,
    client_secret: Any,
) -> bool:
    """Determine if LDAP provider needs a bind secret.

    Issue #3543: Uses the unified inference logic to determine if a bind secret
    is needed based on the effective search_bind_mode or group_mapping_enabled values.

    This ensures consistency between validation layer and runtime layer.

    Args:
        extra_params: The extra_params dict from provider configuration.
        client_secret: The client_secret (bind password) value.

    Returns:
        bool: True if bind secret is needed, False otherwise.
    """
    from app.modules.sso.ldap import LDAPProvider

    params = extra_params or {}
    has_bind_dn = bool(params.get("bind_dn"))
    has_password = bool(_secret_text(client_secret))

    # Use the unified inference functions
    search_bind = LDAPProvider.infer_search_bind_mode(params, has_bind_dn, has_password)
    group_mapping = LDAPProvider.infer_group_mapping_enabled(params, has_bind_dn, has_password)

    return search_bind or group_mapping


def _validate_ldap_group_mappings(
    extra_params: dict[str, Any] | None,
) -> tuple[bool, str | None]:
    """Reject group mappings that the LDAP provider cannot apply."""
    params = extra_params or {}
    if "group_mappings" not in params:
        return True, None
    mappings = params.get("group_mappings")
    if not isinstance(mappings, list):
        return False, "group_mappings must be a JSON array"
    for item in mappings:
        if not isinstance(item, dict):
            return False, "group_mappings entries must be objects"
        if not item.get("group_dn") or not item.get("target_value"):
            return False, "group_mappings entries require group_dn and target_value"
        target_type = item.get("target_type")
        if not isinstance(target_type, str) or target_type not in {"role", "team"}:
            return False, "group_mappings target_type must be 'role' or 'team'"
    return True, None


def _validate_effective_tenant_for_ldap(tenant_id: int | None) -> tuple[bool, str | None]:
    """Tenant admins may only manage LDAP providers in their own tenant."""
    user = user_repo.get_user_by_id(g.user_id)
    if not user:
        return False, "User not found"
    if User.is_platform_admin_role(user.get("role")):
        return True, None
    if tenant_id is None or tenant_id != user.get("tenant_id"):
        return False, "无权管理该租户的 LDAP Provider"
    return True, None


def _get_client_ip() -> str | None:
    """Get client IP address from request."""
    forwarded_for = request.headers.get("X-Forwarded-For")
    if forwarded_for:
        return str(forwarded_for.split(",")[0].strip())
    return str(request.remote_addr) if request.remote_addr else None


# ============================================================================
# Provider Management APIs
# ============================================================================


def _resolve_tenant_filter_for_list(
    tenant_id: int | None,
    tenant_slug: str | None,
    is_authenticated: bool,
) -> tuple[int | None, tuple[Response, int] | None]:
    """Resolve tenant filter for list_sso_providers with authorization checks.

    Issue #3591: Centralized tenant filter resolution with proper authorization.

    Args:
        tenant_id: The tenant_id query parameter (if provided).
        tenant_slug: The tenant_slug query parameter (if provided).
        is_authenticated: Whether the request is authenticated.

    Returns:
        tuple: (effective_tenant_id, error_response) where:
            - effective_tenant_id: The tenant ID to filter by, or None for platform-level.
            - error_response: (Response, status_code) tuple if authorization fails, else None.

    Special return values:
        - (-1, None): Tenant slug not found/inactive, return empty list.
        - (None, None): Return all providers (admin) or platform-level only (non-admin).
    """
    # Resolve tenant_slug to tenant_id if provided
    tenant_id_from_slug: int | None = None
    if tenant_slug:
        try:
            from app.services.tenant_service import TenantService

            tenant_service = TenantService()
            tenant = tenant_service.get_tenant_by_slug(tenant_slug)
            if tenant and tenant.is_active():
                tenant_id_from_slug = tenant.id
            else:
                # Tenant not found or inactive
                return -1, None
        except Exception as e:
            logger.warning(f"Failed to lookup tenant by slug {tenant_slug}: {e}")
            return -1, None

    # For unauthenticated requests, no authorization checks needed
    if not is_authenticated:
        # tenant_slug takes priority, ignore tenant_id for public view
        if tenant_slug:
            return tenant_id_from_slug, None
        # No tenant filter for unauthenticated - will be handled by caller
        return None, None

    # Authenticated requests: perform authorization checks
    user_role = getattr(g, "user_role", None)
    user_tenant_id = getattr(g, "tenant_id", None)

    # Check if user is platform admin
    is_platform_admin = User.is_platform_admin_role(user_role)

    # Parameter consistency check for authenticated requests
    if tenant_id is not None and tenant_slug is not None:
        # Both parameters provided - check consistency
        if tenant_id != tenant_id_from_slug:
            return None, (
                jsonify({"error": "tenant_id and tenant_slug refer to different tenants"}),
                400,
            )

    # Determine target tenant
    target_tenant_id = tenant_id_from_slug if tenant_slug else tenant_id

    # Platform admins can access any tenant
    if is_platform_admin:
        return target_tenant_id, None

    # Non-platform-admin: check authorization
    if target_tenant_id is not None:
        # User trying to access a specific tenant
        if user_tenant_id is None:
            # User without tenant cannot access any specific tenant
            return None, (jsonify({"error": "无权管理该租户的 Provider"}), 403)
        if target_tenant_id != user_tenant_id:
            # Cross-tenant access denied
            return None, (jsonify({"error": "无权管理该租户的 Provider"}), 403)
        return target_tenant_id, None

    # No specific tenant requested - return user's tenant or platform-level
    if user_tenant_id is not None:
        return user_tenant_id, None
    # User without tenant - return platform-level only
    return None, None


@sso_bp.route("/providers", methods=["GET"])
@public_endpoint
@optional_session_auth
def list_sso_providers():
    """List available SSO providers.

    Issue #3547: Security hardening for multi-tenant deployments.
    Issue #3591: Fix regression - tenant-level providers not visible in admin UI.

    Query Parameters:
        tenant_slug: Tenant identifier for filtering (string, optional).
        tenant_id: Tenant ID for filtering (int, optional).

    Behavior:
        - Unauthenticated requests:
          - Only return active providers (is_active=True)
          - Remove tenant_id from response to prevent tenant enumeration
          - Return empty predefined array (login page doesn't need it)
          - tenant_slug: filter by slug, return only that tenant's providers
          - No tenant parameter: return only platform-level providers (tenant_id IS NULL)
          - Never return error status codes (prevents tenant enumeration)
        - Authenticated requests:
          - tenant_id / tenant_slug: filter by tenant (with authorization check)
          - Return tenant_id in response
          - Return predefined array for admin UI
          - Return both active and inactive providers (for management)
          - Parameter inconsistency returns 400
          - Cross-tenant access returns 403
    """
    tenant_slug = request.args.get("tenant_slug")
    tenant_id = request.args.get("tenant_id", type=int)

    # Check authentication status
    is_authenticated = hasattr(g, "user_id") and g.user_id is not None

    # Resolve tenant filter with authorization
    effective_tenant_id, error_response = _resolve_tenant_filter_for_list(
        tenant_id=tenant_id,
        tenant_slug=tenant_slug,
        is_authenticated=is_authenticated,
    )

    # Handle authorization errors (only for authenticated requests)
    if error_response is not None:
        return error_response

    # Query providers with appropriate filters
    sso_manager = get_sso_manager()

    if effective_tenant_id == -1:
        # Tenant slug not found or inactive - return empty list
        providers = []
    elif effective_tenant_id is not None:
        # Specific tenant filter
        if is_authenticated:
            # Authenticated: return all providers (active + inactive) for management
            providers = sso_manager.list_providers(tenant_id=effective_tenant_id)
        else:
            # Unauthenticated: only active providers
            providers = sso_manager.list_providers(tenant_id=effective_tenant_id, is_active=True)
    elif is_authenticated:
        # Authenticated without specific tenant filter
        user_tenant_id = getattr(g, "tenant_id", None)
        user_role = getattr(g, "user_role", None)
        is_platform_admin = User.is_platform_admin_role(user_role)

        if is_platform_admin:
            # Platform admin can see all providers
            providers = sso_manager.list_providers()
        elif user_tenant_id is not None:
            # Regular user: only their tenant's providers
            providers = sso_manager.list_providers(tenant_id=user_tenant_id)
        else:
            # User without tenant: only platform-level providers
            all_providers = sso_manager.list_providers()
            providers = [p for p in all_providers if p.get("tenant_id") is None]
    else:
        # Unauthenticated without tenant_slug: return only platform-level and active
        all_providers = sso_manager.list_providers(is_active=True)
        providers = [p for p in all_providers if p.get("tenant_id") is None]

    # Transform provider fields to match frontend SSOProvider type:
    # - provider_type -> type
    # - is_active -> is_enabled
    # Issue #3547: Remove tenant_id for unauthenticated requests
    registered = [
        {
            "name": p.get("name"),
            "type": p.get("provider_type"),
            "is_enabled": p.get("is_active", True),
            # Only include tenant_id for authenticated requests
            **({"tenant_id": p.get("tenant_id")} if is_authenticated else {}),
        }
        for p in providers
    ]

    # Handle predefined providers
    # Issue #3547: Return empty array for unauthenticated requests (login page doesn't need it)
    if is_authenticated:
        # Also include predefined providers with full config (type, display_name, icon)
        predefined_names = list_providers()
        predefined = []
        for name in predefined_names:
            config = get_provider_config(name)
            if config:
                # Determine default icon based on provider type if not configured
                provider_type = config.get("provider_type", "oidc")
                default_icon = "bi-shield-lock" if provider_type == "oidc" else "bi-key"
                predefined.append(
                    {
                        "name": name,
                        "type": provider_type,
                        "display_name": config.get("name", name),
                        "icon": config.get("icon") or default_icon,
                    }
                )
    else:
        # Unauthenticated: return empty array to reduce information exposure
        predefined = []

    return jsonify(
        {
            "registered": registered,
            "predefined": predefined,
        }
    )


@sso_bp.route("/providers/<provider_name>", methods=["GET"])
@admin_required
def get_provider_detail(provider_name: str):
    """Get detailed information about a specific SSO provider."""
    # Validate tenant access
    allowed, _, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    # Get provider from database (including disabled ones)
    row = get_sso_manager().db.fetch_one(
        "SELECT * FROM sso_providers WHERE name = ?",
        (provider_name,),
    )

    if not row:
        return jsonify({"error": "Provider not found"}), 404

    try:
        config_data = get_sso_manager().deserialize_provider_config(row["config"])

        # Check if it's a predefined provider
        predefined_config = get_provider_config(provider_name)
        is_predefined = predefined_config is not None

        # Build response (exclude client_secret)
        # Issue #3551: Add has_client_secret to indicate if a password exists
        # This allows frontend to determine if an empty password field is acceptable
        has_client_secret = bool(config_data.get("client_secret"))
        response = {
            "name": row["name"],
            "type": row["provider_type"],
            "is_enabled": bool(row.get("is_active", True)),
            "is_predefined": is_predefined,
            "tenant_id": row.get("tenant_id"),
            "client_id": config_data.get("client_id", ""),
            "has_client_secret": has_client_secret,
            "redirect_uri": config_data.get("redirect_uri"),
            "scope": config_data.get("scope", []),
            "authorization_url": config_data.get("authorization_url", ""),
            "token_url": config_data.get("token_url", ""),
            "userinfo_url": config_data.get("userinfo_url"),
            "issuer_url": config_data.get("issuer_url"),
            "extra_params": sanitize_config_for_audit(config_data).get("extra_params", {}),
            "created_at": (
                row.get("created_at").isoformat()
                if isinstance(row.get("created_at"), datetime)
                else (
                    # SQLite may return datetime as string - convert to ISO 8601
                    row.get("created_at").replace(" ", "T")
                    if isinstance(row.get("created_at"), str) and row.get("created_at")
                    else row.get("created_at")
                )
            ),
            "updated_at": (
                row.get("updated_at").isoformat()
                if isinstance(row.get("updated_at"), datetime)
                else (
                    # SQLite may return datetime as string - convert to ISO 8601
                    row.get("updated_at").replace(" ", "T")
                    if isinstance(row.get("updated_at"), str) and row.get("updated_at")
                    else row.get("updated_at")
                )
            ),
        }

        return jsonify(response)

    except Exception as e:
        logger.error(f"Failed to get provider detail: {e}")
        return jsonify({"error": "Failed to get provider details"}), 500


@sso_bp.route("/providers", methods=["POST"])
@admin_required
def register_provider():
    """Register a new SSO provider (admin only)."""
    data = request.get_json()

    # Issue #3556: Collect non-blocking warnings to return in response
    warnings: list[str] = []

    if not data:
        return jsonify({"error": "Request body required"}), 400

    provider_name = data.get("name") or data.get("provider_name")
    if not provider_name:
        return jsonify({"error": "Provider name is required"}), 400

    client_id = data.get("client_id")
    provider_type = data.get("provider_type", "oauth2")
    client_secret = data.get("client_secret", "")
    redirect_uri = data.get("redirect_uri")

    # Resolve predefined configuration first so validation cannot be bypassed by
    # declaring a different provider_type in the request.
    predefined_config = None
    if data.get("predefined"):
        predefined_config = get_provider_config(provider_name)
        if not predefined_config:
            return jsonify({"error": f"Unknown predefined provider: {provider_name}"}), 400

    resolved_type = (
        predefined_config["provider_type"] if predefined_config is not None else provider_type
    )
    is_ldap = resolved_type == "ldap"

    if resolved_type == "saml":
        if not client_id:
            return jsonify({"error": "client_id is required as the SAML SP entity ID"}), 400
    elif is_ldap:
        # LDAP providers have different requirements:
        # - server_url in extra_params
        # - base_dn in extra_params
        # - bind_dn (optional) in extra_params
        # - bind_password stored in client_secret
        extra_params = data.get("extra_params", {})
        if not isinstance(extra_params, dict):
            return jsonify({"error": "extra_params must be an object"}), 400
        if not extra_params.get("server_url"):
            return (
                jsonify({"error": "server_url is required in extra_params for LDAP providers"}),
                400,
            )
        if not extra_params.get("base_dn"):
            return jsonify({"error": "base_dn is required in extra_params for LDAP providers"}), 400
        # Transport security: refuse cleartext binds and contradictory TLS
        # combinations unless explicitly opted in (Issue #3505 review P2).
        from app.modules.sso.ldap import LDAPProvider

        transport_error = LDAPProvider.validate_transport(extra_params)
        if transport_error:
            return jsonify({"error": transport_error}), 400
        # Issue #3556: Validate user_filter template and collect warnings
        user_filter = extra_params.get("user_filter", "")
        if user_filter:
            filter_warnings = LDAPProvider.validate_user_filter_template(user_filter)
            warnings.extend(filter_warnings)
        # Issue #3543: Validate bind_dn and password are configured together
        pair_ok, pair_error = _validate_ldap_bind_pair(extra_params, client_secret)
        if not pair_ok:
            return jsonify({"error": pair_error}), 400
        if _ldap_needs_bind_secret(extra_params, client_secret) and not _secret_text(client_secret):
            return (
                jsonify(
                    {
                        "error": (
                            "client_secret (bind password) is required when service-account "
                            "search or group mapping is enabled"
                        )
                    }
                ),
                400,
            )
        mappings_ok, mappings_error = _validate_ldap_group_mappings(extra_params)
        if not mappings_ok:
            return jsonify({"error": mappings_error}), 400
    elif not client_id or not client_secret:
        return jsonify({"error": "client_id and client_secret are required"}), 400

    # Validate tenant access
    tenant_id = data.get("tenant_id")
    allowed, effective_tenant_id, error = validate_tenant_access(tenant_id=tenant_id)
    if not allowed:
        return jsonify({"error": error}), 403

    if is_ldap:
        allowed_ldap_tenant, ldap_tenant_error = _validate_effective_tenant_for_ldap(
            effective_tenant_id
        )
        if not allowed_ldap_tenant:
            return jsonify({"error": ldap_tenant_error}), 403
        allowed_target, target_error = _validate_ldap_target_tenants(
            data.get("extra_params"), effective_tenant_id
        )
        if not allowed_target:
            return jsonify({"error": target_error}), 403 if "无权" in str(target_error) else 400

    if data.get("predefined"):
        # LDAP predefined configs do not carry OAuth URLs; use safe defaults.
        assert predefined_config is not None
        result = get_sso_manager().register_provider(
            name=provider_name,
            provider_type=resolved_type,
            client_id=client_id,
            client_secret=client_secret,
            authorization_url=data.get("authorization_url")
            or predefined_config.get("authorization_url", ""),
            token_url=data.get("token_url") or predefined_config.get("token_url", ""),
            userinfo_url=data.get("userinfo_url") or predefined_config.get("userinfo_url"),
            redirect_uri=redirect_uri,
            scope=data.get("scope") or predefined_config.get("scope"),
            issuer_url=data.get("issuer_url") or predefined_config.get("issuer_url"),
            tenant_id=effective_tenant_id,
            extra_params=data.get("extra_params"),
            enforce_tenant_scope=is_ldap,
        )
    else:
        # Custom provider
        result = get_sso_manager().register_provider(
            name=provider_name,
            provider_type=resolved_type,
            client_id=client_id,
            client_secret=client_secret,
            authorization_url=data.get("authorization_url", ""),
            token_url=data.get("token_url", ""),
            userinfo_url=data.get("userinfo_url"),
            redirect_uri=redirect_uri,
            scope=data.get("scope"),
            issuer_url=data.get("issuer_url"),
            tenant_id=effective_tenant_id,
            extra_params=data.get("extra_params"),
            enforce_tenant_scope=is_ldap,
        )

    if result is RegisterResult.CONFLICT:
        return jsonify({"error": "Provider name is already owned by another tenant"}), 409
    if result is not RegisterResult.SUCCESS:
        return jsonify({"error": "Failed to register provider"}), 500

    # Audit log
    get_audit_logger().log(
        action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
        user_id=g.user_id,
        username=g.user.get("username"),
        resource_type="sso_provider",
        resource_id=provider_name,
        details={
            "operation": "register",
            "provider_name": provider_name,
            "tenant_id": effective_tenant_id,
            "is_predefined": data.get("predefined", False),
        },
        ip_address=_get_client_ip(),
    )

    # Issue #3556: Include warnings in response if any
    response_data: dict[str, Any] = {"message": f"Provider {provider_name} registered successfully"}
    if warnings:
        response_data["warnings"] = warnings
    return jsonify(response_data), 201


@sso_bp.route("/providers/<provider_name>", methods=["PUT"])
@admin_required
def update_provider(provider_name: str):
    """Update an existing SSO provider configuration."""
    # Issue #3556: Collect non-blocking warnings to return in response
    warnings: list[str] = []

    # Validate tenant access
    allowed, provider_tenant_id, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    data = request.get_json()
    if not data:
        return jsonify({"error": "Request body required"}), 400

    # Get existing provider
    existing = get_sso_manager().db.fetch_one(
        "SELECT * FROM sso_providers WHERE name = ?",
        (provider_name,),
    )

    if not existing:
        return jsonify({"error": "Provider not found"}), 404

    try:
        existing_config = get_sso_manager().deserialize_provider_config(existing["config"])
    except Exception:
        return jsonify({"error": "Failed to parse existing configuration"}), 500

    # Optimistic lock check - Issue #3175: Compare time values, not strings
    expected_updated_at = data.get("updated_at")
    if expected_updated_at:
        current_updated_at = existing.get("updated_at")
        if current_updated_at:
            # Normalize current_updated_at to UTC naive datetime
            if isinstance(current_updated_at, datetime):
                if current_updated_at.tzinfo:
                    # Convert to UTC and remove timezone info for comparison
                    current_dt = current_updated_at.astimezone(timezone.utc).replace(tzinfo=None)
                else:
                    # Already naive, assume UTC
                    current_dt = current_updated_at
            elif isinstance(current_updated_at, str):
                # SQLite may return datetime as string
                parsed_current = _parse_timestamp(current_updated_at)
                if parsed_current:
                    if parsed_current.tzinfo:
                        current_dt = parsed_current.astimezone(timezone.utc).replace(tzinfo=None)
                    else:
                        current_dt = parsed_current
                else:
                    # Invalid stored timestamp - skip check
                    logger.warning(f"Invalid stored updated_at format: {current_updated_at}")
                    current_dt = None
            else:
                # Non-datetime type (shouldn't happen, but handle gracefully)
                logger.warning(f"Unexpected updated_at type: {type(current_updated_at)}")
                current_dt = None

            # Parse and normalize expected_updated_at
            expected_dt = _parse_timestamp(expected_updated_at)
            if expected_dt:
                # Convert to UTC naive datetime for comparison
                if expected_dt.tzinfo:
                    expected_dt = expected_dt.astimezone(timezone.utc).replace(tzinfo=None)

                # Issue #3175: Truncate microseconds before comparison
                # RFC 1123 format only supports second precision, so we compare
                # at second granularity to handle format differences.
                current_dt_seconds = current_dt.replace(microsecond=0) if current_dt else None
                expected_dt_seconds = expected_dt.replace(microsecond=0)

                # Compare time values (at second granularity)
                if current_dt_seconds and current_dt_seconds != expected_dt_seconds:
                    return (
                        jsonify(
                            {
                                "error": "配置已被他人修改，请刷新后重新编辑",
                            }
                        ),
                        409,
                    )
            else:
                # Invalid timestamp format
                return jsonify({"error": "无效的时间戳格式"}), 400
    else:
        logger.warning(f"Update provider {provider_name} without updated_at (old client)")

    # Issue #3551: Filter out sanitized placeholder values before merging
    # This prevents "***" values from overwriting real configuration
    filtered_data, skipped_sanitized_fields = _filter_sanitized_values(existing_config, data)
    if skipped_sanitized_fields:
        logger.info(
            "Skipping sanitized placeholder values for provider %s: %s",
            provider_name,
            skipped_sanitized_fields,
        )

    # Merge configuration (keep existing values for fields not provided)
    new_config = existing_config.copy()

    # Issue #1826 F6: Only update client_secret if provided in request
    # This avoids unnecessary re-encryption (Fernet IV churn) and audit noise
    has_new_secret = False
    if filtered_data.get("client_id"):
        new_config["client_id"] = filtered_data["client_id"]
    if filtered_data.get("client_secret"):
        new_config["client_secret"] = filtered_data["client_secret"]
        has_new_secret = True
    if "redirect_uri" in filtered_data:
        new_config["redirect_uri"] = filtered_data["redirect_uri"]
    if "scope" in filtered_data:
        new_config["scope"] = filtered_data["scope"]
    if "authorization_url" in filtered_data:
        new_config["authorization_url"] = filtered_data["authorization_url"]
    if "token_url" in filtered_data:
        new_config["token_url"] = filtered_data["token_url"]
    if "userinfo_url" in filtered_data:
        new_config["userinfo_url"] = filtered_data["userinfo_url"]
    if "issuer_url" in filtered_data:
        new_config["issuer_url"] = filtered_data["issuer_url"]
    if "extra_params" in filtered_data:
        new_config["extra_params"] = filtered_data["extra_params"]

    # Transport security check for LDAP providers on update too (Issue #3505).
    provider_type = existing.get("provider_type") or new_config.get("provider_type")
    if provider_type == "ldap":
        from app.modules.sso.ldap import LDAPProvider

        allowed_ldap_tenant, ldap_tenant_error = _validate_effective_tenant_for_ldap(
            provider_tenant_id
        )
        if not allowed_ldap_tenant:
            return jsonify({"error": ldap_tenant_error}), 403

        update_extra = new_config.get("extra_params") or {}
        if not isinstance(update_extra, dict):
            return jsonify({"error": "extra_params must be an object"}), 400
        transport_error = LDAPProvider.validate_transport(update_extra)
        if transport_error:
            return jsonify({"error": transport_error}), 400
        # Issue #3556: Validate user_filter template and collect warnings
        user_filter = update_extra.get("user_filter", "")
        if user_filter:
            filter_warnings = LDAPProvider.validate_user_filter_template(user_filter)
            warnings.extend(filter_warnings)
        # Issue #3543: Validate bind_dn and password are configured together
        pair_ok, pair_error = _validate_ldap_bind_pair(
            update_extra, new_config.get("client_secret")
        )
        if not pair_ok:
            return jsonify({"error": pair_error}), 400
        mappings_ok, mappings_error = _validate_ldap_group_mappings(update_extra)
        if not mappings_ok:
            return jsonify({"error": mappings_error}), 400
        allowed_target, target_error = _validate_ldap_target_tenants(
            update_extra, existing.get("tenant_id"), existing.get("tenant_id")
        )
        if not allowed_target:
            return jsonify({"error": target_error}), 403 if "无权" in str(target_error) else 400
        if _ldap_needs_bind_secret(
            update_extra, new_config.get("client_secret")
        ) and not _secret_text(new_config.get("client_secret")):
            return (
                jsonify(
                    {
                        "error": (
                            "client_secret (bind password) is required when service-account "
                            "search or group mapping is enabled"
                        )
                    }
                ),
                400,
            )

    # Update provider
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    # Check if provider was disabled - auto-enable on update
    was_disabled = not existing.get("is_active", True)

    # Issue #1826 F6: Preserve existing encrypted secret if no new secret provided
    if has_new_secret:
        # Re-encrypt with new secret
        serialized_config = get_sso_manager().serialize_provider_config(new_config)
    else:
        # Preserve existing encrypted secret - avoid unnecessary re-encryption
        # Load existing config and check if encrypted_secret exists
        existing_raw_config = json.loads(existing["config"])
        existing_encrypted = existing_raw_config.get("client_secret_encrypted", "")

        if existing_encrypted:
            # Provider already has encrypted secret - preserve it to avoid IV churn
            # Remove client_secret from new_config to avoid re-encryption
            config_for_serialize = new_config.copy()
            config_for_serialize.pop("client_secret", None)

            # Serialize and manually inject existing encrypted secret
            serialized_config_dict = json.loads(
                get_sso_manager().serialize_provider_config(config_for_serialize)
            )
            serialized_config_dict["client_secret_encrypted"] = existing_encrypted
            serialized_config = json.dumps(serialized_config_dict)
        else:
            # No existing encrypted secret - this is a legacy provider or SAML
            # Serialize with current client_secret (empty for SAML, or plaintext for legacy)
            # serialize_provider_config will encrypt it properly for legacy providers
            serialized_config = get_sso_manager().serialize_provider_config(new_config)
    get_sso_manager().db.execute(
        """
        UPDATE sso_providers
        SET config = ?, updated_at = ?, is_active = ?
        WHERE name = ?
    """,
        (serialized_config, now, adapt_boolean_value(True), provider_name),
    )

    # Clear cache
    with get_sso_manager()._providers_lock:
        if provider_name in get_sso_manager()._providers:
            del get_sso_manager()._providers[provider_name]

    # Audit log
    audit_details: dict[str, Any] = {
        "operation": "update",
        "provider_name": provider_name,
        "auto_enabled": was_disabled,
        "changes": sanitize_config_for_audit(new_config),
    }
    # Issue #3551: Log skipped sanitized fields for transparency
    if skipped_sanitized_fields:
        audit_details["skipped_sanitized_fields"] = skipped_sanitized_fields
    get_audit_logger().log(
        action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
        user_id=g.user_id,
        username=g.user.get("username"),
        resource_type="sso_provider",
        resource_id=provider_name,
        details=audit_details,
        ip_address=_get_client_ip(),
    )

    # Issue #3556: Include warnings in response if any
    response_data: dict[str, Any] = {
        "message": f"Provider {provider_name} updated successfully",
        "updated_at": now.isoformat(),
        "auto_enabled": was_disabled,
    }
    if warnings:
        response_data["warnings"] = warnings
    return jsonify(response_data)


@sso_bp.route("/providers/<provider_name>/enable", methods=["PATCH"])
@admin_required
def enable_provider_route(provider_name: str):
    """Enable an SSO provider."""
    # Validate tenant access
    allowed, _, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    success = get_sso_manager().enable_provider(provider_name)

    if success:
        # Audit log
        get_audit_logger().log(
            action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
            user_id=g.user_id,
            username=g.user.get("username"),
            resource_type="sso_provider",
            resource_id=provider_name,
            details={
                "operation": "enable",
                "provider_name": provider_name,
            },
            ip_address=_get_client_ip(),
        )

        return jsonify({"message": f"Provider {provider_name} enabled"})
    else:
        return jsonify({"error": "Failed to enable provider"}), 500


@sso_bp.route("/providers/<provider_name>/disable", methods=["PATCH"])
@admin_required
def disable_provider_route(provider_name: str):
    """Disable an SSO provider (PATCH method, recommended)."""
    # Validate tenant access
    allowed, _, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    success = get_sso_manager().disable_provider(provider_name)

    if success:
        # Audit log
        get_audit_logger().log(
            action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
            user_id=g.user_id,
            username=g.user.get("username"),
            resource_type="sso_provider",
            resource_id=provider_name,
            details={
                "operation": "disable",
                "provider_name": provider_name,
            },
            ip_address=_get_client_ip(),
        )

        return jsonify({"message": f"Provider {provider_name} disabled"})
    else:
        return jsonify({"error": "Failed to disable provider"}), 500


@sso_bp.route("/providers/<provider_name>", methods=["DELETE"])
@admin_required
def disable_provider(provider_name: str):
    """Disable an SSO provider (DELETE method, deprecated - use PATCH /disable instead)."""
    # Validate tenant access
    allowed, _, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    success = get_sso_manager().disable_provider(provider_name)

    if success:
        # Audit log
        get_audit_logger().log(
            action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
            user_id=g.user_id,
            username=g.user.get("username"),
            resource_type="sso_provider",
            resource_id=provider_name,
            details={
                "operation": "disable",
                "provider_name": provider_name,
                "method": "DELETE (deprecated)",
            },
            ip_address=_get_client_ip(),
        )

        return jsonify({"message": f"Provider {provider_name} disabled"})
    else:
        return jsonify({"error": "Failed to disable provider"}), 500


@sso_bp.route("/providers/<provider_name>/reset", methods=["POST"])
@admin_required
def reset_provider_to_defaults(provider_name: str):
    """Reset a predefined provider to its default configuration."""
    # Validate tenant access
    allowed, _, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    # Get existing provider first so custom-named LDAP providers are also rejected.
    existing = get_sso_manager().db.fetch_one(
        "SELECT * FROM sso_providers WHERE name = ?",
        (provider_name,),
    )

    if not existing:
        return jsonify({"error": "Provider not found"}), 404

    try:
        existing_config = get_sso_manager().deserialize_provider_config(existing["config"])
    except Exception:
        return jsonify({"error": "Failed to parse existing configuration"}), 500

    if existing.get("provider_type") == "ldap" or existing_config.get("provider_type") == "ldap":
        return jsonify({"error": "LDAP providers cannot be reset to defaults"}), 409

    # Check if it's a predefined provider
    predefined_config = get_provider_config(provider_name)
    if not predefined_config:
        return jsonify({"error": "Not a predefined provider"}), 400

    # Reset to predefined defaults, keeping client_id and client_secret
    new_config = {
        "name": provider_name,
        "provider_type": predefined_config["provider_type"],
        "client_id": existing_config.get("client_id", ""),
        "client_secret": existing_config.get("client_secret", ""),
        "authorization_url": predefined_config.get("authorization_url", ""),
        "token_url": predefined_config.get("token_url", ""),
        "userinfo_url": predefined_config.get("userinfo_url"),
        "redirect_uri": existing_config.get("redirect_uri"),
        "scope": predefined_config.get("scope", ["openid", "profile", "email"]),
        "issuer_url": predefined_config.get("issuer_url"),
        "tenant_id": existing.get("tenant_id"),
        "extra_params": {},
    }

    # Update provider
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    serialized_config = get_sso_manager().serialize_provider_config(new_config)
    get_sso_manager().db.execute(
        """
        UPDATE sso_providers
        SET config = ?, updated_at = ?
        WHERE name = ?
    """,
        (serialized_config, now, provider_name),
    )

    # Clear cache
    with get_sso_manager()._providers_lock:
        if provider_name in get_sso_manager()._providers:
            del get_sso_manager()._providers[provider_name]

    # Audit log
    get_audit_logger().log(
        action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
        user_id=g.user_id,
        username=g.user.get("username"),
        resource_type="sso_provider",
        resource_id=provider_name,
        details={
            "operation": "reset",
            "provider_name": provider_name,
        },
        ip_address=_get_client_ip(),
    )

    return jsonify({"message": f"Provider {provider_name} reset to defaults"})


@sso_bp.route("/providers/<provider_name>/metadata", methods=["GET"])
@public_endpoint
def saml_metadata(provider_name: str):
    """Return SAML Service Provider metadata for an enabled SAML provider."""
    provider = get_sso_manager().get_provider(provider_name)
    if not provider or provider.provider_type != "saml":
        return jsonify({"error": "SAML provider not found"}), 404
    if not hasattr(provider, "get_service_provider_metadata"):
        return jsonify({"error": "Provider does not support metadata"}), 400

    acs_url = _build_acs_url(provider_name)
    metadata = provider.get_service_provider_metadata(acs_url=acs_url)
    return Response(metadata, mimetype="application/samlmetadata+xml")


@sso_bp.route("/providers/<provider_name>/test", methods=["POST"])
@admin_required
def test_provider_connection(provider_name: str):
    """Test SSO provider connection (basic validation)."""
    global _test_connection_counter

    # Validate tenant access
    allowed, _, error = validate_tenant_access(provider_name=provider_name)
    if not allowed:
        return jsonify({"error": error}), 403

    # Concurrency limit
    with _test_connection_lock:
        if _test_connection_counter >= MAX_CONCURRENT_TESTS:
            return (
                jsonify(
                    {
                        "success": False,
                        "error": "测试连接繁忙，请稍后再试",
                    }
                ),
                429,
            )
        _test_connection_counter += 1

    try:
        # Get provider config
        existing = get_sso_manager().db.fetch_one(
            "SELECT * FROM sso_providers WHERE name = ?",
            (provider_name,),
        )

        if not existing:
            return jsonify({"success": False, "error": "Provider not found"}), 404

        try:
            config = json.loads(existing["config"])
        except Exception:
            return jsonify({"success": False, "error": "Failed to parse configuration"}), 500

        results = []
        all_passed = True

        provider_type = existing.get("provider_type") or config.get("provider_type")
        extra_params = (
            config.get("extra_params") if isinstance(config.get("extra_params"), dict) else {}
        )

        # Test authorization_url. LDAP has no OAuth authorization endpoint.
        auth_url = config.get("authorization_url", "")
        if provider_type == "ldap":
            results.append({"check": "authorization_url", "success": True, "skipped": True})
        elif auth_url:
            url_result = _test_url_accessible(auth_url)
            results.append(
                {
                    "check": "authorization_url",
                    "url": auth_url,
                    "success": url_result["success"],
                    "error": url_result.get("error"),
                }
            )
            if not url_result["success"]:
                all_passed = False
        elif provider_type == "saml" and extra_params.get("idp_metadata_url"):
            url_result = _test_url_accessible(str(extra_params["idp_metadata_url"]))
            results.append(
                {
                    "check": "idp_metadata_url",
                    "url": extra_params["idp_metadata_url"],
                    "success": url_result["success"],
                    "error": url_result.get("error"),
                }
            )
            if not url_result["success"]:
                all_passed = False
        else:
            results.append(
                {
                    "check": "authorization_url",
                    "success": False,
                    "error": "Authorization URL not configured",
                }
            )
            all_passed = False

        # Test token_url for OAuth/OIDC. SAML validates its IdP certificate instead.
        # LDAP tests connection directly.
        token_url = config.get("token_url", "")
        if provider_type == "saml":
            idp_cert = (
                extra_params.get("idp_x509_cert") or extra_params.get("x509cert")
                if isinstance(extra_params, dict)
                else None
            )
            cert_ok = bool(
                idp_cert
                or extra_params.get("idp_metadata_xml")
                or extra_params.get("idp_metadata_url")
            )
            results.append(
                {
                    "check": "idp_x509_cert",
                    "success": cert_ok,
                    "error": None if cert_ok else "IdP signing certificate not configured",
                }
            )
            if not cert_ok:
                all_passed = False
        elif provider_type == "ldap":
            # Test LDAP connection
            from app.modules.sso.ldap import LDAPProvider

            provider = get_sso_manager().get_provider(provider_name)
            if provider and isinstance(provider, LDAPProvider):
                ldap_ok, ldap_error = provider.test_connection()

                # Issue #3548: Determine skipped status based on mode
                # Direct bind mode (no service account or search_bind_mode=False) skips permission tests
                has_bind_dn = bool(provider.bind_dn)
                has_password = bool(provider.bind_password)
                is_direct_bind_mode = not provider.search_bind_mode or not (
                    has_bind_dn and has_password
                )

                # Build result entry
                ldap_result = {
                    "check": "ldap_connection",
                    "success": ldap_ok,
                    "error": ldap_error,
                }

                # Add skipped status for direct bind mode
                if is_direct_bind_mode:
                    ldap_result["skipped"] = True
                    # Add details for informational display
                    ldap_result["details"] = {
                        "reachable": ldap_ok,
                        "mode": "direct_bind",
                    }

                results.append(ldap_result)
                if not ldap_ok:
                    all_passed = False

                # Check base_dn configuration
                base_dn = extra_params.get("base_dn", "")
                if base_dn:
                    results.append(
                        {
                            "check": "base_dn",
                            "success": True,
                        }
                    )
                else:
                    results.append(
                        {
                            "check": "base_dn",
                            "success": False,
                            "error": "Base DN not configured",
                        }
                    )
                    all_passed = False
            else:
                results.append(
                    {
                        "check": "ldap_connection",
                        "success": False,
                        "error": "Failed to load LDAP provider",
                    }
                )
                all_passed = False
        elif token_url:
            url_result = _test_url_accessible(token_url)
            results.append(
                {
                    "check": "token_url",
                    "url": token_url,
                    "success": url_result["success"],
                    "error": url_result.get("error"),
                }
            )
            if not url_result["success"]:
                all_passed = False
        else:
            results.append(
                {
                    "check": "token_url",
                    "success": False,
                    "error": "Token URL not configured",
                }
            )
            all_passed = False

        # Validate client_id format (LDAP has no client id)
        client_id = config.get("client_id", "")
        if provider_type == "ldap":
            results.append({"check": "client_id", "success": True, "skipped": True})
        elif not client_id or len(client_id) < 10:
            results.append(
                {
                    "check": "client_id",
                    "success": False,
                    "error": "Client ID 格式无效（长度不足）",
                }
            )
            all_passed = False
        else:
            results.append(
                {
                    "check": "client_id",
                    "success": True,
                }
            )

        # Validate scope
        scope = config.get("scope", [])
        if provider_type in ("saml", "ldap"):
            results.append({"check": "scope", "success": True, "skipped": provider_type == "ldap"})
        elif not scope or not isinstance(scope, list) or len(scope) == 0:
            results.append(
                {
                    "check": "scope",
                    "success": False,
                    "error": "Scope 配置无效",
                }
            )
            all_passed = False
        else:
            results.append(
                {
                    "check": "scope",
                    "success": True,
                }
            )

        # Audit log
        get_audit_logger().log(
            action=AuditAction.SYSTEM_CONFIG_CHANGE.value,
            user_id=g.user_id,
            username=g.user.get("username"),
            resource_type="sso_provider",
            resource_id=provider_name,
            details={
                "operation": "test",
                "provider_name": provider_name,
                "success": all_passed,
            },
            ip_address=_get_client_ip(),
        )

        return jsonify(
            {
                "success": all_passed,
                "results": results,
            }
        )

    finally:
        with _test_connection_lock:
            _test_connection_counter -= 1


def _test_url_accessible(url: str) -> dict:
    """
    Test if a URL is accessible.

    Args:
        url: URL to test.

    Returns:
        dict: {"success": bool, "error": str or None}
    """
    try:
        current_url = url
        method = "HEAD"

        # Tight redirect budget (was 6): each hop is independently vulnerable to
        # DNS rebinding and a server-supplied protocol-relative ``Location``
        # (``//attacker.com``) can re-target the fetch. Two hops covers the
        # common HTTPS-upgrade / trailing-slash redirect case without leaving a
        # wide SSRF-amplification loop open.
        for _ in range(2):
            # ``safe_request`` resolves+validates the IP AND sends the request
            # pinned to that verified IP, closing the rebinding window per hop.
            if method == "HEAD":
                response = safe_request("HEAD", current_url, timeout=10, allow_redirects=False)
            else:
                response = safe_request(
                    "GET",
                    current_url,
                    timeout=10,
                    stream=True,
                    allow_redirects=False,
                )
                response.close()  # Don't read body

            if response.status_code == 405 and method == "HEAD":
                method = "GET"
                continue

            if 300 <= response.status_code < 400:
                from urllib.parse import urljoin

                location = response.headers.get("Location")
                if not location:
                    return {"success": False, "error": "重定向响应缺少 Location"}
                # Reject protocol-relative Location (``//attacker.com``) before
                # urljoin turns it into a fetch of an attacker-controlled host.
                if location.startswith("//"):
                    return {
                        "success": False,
                        "error": "不支持协议相对的重定向地址",
                    }
                current_url = urljoin(current_url, location)
                continue

            if response.status_code < 400:
                return {"success": True}
            return {"success": False, "error": f"HTTP {response.status_code}"}

        return {"success": False, "error": "重定向次数过多"}

    except requests.Timeout:
        return {"success": False, "error": "连接超时"}
    except requests.ConnectionError:
        return {"success": False, "error": "无法连接到服务器"}
    except OutboundUrlBlockedError as e:
        return {"success": False, "error": f"URL 被安全策略拦截: {e}"}
    except Exception as e:
        return {"success": False, "error": str(e)}


@sso_bp.route("/providers/export", methods=["GET"])
@admin_required
def export_providers():
    """Export SSO provider configurations."""
    data = request.args
    tenant_id = data.get("tenant_id", type=int)

    # Validate tenant access
    allowed, effective_tenant_id, error = validate_tenant_access(tenant_id=tenant_id)
    if not allowed:
        return jsonify({"error": error}), 403

    # Get user role
    user_id = g.user_id
    user = user_repo.get_user_by_id(user_id)
    is_admin = user and User.is_admin_role(user.get("role"))

    # Query providers
    if is_admin and not effective_tenant_id:
        # Admin without tenant filter - export all
        rows = get_sso_manager().db.fetch_all(
            "SELECT name, provider_type, config, tenant_id, is_active, created_at, updated_at FROM sso_providers"
        )
    else:
        # Non-admin or specific tenant
        rows = get_sso_manager().db.fetch_all(
            "SELECT name, provider_type, config, tenant_id, is_active, created_at, updated_at FROM sso_providers WHERE tenant_id = ?",
            (effective_tenant_id,),
        )

    # Build export data (exclude client_secret)
    providers = []
    provider_names = []

    for row in rows:
        try:
            config = get_sso_manager().deserialize_provider_config(row["config"])
            provider_names.append(row["name"])

            # Check if predefined
            predefined_config = get_provider_config(row["name"])
            is_predefined = predefined_config is not None

            providers.append(
                {
                    "name": row["name"],
                    "type": row["provider_type"],
                    "is_enabled": bool(row.get("is_active", True)),
                    "is_predefined": is_predefined,
                    "tenant_id": row.get("tenant_id"),
                    "client_id": config.get("client_id", ""),
                    "redirect_uri": config.get("redirect_uri"),
                    "scope": config.get("scope", []),
                    "authorization_url": config.get("authorization_url", ""),
                    "token_url": config.get("token_url", ""),
                    "userinfo_url": config.get("userinfo_url"),
                    "issuer_url": config.get("issuer_url"),
                    "extra_params": sanitize_config_for_audit(config).get("extra_params", {}),
                    "created_at": row.get("created_at"),
                    "updated_at": row.get("updated_at"),
                }
            )
        except Exception as e:
            logger.error(f"Failed to export provider {row.get('name')}: {e}")

    # Audit log
    get_audit_logger().log(
        action=AuditAction.DATA_EXPORT.value,
        user_id=g.user_id,
        username=g.user.get("username"),
        resource_type="sso_provider",
        resource_id="export",
        details={
            "exported_count": len(providers),
            "provider_names": provider_names,
            "export_format": "json",
            "tenant_filter": effective_tenant_id or "all",
        },
        ip_address=_get_client_ip(),
    )

    return jsonify(
        {
            "providers": providers,
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "count": len(providers),
        }
    )


# ============================================================================
# SSO Authentication APIs (existing)
# ============================================================================


@sso_bp.route("/login/<provider_name>", methods=["GET"])
@public_endpoint
def start_login(provider_name: str):
    """
    Start SSO login flow.

    Returns the authorization URL to redirect the user.

    Query Parameters:
        redirect_uri: Frontend URL to redirect after successful SSO login.
                      Encoded into OAuth state parameter for reliability.
    """
    import urllib.parse

    # Get frontend redirect URI (for post-auth redirect)
    frontend_redirect_uri = request.args.get("redirect_uri")

    provider = get_sso_manager().get_provider(provider_name)
    is_saml = bool(provider and provider.provider_type == "saml")

    # Build callback/ACS URL (this is where the provider redirects/posts back to).
    # Issue #1832 F7: SAML providers route through the canonical ACS helper so the
    # ACS URL declared to the IdP here is byte-identical to the one compared in the
    # saml_acs callback. OAuth providers MUST stay on the request-derived callback
    # (their redirect_uri is registered out of band), so the helper is applied only
    # on the is_saml branch.
    callback_uri = (
        _build_acs_url(provider_name)
        if is_saml
        else url_for("sso.callback", provider_name=provider_name, _external=True)
    )

    result = get_sso_manager().start_authentication(provider_name, callback_uri)

    if not result:
        return jsonify({"error": f"Failed to start authentication for {provider_name}"}), 500

    # Encode redirect_uri into state parameter (more reliable than session)
    if frontend_redirect_uri and _validate_redirect_uri(frontend_redirect_uri):
        encoded_state = _encode_state(result["state"], frontend_redirect_uri)

        # Update authorization_url with new state
        parsed = urllib.parse.urlparse(result["authorization_url"])
        query_params = urllib.parse.parse_qs(parsed.query)
        state_key = "RelayState" if "SAMLRequest" in query_params else "state"
        query_params[state_key] = [encoded_state]
        new_query = urllib.parse.urlencode(query_params, doseq=True)
        result["authorization_url"] = urllib.parse.urlunparse(
            (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment)
        )
        result["state"] = encoded_state
    elif frontend_redirect_uri:
        # 域名验证失败，记录警告但不阻止登录
        logger.warning(f"Invalid redirect_uri domain rejected: {frontend_redirect_uri}")

    # For API clients, return the URL
    if request.args.get("json") or request.headers.get("Accept") == "application/json":
        return jsonify(result)

    # For browsers, redirect directly
    return redirect(result["authorization_url"])


@sso_bp.route("/callback/<provider_name>", methods=["GET"])
@public_endpoint
def callback(provider_name: str):
    """
    Handle SSO callback.

    This endpoint receives the authorization code from the provider.
    On success, redirects to frontend with session token.
    """
    code = request.args.get("code")
    state = request.args.get("state")
    error = request.args.get("error")
    error_description = request.args.get("error_description")

    # Decode redirect_uri from state parameter
    original_state, frontend_url = _decode_state(state)

    # Handle error from provider
    if error:
        logger.error(f"SSO error from {provider_name}: {error} - {error_description}")
        if frontend_url and _validate_redirect_uri(frontend_url):
            return redirect(f"{frontend_url}?sso_error=auth_failed")
        return (
            jsonify(
                {
                    "error": error,
                    "error_description": error_description,
                }
            ),
            400,
        )

    if not code or not original_state:
        if frontend_url and _validate_redirect_uri(frontend_url):
            return redirect(f"{frontend_url}?sso_error=invalid_request")
        return jsonify({"error": "Missing code or state"}), 400

    # Get OAuth callback URI (must match what was used in start_login)
    oauth_callback_uri = url_for("sso.callback", provider_name=provider_name, _external=True)

    # Complete authentication (use original_state for verification)
    auth_result = get_sso_manager().complete_authentication(
        provider_name=provider_name,
        code=code,
        state=original_state,
        redirect_uri=oauth_callback_uri,
    )

    if not auth_result.success:
        if frontend_url and _validate_redirect_uri(frontend_url):
            error_type = auth_result.error or "auth_failed"
            return redirect(f"{frontend_url}?sso_error={error_type}")
        return (
            jsonify(
                {
                    "error": auth_result.error,
                    "error_description": auth_result.error_description,
                }
            ),
            400,
        )

    return _finalize_sso_login(provider_name, auth_result, frontend_url)


def _allow_email_linking(provider_name: str) -> bool:
    """Return True only when the SSO provider explicitly opts into email-based
    account linking.

    Default is False (secure): an IdP-asserted email is not trusted to bind onto a
    pre-existing local account, which prevents privilege escalation via email
    collision when the IdP asserts an unverified/attacker-controlled address.
    """
    provider = get_sso_manager().get_provider(provider_name)
    if provider is None:
        return False
    return bool(provider.config.extra_params.get("allow_email_linking"))


def _is_local_user_refusable(user_id: int | None) -> bool:
    """Pure decision helper: True when the local account may proceed with a
    login/binding, False when it is missing, soft-deleted or deactivated.

    Fail-closed: a missing row returns False (Issue #3505 review I2). Used by
    the LDAP login and org-sync paths before any identity binding.

    NOTE: distinct from ``_refuse_disabled_sso_user`` below, which returns None
    (proceed) for ``user_id=None`` because the SSO flow treats a missing id as
    the normal first-login / auto-provision path. Callers that have ALREADY
    resolved a user id (LDAP) must use this stricter helper instead.
    """
    if not user_id:
        return False
    user = UserRepository().get_user_by_id(user_id)
    return bool(user and user.get("is_active", True) and not user.get("deleted_at"))


def _refuse_disabled_sso_user(
    user_id: int | None,
    provider_name: str,
    auth_result,
    frontend_url: str | None,
    email_match_refused: bool,
):
    """Issue #3379 (PR-A / review round 2 R-2 + round 3): refuse SSO login for
    a deactivated or soft-deleted account.

    Returns the denial response — 403 JSON, or a 302 to the whitelisted
    frontend with ``sso_error=account_disabled`` — when the account must be
    refused, and None when the login may proceed. Fail-closed: a missing user
    row denies too (the old ``or {}`` default let a vanished row pass as
    active).

    Call BEFORE binding the IdP identity (``link_identity``) and after every
    user_id resolution: an identity attached to a disabled account starts
    working the moment an administrator re-enables the account, so the login
    must be refused before any binding happens.
    """
    if not user_id:
        return None
    sso_user = UserRepository().get_user_by_id(user_id)
    if sso_user and sso_user.get("is_active", True) and not sso_user.get("deleted_at"):
        return None

    logger.warning(
        "SSO login refused for deactivated/deleted user %s (provider %s)",
        user_id,
        provider_name,
    )
    # Audit the DENIAL with the user it names (the _AutoProvisionDenied
    # precedent: auditing user_id=None here would erase exactly who was
    # refused).
    try:
        get_audit_logger().log(
            action=AuditAction.LOGIN.value,
            user_id=user_id,
            username=auth_result.user.username if auth_result.user else None,
            resource_type="sso_session",
            resource_id=provider_name,
            details={
                "provider": provider_name,
                "method": "sso",
                "denied_reason": "account_disabled",
                # Round 4: a denial never binds — email_linked records the
                # ACTUAL linking outcome (the success-path convention), so it
                # is always False here; email_match_refused says the IdP
                # email MATCHED this (disabled) account even though the
                # binding was refused.
                "email_linked": False,
                "email_match_refused": email_match_refused,
                "email_linking_enabled": _allow_email_linking(provider_name),
            },
            ip_address=request.remote_addr if request else None,
            user_agent=request.headers.get("User-Agent") if request else None,
            success=False,
        )
    except Exception:
        logger.warning("Failed to audit-log SSO account-disabled denial", exc_info=True)
    if frontend_url and _validate_redirect_uri(frontend_url):
        return redirect(f"{frontend_url}?sso_error=account_disabled")
    return (
        jsonify(
            {
                "success": False,
                "error": "account_disabled",
                "message": "This account is disabled. Please contact your administrator.",
            }
        ),
        403,
    )


def _finalize_sso_login(provider_name: str, auth_result, frontend_url: str | None):
    """Create/link the local user and establish Open ACE sessions after SSO success."""
    user_id = None
    linked_by_email = False
    if auth_result.user:
        user_id = get_sso_manager().get_user_by_sso_identity(
            provider_name,
            auth_result.user.provider_user_id,
        )

        if not user_id:
            # Link to an existing local account by email ONLY when the provider
            # explicitly opts in. Default behaviour is to provision a fresh user
            # rather than risk binding an IdP-asserted (unverified) email onto an
            # existing account — especially a privileged one.
            # Issue #2755: Explicitly exclude soft-deleted users
            if auth_result.user.email and _allow_email_linking(provider_name):
                existing_user = user_repo.get_user_by_email(
                    auth_result.user.email, include_deleted=False
                )
                if existing_user:
                    user_id = existing_user.get("id")
                    linked_by_email = True  # an actual binding happened
                    # R-2 (round 3): the email-linking match must be refused
                    # BEFORE link_identity binds the IdP identity onto the
                    # account — a binding made now comes alive on the next
                    # reactivation.
                    denial = _refuse_disabled_sso_user(
                        user_id, provider_name, auth_result, frontend_url, True
                    )
                    if denial is not None:
                        return denial

            # Create new user if not found
            if not user_id:
                try:
                    user_id = _create_user_from_sso(auth_result.user, provider_name)
                except _AutoProvisionDenied:
                    # Issue #2893: Audit-log the policy denial before returning error
                    try:
                        get_audit_logger().log(
                            action=AuditAction.LOGIN.value,
                            user_id=None,
                            username=auth_result.user.username if auth_result.user else None,
                            resource_type="sso_session",
                            resource_id=provider_name,
                            details={
                                "provider": provider_name,
                                "method": "sso",
                                "denied_reason": "auto_provision_disabled",
                                "email_linked": False,
                                "email_linking_enabled": _allow_email_linking(provider_name),
                            },
                            ip_address=request.remote_addr if request else None,
                            user_agent=request.headers.get("User-Agent") if request else None,
                            success=False,
                        )
                    except Exception:
                        logger.warning(
                            "Failed to audit-log SSO auto-provision denial", exc_info=True
                        )

                    return (
                        jsonify(
                            {
                                "success": False,
                                "error": "auto_provision_disabled",
                                "message": "Automatic user provisioning is disabled for this organization. "
                                "Please contact your administrator.",
                            }
                        ),
                        403,
                    )

            # Link identity
            if user_id:
                # R-2 (round 3): re-check after provisioning too (an admin can
                # deactivate in the create→link window), still before the
                # binding.
                denial = _refuse_disabled_sso_user(
                    user_id, provider_name, auth_result, frontend_url, False
                )
                if denial is not None:
                    return denial
                get_sso_manager().link_identity(
                    user_id=user_id,
                    provider_name=provider_name,
                    provider_user_id=auth_result.user.provider_user_id,
                    provider_data=auth_result.user.to_dict(),
                )

        # Issue #3379 (PR-A / review round 2 R-2): a deactivated or
        # soft-deleted user must not re-establish access via SSO — the
        # identity lookup above only reads sso_identities, so without this
        # check a freshly revoked session is immediately re-issued on the
        # next IdP callback (the #3374 acceptance item "停用用户后无法恢复
        # 继续执行"; password login already refuses inactive accounts, this
        # closes the SSO asymmetry). This final gate covers the
        # existing-identity resolution path.
        if user_id:
            denial = _refuse_disabled_sso_user(
                user_id, provider_name, auth_result, frontend_url, False
            )
            if denial is not None:
                return denial

    # Create session
    session_token = None
    if user_id and auth_result.token:
        session_token = get_sso_manager().create_sso_session(
            user_id=user_id,
            provider_name=provider_name,
            access_token=auth_result.token.access_token,
            refresh_token=auth_result.token.refresh_token,
            expires_in=auth_result.token.expires_in,
        )

        # Also create local session with correct expiration time
        timeout_hours = _get_session_timeout_hours()
        expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
            hours=timeout_hours
        )
        UserRepository().create_session(
            user_id=user_id,
            token=session_token,
            expires_at=expires_at,
        )

    # Audit-log the SSO login. Password auth records LOGIN/LOGOUT; SSO sessions,
    # email-based linking, and auto-provisioning must be visible to the audit trail
    # for forensic purposes.
    try:
        get_audit_logger().log(
            action=AuditAction.LOGIN.value,
            user_id=user_id,
            username=auth_result.user.username if auth_result.user else None,
            resource_type="sso_session",
            resource_id=provider_name,
            details={
                "provider": provider_name,
                "method": "sso",
                # Reflect the ACTUAL linking outcome for forensic accuracy: True
                # only when an existing local account was bound to the IdP email.
                "email_linked": linked_by_email,
                # Config snapshot so investigators can tell whether linking was
                # even permitted at login time, independent of the outcome above.
                "email_linking_enabled": _allow_email_linking(provider_name),
            },
            ip_address=request.remote_addr if request else None,
            user_agent=request.headers.get("User-Agent") if request else None,
            success=bool(user_id),
        )
    except Exception:
        logger.warning("Failed to audit-log SSO login", exc_info=True)

    # Redirect to frontend if configured, otherwise return JSON
    if frontend_url and session_token and _validate_redirect_uri(frontend_url):
        timeout_seconds = int(_get_session_timeout_hours() * 3600)
        response = make_response(redirect(f"{frontend_url}?sso_success=1"))
        response.set_cookie(
            "session_token",
            session_token,
            max_age=timeout_seconds,
            httponly=True,
            samesite="Lax",
            secure=request.is_secure,
        )
        return response

    # Handle fallback cases (redirect validation failed or no frontend_url/session_token)
    # Security: Never expose session_token in JSON response to prevent token leakage

    # Case 1: frontend_url provided but redirect validation failed
    if frontend_url and not _validate_redirect_uri(frontend_url):
        # Cleanup any created session to avoid orphaned records
        if user_id and session_token:
            try:
                UserRepository().delete_session(user_id, session_token)
            except Exception as e:
                logger.warning(f"Failed to cleanup session on redirect validation failure: {e}")
            try:
                get_sso_manager().delete_sso_session(session_token)
            except Exception as e:
                logger.warning(f"Failed to cleanup SSO session on redirect validation failure: {e}")

        # Log the redirect validation failure for security monitoring
        logger.warning(
            f"SSO login redirect blocked for provider {provider_name}: "
            f"frontend_url not in allowed domains"
        )

        # Audit-log the redirect validation failure
        try:
            get_audit_logger().log(
                action=AuditAction.LOGIN.value,
                user_id=user_id,
                username=auth_result.user.username if auth_result.user else None,
                resource_type="sso_session",
                resource_id=provider_name,
                details={
                    "provider": provider_name,
                    "method": "sso",
                    "denied_reason": "redirect_uri_not_allowed",
                },
                ip_address=request.remote_addr if request else None,
                user_agent=request.headers.get("User-Agent") if request else None,
                success=False,
            )
        except Exception:
            logger.warning("Failed to audit-log SSO redirect validation failure", exc_info=True)

        return (
            jsonify(
                {
                    "error": "redirect_uri_not_allowed",
                    "error_description": "SSO callback redirect URI is not allowed. "
                    "Please configure SSO_ALLOWED_REDIRECT_DOMAINS environment variable.",
                }
            ),
            400,
        )

    # Case 2: API call scenario (no frontend_url) - return success without sensitive data
    return jsonify({"success": True})


@sso_bp.route("/acs/<provider_name>", methods=["POST"])
@public_endpoint
def saml_acs(provider_name: str):
    """Handle SAML HTTP-POST Assertion Consumer Service callbacks."""
    # Scope the parse-DoS cap to this one unauthenticated endpoint (a real
    # SAMLResponse is well under 100KB; 256KB is a generous ceiling). We check
    # request.content_length here instead of setting a global MAX_CONTENT_LENGTH
    # so authenticated upload endpoints that legitimately carry larger bodies
    # are unaffected.
    max_saml_response = 256 * 1024
    if (request.content_length or 0) > max_saml_response:
        return jsonify({"error": "saml_response_too_large"}), 413

    saml_response = request.form.get("SAMLResponse")
    relay_state = request.form.get("RelayState", "")

    original_state, frontend_url = _decode_state(relay_state)
    if not saml_response or not original_state:
        if frontend_url and _validate_redirect_uri(frontend_url):
            return redirect(f"{frontend_url}?sso_error=invalid_request")
        return jsonify({"error": "Missing SAMLResponse or RelayState"}), 400

    acs_url = _build_acs_url(provider_name)
    auth_result = get_sso_manager().complete_saml_authentication(
        provider_name=provider_name,
        saml_response=saml_response,
        relay_state=original_state,
        acs_url=acs_url,
    )

    if not auth_result.success:
        if frontend_url and _validate_redirect_uri(frontend_url):
            error_type = auth_result.error or "auth_failed"
            return redirect(f"{frontend_url}?sso_error={error_type}")
        return (
            jsonify(
                {
                    "error": auth_result.error,
                    "error_description": auth_result.error_description,
                }
            ),
            400,
        )

    return _finalize_sso_login(provider_name, auth_result, frontend_url)


# ============================================================================
# Issue #2174 F7: SAML Single Logout (SLO) Endpoints
# ============================================================================


@sso_bp.route("/slo/<provider_name>", methods=["POST"])
@public_endpoint
def saml_slo_post(provider_name: str):
    """Handle SAML HTTP-POST Single Logout Service.

    Issue #2174 F7: Process LogoutRequest from IdP or return LogoutResponse.

    This endpoint handles:
    1. IdP-initiated logout requests (LogoutRequest from IdP)
    2. SP-initiated logout responses (LogoutResponse to our request)
    """
    # Parse-DoS cap for unauthenticated SAML messages
    max_saml_message = 256 * 1024
    if (request.content_length or 0) > max_saml_message:
        return jsonify({"error": "saml_message_too_large"}), 413

    saml_message = request.form.get("SAMLRequest") or request.form.get("SAMLResponse")
    relay_state = request.form.get("RelayState", "")

    if not saml_message:
        return jsonify({"error": "Missing SAMLRequest or SAMLResponse"}), 400

    provider = get_sso_manager().get_provider(provider_name)
    if not provider or provider.provider_type != "saml":
        return jsonify({"error": "SAML provider not found"}), 404

    from app.modules.sso.saml import SAMLProvider

    if not isinstance(provider, SAMLProvider):
        return jsonify({"error": "Invalid provider type"}), 400

    # Check if this is a LogoutRequest (IdP-initiated) or LogoutResponse (SP-initiated)
    try:
        import base64

        decoded = base64.b64decode(saml_message, validate=True)
        from lxml import etree

        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(decoded, parser=parser)

        # Check the root element tag
        tag_local = root.tag.split("}")[-1] if "}" in root.tag else root.tag

        if tag_local == "LogoutRequest":
            # IdP-initiated logout request
            return _handle_saml_logout_request(provider, saml_message, relay_state)
        elif tag_local == "LogoutResponse":
            # Response to our SP-initiated logout
            return _handle_saml_logout_response(provider, saml_message, relay_state)
        else:
            return jsonify({"error": f"Unexpected SAML message type: {tag_local}"}), 400

    except Exception as e:
        logger.error(f"Failed to parse SAML SLO message: {e}")
        return jsonify({"error": "Invalid SAML message"}), 400


@sso_bp.route("/slo-redirect/<provider_name>", methods=["GET"])
@public_endpoint
def saml_slo_redirect(provider_name: str):
    """Handle SAML HTTP-Redirect Single Logout Service.

    Issue #2174 F7: Process LogoutRequest/Response via redirect binding.

    This endpoint handles both:
    1. SP-initiated logout requests (redirect user to IdP)
    2. IdP-initiated logout requests (process LogoutRequest)
    3. Logout responses from IdP (after SP-initiated logout)
    """
    saml_message = request.args.get("SAMLRequest") or request.args.get("SAMLResponse")
    relay_state = request.args.get("RelayState", "")

    provider = get_sso_manager().get_provider(provider_name)
    if not provider or provider.provider_type != "saml":
        return jsonify({"error": "SAML provider not found"}), 404

    from app.modules.sso.saml import SAMLProvider

    if not isinstance(provider, SAMLProvider):
        return jsonify({"error": "Invalid provider type"}), 400

    # If SAMLRequest parameter, this is an IdP-initiated logout request
    if request.args.get("SAMLRequest"):
        return _handle_saml_logout_request(provider, saml_message, relay_state)

    # If SAMLResponse parameter, this is a response to our logout request
    if request.args.get("SAMLResponse"):
        return _handle_saml_logout_response(provider, saml_message, relay_state)

    # Otherwise, this is a request to initiate logout
    # Get session info from cookie or token
    token = request.cookies.get("session_token") or request.args.get("session_token")
    if not token:
        return jsonify({"error": "No session to logout"}), 400

    session_data = get_sso_manager().get_sso_session(token)
    if not session_data:
        return jsonify({"error": "Session not found or expired"}), 401

    return _initiate_saml_logout(provider_name, token, session_data, relay_state)


def _initiate_saml_logout(
    provider_name: str, token: str, session_data: dict, relay_state: str | None = None
):
    """Initiate SP-initiated SAML logout.

    Issue #2174 F7: Build and send LogoutRequest to IdP.

    Args:
        provider_name: SAML provider name.
        token: Session token to logout.
        session_data: Session data containing user info.
        relay_state: Optional relay state to round-trip.
    """
    from app.modules.sso.saml import SAMLProvider

    provider = get_sso_manager().get_provider(provider_name)
    if not provider or not isinstance(provider, SAMLProvider):
        return jsonify({"error": "SAML provider not found"}), 404

    # Get NameID and SessionIndex from session data
    # These were stored during the original SSO login
    name_id = session_data.get("name_id")
    session_index = session_data.get("session_index")

    if not name_id:
        # No NameID - just delete local session
        _delete_session_and_cookies(token)
        return jsonify({"message": "Logged out successfully (no SLO)"}), 200

    try:
        logout_url, request_id = provider.build_logout_request(
            name_id=name_id,
            session_index=session_index,
            relay_state=relay_state,
        )

        # Store the request_id for validation (in production, use Redis)
        # Issue #2174 F7: Use auth_state table to store logout state
        import secrets

        state = secrets.token_urlsafe(32)
        get_sso_manager()._store_auth_state(state, request_id, provider_name, None)

        # Redirect to IdP for logout
        return redirect(logout_url)

    except ValueError as e:
        logger.warning(f"SAML logout not available: {e}")
        # No SLO endpoint - just delete local session
        _delete_session_and_cookies(token)
        return jsonify({"message": "Logged out successfully (IdP does not support SLO)"}), 200


def _handle_saml_logout_request(provider, saml_request: str, relay_state: str):
    """Handle IdP-initiated SAML logout request.

    Issue #2174 F7: Validate LogoutRequest and return LogoutResponse.

    Args:
        provider: SAML provider instance.
        saml_request: Base64-encoded LogoutRequest.
        relay_state: RelayState to include in response.
    """
    import base64
    import zlib

    from lxml import etree

    try:
        # Decode the request (may be deflated for redirect binding)
        try:
            # Try deflated first (redirect binding)
            decoded = zlib.decompress(base64.b64decode(saml_request), -15)
        except Exception:
            # Fall back to plain base64 (post binding)
            decoded = base64.b64decode(saml_request, validate=True)

        parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
        root = etree.fromstring(decoded, parser=parser)

        # Extract NameID
        name_id_elem = root.find(".//saml:NameID", namespaces=NSMAP)

        name_id = name_id_elem.text if name_id_elem is not None and name_id_elem.text else None

        if not name_id:
            return jsonify({"error": "LogoutRequest missing NameID"}), 400

        # Find and terminate the session(s) for this NameID
        # In a production system, you'd look up sessions by NameID
        # For now, we just acknowledge the logout
        logger.info(f"SAML logout request received for NameID: {name_id[:8]}...")

        # Build LogoutResponse
        response_id = provider.generate_request_id()
        now = provider._now().isoformat(timespec="seconds").replace("+00:00", "Z")
        in_response_to = root.get("ID")

        response_root = etree.Element(
            f"{{{SAML_PROTOCOL_NS}}}LogoutResponse",
            nsmap=NSMAP,
            ID=response_id,
            Version="2.0",
            IssueInstant=now,
            InResponseTo=in_response_to,
        )
        etree.SubElement(response_root, f"{{{SAML_ASSERTION_NS}}}Issuer").text = (
            provider.sp_entity_id
        )

        status = etree.SubElement(response_root, f"{{{SAML_PROTOCOL_NS}}}Status")
        etree.SubElement(status, f"{{{SAML_PROTOCOL_NS}}}StatusCode", Value=SAML_SUCCESS_STATUS)

        response_xml = etree.tostring(response_root, xml_declaration=False, encoding="UTF-8")

        # Get SLO endpoint
        slo_url = provider.idp_slo_url
        if not slo_url:
            return jsonify({"error": "IdP SLO URL not configured"}), 400

        # For POST binding, return HTML form that auto-submits
        encoded_response = base64.b64encode(response_xml).decode("ascii")

        html = f"""
        <!DOCTYPE html>
        <html>
        <head><title>SAML Logout</title></head>
        <body onload="document.forms[0].submit()">
            <noscript><p>Redirecting to logout...</p></noscript>
            <form method="post" action="{slo_url}">
                <input type="hidden" name="SAMLResponse" value="{encoded_response}">
                <input type="hidden" name="RelayState" value="{relay_state}">
            </form>
        </body>
        </html>
        """
        return Response(html, mimetype="text/html")

    except Exception as e:
        logger.error(f"Failed to handle SAML logout request: {e}")
        return jsonify({"error": "Failed to process logout request"}), 500


def _handle_saml_logout_response(provider, saml_response: str, relay_state: str):
    """Handle SAML logout response from IdP.

    Issue #2174 F7: Validate LogoutResponse and complete local logout.

    Args:
        provider: SAML provider instance.
        saml_response: Base64-encoded LogoutResponse.
        relay_state: RelayState (may contain redirect URL).
    """
    import base64
    import zlib

    try:
        # Decode the response (may be deflated for redirect binding)
        try:
            zlib.decompress(base64.b64decode(saml_response), -15)
        except Exception:
            base64.b64decode(saml_response, validate=True)

        # Validate the response
        success, error = provider.validate_logout_response(saml_response)

        if not success:
            logger.warning(f"SAML logout response validation failed: {error}")
            # Still proceed with local logout

        # Parse redirect URL from relay_state if available
        redirect_url = None
        if relay_state:
            _, redirect_url = _decode_state(relay_state)

        # Clear local session cookie
        response = jsonify({"message": "Logged out successfully"})
        response.delete_cookie("session_token", httponly=True, samesite="Lax")

        # Redirect to frontend if provided
        if redirect_url and _validate_redirect_uri(redirect_url):
            return redirect(f"{redirect_url}?logout=success")

        return response

    except Exception as e:
        logger.error(f"Failed to handle SAML logout response: {e}")
        return jsonify({"error": "Failed to process logout response"}), 500


def _delete_session_and_cookies(token: str):
    """Delete session from database and clear cookies.

    Issue #2174 F7: Helper to clean up local session state.
    """
    try:
        # Get session data before deletion
        session_data = get_sso_manager().get_sso_session(token)

        if session_data:
            user_id = session_data.get("user_id")

            # Delete from both tables
            with get_sso_manager().db.connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    "DELETE FROM sso_sessions WHERE session_token = ?",
                    (token,),
                )
                if user_id:
                    cursor.execute(
                        "DELETE FROM sessions WHERE user_id = ? AND token = ?",
                        (user_id, token),
                    )
                conn.commit()
    except Exception as e:
        logger.error(f"Failed to delete session: {e}")


# ============================================================================
# End SAML SLO Endpoints
# ============================================================================


@sso_bp.route("/session", methods=["GET"])
def get_session():
    """Get current SSO session info."""
    token = request.cookies.get("session_token") or request.headers.get(
        "Authorization", ""
    ).replace("Bearer ", "")

    if not token:
        return jsonify({"error": "No session token provided"}), 401

    session_data = get_sso_manager().get_sso_session(token)

    if not session_data:
        return jsonify({"error": "Invalid or expired session"}), 401

    return jsonify(session_data)


@sso_bp.route("/session", methods=["DELETE"])
@public_endpoint
def logout():
    """Logout from SSO session.

    Issue #1826 F4: Cascade delete both sso_sessions and sessions tables
    to ensure complete session cleanup and prevent session_token reuse.
    """
    token = request.cookies.get("session_token") or request.headers.get(
        "Authorization", ""
    ).replace("Bearer ", "")

    session_data = None
    user_id = None

    if token:
        # Get session data before deletion
        session_data = get_sso_manager().get_sso_session(token)

        if session_data:
            user_id = session_data.get("user_id")

            # Issue #1826 F4: Cascade delete in transaction
            # Delete from both sso_sessions and sessions tables
            try:
                with get_sso_manager().db.connection() as conn:
                    cursor = conn.cursor()

                    # Delete from sso_sessions first
                    cursor.execute(
                        "DELETE FROM sso_sessions WHERE session_token = ?",
                        (token,),
                    )

                    # Then delete from sessions table (shared session)
                    if user_id:
                        cursor.execute(
                            "DELETE FROM sessions WHERE user_id = ? AND token = ?",
                            (user_id, token),
                        )

                    conn.commit()

            except Exception as e:
                logger.error(f"Failed to cleanup SSO session: {e}")
                # Still proceed to return success - best effort cleanup
                # The session will eventually expire

    # Audit-log the SSO logout so SSO session termination is visible alongside
    # password-auth logouts.
    try:
        get_audit_logger().log(
            action=AuditAction.LOGOUT.value,
            user_id=user_id,
            resource_type="sso_session",
            resource_id=session_data.get("provider_name") if session_data else None,
            details={
                "method": "sso",
                "provider": session_data.get("provider_name") if session_data else None,
                "cascade_delete": True,  # Issue #1826 F4: Mark cascade delete
            },
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent"),
            success=bool(session_data),
        )
    except Exception:
        logger.warning("Failed to audit-log SSO logout", exc_info=True)

    # Issue #1826 F4: Clear session_token cookie to prevent reuse
    response = jsonify({"message": "Logged out successfully"})
    response.delete_cookie("session_token", httponly=True, samesite="Lax")
    return response


@sso_bp.route("/identities/<int:user_id>", methods=["GET"])
@auth_required
def get_user_identities(user_id: int):
    """Get SSO identities for a user."""

    # Only allow users to see their own identities (or admins)
    session_user_id = g.user_id
    is_admin = User.is_admin_role(g.user_role)

    if session_user_id != user_id and not is_admin:
        return jsonify({"error": "Access denied"}), 403

    # Get identities from database
    identities = get_sso_manager().db.fetch_all(
        """
        SELECT provider_name, provider_user_id, created_at, last_used_at
        FROM sso_identities
        WHERE user_id = ?
    """,
        (user_id,),
    )

    return jsonify(
        {
            "user_id": user_id,
            "identities": [dict(i) for i in identities],
        }
    )


@sso_bp.route("/identities/<int:user_id>/<provider_name>", methods=["DELETE"])
@auth_required
def unlink_identity(user_id: int, provider_name: str):
    """Unlink an SSO identity from a user."""

    # Only allow users to unlink their own identities (or admins)
    session_user_id = g.user_id
    is_admin = User.is_admin_role(g.user_role)

    if session_user_id != user_id and not is_admin:
        return jsonify({"error": "Access denied"}), 403

    try:
        with get_sso_manager().db.connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                DELETE FROM sso_identities
                WHERE user_id = ? AND provider_name = ?
            """,
                (user_id, provider_name),
            )
            conn.commit()

            if cursor.rowcount > 0:
                return jsonify({"message": f"Identity {provider_name} unlinked"})
            else:
                return jsonify({"error": "Identity not found"}), 404

    except Exception as e:
        logger.error(f"Failed to unlink identity: {e}")
        return jsonify({"error": "Failed to unlink identity"}), 500


class _AutoProvisionDenied(Exception):
    """Raised when SSO auto-provisioning is denied by tenant policy (Issue #2893)."""

    pass


# Sentinel distinguishing "caller did not supply a tenant" from an explicit
# None (which the allow-policy path uses for global/admin accounts).
_UNSET = object()


def _create_user_from_sso(sso_user, provider_name: str, tenant_id=_UNSET) -> int | None:
    """
    Create a local user from SSO user info.

    Args:
        sso_user: SSO user info.
        provider_name: SSO provider name.
        tenant_id: Optional explicit tenant binding. When supplied (even as
            None) it takes highest priority over provider/request resolution.
            Used by the LDAP login path so it reuses the same auto-provision
            policy as SSO (Issue #3505 review B4).

    Returns:
        Optional[int]: New user ID or None.

    Raises:
        _AutoProvisionDenied: When tenant has auto_provision_users=False.

    Issue #1826 F3: Explicit tenant_id passing with policy configuration.
    Issue #2174 F6: Fail-closed tenant resolution with priority chain.
    Issue #2893: Check auto_provision_users setting before creating user.
    """
    from app.repositories.tenant_repo import TenantRepository

    # Issue #2174 F6: Tenant resolution priority chain
    # Priority 1: Provider configuration (default_tenant_id in provider config)
    # Priority 2: Request tenant context (from authenticated session)
    # Priority 3: REJECT if neither available
    #
    # Issue #2893: Resolve tenant and check auto_provision BEFORE username
    # generation to avoid unnecessary DB queries when creation is denied.

    provider = get_sso_manager().get_provider(provider_name)

    if tenant_id is not _UNSET:
        # Explicit tenant supplied by the caller (e.g. LDAP login resolved the
        # provider's tenant) - highest priority, bypass provider/request lookup.
        tenant_id = int(tenant_id) if tenant_id is not None else None
    else:
        tenant_id = None
        # Priority 1: Try provider configuration default_tenant_id
        if provider and provider.config:
            # Try extra_params first (where default_tenant_id is typically configured)
            if provider.config.extra_params:
                tenant_id = provider.config.extra_params.get("default_tenant_id")
            # Fall back to provider's tenant_id if not in extra_params
            if not tenant_id:
                tenant_id = provider.config.tenant_id

        # Priority 2: Try request tenant context from authenticated session
        if tenant_id is None:
            request_tenant_id = getattr(g, "tenant_id", None) or getattr(g, "user", {}).get(
                "tenant_id"
            )
            if request_tenant_id:
                tenant_id = int(request_tenant_id)

    # Priority 3: Check policy for missing tenant_id
    if tenant_id is None:
        null_tenant_policy = os.environ.get(
            "SSO_NULL_TENANT_POLICY", "reject"
        )  # Changed default to reject

        if null_tenant_policy == "reject":
            logger.error(
                f"SSO user creation rejected - no tenant binding: "
                f"provider={provider_name}. "
                f"Contact administrator to configure default_tenant_id for this provider."
            )
            return None
        elif null_tenant_policy == "warn":
            logger.warning(
                f"SSO user creation rejected - no tenant binding (policy=warn): "
                f"provider={provider_name}. "
                f"DEPRECATION NOTICE: SSO_NULL_TENANT_POLICY=warn will reject user creation. "
                f"Please migrate to 'reject' or configure provider default_tenant_id."
            )
            return None  # Issue #1826 F6: Reject creation instead of falling back to tenant 1
        # "allow" policy: silent allow (for admin accounts with global scope)
        # tenant_id remains None

    # Issue #2893: Check auto_provision_users setting for the tenant
    if tenant_id is not None:
        try:
            tenant_repo = TenantRepository()
            tenant = tenant_repo.get_by_id(tenant_id)
            if not tenant:
                # Fail closed: tenant not found, deny auto-provision
                logger.error(
                    f"Tenant {tenant_id} not found during SSO auto-provision check. "
                    f"Denying auto-provision for safety (fail-closed)."
                )
                return None
            if not hasattr(tenant, "settings"):
                # Fail closed: tenant exists but settings missing, deny auto-provision
                logger.error(
                    f"Tenant {tenant_id} missing settings attribute. "
                    f"Denying auto-provision for safety (fail-closed)."
                )
                return None
            auto_provision = getattr(tenant.settings, "auto_provision_users", False)
            if not auto_provision:
                logger.warning(
                    f"SSO auto-provision disabled for tenant {tenant_id}: "
                    f"provider={provider_name}"
                )
                raise _AutoProvisionDenied(
                    f"auto_provision_users is disabled for tenant {tenant_id}"
                )
        except _AutoProvisionDenied:
            raise  # Re-raise policy denial to caller
        except Exception as e:
            # Fail closed: if we can't read settings, deny auto-provision
            logger.error(
                f"Failed to check auto_provision_users for tenant {tenant_id}: {e}. "
                f"Denying auto-provision for safety."
            )
            return None

    # Generate username if not provided (after policy checks pass)
    username = sso_user.username or sso_user.email or f"{provider_name}_{sso_user.provider_user_id}"

    # Ensure username is unique
    base_username = username
    counter = 1
    while user_repo.get_user_by_username(username):
        username = f"{base_username}_{counter}"
        counter += 1

    # Create user
    try:
        user_id = user_repo.create_user(
            username=username,
            email=sso_user.email or "",
            password_hash="",  # No password for SSO users
            role="user",
            tenant_id=tenant_id,  # Issue #1826 F6: Pass None directly for allow policy
        )

        if user_id:
            logger.info(
                f"Created user {username} from SSO provider {provider_name} with tenant_id={tenant_id}"
            )

        return user_id

    except Exception as e:
        logger.error(f"Failed to create user from SSO: {e}")
        return None


def register_sso_routes(app):
    """Register SSO routes with the Flask app."""
    app.register_blueprint(sso_bp)
