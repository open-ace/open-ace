"""
LDAP organization sync service.

Synchronizes LDAP/Active Directory groups and users into local Open ACE teams,
team memberships, and SSO identity mappings.

Follows the same pattern as dingtalk_org_sync.py and feishu_org_sync.py.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from app.modules.governance.audit_logger import AuditLogger, AuditSeverity
from app.modules.sso.manager import SSOManager
from app.modules.workspace.collaboration import CollaborationManager
from app.repositories.database import Database, release_postgresql_connection
from app.repositories.user_repo import UserRepository

logger = logging.getLogger(__name__)

LDAP_PLACEHOLDER_EMAIL_DOMAIN = "ldap.local"

# Base key for the Postgres advisory lock. Per-provider keys are derived from
# this base so different providers can sync concurrently (Issue #3505 review).
_LDAP_SYNC_LOCK_KEY_BASE = 77812345678901234

# Bound on username collision retry
_USERNAME_MAX_ATTEMPTS = 100

# Default LDAP page size
LDAP_PAGE_SIZE = 500

# Hard bound on pages fetched in one snapshot to avoid unbounded loops
LDAP_MAX_PAGES = 10000

# Default sync interval (minutes)
DEFAULT_SYNC_INTERVAL_MINUTES = 60

# Default max runtime (seconds)
DEFAULT_MAX_RUNTIME_SECONDS = 1800

# RFC 2696 paged results response control OID
_PAGED_RESULTS_CONTROL_OID = "1.2.840.113556.1.4.319"


class SyncAlreadyRunningError(RuntimeError):
    """Raised when another LDAP org sync holds the advisory lock."""


@dataclass
class LdapGroup:
    """LDAP group record used during synchronization."""

    dn: str
    name: str
    member_dns: list[str] = field(default_factory=list)
    description: str | None = None


@dataclass
class LdapUser:
    """LDAP user record used during synchronization."""

    dn: str
    username: str
    provider_user_id: str = ""  # Stable identity (dn or objectGUID); falls back to dn
    email: str | None = None
    display_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    group_dns: list[str] = field(default_factory=list)
    is_active: bool = True

    def identity_values(self) -> set[str]:
        """Return every identity value this user may be known by.

        Both the stable id and the legacy DN are included so that identity
        rekeying (dn -> objectGUID) never makes a user look "missing" during
        the reconcile phase.
        """
        values = {self.dn}
        if self.provider_user_id:
            values.add(self.provider_user_id)
        return values


class SyncStatus(str, Enum):
    """Sync status for LDAP synchronization results."""

    SUCCESS = "success"
    PARTIAL = "partial"
    FAILED = "failed"


@dataclass
class _FetchError:
    """Internal error info for directory fetch failures."""

    dn: str
    error_type: str
    message: str
    is_critical: bool = False


@dataclass
class LdapOrgSyncResult:
    """Summary returned after an LDAP sync run."""

    tenant_id: int
    provider_name: str
    status: SyncStatus = SyncStatus.SUCCESS
    groups_seen: int = 0
    users_seen: int = 0
    teams_created: int = 0
    teams_updated: int = 0
    users_created: int = 0
    users_linked: int = 0
    users_updated: int = 0
    memberships_added: int = 0
    memberships_removed: int = 0
    started_at: str | None = None
    finished_at: str | None = None
    warnings: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    conflicts: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Convert result to a JSON-friendly dictionary."""
        return {
            "tenant_id": self.tenant_id,
            "provider_name": self.provider_name,
            "status": self.status.value,
            "groups_seen": self.groups_seen,
            "users_seen": self.users_seen,
            "teams_created": self.teams_created,
            "teams_updated": self.teams_updated,
            "users_created": self.users_created,
            "users_linked": self.users_linked,
            "users_updated": self.users_updated,
            "memberships_added": self.memberships_added,
            "memberships_removed": self.memberships_removed,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "warnings": list(self.warnings),
            "errors": list(self.errors),
            "conflicts": list(self.conflicts),
        }


def _write_ldap_sync_audit_log(
    result: LdapOrgSyncResult,
    trigger: str,
    user_id: int | None = None,
    username: str | None = None,
    db: Database | None = None,
) -> None:
    """Write an audit log entry for an LDAP organization sync.

    Args:
        result: The sync result containing statistics and status.
        trigger: "manual" or "scheduled".
        user_id: ID of the user who triggered the sync (None for scheduled).
        username: Username of the user who triggered the sync ("scheduler" for scheduled).
        db: Optional Database instance for dependency injection.

    This function catches all exceptions to ensure audit logging failures
    never affect the sync operation itself.
    """
    try:
        # Determine severity based on sync status
        if result.status == SyncStatus.SUCCESS:
            severity = AuditSeverity.INFO.value
            success = True
            error_message = None
        elif result.status == SyncStatus.PARTIAL:
            severity = AuditSeverity.WARNING.value
            success = True
            error_message = None
        else:  # FAILED
            severity = AuditSeverity.ERROR.value
            success = False
            error_message = "; ".join(result.errors) if result.errors else "Sync failed"

        details = {
            "provider_name": result.provider_name,
            "tenant_id": result.tenant_id,
            "status": result.status.value,
            "groups_seen": result.groups_seen,
            "users_seen": result.users_seen,
            "teams_created": result.teams_created,
            "teams_updated": result.teams_updated,
            "users_created": result.users_created,
            "users_linked": result.users_linked,
            "users_updated": result.users_updated,
            "memberships_added": result.memberships_added,
            "memberships_removed": result.memberships_removed,
            "warnings_count": len(result.warnings),
            "errors_count": len(result.errors),
            "conflicts_count": len(result.conflicts),
            "trigger": trigger,
            "started_at": result.started_at,
            "finished_at": result.finished_at,
        }

        audit_logger = AuditLogger(db=db)
        audit_logger.log(
            action="ldap_org_sync",
            user_id=user_id,
            username=username,
            severity=severity,
            resource_type="ldap_provider",
            resource_id=None,
            resource_name=result.provider_name,
            details=details,
            success=success,
            error_message=error_message,
            tenant_id=result.tenant_id,
        )
    except Exception:
        # Audit logging failure must not affect sync result
        logger.warning("Failed to write LDAP sync audit log", exc_info=True)


class LdapOrgSyncService:
    """Synchronize LDAP/AD group data into local users and collaboration teams."""

    _sync_lock = threading.Lock()
    _schedule_lock = threading.Lock()
    # Per-provider scheduling state: multiple LDAP providers must not share
    # a single timestamp (Issue #3505 review P2).
    _last_scheduled_sync_at: dict[str, datetime] = {}
    _sync_started_at: dict[str, datetime] = {}
    _DB_SYNC_LOCK_KEY: int = _LDAP_SYNC_LOCK_KEY_BASE

    @staticmethod
    def lock_key_for_provider(provider_name: str) -> int:
        """Derive a stable, collision-resistant single bigint advisory lock key.

        Kept as a single bigint (not the two-int form) so the existing
        ``split_advisory_key`` helper used by the lock-state/release-lock
        admin endpoints continues to work.
        """
        return int.from_bytes(hashlib.sha256(provider_name.encode()).digest()[:4], "big")

    def __init__(
        self,
        db: Database | None = None,
        user_repo: UserRepository | None = None,
        sso_manager: SSOManager | None = None,
        collaboration_manager: CollaborationManager | None = None,
        config_override: dict[str, Any] | None = None,
    ):
        self.db = db or Database()
        self.user_repo = user_repo or UserRepository(db=self.db)
        self.sso_manager = sso_manager or SSOManager(db=self.db)
        self.collaboration_manager = collaboration_manager or CollaborationManager()
        self.config_override = config_override
        self._connection = None

    def sync_org(self, provider_name: str, tenant_id: int | None = None) -> LdapOrgSyncResult:
        """Run a full LDAP org sync for the specified provider.

        Args:
            provider_name: Name of the LDAP provider to sync.
            tenant_id: Target tenant ID for created users/teams.

        Returns:
            LdapOrgSyncResult with sync statistics.
        """
        from app.modules.sso.ldap import LDAPProvider

        config = self._get_ldap_config(provider_name)
        if not config:
            raise ValueError(f"LDAP provider '{provider_name}' not found or not configured")

        effective_tenant_id = tenant_id or config.get("org_sync_tenant_id")
        if effective_tenant_id is None:
            raise ValueError(
                f"LDAP sync not configured for provider '{provider_name}'. "
                "Configure org_sync_tenant_id in provider settings."
            )
        effective_tenant_id = int(effective_tenant_id)

        result = LdapOrgSyncResult(
            tenant_id=effective_tenant_id,
            provider_name=provider_name,
            started_at=datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
        )

        with self._acquire_sync_lock(provider_name):
            self.__class__._sync_started_at[provider_name] = datetime.now(timezone.utc).replace(
                tzinfo=None
            )
            try:
                # Get the LDAP provider (read-only). Supporting tables are only
                # created AFTER the snapshot gate passes so a failed/incomplete
                # snapshot performs zero data writes (Issue #3505 review B1).
                provider = self.sso_manager.get_provider(provider_name)
                if not provider or not isinstance(provider, LDAPProvider):
                    result.status = SyncStatus.FAILED
                    result.errors.append(f"Provider '{provider_name}' is not a valid LDAP provider")
                    result.finished_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                    return result

                # Fetch groups and users (LDAP read only)
                fetch_errors: list[_FetchError] = []
                groups, users, snapshot_complete = self._fetch_directory_snapshot(
                    provider,
                    warnings=result.warnings,
                    errors=fetch_errors,
                )

                result.groups_seen = len(groups)
                result.users_seen = len(users)

                # Snapshot integrity gate: an incomplete snapshot must never
                # reach the reconcile phase, otherwise every user past the
                # first LDAP page would be deactivated.
                if not snapshot_complete or fetch_errors:
                    if not fetch_errors:
                        fetch_errors.append(
                            _FetchError(
                                dn="",
                                error_type="incomplete_snapshot",
                                message="LDAP directory snapshot incomplete (pagination aborted)",
                                is_critical=True,
                            )
                        )
                    result.status = SyncStatus.FAILED
                    result.errors = [e.message for e in fetch_errors]
                    result.finished_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                    return result

                self._ensure_supporting_tables()
                # Backfill tenant_id on legacy LDAP-managed teams. This is a
                # data write, so it must live after the gate above.
                self._backfill_team_tenant_ids(provider_name, effective_tenant_id)

                # Create/update teams from groups
                synced_teams_index = self._load_synced_teams(provider_name)
                team_ids_by_group_dn: dict[str, str] = {}

                for group in groups:
                    team_id, created = self._upsert_group_team(
                        group,
                        provider_name,
                        tenant_id=effective_tenant_id,
                        existing_teams=synced_teams_index,
                    )
                    team_ids_by_group_dn[group.dn] = team_id
                    if created:
                        result.teams_created += 1
                    else:
                        result.teams_updated += 1

                # Create/update users and memberships
                expected_memberships: set[tuple[str, int]] = set()
                seen_provider_user_ids: set[str] = set()

                for user in users:
                    seen_provider_user_ids.update(user.identity_values())
                    user_id, created, linked, updated = self._resolve_local_user(
                        user=user,
                        provider_name=provider_name,
                        tenant_id=effective_tenant_id,
                        result=result,
                    )

                    if user_id is None:
                        # A conflict entry is skipped entirely; keep every
                        # identity value as "seen" so reconcile never
                        # deactivates the disputed account.
                        seen_provider_user_ids.update(user.identity_values())
                        continue

                    if created:
                        result.users_created += 1
                    elif linked:
                        result.users_linked += 1
                    if updated:
                        result.users_updated += 1

                    # Add memberships
                    for group_dn in user.group_dns:
                        membership_team_id = team_ids_by_group_dn.get(group_dn)
                        if membership_team_id:
                            expected_memberships.add((membership_team_id, user_id))

                # Sync memberships
                self._sync_memberships(
                    expected_memberships=expected_memberships,
                    synced_team_ids=set(team_ids_by_group_dn.values()),
                    result=result,
                )

                # Reconcile removed users
                self._reconcile_removed_users(
                    provider_name=provider_name,
                    seen_provider_user_ids=seen_provider_user_ids,
                    tenant_id=effective_tenant_id,
                    result=result,
                )

                result.finished_at = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
                return result

            finally:
                self.__class__._sync_started_at.pop(provider_name, None)

    def maybe_sync_from_scheduler(self) -> LdapOrgSyncResult | None:
        """Run scheduled sync when enabled and interval has elapsed.

        The scheduler is a trusted system context with no request tenant, so
        we enumerate all active providers here. Each provider's tenant is
        resolved from its own config (org_sync_tenant_id/default_tenant_id)
        and validated inside sync_org; we never pass a fabricated tenant_id.

        Issue #3549: The schedule lock is held only briefly during collection,
        not during sync execution. This allows multiple providers to sync
        concurrently without blocking each other's scheduling.
        """
        # Check for enabled LDAP providers with sync configured
        providers = self.sso_manager.list_providers()
        ldap_providers = [
            p for p in providers if p.get("provider_type") == "ldap" and p.get("is_active")
        ]

        if not ldap_providers:
            return None

        # Phase 1: Collect providers that need sync (brief lock)
        # The schedule lock is held only during collection, not during sync execution.
        providers_to_sync = []
        if self._schedule_lock.acquire(blocking=False):
            try:
                now = datetime.now(timezone.utc).replace(tzinfo=None)
                for provider_info in ldap_providers:
                    provider_name = provider_info.get("name")
                    if not provider_name:
                        continue

                    config = self._get_ldap_config(provider_name)
                    if not config:
                        continue

                    if not bool(config.get("org_sync_enabled", False)):
                        continue

                    # Check interval
                    interval_minutes = max(int(config.get("org_sync_interval_minutes") or 60), 5)
                    last_at = self.__class__._last_scheduled_sync_at.get(provider_name)

                    if last_at and (now - last_at) < timedelta(minutes=interval_minutes):
                        continue  # Interval not elapsed

                    # Mark as scheduled immediately to prevent duplicate scheduling
                    # from subsequent ticks while this tick is still processing
                    self.__class__._last_scheduled_sync_at[provider_name] = now
                    providers_to_sync.append(
                        {
                            "name": provider_name,
                            "tenant_id": config.get("org_sync_tenant_id"),
                        }
                    )
            finally:
                self._schedule_lock.release()  # Release immediately after collection

        if not providers_to_sync:
            return None

        # Phase 2: Execute syncs outside the schedule lock
        # Each provider uses its own advisory lock for mutual exclusion.
        results = []
        for provider_info in providers_to_sync:
            provider_name = provider_info["name"]
            tenant_id = provider_info["tenant_id"]

            try:
                result = self.sync_org(
                    provider_name=provider_name,
                    tenant_id=tenant_id,
                )
                results.append(result)

                # Write audit log for scheduled sync (Issue #3549)
                _write_ldap_sync_audit_log(
                    result=result,
                    trigger="scheduled",
                    user_id=None,
                    username="scheduler",
                    db=self.db,
                )
            except SyncAlreadyRunningError:
                # Advisory lock conflict: another sync is in progress for this provider.
                # The timestamp was already updated during collection, so the next
                # scheduled sync will wait for the interval.
                logger.info(f"Scheduled sync skipped for {provider_name}: sync already running")
            except Exception as e:
                logger.exception(f"Scheduled LDAP sync failed for {provider_name}: {e}")

        return results[0] if results else None

    def _get_ldap_config(self, provider_name: str) -> dict[str, Any] | None:
        """Get configuration for an LDAP provider."""
        if self.config_override:
            return self.config_override.get(provider_name)

        try:
            provider = self.sso_manager.get_provider(provider_name)
            if not provider:
                return None

            config = {
                "server_url": provider.config.extra_params.get("server_url", ""),
                "base_dn": provider.config.extra_params.get("base_dn", ""),
                "org_sync_enabled": bool(
                    provider.config.extra_params.get("org_sync_enabled", False)
                ),
                "org_sync_tenant_id": provider.config.extra_params.get("org_sync_tenant_id")
                or provider.config.tenant_id,
                "org_sync_interval_minutes": int(
                    provider.config.extra_params.get("org_sync_interval_minutes", 60) or 60
                ),
                "org_sync_max_runtime_seconds": int(
                    provider.config.extra_params.get("org_sync_max_runtime_seconds", 1800) or 1800
                ),
            }
            return config

        except Exception as e:
            logger.warning(f"Failed to get LDAP config for {provider_name}: {e}")
            return None

    def _ensure_supporting_tables(self) -> None:
        """Ensure dependent tables exist."""
        self.sso_manager._ensure_tables()
        self.collaboration_manager._ensure_tables()

    @contextmanager
    def _acquire_sync_lock(self, provider_name: str | None = None):
        """Acquire mutual-exclusion for sync.

        The advisory lock key is derived from the provider name so different
        LDAP providers can sync concurrently. It stays a single bigint for
        compatibility with the lock-state/release-lock admin helpers.
        """
        lock_key = (
            self.lock_key_for_provider(provider_name) if provider_name else self._DB_SYNC_LOCK_KEY
        )
        with self._sync_lock:
            conn = None
            if self.db.is_postgresql:
                conn = self.db.get_connection()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT pg_try_advisory_lock(%s)",
                        (lock_key,),
                    )
                    ok = cur.fetchone()["pg_try_advisory_lock"]
                    if not ok:
                        raise SyncAlreadyRunningError("Another LDAP org sync is already running")
                    try:
                        yield
                    finally:
                        try:
                            unlock_cur = conn.cursor()
                            unlock_cur.execute(
                                "SELECT pg_advisory_unlock(%s)",
                                (lock_key,),
                            )
                        except Exception:
                            logger.warning(
                                f"Failed to release LDAP sync lock key={lock_key}",
                                exc_info=True,
                            )
                        try:
                            conn.commit()
                        except Exception:
                            pass
                finally:
                    if conn is not None:
                        release_postgresql_connection(conn)
            else:
                yield

    def _paged_ldap_search(
        self,
        connection: Any,
        search_base: str,
        search_filter: str,
        attributes: list[str],
        errors: list[_FetchError] | None,
    ) -> Iterator[Any]:
        """Yield every entry across all LDAP result pages.

        ldap3 2.9.1 does not expose ``Connection.more_pages`` or
        ``paged_cookies``; the RFC 2696 response cookie lives in
        ``connection.result['controls'][OID]['value']['cookie']``. Each
        ``search`` call replaces ``connection.entries``, so entries must be
        consumed immediately (Issue #3505 review B1).
        """
        cookie: str | None = None
        pages = 0
        while True:
            pages += 1
            if pages > LDAP_MAX_PAGES:
                if errors is not None:
                    errors.append(
                        _FetchError(
                            dn=search_base,
                            error_type="pagination_limit",
                            message="LDAP pagination exceeded MAX_PAGES",
                            is_critical=True,
                        )
                    )
                return
            kwargs: dict[str, Any] = {
                "search_base": search_base,
                "search_filter": search_filter,
                "attributes": attributes,
                "paged_size": LDAP_PAGE_SIZE,
            }
            if cookie:
                kwargs["paged_cookie"] = cookie
            connection.search(**kwargs)
            if connection.result.get("result") != 0:
                if errors is not None:
                    errors.append(
                        _FetchError(
                            dn=search_base,
                            error_type="search_error",
                            message=f"LDAP search failed: {connection.result.get('description')}",
                            is_critical=True,
                        )
                    )
                return
            yield from connection.entries
            try:
                cookie = connection.result["controls"][_PAGED_RESULTS_CONTROL_OID]["value"][
                    "cookie"
                ]
            except (KeyError, TypeError):
                cookie = None
            if not cookie:
                break

    def _fetch_directory_snapshot(
        self,
        provider,
        warnings: list[str] | None = None,
        errors: list[_FetchError] | None = None,
    ) -> tuple[list[LdapGroup], list[LdapUser], bool]:
        """Fetch a complete groups/users snapshot from LDAP.

        Returns the groups, users and a ``snapshot_complete`` flag. When the
        flag is False the caller must abort before touching any data.
        """
        from app.modules.sso.ldap import identity_search_attributes

        groups: dict[str, LdapGroup] = {}
        users: dict[str, LdapUser] = {}
        snapshot_complete = True

        server_url = provider.server_url
        base_dn = provider.base_dn

        def fail(error_type: str, message: str) -> None:
            nonlocal snapshot_complete
            snapshot_complete = False
            if errors is not None:
                errors.append(
                    _FetchError(
                        dn=base_dn,
                        error_type=error_type,
                        message=message,
                        is_critical=True,
                    )
                )

        if not server_url or not base_dn:
            fail("config_error", "LDAP server URL or base DN not configured")
            return [], [], False

        connection = None
        try:
            server = provider._build_server()
            bind_dn = provider.bind_dn
            bind_password = provider.bind_password
            if not bind_dn or not bind_password:
                fail("config_error", "LDAP bind DN and password required for org sync")
                return [], [], False
            connection = provider.open_connection(server, user=bind_dn, password=bind_password)
        except Exception as e:
            fail("connection_error", f"Failed to connect to LDAP server: {e}")
            return [], [], False

        try:
            identity_attr = provider.identity_attr
            # Get group configuration
            group_base_dn = provider.config.extra_params.get("group_base_dn", base_dn)
            group_filter = provider.config.extra_params.get(
                "group_filter",
                "(objectClass=group)",
            )
            group_name_attr = provider.config.extra_params.get("group_name_attr", "cn")
            group_member_attr = provider.config.extra_params.get("group_member_attr", "member")

            for entry in self._paged_ldap_search(
                connection,
                group_base_dn,
                group_filter,
                [group_name_attr, group_member_attr, "description", "*"],
                errors,
            ):
                try:
                    group_dn = entry.entry_dn
                    group_name = (
                        str(entry[group_name_attr].value) if entry[group_name_attr] else group_dn
                    )
                    member_dns = []
                    if entry[group_member_attr]:
                        member_dns = [str(v) for v in entry[group_member_attr].values]
                    description = None
                    if "description" in entry and entry["description"]:
                        description = str(entry["description"].value)
                    groups[group_dn] = LdapGroup(
                        dn=group_dn,
                        name=group_name,
                        member_dns=member_dns,
                        description=description,
                    )
                except Exception as e:
                    msg = f"Failed to parse LDAP group entry: {e}"
                    logger.warning(msg)
                    if warnings is not None:
                        warnings.append(msg)
                    snapshot_complete = False

            # Get user configuration
            user_base_dn = provider.config.extra_params.get("user_base_dn", base_dn)
            # Issue #3542: Use build_sync_user_filter() to handle template placeholders
            user_filter = provider.build_sync_user_filter()
            username_attr = provider.username_attr

            for entry in self._paged_ldap_search(
                connection,
                user_base_dn,
                user_filter,
                [
                    username_attr,
                    *identity_search_attributes(identity_attr),
                    "mail",
                    "displayName",
                    "givenName",
                    "sn",
                    "memberOf",
                    "userAccountControl",
                    "*",
                ],
                errors,
            ):
                try:
                    user_dn = entry.entry_dn
                    username = str(entry[username_attr].value) if entry[username_attr] else None
                    if not username:
                        # A directory entry we cannot identify must abort the
                        # snapshot; silently skipping it would feed the
                        # reconcile phase a false "user missing" signal.
                        snapshot_complete = False
                        msg = f"LDAP user entry {user_dn} has no {username_attr}"
                        logger.warning(msg)
                        if warnings is not None:
                            warnings.append(msg)
                        if errors is not None:
                            errors.append(
                                _FetchError(
                                    dn=user_dn,
                                    error_type="missing_username",
                                    message=msg,
                                    is_critical=True,
                                )
                            )
                        continue

                    email = str(entry["mail"].value) if "mail" in entry and entry["mail"] else None
                    display_name = (
                        str(entry["displayName"].value)
                        if "displayName" in entry and entry["displayName"]
                        else None
                    )
                    first_name = (
                        str(entry["givenName"].value)
                        if "givenName" in entry and entry["givenName"]
                        else None
                    )
                    last_name = str(entry["sn"].value) if "sn" in entry and entry["sn"] else None
                    group_dns = (
                        [str(v) for v in entry["memberOf"].values]
                        if "memberOf" in entry and entry["memberOf"]
                        else []
                    )
                    is_active = True
                    if "userAccountControl" in entry and entry["userAccountControl"]:
                        uac = int(entry["userAccountControl"].value)
                        if uac & 0x0002:  # ACCOUNTDISABLE
                            is_active = False

                    provider_user_id = provider.resolve_provider_user_id(
                        entry, user_dn, identity_attr
                    )
                    users[user_dn] = LdapUser(
                        dn=user_dn,
                        username=username,
                        provider_user_id=provider_user_id,
                        email=email,
                        display_name=display_name,
                        first_name=first_name,
                        last_name=last_name,
                        group_dns=group_dns,
                        is_active=is_active,
                    )
                except Exception as e:
                    msg = f"Failed to parse LDAP user entry: {e}"
                    logger.warning(msg)
                    if warnings is not None:
                        warnings.append(msg)
                    # A skipped user must not trigger "missing user" deactivation.
                    snapshot_complete = False
        except Exception as e:
            fail("search_error", f"LDAP search failed: {e}")
        finally:
            if connection is not None:
                try:
                    connection.unbind()
                except Exception:
                    pass

        return list(groups.values()), list(users.values()), snapshot_complete

    def _upsert_group_team(
        self,
        group: LdapGroup,
        provider_name: str,
        tenant_id: int | None = None,
        existing_teams: dict[str, dict[str, Any]] | None = None,
    ) -> tuple[str, bool]:
        """Create or update a local team representing an LDAP group."""
        if existing_teams is None:
            existing_teams = self._load_synced_teams(provider_name)

        existing = existing_teams.get(group.dn)
        now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()

        settings = {
            "sync_source": f"ldap_{provider_name}",
            "ldap_group_dn": group.dn,
            "ldap_provider": provider_name,
            # Tenant ownership is required so group->team mapping can verify
            # a target team belongs to the provider's tenant (Issue #3505).
            "tenant_id": tenant_id,
        }
        if group.description:
            settings["ldap_group_description"] = group.description
        settings_json = json.dumps(settings, ensure_ascii=False)

        if existing:
            self.db.execute(
                """
                UPDATE teams
                SET name = ?, settings = ?, updated_at = ?
                WHERE team_id = ?
                """,
                (group.name, settings_json, now, existing["team_id"]),
            )
            return str(existing["team_id"]), False

        team_id = str(uuid.uuid4())
        self.db.execute(
            """
            INSERT INTO teams (team_id, name, description, owner_id, settings, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (team_id, group.name, group.description or "", None, settings_json, now, now),
        )

        existing_teams[group.dn] = {
            "team_id": team_id,
            "name": group.name,
            "settings": settings_json,
        }
        return team_id, True

    def _backfill_team_tenant_ids(self, provider_name: str, tenant_id: int) -> None:
        """Backfill tenant_id into settings of legacy LDAP-synced teams.

        Teams created before the tenant field was introduced have no
        ``settings.tenant_id``; without it the login group->team mapping would
        reject every membership. Must only run after the snapshot gate passes.
        """
        synced = self._load_synced_teams(provider_name)
        for row in synced.values():
            settings_raw = row.get("settings")
            try:
                settings = (
                    json.loads(settings_raw) if isinstance(settings_raw, str) else settings_raw
                )
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(settings, dict) or settings.get("tenant_id") is not None:
                continue
            settings["tenant_id"] = tenant_id
            self.db.execute(
                "UPDATE teams SET settings = ? WHERE team_id = ?",
                (json.dumps(settings, ensure_ascii=False), row["team_id"]),
            )

    def _load_synced_teams(self, provider_name: str) -> dict[str, dict[str, Any]]:
        """Return existing teams owned by LDAP org sync for a provider."""
        sync_source = f"ldap_{provider_name}"

        if self.db.is_postgresql:
            query = """
                SELECT team_id, name, settings
                FROM teams
                WHERE settings::jsonb->>'sync_source' = ?
            """
        else:
            query = """
                SELECT team_id, name, settings
                FROM teams
                WHERE json_extract(settings, '$.sync_source') = ?
            """

        rows = self.db.fetch_all(query, (sync_source,))

        synced: dict[str, dict[str, Any]] = {}
        for row in rows:
            settings_raw = row.get("settings")
            if not settings_raw:
                continue
            try:
                settings = (
                    json.loads(settings_raw) if isinstance(settings_raw, str) else settings_raw
                )
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(settings, dict):
                continue

            group_dn = settings.get("ldap_group_dn")
            if group_dn:
                synced[group_dn] = row

        return synced

    @staticmethod
    def _placeholder_email(dn: str) -> str:
        """Build a safe placeholder email from a DN without raising on odd RDNs."""
        local = ""
        try:
            from ldap3.utils.dn import parse_dn

            rdn = parse_dn(dn)
            if rdn:
                # parse_dn returns [(attr, value, type), ...]; use the first value
                local = str(rdn[0][1])
        except Exception:
            local = ""
        if not local:
            # Last-resort fallback: take text after the first '=', if any.
            head = dn.split(",")[0] if dn else ""
            local = head.split("=", 1)[1] if "=" in head else ""
        # Keep only conservative email-local-part characters.
        slug = re.sub(r"[^A-Za-z0-9._%-]+", "", local).strip("._")
        if not slug:
            slug = uuid.uuid4().hex[:12]
        return f"{slug}@{LDAP_PLACEHOLDER_EMAIL_DOMAIN}"

    def _resolve_local_user(
        self,
        user: LdapUser,
        provider_name: str,
        tenant_id: int,
        result: LdapOrgSyncResult,
    ) -> tuple[int | None, bool, bool, bool]:
        """Resolve or provision a local user, with safe DN -> stable-id rekey.

        Identity resolution is a four-branch decision over the stable id
        (``user.provider_user_id``) and the legacy DN (``user.dn``):

        * both present, same user  -> already migrated; drop the legacy row
        * both present, different  -> conflict; skip the entry entirely
        * only stable id present   -> already migrated; continue
        * only legacy DN present   -> atomic rekey; on failure skip
        * neither present          -> create + link

        A skipped entry is recorded in ``result.conflicts`` and its identities
        are kept in the "seen" set by the caller, so reconcile never
        deactivates a disputed account (Issue #3505 review I1).
        """
        stable_id = user.provider_user_id or user.dn
        legacy_dn = user.dn

        stable_row = self.sso_manager.get_identity_row(provider_name, stable_id)
        legacy_row = (
            self.sso_manager.get_identity_row(provider_name, legacy_dn)
            if legacy_dn != stable_id
            else stable_row
        )

        def skip_conflict(reason: str) -> tuple[None, bool, bool, bool]:
            msg = f"Skipped LDAP user {user.dn}: {reason}"
            result.conflicts.append(msg)
            logger.warning(msg)
            return None, False, False, False

        existing_user_id: int | None = None
        rekey_provider_data = self._identity_provider_data(user, provider_name, tenant_id)

        if stable_row and legacy_row:
            stable_uid = int(stable_row["user_id"])
            legacy_uid = int(legacy_row["user_id"])
            if stable_uid != legacy_uid:
                return skip_conflict("stable id and legacy DN resolve to different local users")
            existing_user_id = stable_uid
            if legacy_dn != stable_id:
                # Already migrated: remove the stale DN row so future reconcile
                # never sees two identities for the same person.
                self.sso_manager.delete_identity_row(provider_name, legacy_dn)
        elif stable_row:
            existing_user_id = int(stable_row["user_id"])
        elif legacy_row:
            existing_user_id = int(legacy_row["user_id"])
            if legacy_dn != stable_id:
                if not self.sso_manager.rekey_identity(
                    provider_name,
                    legacy_dn,
                    stable_id,
                    existing_user_id,
                    rekey_provider_data,
                ):
                    return skip_conflict(
                        "stable id is already owned by another identity (rekey refused)"
                    )

        created = False
        linked = False
        updated = False

        existing_user = (
            self.user_repo.get_user_by_id(existing_user_id)
            if existing_user_id is not None
            else None
        )

        # I2: never resurrect a soft-deleted local account via directory sync.
        # The caller keeps this user's identities in the "seen" set, so it will
        # not be deactivated as "missing" either.
        if existing_user and existing_user.get("deleted_at"):
            result.warnings.append(f"Skipped LDAP user {user.dn}: local account is soft-deleted")
            return None, False, False, False

        if existing_user and existing_user.get("tenant_id") not in (None, tenant_id):
            result.warnings.append(
                f"Skipped LDAP user {user.dn}: linked local user belongs to tenant "
                f"{existing_user.get('tenant_id')}, expected tenant {tenant_id}"
            )
            return None, False, False, False

        if existing_user is None and user.email:
            email_user = self.user_repo.get_user_by_email(user.email, include_deleted=False)
            if email_user:
                if email_user.get("tenant_id") not in (None, tenant_id):
                    result.warnings.append(
                        f"Skipped LDAP user {user.dn}: email {user.email} is already "
                        f"owned by tenant {email_user.get('tenant_id')}"
                    )
                    return None, False, False, False
                # Issue #3539: LDAP 同租户 email 冲突采用 fail-closed 跳过策略。
                # 与 DingTalk 不同（DingTalk email 未验证，允许创建新用户），
                # LDAP email 验证状态不确定，为避免账户混乱，安全起见跳过。
                return skip_conflict(
                    f"email {user.email} is already used by another local account "
                    f"in the same tenant (user_id={email_user.get('id')})"
                )

        if existing_user is None:
            username = self._build_username(user)
            email = user.email or self._placeholder_email(user.dn)

            existing_user_id = self.user_repo.create_user(
                username=username,
                email=email,
                password_hash="",
                role="user",
                is_active=user.is_active,
                tenant_id=tenant_id,
            )

            if existing_user_id is None:
                result.warnings.append(f"Failed to create local user for LDAP user {user.dn}")
                return None, False, False, False

            existing_user = self.user_repo.get_user_by_id(existing_user_id)
            created = True
        else:
            existing_user_id = int(existing_user["id"])

        if existing_user is None:
            return None, created, linked, updated

        # Update user info if changed
        current_email = str(existing_user.get("email") or "")
        if user.email and user.email != current_email:
            # Issue #3572: Check if the new email is already used by another user
            email_user = self.user_repo.get_user_by_email(user.email, include_deleted=False)
            if email_user and email_user.get("id") != existing_user_id:
                # Email is occupied by another user
                if email_user.get("tenant_id") not in (None, tenant_id):
                    # Cross-tenant conflict: record warning and skip update
                    result.warnings.append(
                        f"Skipped email update for LDAP user {user.dn}: "
                        f"email {user.email} is already owned by tenant {email_user.get('tenant_id')}"
                    )
                else:
                    # Same-tenant conflict: record to conflicts (fail-closed)
                    result.conflicts.append(
                        f"Skipped email update for LDAP user {user.dn}: "
                        f"email {user.email} is already used by another local account "
                        f"in the same tenant (user_id={email_user.get('id')})"
                    )
            elif self.user_repo.update_user(user_id=existing_user_id, email=user.email):
                updated = True

        if existing_user.get("is_active") != user.is_active:
            if self.user_repo.update_user(user_id=existing_user_id, is_active=user.is_active):
                updated = True

        # Link/or refresh the identity under its stable id.
        self.sso_manager.link_identity(
            user_id=existing_user_id,
            provider_name=provider_name,
            provider_user_id=stable_id,
            provider_data=rekey_provider_data,
        )
        linked = True

        return existing_user_id, created, linked and not created, updated

    def _identity_provider_data(
        self, user: LdapUser, provider_name: str, tenant_id: int
    ) -> dict[str, Any]:
        """Build the provider_data payload stored on an sso_identities row."""
        return {
            "dn": user.dn,
            "provider_user_id": user.provider_user_id,
            "username": user.username,
            "email": user.email,
            "display_name": user.display_name,
            "group_dns": user.group_dns,
            "synced_by": f"ldap_org_sync_{provider_name}",
            "synced_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "tenant_id": tenant_id,
        }

    def _sync_memberships(
        self,
        expected_memberships: set[tuple[str, int]],
        synced_team_ids: set[str],
        result: LdapOrgSyncResult,
    ) -> None:
        """Reconcile team memberships for LDAP-synced teams."""
        if not synced_team_ids:
            return

        placeholders = ",".join("?" for _ in synced_team_ids)
        rows = self.db.fetch_all(
            f"SELECT team_id, user_id, role FROM team_members WHERE team_id IN ({placeholders})",
            tuple(synced_team_ids),
        )

        current_memberships: set[tuple[str, int]] = set()
        for row in rows:
            current_memberships.add((str(row["team_id"]), int(row["user_id"])))

        to_remove = current_memberships - expected_memberships
        for team_id, user_id in to_remove:
            self.db.execute(
                "DELETE FROM team_members WHERE team_id = ? AND user_id = ?",
                (team_id, user_id),
            )
            result.memberships_removed += 1

        to_add = expected_memberships - current_memberships
        if to_add:
            # Batch-load usernames to avoid one SELECT per new member (N+1).
            user_ids = sorted({user_id for _, user_id in to_add})
            user_ph = ",".join("?" for _ in user_ids)
            user_rows = self.db.fetch_all(
                f"SELECT id, username FROM users WHERE id IN ({user_ph})",
                tuple(user_ids),
            )
            usernames = {int(r["id"]): str(r.get("username") or "") for r in user_rows}

            for team_id, user_id in sorted(to_add):
                self.db.execute(
                    """
                    INSERT INTO team_members (team_id, user_id, username, role, joined_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        team_id,
                        user_id,
                        usernames.get(user_id, ""),
                        "member",
                        datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
                    ),
                )
                result.memberships_added += 1

    def _reconcile_removed_users(
        self,
        provider_name: str,
        seen_provider_user_ids: set[str],
        tenant_id: int,
        result: LdapOrgSyncResult,
    ) -> None:
        """Deactivate LDAP-provisioned users who disappeared from the directory."""
        if not seen_provider_user_ids:
            return

        rows = self.db.fetch_all(
            """
            SELECT user_id, provider_user_id, provider_data
            FROM sso_identities
            WHERE provider_name = ?
            """,
            (provider_name,),
        )

        for row in rows:
            provider_user_id = row.get("provider_user_id")
            if not provider_user_id or provider_user_id in seen_provider_user_ids:
                continue

            # Check if this identity was created by org sync
            provider_data_raw = row.get("provider_data")
            try:
                provider_data = (
                    json.loads(provider_data_raw)
                    if isinstance(provider_data_raw, str)
                    else provider_data_raw
                )
            except (TypeError, json.JSONDecodeError):
                provider_data = {}

            if not isinstance(provider_data, dict):
                provider_data = {}

            if not provider_data.get("synced_by", "").startswith("ldap_org_sync"):
                continue

            user_id = row.get("user_id")
            local_user = (
                self.user_repo.get_user_by_id(int(user_id)) if user_id is not None else None
            )

            if local_user and local_user.get("tenant_id") in (None, tenant_id):
                if local_user.get("is_active"):
                    assert user_id is not None  # for mypy
                    self.user_repo.update_user(user_id=int(user_id), is_active=False)
                    result.warnings.append(
                        f"Deactivated LDAP user {provider_user_id}: no longer present in directory"
                    )

    def _build_username(self, user: LdapUser) -> str:
        """Generate a unique username for an LDAP user."""
        base = user.username
        if not base and user.email:
            base = user.email.split("@")[0]
        if not base:
            base = user.dn.split(",")[0].split("=")[-1]

        import re

        slug = re.sub(r"[^a-zA-Z0-9._-]+", "_", base).strip("._-").lower()
        if not slug:
            slug = f"ldap_{user.dn[-8:]}"

        candidate = slug
        for counter in range(1, _USERNAME_MAX_ATTEMPTS):
            if not self.user_repo.get_user_by_username(candidate, include_deleted=False):
                return candidate
            candidate = f"{slug}_{counter}"

        return f"{slug}_{uuid.uuid4().hex[:8]}"
