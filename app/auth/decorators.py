"""
Unified authentication decorators for Open ACE.

Replaces 11+ scattered require_auth/require_admin implementations with a
single, consistent framework. All token extraction, validation, and error
responses go through one code path.

Usage:
    @auth_required                              # Just needs login
    @admin_required                             # Needs admin role
    @auth_required(ownership='session')         # Needs session ownership
    @public_endpoint                            # Explicitly marks as public (no auth)

Issue #1896: Query session token security
- Session tokens must only come from cookie or Authorization header
- URL tokens (WebUI, Proxy, Browser) are allowed only on specific paths
- All URL token usage is logged for audit
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import time
import uuid
from dataclasses import dataclass
from functools import wraps
from typing import TYPE_CHECKING, Literal, cast
from urllib.parse import unquote

from flask import Response, g, jsonify, request

from app.models.user import User

try:
    from psycopg2.pool import PoolError
except ImportError:
    PoolError = None  # type: ignore

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from app.services.auth_service import AuthService


def _get_auth_service() -> AuthService:
    """Lazy import to avoid circular imports."""
    from app.services.auth_service import AuthService

    return AuthService()


# ── URL Token Security (Issue #1896) ─────────────────────────────────────

# WebUI token TTL in seconds (default 24 hours)
# Can be configured via OPENACE_WEBUI_TOKEN_TTL_SECONDS environment variable
# Value must be a positive integer, otherwise defaults to 86400 (24 hours)
_DEFAULT_WEBUI_TOKEN_TTL = 86400
_env_ttl = os.environ.get("OPENACE_WEBUI_TOKEN_TTL_SECONDS", str(_DEFAULT_WEBUI_TOKEN_TTL))
try:
    WEBUI_TOKEN_TTL_SECONDS = int(_env_ttl)
    if WEBUI_TOKEN_TTL_SECONDS <= 0:
        logger.warning(
            "OPENACE_WEBUI_TOKEN_TTL_SECONDS must be positive, got %s. Using default: %s",
            WEBUI_TOKEN_TTL_SECONDS,
            _DEFAULT_WEBUI_TOKEN_TTL,
        )
        WEBUI_TOKEN_TTL_SECONDS = _DEFAULT_WEBUI_TOKEN_TTL
except ValueError:
    logger.warning(
        "Invalid OPENACE_WEBUI_TOKEN_TTL_SECONDS value: %s. Using default: %s",
        _env_ttl,
        _DEFAULT_WEBUI_TOKEN_TTL,
    )
    WEBUI_TOKEN_TTL_SECONDS = _DEFAULT_WEBUI_TOKEN_TTL

# URL token allowed path prefixes
URL_TOKEN_ALLOWED_PATHS = [
    "/api/admin/",  # WebUI token for admin routes
    "/api/remote/terminal/",  # Proxy token for terminal routes
    "/api/remote/vscode/",  # Browser token for VSCode routes
    "/api/workspace/",  # WebUI token for workspace routes
    "/api/projects",  # WebUI token for project list (needed for new session dialog)
]


def _get_url_token_allowed_paths() -> list[str]:
    """Get the list of allowed paths for URL tokens.

    Returns:
        List of path prefixes where URL tokens are allowed.
    """
    return URL_TOKEN_ALLOWED_PATHS


def _is_url_token_allowed_path(path: str) -> bool:
    """Check if the path allows URL token authentication.

    Args:
        path: Request path to check.

    Returns:
        True if URL tokens are allowed on this path.
    """
    for allowed in _get_url_token_allowed_paths():
        # Check both with and without trailing slash
        if path.startswith(allowed):
            return True
        # Also check exact match (e.g., /api/admin matches /api/admin/)
        if allowed.endswith("/") and path == allowed[:-1]:
            return True
    return False


def _classify_query_token(
    token: str,
) -> Literal["webui_v2", "webui_v1", "proxy", "browser", "session"]:
    """Classify the type of token from query parameter.

    Classification is based on validation method, not format pattern,
    to prevent format confusion attacks.

    Args:
        token: Token string from query parameter.

    Returns:
        Token type: "webui_v2", "webui_v1", "proxy", "browser", or "session"
    """
    if not token:
        return "session"

    # Normalize the token first
    token = normalize_token(token)

    # Try WebUI token validation (v2 format)
    if token.startswith("v2:"):
        # v2 format: v2:user_id:port:timestamp:random:signature
        parts = token.split(":")
        if len(parts) == 6:
            return "webui_v2"

    # Try WebUI token validation (v1 format)
    # v1 format: user_id:port:random:signature (4 parts)
    parts = token.split(":")
    if len(parts) == 4:
        try:
            # Check if first two parts are integers (user_id and port)
            int(parts[0])
            int(parts[1])
            # Could be WebUI token, but need to verify via actual validation
            # We return webui_v1 tentatively, actual validation happens later
            return "webui_v1"
        except (ValueError, TypeError):
            pass

    # Try to find in terminal_info_store (Proxy token)
    try:
        from app.modules.workspace.terminal_store import terminal_info_store

        found = terminal_info_store.find_by_token(token)
        if found:
            return "proxy"
    except Exception:
        pass

    # Try to find in vscode_info_store (Browser token)
    try:
        from app.modules.workspace.vscode_store import vscode_info_store

        found = vscode_info_store.find_by_token(token)
        if found:
            return "browser"
    except Exception:
        pass

    # Default to session token type
    return "session"


def _validate_webui_token_v2(token: str, token_secret: str) -> tuple[bool, int | None, str | None]:
    """Validate a v2 format WebUI token with TTL.

    v2 format: v2:user_id:port:timestamp:random:signature

    Args:
        token: Token string to validate.
        token_secret: Secret key for signature verification.

    Returns:
        Tuple of (is_valid, user_id, error_message).
    """
    parts = token.split(":")
    if len(parts) != 6:
        return False, None, "Invalid v2 token format"

    try:
        _, user_id_str, port_str, timestamp_str, random_part, signature = parts
        user_id = int(user_id_str)
        port = int(port_str)
        timestamp = int(timestamp_str)
    except (ValueError, TypeError) as e:
        return False, None, f"Token parse error: {e}"

    # Verify signature
    payload = f"v2:{user_id}:{port}:{timestamp}:{random_part}"
    expected_signature = hashlib.sha256(f"{payload}:{token_secret}".encode()).hexdigest()[:16]

    if not hmac.compare_digest(signature, expected_signature):
        return False, None, "Invalid signature"

    # Check TTL
    current_time = int(time.time())
    age_seconds = current_time - timestamp
    if age_seconds > WEBUI_TOKEN_TTL_SECONDS:
        return False, None, f"Token expired (age: {age_seconds}s, TTL: {WEBUI_TOKEN_TTL_SECONDS}s)"

    if age_seconds < 0:
        return False, None, "Token timestamp is in the future"

    return True, user_id, None


def _validate_webui_token_v1(token: str, token_secret: str) -> tuple[bool, int | None, str | None]:
    """Validate a v1 format WebUI token (legacy, no TTL).

    v1 format: user_id:port:random:signature

    Args:
        token: Token string to validate.
        token_secret: Secret key for signature verification.

    Returns:
        Tuple of (is_valid, user_id, error_message).
    """
    parts = token.split(":")
    if len(parts) != 4:
        return False, None, "Invalid v1 token format"

    try:
        user_id_str, port_str, random_part, signature = parts
        user_id = int(user_id_str)
        port = int(port_str)
    except (ValueError, TypeError) as e:
        return False, None, f"Token parse error: {e}"

    # Verify signature
    expected_signature = hashlib.sha256(
        f"{user_id}:{port}:{random_part}:{token_secret}".encode()
    ).hexdigest()[:16]

    if not hmac.compare_digest(signature, expected_signature):
        return False, None, "Invalid signature"

    return True, user_id, None


def _log_url_token_usage(
    token_type: str,
    path: str,
    tenant_id: int | None = None,
    user_id: int | None = None,
    is_legacy: bool = False,
) -> None:
    """Log URL token usage for audit.

    Args:
        token_type: Type of URL token used.
        path: Request path.
        tenant_id: Optional tenant ID.
        user_id: Optional user ID.
        is_legacy: Whether this is a legacy v1 token.
    """
    try:
        from app.modules.governance.audit_logger import AuditAction, AuditLogger

        audit_logger = AuditLogger()

        # Map token type to audit action
        action_map = {
            "webui_v2": AuditAction.WEBUI_TOKEN_IN_QUERY_USED,
            "webui_v1": AuditAction.LEGACY_WEBUI_TOKEN_USED,
            "proxy": AuditAction.PROXY_TOKEN_IN_QUERY_USED,
            "browser": AuditAction.BROWSER_TOKEN_IN_QUERY_USED,
        }

        action = action_map.get(token_type)
        if not action:
            return

        audit_logger.log_action(
            action,
            user_id=user_id,
            severity="warning" if is_legacy else "info",
            resource_type="url_token",
            details={
                "token_type": token_type,
                "path": path,
                "is_legacy": is_legacy,
            },
            tenant_id=tenant_id,
        )
    except Exception as e:
        logger.warning("Failed to log URL token usage: %s", e)


def _log_query_session_token_rejected(path: str, tenant_id: int | None = None) -> None:
    """Log when a session token is rejected from query parameter.

    Args:
        path: Request path.
        tenant_id: Optional tenant ID.
    """
    try:
        from app.modules.governance.audit_logger import AuditAction, AuditLogger

        audit_logger = AuditLogger()
        audit_logger.log_action(
            AuditAction.QUERY_SESSION_TOKEN_REJECTED,
            severity="warning",
            resource_type="session",
            details={
                "path": path,
                "reason": "session_token_in_query_param",
            },
            tenant_id=tenant_id,
        )
    except Exception as e:
        logger.warning("Failed to log query session token rejected: %s", e)


def _log_url_token_path_violation(
    token_type: str,
    path: str,
    tenant_id: int | None = None,
) -> None:
    """Log when a URL token is used on a disallowed path.

    Args:
        token_type: Type of URL token used.
        path: Request path.
        tenant_id: Optional tenant ID.
    """
    try:
        from app.modules.governance.audit_logger import AuditAction, AuditLogger

        audit_logger = AuditLogger()
        audit_logger.log_action(
            AuditAction.URL_TOKEN_PATH_VIOLATION,
            severity="warning",
            resource_type="url_token",
            details={
                "token_type": token_type,
                "path": path,
            },
            tenant_id=tenant_id,
        )
    except Exception as e:
        logger.warning("Failed to log URL token path violation: %s", e)


def normalize_token(token: str) -> str:
    """Normalize token that may be URL-encoded.

    Some clients pass URL-encoded tokens through query params or headers.
    urllib.parse.unquote is idempotent for non-encoded strings, so this
    safely handles both encoded and non-encoded tokens.

    This is the centralized normalization function for all token types
    (WebUI tokens, proxy tokens, terminal tokens, etc.).

    Args:
        token: Token string from request, may be URL-encoded.

    Returns:
        Decoded token string.
    """
    return unquote(token) if token else ""


def normalize_webui_token(token: str) -> str:
    """Normalize WebUI token that may be double-encoded.

    Some clients pass URL-encoded tokens through encodeURIComponent() twice,
    resulting in %3A becoming %253A. Flask's request.args.get() decodes once,
    so we get %3A in the token. We need to decode it again to get the correct
    format (user_id:port:random:signature).

    DEPRECATED: Use normalize_token() instead for all token types.
    This function is kept for backward compatibility.

    Args:
        token: Token string from request, may contain %3A if double-encoded.

    Returns:
        Normalized token with colons restored.
    """
    # Use the general normalize_token function
    return normalize_token(token)


def _extract_session_token() -> str:
    """Extract session token from cookie or Authorization header only.

    This is the safe extraction method for regular API endpoints.
    Query parameter tokens are NOT accepted.

    Returns:
        Token string or empty string if not found.
    """
    token = request.cookies.get("session_token")
    if token:
        return cast("str", token)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return cast("str", auth_header[7:])

    return ""


def _extract_token() -> str:
    """Extract auth token from request (cookie → header → query param).

    For query parameter tokens, validates token type and logs usage.
    Session tokens from query parameters are rejected per Issue #1896.

    Returns:
        Token string or empty string if not found/rejected.
    """
    # First try cookie and header (safe sources)
    token = request.cookies.get("session_token")
    if token:
        return cast("str", token)

    auth_header = request.headers.get("Authorization", "")
    if auth_header.startswith("Bearer "):
        return cast("str", auth_header[7:])

    # Check query parameter token
    query_token = request.args.get("token", "")
    if not query_token:
        return ""

    # Classify and validate query token
    query_token = normalize_token(query_token)
    token_type = _classify_query_token(query_token)

    # Check policy for session tokens
    from app.config.feature_flags import get_query_token_policy, is_query_session_token_rejected

    policy = get_query_token_policy()

    if token_type == "session":
        # Session token in query param - check policy
        if is_query_session_token_rejected():
            _log_query_session_token_rejected(request.path)
            logger.warning(
                "Session token rejected from query param for path %s (policy=%s)",
                request.path,
                policy,
            )
            return ""
        # In observe/warn mode, log but allow (for migration period)
        logger.info(
            "Session token used in query param for path %s (policy=%s)",
            request.path,
            policy,
        )

    return cast("str", query_token)


def _authenticate(token: str) -> tuple[bool, dict | None]:
    """Validate token and return (success, user_dict_or_error)."""
    auth_service = _get_auth_service()
    result: tuple[bool, dict | None] = auth_service.validate_session(token)
    return result


def _load_user_from_token(token: str) -> dict | tuple | None:
    """Validate token and set g.user. Returns user dict, error tuple, or None."""
    try:
        valid, result = _authenticate(token)
        if not valid or result is None:
            return None
        return {
            "id": result.get("user_id"),
            "username": result.get("username"),
            "email": result.get("email"),
            "role": result.get("role"),
            "tenant_id": result.get("tenant_id"),
            "must_change_password": bool(result.get("must_change_password")),
        }
    except Exception as e:
        # Distinguish PoolError from other database errors
        if PoolError and isinstance(e, PoolError):
            logger.error(f"Connection pool exhausted during authentication: {e}")
            return (503, "Service temporarily unavailable, please retry")
        logger.error(f"Database error during authentication: {e}")
        return None


def _check_session_ownership(user_id: int, session_id: str, tenant_id: int | None = None) -> bool:
    """Check if user owns the given session."""
    from app.modules.workspace.session_manager import get_session_manager

    mgr = get_session_manager()
    session = mgr.get_session(session_id, tenant_id=tenant_id)
    if not session:
        return False
    return getattr(session, "user_id", None) == user_id


def _check_machine_admin(user_id: int, machine_id: str) -> bool:
    """Check if user is system admin or machine admin."""
    g_user = getattr(g, "user", {})
    if User.is_admin_role(g_user.get("role")):
        return True
    try:
        from app.services.remote_agent_manager import get_remote_agent_manager

        mgr = get_remote_agent_manager()
        perm = mgr.get_user_permission(machine_id, user_id)
        return cast("bool", perm == "admin")
    except Exception:
        return False


_PASSWORD_CHANGE_ALLOWED_ENDPOINTS = {
    ("GET", "/api/auth/check"),
    ("GET", "/api/auth/me"),
    ("GET", "/api/auth/profile"),
    ("POST", "/api/auth/change-password"),
    ("POST", "/api/auth/logout"),
    ("GET", "/api/password-policy"),
    # Issue #3591: SSO providers list endpoint - read-only, safe for password-change users
    ("GET", "/api/sso/providers"),
}


def _is_password_change_allowed_request() -> bool:
    """Return whether the current request is exempt from password-change enforcement."""
    return (request.method, request.path) in _PASSWORD_CHANGE_ALLOWED_ENDPOINTS


def _password_change_required_response() -> tuple[Response, int]:
    """Return the standard response for blocked requests."""
    return (
        jsonify(
            {
                "error": "Password change required",
                "code": "password_change_required",
                "must_change_password": True,
            }
        ),
        403,
    )


def enforce_password_change_requirement(user: dict | None) -> tuple[Response, int] | None:
    """Block non-exempt requests when the user must change their password."""
    if not user or not user.get("must_change_password"):
        return None
    if _is_password_change_allowed_request():
        return None
    return _password_change_required_response()


# ── Public API for cross-module use ──────────────────────────────────


def validate_session_token(token: str) -> dict | tuple | None:
    """Validate a session token and return the user dict, error tuple, or None if invalid.

    Public wrapper for _load_user_from_token — use this instead of
    importing the private function directly.

    Returns:
        dict: User data if token is valid
        tuple: (status_code, error_message) if service unavailable (503)
        None: If token is invalid
    """
    return _load_user_from_token(token)


def check_machine_admin_permission(user_id: int, machine_id: str) -> bool:
    """Check if a user has admin permission on a remote machine.

    Public wrapper for _check_machine_admin — use this instead of
    importing the private function directly.
    """
    return _check_machine_admin(user_id, machine_id)


def auth_required(f=None, *, ownership=None):
    """
    Decorator: require authentication, optionally with ownership check.

    Uses session token from cookie or Authorization header only.
    Query parameter session tokens are rejected per Issue #1896.

    Args:
        f: The function to decorate.
        ownership: Optional ownership check type.
            'session' — verifies g.user.id matches session's user_id
            'machine' — verifies machine admin permission

    Sets g.user, g.user_id, g.user_role on success.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Use session token extraction (cookie/header only)
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            g.user = user
            g.user_id = user.get("id")
            g.user_role = user.get("role")
            g.tenant_id = user.get("tenant_id")

            password_change_response = enforce_password_change_requirement(user)
            if password_change_response is not None:
                return password_change_response

            # Ownership checks (admin bypasses)
            if User.is_admin_role(g.user_role):
                return func(*args, **kwargs)

            if ownership == "session":
                session_id = kwargs.get("session_id")
                if (
                    session_id
                    and isinstance(g.user_id, int)
                    and not _check_session_ownership(
                        g.user_id,
                        session_id,
                        user.get("tenant_id"),
                    )
                ):
                    return jsonify({"error": "Access denied"}), 403

            elif ownership == "machine":
                machine_id = kwargs.get("machine_id")
                if (
                    machine_id
                    and isinstance(g.user_id, int)
                    and not _check_machine_admin(g.user_id, machine_id)
                ):
                    return jsonify({"error": "Machine admin permission required"}), 403

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def admin_required(f=None):
    """
    Decorator: require admin role.

    Authentication methods (in order):
    1. Session token from cookie or Authorization header
    2. WebUI token from query param (for iframe requests)

    Issue #1896: Query parameter session tokens are rejected.
    WebUI tokens are validated and logged for audit.

    Issue #2179: Accept admin, platform_admin, and tenant_admin roles.

    Issue #2332: DEPRECATED - Use any_admin_required or platform_admin_required instead.
    This decorator does not distinguish between admin types and may accept legacy admin
    role even in strict mode. Migrate to specific decorators for clarity.

    Sets g.user, g.user_id, g.user_role on success.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # Log deprecation warning (Issue #2332)
            # This decorator should be replaced with any_admin_required or platform_admin_required
            logger.warning(
                "DEPRECATION: admin_required decorator used at %s. "
                "This decorator does not distinguish between admin types. "
                "Migrate to any_admin_required (for tenant-scoped operations) or "
                "platform_admin_required (for cross-tenant operations).",
                request.path,
            )

            # First try session token from cookie/header only
            token = _extract_session_token()
            if token:
                user_or_error = _load_user_from_token(token)
                if isinstance(user_or_error, tuple):
                    status, message = user_or_error
                    return jsonify({"error": message}), status, {"Retry-After": "5"}
                if user_or_error:
                    user = user_or_error
                    # Issue #2179: Accept all admin variants
                    user_role = user.get("role")
                    if user_role not in ("admin", "platform_admin", "tenant_admin"):
                        return jsonify({"error": "Admin access required"}), 403

                    g.user = user
                    g.user_id = user.get("id")
                    g.user_role = user_role
                    g.tenant_id = user.get("tenant_id")

                    password_change_response = enforce_password_change_requirement(user)
                    if password_change_response is not None:
                        return password_change_response
                    return func(*args, **kwargs)

            # Fallback: try WebUI token from query param
            # This supports iframe requests from WebUI where session token is not available
            url_token = request.args.get("token")
            if url_token:
                # Check if path allows URL tokens
                if not _is_url_token_allowed_path(request.path):
                    _log_url_token_path_violation("webui", request.path)
                    return jsonify({"error": "URL token not allowed on this path"}), 403

                url_token = normalize_webui_token(url_token)
                from app.services.webui_manager import get_webui_manager

                manager = get_webui_manager()
                if manager:
                    # Validate token (supports v1 and v2 formats).
                    # R-12 (#3379 review): the validating lookup returns the
                    # user row — no second get_user_by_id on this path.
                    result = manager.validate_token_with_user(url_token)
                    valid: bool = result[0]
                    user_id_from_token: int | None = result[1]
                    _ = result[2]  # error message, not used
                    user_from_token: dict | None = result[3]
                    if valid and user_id_from_token and user_from_token:
                        # Type guard: mypy knows user_from_token is dict here due to the condition
                        assert user_from_token is not None  # type: ignore[assertion]
                        # Log URL token usage
                        is_legacy = not url_token.startswith("v2:")
                        _log_url_token_usage(
                            "webui_v2" if not is_legacy else "webui_v1",
                            request.path,
                            user_id=user_id_from_token,
                            is_legacy=is_legacy,
                        )

                        # Issue #1832 F1: surface a latent security
                        # weakening without changing behavior. The row comes
                        # from get_user_by_id's SELECT * and must carry
                        # must_change_password; if the key is ever absent
                        # (e.g. a future SELECT narrowing),
                        # enforce_password_change_requirement silently
                        # treats it as falsy and the forced password change
                        # is bypassed. Historical behavior is to proceed, so
                        # we keep doing that but log so the silent bypass is
                        # observable. This finding does NOT fix the
                        # semantics — it only makes the weakening visible.
                        if "must_change_password" not in user_from_token:
                            logger.warning(
                                "WebUI-token admin path: user dict lacks "
                                "'must_change_password' key (user_id=%s); "
                                "forced password change cannot be enforced "
                                "— latent auth weakening, see Issue #1832 F1",
                                user_id_from_token,
                            )
                        # Issue #2179: Accept all admin variants
                        user_role = user_from_token.get("role")
                        if user_role not in ("admin", "platform_admin", "tenant_admin"):
                            return jsonify({"error": "Admin access required"}), 403

                        g.user = user_from_token
                        g.user_id = user_id_from_token
                        g.user_role = user_role
                        g.tenant_id = user_from_token.get("tenant_id")

                        password_change_response = enforce_password_change_requirement(
                            user_from_token
                        )
                        if password_change_response is not None:
                            return password_change_response
                        return func(*args, **kwargs)

            # No valid authentication found
            return jsonify({"error": "Authentication required"}), 401

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def public_endpoint(f):
    """
    Decorator: explicitly mark an endpoint as public (no auth required).

    Used by the API security scanner to identify intentionally unauthenticated
    routes, replacing the hardcoded PUBLIC_ENDPOINTS list.
    """
    f._is_public_endpoint = True  # type: ignore[attr-defined]

    @wraps(f)
    def wrapper(*args, **kwargs):
        return f(*args, **kwargs)

    # Copy the marker to the wrapper so scanner can find it
    wrapper._is_public_endpoint = True  # type: ignore[attr-defined]
    return wrapper


def optional_session_auth(f):
    """
    Decorator: optionally authenticate user without blocking unauthenticated requests.

    Issue #3591: Soft authentication decorator that attempts to validate session
    token if present but continues execution if absent or invalid.

    This decorator is designed for endpoints that need different behavior for
    authenticated vs unauthenticated users (e.g., returning more data to admins).

    WARNING: Do NOT use this decorator for endpoints that require authentication
    for security reasons. Use @auth_required or @admin_required instead.

    This decorator should be stacked BELOW @public_endpoint:
        @public_endpoint        # Outer: marks as public for scanner
        @optional_session_auth  # Inner: attempts authentication
        def my_endpoint(): ...

    Behavior:
        - Valid session token: Sets g.user, g.user_id, g.user_role, g.tenant_id
        - No token / Invalid token / Expired token: Continues without setting g vars
        - Service unavailable (503): Logs warning, continues unauthenticated
        - Password change required: Degraded to unauthenticated view (no blocking)

    The endpoint must check `hasattr(g, "user_id") and g.user_id is not None`
    to determine if the request is authenticated.
    """

    @wraps(f)
    def wrapper(*args, **kwargs):
        token = _extract_session_token()
        if token:
            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                # Service unavailable (503) or other error - log and continue unauthenticated
                status, message = user_or_error
                logger.warning(
                    "optional_session_auth: token validation failed with status %s: %s",
                    status,
                    message,
                )
            elif user_or_error:
                # Valid user - check if password change required
                user = user_or_error
                if user.get("must_change_password"):
                    # Degrade to unauthenticated view for password change required users
                    # This prevents them from seeing tenant-level providers until they change password
                    pass
                else:
                    # Set g variables for authenticated user
                    g.user = user
                    g.user_id = user.get("id")
                    g.user_role = user.get("role")
                    g.tenant_id = user.get("tenant_id")
        # Continue with the view function regardless of auth status
        return f(*args, **kwargs)

    return wrapper


def security_annotated(reason: str = ""):
    """
    Decorator: mark an endpoint with a security annotation for scanner recognition.

    Used to mark endpoints that have ownership checks implemented in non-standard
    patterns (e.g., inline checks like get_user_project, revoke_share, etc.)
    that the AST-based scanner cannot automatically detect.

    This decorator does NOT change runtime behavior - it's purely a marker
    for the security scanner to suppress SEC002 violations for intentionally
    secured endpoints.

    Args:
        reason: Human-readable explanation of the security control in place.

    Usage:
        @security_annotated(reason="Ownership via get_user_project + is_shared flag")
        def api_get_project(project_id):
            ...

    The scanner checks for this decorator and skips SEC002 ownership checks
    when it is present, similar to how @public_endpoint works for SEC001.
    """

    def decorator(f):
        f._security_annotation = reason  # type: ignore[attr-defined]

        @wraps(f)
        def wrapper(*args, **kwargs):
            return f(*args, **kwargs)

        # Copy the annotation to the wrapper so scanner can find it
        wrapper._security_annotation = reason  # type: ignore[attr-defined]
        return wrapper

    return decorator


# ── Tenant scope helpers ──────────────────────────────────────────────


def _normalize_user_tenant_id(value: object) -> int | None:
    """Coerce a raw ``tenant_id`` value into a positive int, or None.

    Rejects two shapes that ``int()`` would otherwise accept silently, because
    both let a caller act on a tenant it never named:

    * ``bool`` -- ``int(True) == 1``, so a JSON body of ``{"tenant_id": true}``
      would resolve to tenant 1.
    * a non-integral ``float`` -- ``int(1.9) == 1``, so ``{"tenant_id": 1.9}``
      would silently truncate onto tenant 1.

    Neither can cross a tenant boundary (the result is still compared like any
    other value), but "acts on a tenant the request did not ask for" is the
    same failure mode that makes an unusable id a 400 rather than a None.
    """
    if value in (None, "") or isinstance(value, bool):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    try:
        tenant_id = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return tenant_id if tenant_id > 0 else None


def resolve_tenant_scope() -> tuple[int | None, bool]:
    """Return ``(tenant_id, is_admin)`` for the current request.

    Mirrors the workspace pattern (``_tenant_scope_required`` /
    ``_session_lookup_tenant_id`` in ``app/routes/workspace.py``): admins
    keep global scope (``tenant_id`` may be ``None``), while non-admins are
    tenant-scoped to their resolved ``tenant_id``.

    This helper is side-effect free; callers decide what to do when a
    non-admin has no tenant (the route layer denies with 403, see
    :func:`require_tenant_scope`).

    Issue #2286: Accept legacy 'admin' role alongside 'platform_admin' for
    backward compatibility.
    """
    user = getattr(g, "user", None) or {}
    is_admin = User.is_admin_role(user.get("role"))
    tenant_id = _normalize_user_tenant_id(user.get("tenant_id"))
    return tenant_id, is_admin


def require_tenant_scope() -> tuple[int | None, tuple[Response, int] | None]:
    """Resolve the request's tenant scope, denying non-admins without one.

    Returns ``(tenant_id, None)`` when the caller may proceed:

    * admins -> ``tenant_id`` is ``None`` (global scope preserved);
    * tenant-scoped non-admins -> their resolved ``tenant_id``.

    Returns ``(None, error_response)`` for a non-admin user with no
    resolvable tenant — the caller must ``return`` the error response to
    fail closed instead of passing ``None`` to the repository layer (which
    would otherwise be treated as a wildcard/global filter and leak
    cross-tenant data, see Issue #1775).
    """
    tenant_id, is_admin = resolve_tenant_scope()
    if is_admin:
        return None, None
    if tenant_id is None:
        return None, (jsonify({"error": "Tenant scope required"}), 403)
    return tenant_id, None


# ── Platform Admin and Tenant Admin Decorators (Issue #2179) ───────────────


def _extract_target_tenant_id() -> int | None:
    """
    Extract target tenant ID from request for permission validation.

    Priority: URL path parameter > Request body > Query parameter

    Validates consistency across sources and fails closed if inconsistent.

    Returns:
        int | None: Target tenant ID or None if cannot determine

    Issue #2511: Only read request body for methods that have body (POST/PUT/PATCH).
    """
    target_tenant_id = None
    sources = []

    # 1. URL path parameter (e.g., /api/tenants/123/settings)
    if request.view_args and "tenant_id" in request.view_args:
        target_tenant_id = request.view_args["tenant_id"]
        sources.append(("url", target_tenant_id))

    # 2. Request body (POST/PUT/PATCH only)
    # Issue #2511: Only read body for methods that have body to avoid BadRequest on GET
    if request.method in ("POST", "PUT", "PATCH") and request.is_json:
        body = request.get_json(silent=True)
        if isinstance(body, dict):
            body_tenant_id = body.get("tenant_id")
            if body_tenant_id is not None:
                try:
                    sources.append(("body", int(body_tenant_id)))
                    if target_tenant_id is None:
                        target_tenant_id = int(body_tenant_id)
                except (TypeError, ValueError):
                    pass

    # 3. Query parameter
    query_tenant_id = request.args.get("tenant_id", type=int)
    if query_tenant_id is not None:
        sources.append(("query", query_tenant_id))
        if target_tenant_id is None:
            target_tenant_id = query_tenant_id

    # Validate consistency
    if len(sources) > 1:
        values = {v for _, v in sources}
        if len(values) > 1:
            logger.warning("Tenant ID sources inconsistent: %s, rejecting request", sources)
            return None  # Fail closed

    return target_tenant_id


def platform_admin_required(f=None):
    """
    Decorator: require platform admin role.

    Behavior depends on OPENACE_PLATFORM_ADMIN_STRICT_MODE feature flag:
    - strict=True: Only accepts role='platform_admin'
    - strict=False: Accepts role='platform_admin' or 'admin' (legacy)

    Audit logging:
    - Logs legacy admin acceptance with deprecation warning (non-strict mode)
    - Logs all cross-tenant operations by platform admin

    Failure responses:
    - 401: Not authenticated
    - 403: Not a platform admin

    Issue #2179: Platform admin can manage all tenants
    Issue #2332: Hardened decorator with strict mode support
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # First try session token from cookie/header only
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            # Authorization check with strict mode support
            from app.auth.permissions import get_cached_strict_mode, is_platform_admin_role

            user_role = user.get("role")

            # Check platform admin role using centralized utility
            if not is_platform_admin_role(user_role):
                return jsonify({"error": "Platform admin access required"}), 403

            # Log deprecation warning for legacy admin usage (non-strict mode only)
            if user_role == "admin" and not get_cached_strict_mode():
                logger.warning(
                    "DEPRECATION: Legacy admin role accepted for user %s at %s. "
                    "This will be rejected in strict mode. "
                    "Set OPENACE_PLATFORM_ADMIN_STRICT_MODE=true to enable strict mode.",
                    user.get("id"),
                    request.path,
                )

            g.user = user
            g.user_id = user.get("id")
            g.user_role = user_role
            g.tenant_id = user.get("tenant_id")

            password_change_response = enforce_password_change_requirement(user)
            if password_change_response is not None:
                return password_change_response

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def tenant_admin_required(f=None):
    """
    Decorator: require tenant admin role with matching tenant.

    Validation rules:
    1. User is authenticated
    2. User role is 'tenant_admin'
    3. User has a non-null tenant_id
    4. Target tenant_id from URL matches user's tenant_id

    Target tenant ID extraction:
    1. URL path parameter (preferred)
    2. Request body (for POST/PUT)
    3. Query parameter

    Failure responses:
    - 401: Not authenticated
    - 403: Not a tenant admin, tenant_id missing, or cross-tenant access

    Issue #2179: Tenant admin can only manage own tenant
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # First try session token from cookie/header only
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            # Check tenant admin role
            if user.get("role") != "tenant_admin":
                return jsonify({"error": "Tenant admin access required"}), 403

            # Check user has tenant_id
            user_tenant_id = user.get("tenant_id")
            if user_tenant_id is None:
                return jsonify({"error": "Tenant admin must have tenant_id"}), 403

            # Extract and validate target tenant_id
            target_tenant_id = _extract_target_tenant_id()
            if target_tenant_id is None:
                return jsonify({"error": "Cannot determine target tenant"}), 400

            # Check tenant boundary
            if user_tenant_id != target_tenant_id:
                return jsonify({"error": "Cross-tenant access denied"}), 403

            g.user = user
            g.user_id = user.get("id")
            g.user_role = user.get("role")
            g.tenant_id = user_tenant_id

            password_change_response = enforce_password_change_requirement(user)
            if password_change_response is not None:
                return password_change_response

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def same_tenant_or_platform_admin(f=None):
    """
    Decorator: same tenant or platform admin can access.

    Validation rules:
    1. User is authenticated
    2. If platform_admin (per strict mode): allow (log cross-tenant operation)
    3. If tenant_admin: verify tenant_id matches
    4. Other roles: deny

    Audit logging:
    - Platform admin cross-tenant operations are logged
    - Log contains: actor, actor_tenant, target_tenant, action, result

    Failure responses:
    - 401: Not authenticated
    - 403: Not authorized or cross-tenant access denied

    Issue #2179: Support both platform admin and tenant admin scenarios
    Issue #2332: Use strict mode for platform admin checking
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # First try session token from cookie/header only
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            user_role = user.get("role")
            user_tenant_id = user.get("tenant_id")
            user_id = user.get("id")

            # Check platform admin role using centralized utility
            from app.auth.permissions import get_cached_strict_mode, is_platform_admin_role

            # Platform admin: allow with audit logging
            if is_platform_admin_role(user_role):
                # Log deprecation warning for legacy admin (non-strict mode only)
                if user_role == "admin" and not get_cached_strict_mode():
                    logger.warning(
                        "DEPRECATION: Legacy admin role accepted for user %s at %s. "
                        "This will be rejected in strict mode.",
                        user.get("id"),
                        request.path,
                    )

                g.user = user
                g.user_id = user_id
                g.user_role = user_role
                g.tenant_id = user_tenant_id

                # Log cross-tenant operations
                target_tenant_id = _extract_target_tenant_id()
                if target_tenant_id is not None and user_tenant_id != target_tenant_id:
                    # 类型断言：user_id 在此处必定存在且为 int
                    if user_id is None:
                        return jsonify({"error": "User ID missing"}), 401
                    if not isinstance(user_id, int):
                        return jsonify({"error": "Invalid user ID type"}), 401

                    _log_cross_tenant_operation(
                        actor_user_id=user_id,
                        actor_tenant_id=user_tenant_id,
                        target_tenant_id=target_tenant_id,
                        action=f"{request.method} {request.path}",
                    )

                password_change_response = enforce_password_change_requirement(user)
                if password_change_response is not None:
                    return password_change_response

                return func(*args, **kwargs)

            # Tenant admin: verify tenant boundary
            if user_role == "tenant_admin":
                if user_tenant_id is None:
                    return jsonify({"error": "Tenant admin must have tenant_id"}), 403

                target_tenant_id = _extract_target_tenant_id()
                if target_tenant_id is None:
                    return jsonify({"error": "Cannot determine target tenant"}), 400

                if user_tenant_id != target_tenant_id:
                    return jsonify({"error": "Cross-tenant access denied"}), 403

                g.user = user
                g.user_id = user.get("id")
                g.user_role = user_role
                g.tenant_id = user_tenant_id

                password_change_response = enforce_password_change_requirement(user)
                if password_change_response is not None:
                    return password_change_response

                return func(*args, **kwargs)

            # Other roles: deny
            return jsonify({"error": "Admin access required"}), 403

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def any_admin_required(f=None):
    """
    Decorator: require any admin role (platform_admin, tenant_admin, or legacy admin).

    Use this for non-cross-tenant operations where any admin level is acceptable.
    This is the explicit name to distinguish from platform_admin_required.

    Examples:
    - User management within own tenant
    - System configuration (if tenant-neutral)
    - Audit log access (filtered by tenant scope)

    Issue #2332: Explicit decorator to distinguish from platform_admin_required.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # First try session token from cookie/header only
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            # Check for any admin role
            from app.auth.permissions import is_any_admin_role

            user_role = user.get("role")
            if not is_any_admin_role(user_role):
                return jsonify({"error": "Admin access required"}), 403

            g.user = user
            g.user_id = user.get("id")
            g.user_role = user_role
            g.tenant_id = user.get("tenant_id")

            password_change_response = enforce_password_change_requirement(user)
            if password_change_response is not None:
                return password_change_response

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


# ── Tenant Member Decorator (Issue #3082) ────────────────────────────────


# 租户成员角色定义（独立于 is_any_admin_role）
TENANT_MEMBER_ROLES = ("admin", "platform_admin", "tenant_admin", "manager")


def tenant_member_required(f=None):
    """
    Decorator: require tenant member role.

    Accepts roles:
    - admin / platform_admin: global scope
    - tenant_admin: tenant scope
    - manager: tenant scope (read-only for alerts)

    Difference from any_admin_required:
    - any_admin_required: accepts admin roles only (admin, platform_admin, tenant_admin)
    - tenant_member_required: accepts admin roles + manager role

    Issue #3082: Allow Manager role to access tenant-scoped alert endpoints.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # First try session token from cookie/header only
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            user_role = user.get("role")

            # Check for tenant member role using independent constant
            if user_role not in TENANT_MEMBER_ROLES:
                return jsonify({"error": "Tenant member access required"}), 403

            g.user = user
            g.user_id = user.get("id")
            g.user_role = user_role
            g.tenant_id = user.get("tenant_id")

            password_change_response = enforce_password_change_requirement(user)
            if password_change_response is not None:
                return password_change_response

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def _log_cross_tenant_operation(
    actor_user_id: int,
    actor_tenant_id: int | None,
    target_tenant_id: int | None,
    action: str,
) -> None:
    """
    Log platform admin cross-tenant or global operation for audit.

    Args:
        actor_user_id: Platform admin user ID
        actor_tenant_id: Platform admin's tenant ID (can be None)
        target_tenant_id: Target tenant ID being accessed, or None for global operations
        action: The action being performed (e.g., "GET /api/tenants/123")

    Issue #2179: Audit logging for cross-tenant operations
    Issue #2821: Extended to support global operations (target_tenant_id=None)
    """
    try:
        from flask import request

        from app.modules.governance.audit_logger import AuditAction, AuditLogger

        audit_logger = AuditLogger()

        # Map HTTP method to audit action
        method_action_map = {
            "GET": AuditAction.ADMIN_CROSS_TENANT_ACCESS,
            "PUT": AuditAction.ADMIN_CROSS_TENANT_ACCESS,
            "POST": AuditAction.ADMIN_CROSS_TENANT_ACCESS,
            "DELETE": AuditAction.ADMIN_CROSS_TENANT_ACCESS,
        }

        audit_action = method_action_map.get(request.method, AuditAction.ADMIN_CROSS_TENANT_ACCESS)

        # Issue #2821: 区分跨租户操作和全局操作
        resource_type = "tenant" if target_tenant_id is not None else "global"
        resource_id = str(target_tenant_id) if target_tenant_id is not None else "global"

        audit_logger.log_action(
            audit_action,
            user_id=actor_user_id,
            severity="info",
            resource_type=resource_type,
            resource_id=resource_id,
            tenant_id=target_tenant_id,
            details={
                "actor_tenant_id": actor_tenant_id,
                "target_tenant_id": target_tenant_id,
                "action": action,
                "request_method": request.method,
                "request_path": request.path,
            },
        )

        # Issue #2821: 日志消息区分跨租户操作和全局操作
        if target_tenant_id is not None:
            logger.info(
                f"Platform admin {actor_user_id} (tenant: {actor_tenant_id}) "
                f"accessed tenant {target_tenant_id}: {action}"
            )
        else:
            logger.info(
                f"Platform admin {actor_user_id} (tenant: {actor_tenant_id}) "
                f"performed global operation: {action}"
            )
    except Exception as e:
        logger.warning(f"Failed to log cross-tenant operation: {e}")


# ── Tenant boundary for admin endpoints that target a specific user ───────
#
# admin_required authenticates admin/platform_admin/tenant_admin and sets
# g.tenant_id, but it does NOT compare that tenant against the tenant of the
# resource being operated on. On endpoints keyed by a user id that gap is a
# cross-tenant account takeover: any tenant admin could reset any user's
# password -- including a platform admin's -- and read the new password out of
# the response. The helpers below close that gap without requiring all 90+
# admin_required call sites to migrate to the tenant-aware decorators at once.


def resolve_admin_tenant_scope() -> tuple[int | None, tuple[Response, int] | None]:
    """Return the tenant an already-authenticated admin may act within.

    Must run behind an admin decorator (``g.user`` populated).

    Returns:
        ``(None, None)``  -- platform admin; global scope, no confinement.
        ``(tid, None)``   -- tenant-scoped admin, confined to ``tid``.
        ``(None, resp)``  -- deny; caller must return ``resp``.

    Unlike :func:`resolve_tenant_scope`, a tenant-scoped admin with no usable
    ``tenant_id`` is denied rather than silently handed global scope.
    """
    from app.auth.permissions import is_platform_admin_role

    user = getattr(g, "user", None) or {}
    role = user.get("role")

    if is_platform_admin_role(role):
        return None, None

    tenant_id = _normalize_user_tenant_id(user.get("tenant_id"))
    if tenant_id is None:
        # tenant_admin without a tenant, or a non-admin role that reached here.
        # Either way there is no scope to confine to, so fail closed.
        return None, (jsonify({"error": "Tenant scope required"}), 403)
    return tenant_id, None


def _load_target_user(user_id: int) -> dict | None:
    """Fetch the user an admin endpoint is about to act on.

    Single choke point so the boundary check and any future caller agree on
    where target-user data comes from. Raises whatever the repository raises;
    callers decide whether that is fatal (see ``same_tenant_user_required``).
    """
    from app.repositories.user_repo import UserRepository

    return UserRepository().get_user_by_id(user_id)


def _audit_cross_tenant_user_access(target_user: dict | None) -> None:
    """Record a platform admin reaching into another tenant's user.

    No-op when the target is in the actor's own tenant, has no tenant, or
    could not be resolved.
    """
    if not target_user:
        return

    target_tenant_id = _normalize_user_tenant_id(target_user.get("tenant_id"))
    if target_tenant_id is None:
        return

    actor_id = getattr(g, "user_id", None)
    if not isinstance(actor_id, int):
        return

    own_tenant_id = _normalize_user_tenant_id((getattr(g, "user", None) or {}).get("tenant_id"))
    if target_tenant_id == own_tenant_id:
        return

    _log_cross_tenant_operation(
        actor_user_id=actor_id,
        actor_tenant_id=own_tenant_id,
        target_tenant_id=target_tenant_id,
        action=f"{request.method} {request.path}",
    )


def enforce_target_user_tenant(target_user: dict | None) -> tuple[Response, int] | None:
    """Deny when the current admin may not operate on ``target_user``.

    Returns ``None`` when the request may proceed, otherwise the error
    response the caller must return.

    * Platform admin: always allowed; a cross-tenant target is audit-logged.
    * Tenant-scoped admin: allowed only when the target user carries the same
      ``tenant_id`` AND is not itself a platform-level account.

      A target with ``tenant_id IS NULL`` is denied. NULL here does not mean
      "platform-level" -- ``users.tenant_id`` is simply nullable and rows
      predating the tenant model still have it unset (``api_update_user``
      expects such rows to exist). Denying is a deliberate behavior change:
      those users become unmanageable by tenant admins until someone assigns
      them a tenant. The alternative -- treating NULL as "matches anything" --
      is the wildcard bug this whole guard exists to prevent.
    * ``target_user is None``: allowed through, so the endpoint keeps emitting
      its own 404/500 for a missing user. Callers that act on the raw id
      without a not-found branch must deny instead -- see
      :func:`same_tenant_user_required`, which does.
    """
    from app.auth.permissions import is_platform_level_role

    actor_tenant_id, denial = resolve_admin_tenant_scope()
    if denial is not None:
        return denial

    if target_user is None:
        return None

    target_tenant_id = _normalize_user_tenant_id(target_user.get("tenant_id"))

    if actor_tenant_id is None:
        # Platform admin: permitted, but record the boundary crossing.
        _audit_cross_tenant_user_access(target_user)
        return None

    # Vertical check, not just horizontal. Sharing a tenant does NOT make a
    # platform admin a legitimate target for a tenant admin: platform accounts
    # reach every tenant, so taking one over escapes the boundary entirely.
    #
    # This is reachable by design rather than by accident -- api_create_user
    # rejects a missing tenant_id (400), so every platform admin minted through
    # the admin API necessarily carries some tenant, and the schema only
    # constrains tenant_admin to have one (chk_2332_tenant_admin_requires_tenant).
    # Without this branch a tenant admin could reset the password of a
    # platform_admin filed under its own tenant and read it from the response.
    if is_platform_level_role(target_user.get("role")):
        logger.warning(
            "Tenant admin denied operation on platform-level account: "
            "actor=%s actor_tenant=%s target=%s target_role=%s path=%s",
            getattr(g, "user_id", None),
            actor_tenant_id,
            target_user.get("id"),
            target_user.get("role"),
            request.path,
        )
        return jsonify({"error": "Cross-tenant access denied"}), 403

    if target_tenant_id is None or target_tenant_id != actor_tenant_id:
        logger.warning(
            "Cross-tenant user operation denied: actor=%s actor_tenant=%s "
            "target_tenant=%s path=%s",
            getattr(g, "user_id", None),
            actor_tenant_id,
            target_tenant_id,
            request.path,
        )
        return jsonify({"error": "Cross-tenant access denied"}), 403

    return None


def same_tenant_user_required(f=None, *, arg: str = "user_id"):
    """Confine a user-targeted admin endpoint to the caller's tenant.

    Stack this *below* the authenticating decorator so ``g.user`` is set::

        @admin_bp.route("/admin/users/<int:user_id>/reset-password", ...)
        @admin_required
        @same_tenant_user_required
        def api_reset_user_password(user_id): ...

    A platform admin costs no extra query: there is no boundary to check, so
    the target is only fetched to name the tenant in the audit entry, and that
    fetch is best-effort. A tenant-scoped admin does pay one lookup, and there
    the lookup is load-bearing -- if it fails, the request is denied.

    Args:
        f: the view function, when applied bare as ``@same_tenant_user_required``.
        arg: name of the view argument holding the target user id.
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            actor_tenant_id, denial = resolve_admin_tenant_scope()
            if denial is not None:
                return denial

            raw_target_id = kwargs.get(arg)
            try:
                target_user_id: int | None = int(raw_target_id)  # type: ignore[arg-type]
            except (TypeError, ValueError):
                target_user_id = None

            if actor_tenant_id is None:
                # Platform admin. There is no boundary to enforce, so the
                # lookup here exists only to name the target tenant in the
                # cross-tenant audit entry. Keep it strictly best-effort: a
                # repository failure must not turn a permitted request into a
                # 500, and the endpoint writes its own audit record either way.
                if target_user_id is not None:
                    try:
                        target_user = _load_target_user(target_user_id)
                    except Exception as exc:  # pragma: no cover - defensive
                        logger.warning(
                            "Cross-tenant audit lookup failed for user %s at %s: %s",
                            target_user_id,
                            request.path,
                            exc,
                        )
                    else:
                        _audit_cross_tenant_user_access(target_user)
                return func(*args, **kwargs)

            # Tenant-scoped admin. Here the lookup gates access, so it is not
            # optional: if the target's tenant cannot be established the
            # request is denied rather than allowed or 500'd.
            if target_user_id is None:
                logger.warning(
                    "Tenant boundary check has no usable %s view arg at %s (got %r)",
                    arg,
                    request.path,
                    raw_target_id,
                )
                return jsonify({"error": "Cross-tenant access denied"}), 403

            try:
                target_user = _load_target_user(target_user_id)
            except Exception as exc:
                logger.warning(
                    "Tenant boundary check could not resolve user %s at %s: %s",
                    target_user_id,
                    request.path,
                    exc,
                )
                return jsonify({"error": "Cross-tenant access denied"}), 403

            if target_user is None:
                # Deny rather than fall through to the view's own 404. Two
                # reasons: api_update_user / api_delete_user act on the raw
                # user_id without a not-found branch, so any divergence between
                # this lookup and theirs would be a fail-open; and a 403 gives
                # a tenant admin no oracle for whether an id exists elsewhere.
                logger.warning(
                    "Tenant boundary check found no user %s at %s", target_user_id, request.path
                )
                return jsonify({"error": "Cross-tenant access denied"}), 403

            denial = enforce_target_user_tenant(target_user)
            if denial is not None:
                return denial

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator


def enforce_requested_tenant_scope(
    requested_tenant_id: object,
) -> tuple[int | None, tuple[Response, int] | None]:
    """Resolve the tenant filter an admin endpoint should actually apply.

    For list/create endpoints that take ``tenant_id`` from the request rather
    than from a resource. Returns ``(effective_tenant_id, None)`` on success:

    * Platform admin -> whatever was requested (``None`` means all tenants).
    * Tenant-scoped admin -> their own tenant. Asking for a different tenant
      is denied instead of silently rewritten, so a caller never believes it
      read another tenant's data.

    A value that was supplied but cannot be read as a tenant id (``0``, ``-1``,
    ``""``, ``"abc"``) is rejected with 400 rather than normalized to ``None``.
    Collapsing it to ``None`` would make it indistinguishable from "no tenant
    requested", which for a tenant-scoped admin silently rewrites the request
    to their own tenant and for a platform admin silently widens it to all
    tenants -- in both cases acting on something the caller did not ask for.
    """
    actor_tenant_id, denial = resolve_admin_tenant_scope()
    if denial is not None:
        return None, denial

    requested = _normalize_user_tenant_id(requested_tenant_id)
    if requested_tenant_id is not None and requested is None:
        logger.warning(
            "Unusable tenant_id %r from actor=%s at %s",
            requested_tenant_id,
            getattr(g, "user_id", None),
            request.path,
        )
        return None, (jsonify({"error": "Invalid tenant_id"}), 400)

    if actor_tenant_id is None:
        return requested, None

    if requested is not None and requested != actor_tenant_id:
        logger.warning(
            "Cross-tenant scope denied: actor=%s actor_tenant=%s requested_tenant=%s path=%s",
            getattr(g, "user_id", None),
            actor_tenant_id,
            requested,
            request.path,
        )
        return None, (jsonify({"error": "Cross-tenant access denied"}), 403)

    return actor_tenant_id, None


def _audit_cross_tenant_resource_access(target_tenant_id: int | None) -> None:
    """Record a platform admin reaching into another tenant's non-user resource.

    The user-targeted counterpart is :func:`_audit_cross_tenant_user_access`;
    this one takes the resource's owning tenant directly because policy rules,
    compliance reports and the like are not users. No-op when the resource has
    no tenant (global), belongs to the actor's own tenant, or the actor id is
    not resolvable.
    """
    if target_tenant_id is None:
        return

    actor_id = getattr(g, "user_id", None)
    if not isinstance(actor_id, int):
        return

    own_tenant_id = _normalize_user_tenant_id((getattr(g, "user", None) or {}).get("tenant_id"))
    if target_tenant_id == own_tenant_id:
        return

    _log_cross_tenant_operation(
        actor_user_id=actor_id,
        actor_tenant_id=own_tenant_id,
        target_tenant_id=target_tenant_id,
        action=f"{request.method} {request.path}",
    )


def enforce_resource_tenant_scope(resource_tenant_id: object) -> tuple[Response, int] | None:
    """Deny when the current admin may not act on a resource owned by ``resource_tenant_id``.

    For non-user resources reached by their own id (a policy rule by ``rule_id``
    or ``rule_key``, a compliance report by ``report_id``) whose owning/scope
    tenant is read from the repository first. Returns ``None`` to proceed,
    otherwise the error response the caller must return.

    Distinct from :func:`enforce_requested_tenant_scope`. There a ``None``
    ``tenant_id`` means "no filter requested" and is widened to the caller's own
    tenant; here a ``None`` means the *resource itself* is global/unscoped, and a
    tenant-scoped admin must be **denied** rather than silently rescoped --
    otherwise a tenant admin could edit a rule that governs every tenant (or
    have a global rule quietly rewritten under its own tenant). This mirrors the
    tenant half of :func:`enforce_target_user_tenant`, which denies a
    ``tenant_id IS NULL`` target for the same reason.

    * Platform admin: always allowed; a cross-tenant target is audit-logged.
    * Tenant-scoped admin: allowed only when ``resource_tenant_id`` equals the
      caller's tenant. A ``None`` (global) or mismatched tenant is denied.

    There is no vertical (role) check here as there is for users: these
    resources carry no role, so taking one over grants no account privileges.
    Callers that cannot resolve the resource should pass ``None`` so a tenant
    admin is denied (fail closed) and given no existence oracle.
    """
    actor_tenant_id, denial = resolve_admin_tenant_scope()
    if denial is not None:
        return denial

    target_tenant_id = _normalize_user_tenant_id(resource_tenant_id)

    if actor_tenant_id is None:
        # Platform admin: permitted, but record the boundary crossing.
        _audit_cross_tenant_resource_access(target_tenant_id)
        return None

    if target_tenant_id is None or target_tenant_id != actor_tenant_id:
        logger.warning(
            "Cross-tenant resource operation denied: actor=%s actor_tenant=%s "
            "target_tenant=%s path=%s",
            getattr(g, "user_id", None),
            actor_tenant_id,
            target_tenant_id,
            request.path,
        )
        return jsonify({"error": "Cross-tenant access denied"}), 403

    return None


# ── ActorScope and Tenant Authorization (Issue #2327) ─────────────────────


@dataclass(frozen=True)
class ActorScope:
    """
    已验证的 actor 授权上下文（不可变对象）。

    Issue #2327: 为 API Key 管理建立集中式 tenant scope 授权原语。

    Attributes:
        user_id: 用户 ID（必须为正整数）
        role: 用户角色（admin, platform_admin, tenant_admin）
        actor_tenant_id: actor 所属的租户 ID（可能为 None）
        target_tenant_id: 目标租户 ID（必须为正整数）
        is_cross_tenant: 是否跨租户操作
        request_id: 请求 ID（用于审计追踪）
    """

    user_id: int
    role: str
    actor_tenant_id: int | None
    target_tenant_id: int
    is_cross_tenant: bool
    request_id: str | None

    def validate_for_read(self) -> None:
        """验证是否允许读操作"""
        self._validate_common()

    def validate_for_write(self) -> None:
        """验证是否允许写操作"""
        self._validate_common()
        # 写操作额外检查
        if self.target_tenant_id <= 0:
            raise ValueError(f"Invalid target_tenant_id for write: {self.target_tenant_id}")

    def _validate_common(self) -> None:
        """通用验证"""
        if self.user_id <= 0:
            raise ValueError(f"Invalid user_id: {self.user_id}")
        if not self.role or self.role not in ("admin", "platform_admin", "tenant_admin"):
            raise ValueError(f"Invalid role: {self.role}")
        if self.target_tenant_id <= 0:
            raise ValueError(f"Invalid target_tenant_id: {self.target_tenant_id}")

    @classmethod
    def from_actor_and_target(
        cls,
        actor: dict,
        target_tenant_id: int,
        request_id: str | None = None,
    ) -> ActorScope:
        """
        工厂方法：从 actor dict 和目标租户构造 ActorScope。

        Args:
            actor: 当前用户信息字典（包含 id, role, tenant_id）
            target_tenant_id: 目标租户 ID
            request_id: 请求 ID（用于审计追踪）

        Returns:
            构造好的 ActorScope 对象

        Raises:
            ValueError: 如果 actor 信息无效
        """
        user_id = actor.get("id")
        role = actor.get("role")
        actor_tenant_id = actor.get("tenant_id")

        # 基础验证
        if not user_id or user_id <= 0:
            raise ValueError(f"Invalid actor user_id: {user_id}")
        if not role:
            raise ValueError("Actor role is required")

        is_cross_tenant = actor_tenant_id is not None and target_tenant_id != actor_tenant_id

        return cls(
            user_id=user_id,
            role=role,
            actor_tenant_id=actor_tenant_id,
            target_tenant_id=target_tenant_id,
            is_cross_tenant=is_cross_tenant,
            request_id=request_id,
        )


def resolve_authorized_target_tenant(
    actor: dict,
    requested_tenant_id: int | None,
    enforce_boundary: bool = True,
) -> tuple[int | None, str | None]:
    """
    解析并验证授权的目标租户 ID。

    Issue #2327: 建立统一、fail-closed 的 API Key actor/target tenant 授权模型。

    授权规则：
    1. tenant_admin:
       - 强制租户边界：忽略 requested_tenant_id，始终使用 actor.tenant_id
       - 如果 requested_tenant_id 与 actor.tenant_id 不同，返回 403 错误消息
       - 如果 actor.tenant_id 为 None，返回错误（tenant_admin 必须有 tenant）

    2. platform_admin / legacy admin:
       - 必须显式提供 requested_tenant_id（fail closed）
       - 验证 requested_tenant_id 为正整数
       - 返回 requested_tenant_id 用于后续操作

    3. 其他角色：
       - 返回错误（无权限）

    Args:
        actor: 当前用户信息字典（包含 id, role, tenant_id）
        requested_tenant_id: 请求中指定的 tenant_id（可能为 None）
        enforce_boundary: 是否强制租户边界（tenant_admin 必须匹配）

    Returns:
        (target_tenant_id, error_message):
        - 成功：(目标租户 ID, None)
        - 失败：(None, 错误消息)
    """
    role = actor.get("role")

    # 验证角色是否为管理员
    if role not in ("admin", "platform_admin", "tenant_admin"):
        return None, "Admin access required"

    # tenant_admin: 强制租户边界
    if role == "tenant_admin":
        actor_tenant_id = actor.get("tenant_id")

        # tenant_admin 必须有 tenant_id
        if actor_tenant_id is None:
            return None, "Tenant admin must have tenant_id"

        # 如果客户端提供了 tenant_id，检查是否匹配
        if requested_tenant_id is not None:
            if enforce_boundary and requested_tenant_id != actor_tenant_id:
                return None, "Cross-tenant access denied"

        # 始终使用 actor 的 tenant_id
        return actor_tenant_id, None

    # platform_admin / legacy admin: 必须显式提供 tenant_id
    # Issue #2327: fail closed - 不允许无边界平台权限
    if requested_tenant_id is None:
        return None, "Target tenant_id is required"

    # 验证 tenant_id 为正整数
    try:
        requested_tenant_id = int(requested_tenant_id)
        if requested_tenant_id <= 0:
            return None, "Invalid tenant_id"
    except (TypeError, ValueError):
        return None, "Invalid tenant_id"

    return requested_tenant_id, None


def require_actor_scope(require_write: bool = True):
    """
    装饰器：验证 Service 方法接收有效的 ActorScope。

    Issue #2327: Service/Repository 层写操作必须接收已经验证的 actor scope。

    Args:
        require_write: 是否要求写权限验证（默认 True）

    Usage:
        @require_actor_scope()
        def store_api_key(self, scope: ActorScope, ...):
            ...

        @require_actor_scope(require_write=False)
        def list_api_keys(self, scope: ActorScope):
            ...

    强制机制：
    - 类型检查：确保参数是 ActorScope 类型
    - 自动验证：调用方法前自动执行验证
    - 清晰错误：提供明确的错误消息
    """

    def decorator(func):
        @wraps(func)
        def wrapper(self, scope: ActorScope, *args, **kwargs):
            if not isinstance(scope, ActorScope):
                raise TypeError(
                    f"Service method {func.__name__} must receive ActorScope, "
                    f"got {type(scope).__name__}"
                )

            # 执行验证
            if require_write:
                scope.validate_for_write()
            else:
                scope.validate_for_read()

            return func(self, scope, *args, **kwargs)

        return wrapper

    return decorator


def api_key_admin_required(f=None):
    """
    装饰器：API Key 管理专用授权。

    Issue #2327: 建立统一、fail-closed 的 API Key actor/target tenant 授权模型。

    封装：
    1. 身份认证（复用 _extract_session_token）
    2. 角色检查（admin/platform_admin/tenant_admin）
    3. tenant scope 授权（调用 resolve_authorized_target_tenant）
    4. 设置 g.target_tenant_id 和 g.actor_scope
    5. 跨租户审计（platform admin 场景）

    错误响应：
    - 401: 未认证
    - 403: 无权限或跨租户访问被拒绝
    - 400: tenant_id 缺失或无效
    """

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            # 1. 身份认证（复用 admin_required 的逻辑）
            token = _extract_session_token()
            if not token:
                return jsonify({"error": "Authentication required"}), 401

            user_or_error = _load_user_from_token(token)
            if isinstance(user_or_error, tuple):
                status, message = user_or_error
                return jsonify({"error": message}), status, {"Retry-After": "5"}
            if not user_or_error:
                return jsonify({"error": "Invalid or expired session"}), 401
            user = user_or_error

            user_role = user.get("role")
            if user_role not in ("admin", "platform_admin", "tenant_admin"):
                return jsonify({"error": "Admin access required"}), 403

            # 2. 提取请求中的 tenant_id
            # Issue #2327: 请求 tenant_id 是"目标选择"而非"授权凭据"
            # Issue #2511: 只在 POST/PUT/PATCH 方法时读取 body，避免 GET 请求解析空 body 失败
            requested_tenant_id = None

            # 从 URL path 参数提取（如 /api/api-keys/<key_id> 不需要 tenant_id in path）
            # 从 request body 提取（POST/PUT/PATCH only）
            if request.method in ("POST", "PUT", "PATCH") and request.is_json:
                body = request.get_json(silent=True)
                if isinstance(body, dict):
                    body_tenant_id = body.get("tenant_id")
                    if body_tenant_id is not None:
                        try:
                            requested_tenant_id = int(body_tenant_id)
                        except (TypeError, ValueError):
                            return jsonify({"error": "Invalid tenant_id in request body"}), 400

            # 从 query parameter 提取（GET）
            if requested_tenant_id is None:
                query_tenant_id = request.args.get("tenant_id", type=int)
                if query_tenant_id is not None:
                    requested_tenant_id = query_tenant_id

            # 3. tenant scope 授权
            target_tenant_id, error_message = resolve_authorized_target_tenant(
                user, requested_tenant_id, enforce_boundary=True
            )

            if error_message:
                # 根据错误类型返回不同的状态码
                if "required" in error_message.lower():
                    return jsonify({"error": error_message}), 400
                elif "denied" in error_message.lower():
                    return jsonify({"error": error_message}), 403
                else:
                    return jsonify({"error": error_message}), 400

            # 4. 创建 ActorScope 并设置到 Flask g
            # assert target_tenant_id is not None: resolve_authorized_target_tenant 在错误时会提前返回
            assert (
                target_tenant_id is not None
            ), "target_tenant_id must not be None after authorization"
            request_id = str(uuid.uuid4())
            actor_scope = ActorScope.from_actor_and_target(
                actor=user,
                target_tenant_id=target_tenant_id,
                request_id=request_id,
            )

            g.user = user
            g.user_id = user.get("id")
            g.user_role = user_role
            g.tenant_id = user.get("tenant_id")
            g.target_tenant_id = target_tenant_id
            g.actor_scope = actor_scope

            # 5. 跨租户审计（platform admin 场景）
            if actor_scope.is_cross_tenant:
                try:
                    _log_cross_tenant_operation(
                        actor_user_id=actor_scope.user_id,
                        actor_tenant_id=actor_scope.actor_tenant_id,
                        target_tenant_id=actor_scope.target_tenant_id,
                        action=f"{request.method} {request.path}",
                    )
                except Exception as e:
                    logger.warning(f"Failed to log cross-tenant operation: {e}")
                    # 不因审计失败而阻止业务操作

            return func(*args, **kwargs)

        return wrapper

    if f is not None:
        return decorator(f)
    return decorator
