"""
Open ACE - Auth Routes

API routes for authentication operations.
"""

import logging
import os
import uuid
from datetime import datetime, timezone
from typing import cast

import bcrypt
import filetype
from flask import Blueprint, g, jsonify, make_response, request

from app.auth.decorators import auth_required, public_endpoint
from app.modules.governance.audit_logger import AuditAction, AuditLogger
from app.repositories.user_repo import UserRepository
from app.services.auth_service import (
    AuthService,
    ChangePasswordError,
    _check_change_password_lockout,
    _check_login_lockout_with_ip,
    _clear_change_password_failures,
    _clear_failed_logins,
    _get_client_ip,
    _get_session_timeout_hours,
    _record_change_password_failure,
    _record_failed_login,
    _record_ip_login_failure,
)

ALLOWED_EXTENSIONS = {"jpg", "jpeg", "png", "gif", "webp"}
ALLOWED_MIME_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
MAX_FILE_SIZE = 2 * 1024 * 1024  # 2MB

logger = logging.getLogger(__name__)

auth_bp = Blueprint("auth", __name__)
auth_service = AuthService()
user_repo = UserRepository()
audit_logger = AuditLogger()


def _validate_avatar_url(user_id: int, avatar_url: str | None) -> str | None:
    """Return the avatar URL only if the file exists on disk.

    This is a read-only check — it does NOT mutate the database.
    DB cleanup only happens in explicit write paths
    (upload/delete avatar endpoints) so that multi-instance or
    rolling-deploy scenarios are not affected by transient file
    unavailability on a single node.
    """
    if not avatar_url:
        return None

    static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "static")
    filepath = os.path.join(static_dir, avatar_url.removeprefix("/static/"))

    if os.path.exists(filepath):
        return avatar_url

    logger.warning(f"Avatar file missing for user {user_id}: {filepath}")
    return None


def verify_password(password: str, password_hash: str) -> bool:
    """Verify password against bcrypt hash."""
    try:
        return cast("bool", bcrypt.checkpw(password.encode(), password_hash.encode()))
    except Exception:
        return False


def hash_password(password: str) -> str:
    """Hash a password using bcrypt."""
    return cast("str", bcrypt.hashpw(password.encode(), bcrypt.gensalt(rounds=12)).decode())


@auth_bp.route("/auth/login", methods=["POST"])
def api_login():
    """Login endpoint.

    Issue #3546: Implements dual-dimension rate limiting:
    - IP-level rate limiting (in-memory sliding window)
    - Username-level lockout (database-backed)

    Response codes:
    - 429: IP rate limit or username lockout triggered
    - 401: Credential error or policy denial (unified to prevent enumeration)
    """
    data = request.get_json() or {}
    username = data.get("username")
    password = data.get("password")

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    # Issue #3546: Get client IP with reverse proxy support
    client_ip = _get_client_ip(request)

    # Issue #3546: Check both IP rate limit and username lockout
    is_allowed, rate_limit_error, denied_reason = _check_login_lockout_with_ip(username, client_ip)
    if not is_allowed:
        # Log the blocked attempt
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message="rate_limited",
            details={"denied_reason": denied_reason},
        )
        # Return 429 for rate limiting (both IP and username lockout)
        return (
            jsonify(
                {"error": rate_limit_error or "Too many failed attempts. Please try again later."}
            ),
            429,
        )

    user, token_or_error = auth_service.login(username, password, verify_password)

    if user:
        from app.services.auth_service import _get_session_timeout_hours
        from app.utils.workspace import ensure_user_workspace

        # Validate avatar file exists
        user["avatar_url"] = _validate_avatar_url(user["id"], user.get("avatar_url"))

        # Ensure workspace directory exists on login
        user_id = int(user.get("id", 0))
        user_data = user_repo.get_user_by_id(user_id)

        # Fetch the workspace manager once: it decides whether the
        # convention backfill below is allowed (Issue #3374 review #1) and
        # drives the multi-user pre-start gate further below. Failure here
        # must not fail the login itself.
        try:
            from app.services.webui_manager import get_webui_manager

            manager = get_webui_manager()
            multi_user_mode = bool(manager.config.enabled and manager.config.multi_user_mode)
        except Exception as e:
            logger.warning(f"Failed to init webui manager on login: {e}")
            manager = None
            multi_user_mode = False

        if user_data:
            raw_system_account = user_data.get("system_account")
            system_account = raw_system_account or user.get("username")
            # Issue #3374 review #1 (round 2): in multi-user mode BOTH the DB
            # backfill and the host-side workspace provisioning use the raw
            # mapping only — provisioning a username-convention OS account +
            # /workspace/<username> home for a mapping-less user would leave
            # orphan system users on the host even though the gate refuses to
            # launch them.
            provision_account = raw_system_account if multi_user_mode else system_account
            if system_account and not multi_user_mode:
                # Idempotent update: set system_account if empty (single-user
                # mode only — see above).
                if not raw_system_account:
                    try:
                        user_repo.update_user(user_id=user_id, system_account=system_account)
                        logger.info(
                            f"Updated system_account for user {user_id} to {system_account}"
                        )
                    except Exception as e:
                        logger.warning(f"Failed to update system_account for user {user_id}: {e}")

            # Ensure workspace directory exists
            if provision_account:
                try:
                    # Issue #3396: login re-enrolls the account in its
                    # TENANT's shared-content group (plus the global
                    # namespace-creation group).
                    ensure_user_workspace(provision_account, tenant_id=user_data.get("tenant_id"))
                except Exception as e:
                    logger.warning(f"Failed to ensure workspace for {provision_account}: {e}")

        timeout_seconds = int(_get_session_timeout_hours() * 3600)
        response = make_response(jsonify({"success": True, "user": user}))
        response.set_cookie(
            "session_token",
            token_or_error,
            httponly=True,
            secure=request.is_secure,  # Auto-set based on HTTPS
            samesite="Lax",
            max_age=timeout_seconds,
        )

        # Pre-start webui instance for user (in multi-user mode)
        try:
            if multi_user_mode:
                user_id = int(user.get("id", 0))
                # Get user's EXPLICIT system_account — prestart never falls
                # back to username and goes through the same isolation gate
                # as /user-url (Issue #3374 review #6): it must not launch
                # what the gate would reject.
                user_data = user_repo.get_user_by_id(user_id)
                raw_account = user_data.get("system_account") if user_data else None
                if user_id and raw_account:
                    logger.info(f"Pre-starting webui for user {user_id} ({raw_account}) on login")
                    manager.prestart_user_instance_async(user_id, raw_account, request.host_url)
        except Exception as e:
            logger.warning(f"Failed to pre-start webui on login: {e}")

        # Log successful login
        audit_logger.log_action(
            action=AuditAction.LOGIN,
            user_id=user["id"],
            username=user["username"],
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
        )

        return response

    # Issue #3546: Handle login failure
    # Distinguish between policy denial, system error, and credential error
    # Policy denials and system errors should NOT count toward IP failure
    policy_denial_messages = {"Account is disabled"}
    system_error_messages = {"Failed to create session"}
    is_credential_error = (
        token_or_error not in policy_denial_messages and token_or_error not in system_error_messages
    )

    # Only record IP failure for credential errors (not policy denials or system errors)
    if is_credential_error:
        _record_ip_login_failure(client_ip)

    # Log failed login attempt
    denied_reason = (
        "invalid_credentials"
        if is_credential_error
        else ("account_disabled" if token_or_error in policy_denial_messages else "system_error")
    )
    audit_logger.log_action(
        action=AuditAction.LOGIN_FAILED,
        username=username,
        resource_type="session",
        ip_address=client_ip,
        user_agent=request.headers.get("User-Agent", ""),
        success=False,
        error_message=token_or_error,
        details={"denied_reason": denied_reason},
    )

    # Issue #3546: Return unified 401 for all failures (prevent enumeration)
    return jsonify({"error": "Invalid username or password"}), 401


def _try_ldap_login(
    username: str, password: str, provider_name: str
) -> tuple[dict | None, str | None, dict | None]:
    """Try to authenticate against a specific LDAP provider.

    Issue #3538: Distinguishes between credential errors (401, counts toward
    lockout) and directory errors (503, does not count toward lockout).
    Issue #3540: Provider must be explicitly specified; no longer iterates
    over all providers to prevent password leakage across tenants.

    Args:
        username: Username to authenticate.
        password: Password to verify.
        provider_name: Name of the LDAP provider to use (required).

    Returns a three-tuple ``(user_data, session_token, error)``:
      * ``(None, None, {"code": 400})``   -> provider not found or invalid type.
      * ``(None, None, {"code": 401})``   -> provider matched but credentials
        invalid; counts toward the login-failure lockout.
      * ``(None, None, {"code": 403})``   -> credentials valid but policy
        denied (disabled/soft-deleted account, cross-tenant, auto-provision
        disabled). MUST NOT count toward lockout.
      * ``(None, None, {"code": 503})``   -> directory error (connection failure,
        bind failure, timeout). MUST NOT count toward lockout.
      * ``(data, token, None)``           -> success.
    """
    from app.modules.sso.ldap import LDAPProvider
    from app.modules.sso.provider import SSOErrorCategory
    from app.routes.sso import get_sso_manager

    try:
        sso_manager = get_sso_manager()
    except Exception as e:
        logger.warning(f"Failed to get SSO manager for LDAP login: {e}")
        return None, None, {"code": 503, "error": "directory_error"}

    # Issue #3540: Get the specific provider by name (no iteration)
    provider = sso_manager.get_provider(provider_name)
    if not provider:
        logger.warning(f"LDAP provider not found: {provider_name}")
        return None, None, {"code": 400, "error": "invalid_provider"}

    if not isinstance(provider, LDAPProvider):
        logger.warning(f"Provider {provider_name} is not an LDAP provider")
        return None, None, {"code": 400, "error": "invalid_provider_type"}

    # Check if provider is active
    provider_info = sso_manager.list_providers()
    provider_active = any(
        p.get("name") == provider_name and p.get("is_active") for p in provider_info
    )
    if not provider_active:
        logger.warning(f"LDAP provider {provider_name} is not active")
        return None, None, {"code": 400, "error": "invalid_provider"}

    try:
        # Attempt LDAP authentication with the specified provider only
        result = provider.authenticate_user(username, password)

        if not result.success:
            # Issue #3538: Check error_category to distinguish error types
            if result.error_category == SSOErrorCategory.DIRECTORY:
                # Directory error - do not count toward lockout
                logger.warning(
                    f"LDAP directory error for {username} via {provider_name}: {result.error}"
                )
                return None, None, {"code": 503, "error": "directory_error"}

            # Credential error - count toward lockout
            if result.error_category == SSOErrorCategory.CREDENTIAL:
                logger.debug(f"LDAP auth failed for {username} via {provider_name}: {result.error}")
                return None, None, {"code": 401, "error": "invalid_credentials"}

            # Unknown error category - treat as directory error (conservative)
            # to avoid incorrect lockout
            if result.error in ("ldap_error", "authentication_failed"):
                logger.warning(
                    f"LDAP error (unknown category) for {username} via {provider_name}: {result.error}"
                )
                return None, None, {"code": 503, "error": "directory_error"}

            # Fallback: treat credential-related errors as credential errors
            if result.error in ("invalid_credentials", "user_not_found"):
                logger.debug(f"LDAP auth failed for {username} via {provider_name}: {result.error}")
                return None, None, {"code": 401, "error": "invalid_credentials"}

            logger.debug(f"LDAP auth failed for {username} via {provider_name}: {result.error}")
            return None, None, {"code": 401, "error": "invalid_credentials"}

        sso_user = result.user
        if not sso_user:
            logger.warning(f"LDAP auth succeeded but no user data for {username}")
            return None, None, {"code": 503, "error": "directory_error"}

        # Provider-bound tenant: a public endpoint has no request tenant,
        # so the tenant comes only from the provider's own configuration.
        provider_tenant_id = provider.config.tenant_id or provider.config.extra_params.get(
            "default_tenant_id"
        )

        # Resolve identity. Check BOTH the stable id and the legacy DN so a
        # conflict (two identities pointing at different local users) is
        # always detected, not only when the stable id is missing.
        provider_user_id = sso_user.provider_user_id
        user_dn = sso_user.raw_data.get("user_dn")
        user_id = sso_manager.get_user_by_sso_identity(provider_name, provider_user_id)
        legacy_uid = None
        needs_rekey = False
        if user_dn and user_dn != provider_user_id:
            legacy_uid = sso_manager.get_user_by_sso_identity(provider_name, user_dn)
            if legacy_uid and user_id and int(legacy_uid) != int(user_id):
                logger.warning(
                    "LDAP login conflict: stable id and legacy DN map to different users"
                )
                return None, None, {"code": 403, "error": "identity_conflict"}
            if not user_id and legacy_uid:
                user_id = int(legacy_uid)
                # Defer the actual DB write until after the account gates.
                needs_rekey = True

        email_linked = False
        email_linking_enabled = False

        # If not linked, optionally match by email (opt-in, tenant-scoped).
        if not user_id and sso_user.email:
            from app.routes.sso import _allow_email_linking

            email_linking_enabled = _allow_email_linking(provider_name)
            if email_linking_enabled:
                existing_user = user_repo.get_user_by_email(sso_user.email, include_deleted=False)
                if existing_user:
                    if provider_tenant_id is not None and existing_user.get("tenant_id") not in (
                        None,
                        int(provider_tenant_id),
                    ):
                        logger.warning("LDAP email match refused: user belongs to another tenant")
                        return None, None, {"code": 403, "error": "tenant_mismatch"}
                    user_id = existing_user.get("id")
                    email_linked = True

        if not user_id:
            # Provisioning reuses the SSO path so auto_provision_users
            # policy and auditing are identical (Issue #3505 review B4).
            from app.routes.sso import _AutoProvisionDenied, _create_user_from_sso

            try:
                user_id = _create_user_from_sso(
                    sso_user, provider_name, tenant_id=provider_tenant_id
                )
            except _AutoProvisionDenied:
                logger.warning(
                    "LDAP login refused: auto-provision disabled for provider %s", provider_name
                )
                return None, None, {"code": 403, "error": "auto_provision_disabled"}

        if not user_id:
            logger.warning(f"Failed to create user from LDAP for {username}")
            return None, None, {"code": 503, "error": "directory_error"}

        # Soft-delete / disabled gate BEFORE binding the identity.
        from app.routes.sso import _is_local_user_refusable

        if not _is_local_user_refusable(user_id):
            logger.warning(f"LDAP login refused for disabled/deleted account: {username}")
            return None, None, {"code": 403, "error": "account_disabled"}

        # Tenant boundary BEFORE binding the identity (Issue #3505 I5):
        # never attach a provider identity to an account in another tenant.
        user_data = user_repo.get_user_by_id(user_id)
        if not user_data:
            logger.warning(f"User data not found for user_id {user_id}")
            return None, None, {"code": 503, "error": "directory_error"}
        if provider_tenant_id is not None and user_data.get("tenant_id") not in (
            None,
            int(provider_tenant_id),
        ):
            logger.warning("LDAP login refused: account belongs to another tenant")
            return None, None, {"code": 403, "error": "tenant_mismatch"}

        # Only now - after account/tenant gates pass - rekey the legacy DN
        # identity to the stable id. Never mutate an identity row for a
        # disabled, deleted or cross-tenant login attempt.
        if needs_rekey and user_dn:
            if not sso_manager.rekey_identity(
                provider_name, user_dn, provider_user_id, int(user_id), sso_user.to_dict()
            ):
                logger.warning(
                    "LDAP login conflict: stable id %s already owned by another user",
                    provider_user_id,
                )
                return None, None, {"code": 403, "error": "identity_conflict"}

        # Bind the stable identity (if it wasn't already via rekey/email).
        sso_manager.link_identity(
            user_id=user_id,
            provider_name=provider_name,
            provider_user_id=provider_user_id,
            provider_data={**sso_user.to_dict(), "synced_by": "ldap_login"},
        )

        # Apply group-to-role mapping
        member_of = sso_user.raw_data.get("member_of", [])
        if member_of and provider.group_mapping_enabled:
            _apply_ldap_group_mapping(user_id, member_of, provider, user_data.get("role"))
            _apply_ldap_group_team_mapping(
                user_id,
                member_of,
                provider,
                int(provider_tenant_id) if provider_tenant_id else None,
            )

        # Create session
        token = _create_session_for_user(user_id)
        if not token:
            logger.warning(f"Failed to create session for user {user_id}")
            return None, None, {"code": 503, "error": "directory_error"}

        logger.info(f"User logged in via LDAP ({provider_name}): {username}")
        return (
            {
                "id": user_data["id"],
                "username": user_data["username"],
                "email": user_data.get("email"),
                "role": user_data["role"],
                "must_change_password": bool(user_data.get("must_change_password")),
                "avatar_url": user_data.get("avatar_url"),
                "_ldap_meta": {
                    "provider": provider_name,
                    "method": "ldap",
                    "email_linked": email_linked,
                    "email_linking_enabled": email_linking_enabled,
                },
            },
            token,
            None,
        )

    except Exception as e:
        logger.warning(f"LDAP login error via {provider_name}: {e}")
        # Treat unexpected errors as directory errors (conservative)
        return None, None, {"code": 503, "error": "directory_error"}


def _apply_ldap_group_team_mapping(
    user_id: int,
    member_of: list[str],
    provider,
    provider_tenant_id: int | None,
) -> None:
    """Add team memberships from LDAP group-to-team mappings.

    Only adds (never removes) memberships and only for teams that are known to
    belong to the provider's tenant. This closes the login-side gap where
    ``map_groups_to_teams`` existed but was never called (Issue #3505 P2).
    """
    from app.repositories.database import Database

    team_ids = provider.map_groups_to_teams(member_of)
    if not team_ids:
        return

    db = Database()
    for team_id in team_ids:
        try:
            row = db.fetch_one("SELECT settings FROM teams WHERE team_id = ?", (team_id,))
            if not row:
                logger.warning("LDAP team mapping skipped: team %s not found", team_id)
                continue
            settings = row.get("settings")
            if isinstance(settings, str):
                import json

                settings = json.loads(settings or "{}")
            if not isinstance(settings, dict):
                continue
            expected_source = f"ldap_{provider.name}"
            if settings.get("sync_source") != expected_source:
                logger.warning(
                    "LDAP team mapping skipped: team %s is not LDAP-managed by %s",
                    team_id,
                    provider.name,
                )
                continue
            if provider_tenant_id is not None and settings.get("tenant_id") not in (
                None,
                provider_tenant_id,
            ):
                logger.warning(
                    "LDAP team mapping skipped: team %s belongs to another tenant", team_id
                )
                continue

            existing = db.fetch_one(
                "SELECT 1 FROM team_members WHERE team_id = ? AND user_id = ?",
                (team_id, user_id),
            )
            if existing:
                continue
            local_user = user_repo.get_user_by_id(user_id)
            db.execute(
                """
                INSERT INTO team_members (team_id, user_id, username, role, joined_at)
                VALUES (?, ?, ?, 'member', CURRENT_TIMESTAMP)
                """,
                (team_id, user_id, (local_user or {}).get("username") or ""),
            )
            audit_logger.log_action(
                action=AuditAction.USER_UPDATE,
                user_id=user_id,
                resource_type="team",
                resource_id=str(team_id),
                details={"source": "ldap_group_team_mapping", "provider": provider.name},
            )
        except Exception as e:
            logger.warning(f"Failed to apply LDAP team mapping for {team_id}: {e}")


def _apply_ldap_group_mapping(
    user_id: int,
    member_of: list[str],
    provider,
    current_role: str | None,
) -> None:
    """Apply LDAP group-to-role mapping to a user.

    Issue #3544: Updated to handle RoleMappingResult with demotion support.

    Args:
        user_id: User ID.
        member_of: List of group DNs the user belongs to.
        provider: LDAP provider instance.
        current_role: User's current role.
    """
    result = provider.map_groups_to_role(member_of, current_role)
    mapped_role = result.role
    action = result.action

    # Only update if there's a role to set and it differs from current
    if mapped_role and mapped_role != current_role:
        # Determine direction for audit log
        direction = "promotion" if action == "upgrade" else "demotion"

        try:
            user_repo.update_user(user_id=user_id, role=mapped_role)
            logger.info(
                f"Applied LDAP group mapping ({direction}): user {user_id} role changed "
                f"from {current_role} to {mapped_role}"
            )
            # Audit the role change
            audit_logger.log_action(
                action=AuditAction.USER_ROLE_CHANGE,
                user_id=user_id,
                resource_type="user",
                resource_id=str(user_id),
                details={
                    "source": "ldap_group_mapping",
                    "provider": provider.name,
                    "old_role": current_role,
                    "new_role": mapped_role,
                    "direction": direction,
                    "policy": provider.role_demotion_policy,
                },
            )
        except Exception as e:
            logger.warning(f"Failed to apply LDAP group mapping: {e}")


def _create_session_for_user(user_id: int) -> str | None:
    """Create a session for a user.

    Args:
        user_id: User ID.

    Returns:
        Session token or None if creation failed.
    """
    import secrets
    from datetime import timedelta

    token = secrets.token_hex(32)
    timeout_hours = _get_session_timeout_hours()
    expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(hours=timeout_hours)

    if user_repo.create_session(user_id, token, expires_at):
        user_repo.update_last_login(user_id)
        return token

    return None


@auth_bp.route("/auth/ldap/login", methods=["POST"])
@public_endpoint
def api_ldap_login():
    """LDAP login endpoint.

    Issue #3540: Provider must be explicitly specified via provider_name.
    This ensures password is only sent to the user's chosen LDAP directory,
    preventing password leakage across tenants.

    Issue #3546: Implements dual-dimension rate limiting and 403 information convergence.

    Request body:
        username: Username to authenticate
        password: Password to verify
        provider_name: Name of the LDAP provider to use (required)

    Returns:
        Success with user data and session cookie, or error.
    """
    data = request.get_json() or {}
    username = data.get("username")
    password = data.get("password")
    provider_name = data.get("provider_name")

    if not username or not password:
        return jsonify({"error": "Username and password required"}), 400

    # Issue #3540: provider_name is now required
    if not provider_name:
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message="provider_name_required",
            details={"method": "ldap", "denied_reason": "missing_provider_name"},
        )
        return (
            jsonify({"error": "provider_name_required", "message": "请选择要登录的 LDAP 目录"}),
            400,
        )

    # Issue #3546: Get client IP with reverse proxy support
    client_ip = _get_client_ip(request)

    # Issue #3546: Check both IP rate limit and username lockout
    is_allowed, rate_limit_error, denied_reason = _check_login_lockout_with_ip(username, client_ip)
    if not is_allowed:
        # Log the blocked attempt
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message="rate_limited",
            details={
                "method": "ldap",
                "denied_reason": denied_reason,
                "provider_name": provider_name,
            },
        )
        # Return 429 for rate limiting (both IP and username lockout)
        return (
            jsonify(
                {"error": rate_limit_error or "Too many failed attempts. Please try again later."}
            ),
            429,
        )

    # Issue #3540: Pass provider_name to _try_ldap_login
    user, token_or_error, error = _try_ldap_login(username, password, provider_name)

    if user:
        # Successful LDAP login clears prior local failures for this name.
        _clear_failed_logins(username)
        from app.utils.workspace import ensure_user_workspace

        # Validate avatar
        user["avatar_url"] = _validate_avatar_url(user["id"], user.get("avatar_url"))

        # Ensure workspace
        user_id = int(user.get("id", 0))
        user_data = user_repo.get_user_by_id(user_id)

        try:
            from app.services.webui_manager import get_webui_manager

            manager = get_webui_manager()
            multi_user_mode = bool(manager.config.enabled and manager.config.multi_user_mode)
        except Exception:
            manager = None
            multi_user_mode = False

        if user_data:
            system_account = user_data.get("system_account") or user.get("username")
            provision_account = (
                system_account if not multi_user_mode else user_data.get("system_account")
            )
            if provision_account:
                try:
                    ensure_user_workspace(provision_account, tenant_id=user_data.get("tenant_id"))
                except Exception as e:
                    logger.warning(f"Failed to ensure workspace for {provision_account}: {e}")

        timeout_seconds = int(_get_session_timeout_hours() * 3600)
        # _ldap_meta is an internal transport field, never sent to the client.
        ldap_meta = user.pop("_ldap_meta", {})
        response = make_response(jsonify({"success": True, "user": user}))
        response.set_cookie(
            "session_token",
            token_or_error,
            httponly=True,
            secure=request.is_secure,
            samesite="Lax",
            max_age=timeout_seconds,
        )

        # Log successful login
        audit_logger.log_action(
            action=AuditAction.LOGIN,
            user_id=user["id"],
            username=user["username"],
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            details={
                **ldap_meta,
                "method": "ldap",
                "email_linked": ldap_meta.get("email_linked", False),
            },
        )

        return response

    # Failure handling: only real credential failures count toward lockout.
    # Issue #3540: Handle 400 errors for invalid provider
    if error and error.get("code") == 400:
        # Invalid provider (not found, wrong type, or inactive):
        # record the audit but do NOT increment the failure counter.
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message=error.get("error"),
            details={
                "method": "ldap",
                "denied_reason": error.get("error"),
                "provider_name": provider_name,
            },
        )
        if error.get("error") == "invalid_provider":
            return (
                jsonify({"error": "invalid_provider", "message": "指定的 LDAP 目录不存在或不可用"}),
                400,
            )
        elif error.get("error") == "invalid_provider_type":
            return (
                jsonify({"error": "invalid_provider_type", "message": "指定的目录不是 LDAP 类型"}),
                400,
            )
        return jsonify({"error": error.get("error", "Invalid provider")}), 400

    # Issue #3546: Failure handling with 403 information convergence
    # Policy denials return 401 (unified with credential errors) to prevent enumeration
    if error and error.get("code") == 403:
        # Policy denial (disabled account, cross-tenant, auto-provision off):
        # record the audit but do NOT increment the failure counter.
        # Do NOT record IP failure (not a credential error).
        denied_reason = error.get("error")
        logger.warning(f"LDAP login denied for {username} from {client_ip}: {denied_reason}")
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message="access_denied",
            details={
                "method": "ldap",
                "denied_reason": denied_reason,
                "provider_name": provider_name,
            },
        )
        # Issue #3546: Return 401 instead of 403 to prevent enumeration
        return jsonify({"error": "Invalid username or password"}), 401

    # Issue #3538: Directory error - do not count toward lockout
    if error and error.get("code") == 503:
        # Directory error (connection failure, bind failure, timeout):
        # record the audit but do NOT increment the failure counter.
        # Do NOT record IP failure (not a credential error).
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message="directory_error",
            details={
                "method": "ldap",
                "error_type": error.get("error"),
                "provider_name": provider_name,
            },
        )
        return jsonify({"error": "Authentication service temporarily unavailable"}), 503

    if error and error.get("code") == 401:
        # Credential error - record both username and IP failures
        _record_failed_login(username)
        _record_ip_login_failure(client_ip)
        audit_logger.log_action(
            action=AuditAction.LOGIN_FAILED,
            username=username,
            resource_type="session",
            ip_address=client_ip,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message="invalid_credentials",
            details={"method": "ldap", "provider_name": provider_name},
        )
        return jsonify({"error": "Invalid username or password"}), 401

    # Unexpected error case - record IP failure to prevent enumeration attacks
    _record_ip_login_failure(client_ip)
    return jsonify({"error": "Invalid username or password"}), 401


@auth_bp.route("/auth/logout", methods=["POST"])
@public_endpoint
def api_logout():
    """Logout endpoint."""
    token = request.cookies.get("session_token") or request.headers.get(
        "Authorization", ""
    ).replace("Bearer ", "")

    # Get session info before logout for audit logging
    session = auth_service.get_session(token) if token else None

    if token:
        auth_service.logout(token)

    # Log logout action
    if session:
        audit_logger.log_action(
            action=AuditAction.LOGOUT,
            user_id=session.get("user_id"),
            username=session.get("username"),
            resource_type="session",
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent", ""),
        )

    response = make_response(jsonify({"success": True}))
    response.delete_cookie("session_token")
    return response


@auth_bp.route("/auth/profile", methods=["GET"])
@auth_required
def api_profile():
    """Get current user profile."""
    user_id = int(g.user_id)
    profile = auth_service.get_user_profile(user_id)

    if profile:
        profile["avatar_url"] = _validate_avatar_url(user_id, profile.get("avatar_url"))
        return jsonify(profile)

    return jsonify({"error": "User not found"}), 404


# Session refresh threshold (only refresh when less than 10 minutes remaining)
_AUTH_SESSION_REFRESH_THRESHOLD_MINUTES = 10


def _refresh_auth_session(token: str) -> int | None:
    """Extend session expiry when close to expiration.

    Returns new timeout seconds if session was refreshed, None otherwise.
    """
    from datetime import timedelta

    from app.services.auth_service import _get_session_timeout_hours

    try:
        # Get current expires_at
        row = user_repo.db.fetch_one("SELECT expires_at FROM sessions WHERE token = ?", (token,))
        if not row or not row.get("expires_at"):
            logger.debug(f"No session row found for token: {token[:16]}...")
            return None

        expires_at = row["expires_at"]
        if isinstance(expires_at, str):
            expires_at = datetime.fromisoformat(expires_at).replace(tzinfo=None)

        remaining = (expires_at - datetime.now(timezone.utc).replace(tzinfo=None)).total_seconds()
        threshold = timedelta(minutes=_AUTH_SESSION_REFRESH_THRESHOLD_MINUTES).total_seconds()
        logger.debug(
            f"Session refresh check: remaining={remaining / 60:.1f}min, threshold={threshold / 60:.1f}min"
        )
        # Do not refresh if session is already expired (remaining <= 0)
        # or has plenty of time left (remaining > threshold)
        if remaining <= 0 or remaining > threshold:
            logger.debug(
                f"Session not refreshed: remaining ({remaining / 60:.1f}min), threshold ({threshold / 60:.1f}min)"
            )
            return None

        # Refresh session
        timeout_hours = _get_session_timeout_hours()
        new_expires_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(
            hours=timeout_hours
        )
        user_repo.extend_session_expiry(token, new_expires_at)
        logger.info(f"Session refreshed in auth check, new expiry: {new_expires_at}")
        return int(timeout_hours * 3600)
    except Exception as e:
        logger.warning(f"Failed to refresh session in auth check: {e}")
        return None


@auth_bp.route("/auth/check", methods=["GET"])
def api_auth_check():
    """Check if user is authenticated and extend session if needed."""
    from flask import make_response

    token = request.cookies.get("session_token") or request.headers.get(
        "Authorization", ""
    ).replace("Bearer ", "")

    logger.debug(f"Auth check request from {request.remote_addr}, token present: {bool(token)}")

    if not token:
        return jsonify({"authenticated": False})

    # Use validate_session to check expiration, not just get_session
    is_valid, session_or_error = auth_service.validate_session(token)
    if not is_valid:
        return jsonify({"authenticated": False})

    session = session_or_error

    # Check if session needs refresh (sliding expiration)
    new_timeout_seconds = _refresh_auth_session(token)

    user_id = int(session.get("user_id", 0))
    user_data = user_repo.get_user_by_id(user_id)

    avatar_url = user_data.get("avatar_url") if user_data else None
    avatar_url = _validate_avatar_url(user_id, avatar_url)
    must_change_password = bool(user_data.get("must_change_password")) if user_data else False

    response_data = {
        "authenticated": True,
        "user": {
            "id": session.get("user_id"),
            "username": session.get("username"),
            "email": session.get("email"),
            "role": session.get("role"),
            "tenant_id": session.get("tenant_id"),
            "avatar_url": avatar_url,
            "must_change_password": must_change_password,
        },
    }

    response = make_response(jsonify(response_data))

    # Update cookie max_age if session was refreshed
    if new_timeout_seconds and request.cookies.get("session_token"):
        response.set_cookie(
            "session_token",
            request.cookies["session_token"],
            httponly=True,
            secure=request.is_secure,
            samesite="Lax",
            max_age=new_timeout_seconds,
        )

    return response


@auth_bp.route("/auth/me", methods=["GET"])
@auth_required
def api_current_user():
    """Get current user info (alias for /auth/profile)."""
    user_id = int(g.user_id)
    profile = auth_service.get_user_profile(user_id)

    if profile:
        profile["avatar_url"] = _validate_avatar_url(user_id, profile.get("avatar_url"))
        return jsonify({"user": profile})

    return jsonify({"error": "User not found"}), 404


@auth_bp.route("/auth/change-password", methods=["POST"])
@auth_required
def api_change_password():
    """Change password endpoint.

    Implements rate limiting and lockout for failed current_password attempts.
    Failed attempts are tracked separately from login attempts using namespace
    prefix "cp:user_{user_id}" in the login_attempts table.
    """
    data = request.get_json() or {}
    current_password = data.get("current_password")
    new_password = data.get("new_password")

    if not current_password or not new_password:
        return jsonify({"error": "Current password and new password required"}), 400

    user_id = int(g.user_id)
    username = cast("str | None", getattr(g, "user", {}).get("username"))

    # Check if change-password is locked for this user
    is_locked, lockout_msg, remaining_minutes = _check_change_password_lockout(user_id)
    if is_locked:
        # Log locked attempt (no service call, no failure count increment)
        audit_logger.log_action(
            action=AuditAction.USER_PASSWORD_CHANGE_FAILED,
            user_id=user_id,
            username=username,
            resource_type="user",
            resource_id=str(user_id),
            resource_name=username,
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent", ""),
            success=False,
            error_message=lockout_msg,
            details={
                "failure_reason": "account_locked",
                "remaining_minutes": remaining_minutes,
            },
        )
        return jsonify({"error": lockout_msg}), 429

    # Call service (returns 3-tuple: success, error_message, error_type)
    success, error_message, error_type = auth_service.change_password(
        user_id, current_password, new_password, verify_password, hash_password
    )

    if success:
        # Clear any previous failure attempts
        _clear_change_password_failures(user_id)

        # Log successful password change
        audit_logger.log_action(
            action=AuditAction.USER_PASSWORD_CHANGE,
            user_id=user_id,
            username=username,
            resource_type="user",
            resource_id=str(user_id),
            resource_name=username,
            ip_address=request.remote_addr,
            user_agent=request.headers.get("User-Agent", ""),
        )
        return jsonify({"success": True, "message": "Password changed successfully"})

    # Handle failure
    attempt_count = 0
    is_now_locked = False

    # Only record failure for CURRENT_PASSWORD_INCORRECT
    if error_type == ChangePasswordError.CURRENT_PASSWORD_INCORRECT:
        attempt_count, is_now_locked = _record_change_password_failure(user_id)

    # Log failed password change attempt
    audit_logger.log_action(
        action=AuditAction.USER_PASSWORD_CHANGE_FAILED,
        user_id=user_id,
        username=username,
        resource_type="user",
        resource_id=str(user_id),
        resource_name=username,
        ip_address=request.remote_addr,
        user_agent=request.headers.get("User-Agent", ""),
        success=False,
        error_message=error_message,
        details={
            "failure_reason": error_type.value if error_type else None,
            "attempt_count": attempt_count,
        },
    )

    return jsonify({"error": error_message}), 400


def allowed_file(filename: str) -> bool:
    """Check if file extension is allowed."""
    return "." in filename and filename.rsplit(".", 1)[1].lower() in ALLOWED_EXTENSIONS


@auth_bp.route("/user/avatar", methods=["POST"])
@auth_required
def api_upload_avatar():
    """Upload user avatar."""
    user_id = int(g.user_id)

    if "file" not in request.files:
        return jsonify({"error": "No file provided"}), 400

    file = request.files["file"]
    if file.filename is None or file.filename == "":
        return jsonify({"error": "No file selected"}), 400

    if not allowed_file(file.filename):
        return jsonify({"error": "Invalid file type. Allowed: jpg, jpeg, png, gif, webp"}), 400

    # Check MIME type
    if not file.content_type or file.content_type not in ALLOWED_MIME_TYPES:
        return jsonify({"error": "Invalid content type"}), 400

    # Check file size
    file.seek(0, os.SEEK_END)
    file_size = file.tell()
    file.seek(0)

    if file_size > MAX_FILE_SIZE:
        return jsonify({"error": "File too large. Maximum size: 2MB"}), 400

    # Generate unique filename
    ext = file.filename.rsplit(".", 1)[1].lower()
    filename = f"user_{user_id}_{uuid.uuid4().hex[:8]}.{ext}"

    # Save to static/avatars/
    static_dir = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "static")
    avatars_dir = os.path.join(static_dir, "avatars")
    os.makedirs(avatars_dir, exist_ok=True)

    # Delete old avatar file if exists
    profile = auth_service.get_user_profile(user_id)
    if profile and profile.get("avatar_url"):
        old_filepath = os.path.join(static_dir, profile["avatar_url"].removeprefix("/static/"))
        try:
            if os.path.exists(old_filepath):
                os.remove(old_filepath)
        except OSError:
            pass

    filepath = os.path.join(avatars_dir, filename)
    file.save(filepath)

    # Verify actual image content (not just extension)
    kind = filetype.guess(filepath)
    if not kind or kind.mime not in ALLOWED_MIME_TYPES:
        try:
            os.remove(filepath)
        except OSError:
            pass
        return jsonify({"error": "Invalid image content"}), 400

    # Update user avatar_url in database
    avatar_url = f"/static/avatars/{filename}"
    success = user_repo.update_avatar(user_id, avatar_url)

    if success:
        return jsonify({"success": True, "avatar_url": avatar_url})

    # Clean up file if database update failed
    try:
        os.remove(filepath)
    except OSError:
        pass

    return jsonify({"error": "Failed to update avatar"}), 500


@auth_bp.route("/user/avatar", methods=["DELETE"])
@auth_required
def api_delete_avatar():
    """Delete user avatar."""
    user_id = int(g.user_id)

    # Get current avatar URL to delete file
    profile = auth_service.get_user_profile(user_id)
    if profile and profile.get("avatar_url"):
        static_dir = os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(__file__))), "static"
        )
        old_filepath = os.path.join(static_dir, profile["avatar_url"].removeprefix("/static/"))
        try:
            if os.path.exists(old_filepath):
                os.remove(old_filepath)
        except OSError:
            pass

    # Update database
    success = user_repo.update_avatar(user_id, None)

    if success:
        return jsonify({"success": True})

    return jsonify({"error": "Failed to delete avatar"}), 500
