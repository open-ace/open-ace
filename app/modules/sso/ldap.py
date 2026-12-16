"""
Open ACE - LDAP Provider

LDAP/Active Directory authentication provider for direct directory integration.

Supports:
- Direct bind authentication (username/password against AD/LDAP)
- Group-to-role/team mapping via memberOf attributes
- TLS/SSL connections with certificate verification
- Configurable search bases and user filters
"""

from __future__ import annotations

import logging
import re
import ssl
import uuid
from dataclasses import dataclass
from typing import Any, Literal, cast
from urllib.parse import urlsplit

from app.modules.sso.provider import (
    SSOAuthResult,
    SSOErrorCategory,
    SSOProvider,
    SSOProviderConfig,
    SSOUser,
)
from app.utils.helpers import is_truthy_flag

logger = logging.getLogger(__name__)

# Default LDAP ports
LDAP_PORT = 389
LDAPS_PORT = 636

# Default timeout for LDAP operations (seconds)
LDAP_TIMEOUT = 30

# Common LDAP attribute names
LDAP_ATTR_EMAIL = "mail"
LDAP_ATTR_USERNAME = "sAMAccountName"
LDAP_ATTR_DISPLAY_NAME = "displayName"
LDAP_ATTR_FIRST_NAME = "givenName"
LDAP_ATTR_LAST_NAME = "sn"
LDAP_ATTR_MEMBER_OF = "memberOf"
LDAP_ATTR_UID = "uid"
LDAP_ATTR_CN = "cn"

# Default user object classes to search
DEFAULT_USER_OBJECT_CLASSES = ["person", "user", "inetOrgPerson"]

# Default user filter template
DEFAULT_USER_FILTER = "(&(objectClass={object_class})({username_attr}={username}))"

# Issue #3571: Boolean configuration fields that require consistent string-to-bool parsing
# Must be kept in sync with frontend LDAP_BOOL_FIELDS in SSOSettings.tsx
LDAP_BOOL_FIELDS: frozenset[str] = frozenset(
    [
        "search_bind_mode",
        "group_mapping_enabled",
        "use_ssl",
        "verify_cert",
        "start_tls",
        "allow_plaintext_bind",
    ]
)


def identity_search_attributes(identity_attr: str | None) -> list[str]:
    """Return queryable attributes for the stable identity attribute.

    A DN is an entry name, not a queryable attribute. Requesting it makes AD
    reject the whole search with "invalid attribute type dn". Empty values and
    DN (any case or surrounding whitespace) therefore produce no attribute;
    other names keep their original case for entry lookups.
    """
    attr = (identity_attr or "").strip()
    if not attr or attr.lower() == "dn":
        return []
    return [attr]


def _escape_ldap_dn_value(value: str) -> str:
    r"""Escape special characters in LDAP DN values per RFC 4514.

    Characters that need escaping: , = + < > # ; \ " and leading/trailing spaces.
    """
    if not value:
        return value

    # Escape backslash first (must be done before other escapes)
    result = value.replace("\\", "\\\\")
    # Escape other special characters
    for char in [",", "=", "+", "<", ">", "#", ";", '"']:
        result = result.replace(char, f"\\{ord(char):02x}")
    # Escape leading/trailing spaces
    if result.startswith(" "):
        result = f"\\20{result[1:]}"
    if result.endswith(" "):
        result = f"{result[:-1]}\\20"
    return result


def _escape_ldap_filter_value(value: str) -> str:
    r"""Escape special characters in LDAP filter values per RFC 4515.

    Characters that need escaping: * ( ) \ and NUL.
    """
    if not value:
        return value
    result = value.replace("\\", "\\5c")
    result = result.replace("*", "\\2a")
    result = result.replace("(", "\\28")
    result = result.replace(")", "\\29")
    result = result.replace("\x00", "\\00")
    return result


def dn_matches(configured_dn: str, member_of_dn: str) -> bool:
    """Check if a configured group DN matches a user's memberOf DN.

    This implements DN matching with RDN boundary safety:
    - Exact match: configured DN equals memberOf DN (case-insensitive)
    - Prefix match: memberOf DN starts with "{configured_dn}," (ensures RDN boundary)
    - Inclusion match: memberOf DN contains ",{configured_dn}," or ends with ",{configured_dn}"

    Issue #3545: Prevents false matches like "cn=x" matching "cn=xy,ou=groups".

    Args:
        configured_dn: The group DN configured by administrator.
        member_of_dn: The group DN from user's memberOf attribute.

    Returns:
        True if the DNs match, False otherwise.
    """
    # Handle empty or whitespace-only values
    if not configured_dn or not member_of_dn:
        return False

    # Normalize: strip whitespace and convert to lowercase
    config_lower = configured_dn.strip().lower()
    member_lower = member_of_dn.strip().lower()

    # Check for empty after stripping
    if not config_lower or not member_lower:
        return False

    # 1. Exact match (case-insensitive)
    if config_lower == member_lower:
        return True

    # 2. Prefix match: memberOf starts with "configured_dn,"
    # Example: "cn=x" matches "cn=x,ou=groups,dc=example,dc=com"
    if member_lower.startswith(config_lower + ","):
        return True

    # 3. Suffix inclusion: memberOf ends with ",configured_dn"
    # Example: "ou=groups,dc=example" matches "cn=user,ou=groups,dc=example"
    suffix = "," + config_lower
    if member_lower.endswith(suffix):
        return True

    # 4. Middle inclusion: memberOf contains ",configured_dn,"
    # Example: "ou=admins" matches "cn=john,ou=admins,dc=example"
    return suffix + "," in member_lower


@dataclass
class LdapGroupMapping:
    """Mapping from LDAP group DN to Open ACE role or team."""

    group_dn: str
    target_type: str  # "role" or "team"
    target_value: str  # role name or team_id
    priority: int = 0  # Higher priority mappings are processed first


@dataclass
class LDAPSearchResult:
    """Result of LDAP user search operation.

    Issue #3538: Distinguishes between user not found and directory errors
    to prevent incorrect account lockout during directory outages.
    """

    user_dn: str | None = None
    user_attrs: Any | None = None
    error: str | None = None
    error_category: SSOErrorCategory | None = None

    @property
    def success(self) -> bool:
        """Check if search was successful (found user with no errors)."""
        return self.user_dn is not None and self.error is None


@dataclass
class LDAPTestResult:
    """Result of LDAP connection test operation.

    Issue #3548: Provides structured result for test_connection method,
    supporting different modes (service account vs direct bind).
    """

    success: bool
    error: str | None = None
    details: dict[str, Any] | None = (
        None  # Contains skipped, bind_status, search_status, reachable, etc.
    )


# Valid values for role_demotion_policy
VALID_DEMOTION_POLICIES = {"never", "on_login"}


@dataclass
class RoleMappingResult:
    """Result of LDAP group-to-role mapping.

    Issue #3544: Provides structured return value for role mapping decisions,
    including support for role demotion when configured.

    Attributes:
        role: The mapped role name, or None if no mapping matched.
        action: The action to take: "upgrade", "keep", or "demote".
    """

    role: str | None = None
    action: Literal["upgrade", "keep", "demote"] = "keep"


class LDAPProvider(SSOProvider):
    """LDAP/Active Directory authentication provider.

    Supports direct bind authentication against AD/LDAP servers,
    with optional group-to-role/team mapping.
    """

    def __init__(self, config: SSOProviderConfig):
        """Initialize LDAP provider.

        Args:
            config: Provider configuration with LDAP-specific extra_params:
                - server_url: LDAP server URL (ldap:// or ldaps://)
                - base_dn: Base DN for user searches
                - bind_dn: Optional service account DN for searches
                - bind_password: Optional service account password
                - user_filter: LDAP filter to find users (optional)
                - username_attr: Attribute for username (default: sAMAccountName)
                - use_ssl: Use SSL/TLS (default: True for ldaps://)
                - verify_cert: Verify server certificate (default: True)
                - ca_cert_path: Path to CA certificate file (optional)
                - group_mappings: List of group-to-role/team mappings
                - group_mapping_enabled: Enable group mapping (default: True)
                - search_bind_mode: Use service account for searches (default: True)
                - start_tls: Upgrade ldap:// connections with StartTLS (default: False)
                - identity_attr: Stable identifier attribute, e.g. objectGUID (default: dn)
                - allow_plaintext_bind: Explicitly permit ldap:// without TLS (default: False)
        """
        super().__init__(config)
        self._connection = None
        self._server = None

    @property
    def server_url(self) -> str:
        """Get LDAP server URL."""
        url = self.config.extra_params.get("server_url", "")
        return url if isinstance(url, str) else str(url)

    @property
    def base_dn(self) -> str:
        """Get base DN for user searches."""
        return str(self.config.extra_params.get("base_dn", ""))

    @property
    def bind_dn(self) -> str | None:
        """Get service account bind DN."""
        dn = self.config.extra_params.get("bind_dn")
        return str(dn) if dn else None

    @property
    def bind_password(self) -> str | None:
        """Get service account bind password."""
        # May be stored in client_secret
        if self.config.client_secret:
            if hasattr(self.config.client_secret, "get"):
                return cast("str", self.config.client_secret.get())
            return str(self.config.client_secret)
        return None

    @property
    def user_filter(self) -> str:
        """Get LDAP user filter template."""
        return str(
            self.config.extra_params.get(
                "user_filter",
                DEFAULT_USER_FILTER,
            )
        )

    @property
    def username_attr(self) -> str:
        """Get attribute used for username."""
        return str(self.config.extra_params.get("username_attr", LDAP_ATTR_USERNAME))

    @property
    def use_ssl(self) -> bool:
        """Whether to use SSL/TLS."""
        # Default to True for ldaps:// URLs
        url = self.server_url.lower()
        default_ssl = url.startswith("ldaps://")
        # Issue #3571: Use is_truthy_flag for consistent string-to-bool parsing
        return is_truthy_flag(self.config.extra_params.get("use_ssl", default_ssl))

    @property
    def verify_cert(self) -> bool:
        """Whether to verify server certificate."""
        # Issue #3571: Use is_truthy_flag for consistent string-to-bool parsing
        return is_truthy_flag(self.config.extra_params.get("verify_cert", True))

    @property
    def ca_cert_path(self) -> str | None:
        """Get path to CA certificate file."""
        path = self.config.extra_params.get("ca_cert_path")
        return str(path) if path else None

    @property
    def group_mapping_enabled(self) -> bool:
        """Whether group-to-role/team mapping is enabled.

        Issue #3543: Default value is inferred based on credentials and mappings:
        - If explicitly set, use the explicit value
        - If bind_dn AND password AND group_mappings are all present, default to True
        - Otherwise, default to False
        """
        has_bind_dn = bool(self.bind_dn)
        has_password = bool(self.bind_password)
        return self.infer_group_mapping_enabled(self.config.extra_params, has_bind_dn, has_password)

    @property
    def search_bind_mode(self) -> bool:
        """Whether to use service account for searches.

        Issue #3543: Default value is inferred based on credential presence:
        - If explicitly set, use the explicit value
        - If bind_dn AND password are both present, default to True (service account mode)
        - Otherwise, default to False (direct bind mode)
        """
        has_bind_dn = bool(self.bind_dn)
        has_password = bool(self.bind_password)
        return self.infer_search_bind_mode(self.config.extra_params, has_bind_dn, has_password)

    @property
    def start_tls(self) -> bool:
        """Whether to upgrade an ldap:// connection with StartTLS."""
        # Issue #3571: Use is_truthy_flag for consistent string-to-bool parsing
        return is_truthy_flag(self.config.extra_params.get("start_tls", False))

    @property
    def identity_attr(self) -> str:
        """Attribute used as the stable provider identity (default: dn).

        AD deployments should set this to ``objectGUID`` so that moving a user
        between OUs does not break identity (Issue #3505 review I1).
        """
        value = self.config.extra_params.get("identity_attr", "dn")
        return str(value).strip() if value is not None else ""

    @property
    def timeout(self) -> int:
        """Get LDAP operation timeout in seconds."""
        return int(self.config.extra_params.get("timeout", LDAP_TIMEOUT))

    @property
    def role_demotion_policy(self) -> str:
        """Get the role demotion policy.

        Issue #3544: Controls whether role demotion is allowed during login.

        Returns:
            "never" (default) or "on_login".
        """
        policy = self.config.extra_params.get("role_demotion_policy", "never")
        if not isinstance(policy, str) or policy not in VALID_DEMOTION_POLICIES:
            logger.warning(
                "Invalid role_demotion_policy '%s', defaulting to 'never'",
                policy,
            )
            return "never"
        return policy

    @property
    def role_demotion_default(self) -> str | None:
        """Get the default role for demotion.

        Issue #3544: When role_demotion_policy is "on_login" and no group mapping
        matches, this is the role the user will be demoted to.

        Returns:
            A valid role name, or None to keep the current role.
        """
        default = self.config.extra_params.get("role_demotion_default", "user")
        if default is None:
            # Explicitly set to None means "keep current role"
            return None

        # Validate that the role is in PERSISTABLE_ROLES
        from app.models.user import PERSISTABLE_ROLES

        if not isinstance(default, str) or default not in PERSISTABLE_ROLES:
            logger.warning(
                "Invalid role_demotion_default '%s', defaulting to 'user'",
                default,
            )
            return "user"
        return default

    def build_sync_user_filter(self) -> str:
        """Build a user filter suitable for directory sync (no user-specific placeholders).

        Issue #3542: The user_filter config is a template that supports {username}
        placeholder for login path, but directory sync has no specific user to search.
        This method converts the template filter to a sync-safe filter by:
        1. Replacing {username} with wildcard '*'
        2. Filling {object_class} and {username_attr} placeholders
        3. Falling back to default filter on any error

        Returns:
            A valid LDAP filter string for directory sync.
        """
        raw_filter = self.user_filter
        object_class = self.config.extra_params.get("object_class", "user")

        # Step 1: Replace {username} with wildcard
        # Handle patterns like ({username_attr}={username}) -> ({username_attr}=*)
        if "{username}" in raw_filter:
            # Simple approach: replace all {username} with wildcard
            raw_filter = raw_filter.replace("{username}", "*")

        # Step 2: Fill remaining placeholders
        try:
            result_filter = raw_filter.format(
                object_class=object_class,
                username_attr=self.username_attr,
                username="*",  # Fallback in case any {username} remains
            )

            # Step 3: Validate no unsupported placeholders remain
            remaining_placeholders = set(re.findall(r"\{[^}]+\}", result_filter))
            if remaining_placeholders:
                logger.warning(
                    "user_filter contains unsupported placeholders %s, using default filter",
                    remaining_placeholders,
                )
                return f"(objectClass={object_class})"

            return result_filter

        except (KeyError, ValueError, IndexError) as e:
            logger.warning("Failed to format user_filter for sync: %s, using default", e)
            return f"(objectClass={object_class})"

    @staticmethod
    def validate_user_filter_template(filter_template: str) -> list[str]:
        """Validate user_filter template and return warnings.

        Issue #3542: Warn about potential issues when using template filters.

        Args:
            filter_template: The user_filter template string to validate.

        Returns:
            List of warning messages (non-blocking, informational only).
        """
        warnings: list[str] = []

        if not filter_template:
            return warnings

        # Check for {username} placeholder - will be replaced with wildcard during sync
        if "{username}" in filter_template:
            warnings.append(
                "user_filter contains {username} placeholder; "
                "directory sync will replace it with wildcard (*)"
            )

        # Check for unsupported/unknown placeholders
        supported = {"{object_class}", "{username_attr}", "{username}"}
        found_placeholders = set(re.findall(r"\{[^}]+\}", filter_template))
        unknown = found_placeholders - supported
        if unknown:
            warnings.append(f"Unsupported placeholders in user_filter: {unknown}")

        return warnings

    @staticmethod
    def infer_search_bind_mode(
        extra_params: dict[str, Any] | None,
        has_bind_dn: bool,
        has_password: bool,
    ) -> bool:
        """Infer the effective search_bind_mode value from configuration.

        Issue #3543: Default value is inferred based on credential presence:
        - If explicitly set, return the explicit value
        - If bind_dn AND password are both present, default to True (service account mode)
        - Otherwise, default to False (direct bind mode)

        This ensures consistent behavior between validation layer (routes) and
        runtime layer (provider properties).

        Args:
            extra_params: The extra_params dict from provider configuration.
            has_bind_dn: Whether bind_dn is configured.
            has_password: Whether bind password (client_secret) is configured.

        Returns:
            bool: The effective search_bind_mode value.
        """
        params = extra_params or {}
        explicit = params.get("search_bind_mode")
        if explicit is not None:
            # Issue #3571: Use is_truthy_flag for consistent string-to-bool parsing
            return is_truthy_flag(explicit)
        # Implicit: if bind_dn + password exist, assume service account mode
        return has_bind_dn and has_password

    @staticmethod
    def infer_group_mapping_enabled(
        extra_params: dict[str, Any] | None,
        has_bind_dn: bool,
        has_password: bool,
    ) -> bool:
        """Infer the effective group_mapping_enabled value from configuration.

        Issue #3543: Default value is inferred based on credentials and mappings:
        - If explicitly set, return the explicit value
        - If bind_dn AND password AND group_mappings are all present, default to True
        - Otherwise, default to False

        Args:
            extra_params: The extra_params dict from provider configuration.
            has_bind_dn: Whether bind_dn is configured.
            has_password: Whether bind password (client_secret) is configured.

        Returns:
            bool: The effective group_mapping_enabled value.
        """
        params = extra_params or {}
        explicit = params.get("group_mapping_enabled")
        if explicit is not None:
            # Issue #3571: Use is_truthy_flag for consistent string-to-bool parsing
            return is_truthy_flag(explicit)
        # Implicit: need bind_dn + password + group_mappings for group mapping
        has_mappings = bool(params.get("group_mappings"))
        return has_bind_dn and has_password and has_mappings

    @staticmethod
    def validate_transport(config: dict[str, Any]) -> str | None:
        """Validate transport-security settings in a provider config.

        Returns an error string when the configuration is unsafe/invalid,
        otherwise None. Used by both provider registration and update.

        - ldap:// (no SSL and no StartTLS) requires explicit opt-in via
          ``allow_plaintext_bind``; user passwords would otherwise cross the
          network in cleartext.
        - start_tls combined with ldaps:// / use_ssl is contradictory.
        """
        server_url = str(config.get("server_url", "")).lower()
        # Issue #3571: Use is_truthy_flag for consistent string-to-bool parsing
        use_ssl = is_truthy_flag(config.get("use_ssl", server_url.startswith("ldaps://")))
        start_tls = is_truthy_flag(config.get("start_tls", False))
        allow_plaintext = is_truthy_flag(config.get("allow_plaintext_bind", False))

        if start_tls and (use_ssl or server_url.startswith("ldaps://")):
            return "start_tls cannot be combined with ldaps:// or use_ssl=true"
        is_plaintext = server_url.startswith("ldap://") and not use_ssl and not start_tls
        if is_plaintext and not allow_plaintext:
            return (
                "ldap:// without TLS transmits credentials in cleartext; "
                "enable start_tls, use ldaps://, or set allow_plaintext_bind=true explicitly"
            )
        return None

    @staticmethod
    def resolve_provider_user_id(entry: Any, dn: str, identity_attr: str = "dn") -> str:
        """Return a stable provider_user_id for a directory entry.

        Handles the three forms returned by ldap3/AD:
        - 16-byte bytes/bytearray/memoryview objectGUID -> canonical GUID string
        - ``{GUID}`` or plain GUID text -> normalised lowercase GUID string
        - missing/unsupported attribute -> fall back to the entry DN
        """
        if identity_attr and identity_attr.lower() != "dn":
            raw: Any = None
            try:
                raw = entry[identity_attr].value
            except (KeyError, AttributeError, IndexError, TypeError):
                raw = None

            if isinstance(raw, (bytes, bytearray, memoryview)):
                raw_bytes = bytes(raw)
                if len(raw_bytes) == 16:
                    try:
                        return str(uuid.UUID(bytes_le=raw_bytes))
                    except (ValueError, TypeError):
                        pass
            elif raw is not None:
                text = str(raw).strip()
                candidate = text.strip("{}").lower()
                try:
                    parsed = uuid.UUID(candidate)
                    if str(parsed) == candidate:
                        return candidate
                except (ValueError, AttributeError):
                    pass
        return dn

    def open_connection(
        self,
        server: Any,
        user: str | None = None,
        password: str | None = None,
    ) -> Any:
        """Create and bind an ldap3 connection, optionally with StartTLS.

        StartTLS uses the explicit sequence open -> start_tls -> bind so a
        failed TLS upgrade never falls back to a plaintext bind.
        """
        import ldap3

        if not (self.use_ssl or self.start_tls):
            return ldap3.Connection(
                server,
                user=user,
                password=password,
                auto_bind=True,
                receive_timeout=self.timeout,
            )

        connection = ldap3.Connection(
            server,
            user=user,
            password=password,
            auto_bind=ldap3.AUTO_BIND_NONE,
            receive_timeout=self.timeout,
        )
        try:
            if not connection.open():
                raise ldap3.core.exceptions.LDAPSocketOpenError("failed to open LDAP socket")
            if self.start_tls and not self.use_ssl:
                if not connection.start_tls():
                    raise ldap3.core.exceptions.LDAPStartTLSError("StartTLS negotiation failed")
            if not connection.bind():
                raise ldap3.core.exceptions.LDAPBindError(str(connection.result.get("description")))
            return connection
        except Exception:
            try:
                connection.unbind()
            except Exception:
                pass
            raise

    def get_group_mappings(self) -> list[LdapGroupMapping]:
        """Get group-to-role/team mappings."""
        mappings: list[LdapGroupMapping] = []
        raw_mappings = self.config.extra_params.get("group_mappings", [])
        if not isinstance(raw_mappings, list):
            return mappings

        for m in raw_mappings:
            if not isinstance(m, dict):
                continue
            group_dn = m.get("group_dn") or m.get("groupDn") or m.get("group")
            target_type = m.get("target_type") or m.get("targetType")
            target_value = (
                m.get("target_value") or m.get("targetValue") or m.get("role") or m.get("team_id")
            )
            priority = int(m.get("priority", 0))

            if group_dn and target_type and target_value:
                # Skip role mappings whose target is not a persistable role.
                # An invalid role would later hit the users.role CHECK
                # constraint and break user creation with an opaque error.
                if target_type == "role":
                    from app.models.user import PERSISTABLE_ROLES

                    if str(target_value) not in PERSISTABLE_ROLES:
                        logger.warning(
                            "Ignoring LDAP group mapping to invalid role '%s'", target_value
                        )
                        continue
                mappings.append(
                    LdapGroupMapping(
                        group_dn=str(group_dn),
                        target_type=str(target_type),
                        target_value=str(target_value),
                        priority=priority,
                    )
                )

        # Sort by priority (highest first)
        mappings.sort(key=lambda x: x.priority, reverse=True)
        return mappings

    def get_authorization_url(
        self,
        state: str,
        redirect_uri: str | None = None,
        code_challenge: str | None = None,
        nonce: str | None = None,
    ) -> str:
        """Not used for LDAP - direct authentication."""
        raise NotImplementedError("LDAP provider does not use OAuth authorization flow")

    def exchange_code(
        self,
        code: str,
        redirect_uri: str | None = None,
        code_verifier: str | None = None,
    ) -> SSOAuthResult:
        """Not used for LDAP - direct authentication."""
        raise NotImplementedError("LDAP provider does not use OAuth code exchange")

    def get_user_info(self, access_token: str) -> SSOUser | None:
        """Not used for LDAP - user info obtained during authentication."""
        raise NotImplementedError("LDAP provider does not use OAuth userinfo endpoint")

    def refresh_token(self, refresh_token: str) -> Any:
        """Not used for LDAP - no token refresh."""
        raise NotImplementedError("LDAP provider does not use token refresh")

    def authenticate_user(
        self,
        username: str,
        password: str,
    ) -> SSOAuthResult:
        """Authenticate a user directly against LDAP.

        This is the main authentication method for LDAP providers.

        Issue #3538: Distinguishes between credential errors (should count
        toward lockout) and directory errors (should not count toward lockout).

        Args:
            username: Username to authenticate.
            password: Password to verify.

        Returns:
            SSOAuthResult with user information on success, with error_category
            field set to distinguish error types on failure.
        """
        try:
            import ldap3
        except ImportError:
            logger.error("ldap3 package not installed")
            return SSOAuthResult(
                success=False,
                error="ldap_not_configured",
                error_description="LDAP support is not available. Install ldap3 package.",
            )

        if not self.server_url or not self.base_dn:
            logger.error("LDAP provider not fully configured")
            return SSOAuthResult(
                success=False,
                error="ldap_not_configured",
                error_description="LDAP server URL and base DN must be configured",
            )

        # Build server connection
        try:
            server = self._build_server()
        except Exception as e:
            logger.error(
                f"Failed to create LDAP server: {e}",
                extra={
                    "provider": self.name,
                    "operation": "build_server",
                    "error_type": "ldap_connection_failed",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return SSOAuthResult(
                success=False,
                error="ldap_connection_failed",
                error_description=str(e),
                error_category=SSOErrorCategory.DIRECTORY,
            )

        user_dn = None
        user_attrs = None

        # Step 1: Find the user DN (if search_bind_mode)
        if self.search_bind_mode and self.bind_dn and self.bind_password:
            # Use service account to search for user
            search_result = self._search_for_user(
                server=server,
                username=username,
            )

            # Directory error during search - do not count toward lockout
            if search_result.error_category == SSOErrorCategory.DIRECTORY:
                return SSOAuthResult(
                    success=False,
                    error=search_result.error,
                    error_description="Directory service unavailable",
                    error_category=SSOErrorCategory.DIRECTORY,
                )

            # User not found - credential error
            if not search_result.user_dn:
                return SSOAuthResult(
                    success=False,
                    error="user_not_found",
                    error_description=f"User '{username}' not found in LDAP directory",
                    error_category=SSOErrorCategory.CREDENTIAL,
                )

            user_dn = search_result.user_dn
            user_attrs = search_result.user_attrs

        # Step 2: Authenticate (bind as the user)
        connection = None
        try:
            bind_dn = user_dn if user_dn else self._build_user_dn(username)
            connection = self.open_connection(server, user=bind_dn, password=password)

            # Get user attributes if not already fetched
            if user_attrs is None and user_dn:
                connection.search(
                    search_base=user_dn,
                    search_filter="(objectClass=*)",
                    attributes=[
                        LDAP_ATTR_EMAIL,
                        LDAP_ATTR_USERNAME,
                        LDAP_ATTR_DISPLAY_NAME,
                        LDAP_ATTR_FIRST_NAME,
                        LDAP_ATTR_LAST_NAME,
                        LDAP_ATTR_MEMBER_OF,
                        LDAP_ATTR_CN,
                        *identity_search_attributes(self.identity_attr),
                        "*",
                    ],
                )
                if connection.entries:
                    user_attrs = connection.entries[0]

            # Build SSOUser from attributes
            user = self._build_sso_user(username, user_attrs, bind_dn)

            return SSOAuthResult(
                success=True,
                user=user,
            )

        except ldap3.core.exceptions.LDAPInvalidCredentialsResult:
            # Clear credential error - count toward lockout
            logger.warning(f"LDAP authentication failed for user '{username}': invalid credentials")
            return SSOAuthResult(
                success=False,
                error="invalid_credentials",
                error_description="Invalid username or password",
                error_category=SSOErrorCategory.CREDENTIAL,
            )
        except ldap3.core.exceptions.LDAPBindError as e:
            # LDAPBindError could be credential error or directory error
            # Check connection.result to distinguish
            error_category = SSOErrorCategory.DIRECTORY  # Default to directory error (conservative)
            error_type = "ldap_bind_error"

            if connection and hasattr(connection, "result") and connection.result:
                description = connection.result.get("description", "")
                if description == "invalidCredentials":
                    # This is a credential error
                    error_category = SSOErrorCategory.CREDENTIAL
                    error_type = "invalid_credentials"
                    logger.warning(f"LDAP bind error for user '{username}': invalid credentials")
                else:
                    # Other bind errors are directory errors
                    logger.error(
                        f"LDAP bind error for user '{username}': {e}",
                        extra={
                            "provider": self.name,
                            "operation": "user_bind",
                            "error_type": error_type,
                            "error_category": error_category.value,
                            "username": username,
                        },
                    )
            else:
                logger.error(
                    f"LDAP bind error for user '{username}': {e}",
                    extra={
                        "provider": self.name,
                        "operation": "user_bind",
                        "error_type": error_type,
                        "error_category": error_category.value,
                        "username": username,
                    },
                )

            if error_category == SSOErrorCategory.CREDENTIAL:
                return SSOAuthResult(
                    success=False,
                    error="invalid_credentials",
                    error_description="Invalid username or password",
                    error_category=SSOErrorCategory.CREDENTIAL,
                )
            return SSOAuthResult(
                success=False,
                error="ldap_bind_error",
                error_description="Directory service unavailable",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPStartTLSError as e:
            # StartTLS failure - directory error
            logger.error(
                f"LDAP StartTLS error during authentication: {e}",
                extra={
                    "provider": self.name,
                    "operation": "user_bind_starttls",
                    "error_type": "ldap_starttls_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return SSOAuthResult(
                success=False,
                error="ldap_starttls_error",
                error_description="Directory service unavailable",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPSocketOpenError as e:
            # Connection failure - directory error
            logger.error(
                f"LDAP connection error during authentication: {e}",
                extra={
                    "provider": self.name,
                    "operation": "user_bind_connect",
                    "error_type": "ldap_connection_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return SSOAuthResult(
                success=False,
                error="ldap_connection_error",
                error_description="Directory service unavailable",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPSocketReceiveError as e:
            # Timeout - directory error
            logger.error(
                f"LDAP timeout error during authentication: {e}",
                extra={
                    "provider": self.name,
                    "operation": "user_bind_receive",
                    "error_type": "ldap_timeout_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return SSOAuthResult(
                success=False,
                error="ldap_timeout_error",
                error_description="Directory service unavailable",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPExceptionError as e:
            # Other LDAP errors - directory error (conservative approach)
            logger.error(
                f"LDAP error during authentication: {e}",
                extra={
                    "provider": self.name,
                    "operation": "user_bind",
                    "error_type": "ldap_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return SSOAuthResult(
                success=False,
                error="ldap_error",
                error_description="Directory service unavailable",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except Exception as e:
            # Unexpected errors - directory error (conservative approach)
            logger.error(
                f"Unexpected error during LDAP authentication: {e}",
                extra={
                    "provider": self.name,
                    "operation": "user_bind",
                    "error_type": "ldap_unexpected_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return SSOAuthResult(
                success=False,
                error="ldap_unexpected_error",
                error_description="Directory service unavailable",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        finally:
            if connection is not None:
                try:
                    connection.unbind()
                except Exception:
                    pass

    def _build_server(self) -> Any:
        """Build ldap3 Server object from configuration.

        Issue #3550: Caches the Server object to avoid repeated creation.
        The Server object is thread-safe and can be shared across connections.
        """
        # Issue #3550: Return cached server if available
        if self._server is not None:
            return self._server

        import ldap3

        url = self.server_url
        use_ssl = self.use_ssl
        verify_cert = self.verify_cert

        # Parse URL with urlsplit so IPv6 literals (ldap://[::1]:389) are not
        # split apart by naive ':' handling (Issue #3505 review P2).
        parsed = urlsplit(url)
        scheme = parsed.scheme.lower()
        if scheme in ("ldaps", "ldap"):
            host = parsed.hostname or ""
            port = parsed.port or (LDAPS_PORT if scheme == "ldaps" else LDAP_PORT)
            if scheme == "ldaps":
                use_ssl = True
        else:
            # Backwards compatibility: a bare hostname was accepted before.
            host = url
            port = LDAPS_PORT if use_ssl else LDAP_PORT

        # Build TLS configuration. StartTLS also needs a Tls object even though
        # the socket starts in plaintext; use_ssl handles ldaps:// directly.
        tls = None
        if use_ssl or self.start_tls:
            if verify_cert:
                if self.ca_cert_path:
                    tls = ldap3.Tls(
                        validate=ssl.CERT_REQUIRED,
                        ca_certs_file=self.ca_cert_path,
                    )
                else:
                    tls = ldap3.Tls(
                        validate=ssl.CERT_REQUIRED,
                    )
            else:
                tls = ldap3.Tls(
                    validate=ssl.CERT_NONE,
                )

        # Issue #3550: Cache the server object
        self._server = ldap3.Server(
            host,
            port=port,
            use_ssl=use_ssl,
            tls=tls,
            connect_timeout=self.timeout,
        )
        return self._server

    def _build_user_dn(self, username: str) -> str:
        """Build user DN from username for direct bind.

        Used when search_bind_mode is False.
        """
        username_attr = self.username_attr
        escaped_username = _escape_ldap_dn_value(username)
        return f"{username_attr}={escaped_username},{self.base_dn}"

    def _search_for_user(
        self,
        server: Any,
        username: str,
    ) -> LDAPSearchResult:
        """Search for user using service account.

        Issue #3538: Returns structured result to distinguish between
        user not found (credential error) and directory errors
        (connection failure, bind failure, timeout).

        Returns:
            LDAPSearchResult with user_dn and user_attrs on success,
            or error and error_category on failure.
        """
        import ldap3

        connection = None
        try:
            connection = self.open_connection(
                server,
                user=self.bind_dn,
                password=self.bind_password,
            )

            # Build search filter
            object_class = self.config.extra_params.get("object_class", "user")
            escaped_username = _escape_ldap_filter_value(username)
            search_filter = self.user_filter.format(
                object_class=object_class,
                username_attr=self.username_attr,
                username=escaped_username,
            )

            # Search for user
            connection.search(
                search_base=self.base_dn,
                search_filter=search_filter,
                attributes=[
                    LDAP_ATTR_EMAIL,
                    LDAP_ATTR_USERNAME,
                    LDAP_ATTR_DISPLAY_NAME,
                    LDAP_ATTR_FIRST_NAME,
                    LDAP_ATTR_LAST_NAME,
                    LDAP_ATTR_MEMBER_OF,
                    LDAP_ATTR_CN,
                    *identity_search_attributes(self.identity_attr),
                    "*",
                ],
            )

            if not connection.entries:
                # User not found - this is a credential error
                return LDAPSearchResult(
                    error="user_not_found",
                    error_category=SSOErrorCategory.CREDENTIAL,
                )

            entry = connection.entries[0]
            user_dn = entry.entry_dn

            return LDAPSearchResult(user_dn=user_dn, user_attrs=entry)

        except ldap3.core.exceptions.LDAPBindError:
            # Service account bind failure - directory error
            logger.error(
                "LDAP bind error during user search",
                extra={
                    "provider": self.name,
                    "operation": "search_bind",
                    "error_type": "ldap_bind_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return LDAPSearchResult(
                error="ldap_bind_error",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPStartTLSError:
            # StartTLS failure - directory error
            logger.error(
                "LDAP StartTLS error during user search",
                extra={
                    "provider": self.name,
                    "operation": "search_starttls",
                    "error_type": "ldap_starttls_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return LDAPSearchResult(
                error="ldap_starttls_error",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPSocketOpenError:
            # Connection failure - directory error
            logger.error(
                "LDAP connection error during user search",
                extra={
                    "provider": self.name,
                    "operation": "search_connect",
                    "error_type": "ldap_connection_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return LDAPSearchResult(
                error="ldap_connection_error",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPSocketReceiveError:
            # Timeout - directory error
            logger.error(
                "LDAP timeout error during user search",
                extra={
                    "provider": self.name,
                    "operation": "search_receive",
                    "error_type": "ldap_timeout_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return LDAPSearchResult(
                error="ldap_timeout_error",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except ldap3.core.exceptions.LDAPExceptionError as e:
            # Other LDAP errors - directory error (conservative approach)
            logger.error(
                f"LDAP error during user search: {e}",
                extra={
                    "provider": self.name,
                    "operation": "search",
                    "error_type": "ldap_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return LDAPSearchResult(
                error="ldap_error",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        except Exception as e:
            # Unexpected errors - directory error (conservative approach)
            logger.error(
                f"Unexpected error during LDAP search: {e}",
                extra={
                    "provider": self.name,
                    "operation": "search",
                    "error_type": "ldap_unexpected_error",
                    "error_category": SSOErrorCategory.DIRECTORY.value,
                    "username": username,
                },
            )
            return LDAPSearchResult(
                error="ldap_unexpected_error",
                error_category=SSOErrorCategory.DIRECTORY,
            )
        finally:
            if connection is not None:
                try:
                    connection.unbind()
                except Exception:
                    pass

    def _build_sso_user(
        self,
        username: str,
        user_attrs: Any,
        user_dn: str,
    ) -> SSOUser:
        """Build SSOUser from LDAP attributes."""
        email = None
        display_name = None
        first_name = None
        last_name = None
        member_of: list[str] = []

        if user_attrs:
            # Extract attributes using ldap3's attribute access
            try:
                if hasattr(user_attrs, LDAP_ATTR_EMAIL) and user_attrs[LDAP_ATTR_EMAIL]:
                    email = str(user_attrs[LDAP_ATTR_EMAIL].value)
            except (KeyError, AttributeError, IndexError):
                pass

            try:
                if (
                    hasattr(user_attrs, LDAP_ATTR_DISPLAY_NAME)
                    and user_attrs[LDAP_ATTR_DISPLAY_NAME]
                ):
                    display_name = str(user_attrs[LDAP_ATTR_DISPLAY_NAME].value)
            except (KeyError, AttributeError, IndexError):
                pass

            try:
                if hasattr(user_attrs, LDAP_ATTR_FIRST_NAME) and user_attrs[LDAP_ATTR_FIRST_NAME]:
                    first_name = str(user_attrs[LDAP_ATTR_FIRST_NAME].value)
            except (KeyError, AttributeError, IndexError):
                pass

            try:
                if hasattr(user_attrs, LDAP_ATTR_LAST_NAME) and user_attrs[LDAP_ATTR_LAST_NAME]:
                    last_name = str(user_attrs[LDAP_ATTR_LAST_NAME].value)
            except (KeyError, AttributeError, IndexError):
                pass

            try:
                if hasattr(user_attrs, LDAP_ATTR_MEMBER_OF) and user_attrs[LDAP_ATTR_MEMBER_OF]:
                    member_of = [str(v) for v in user_attrs[LDAP_ATTR_MEMBER_OF].values]
            except (KeyError, AttributeError, IndexError):
                pass

        # Derive name from first/last if no display name
        if not display_name and (first_name or last_name):
            display_name = f"{first_name or ''} {last_name or ''}".strip()

        # Stable identity: objectGUID when configured, DN as fallback. Keep
        # the DN in raw_data so the login path can still rekey legacy rows.
        provider_user_id = self.resolve_provider_user_id(user_attrs, user_dn, self.identity_attr)

        return SSOUser(
            provider=self.name,
            provider_user_id=provider_user_id,
            email=email,
            username=username,
            name=display_name or username,
            first_name=first_name,
            last_name=last_name,
            email_verified=True,  # LDAP emails are considered verified
            raw_data={
                "user_dn": user_dn,
                "provider_user_id": provider_user_id,
                "identity_attr": self.identity_attr,
                "member_of": member_of,
                "source": "ldap",
            },
        )

    def map_groups_to_role(
        self,
        member_of: list[str],
        current_role: str | None = None,
    ) -> RoleMappingResult:
        """Map LDAP groups to an Open ACE role.

        Issue #3544: Returns a structured result indicating the role and action
        to take, supporting role demotion when configured.

        Args:
            member_of: List of group DNs the user belongs to.
            current_role: User's current role (to prevent privilege escalation).

        Returns:
            RoleMappingResult with role and action fields.
        """
        # If group mapping is disabled, keep current role
        if not self.group_mapping_enabled:
            return RoleMappingResult(role=None, action="keep")

        mappings = self.get_group_mappings()
        # If no group mappings configured, keep current role
        if not mappings:
            return RoleMappingResult(role=None, action="keep")

        for mapping in mappings:
            if mapping.target_type != "role":
                continue

            # Issue #3545: Use RDN-boundary-safe DN matching
            matching_dn = None
            for dn in member_of:
                if dn_matches(mapping.group_dn, dn):
                    matching_dn = dn
                    break

            if matching_dn:
                target_role = mapping.target_value

                # Security: prevent privilege escalation
                from app.models.user import ADMIN_ROLES

                if target_role in ADMIN_ROLES and current_role not in ADMIN_ROLES:
                    logger.warning(
                        f"Refusing to map LDAP group {mapping.group_dn} to admin role "
                        f"for non-admin user (current_role={current_role})"
                    )
                    continue

                logger.debug(f"LDAP group DN match: {mapping.group_dn} matched {matching_dn}")
                logger.info(f"LDAP group mapping: {mapping.group_dn} -> role={target_role}")
                return RoleMappingResult(role=target_role, action="upgrade")

        # No matching group found - check demotion policy
        if self.role_demotion_policy == "on_login":
            demotion_role = self.role_demotion_default
            if demotion_role is None:
                # Configured to keep current role when demoting
                logger.info(
                    "LDAP group mapping: no match, policy=on_login, "
                    "demotion_default=None - keeping current role"
                )
                return RoleMappingResult(role=None, action="keep")

            # Check admin role protection for demotion
            from app.models.user import ADMIN_ROLES

            if current_role in ADMIN_ROLES and demotion_role not in ADMIN_ROLES:
                logger.warning(
                    "Refusing to demote admin user (current_role=%s) to non-admin role %s",
                    current_role,
                    demotion_role,
                )
                return RoleMappingResult(role=None, action="keep")

            logger.info(
                "LDAP group mapping: no match, policy=on_login - demoting to role=%s",
                demotion_role,
            )
            return RoleMappingResult(role=demotion_role, action="demote")

        # Default: no match, policy=never - keep current role
        return RoleMappingResult(role=None, action="keep")

    def map_groups_to_teams(
        self,
        member_of: list[str],
    ) -> list[str]:
        """Map LDAP groups to Open ACE team IDs.

        Args:
            member_of: List of group DNs the user belongs to.

        Returns:
            List of team IDs to assign membership to.
        """
        if not self.group_mapping_enabled:
            return []

        mappings = self.get_group_mappings()
        if not mappings:
            return []

        team_ids: list[str] = []

        for mapping in mappings:
            if mapping.target_type != "team":
                continue

            # Issue #3545: Use RDN-boundary-safe DN matching
            for dn in member_of:
                if dn_matches(mapping.group_dn, dn):
                    team_ids.append(mapping.target_value)
                    logger.debug(f"LDAP group DN match: {mapping.group_dn} matched {dn}")
                    logger.info(
                        f"LDAP group mapping: {mapping.group_dn} -> team={mapping.target_value}"
                    )
                    break  # Only add each team once per mapping

        return team_ids

    def test_connection(self) -> tuple[bool, str | None]:
        """Test connection to LDAP server.

        Issue #3548: Refactored to align with login path behavior:
        - search_bind_mode=True with service account: test bind + search permissions
        - search_bind_mode=False or no service account: test socket connectivity only

        Returns:
            Tuple of (success, error_message).
        """
        if not self.server_url or not self.base_dn:
            return False, "LDAP server URL and base DN must be configured"

        has_bind_dn = bool(self.bind_dn)
        has_password = bool(self.bind_password)

        # Scenario C: Mixed configuration error (only bind_dn or only bind_password)
        if has_bind_dn != has_password:
            return False, "bind_dn and bind_password must be configured together"

        # Scenario A: search_bind_mode=True with service account
        if self.search_bind_mode and has_bind_dn and has_password:
            return self._test_service_account_bind_and_search()

        # Scenario B: search_bind_mode=False or no service account
        return self._test_socket_reachable()

    def _test_service_account_bind_and_search(self) -> tuple[bool, str | None]:
        """Test service account bind and search permissions.

        Issue #3548: Used when search_bind_mode=True with service account configured.
        Tests both bind permission and search permission to match login path.
        """
        try:
            import ldap3
        except ImportError:
            return False, "ldap3 package not installed"

        connection = None
        try:
            server = self._build_server()

            # Step 1: Test service account bind
            connection = self.open_connection(
                server,
                user=self.bind_dn,
                password=self.bind_password,
            )

            # Step 2: Test SUBTREE search (1 record, with limits)
            connection.search(
                search_base=self.base_dn,
                search_filter="(objectClass=*)",
                search_scope=ldap3.SUBTREE,
                attributes=[
                    "objectClass",
                    *identity_search_attributes(self.identity_attr),
                ],
                size_limit=1,
                time_limit=self.timeout,
            )

            return True, None

        except ldap3.core.exceptions.LDAPBindError as e:
            return False, f"Service account bind failed: {e}"
        except ldap3.core.exceptions.LDAPSearchError as e:
            return False, f"Service account search failed: {e}"
        except ldap3.core.exceptions.LDAPExceptionError as e:
            return False, f"LDAP error: {e}"
        except Exception as e:
            return False, f"Connection failed: {e}"
        finally:
            if connection is not None:
                try:
                    connection.unbind()
                except Exception:
                    pass

    def _test_socket_reachable(self) -> tuple[bool, str | None]:
        """Test socket connectivity without bind.

        Issue #3548: Used when search_bind_mode=False or no service account.
        Only tests if the LDAP server is reachable via socket.
        """
        try:
            import ldap3
        except ImportError:
            return False, "ldap3 package not installed"

        connection = None
        try:
            server = self._build_server()

            # Create connection without auto_bind
            connection = ldap3.Connection(
                server,
                auto_bind=ldap3.AUTO_BIND_NONE,
                receive_timeout=self.timeout,
            )

            # Only open socket, do not bind
            if not connection.open():
                return False, "Failed to open LDAP socket"

            return True, None

        except ldap3.core.exceptions.LDAPSocketOpenError as e:
            return False, f"Server unreachable: {e}"
        except ldap3.core.exceptions.LDAPExceptionError as e:
            return False, f"LDAP error: {e}"
        except Exception as e:
            return False, f"Connection failed: {e}"
        finally:
            if connection is not None:
                try:
                    connection.unbind()
                except Exception:
                    pass
