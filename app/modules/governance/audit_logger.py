"""
Open ACE - Audit Logger Module

Provides comprehensive audit logging for enterprise compliance and security.
Records all user actions, system events, and data access for accountability.

Resource conventions (governance audit logging):
- resource_id is ALWAYS a real entity primary key (user_id, rule_id, alert_id,
  machine_id, report_id, ...) or NULL. Never synthesize token prefixes, date
  hashes, or config keys — synthesized values cannot be traced back to a row.
- resource_name (human-readable) is injected into details["resource_name"] by
  log()/log_action(); caller-supplied details take precedence over it. Reuse
  an already-fetched entity for the name rather than issuing a second query
  (audit logging must stay lightweight).
- Operations with no single entity (login/logout/data_view/config singletons)
  leave resource_id NULL; the UI renders "-". That is correct, not a defect.
- details is persisted as JSON TEXT and always read back as a dict via
  AuditLog._parse_details (the single parse point, called from from_dict). Do
  NOT add audit_logs queries that bypass query()/from_dict — they would skip
  parsing and surface details as a raw string.
"""

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, cast

from app.repositories.database import Database, adapt_boolean_value, adapt_sql

logger = logging.getLogger(__name__)

# ── Sensitive-key denylist for audit details (Issue #2747) ──────────────────
# Keys that must NEVER appear in persisted audit-log ``details``.
# Applied recursively to nested dicts/lists so that fields inside
# ``matched_rules`` (e.g. ``sample``) are also stripped.
_AUDIT_DETAILS_DENYLIST: frozenset[str] = frozenset(
    {
        "original_content",
        "redacted_content",
        "password",
        "secret",
        "api_key",
        "apikey",
        "access_token",
        "auth_token",
        "private_key",
        "ssh_key",
        "credential",
        "token",
        "sample",
        "keywords",
    }
)


def _sanitize_details(obj: Any) -> Any:
    """Recursively remove denylisted keys from audit details (Issue #2747).

    Returns a deep copy with sensitive keys stripped.  Non-dict/list values
    are returned as-is.
    """
    if isinstance(obj, dict):
        return {k: _sanitize_details(v) for k, v in obj.items() if k not in _AUDIT_DETAILS_DENYLIST}
    if isinstance(obj, list):
        return [_sanitize_details(item) for item in obj]
    return obj


class AuditAction(Enum):
    """Enumeration of auditable actions."""

    # Authentication actions
    LOGIN = "login"
    LOGOUT = "logout"
    LOGIN_FAILED = "login_failed"
    SESSION_EXPIRED = "session_expired"

    # User management actions
    USER_CREATE = "user_create"
    USER_UPDATE = "user_update"
    USER_DELETE = "user_delete"
    USER_RESTORE = "user_restore"  # Issue #2755: Restore soft-deleted users
    USER_PASSWORD_CHANGE = "user_password_change"
    USER_PASSWORD_CHANGE_FAILED = "user_password_change_failed"
    USER_ROLE_CHANGE = "user_role_change"
    USER_STATUS_CHANGE = "user_status_change"

    # Permission actions
    PERMISSION_GRANT = "permission_grant"
    PERMISSION_REVOKE = "permission_revoke"

    # Quota actions
    QUOTA_UPDATE = "quota_update"
    QUOTA_ALERT = "quota_alert"
    QUOTA_EXCEEDED = "quota_exceeded"

    # Tenant billing actions (Issue #3200)
    TENANT_BILLING_PERIOD_RESET = "tenant_billing_period_reset"

    # Data access actions
    DATA_VIEW = "data_view"
    DATA_EXPORT = "data_export"
    DATA_IMPORT = "data_import"
    DATA_DELETE = "data_delete"

    # System actions
    SYSTEM_CONFIG_CHANGE = "system_config_change"
    SYSTEM_START = "system_start"
    SYSTEM_STOP = "system_stop"

    # Content filter actions
    CONTENT_BLOCKED = "content_blocked"
    CONTENT_FLAGGED = "content_flagged"
    CONTENT_WARNED = "content_warned"
    CONTENT_REDACTED = "content_redacted"

    # Remote agent actions
    AGENT_REGISTER = "agent_register"
    AGENT_TOKEN_ROTATE = "agent_token_rotate"
    AGENT_TOKEN_REVOKE = "agent_token_revoke"
    AGENT_TOKEN_ROTATE_CONFIRMED = "agent_token_rotate_confirmed"  # Issue #2499
    AGENT_TOKEN_FORCE_REVOKED = "agent_token_force_revoked"  # Issue #2499
    AGENT_AUTH_FAILURE = "agent_auth_failure"
    AGENT_RECONNECT = "agent_reconnect"

    # SSRF protection actions (Issue #1894)
    LLM_PROXY_URL_BLOCKED = "llm_proxy_url_blocked"
    ALLOWLIST_ENTRY_INVALID = "allowlist_entry_invalid"
    IP_RESOLVED_MISMATCH = "ip_resolved_mismatch"
    SSRF_CONFIG_RESET = "ssrf_config_reset"  # Issue #3328: Reset SSRF config to default
    # A provider/relay response echoed the resolved API key material; the
    # response (or stream) was blocked so the key never reaches the caller.
    PROXY_KEY_ECHO_BLOCKED = "proxy_key_echo_blocked"

    # External identity actions (operator-registered issuers)
    EXTERNAL_TOKEN_ISSUED = "external_token_issued"
    # Issue #3500: External issuer policy management
    EXTERNAL_ISSUER_CREATE = "external_issuer_create"
    EXTERNAL_ISSUER_UPDATE = "external_issuer_update"
    EXTERNAL_ISSUER_DELETE = "external_issuer_delete"
    EXTERNAL_ISSUER_MODELS_UPDATE = "external_issuer_models_update"
    EXTERNAL_IDENTITY_MAPPING_CREATE = "external_identity_mapping_create"
    EXTERNAL_IDENTITY_MAPPING_DELETE = "external_identity_mapping_delete"

    # Usage report actions (Issue #1891)
    USAGE_REPORT_ACCEPTED = "usage_report_accepted"
    USAGE_REPORT_AUTH_FAILURE = "usage_report_auth_failure"
    USAGE_REPORT_BINDING_MISMATCH = "usage_report_binding_mismatch"

    # URL token security actions (Issue #1896)
    QUERY_SESSION_TOKEN_REJECTED = "query_session_token_rejected"
    WEBUI_TOKEN_IN_QUERY_USED = "webui_token_in_query_used"
    PROXY_TOKEN_IN_QUERY_USED = "proxy_token_in_query_used"
    BROWSER_TOKEN_IN_QUERY_USED = "browser_token_in_query_used"

    # SMTP configuration actions
    SMTP_CONFIG_SAVE = "smtp_config_save"
    SMTP_CONFIG_DELETE = "smtp_config_delete"

    # Feishu configuration actions
    FEISHU_CONFIG_SAVE = "feishu_config_save"
    FEISHU_CONFIG_DELETE = "feishu_config_delete"

    # Notification integration configuration actions
    WEBHOOK_CONFIG_SAVE = "webhook_config_save"
    WEBHOOK_CONFIG_DELETE = "webhook_config_delete"
    DINGTALK_CONFIG_SAVE = "dingtalk_config_save"
    DINGTALK_CONFIG_DELETE = "dingtalk_config_delete"

    URL_TOKEN_PATH_VIOLATION = "url_token_path_violation"
    LEGACY_WEBUI_TOKEN_USED = "legacy_webui_token_used"
    TOKEN_LEAK_SUSPECTED = "token_leak_suspected"

    # Admin cross-tenant access actions (Issue #1824)
    ADMIN_CROSS_TENANT_ACCESS = "admin_cross_tenant_access"
    ADMIN_GLOBAL_SESSION_LIST = "admin_global_session_list"

    # Tool account mapping actions (Issue #2759)
    TOOL_ACCOUNT_MAPPING_CREATE = "tool_account_mapping_create"
    TOOL_ACCOUNT_MAPPING_UPDATE = "tool_account_mapping_update"
    TOOL_ACCOUNT_MAPPING_DELETE = "tool_account_mapping_delete"
    TOOL_ACCOUNT_MAPPING_BATCH = "tool_account_mapping_batch"
    # Issue #3273: Tool account mapping verification actions
    TOOL_ACCOUNT_MAPPING_VERIFY = "tool_account_mapping_verify"
    TOOL_ACCOUNT_MAPPING_VERIFY_BATCH = "tool_account_mapping_verify_batch"

    # Shared project permission actions (Issue #2745)
    SHARED_PROJECT_PERMISSION_SETUP_START = "shared_project_permission_setup_start"
    SHARED_PROJECT_PERMISSION_SETUP_COMPLETE = "shared_project_permission_setup_complete"

    # Project user management actions (Issue #3275)
    PROJECT_USER_ADD = "project_user_add"
    PROJECT_USER_REMOVE = "project_user_remove"
    PROJECT_USER_BATCH_UPDATE = "project_user_batch_update"

    # LDAP organization sync actions (Issue #3549)
    LDAP_ORG_SYNC = "ldap_org_sync"


class AuditSeverity(Enum):
    """Severity levels for audit events."""

    INFO = "info"
    WARNING = "warning"
    ERROR = "error"
    CRITICAL = "critical"


@dataclass
class AuditLog:
    """Audit log entry data model."""

    id: int | None = None
    timestamp: datetime = field(
        default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None)
    )
    user_id: int | None = None
    username: str | None = None
    action: str = ""
    severity: str = "info"
    resource_type: str = ""
    resource_id: str | None = None
    details: dict[str, Any] = field(default_factory=dict)
    ip_address: str | None = None
    user_agent: str | None = None
    session_id: str | None = None
    success: bool = True
    error_message: str | None = None
    tenant_id: int | None = None

    def to_dict(self) -> dict:
        """Convert to dictionary."""
        return {
            "id": self.id,
            "timestamp": self.timestamp.isoformat() if self.timestamp else None,
            "user_id": self.user_id,
            "username": self.username,
            "action": self.action,
            "severity": self.severity,
            "resource_type": self.resource_type,
            "resource_id": self.resource_id,
            "details": _sanitize_details(self.details) if self.details else self.details,
            "ip_address": self.ip_address,
            "user_agent": self.user_agent,
            "session_id": self.session_id,
            "success": self.success,
            "error_message": self.error_message,
            "tenant_id": self.tenant_id,
        }

    @classmethod
    def from_dict(cls, data: dict) -> "AuditLog":
        """Create from dictionary."""
        timestamp = data.get("timestamp")
        if isinstance(timestamp, str):
            timestamp = datetime.fromisoformat(timestamp)

        return cls(
            id=data.get("id"),
            timestamp=(
                timestamp
                if isinstance(timestamp, datetime)
                else datetime.now(timezone.utc).replace(tzinfo=None)
            ),
            user_id=data.get("user_id"),
            username=data.get("username"),
            action=data.get("action", ""),
            severity=data.get("severity", "info"),
            resource_type=data.get("resource_type", ""),
            resource_id=data.get("resource_id"),
            details=cls._parse_details(data.get("details")),
            ip_address=data.get("ip_address"),
            user_agent=data.get("user_agent"),
            session_id=data.get("session_id"),
            success=data.get("success", True),
            error_message=data.get("error_message"),
            tenant_id=data.get("tenant_id"),
        )

    @staticmethod
    def _parse_details(value: Any) -> dict[str, Any]:
        """Normalize the ``details`` column value to a dict.

        ``details`` is persisted as JSON TEXT (written via ``json.dumps``).
        Rows read back from the database may surface as ``None`` (SQL NULL),
        an empty string, an already-parsed dict, a valid JSON string, or a
        corrupted/non-JSON string (legacy seed data). Every form is coerced to
        a dict without raising, so reads of historical data never break.

        This is the single parse point for the column — all ``AuditLog``
        objects are constructed via ``from_dict`` (called only by ``query``),
        so every read path (governance API, exports, compliance reports)
        benefits. Do not add ``audit_logs`` queries that bypass ``query``.
        """
        if value is None:
            return {}
        if isinstance(value, dict):
            return value
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return {}
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                logger.warning("Unparseable audit log details, ignoring: %r", value)
                return {}
            if isinstance(parsed, dict):
                return parsed
            logger.warning("Audit log details JSON is not an object, ignoring: %r", value)
            return {}
        logger.warning("Unexpected audit log details type %s, ignoring", type(value).__name__)
        return {}


class AuditLogger:
    """
    Audit logging service for enterprise compliance.

    Features:
    - Records all user actions with context
    - Supports querying and filtering
    - Automatic cleanup of old logs
    - Export capabilities for compliance reporting
    """

    def __init__(self, db: Database | None = None):
        """
        Initialize audit logger.

        Args:
            db: Optional Database instance for dependency injection.
        """
        self.db = db or Database()
        # Table structure managed by Alembic migrations

    @staticmethod
    def _normalize_tenant_id(value: Any) -> int | None:
        """Normalize a tenant identifier to a positive integer."""
        if value in (None, "", 0, "0"):
            return None
        try:
            tenant_id = int(value)
        except (TypeError, ValueError):
            return None
        return tenant_id if tenant_id > 0 else None

    def _resolve_tenant_id(
        self, tenant_id: int | None = None, user_id: int | None = None
    ) -> int | None:
        """Resolve tenant scope from an explicit tenant_id or a user record.

        Uses fail-open mode for audit logging to ensure all events are recorded.
        Logs a warning when tenant cannot be resolved.

        Args:
            tenant_id: Explicitly provided tenant ID
            user_id: User ID to look up tenant from

        Returns:
            Resolved tenant ID or None if cannot resolve
        """
        # Try explicit tenant_id first
        normalized = self._normalize_tenant_id(tenant_id)
        if normalized is not None:
            return normalized

        # Try user lookup if user_id provided
        if user_id is not None:
            try:
                row = self.db.fetch_one("SELECT tenant_id FROM users WHERE id = ?", (user_id,))
                if row:
                    user_tenant = self._normalize_tenant_id(row.get("tenant_id"))
                    if user_tenant is not None:
                        return user_tenant
            except Exception as e:
                logger.warning(f"Failed to look up tenant for user {user_id}: {e}")

        # Fail-open: Log warning and return None
        if user_id is not None:
            logger.warning(
                f"Cannot resolve tenant for audit log - tenant_id={tenant_id}, user_id={user_id}. "
                "Recording audit event with tenant_id=NULL."
            )
        return None

    def log(
        self,
        action: str,
        user_id: int | None = None,
        username: str | None = None,
        severity: str = "info",
        resource_type: str = "",
        resource_id: str | None = None,
        details: dict[str, Any] | None = None,
        ip_address: str | None = None,
        user_agent: str | None = None,
        session_id: str | None = None,
        success: bool = True,
        error_message: str | None = None,
        resource_name: str | None = None,
        tenant_id: int | None = None,
    ) -> bool:
        """
        Log an audit event.

        Args:
            action: Action being performed (use AuditAction enum values).
            user_id: ID of the user performing the action.
            username: Username of the user.
            severity: Severity level (info, warning, error, critical).
            resource_type: Type of resource being accessed.
            resource_id: ID of the specific resource.
            details: Additional details about the action.
            ip_address: Client IP address.
            user_agent: Client user agent.
            session_id: Session identifier.
            success: Whether the action was successful.
            error_message: Error message if action failed.
            resource_name: Human-readable name of the resource. Injected into
                details["resource_name"] only when the caller has not already
                set that key (caller-supplied details take precedence).

        Returns:
            bool: True if log was saved successfully.
        """
        try:
            # Inject resource_name without clobbering caller-supplied details:
            # shallow-merge with caller keys winning (setdefault).
            if resource_name:
                details = dict(details or {})
                details.setdefault("resource_name", resource_name)
            # Strip sensitive keys before persisting (Issue #2747)
            if details:
                details = _sanitize_details(details)
            details_json = json.dumps(details) if details else None
            effective_tenant_id = self._resolve_tenant_id(tenant_id=tenant_id, user_id=user_id)

            with self.db.connection() as conn:
                cursor = conn.cursor()
                cursor.execute(
                    adapt_sql("""
                    INSERT INTO audit_logs
                    (timestamp, user_id, username, action, severity, resource_type,
                     resource_id, details, ip_address, user_agent, session_id,
                     success, error_message, tenant_id)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """),
                    (
                        datetime.now(timezone.utc).replace(tzinfo=None),
                        user_id,
                        username,
                        action,
                        severity,
                        resource_type,
                        resource_id,
                        details_json,
                        ip_address,
                        user_agent,
                        session_id,
                        adapt_boolean_value(success),
                        error_message,
                        effective_tenant_id,
                    ),
                )
                conn.commit()

            logger.debug(f"Audit log: {action} by user {username or user_id or 'system'}")
            return True

        except Exception as e:
            logger.error(f"Failed to save audit log: {e}")
            return False

    def log_action(
        self,
        action: AuditAction,
        user_id: int | None = None,
        username: str | None = None,
        resource_name: str | None = None,
        **kwargs,
    ) -> bool:
        """
        Log an audit action using the AuditAction enum.

        Args:
            action: AuditAction enum value.
            user_id: ID of the user.
            username: Username.
            **kwargs: Additional arguments passed to log().
            resource_name: Human-readable resource name, injected into details.

        Returns:
            bool: True if successful.
        """
        return self.log(
            action=action.value,
            user_id=user_id,
            username=username,
            resource_name=resource_name,
            **kwargs,
        )

    def query(
        self,
        user_id: int | None = None,
        username: str | None = None,
        action: str | None = None,
        resource_type: str | None = None,
        severity: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        success: bool | None = None,
        tenant_id: int | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[AuditLog]:
        """
        Query audit logs with filters.

        Args:
            user_id: Filter by user ID.
            username: Filter by username.
            action: Filter by action type.
            resource_type: Filter by resource type.
            severity: Filter by severity.
            start_time: Filter logs after this time.
            end_time: Filter logs before this time.
            success: Filter by success status.
            limit: Maximum number of results.
            offset: Offset for pagination.

        Returns:
            List[AuditLog]: List of matching audit logs.
        """
        conditions = []
        params: list[Any] = []

        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(user_id)

        if username:
            conditions.append("username = ?")
            params.append(username)

        if action:
            conditions.append("action = ?")
            params.append(action)

        if resource_type:
            conditions.append("resource_type = ?")
            params.append(resource_type)

        if severity:
            conditions.append("severity = ?")
            params.append(severity)

        if start_time:
            conditions.append("timestamp >= ?")
            params.append(start_time)

        if end_time:
            conditions.append("timestamp <= ?")
            params.append(end_time)

        if success is not None:
            conditions.append("success = ?")
            params.append(adapt_boolean_value(success))

        normalized_tenant_id = self._normalize_tenant_id(tenant_id)
        if normalized_tenant_id is not None:
            conditions.append(
                "(tenant_id = ? OR (tenant_id IS NULL AND user_id IN "
                "(SELECT id FROM users WHERE tenant_id = ?)))"
            )
            params.extend([normalized_tenant_id, normalized_tenant_id])

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        query = f"""
            SELECT * FROM audit_logs
            WHERE {where_clause}
            ORDER BY timestamp DESC
            LIMIT ? OFFSET ?
        """

        try:
            rows = self.db.fetch_all(query, tuple(params + [limit, offset]))
        except Exception as e:
            logger.error(f"Failed to query audit logs: {e}")
            return []

        return [AuditLog.from_dict(row) for row in rows]

    def count(
        self,
        user_id: int | None = None,
        username: str | None = None,
        action: str | None = None,
        resource_type: str | None = None,
        severity: str | None = None,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        tenant_id: int | None = None,
    ) -> int:
        """
        Count audit logs matching filters.

        Args:
            user_id: Filter by user ID.
            username: Filter by username.
            action: Filter by action type.
            resource_type: Filter by resource type.
            severity: Filter by severity.
            start_time: Filter logs after this time.
            end_time: Filter logs before this time.

        Returns:
            int: Count of matching logs.
        """
        conditions = []
        params: list[Any] = []

        if user_id is not None:
            conditions.append("user_id = ?")
            params.append(user_id)

        if username:
            conditions.append("username = ?")
            params.append(username)

        if action:
            conditions.append("action = ?")
            params.append(action)

        if resource_type:
            conditions.append("resource_type = ?")
            params.append(resource_type)

        if severity:
            conditions.append("severity = ?")
            params.append(severity)

        if start_time:
            conditions.append("timestamp >= ?")
            params.append(start_time)

        if end_time:
            conditions.append("timestamp <= ?")
            params.append(end_time)

        normalized_tenant_id = self._normalize_tenant_id(tenant_id)
        if normalized_tenant_id is not None:
            conditions.append(
                "(tenant_id = ? OR (tenant_id IS NULL AND user_id IN "
                "(SELECT id FROM users WHERE tenant_id = ?)))"
            )
            params.extend([normalized_tenant_id, normalized_tenant_id])

        where_clause = " AND ".join(conditions) if conditions else "1=1"

        query = f"SELECT COUNT(*) as count FROM audit_logs WHERE {where_clause}"
        try:
            result = self.db.fetch_one(query, tuple(params))
            return int(result["count"]) if result else 0
        except Exception as e:
            logger.error(f"Failed to count audit logs: {e}")
            return 0

    def get_user_activity(
        self, user_id: int, days: int = 30, tenant_id: int | None = None
    ) -> dict[str, Any]:
        """
        Get activity summary for a user.

        Args:
            user_id: User ID.
            days: Number of days to look back.

        Returns:
            Dict with activity summary.
        """
        start_time = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

        logs = self.query(
            user_id=user_id,
            start_time=start_time,
            tenant_id=tenant_id,
            limit=1000,
        )

        # Group by action
        action_counts: dict[str, int] = {}
        for log in logs:
            action_counts[log.action] = action_counts.get(log.action, 0) + 1

        return {
            "user_id": user_id,
            "period_days": days,
            "total_actions": len(logs),
            "action_breakdown": action_counts,
            "last_activity": logs[0].to_dict() if logs else None,
        }

    def cleanup_old_logs(self, days: int = 90) -> int:
        """
        Delete audit logs older than specified days.

        Args:
            days: Number of days to keep.

        Returns:
            int: Number of logs deleted.
        """
        cutoff = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(days=days)

        try:
            with self.db.connection() as conn:
                cursor = conn.cursor()
                cursor.execute("DELETE FROM audit_logs WHERE timestamp < ?", (cutoff,))
                deleted = cursor.rowcount
                conn.commit()

            logger.info(f"Cleaned up {deleted} audit logs older than {days} days")
            return cast("int", deleted)

        except Exception as e:
            logger.error(f"Failed to cleanup audit logs: {e}")
            return 0

    def export_logs(
        self,
        start_time: datetime | None = None,
        end_time: datetime | None = None,
        format: str = "json",
        tenant_id: int | None = None,
    ) -> str:
        """
        Export audit logs for compliance reporting.

        Args:
            start_time: Start of date range.
            end_time: End of date range.
            format: Export format ('json' or 'csv').

        Returns:
            str: Exported data as string.
        """
        logs = self.query(
            start_time=start_time,
            end_time=end_time,
            tenant_id=tenant_id,
            limit=10000,
        )

        if format == "json":
            return json.dumps([log.to_dict() for log in logs], indent=2, default=str)
        elif format == "csv":
            import csv
            import io

            output = io.StringIO()
            writer = csv.writer(output)

            # Header
            writer.writerow(
                [
                    "id",
                    "timestamp",
                    "user_id",
                    "username",
                    "action",
                    "severity",
                    "resource_type",
                    "resource_id",
                    "ip_address",
                    "success",
                    "error_message",
                    "resource_name",
                ]
            )

            # Data
            for log in logs:
                writer.writerow(
                    [
                        log.id,
                        log.timestamp.isoformat() if log.timestamp else "",
                        log.user_id or "",
                        log.username or "",
                        log.action,
                        log.severity,
                        log.resource_type,
                        log.resource_id or "",
                        log.ip_address or "",
                        log.success,
                        log.error_message or "",
                        (
                            log.details.get("resource_name", "")
                            if isinstance(log.details, dict)
                            else ""
                        ),
                    ]
                )

            return output.getvalue()
        else:
            raise ValueError(f"Unsupported format: {format}")


def get_action_categories() -> dict[str, dict[str, Any]]:
    """Return audit action types organized by category.

    This function provides a structured mapping of all AuditAction enum values
    organized by category, including i18n keys for internationalization.

    Returns:
        Dict with category keys, each containing:
        - label: English label for the category
        - i18n_key: Translation key for the category
        - actions: List of action dicts with value, label, i18n_key
    """
    return {
        "auth": {
            "label": "Authentication",
            "i18n_key": "categoryAuth",
            "resource_types": ["session"],
            "actions": [
                {
                    "value": "login",
                    "label": "Login",
                    "i18n_key": "actionLogin",
                },
                {
                    "value": "logout",
                    "label": "Logout",
                    "i18n_key": "actionLogout",
                },
                {
                    "value": "login_failed",
                    "label": "Login Failed",
                    "i18n_key": "actionLoginFailed",
                },
                {
                    "value": "session_expired",
                    "label": "Session Expired",
                    "i18n_key": "actionSessionExpired",
                },
            ],
        },
        "user_management": {
            "label": "User Management",
            "i18n_key": "categoryUserManagement",
            "resource_types": ["user"],
            "actions": [
                {
                    "value": "user_create",
                    "label": "User Create",
                    "i18n_key": "actionUserCreate",
                },
                {
                    "value": "user_update",
                    "label": "User Update",
                    "i18n_key": "actionUserUpdate",
                },
                {
                    "value": "user_delete",
                    "label": "User Delete",
                    "i18n_key": "actionUserDelete",
                },
                {
                    "value": "user_restore",
                    "label": "User Restore",
                    "i18n_key": "actionUserRestore",
                },
                {
                    "value": "user_password_change",
                    "label": "Password Change",
                    "i18n_key": "actionUserPasswordChange",
                },
                {
                    "value": "user_password_change_failed",
                    "label": "Password Change Failed",
                    "i18n_key": "actionUserPasswordChangeFailed",
                },
                {
                    "value": "user_role_change",
                    "label": "Role Change",
                    "i18n_key": "actionUserRoleChange",
                },
                {
                    "value": "user_status_change",
                    "label": "Status Change",
                    "i18n_key": "actionUserStatusChange",
                },
            ],
        },
        "permission": {
            "label": "Permission",
            "i18n_key": "categoryPermission",
            "resource_types": ["user", "project"],
            "actions": [
                {
                    "value": "permission_grant",
                    "label": "Permission Grant",
                    "i18n_key": "actionPermissionGrant",
                },
                {
                    "value": "permission_revoke",
                    "label": "Permission Revoke",
                    "i18n_key": "actionPermissionRevoke",
                },
                {
                    "value": "shared_project_permission_setup_start",
                    "label": "Shared Project Permission Setup Start",
                    "i18n_key": "actionSharedProjectPermissionSetupStart",
                },
                {
                    "value": "shared_project_permission_setup_complete",
                    "label": "Shared Project Permission Setup Complete",
                    "i18n_key": "actionSharedProjectPermissionSetupComplete",
                },
                {
                    "value": "project_user_add",
                    "label": "Project User Add",
                    "i18n_key": "actionProjectUserAdd",
                },
                {
                    "value": "project_user_remove",
                    "label": "Project User Remove",
                    "i18n_key": "actionProjectUserRemove",
                },
                {
                    "value": "project_user_batch_update",
                    "label": "Project User Batch Update",
                    "i18n_key": "actionProjectUserBatchUpdate",
                },
            ],
        },
        "quota": {
            "label": "Quota",
            "i18n_key": "categoryQuota",
            "resource_types": ["quota_alert"],
            "actions": [
                {
                    "value": "quota_update",
                    "label": "Quota Update",
                    "i18n_key": "actionQuotaUpdate",
                },
                {
                    "value": "quota_alert",
                    "label": "Quota Alert",
                    "i18n_key": "actionQuotaAlert",
                },
                {
                    "value": "quota_exceeded",
                    "label": "Quota Exceeded",
                    "i18n_key": "actionQuotaExceeded",
                },
            ],
        },
        "tenant_billing": {
            "label": "Tenant Billing",
            "i18n_key": "categoryTenantBilling",
            "resource_types": ["tenant"],
            "actions": [
                {
                    "value": "tenant_billing_period_reset",
                    "label": "Tenant Billing Period Reset",
                    "i18n_key": "actionTenantBillingPeriodReset",
                },
            ],
        },
        "data": {
            "label": "Data",
            "i18n_key": "categoryData",
            "resource_types": ["analytics_report", "analytics", "data"],
            "actions": [
                {
                    "value": "data_view",
                    "label": "Data View",
                    "i18n_key": "actionDataView",
                },
                {
                    "value": "data_export",
                    "label": "Data Export",
                    "i18n_key": "actionDataExport",
                },
                {
                    "value": "data_import",
                    "label": "Data Import",
                    "i18n_key": "actionDataImport",
                },
                {
                    "value": "data_delete",
                    "label": "Data Delete",
                    "i18n_key": "actionDataDelete",
                },
            ],
        },
        "system": {
            "label": "System",
            "i18n_key": "categorySystem",
            "resource_types": [
                "content_filter",
                "filter_rule",
                "security_settings",
                "ai_agent_settings",
                "tenant_settings",
            ],
            "actions": [
                {
                    "value": "system_config_change",
                    "label": "Config Change",
                    "i18n_key": "actionSystemConfigChange",
                },
                {
                    "value": "system_start",
                    "label": "System Start",
                    "i18n_key": "actionSystemStart",
                },
                {
                    "value": "system_stop",
                    "label": "System Stop",
                    "i18n_key": "actionSystemStop",
                },
            ],
        },
        "content": {
            "label": "Content",
            "i18n_key": "categoryContent",
            "resource_types": ["content"],
            "actions": [
                {
                    "value": "content_blocked",
                    "label": "Content Blocked",
                    "i18n_key": "actionContentBlocked",
                },
                {
                    "value": "content_flagged",
                    "label": "Content Flagged",
                    "i18n_key": "actionContentFlagged",
                },
                {
                    "value": "content_warned",
                    "label": "Content Warned",
                    "i18n_key": "actionContentWarned",
                },
                {
                    "value": "content_redacted",
                    "label": "Content Redacted",
                    "i18n_key": "actionContentRedacted",
                },
            ],
        },
        "agent": {
            "label": "Agent",
            "i18n_key": "categoryAgent",
            "resource_types": ["remote_machine", "agent_token", "usage_report"],
            "actions": [
                {
                    "value": "agent_register",
                    "label": "Agent Register",
                    "i18n_key": "actionAgentRegister",
                },
                {
                    "value": "agent_token_rotate",
                    "label": "Token Rotate",
                    "i18n_key": "actionAgentTokenRotate",
                },
                {
                    "value": "agent_token_revoke",
                    "label": "Token Revoke",
                    "i18n_key": "actionAgentTokenRevoke",
                },
                {
                    "value": "agent_auth_failure",
                    "label": "Auth Failure",
                    "i18n_key": "actionAgentAuthFailure",
                },
                {
                    "value": "agent_reconnect",
                    "label": "Agent Reconnect",
                    "i18n_key": "actionAgentReconnect",
                },
                {
                    "value": "agent_token_rotate_confirmed",
                    "label": "Token Rotate Confirmed",
                    "i18n_key": "actionAgentTokenRotateConfirmed",
                },
                {
                    "value": "agent_token_force_revoked",
                    "label": "Token Force Revoked",
                    "i18n_key": "actionAgentTokenForceRevoked",
                },
                {
                    "value": "usage_report_accepted",
                    "label": "Usage Report Accepted",
                    "i18n_key": "actionUsageReportAccepted",
                },
                {
                    "value": "usage_report_auth_failure",
                    "label": "Usage Report Auth Failure",
                    "i18n_key": "actionUsageReportAuthFailure",
                },
                {
                    "value": "usage_report_binding_mismatch",
                    "label": "Usage Report Binding Mismatch",
                    "i18n_key": "actionUsageReportBindingMismatch",
                },
            ],
        },
        "ssrf_protection": {
            "label": "SSRF Protection",
            "i18n_key": "categorySSRFProtection",
            "resource_types": ["llm_proxy", "allowlist"],
            "actions": [
                {
                    "value": "llm_proxy_url_blocked",
                    "label": "LLM Proxy URL Blocked",
                    "i18n_key": "actionLLMProxyURLBlocked",
                },
                {
                    "value": "allowlist_entry_invalid",
                    "label": "Allowlist Entry Invalid",
                    "i18n_key": "actionAllowlistEntryInvalid",
                },
                {
                    "value": "ip_resolved_mismatch",
                    "label": "IP Resolved Mismatch",
                    "i18n_key": "actionIPResolvedMismatch",
                },
                {
                    "value": "ssrf_config_reset",
                    "label": "SSRF Config Reset",
                    "i18n_key": "actionSSRFConfigReset",
                },
                {
                    "value": "proxy_key_echo_blocked",
                    "label": "Proxy Key Echo Blocked",
                    "i18n_key": "actionProxyKeyEchoBlocked",
                },
            ],
        },
        "external_identity": {
            "label": "External Identity",
            "i18n_key": "categoryExternalIdentity",
            "resource_types": ["external_identity"],
            "actions": [
                {
                    "value": "external_token_issued",
                    "label": "External Token Issued",
                    "i18n_key": "actionExternalTokenIssued",
                },
                # Issue #3500: External issuer policy management
                {
                    "value": "external_issuer_create",
                    "label": "External Issuer Create",
                    "i18n_key": "actionExternalIssuerCreate",
                },
                {
                    "value": "external_issuer_update",
                    "label": "External Issuer Update",
                    "i18n_key": "actionExternalIssuerUpdate",
                },
                {
                    "value": "external_issuer_delete",
                    "label": "External Issuer Delete",
                    "i18n_key": "actionExternalIssuerDelete",
                },
                {
                    "value": "external_issuer_models_update",
                    "label": "External Issuer Models Update",
                    "i18n_key": "actionExternalIssuerModelsUpdate",
                },
                {
                    "value": "external_identity_mapping_create",
                    "label": "External Identity Mapping Create",
                    "i18n_key": "actionExternalIdentityMappingCreate",
                },
                {
                    "value": "external_identity_mapping_delete",
                    "label": "External Identity Mapping Delete",
                    "i18n_key": "actionExternalIdentityMappingDelete",
                },
            ],
        },
        "url_token_security": {
            "label": "URL Token Security",
            "i18n_key": "categoryUrlTokenSecurity",
            "resource_types": ["url_token", "session"],
            "actions": [
                {
                    "value": "query_session_token_rejected",
                    "label": "Query Session Token Rejected",
                    "i18n_key": "actionQuerySessionTokenRejected",
                },
                {
                    "value": "webui_token_in_query_used",
                    "label": "WebUI Token in Query Used",
                    "i18n_key": "actionWebuiTokenInQueryUsed",
                },
                {
                    "value": "proxy_token_in_query_used",
                    "label": "Proxy Token in Query Used",
                    "i18n_key": "actionProxyTokenInQueryUsed",
                },
                {
                    "value": "browser_token_in_query_used",
                    "label": "Browser Token in Query Used",
                    "i18n_key": "actionBrowserTokenInQueryUsed",
                },
                {
                    "value": "url_token_path_violation",
                    "label": "URL Token Path Violation",
                    "i18n_key": "actionUrlTokenPathViolation",
                },
                {
                    "value": "legacy_webui_token_used",
                    "label": "Legacy WebUI Token Used",
                    "i18n_key": "actionLegacyWebuiTokenUsed",
                },
                {
                    "value": "token_leak_suspected",
                    "label": "Token Leak Suspected",
                    "i18n_key": "actionTokenLeakSuspected",
                },
            ],
        },
        "admin_access": {
            "label": "Admin Access",
            "i18n_key": "categoryAdminAccess",
            "resource_types": ["session", "user"],
            "actions": [
                {
                    "value": "admin_cross_tenant_access",
                    "label": "Admin Cross-Tenant Access",
                    "i18n_key": "actionAdminCrossTenantAccess",
                },
                {
                    "value": "admin_global_session_list",
                    "label": "Admin Global Session List",
                    "i18n_key": "actionAdminGlobalSessionList",
                },
            ],
        },
        "smtp_config": {
            "label": "SMTP Configuration",
            "i18n_key": "categorySmtpConfig",
            "resource_types": ["smtp_config"],
            "actions": [
                {
                    "value": "smtp_config_save",
                    "label": "SMTP Config Save",
                    "i18n_key": "actionSmtpConfigSave",
                },
                {
                    "value": "smtp_config_delete",
                    "label": "SMTP Config Delete",
                    "i18n_key": "actionSmtpConfigDelete",
                },
            ],
        },
        "feishu_config": {
            "label": "Feishu Configuration",
            "i18n_key": "categoryFeishuConfig",
            "resource_types": ["feishu_config"],
            "actions": [
                {
                    "value": "feishu_config_save",
                    "label": "Feishu Config Save",
                    "i18n_key": "actionFeishuConfigSave",
                },
                {
                    "value": "feishu_config_delete",
                    "label": "Feishu Config Delete",
                    "i18n_key": "actionFeishuConfigDelete",
                },
            ],
        },
        "notification_integration": {
            "label": "Notification Integration",
            "i18n_key": "categoryNotificationIntegration",
            "resource_types": ["webhook_config", "dingtalk_config"],
            "actions": [
                {
                    "value": "webhook_config_save",
                    "label": "Webhook Config Save",
                    "i18n_key": "actionWebhookConfigSave",
                },
                {
                    "value": "webhook_config_delete",
                    "label": "Webhook Config Delete",
                    "i18n_key": "actionWebhookConfigDelete",
                },
                {
                    "value": "dingtalk_config_save",
                    "label": "DingTalk Config Save",
                    "i18n_key": "actionDingtalkConfigSave",
                },
                {
                    "value": "dingtalk_config_delete",
                    "label": "DingTalk Config Delete",
                    "i18n_key": "actionDingtalkConfigDelete",
                },
            ],
        },
        "tool_account_mapping": {
            "label": "Tool Account Mapping",
            "i18n_key": "categoryToolAccountMapping",
            "resource_types": ["tool_account_mapping"],
            "actions": [
                {
                    "value": "tool_account_mapping_create",
                    "label": "Tool Account Mapping Create",
                    "i18n_key": "actionToolAccountMappingCreate",
                },
                {
                    "value": "tool_account_mapping_update",
                    "label": "Tool Account Mapping Update",
                    "i18n_key": "actionToolAccountMappingUpdate",
                },
                {
                    "value": "tool_account_mapping_delete",
                    "label": "Tool Account Mapping Delete",
                    "i18n_key": "actionToolAccountMappingDelete",
                },
                {
                    "value": "tool_account_mapping_batch",
                    "label": "Tool Account Mapping Batch",
                    "i18n_key": "actionToolAccountMappingBatch",
                },
                # Issue #3273: Tool account mapping verification actions
                {
                    "value": "tool_account_mapping_verify",
                    "label": "Tool Account Mapping Verify",
                    "i18n_key": "actionToolAccountMappingVerify",
                },
                {
                    "value": "tool_account_mapping_verify_batch",
                    "label": "Tool Account Mapping Verify Batch",
                    "i18n_key": "actionToolAccountMappingVerifyBatch",
                },
            ],
        },
        # Issue #3549: LDAP organization sync actions
        "ldap_sync": {
            "label": "LDAP Sync",
            "i18n_key": "categoryLdapSync",
            "resource_types": ["ldap_provider"],
            "actions": [
                {
                    "value": "ldap_org_sync",
                    "label": "LDAP Organization Sync",
                    "i18n_key": "actionLdapOrgSync",
                },
            ],
        },
    }
