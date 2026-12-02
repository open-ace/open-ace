"""
LDAP organization sync service.

Synchronizes LDAP/Active Directory groups and users into local Open ACE teams,
team memberships, and SSO identity mappings.

Follows the same pattern as dingtalk_org_sync.py and feishu_org_sync.py.
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any

from app.modules.sso.manager import SSOManager
from app.modules.workspace.collaboration import CollaborationManager
from app.repositories.database import Database, release_postgresql_connection
from app.repositories.user_repo import UserRepository

logger = logging.getLogger(__name__)

LDAP_PROVIDER_NAME = "ldap"
LDAP_PLACEHOLDER_EMAIL_DOMAIN = "ldap.local"

# Stable key for the Postgres advisory lock
_LDAP_SYNC_LOCK_KEY = 77812345678901234

# Bound on username collision retry
_USERNAME_MAX_ATTEMPTS = 100

# Default LDAP page size
LDAP_PAGE_SIZE = 500

# Default sync interval (minutes)
DEFAULT_SYNC_INTERVAL_MINUTES = 60

# Default max runtime (seconds)
DEFAULT_MAX_RUNTIME_SECONDS = 1800


class LdapApiError(RuntimeError):
    """Raised when an LDAP operation fails."""

    def __init__(self, message: str):
        self.message = message
        super().__init__(f"LDAP error: {message}")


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
    email: str | None = None
    display_name: str | None = None
    first_name: str | None = None
    last_name: str | None = None
    group_dns: list[str] = field(default_factory=list)
    is_active: bool = True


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
        }


class LdapOrgSyncService:
    """Synchronize LDAP/AD group data into local users and collaboration teams."""

    _sync_lock = threading.Lock()
    _schedule_lock = threading.Lock()
    _last_scheduled_sync_at: datetime | None = None
    _sync_started_at: datetime | None = None
    _DB_SYNC_LOCK_KEY: int = _LDAP_SYNC_LOCK_KEY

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

        with self._acquire_sync_lock():
            self.__class__._sync_started_at = datetime.now(timezone.utc).replace(tzinfo=None)
            try:
                self._ensure_supporting_tables()

                # Get the LDAP provider
                provider = self.sso_manager.get_provider(provider_name)
                if not provider or not isinstance(provider, LDAPProvider):
                    result.status = SyncStatus.FAILED
                    result.errors.append(f"Provider '{provider_name}' is not a valid LDAP provider")
                    return result

                # Fetch groups and users
                fetch_errors: list[_FetchError] = []
                groups, users = self._fetch_directory_snapshot(
                    provider,
                    warnings=result.warnings,
                    errors=fetch_errors,
                )

                result.groups_seen = len(groups)
                result.users_seen = len(users)

                if fetch_errors:
                    critical_errors = [e for e in fetch_errors if e.is_critical]
                    if critical_errors or not users:
                        result.status = SyncStatus.FAILED
                    else:
                        result.status = SyncStatus.PARTIAL
                    result.errors = [e.message for e in fetch_errors]

                # Create/update teams from groups
                synced_teams_index = self._load_synced_teams(provider_name)
                team_ids_by_group_dn: dict[str, str] = {}

                for group in groups:
                    team_id, created = self._upsert_group_team(
                        group,
                        provider_name,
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
                    seen_provider_user_ids.add(user.dn)
                    user_id, created, linked, updated = self._resolve_local_user(
                        user=user,
                        provider_name=provider_name,
                        tenant_id=effective_tenant_id,
                        result=result,
                    )

                    if user_id is None:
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
                self.__class__._sync_started_at = None

    def maybe_sync_from_scheduler(self) -> LdapOrgSyncResult | None:
        """Run scheduled sync when enabled and interval has elapsed."""
        # Check for enabled LDAP providers with sync configured
        providers = self.sso_manager.list_providers()
        ldap_providers = [
            p for p in providers if p.get("provider_type") == "ldap" and p.get("is_active")
        ]

        if not ldap_providers:
            return None

        # Run sync for each configured provider
        results = []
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
            now = datetime.now(timezone.utc).replace(tzinfo=None)

            if not self._schedule_lock.acquire(blocking=False):
                continue

            try:
                if self._last_scheduled_sync_at and (
                    now - self._last_scheduled_sync_at
                ) < timedelta(minutes=interval_minutes):
                    continue

                result = self.sync_org(
                    provider_name=provider_name,
                    tenant_id=config.get("org_sync_tenant_id"),
                )
                if result.status == SyncStatus.SUCCESS:
                    self.__class__._last_scheduled_sync_at = now
                results.append(result)
            except Exception as e:
                logger.exception(f"Scheduled LDAP sync failed for {provider_name}: {e}")
            finally:
                self._schedule_lock.release()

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
    def _acquire_sync_lock(self):
        """Acquire mutual-exclusion for sync."""
        with self._sync_lock:
            conn = None
            if self.db.is_postgresql:
                conn = self.db.get_connection()
                try:
                    cur = conn.cursor()
                    cur.execute(
                        "SELECT pg_try_advisory_lock(%s)",
                        (self._DB_SYNC_LOCK_KEY,),
                    )
                    ok = cur.fetchone()["pg_try_advisory_lock"]
                    if not ok:
                        raise RuntimeError("Another LDAP org sync is already running")
                    try:
                        yield
                    finally:
                        try:
                            unlock_cur = conn.cursor()
                            unlock_cur.execute(
                                "SELECT pg_advisory_unlock(%s)",
                                (self._DB_SYNC_LOCK_KEY,),
                            )
                        except Exception:
                            logger.warning(
                                f"Failed to release LDAP sync lock key={self._DB_SYNC_LOCK_KEY}",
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

    def _fetch_directory_snapshot(
        self,
        provider,
        warnings: list[str] | None = None,
        errors: list[_FetchError] | None = None,
    ) -> tuple[list[LdapGroup], list[LdapUser]]:
        """Fetch groups and users from LDAP directory."""
        import ldap3

        groups: dict[str, LdapGroup] = {}
        users: dict[str, LdapUser] = {}

        server_url = provider.server_url
        base_dn = provider.base_dn

        if not server_url or not base_dn:
            if errors is not None:
                errors.append(
                    _FetchError(
                        dn=base_dn,
                        error_type="config_error",
                        message="LDAP server URL or base DN not configured",
                        is_critical=True,
                    )
                )
            return [], []

        try:
            server = provider._build_server()

            # Connect with service account
            bind_dn = provider.bind_dn
            bind_password = provider.bind_password

            if not bind_dn or not bind_password:
                if errors is not None:
                    errors.append(
                        _FetchError(
                            dn=base_dn,
                            error_type="config_error",
                            message="LDAP bind DN and password required for org sync",
                            is_critical=True,
                        )
                    )
                return [], []

            connection = ldap3.Connection(
                server,
                user=bind_dn,
                password=bind_password,
                auto_bind=True,
                receive_timeout=provider.timeout,
            )

        except ldap3.core.exceptions.LDAPExceptionError as e:
            if errors is not None:
                errors.append(
                    _FetchError(
                        dn=base_dn,
                        error_type="connection_error",
                        message=f"Failed to connect to LDAP server: {e}",
                        is_critical=True,
                    )
                )
            return [], []

        try:
            # Get group configuration
            group_base_dn = provider.config.extra_params.get("group_base_dn", base_dn)
            group_filter = provider.config.extra_params.get(
                "group_filter",
                "(objectClass=group)",
            )
            group_name_attr = provider.config.extra_params.get(
                "group_name_attr",
                "cn",
            )
            group_member_attr = provider.config.extra_params.get(
                "group_member_attr",
                "member",
            )

            # Fetch groups
            connection.search(
                search_base=group_base_dn,
                search_filter=group_filter,
                attributes=[group_name_attr, group_member_attr, "description", "*"],
                paged_size=LDAP_PAGE_SIZE,
            )

            for entry in connection.entries:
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

            # Get user configuration
            user_base_dn = provider.config.extra_params.get("user_base_dn", base_dn)
            user_filter = provider.config.extra_params.get(
                "user_filter",
                "(objectClass=user)",
            )
            username_attr = provider.username_attr

            # Fetch users
            connection.search(
                search_base=user_base_dn,
                search_filter=user_filter,
                attributes=[
                    username_attr,
                    "mail",
                    "displayName",
                    "givenName",
                    "sn",
                    "memberOf",
                    "userAccountControl",
                    "*",
                ],
                paged_size=LDAP_PAGE_SIZE,
            )

            for entry in connection.entries:
                try:
                    user_dn = entry.entry_dn
                    username = str(entry[username_attr].value) if entry[username_attr] else None

                    if not username:
                        continue

                    email = None
                    if "mail" in entry and entry["mail"]:
                        email = str(entry["mail"].value)

                    display_name = None
                    if "displayName" in entry and entry["displayName"]:
                        display_name = str(entry["displayName"].value)

                    first_name = None
                    if "givenName" in entry and entry["givenName"]:
                        first_name = str(entry["givenName"].value)

                    last_name = None
                    if "sn" in entry and entry["sn"]:
                        last_name = str(entry["sn"].value)

                    group_dns = []
                    if "memberOf" in entry and entry["memberOf"]:
                        group_dns = [str(v) for v in entry["memberOf"].values]

                    # Check if account is disabled (AD userAccountControl)
                    is_active = True
                    if "userAccountControl" in entry and entry["userAccountControl"]:
                        uac = int(entry["userAccountControl"].value)
                        # ACCOUNTDISABLE flag is 0x0002
                        if uac & 0x0002:
                            is_active = False

                    users[user_dn] = LdapUser(
                        dn=user_dn,
                        username=username,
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

        except ldap3.core.exceptions.LDAPExceptionError as e:
            if errors is not None:
                errors.append(
                    _FetchError(
                        dn=base_dn,
                        error_type="search_error",
                        message=f"LDAP search failed: {e}",
                        is_critical=True,
                    )
                )
        finally:
            try:
                connection.unbind()
            except Exception:
                pass

        return list(groups.values()), list(users.values())

    def _upsert_group_team(
        self,
        group: LdapGroup,
        provider_name: str,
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

    def _resolve_local_user(
        self,
        user: LdapUser,
        provider_name: str,
        tenant_id: int,
        result: LdapOrgSyncResult,
    ) -> tuple[int | None, bool, bool, bool]:
        """Resolve or provision a local user for an LDAP user."""
        existing_user_id = self.sso_manager.get_user_by_sso_identity(
            provider_name,
            user.dn,
        )

        created = False
        linked = False
        updated = False

        existing_user = (
            self.user_repo.get_user_by_id(existing_user_id)
            if existing_user_id is not None
            else None
        )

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

        if existing_user is None:
            username = self._build_username(user)
            email = (
                user.email
                or f"{user.dn.split(',')[0].split('=')[1]}@{LDAP_PLACEHOLDER_EMAIL_DOMAIN}"
            )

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
            if self.user_repo.update_user(user_id=existing_user_id, email=user.email):
                updated = True

        # Update active status
        if existing_user.get("is_active") != user.is_active:
            if self.user_repo.update_user(user_id=existing_user_id, is_active=user.is_active):
                updated = True

        # Link SSO identity
        provider_data = {
            "dn": user.dn,
            "username": user.username,
            "email": user.email,
            "display_name": user.display_name,
            "group_dns": user.group_dns,
            "synced_by": f"ldap_org_sync_{provider_name}",
            "synced_at": datetime.now(timezone.utc).replace(tzinfo=None).isoformat(),
            "tenant_id": tenant_id,
        }

        self.sso_manager.link_identity(
            user_id=existing_user_id,
            provider_name=provider_name,
            provider_user_id=user.dn,
            provider_data=provider_data,
        )

        return existing_user_id, created, linked or not created, updated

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
        for team_id, user_id in sorted(to_add):
            local_user = self.user_repo.get_user_by_id(user_id)
            username = str(local_user.get("username") or "") if local_user else ""

            self.db.execute(
                """
                INSERT INTO team_members (team_id, user_id, username, role, joined_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    team_id,
                    user_id,
                    username,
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
