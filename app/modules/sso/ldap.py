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
import ssl
from dataclasses import dataclass
from typing import Any, cast

from app.modules.sso.provider import SSOAuthResult, SSOProvider, SSOProviderConfig, SSOUser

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


@dataclass
class LdapGroupMapping:
    """Mapping from LDAP group DN to Open ACE role or team."""

    group_dn: str
    target_type: str  # "role" or "team"
    target_value: str  # role name or team_id
    priority: int = 0  # Higher priority mappings are processed first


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
        return bool(self.config.extra_params.get("use_ssl", default_ssl))

    @property
    def verify_cert(self) -> bool:
        """Whether to verify server certificate."""
        return bool(self.config.extra_params.get("verify_cert", True))

    @property
    def ca_cert_path(self) -> str | None:
        """Get path to CA certificate file."""
        path = self.config.extra_params.get("ca_cert_path")
        return str(path) if path else None

    @property
    def group_mapping_enabled(self) -> bool:
        """Whether group-to-role/team mapping is enabled."""
        return bool(self.config.extra_params.get("group_mapping_enabled", True))

    @property
    def search_bind_mode(self) -> bool:
        """Whether to use service account for searches."""
        return bool(self.config.extra_params.get("search_bind_mode", True))

    @property
    def timeout(self) -> int:
        """Get LDAP operation timeout in seconds."""
        return int(self.config.extra_params.get("timeout", LDAP_TIMEOUT))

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

        Args:
            username: Username to authenticate.
            password: Password to verify.

        Returns:
            SSOAuthResult with user information on success.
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
            logger.error(f"Failed to create LDAP server: {e}")
            return SSOAuthResult(
                success=False,
                error="ldap_connection_failed",
                error_description=str(e),
            )

        user_dn = None
        user_attrs = None

        # Step 1: Find the user DN
        if self.search_bind_mode and self.bind_dn and self.bind_password:
            # Use service account to search for user
            user_dn, user_attrs = self._search_for_user(
                server=server,
                username=username,
            )
            if not user_dn:
                return SSOAuthResult(
                    success=False,
                    error="user_not_found",
                    error_description=f"User '{username}' not found in LDAP directory",
                )

        # Step 2: Authenticate (bind as the user)
        connection = None
        try:
            bind_dn = user_dn if user_dn else self._build_user_dn(username)
            connection = ldap3.Connection(
                server,
                user=bind_dn,
                password=password,
                auto_bind=True,
                receive_timeout=self.timeout,
            )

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
            logger.warning(f"LDAP authentication failed for user '{username}': invalid credentials")
            return SSOAuthResult(
                success=False,
                error="invalid_credentials",
                error_description="Invalid username or password",
            )
        except ldap3.core.exceptions.LDAPBindError as e:
            logger.warning(f"LDAP bind error for user '{username}': {e}")
            return SSOAuthResult(
                success=False,
                error="invalid_credentials",
                error_description="Invalid username or password",
            )
        except ldap3.core.exceptions.LDAPExceptionError as e:
            logger.error(f"LDAP error during authentication: {e}")
            return SSOAuthResult(
                success=False,
                error="ldap_error",
                error_description=str(e),
            )
        except Exception as e:
            logger.error(f"Unexpected error during LDAP authentication: {e}")
            return SSOAuthResult(
                success=False,
                error="authentication_failed",
                error_description=str(e),
            )
        finally:
            if connection is not None:
                try:
                    connection.unbind()
                except Exception:
                    pass

    def _build_server(self) -> Any:
        """Build ldap3 Server object from configuration."""
        import ldap3

        url = self.server_url
        use_ssl = self.use_ssl
        verify_cert = self.verify_cert

        # Parse URL to get host and port
        if url.lower().startswith("ldaps://"):
            host = url[8:].split("/")[0].split(":")[0]
            port = LDAPS_PORT
            if ":" in url[8:].split("/")[0]:
                port = int(url[8:].split("/")[0].split(":")[1])
            use_ssl = True
        elif url.lower().startswith("ldap://"):
            host = url[7:].split("/")[0].split(":")[0]
            port = LDAP_PORT
            if ":" in url[7:].split("/")[0]:
                port = int(url[7:].split("/")[0].split(":")[1])
        else:
            host = url
            port = LDAPS_PORT if use_ssl else LDAP_PORT

        # Build TLS configuration
        tls = None
        if use_ssl:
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

        return ldap3.Server(
            host,
            port=port,
            use_ssl=use_ssl,
            tls=tls,
            connect_timeout=self.timeout,
        )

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
    ) -> tuple[str | None, Any]:
        """Search for user using service account.

        Returns:
            Tuple of (user_dn, user_attributes) or (None, None) if not found.
        """
        import ldap3

        connection = None
        try:
            connection = ldap3.Connection(
                server,
                user=self.bind_dn,
                password=self.bind_password,
                auto_bind=True,
                receive_timeout=self.timeout,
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
                    "*",
                ],
            )

            if not connection.entries:
                return None, None

            entry = connection.entries[0]
            user_dn = entry.entry_dn

            return user_dn, entry

        except ldap3.core.exceptions.LDAPExceptionError as e:
            logger.error(f"LDAP search error: {e}")
            return None, None
        except Exception as e:
            logger.error(f"Unexpected error during LDAP search: {e}")
            return None, None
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

        return SSOUser(
            provider=self.name,
            provider_user_id=user_dn,  # Use DN as unique identifier
            email=email,
            username=username,
            name=display_name or username,
            first_name=first_name,
            last_name=last_name,
            email_verified=True,  # LDAP emails are considered verified
            raw_data={
                "user_dn": user_dn,
                "member_of": member_of,
                "source": "ldap",
            },
        )

    def map_groups_to_role(
        self,
        member_of: list[str],
        current_role: str | None = None,
    ) -> str | None:
        """Map LDAP groups to an Open ACE role.

        Args:
            member_of: List of group DNs the user belongs to.
            current_role: User's current role (to prevent privilege escalation).

        Returns:
            Role name to assign, or None to keep current.
        """
        if not self.group_mapping_enabled:
            return None

        mappings = self.get_group_mappings()
        if not mappings:
            return None

        member_of_lower = [dn.lower() for dn in member_of]

        for mapping in mappings:
            if mapping.target_type != "role":
                continue

            group_dn_lower = mapping.group_dn.lower()
            if any(group_dn_lower in dn_lower for dn_lower in member_of_lower):
                target_role = mapping.target_value

                # Security: prevent privilege escalation
                from app.models.user import ADMIN_ROLES

                if target_role in ADMIN_ROLES and current_role not in ADMIN_ROLES:
                    logger.warning(
                        f"Refusing to map LDAP group {mapping.group_dn} to admin role "
                        f"for non-admin user (current_role={current_role})"
                    )
                    continue

                logger.info(f"LDAP group mapping: {mapping.group_dn} -> role={target_role}")
                return target_role

        return None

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

        member_of_lower = [dn.lower() for dn in member_of]
        team_ids: list[str] = []

        for mapping in mappings:
            if mapping.target_type != "team":
                continue

            group_dn_lower = mapping.group_dn.lower()
            if any(group_dn_lower in dn_lower for dn_lower in member_of_lower):
                team_ids.append(mapping.target_value)
                logger.info(
                    f"LDAP group mapping: {mapping.group_dn} -> team={mapping.target_value}"
                )

        return team_ids

    def test_connection(self) -> tuple[bool, str | None]:
        """Test connection to LDAP server.

        Returns:
            Tuple of (success, error_message).
        """
        try:
            import ldap3
        except ImportError:
            return False, "ldap3 package not installed"

        if not self.server_url or not self.base_dn:
            return False, "LDAP server URL and base DN must be configured"

        connection = None
        try:
            server = self._build_server()

            # Test anonymous or service account bind
            if self.bind_dn and self.bind_password:
                connection = ldap3.Connection(
                    server,
                    user=self.bind_dn,
                    password=self.bind_password,
                    auto_bind=True,
                    receive_timeout=self.timeout,
                )
            else:
                connection = ldap3.Connection(
                    server,
                    auto_bind=True,
                    receive_timeout=self.timeout,
                )

            # Test search on base DN
            connection.search(
                search_base=self.base_dn,
                search_filter="(objectClass=*)",
                search_scope=ldap3.BASE,
                attributes=["objectClass"],
            )

            return True, None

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
