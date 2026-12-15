"""
Open ACE - API Key Proxy Service

Provides encrypted storage and proxy token management for LLM API keys.
API keys never leave the server — remote agents receive short-lived proxy tokens
that are exchanged for real keys by the server's LLM proxy endpoint.
"""

import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
from base64 import b64decode, b64encode
from copy import deepcopy
from datetime import datetime, timedelta, timezone

# Issue #2327: Import ActorScope for tenant authorization
from typing import TYPE_CHECKING, Any, cast

from app.modules.workspace.api_key_router import APIKeyRouter
from app.repositories.database import DB_PATH, is_postgresql
from app.utils.datetime_utils import ensure_utc_suffix
from app.utils.security_env import get_encryption_key_material
from app.utils.tool_names import TOOL_NAME_ALIASES, normalize_tool_name

if TYPE_CHECKING:
    from app.auth.decorators import ActorScope

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python < 3.11
    import tomli as tomllib

logger = logging.getLogger(__name__)

# ─────────────────────────────────────────────────────────────────────
# CLI Tools and Protocol Definitions
# Shared with remote-agent/terminal_menu.py and frontend
# ─────────────────────────────────────────────────────────────────────

# CLI tool definitions with protocol mapping
CLI_TOOLS: dict[str, dict[str, str]] = {
    "claude-code": {"name": "Claude Code", "protocol": "anthropic", "env_key": "ANTHROPIC_API_KEY"},
    "qwen-code": {"name": "Qwen Code", "protocol": "openai", "env_key": "OPENAI_API_KEY"},
    "codex-cli": {"name": "Codex", "protocol": "openai", "env_key": "OPENAI_API_KEY"},
    "zcode": {"name": "ZCode", "protocol": "anthropic", "env_key": "ANTHROPIC_API_KEY"},
}

# Provider to protocol mapping
# Multiple providers may use the same protocol (e.g., deepseek, bailian -> openai)
PROTOCOL_MAP: dict[str, str] = {
    # OpenAI-compatible protocol
    "openai": "openai",
    "deepseek": "openai",
    "bailian": "openai",
    # Anthropic-compatible protocol
    "anthropic": "anthropic",
    "zai": "anthropic",
}


def get_protocol_for_provider(provider: str) -> str:
    """Map provider to protocol type."""
    return PROTOCOL_MAP.get(provider, "unknown")


# Issue #3533: versioned base URLs (e.g. .../paas/v4) must not get a second /v1.
_VERSION_SUFFIX_RE = re.compile(r"/v\d+$")


def build_models_url(
    base_url: str | None, default_base: str, *, with_model: str | None = None
) -> str:
    """Build a models endpoint from a provider base URL.

    Handles: no version suffix (``/v1/models`` appended), any ``/vN`` suffix
    (``/vN/models``), trailing slashes, query strings, and a base URL that
    already ends in ``/models`` (left untouched). Used by both model discovery
    and connection testing so the two cannot drift apart (Issue #3533).
    """
    from urllib.parse import urlsplit, urlunsplit

    parts = urlsplit((base_url or default_base).strip())
    target = parts.path.rstrip("/")
    if target.endswith("/models"):
        path = target if with_model is None else f"{target}/{with_model}"
    else:
        prefix = target if _VERSION_SUFFIX_RE.search(target) else f"{target}/v1"
        path = f"{prefix}/models" if with_model is None else f"{prefix}/models/{with_model}"
    return urlunsplit((parts.scheme, parts.netloc, path, parts.query, parts.fragment))


def get_terminal_groups() -> list[dict[str, Any]]:
    """Get terminal model groups with supported CLI tools."""
    groups: dict[str, dict[str, Any]] = {}
    for tool_info in CLI_TOOLS.values():
        protocol = tool_info["protocol"]
        if protocol not in groups:
            # Capitalize protocol name: openai -> OpenAI, anthropic -> Anthropic
            groups[protocol] = {
                "protocol": protocol,
                "label": protocol.capitalize(),
                "tools": [],
            }
        groups[protocol]["tools"].append(tool_info["name"])
    return list(groups.values())


# Environment variable keys that contain API credentials.
# These must NEVER be written to settings.json — they are injected
# via environment variables by the remote agent at process launch time.
# Keep in sync with remote-agent/constants.py.
_SENSITIVE_ENV_KEYS = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
    }
)


def _collect_dynamic_env_keys(settings: dict[str, Any]) -> set[str]:
    """Collect dynamic envKey names from modelProviders entries.

    Qwen Code's modelProviders can specify custom envKey names like
    "ZAI_API_KEY" or "BAILIAN_CODING_PLAN_API_KEY". These must also
    be stripped from the env block to prevent API key leakage.

    Keep in sync with remote-agent/constants.py:collect_dynamic_env_keys().
    """
    dynamic: set[str] = set()
    for provider_models in settings.get("modelProviders", {}).values():
        if isinstance(provider_models, list):
            for model in provider_models:
                if isinstance(model, dict) and isinstance(model.get("envKey"), str):
                    dynamic.add(model["envKey"])
    return dynamic


def _parse_codex_settings(raw_settings: Any, *, raise_on_error: bool = False) -> dict[str, Any]:
    """Parse stored Codex settings from TOML string or dict form."""
    if isinstance(raw_settings, dict):
        return raw_settings.copy()
    if isinstance(raw_settings, str):
        try:
            parsed = tomllib.loads(raw_settings)
        except tomllib.TOMLDecodeError as exc:
            if raise_on_error:
                raise ValueError(f"Invalid Codex settings TOML: {exc}") from exc
            logger.warning("Invalid Codex settings TOML in api_key_store: %s", exc)
            return {}
        if isinstance(parsed, dict):
            return parsed
    return {}


# Issue #3510: guard rails for CLI settings written by the model picker.
MAX_CLI_SETTINGS_CHARS = 100_000
MAX_MODELS_PER_TOOL = 500
MAX_FETCHED_MODELS = 500
MAX_MODEL_ID_CHARS = 256
MAX_MODEL_NAME_CHARS = 200


def extract_tool_model_entries(canonical: str, settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Extract model entries from one tool's settings.

    Issue #3510: shared by :meth:`APIKeyProxyService._extract_models_for_tool`
    (model pool / HA routing) and :func:`validate_cli_settings_payload` (size
    limits) so the two can never drift apart.
    """
    if canonical == "claude":
        env = settings.get("env") or {}
        models: list[dict[str, Any]] = []
        for key in (
            "ANTHROPIC_MODEL",
            "ANTHROPIC_DEFAULT_SONNET_MODEL",
            "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        ):
            value = env.get(key)
            if isinstance(value, str) and value.strip():
                models.append({"id": value.strip(), "name": value.strip()})
        return models

    if canonical == "zcode":
        raw_model = settings.get("model")
        candidates: list[str] = []
        if isinstance(raw_model, dict):
            candidates = [v for v in raw_model.values() if isinstance(v, str)]
        elif isinstance(raw_model, str):
            candidates = [raw_model]
        models = []
        for value in candidates:
            name = value.split("/", 1)[1] if "/" in value else value
            name = name.strip()
            if name:
                models.append({"id": name, "name": name})
        return models

    if canonical == "codex":
        codex_models: list[dict[str, Any]] = []
        seen_codex: set[str] = set()
        top_model = settings.get("model")
        if isinstance(top_model, str) and top_model.strip():
            mid = top_model.strip()
            codex_models.append({"id": mid, "name": mid})
            seen_codex.add(mid)
        for provider in (settings.get("model_providers") or {}).values():
            if isinstance(provider, dict):
                mid = str(provider.get("id") or provider.get("model") or "").strip()
                if mid and mid not in seen_codex:
                    codex_models.append({"id": mid, "name": mid})
                    seen_codex.add(mid)
        return codex_models

    models = []
    for provider_models in (settings.get("modelProviders") or {}).values():
        if not isinstance(provider_models, list):
            continue
        for entry in provider_models:
            if isinstance(entry, dict) and entry.get("id"):
                models.append({"id": entry["id"], "name": entry.get("name") or entry["id"]})
    return models


def validate_cli_settings_payload(raw_cli_settings: str | None) -> str | None:
    """Validate CLI settings payload before storing it."""
    if not raw_cli_settings:
        return None

    if len(raw_cli_settings) > MAX_CLI_SETTINGS_CHARS:
        return f"cli_settings exceeds maximum length of {MAX_CLI_SETTINGS_CHARS} characters"

    try:
        parsed = json.loads(raw_cli_settings)
    except json.JSONDecodeError as exc:
        return f"cli_settings must be valid JSON: {exc}"

    if not isinstance(parsed, dict):
        return "cli_settings must be a JSON object"

    codex_settings = parsed.get("codex-cli")
    if codex_settings is not None:
        if not isinstance(codex_settings, (str, dict)):
            return "codex-cli settings must be a TOML string or object"
        try:
            _parse_codex_settings(codex_settings, raise_on_error=True)
        except ValueError as exc:
            return str(exc)

    # Issue #3510: count models with the same parser used by the model pool.
    # Each canonical tool is checked independently; cross-tool duplicates are
    # intentional (different CLI tools may target different providers).
    counted: set[str] = set()
    for tool_key, tool_settings in parsed.items():
        canonical = normalize_tool_name(tool_key)
        if canonical not in {"claude", "qwen", "codex", "zcode"} or canonical in counted:
            continue
        counted.add(canonical)
        if not isinstance(tool_settings, dict):
            if canonical == "codex":
                tool_settings = _parse_codex_settings(tool_settings)
            else:
                continue
        elif canonical == "codex":
            tool_settings = _parse_codex_settings(tool_settings)
        if len(extract_tool_model_entries(canonical, tool_settings)) > MAX_MODELS_PER_TOOL:
            return f"cli_settings exceeds maximum of {MAX_MODELS_PER_TOOL} models per tool"

    return None


def _param() -> str:
    """Get the correct parameter placeholder for the current database."""
    return "?" if not is_postgresql() else "%s"


def _params(count: int) -> str:
    """Get comma-separated placeholders for multiple parameters."""
    p = _param()
    return ", ".join([p] * count)


class APIKeyProxyService:
    """
    Manages encrypted API key storage and proxy token generation.

    API keys are encrypted using Fernet (AES-128-CBC with HMAC-SHA256) with a
    key derived from the OPENACE_ENCRYPTION_KEY environment variable via SHA-256.
    The same key derivation is shared with smtp_crypto and model_gateway for
    consistent secret management.

    Short-lived proxy tokens are issued to remote agents for authenticating LLM
    proxy calls. Tokens use HMAC-SHA256 signatures (not Fernet) for payload
    flexibility and custom expiry semantics.
    """

    DEFAULT_PROXY_TOKEN_TTL_MINUTES = 240
    # Issue #1822: Minimum TTL for proxy tokens (default 5 minutes)
    MIN_PROXY_TOKEN_TTL_MINUTES = 5
    # Issue #1822: Clock skew tolerance in seconds (default 30 seconds)
    DEFAULT_PROXY_TOKEN_CLOCK_SKEW_SECONDS = 30
    _DEFAULT_PROXY_TOKEN_REUSE_MODE = "multi_use"
    _ALLOWED_PROXY_TOKEN_REUSE_MODES = frozenset({"multi_use", "single_use"})

    def __init__(self, db_path: str | None = None):
        self.db_path = db_path or str(DB_PATH)
        self._encryption_key = self._get_encryption_key()
        self._router = APIKeyRouter()
        self._ensure_tables()
        self._start_proxy_token_cleanup()

    def _get_encryption_key(self) -> bytes:
        """Derive the Fernet encryption key from OPENACE_ENCRYPTION_KEY.

        The environment variable is hashed with SHA-256 to produce a 32-byte
        key, then base64-encoded at encrypt/decrypt time for Fernet
        compatibility. Shared with smtp_crypto and model_gateway.
        """
        key_env = get_encryption_key_material(purpose="API key encryption")
        # Derive a 32-byte key using SHA-256
        return hashlib.sha256(key_env.encode()).digest()

    def _get_connection(self) -> sqlite3.Connection | Any:
        """Get database connection from pool (PostgreSQL) or direct (SQLite)."""
        if is_postgresql():
            # Use global connection pool for PostgreSQL
            from app.repositories.database import get_connection

            return get_connection()
        else:
            conn = sqlite3.connect(self.db_path)
            conn.row_factory = sqlite3.Row
            return conn

    def _ensure_tables(self) -> None:
        """Ensure required tables exist."""
        conn = self._get_connection()
        cursor = conn.cursor()

        id_type = "SERIAL PRIMARY KEY" if is_postgresql() else "INTEGER PRIMARY KEY AUTOINCREMENT"
        bool_true = "BOOLEAN DEFAULT TRUE" if is_postgresql() else "INTEGER DEFAULT 1"
        bool_false = "BOOLEAN DEFAULT FALSE" if is_postgresql() else "INTEGER DEFAULT 0"

        # api_key_store table is created by migration, but ensure it exists for
        # environments that don't run migrations
        # Issue #1894: Added resolved_ips and resolved_at for SSRF protection
        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS api_key_store (
                id {id_type},
                tenant_id INTEGER,
                provider TEXT NOT NULL,
                key_name TEXT NOT NULL,
                encrypted_key TEXT NOT NULL,
                key_hash TEXT NOT NULL,
                base_url TEXT,
                is_active {bool_true},
                created_by INTEGER,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                cli_tools TEXT,
                cli_settings TEXT,
                scope TEXT DEFAULT 'remote',
                priority INTEGER DEFAULT 0,
                weight INTEGER DEFAULT 100,
                resolved_ips TEXT,
                resolved_at TIMESTAMP,
                UNIQUE(tenant_id, provider, key_name)
            )
        """)

        cursor.execute(f"""
            CREATE TABLE IF NOT EXISTS proxy_token_jtis (
                id {id_type},
                jti TEXT NOT NULL UNIQUE,
                token_hash TEXT NOT NULL UNIQUE,
                user_id INTEGER,
                session_id TEXT NOT NULL,
                tenant_id INTEGER,
                provider TEXT NOT NULL,
                session_type TEXT NOT NULL,
                scope TEXT,
                reuse_mode TEXT NOT NULL DEFAULT 'multi_use',
                is_single_use {bool_false} NOT NULL,
                issued_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                expires_at TIMESTAMP NOT NULL,
                first_used_at TIMESTAMP,
                last_used_at TIMESTAMP,
                consumed_at TIMESTAMP,
                revoked_at TIMESTAMP,
                revoke_reason TEXT,
                use_count INTEGER DEFAULT 0 NOT NULL,
                metadata TEXT,
                -- Issue #1822: Track token termination for audit and cleanup
                terminated_at TIMESTAMP,
                termination_reason TEXT
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_proxy_token_jtis_session ON proxy_token_jtis(session_id)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_proxy_token_jtis_expires ON proxy_token_jtis(expires_at)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_proxy_token_jtis_active ON proxy_token_jtis(revoked_at, consumed_at)"
        )

        conn.commit()
        conn.close()

    @staticmethod
    def _row_get(row: Any, key: str, default: Any = None) -> Any:
        """Read a value from sqlite Row / dict / tuple-like objects."""
        if row is None:
            return default
        if isinstance(row, dict):
            return row.get(key, default)
        try:
            return row[key]
        except Exception:
            return default

    def _get_default_proxy_token_ttl_minutes(self, session_type: str) -> int:
        """Return the configured default TTL for a proxy-token session type.

        Issue #1822: Added lower bound clamping with MIN_PROXY_TOKEN_TTL_MINUTES.
        """
        session_env = f"OPENACE_PROXY_TOKEN_TTL_{session_type.upper()}_MINUTES"
        min_ttl_env = os.environ.get("OPENACE_MIN_PROXY_TOKEN_TTL_MINUTES", "").strip()
        min_ttl = self.MIN_PROXY_TOKEN_TTL_MINUTES
        if min_ttl_env:
            try:
                min_ttl = int(min_ttl_env)
            except ValueError:
                logger.warning(
                    "Invalid OPENACE_MIN_PROXY_TOKEN_TTL_MINUTES=%r; using default %d",
                    min_ttl_env,
                    self.MIN_PROXY_TOKEN_TTL_MINUTES,
                )

        for env_name in (session_env, "OPENACE_PROXY_TOKEN_TTL_MINUTES"):
            raw_value = os.environ.get(env_name, "").strip()
            if not raw_value:
                continue
            try:
                parsed = int(raw_value)
            except ValueError:
                logger.warning(
                    "Invalid proxy token TTL override %s=%r; using fallback",
                    env_name,
                    raw_value,
                )
                continue
            if parsed > 0:
                if parsed < min_ttl:
                    logger.warning(
                        "Proxy token TTL %d below minimum %d; clamping to minimum (env=%s)",
                        parsed,
                        min_ttl,
                        env_name,
                    )
                    return min_ttl
                return parsed
            logger.warning(
                "Proxy token TTL override %s=%r must be positive; using fallback",
                env_name,
                raw_value,
            )
        return self.DEFAULT_PROXY_TOKEN_TTL_MINUTES

    def effective_proxy_token_ttl_minutes(self, session_type: str) -> int:
        """Public accessor for the effective default TTL of a session type.

        Issue #3378: the sandboxed isolation probe must compare the SAME
        effective value launch-time tokens are minted with (env overrides,
        clamping, fallback included) instead of re-reading raw environment
        variables — one definition, no drift.
        """
        return self._get_default_proxy_token_ttl_minutes(session_type)

    def _get_clock_skew_seconds(self, session_type: str) -> int:
        """Get clock skew tolerance for the given session type.

        Issue #1822: Provides configurable clock skew tolerance to handle
        multi-pod clock drift scenarios, especially for short-TTL ha_pool tokens.

        Args:
            session_type: The session type (agent, webui, ha_pool, etc.)

        Returns:
            Clock skew tolerance in seconds (default 30).
        """
        # Global default
        default_skew = int(
            os.environ.get(
                "OPENACE_PROXY_TOKEN_CLOCK_SKEW_DEFAULT_SECONDS",
                str(self.DEFAULT_PROXY_TOKEN_CLOCK_SKEW_SECONDS),
            )
        )
        # Session-type specific (e.g., ha_pool may need different tolerance)
        session_env = f"OPENACE_PROXY_TOKEN_CLOCK_SKEW_{session_type.upper()}_SECONDS"
        session_skew = os.environ.get(session_env, "").strip()
        if session_skew:
            try:
                return int(session_skew)
            except ValueError:
                logger.warning(
                    "Invalid clock skew config %s=%r; using default %d",
                    session_env,
                    session_skew,
                    default_skew,
                )
        return default_skew

    def _normalize_proxy_token_reuse_mode(self, reuse_mode: Any) -> str:
        """Normalize the configured token reuse mode."""
        normalized = str(reuse_mode or self._DEFAULT_PROXY_TOKEN_REUSE_MODE).strip().lower()
        if normalized not in self._ALLOWED_PROXY_TOKEN_REUSE_MODES:
            logger.warning(
                "Unknown proxy token reuse_mode=%r; falling back to multi_use", reuse_mode
            )
            return self._DEFAULT_PROXY_TOKEN_REUSE_MODE
        return normalized

    def _decode_proxy_token(self, token: str) -> dict[str, Any] | None:
        """Verify the proxy-token signature and return the payload."""
        import hmac

        try:
            parts = token.split(".")
            if len(parts) != 2:
                return None

            payload_b64, signature = parts
            expected_sig = hmac.new(
                self._encryption_key,
                payload_b64.encode(),
                hashlib.sha256,
            ).hexdigest()

            if not hmac.compare_digest(signature, expected_sig):
                logger.warning("Proxy token signature mismatch")
                return None

            payload = json.loads(b64decode(payload_b64))
            if not isinstance(payload, dict):
                return None
            return cast("dict[str, Any]", payload)
        except Exception as e:
            logger.warning("Failed to decode proxy token: %s", e)
            return None

    def _record_proxy_token_issue(
        self,
        *,
        token: str,
        payload: dict[str, Any],
        expires_at: datetime,
        reuse_mode: str,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        """Persist the server-side lifecycle record for a proxy token."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            token_hash = hashlib.sha256(token.encode()).hexdigest()
            metadata_json = json.dumps(metadata, sort_keys=True) if metadata else None
            is_single_use = reuse_mode == "single_use"
            cursor.execute(
                f"""
                INSERT INTO proxy_token_jtis (
                    jti, token_hash, user_id, session_id, tenant_id, provider,
                    session_type, scope, reuse_mode, is_single_use, expires_at, metadata
                )
                VALUES (
                    {_param()}, {_param()}, {_param()}, {_param()}, {_param()}, {_param()},
                    {_param()}, {_param()}, {_param()}, {_param()}, {_param()}, {_param()}
                )
            """,
                (
                    payload["jti"],
                    token_hash,
                    payload.get("user_id"),
                    payload.get("session_id", ""),
                    payload.get("tenant_id"),
                    payload.get("provider", ""),
                    payload.get("session_type", "agent"),
                    payload.get("scope"),
                    reuse_mode,
                    is_single_use if is_postgresql() else (1 if is_single_use else 0),
                    expires_at.isoformat(),
                    metadata_json,
                ),
            )
            conn.commit()
        finally:
            conn.close()

    def _get_proxy_token_record(self, jti: str) -> dict[str, Any] | None:
        """Load a proxy-token lifecycle record by JTI."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT *
                FROM proxy_token_jtis
                WHERE jti = {_param()}
            """,
                (jti,),
            )
            row = cursor.fetchone()
            return dict(row) if isinstance(row, dict) else (dict(row) if row else None)
        except Exception:
            # sqlite3.Row supports ``dict(row)``, psycopg2 RealDictRow already is dict-like.
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT * FROM proxy_token_jtis WHERE jti = {_param()}",
                (jti,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            if isinstance(row, dict):
                return row
            try:
                return dict(row)
            except Exception:
                return None
        finally:
            conn.close()

    def _touch_proxy_token_record(self, jti: str, now: datetime) -> None:
        """Update last-seen bookkeeping for a multi-use token."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                UPDATE proxy_token_jtis
                SET first_used_at = COALESCE(first_used_at, {_param()}),
                    last_used_at = {_param()},
                    use_count = COALESCE(use_count, 0) + 1
                WHERE jti = {_param()}
            """,
                (now.isoformat(), now.isoformat(), jti),
            )
            conn.commit()
        finally:
            conn.close()

    def _consume_single_use_proxy_token(self, jti: str, now: datetime) -> bool:
        """Atomically consume a single-use token and reject replays."""
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                UPDATE proxy_token_jtis
                SET first_used_at = COALESCE(first_used_at, {_param()}),
                    last_used_at = {_param()},
                    consumed_at = {_param()},
                    use_count = COALESCE(use_count, 0) + 1
                WHERE jti = {_param()} AND revoked_at IS NULL AND consumed_at IS NULL
            """,
                (now.isoformat(), now.isoformat(), now.isoformat(), jti),
            )
            conn.commit()
            return cursor.rowcount > 0
        finally:
            conn.close()

    def revoke_proxy_token_jti(self, jti: str) -> bool:
        """Revoke one proxy token by its jti.

        Leaves the session's other live tokens untouched: used when a
        just-minted exchange token must be withdrawn without disturbing the
        identity's in-flight tokens.
        """
        if not isinstance(jti, str) or not jti:
            return False
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE proxy_token_jtis SET revoked_at = {_param()} WHERE jti = {_param()}",
                (datetime.now().isoformat(), jti),
            )
            conn.commit()
            return True
        except Exception as e:
            logger.warning("Failed to revoke proxy token jti: %s", e)
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def revoke_proxy_tokens_for_session(
        self, session_id: str, reason: str = "session_revoked"
    ) -> int:
        """Revoke every active proxy token issued for a session id."""
        if not session_id:
            return 0
        now = datetime.now().isoformat()
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                UPDATE proxy_token_jtis
                SET revoked_at = {_param()},
                    revoke_reason = {_param()}
                WHERE session_id = {_param()} AND revoked_at IS NULL
            """,
                (now, reason, session_id),
            )
            conn.commit()
            return int(cursor.rowcount or 0)
        finally:
            conn.close()

    def has_valid_proxy_token(self, session_id: str) -> bool:
        """Return True if the session has at least one non-revoked, non-expired proxy token.

        Used by the remote session restore path (Issue #2405): when a session is
        already running on the agent, we only skip the restart if its process
        still holds a valid token. If every issued token was revoked or has
        expired, the running CLI would 401 every LLM call, so the restore must
        restart the process with a freshly issued token.
        """
        if not session_id:
            return False
        now = datetime.now().isoformat()
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT 1 FROM proxy_token_jtis
                WHERE session_id = {_param()}
                  AND revoked_at IS NULL
                  AND expires_at > {_param()}
                LIMIT 1
            """,
                (session_id, now),
            )
            return cursor.fetchone() is not None
        except Exception as e:
            logger.warning("has_valid_proxy_token failed for %s: %s", session_id[:8], e)
            return False
        finally:
            conn.close()

    def _encrypt_key(self, api_key: str) -> str:
        """Encrypt an API key using Fernet (requires cryptography package)."""
        try:
            import base64

            from cryptography.fernet import Fernet

            f = Fernet(base64.urlsafe_b64encode(self._encryption_key))
            return cast("str", f.encrypt(api_key.encode()).decode())
        except ImportError:
            raise RuntimeError(
                "cryptography package is required for API key encryption. "
                "Install with: pip install cryptography"
            )

    def _decrypt_key(self, encrypted_key: str) -> str:
        """Decrypt an API key (requires cryptography package)."""
        try:
            import base64

            from cryptography.fernet import Fernet

            f = Fernet(base64.urlsafe_b64encode(self._encryption_key))
            return cast("str", f.decrypt(encrypted_key.encode()).decode())
        except ImportError:
            raise RuntimeError(
                "cryptography package is required for API key encryption. "
                "Install with: pip install cryptography"
            )

    def _hash_key(self, api_key: str) -> str:
        """Create a SHA-256 hash of an API key for lookup."""
        return hashlib.sha256(api_key.encode()).hexdigest()

    def store_api_key(
        self,
        tenant_id: int,
        provider: str,
        key_name: str,
        api_key: str,
        base_url: str | None = None,
        created_by: int | None = None,
        cli_tools: str | None = None,
        cli_settings: str | None = None,
        scope: str = "remote",
        priority: int = 0,
        weight: int = 100,
    ) -> dict[str, Any]:
        """
        Store an encrypted API key for a tenant/provider.

        Args:
            tenant_id: Tenant ID.
            provider: Provider name (openai, anthropic, google, etc.).
            key_name: Display name for this key.
            api_key: The plaintext API key to encrypt and store.
            base_url: Optional custom base URL for the provider.
            created_by: User ID who created this key.
            cli_tools: JSON array of CLI tool names (e.g., ["claude-code", "qwen-code"]).
            cli_settings: JSON object with settings for each tool.

        Returns:
            Dict with success status and key info.
        """
        # Issue #1894: SSRF protection - validate base_url before storing
        resolved_ips: str = ""
        resolved_at: datetime | None = None
        if base_url:
            from app.utils.llm_proxy_url_validator import (
                resolve_and_store_ips,
                sanitize_error_message,
                validate_llm_proxy_url,
            )

            result = validate_llm_proxy_url(base_url, tenant_id, provider)
            if not result.allowed:
                sanitized_error = sanitize_error_message(result.error or "Invalid URL")
                logger.warning(
                    "API key base_url blocked for tenant %s provider %s: %s",
                    tenant_id,
                    provider,
                    sanitized_error,
                )
                return {"success": False, "error": sanitized_error}

            # Resolve and store IPs for DNS rebinding protection
            resolved_ips, _ = resolve_and_store_ips(base_url)
            if resolved_ips:
                # Use UTC timestamp, remove timezone info for PostgreSQL TIMESTAMP compatibility
                resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
                logger.info(
                    "Resolved IPs for base_url: %s -> %s",
                    base_url[:50] + "..." if len(base_url) > 50 else base_url,
                    resolved_ips,
                )

        encrypted = self._encrypt_key(api_key)
        key_hash = self._hash_key(api_key)

        conn = self._get_connection()
        cursor = conn.cursor()

        try:
            cursor.execute(
                f"""
                INSERT INTO api_key_store (tenant_id, provider, key_name, encrypted_key, key_hash, base_url, created_by, cli_tools, cli_settings, scope, priority, weight, resolved_ips, resolved_at)
                VALUES ({_params(14)})
                ON CONFLICT (tenant_id, provider, key_name) DO UPDATE SET
                    encrypted_key = EXCLUDED.encrypted_key,
                    key_hash = EXCLUDED.key_hash,
                    base_url = EXCLUDED.base_url,
                    is_active = TRUE,
                    cli_tools = EXCLUDED.cli_tools,
                    cli_settings = EXCLUDED.cli_settings,
                    scope = EXCLUDED.scope,
                    priority = EXCLUDED.priority,
                    weight = EXCLUDED.weight,
                    resolved_ips = EXCLUDED.resolved_ips,
                    resolved_at = EXCLUDED.resolved_at,
                    updated_at = CURRENT_TIMESTAMP
            """,
                (
                    tenant_id,
                    provider,
                    key_name,
                    encrypted,
                    key_hash,
                    base_url,
                    created_by,
                    cli_tools,
                    cli_settings,
                    scope,
                    priority,
                    weight,
                    resolved_ips,
                    resolved_at,
                ),
            )

            conn.commit()
            logger.info(
                f"Stored API key for tenant {tenant_id}, provider {provider}, name {key_name}"
            )

            return {
                "success": True,
                "provider": provider,
                "key_name": key_name,
            }
        except Exception as e:
            logger.error(f"Failed to store API key: {e}")
            conn.rollback()
            return {"success": False, "error": str(e)}
        finally:
            conn.close()

    def resolve_api_key(self, tenant_id: int, provider: str) -> tuple[str, str | None] | None:
        """
        Resolve and decrypt an API key for a tenant/provider.

        Backward-compatible method that delegates to resolve_api_key_for_scope
        with scope='remote'.

        Args:
            tenant_id: Tenant ID.
            provider: Provider name.

        Returns:
            Tuple of (api_key, base_url) or None if not found.
        """
        result = self.resolve_api_key_for_scope(tenant_id, provider, scope="remote")
        if result is None:
            return None
        return (result[0], result[1])

    def resolve_api_key_for_scope(
        self,
        tenant_id: int,
        provider: str,
        scope: str = "remote",
        exclude_key_ids: set[int] | None = None,
    ) -> tuple[str, str | None, int, str | None, str | None] | None:
        """
        Resolve and decrypt an API key for a tenant/provider with scope filtering
        and multi-key scheduling.

        Args:
            tenant_id: Tenant ID.
            provider: Provider name.
            scope: Key scope — 'local', 'remote', or 'shared' matches both.
            exclude_key_ids: Key IDs to exclude (for failover retries).

        Returns:
            Tuple of (api_key, base_url, key_id, cli_settings, resolved_ips) or None if not found.
            Issue #1894: Added resolved_ips for SSRF protection.
        """
        from app.modules.workspace.api_key_router import APIKeyRouter

        conn = self._get_connection()
        cursor = conn.cursor()

        try:
            # Query keys matching scope (exact match or 'shared')
            # Issue #1894: Added resolved_ips to SELECT
            if is_postgresql():
                cursor.execute(
                    """
                    SELECT id, encrypted_key, base_url, priority, weight, cli_settings, resolved_ips
                    FROM api_key_store
                    WHERE tenant_id = %s AND provider = %s AND is_active = TRUE
                      AND (scope = %s OR scope = 'shared')
                    """,
                    (tenant_id, provider, scope),
                )
            else:
                cursor.execute(
                    """
                    SELECT id, encrypted_key, base_url, priority, weight, cli_settings, resolved_ips
                    FROM api_key_store
                    WHERE tenant_id = ? AND provider = ? AND is_active = TRUE
                      AND (scope = ? OR scope = 'shared')
                    """,
                    (tenant_id, provider, scope),
                )

            rows = cursor.fetchall()

            if not rows:
                return None

            # Build candidates for the router
            candidates = []
            for row in rows:
                row_dict = row if isinstance(row, dict) else dict(row)
                encrypted_key = row_dict["encrypted_key"]
                base_url = row_dict["base_url"]
                cli_settings = row_dict.get("cli_settings")
                resolved_ips = row_dict.get("resolved_ips")
                try:
                    decrypted = self._decrypt_key(encrypted_key)
                except Exception as e:
                    logger.warning("Failed to decrypt key id=%s: %s", row_dict["id"], e)
                    continue
                candidates.append(
                    {
                        "id": row_dict["id"],
                        "api_key": decrypted,
                        "base_url": base_url,
                        "priority": row_dict.get("priority") or 0,
                        "weight": row_dict.get("weight") or 100,
                        "cli_settings": cli_settings,
                        "resolved_ips": resolved_ips,
                    }
                )

            if not candidates:
                return None

            router = APIKeyRouter()
            selected = router.select_key(candidates, exclude_key_ids=exclude_key_ids)
            if selected is None:
                return None

            return (
                selected["api_key"],
                selected["base_url"],
                selected["id"],
                selected.get("cli_settings"),
                selected.get("resolved_ips"),
            )
        except Exception as e:
            logger.error("Failed to resolve API key for scope: %s", e)
            return None
        finally:
            conn.close()

    def list_api_keys(self, tenant_id: int) -> list[dict[str, Any]]:
        """List API keys for a tenant (without revealing the actual keys)."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"""
            SELECT id, provider, key_name, base_url, is_active, created_at, updated_at, cli_tools, cli_settings, scope, priority, weight
            FROM api_key_store
            WHERE tenant_id = {_param()}
            ORDER BY provider, key_name
        """,
            (tenant_id,),
        )

        rows = cursor.fetchall()
        conn.close()

        result = []
        for row in rows:
            result.append(
                {
                    "id": row["id"],
                    "provider": row["provider"],
                    "key_name": row["key_name"],
                    "base_url": row["base_url"],
                    "is_active": bool(row["is_active"]),
                    "created_at": ensure_utc_suffix(row["created_at"]),
                    "updated_at": ensure_utc_suffix(row["updated_at"]),
                    "cli_tools": row["cli_tools"],
                    "cli_settings": row["cli_settings"],
                    "scope": row["scope"] or "remote",
                    "priority": row["priority"] if row["priority"] is not None else 0,
                    "weight": row["weight"] if row["weight"] is not None else 100,
                }
            )
        return result

    def delete_api_key(self, tenant_id: int, provider: str, key_name: str) -> bool:
        """Delete an API key."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"""
            DELETE FROM api_key_store
            WHERE tenant_id = {_param()} AND provider = {_param()} AND key_name = {_param()}
        """,
            (tenant_id, provider, key_name),
        )

        success = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return success

    def get_key_by_id(self, tenant_id: int, key_id: int) -> dict[str, Any] | None:
        """
        Get an API key by its ID.

        DEPRECATED: Use get_api_key_by_id_for_tenant() instead.

        Args:
            tenant_id: Tenant ID for security check.
            key_id: The key ID to retrieve.

        Returns:
            Dict with key info or None if not found.
        """
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"""
            SELECT id, provider, key_name, base_url, cli_tools, cli_settings, priority, weight, scope, is_active
            FROM api_key_store
            WHERE tenant_id = {_param()} AND id = {_param()}
        """,
            (tenant_id, key_id),
        )

        row = cursor.fetchone()
        conn.close()

        if not row:
            return None

        return {
            "id": row["id"],
            "provider": row["provider"],
            "key_name": row["key_name"],
            "base_url": row["base_url"],
            "cli_tools": row["cli_tools"],
            "cli_settings": row["cli_settings"],
            "priority": row["priority"] if row["priority"] is not None else 0,
            "weight": row["weight"] if row["weight"] is not None else 100,
            "scope": row["scope"] or "remote",
            "is_active": bool(row["is_active"]),
        }

    def get_key_by_id_with_decrypted_key(
        self, tenant_id: int, key_id: int
    ) -> dict[str, Any] | None:
        """Get an API key by ID with decrypted key value.

        Issue #3495: Used by test_connection to get the decrypted API key.

        Args:
            tenant_id: Tenant ID for security check.
            key_id: The key ID to retrieve.

        Returns:
            Dict with key info including decrypted 'api_key', or None if not found.
        """
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"""
            SELECT id, provider, key_name, encrypted_key, base_url, cli_tools, cli_settings, priority, weight, scope, is_active
            FROM api_key_store
            WHERE tenant_id = {_param()} AND id = {_param()}
        """,
            (tenant_id, key_id),
        )

        row = cursor.fetchone()
        conn.close()

        if not row:
            return None

        encrypted_key = row["encrypted_key"]
        try:
            decrypted_key = self._decrypt_key(encrypted_key)
        except Exception as e:
            logger.warning("Failed to decrypt key id=%s: %s", row["id"], e)
            return None

        return {
            "id": row["id"],
            "provider": row["provider"],
            "key_name": row["key_name"],
            "api_key": decrypted_key,
            "base_url": row["base_url"],
            "cli_tools": row["cli_tools"],
            "cli_settings": row["cli_settings"],
            "priority": row["priority"] if row["priority"] is not None else 0,
            "weight": row["weight"] if row["weight"] is not None else 100,
            "scope": row["scope"] or "remote",
            "is_active": bool(row["is_active"]),
        }

    # ── Issue #2327: Tenant Authorization Methods ─────────────────────────

    def get_api_key_by_id_for_tenant(
        self, key_id: int, scope: "ActorScope"
    ) -> dict[str, Any] | None:
        """
        获取指定租户的 API Key（强制租户验证）。

        Issue #2327: Repository 层强制 tenant_id 过滤，确保 API Key 所有权验证。

        验证步骤：
        1. 查询 API Key WHERE id = key_id AND tenant_id = scope.target_tenant_id
        2. 找到：返回 API Key
        3. 未找到：返回 None（由 Service 层决定返回 403 还是 404）

        Args:
            key_id: API Key ID
            scope: ActorScope 授权上下文

        Returns:
            Dict with key info or None if not found.
        """
        # Issue #2327: 验证 ActorScope
        # 运行时导入以避免循环依赖
        from app.auth.decorators import ActorScope as ActorScopeClass

        if not isinstance(scope, ActorScopeClass):
            raise TypeError(
                f"get_api_key_by_id_for_tenant must receive ActorScope, got {type(scope).__name__}"
            )

        # 验证 scope 包含有效的 target_tenant_id
        if scope.target_tenant_id <= 0:
            raise ValueError(f"Invalid target_tenant_id: {scope.target_tenant_id}")

        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"""
            SELECT id, provider, key_name, base_url, cli_tools, cli_settings, priority, weight, scope, is_active
            FROM api_key_store
            WHERE tenant_id = {_param()} AND id = {_param()}
        """,
            (scope.target_tenant_id, key_id),
        )

        row = cursor.fetchone()
        conn.close()

        if not row:
            return None

        return {
            "id": row["id"],
            "provider": row["provider"],
            "key_name": row["key_name"],
            "base_url": row["base_url"],
            "cli_tools": row["cli_tools"],
            "cli_settings": row["cli_settings"],
            "priority": row["priority"] if row["priority"] is not None else 0,
            "weight": row["weight"] if row["weight"] is not None else 100,
            "scope": row["scope"] or "remote",
            "is_active": bool(row["is_active"]),
        }

    def update_api_key_by_id(
        self,
        key_id: int,
        tenant_id: int,
        key_name: str | None = None,
        base_url: str | None = None,
        cli_tools: str | None = None,
        cli_settings: str | None = None,
        is_active: bool | None = None,
        scope: str | None = None,
        priority: int | None = None,
        weight: int | None = None,
        api_key: str | None = None,
    ) -> bool:
        """
        Update an API key by its ID.

        Args:
            key_id: The key ID to update.
            tenant_id: Tenant ID for security check.
            key_name: Optional new key name.
            base_url: Optional new base URL.
            cli_tools: Optional JSON array of CLI tool names.
            cli_settings: Optional JSON object with settings for each tool.
            is_active: Optional active status.
            scope: Optional scope ('local', 'remote', 'shared').
            priority: Optional priority (higher = preferred).
            weight: Optional weight for weighted random selection.
            api_key: Optional new API key value to encrypt and store.

        Returns:
            True if updated successfully, False otherwise.
        """
        # Issue #1894: SSRF protection - validate base_url before updating
        resolved_ips: str | None = None
        resolved_at: datetime | None = None
        if base_url is not None:
            from app.utils.llm_proxy_url_validator import (
                resolve_and_store_ips,
                sanitize_error_message,
                validate_llm_proxy_url,
            )

            result = validate_llm_proxy_url(base_url, tenant_id, "unknown")
            if not result.allowed:
                sanitized_error = sanitize_error_message(result.error or "Invalid URL")
                logger.warning(
                    "API key update base_url blocked for key_id %s tenant %s: %s",
                    key_id,
                    tenant_id,
                    sanitized_error,
                )
                # Return False to indicate update failed due to validation
                return False

            # Resolve and store IPs for DNS rebinding protection
            if base_url:
                resolved_ips, _ = resolve_and_store_ips(base_url)
                if resolved_ips:
                    # Use UTC timestamp, remove timezone info for PostgreSQL TIMESTAMP compatibility
                    resolved_at = datetime.now(timezone.utc).replace(tzinfo=None)
                    logger.info(
                        "Resolved IPs for updated base_url: %s -> %s",
                        base_url[:50] + "..." if len(base_url) > 50 else base_url,
                        resolved_ips,
                    )

        conn = self._get_connection()
        cursor = conn.cursor()

        # Build dynamic UPDATE query
        updates = []
        values: list[Any] = []
        if key_name is not None:
            updates.append(f"key_name = {_param()}")
            values.append(key_name)
        if base_url is not None:
            updates.append(f"base_url = {_param()}")
            values.append(base_url)
            # Issue #1894: Also update resolved IPs
            updates.append(f"resolved_ips = {_param()}")
            values.append(resolved_ips)
            if resolved_at:
                updates.append(f"resolved_at = {_param()}")
                values.append(resolved_at)
            else:
                updates.append("resolved_at = NULL")
        if cli_tools is not None:
            updates.append(f"cli_tools = {_param()}")
            values.append(cli_tools)
        if cli_settings is not None:
            updates.append(f"cli_settings = {_param()}")
            values.append(cli_settings)
        if is_active is not None:
            updates.append(f"is_active = {_param()}")
            values.append(is_active if is_postgresql() else (1 if is_active else 0))
        if scope is not None:
            updates.append(f"scope = {_param()}")
            values.append(scope)
        if priority is not None:
            updates.append(f"priority = {_param()}")
            values.append(priority)
        if weight is not None:
            updates.append(f"weight = {_param()}")
            values.append(weight)
        if api_key is not None:
            encrypted = self._encrypt_key(api_key)
            key_hash = self._hash_key(api_key)
            updates.append(f"encrypted_key = {_param()}")
            values.append(encrypted)
            updates.append(f"key_hash = {_param()}")
            values.append(key_hash)

        if not updates:
            conn.close()
            return False

        updates.append("updated_at = CURRENT_TIMESTAMP")
        values.extend([key_id, tenant_id])

        cursor.execute(
            f"""
            UPDATE api_key_store
            SET {", ".join(updates)}
            WHERE id = {_param()} AND tenant_id = {_param()}
        """,
            values,
        )

        success = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return success

    def fetch_upstream_models(
        self,
        key_id: int,
        tenant_id: int,
        *,
        resolver: Any = None,
        inline: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Fetch the list of models exposed by an API key's upstream endpoint.

        Issue #3510: powers the model picker in the API key management UI.
        Only model ``id`` / ``name`` are returned — the decrypted key and the
        raw upstream payload never leave the server.

        Issue #3533: ``inline`` may carry an unsaved key/base_url/provider from
        the management dialog. They live only in this call's memory: never
        stored, logged, echoed or cached. When ``inline`` has no key, the
        original ``key_id`` lookup path is used unchanged.
        """
        # Issue #3523: route callers do not pass a resolver. Resolve the default
        # at call time (rather than in the signature) so the runtime
        # socket.getaddrinfo is used and stays patchable in tests.
        if resolver is None:
            resolver = socket.getaddrinfo

        inline_key = (inline or {}).get("api_key")
        if inline_key:
            # Unsaved form values: no database read, no persistence.
            api_key = inline_key
            base_url = (inline or {}).get("base_url") or ""
            provider = (inline or {}).get("provider") or "openai"
        else:
            key_info = self.get_key_by_id_with_decrypted_key(tenant_id, key_id)
            if not key_info:
                return {
                    "ok": False,
                    "error_type": "not_found",
                    "message": "API key not found or access denied",
                }
            api_key = key_info.get("api_key")
            base_url = key_info.get("base_url")
            provider = key_info.get("provider", "openai")
        if not api_key:
            return {
                "ok": False,
                "error_type": "invalid_key",
                "message": "API key is empty or corrupted",
            }

        protocol = get_protocol_for_provider(provider)
        if protocol != "openai":
            return {
                "ok": False,
                "supported": False,
                "error_type": "unsupported_protocol",
                "message": (
                    "This protocol does not expose a model list endpoint; "
                    "configure models manually in advanced settings"
                ),
            }

        # Imports stay inside the function so tests can patch them at module level.
        from app.utils.llm_proxy_url_validator import (
            audit_blocked_url,
            sanitize_error_message,
            validate_llm_proxy_url,
        )
        from app.utils.outbound_url_guard import OutboundUrlBlockedError, safe_request

        url = build_models_url(base_url, "https://api.openai.com")

        validation_result = validate_llm_proxy_url(
            url, tenant_id, "api-key-models", resolver=resolver
        )
        if not validation_result.allowed:
            sanitized_error = sanitize_error_message(validation_result.error or "Invalid URL")
            logger.warning(
                "API key model fetch blocked for tenant %s: %s", tenant_id, sanitized_error
            )
            audit_blocked_url(
                tenant_id=tenant_id,
                provider="api-key-models",
                url=url,
                reason=validation_result.error or "ssrf_violation",
            )
            return {
                "ok": False,
                "error_type": "ssrf_blocked",
                "message": sanitized_error,
            }

        connect_timeout = int(os.environ.get("OPENACE_APIKEY_TEST_CONNECT_TIMEOUT", "5"))
        read_timeout = int(os.environ.get("OPENACE_APIKEY_TEST_READ_TIMEOUT", "10"))
        request_kwargs: dict[str, Any] = {
            "method": "GET",
            "url": url,
            "headers": {"Authorization": f"Bearer {api_key}"},
            "timeout": (connect_timeout, read_timeout),
        }
        # Issue #3523: resolver is normalized above, so the same resolver is
        # used for both SSRF validation and the outbound request.
        request_kwargs["resolver"] = resolver

        try:
            resp = safe_request(**request_kwargs)
        except OutboundUrlBlockedError:
            return {
                "ok": False,
                "error_type": "ssrf_blocked",
                "message": "Connection blocked by security policy",
            }
        except Exception as exc:
            error_msg = str(exc).lower()
            if "timeout" in error_msg or "timed out" in error_msg:
                return {
                    "ok": False,
                    "error_type": "connection_timeout",
                    "message": "Connection timed out",
                }
            if "connection refused" in error_msg:
                return {
                    "ok": False,
                    "error_type": "connection_refused",
                    "message": "Connection refused - server unreachable",
                }
            return {
                "ok": False,
                "error_type": "connection_error",
                "message": f"Connection failed: {type(exc).__name__}",
            }

        if resp.status_code in (401, 403):
            error_type = "auth_failed" if resp.status_code == 401 else "forbidden"
            return {
                "ok": False,
                "status": resp.status_code,
                "error_type": error_type,
                "message": (
                    "Authentication failed - invalid API key"
                    if resp.status_code == 401
                    else "Forbidden - insufficient permissions"
                ),
            }
        if resp.status_code == 404:
            return {
                "ok": False,
                "status": 404,
                "error_type": "not_found",
                "message": "Endpoint not found - check base URL",
            }
        if resp.status_code == 429:
            return {
                "ok": False,
                "status": 429,
                "error_type": "rate_limited",
                "message": "Rate limited - too many requests",
            }
        if resp.status_code != 200:
            return {
                "ok": False,
                "status": resp.status_code,
                "error_type": "unknown_error",
                "message": f"Unexpected response: status {resp.status_code}",
            }

        try:
            payload = resp.json()
        except (ValueError, TypeError):
            return {
                "ok": False,
                "status": 200,
                "error_type": "invalid_response",
                "message": "Upstream returned an invalid response",
            }

        entries = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            return {
                "ok": False,
                "status": 200,
                "error_type": "invalid_response",
                "message": "Upstream response did not contain a model list",
            }

        models: list[dict[str, str]] = []
        seen: set[str] = set()
        truncated = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            raw_id = entry.get("id")
            if not isinstance(raw_id, str) or not raw_id.strip():
                continue
            model_id = raw_id.strip()[:MAX_MODEL_ID_CHARS]
            if model_id in seen:
                continue
            if len(models) >= MAX_FETCHED_MODELS:
                truncated = True
                break
            seen.add(model_id)
            raw_name = entry.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else model_id
            models.append({"id": model_id, "name": name[:MAX_MODEL_NAME_CHARS]})

        return {
            "ok": True,
            "status": 200,
            "supported": True,
            "models": models,
            "truncated": truncated,
            "protocol": "openai",
        }

    def test_connection(
        self,
        key_id: int,
        tenant_id: int,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Test API key connection by sending a minimal request.

        Issue #3495: API Key connection test functionality.

        Args:
            key_id: The API key ID to test.
            tenant_id: Tenant ID for ownership verification.
            model: Optional model name to test availability.

        Returns:
            Dict with test result including:
            - ok: bool - Whether connection succeeded
            - status: int | None - HTTP status code
            - message: str - Human-readable result
            - error_type: str | None - Error classification if failed
            - model_available: bool | None - Whether specified model exists
            - protocol: str - Protocol type used (openai/anthropic)
        """
        # Get the API key info (including decrypted key)
        key_info = self.get_key_by_id_with_decrypted_key(tenant_id, key_id)
        if not key_info:
            return {
                "ok": False,
                "status": None,
                "message": "API key not found or access denied",
                "error_type": "not_found",
            }

        api_key = key_info.get("api_key")
        base_url = key_info.get("base_url")
        provider = key_info.get("provider", "openai")

        if not api_key:
            return {
                "ok": False,
                "status": None,
                "message": "API key is empty or corrupted",
                "error_type": "invalid_key",
            }

        # Determine protocol from provider
        protocol = get_protocol_for_provider(provider)

        # For OpenAI-compatible providers
        if protocol == "openai":
            return self._test_openai_connection(
                base_url=base_url,
                api_key=api_key,
                tenant_id=tenant_id,
                model=model,
            )
        elif protocol == "anthropic":
            return self._test_anthropic_connection(
                base_url=base_url,
                api_key=api_key,
                tenant_id=tenant_id,
                model=model,
            )
        else:
            return {
                "ok": False,
                "status": None,
                "message": f"Unsupported provider protocol: {provider}",
                "error_type": "unsupported_protocol",
            }

    def _test_openai_connection(
        self,
        base_url: str | None,
        api_key: str,
        tenant_id: int,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Test connection for OpenAI-compatible providers."""
        import os

        from app.utils.llm_proxy_url_validator import (
            audit_blocked_url,
            sanitize_error_message,
            validate_llm_proxy_url,
        )
        from app.utils.outbound_url_guard import OutboundUrlBlockedError, safe_request

        # Determine target URL (Issue #3533: shared with model discovery)
        default_base = "https://api.openai.com"
        url = build_models_url(base_url, default_base, with_model=model)

        # SSRF validation
        validation_result = validate_llm_proxy_url(url, tenant_id, "api-key-test")
        if not validation_result.allowed:
            sanitized_error = sanitize_error_message(validation_result.error or "Invalid URL")
            logger.warning(
                "API key test connection blocked for tenant %s: %s",
                tenant_id,
                sanitized_error,
            )
            audit_blocked_url(
                tenant_id=tenant_id,
                provider="api-key-test",
                url=url,
                reason=validation_result.error or "ssrf_violation",
            )
            return {
                "ok": False,
                "status": None,
                "message": sanitized_error,
                "error_type": "ssrf_blocked",
            }

        # Make request
        connect_timeout = int(os.environ.get("OPENACE_APIKEY_TEST_CONNECT_TIMEOUT", "5"))
        read_timeout = int(os.environ.get("OPENACE_APIKEY_TEST_READ_TIMEOUT", "10"))

        try:
            headers = {"Authorization": f"Bearer {api_key}"}
            resp = safe_request(
                method="GET",
                url=url,
                headers=headers,
                timeout=(connect_timeout, read_timeout),
            )

            if resp.status_code == 200:
                result: dict[str, Any] = {
                    "ok": True,
                    "status": 200,
                    "message": "Connection successful",
                    "protocol": "openai",
                }

                # Check model availability if specified
                if model:
                    data = resp.json()
                    models = data.get("data", [])
                    model_ids = [m.get("id", "") for m in models]
                    if model in model_ids:
                        result["model_available"] = True
                        result["message"] = f"Connection successful, model '{model}' available"
                    else:
                        result["model_available"] = False
                        result["message"] = f"Connection successful, but model '{model}' not found"
                        result["error_type"] = "model_not_found"

                return result
            elif resp.status_code == 401:
                return {
                    "ok": False,
                    "status": 401,
                    "message": "Authentication failed - invalid API key",
                    "error_type": "auth_failed",
                }
            elif resp.status_code == 403:
                return {
                    "ok": False,
                    "status": 403,
                    "message": "Forbidden - insufficient permissions",
                    "error_type": "forbidden",
                }
            elif resp.status_code == 404:
                return {
                    "ok": False,
                    "status": 404,
                    "message": "Endpoint not found - check base URL",
                    "error_type": "not_found",
                }
            elif resp.status_code == 429:
                return {
                    "ok": False,
                    "status": 429,
                    "message": "Rate limited - too many requests",
                    "error_type": "rate_limited",
                }
            else:
                return {
                    "ok": False,
                    "status": resp.status_code,
                    "message": f"Unexpected response: status {resp.status_code}",
                    "error_type": "unknown_error",
                }

        except OutboundUrlBlockedError:
            return {
                "ok": False,
                "status": None,
                "message": "Connection blocked by security policy",
                "error_type": "ssrf_blocked",
            }
        except Exception as e:
            error_msg = str(e).lower()
            if "timeout" in error_msg or "timed out" in error_msg:
                return {
                    "ok": False,
                    "status": None,
                    "message": "Connection timed out",
                    "error_type": "connection_timeout",
                }
            elif "connection refused" in error_msg:
                return {
                    "ok": False,
                    "status": None,
                    "message": "Connection refused - server unreachable",
                    "error_type": "connection_refused",
                }
            else:
                return {
                    "ok": False,
                    "status": None,
                    "message": f"Connection failed: {type(e).__name__}",
                    "error_type": "connection_error",
                }

    def _test_anthropic_connection(
        self,
        base_url: str | None,
        api_key: str,
        tenant_id: int,
        model: str | None = None,
    ) -> dict[str, Any]:
        """Test connection for Anthropic-compatible providers.

        Note: Anthropic doesn't have a /models endpoint, so we verify
        by making a minimal API request or checking the key format.
        """
        import os

        from app.utils.llm_proxy_url_validator import sanitize_error_message, validate_llm_proxy_url
        from app.utils.outbound_url_guard import OutboundUrlBlockedError, safe_request

        # Determine target URL
        default_base = "https://api.anthropic.com"
        target_base = (base_url or default_base).rstrip("/")

        # Anthropic uses /v1/messages for API calls
        # We'll make a minimal request to verify the key
        url = f"{target_base}/v1/messages"

        # SSRF validation
        validation_result = validate_llm_proxy_url(url, tenant_id, "api-key-test")
        if not validation_result.allowed:
            sanitized_error = sanitize_error_message(validation_result.error or "Invalid URL")
            logger.warning(
                "API key test connection blocked for tenant %s: %s",
                tenant_id,
                sanitized_error,
            )
            return {
                "ok": False,
                "status": None,
                "message": sanitized_error,
                "error_type": "ssrf_blocked",
            }

        # Make a minimal request to verify the key
        connect_timeout = int(os.environ.get("OPENACE_APIKEY_TEST_CONNECT_TIMEOUT", "5"))
        read_timeout = int(os.environ.get("OPENACE_APIKEY_TEST_READ_TIMEOUT", "10"))

        try:
            # Use a minimal messages request to test the key
            headers = {
                "x-api-key": api_key,
                "anthropic-version": "2023-06-01",
                "content-type": "application/json",
            }
            # Minimal request body
            body = {
                "model": model or "claude-3-haiku-20240307",
                "max_tokens": 1,
                "messages": [{"role": "user", "content": "Hi"}],
            }

            resp = safe_request(
                method="POST",
                url=url,
                headers=headers,
                json=body,
                timeout=(connect_timeout, read_timeout),
            )

            if resp.status_code == 200:
                return {
                    "ok": True,
                    "status": 200,
                    "message": "Connection successful",
                    "protocol": "anthropic",
                    "model_available": True,
                }
            elif resp.status_code == 401:
                return {
                    "ok": False,
                    "status": 401,
                    "message": "Authentication failed - invalid API key",
                    "error_type": "auth_failed",
                }
            elif resp.status_code == 403:
                return {
                    "ok": False,
                    "status": 403,
                    "message": "Forbidden - insufficient permissions",
                    "error_type": "forbidden",
                }
            elif resp.status_code == 404:
                if model:
                    return {
                        "ok": False,
                        "status": 404,
                        "message": f"Model '{model}' not found",
                        "error_type": "model_not_found",
                    }
                return {
                    "ok": False,
                    "status": 404,
                    "message": "Endpoint not found - check base URL",
                    "error_type": "not_found",
                }
            elif resp.status_code == 429:
                return {
                    "ok": False,
                    "status": 429,
                    "message": "Rate limited - too many requests",
                    "error_type": "rate_limited",
                }
            else:
                return {
                    "ok": False,
                    "status": resp.status_code,
                    "message": f"Unexpected response: status {resp.status_code}",
                    "error_type": "unknown_error",
                }

        except OutboundUrlBlockedError:
            return {
                "ok": False,
                "status": None,
                "message": "Connection blocked by security policy",
                "error_type": "ssrf_blocked",
            }
        except Exception as e:
            error_msg = str(e).lower()
            if "timeout" in error_msg or "timed out" in error_msg:
                return {
                    "ok": False,
                    "status": None,
                    "message": "Connection timed out",
                    "error_type": "connection_timeout",
                }
            elif "connection refused" in error_msg:
                return {
                    "ok": False,
                    "status": None,
                    "message": "Connection refused - server unreachable",
                    "error_type": "connection_refused",
                }
            else:
                return {
                    "ok": False,
                    "status": None,
                    "message": f"Connection failed: {type(e).__name__}",
                    "error_type": "connection_error",
                }

    def get_cli_settings_for_tool(
        self,
        tenant_id: int,
        tool_name: str,
        scope: str = "remote",
    ) -> dict[str, Any] | None:
        """
        Get CLI settings for a specific tool from active API keys.

        Searches api_key_store where cli_tools contains the tool_name.
        When multiple matching keys exist, merges modelProviders from all
        keys so the resulting settings contain the union of available models.

        Tool name normalization is applied so that aliases like "codex-cli"
        and "codex" match each other, and "claude-code" matches "claude".

        Args:
            tenant_id: Tenant ID.
            tool_name: CLI tool name (e.g., "claude-code", "qwen-code", "codex", "codex-cli").
            scope: Key scope filter (default "remote").

        Returns:
            Dict with complete settings ready for agent to write to settings.json,
            or None if no matching API key found.
        """
        ranked_settings = self._collect_tool_key_settings(tenant_id, tool_name, scope)
        if not ranked_settings:
            return None

        # Single key fast path — backward compatible
        if len(ranked_settings) == 1:
            return ranked_settings[0][1]

        # Multiple keys — merge modelProviders from all keys
        return self._merge_multi_key_settings(ranked_settings)

    def get_cli_settings_for_key(
        self,
        tenant_id: int,
        key_id: int,
        tool_name: str,
    ) -> dict[str, Any] | None:
        """Get CLI settings for a specific key and tool.

        This is used when a user selects a specific model/key combination,
        ensuring only that key's settings are passed to the remote terminal.

        Args:
            tenant_id: Tenant ID.
            key_id: The specific API key ID.
            tool_name: CLI tool name (e.g., "claude-code", "qwen-code").

        Returns:
            Dict with settings for this specific key/tool, or None if not found.
        """
        key_info = self.get_key_by_id(tenant_id, key_id)
        if not key_info:
            return None

        cli_settings_str = key_info.get("cli_settings") or "{}"
        try:
            cli_settings = json.loads(cli_settings_str) if cli_settings_str else {}
        except json.JSONDecodeError:
            cli_settings = {}

        canonical_tool = normalize_tool_name(tool_name)

        # Try to find tool-specific settings
        # The key may be stored under various forms (tool_name, canonical_tool, or alias)
        alias_candidates = [tool_name]
        alias_candidates.extend(TOOL_NAME_ALIASES.get(canonical_tool, []))
        seen_keys: set[str] = set()
        tool_settings: Any = {}
        for candidate in alias_candidates:
            key = candidate.strip().lower()
            if not key or key in seen_keys:
                continue
            seen_keys.add(key)
            value = cli_settings.get(candidate) or cli_settings.get(key)
            if value:
                tool_settings = value
                break

        return self._build_cli_settings_for_tool(tool_name, tool_settings)

    def _collect_tool_key_settings(
        self,
        tenant_id: int,
        tool_name: str,
        scope: str = "remote",
    ) -> list[tuple[tuple[int, int, int], dict[str, Any]]]:
        """Return per-key settings for every active key matching a tool.

        Shared backing store for :meth:`get_cli_settings_for_tool` (which merges
        the results for agent settings.json) and :meth:`get_tool_models` (which
        unions models across keys). Returns settings ranked by
        ``(-priority, -weight, key_id)`` ascending (highest-priority key first),
        or an empty list when no key matches. Tool-name normalization is applied
        so aliases ("codex"/"codex-cli", "claude"/"claude-code") match.
        """
        canonical_tool = normalize_tool_name(tool_name)

        conn = self._get_connection()
        cursor = conn.cursor()

        # Find API keys where cli_tools contains the tool_name
        cursor.execute(
            f"""
            SELECT id, provider, encrypted_key, base_url, cli_tools, cli_settings,
                   priority, weight
            FROM api_key_store
            WHERE tenant_id = {_param()} AND is_active = TRUE
              AND (scope = {_param()} OR scope = 'shared')
            ORDER BY priority DESC, weight DESC, id ASC
            LIMIT 50
        """,
            (tenant_id, scope),
        )

        rows = cursor.fetchall()
        conn.close()

        ranked_settings: list[tuple[tuple[int, int, int], dict[str, Any]]] = []
        for row in rows:
            cli_tools_str = row["cli_tools"] or ""
            cli_settings_str = row["cli_settings"] or "{}"

            # Parse cli_tools JSON array
            try:
                cli_tools = json.loads(cli_tools_str) if cli_tools_str else []
            except json.JSONDecodeError:
                cli_tools = []

            # Normalize both sides so "codex" matches "codex-cli", etc.
            if canonical_tool not in {normalize_tool_name(t) for t in cli_tools}:
                continue

            key_id = int(row["id"])
            # Issue #2545: Use _row_get() for sqlite3.Row compatibility
            priority = int(self._row_get(row, "priority") or 0)
            weight = int(self._row_get(row, "weight") or 100)

            # Build settings for this key
            try:
                cli_settings = json.loads(cli_settings_str) if cli_settings_str else {}
            except json.JSONDecodeError:
                cli_settings = {}

            # Get tool-specific settings from cli_settings. The cli_settings
            # subkey may be stored under any of the tool's alias forms — e.g.
            # qwen-code keys sometimes store settings under "qwen-code" even
            # when the request tool_name is "qwen-code-cli" (canonical "qwen").
            # Try the request name, then every alias, so a mismatch between the
            # requested form and the stored key doesn't silently drop the model
            # list (which left qwen-code/codex dropdowns showing only "default").
            alias_candidates = [tool_name]
            alias_candidates.extend(TOOL_NAME_ALIASES.get(canonical_tool, []))
            seen_keys: set[str] = set()
            tool_settings: Any = {}
            for candidate in alias_candidates:
                key = candidate.strip().lower()
                if not key or key in seen_keys:
                    continue
                seen_keys.add(key)
                value = cli_settings.get(candidate) or cli_settings.get(key)
                if value:
                    tool_settings = value
                    break

            settings = self._build_cli_settings_for_tool(tool_name, tool_settings)
            rank = (-priority, -weight, key_id)
            ranked_settings.append((rank, settings))

        return ranked_settings

    @staticmethod
    def _collect_model_entries(
        ranked_settings: list[tuple[tuple[int, int, int], dict[str, Any]]],
    ) -> dict[str, dict[str, list[tuple[tuple[int, int, int], dict[str, Any]]]]]:
        """Collect per-provider model entries from ranked settings.

        Iterates over all ranked settings and extracts models from
        ``modelProviders.*``, grouping them by (provider_name, model_id).
        Duplicate model IDs within the same key are ignored.

        Args:
            ranked_settings: List of ``(rank_tuple, settings_dict)`` pairs.

        Returns:
            Nested dict: ``{provider_name: {model_id: [(rank, model_dict), ...]}}``
        """
        provider_model_entries: dict[
            str, dict[str, list[tuple[tuple[int, int, int], dict[str, Any]]]]
        ] = {}
        for rank, settings in ranked_settings:
            for provider_name, provider_models in settings.get("modelProviders", {}).items():
                if not isinstance(provider_models, list):
                    continue
                model_map = provider_model_entries.setdefault(provider_name, {})
                seen_in_key: set[str] = set()
                for raw_model in provider_models:
                    if not isinstance(raw_model, dict):
                        continue
                    model_id = raw_model.get("id")
                    if not isinstance(model_id, str) or not model_id:
                        continue
                    # Skip duplicate model IDs within the same key
                    if model_id in seen_in_key:
                        continue
                    seen_in_key.add(model_id)
                    model_map.setdefault(model_id, []).append((rank, deepcopy(raw_model)))
        return provider_model_entries

    @staticmethod
    def _dedup_and_sort_models(
        model_entries: dict[str, list[tuple[tuple[int, int, int], dict[str, Any]]]],
    ) -> list[dict[str, Any]]:
        """Deduplicate models by ID and sort by rank for deterministic output.

        For each model ID, the config from the highest-priority entry (lowest
        rank tuple) is used as the canonical version.

        Args:
            model_entries: ``{model_id: [(rank, model_dict), ...]}``

        Returns:
            Sorted list of deduplicated model dicts.
        """
        ranked: list[tuple[tuple[int, int, int], str, dict[str, Any]]] = []
        for model_id, entries in model_entries.items():
            canonical_rank, canonical_model = sorted(entries, key=lambda x: x[0])[0]
            ranked.append((canonical_rank, model_id, canonical_model))
        ranked.sort(key=lambda x: (x[0], x[1]))
        return [model for _, _, model in ranked]

    def _merge_multi_key_settings(
        self,
        ranked_settings: list[tuple[tuple[int, int, int], dict[str, Any]]],
    ) -> dict[str, Any]:
        """Merge settings from multiple API keys, unioning modelProviders.

        Base settings (theme, permissions, etc.) come from the highest-priority
        key.  ``modelProviders`` is merged: models from all keys are collected,
        deduplicated by model ID (using the highest-priority key's config), and
        sorted by rank for deterministic output.

        Args:
            ranked_settings: List of ``(rank_tuple, settings_dict)`` pairs.
                ``rank_tuple`` is ``(-priority, -weight, key_id)`` so that
                sorting ascending puts the best key first.

        Returns:
            Merged settings dict with the union of all models.
        """
        # Sort so the highest-priority key comes first
        sorted_settings = sorted(ranked_settings, key=lambda item: item[0])
        base_settings = deepcopy(sorted_settings[0][1])

        # Collect per-provider model entries (with per-key dedup)
        provider_model_entries = self._collect_model_entries(sorted_settings)

        # If no modelProviders found, return base settings as-is
        if not provider_model_entries:
            return base_settings

        # Rebuild each provider's model list with deduplication
        merged_providers: dict[str, list[dict[str, Any]]] = {}
        for provider_name, pm_map in provider_model_entries.items():
            merged_providers[provider_name] = self._dedup_and_sort_models(pm_map)

        base_settings["modelProviders"] = merged_providers
        if merged_providers and "$version" not in base_settings:
            base_settings["$version"] = 3

        return base_settings

    def _list_tool_key_rows(
        self,
        tenant_id: int,
        provider: str,
        tool_name: str,
        scope: str,
    ) -> list[dict[str, Any]]:
        """List active API keys for a tool within a scope/shared pool."""
        canonical_tool = normalize_tool_name(tool_name)
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT id, provider, key_name, encrypted_key, base_url, cli_tools, cli_settings, priority, weight, scope
                FROM api_key_store
                WHERE tenant_id = {_param()} AND provider = {_param()} AND is_active = TRUE
                  AND (scope = {_param()} OR scope = 'shared')
                ORDER BY priority DESC, weight DESC, id ASC
            """,
                (tenant_id, provider, scope),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()

        matches: list[dict[str, Any]] = []
        for row in rows:
            cli_tools_str = row["cli_tools"] or ""
            try:
                cli_tools = json.loads(cli_tools_str) if cli_tools_str else []
            except json.JSONDecodeError:
                cli_tools = []
            if canonical_tool not in {normalize_tool_name(t) for t in cli_tools}:
                continue
            matches.append(dict(row))
        return matches

    def _get_tool_settings_from_row(self, row: dict[str, Any], tool_name: str) -> dict[str, Any]:
        """Extract non-sensitive tool settings from a DB row."""
        canonical_tool = normalize_tool_name(tool_name)
        cli_settings_str = row.get("cli_settings") or "{}"
        try:
            cli_settings = json.loads(cli_settings_str) if cli_settings_str else {}
        except json.JSONDecodeError:
            cli_settings = {}
        base_settings = cli_settings.get(tool_name, cli_settings.get(canonical_tool, {}))
        return self._build_cli_settings_for_tool(tool_name, base_settings)

    def get_tool_model_pool(
        self,
        tenant_id: int,
        tool_name: str,
        scope: str = "remote",
        provider: str = "openai",
    ) -> dict[str, Any]:
        """Build a deterministic HA model pool for a tool within a scope."""
        rows = self._list_tool_key_rows(tenant_id, provider, tool_name, scope)
        if not rows:
            return {
                "provider": provider,
                "tool_name": tool_name,
                "scope": scope,
                "models": [],
                "candidate_keys": [],
                "model_key_ids": {},
                "settings": {},
                "empty_reason": f"No active {tool_name} API keys configured for scope '{scope}'",
            }

        candidate_keys: list[dict[str, Any]] = []
        model_entries: dict[str, list[tuple[tuple[int, int, int], dict[str, Any]]]] = {}
        model_key_ids: dict[str, list[int]] = {}
        ranked_settings: list[tuple[tuple[int, int, int], dict[str, Any]]] = []

        for row in rows:
            key_id = int(row["id"])
            priority = int(row.get("priority") or 0)
            weight = int(row.get("weight") or 100)
            settings = self._get_tool_settings_from_row(row, tool_name)
            ranked_settings.append(((-priority, -weight, key_id), deepcopy(settings)))

            provider_models = settings.get("modelProviders", {}).get("openai", [])
            supported_model_ids: list[str] = []
            if isinstance(provider_models, list):
                seen_in_key: set[str] = set()
                for raw_model in provider_models:
                    if not isinstance(raw_model, dict):
                        continue
                    model_id = raw_model.get("id")
                    if not isinstance(model_id, str) or not model_id:
                        continue
                    supported_model_ids.append(model_id)
                    # Skip duplicate model IDs within the same key
                    if model_id in seen_in_key:
                        continue
                    seen_in_key.add(model_id)
                    rank = (-priority, -weight, key_id)
                    model_entries.setdefault(model_id, []).append((rank, deepcopy(raw_model)))
                    model_key_ids.setdefault(model_id, []).append(key_id)

            candidate_keys.append(
                {
                    "key_id": key_id,
                    "key_name": row.get("key_name", f"Key-{key_id}"),
                    "provider": row.get("provider", ""),
                    "priority": priority,
                    "weight": weight,
                    "scope": row.get("scope") or scope,
                    "supported_model_ids": sorted(set(supported_model_ids)),
                }
            )

        models = self._dedup_and_sort_models(model_entries)

        base_settings = (
            deepcopy(sorted(ranked_settings, key=lambda item: item[0])[0][1])
            if ranked_settings
            else {}
        )
        model_providers = base_settings.setdefault("modelProviders", {})
        if not isinstance(model_providers, dict):
            model_providers = {}
            base_settings["modelProviders"] = model_providers
        model_providers["openai"] = models
        if models and "$version" not in base_settings:
            base_settings["$version"] = 3

        empty_reason = None
        if not models:
            empty_reason = f"Current {tool_name} API keys do not configure any models"

        return {
            "provider": provider,
            "tool_name": tool_name,
            "scope": scope,
            "models": models,
            "candidate_keys": candidate_keys,
            "model_key_ids": {
                model_id: sorted(set(key_ids)) for model_id, key_ids in model_key_ids.items()
            },
            "settings": base_settings,
            "empty_reason": empty_reason,
        }

    def get_tool_models(
        self,
        tenant_id: int,
        tool_name: str,
        scope: str = "remote",
    ) -> dict[str, Any]:
        """Return the available models for a tool, provider-agnostic.

        Unlike :meth:`get_tool_model_pool` (which filters ``WHERE provider =
        'openai'`` and reads only ``modelProviders.openai``), this queries keys
        by ``cli_tools`` membership and extracts models from wherever the tool
        stores them. This is what the model *dropdown* should use; the pool
        method remains the source of truth for functional HA routing.

        Each tool stores models differently (see frontend templates in
        ``APIKeyManagement.tsx`` and remote-agent ``cli_settings.py``):

        - **qwen / codex**: ``settings["modelProviders"]``, possibly under
          several provider subkeys (openai, anthropic, ...) — flatten all.
        - **claude**: ``settings["env"]["ANTHROPIC_MODEL"]`` and the
          ``ANTHROPIC_DEFAULT_(SONNET|HAIKU)_MODEL`` variants — claude-code has
          no ``modelProviders`` block.
        - **zcode**: top-level ``settings["model"]`` (``{main, lite}`` or a
          bare string), with values like ``"zai/glm-5.2"`` — strip the
          ``provider/`` prefix.

        Models are extracted from **every** matching key and unioned (deduped
        by id), so a tenant with several claude-code/zcode keys sees the union
        of all their models — not just the highest-priority key's.

        Returns a dict shaped like ``get_tool_model_pool``'s:
        ``{"models": [{...}, ...], "empty_reason": str | None}``.
        """
        ranked_settings = self._collect_tool_key_settings(tenant_id, tool_name, scope)
        if not ranked_settings:
            return {
                "models": [],
                "empty_reason": (f"No active {tool_name} API keys configured for scope '{scope}'"),
            }

        canonical = normalize_tool_name(tool_name)
        models: list[dict[str, Any]] = []

        # Walk every matching key (highest priority first) and union its models.
        for _rank, settings in ranked_settings:
            models.extend(self._extract_models_for_tool(canonical, settings))

        # Dedup by id while preserving discovery order (highest-priority key wins).
        seen: set[str] = set()
        unique: list[dict[str, Any]] = []
        for model in models:
            mid = str(model.get("id"))
            if mid in seen:
                continue
            seen.add(mid)
            unique.append(model)

        return {
            "models": unique,
            "empty_reason": (
                None if unique else f"Current {tool_name} API keys do not configure any models"
            ),
        }

    @staticmethod
    def _extract_models_for_tool(canonical: str, settings: dict[str, Any]) -> list[dict[str, Any]]:
        """Extract model entries from one key's settings for a canonical tool.

        Issue #3510: thin wrapper around the module-level shared parser so
        model pool / HA routing and the payload size validator agree.
        """
        return extract_tool_model_entries(canonical, settings)

    def get_all_terminal_models(
        self,
        tenant_id: int,
        scope: str = "remote",
    ) -> dict[str, Any]:
        """Get all available models for terminal mode across all CLI tools.

        Returns models with key_name and protocol for differentiation.
        Models appearing in multiple API keys are marked as duplicates.

        Returns:
            Dict with "models" list and "groups" list for UI rendering.
        """
        all_models: list[dict[str, Any]] = []
        model_count: dict[str, int] = {}  # Track how many keys have each model

        for tool_name in CLI_TOOLS:
            # Determine provider for this tool
            tool_info = CLI_TOOLS[tool_name]
            protocol = tool_info["protocol"]

            # Map protocol to provider for database query
            provider = "openai" if protocol == "openai" else "anthropic"

            pool = self.get_tool_model_pool(tenant_id, tool_name, scope, provider)
            candidate_keys = pool.get("candidate_keys", [])
            model_key_ids = pool.get("model_key_ids", {})

            for model in pool.get("models", []):
                model_id = model.get("id")
                model_name = model.get("name", model_id)

                # Find all keys that support this model
                for key_id in model_key_ids.get(model_id, []):
                    # Find the candidate_key for this key_id
                    for ck in candidate_keys:
                        if ck["key_id"] == key_id:
                            all_models.append(
                                {
                                    "id": model_id,
                                    "name": model_name,
                                    "key_id": key_id,
                                    "key_name": ck.get("key_name", f"Key-{key_id}"),
                                    "provider": ck.get("provider", ""),
                                    "protocol": get_protocol_for_provider(ck.get("provider", "")),
                                }
                            )
                            model_count[model_id] = model_count.get(model_id, 0) + 1
                            break

        # Mark duplicates
        for m in all_models:
            m["is_duplicate"] = model_count.get(m["id"], 0) > 1

        # Sort by protocol, then by name
        all_models.sort(key=lambda x: (x.get("protocol", ""), x.get("name", "")))

        return {
            "models": all_models,
            "groups": get_terminal_groups(),
        }

    def _build_cli_settings_for_tool(
        self,
        tool_name: str,
        base_settings: Any,
    ) -> dict[str, Any]:
        """
        Build CLI settings containing only non-sensitive configuration.

        API keys and base URLs are intentionally NOT included — they are
        injected via environment variables at process launch time.

        Args:
            tool_name: CLI tool name.
            base_settings: User-configured settings (from cli_settings column).

        Returns:
            Settings dict with non-sensitive config only.
        """
        canonical_tool = normalize_tool_name(tool_name)
        if canonical_tool == "codex":
            settings = _parse_codex_settings(base_settings)
        elif isinstance(base_settings, dict):
            settings = base_settings.copy()
        else:
            settings = {}
        all_sensitive = _SENSITIVE_ENV_KEYS | _collect_dynamic_env_keys(settings)

        # Strip any API credential fields that the user may have
        # accidentally included in the UI.
        env = settings.get("env", {})
        if env:
            env = {k: v for k, v in env.items() if k not in all_sensitive}
            settings["env"] = env

        # Strip baseUrl from modelProviders entries (qwen-code)
        for provider_models in settings.get("modelProviders", {}).values():
            if isinstance(provider_models, list):
                for model in provider_models:
                    if isinstance(model, dict):
                        model.pop("baseUrl", None)

        return settings

    def resolve_api_key_from_key_ids(
        self,
        tenant_id: int,
        provider: str,
        key_ids: list[int],
        exclude_key_ids: set[int] | None = None,
    ) -> tuple[str, str | None, int, str | None, str | None] | None:
        """Resolve a real API key from an allowed key-id subset using HA routing.

        Returns:
            Tuple of (api_key, base_url, key_id, cli_settings, resolved_ips) or None if not found.
            Issue #1894: Added resolved_ips for SSRF protection.
        """
        normalized_ids = sorted({int(key_id) for key_id in key_ids if key_id is not None})
        if not normalized_ids:
            return None

        placeholders = _params(len(normalized_ids))
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            # Issue #1894: Added resolved_ips to SELECT
            cursor.execute(
                f"""
                SELECT id, encrypted_key, base_url, priority, weight, cli_settings, resolved_ips
                FROM api_key_store
                WHERE tenant_id = {_param()} AND provider = {_param()} AND is_active = TRUE
                  AND id IN ({placeholders})
            """,
                (tenant_id, provider, *normalized_ids),
            )
            rows = cursor.fetchall()
        finally:
            conn.close()

        candidates: list[dict[str, Any]] = []
        for row in rows:
            try:
                api_key = self._decrypt_key(row["encrypted_key"])
            except Exception as exc:
                logger.warning("Failed to decrypt API key %s: %s", row["id"], exc)
                continue
            # Issue #2545: Use _row_get() for sqlite3.Row compatibility
            candidates.append(
                {
                    "id": int(row["id"]),
                    "priority": int(self._row_get(row, "priority") or 0),
                    "weight": int(self._row_get(row, "weight") or 100),
                    "api_key": api_key,
                    "base_url": self._row_get(row, "base_url"),
                    "cli_settings": self._row_get(row, "cli_settings"),
                    "resolved_ips": self._row_get(row, "resolved_ips"),
                }
            )

        selected = self._router.select_key(candidates, exclude_key_ids=exclude_key_ids)
        if not selected:
            return None
        return (
            cast("str", selected["api_key"]),
            cast("str | None", selected.get("base_url")),
            int(selected["id"]),
            cast("str | None", selected.get("cli_settings")),
            cast("str | None", selected.get("resolved_ips")),
        )

    def delete_api_key_by_id(self, key_id: int, tenant_id: int) -> bool:
        """Delete an API key by its ID."""
        conn = self._get_connection()
        cursor = conn.cursor()

        cursor.execute(
            f"""
            DELETE FROM api_key_store
            WHERE id = {_param()} AND tenant_id = {_param()}
        """,
            (key_id, tenant_id),
        )

        success = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return success

    def generate_proxy_token(
        self,
        user_id: int,
        session_id: str,
        tenant_id: int,
        provider: str,
        expires_minutes: int | None = None,
        expires_seconds: int | None = None,
        session_type: str = "agent",
        extra_payload: dict[str, Any] | None = None,
    ) -> str:
        """
        Generate a proxy token for a remote agent session.

        The token is a signed JSON payload containing user/session/tenant info
        that the agent presents when making LLM proxy calls.

        Args:
            user_id: User ID making the request.
            session_id: Session ID.
            tenant_id: Tenant ID for API key lookup.
            provider: LLM provider name.
            expires_minutes: Token validity in minutes. Uses the configured
                default when omitted.
            session_type: Type of session - "agent" or "terminal".

        Returns:
            Proxy token string.
        """
        import hmac

        raw_payload = deepcopy(extra_payload or {})
        reuse_mode = self._normalize_proxy_token_reuse_mode(
            raw_payload.pop(
                "reuse_mode",
                "single_use" if raw_payload.pop("single_use", False) else "multi_use",
            )
        )
        # expires_seconds gives sub-minute precision for callers (the
        # external token exchange) whose advertised expiry must match the
        # minted token exactly; minutes remain the default interface.
        if expires_seconds is not None:
            if not isinstance(expires_seconds, int) or isinstance(expires_seconds, bool):
                raise ValueError("expires_seconds must be an integer")
            expires_at = datetime.now() + timedelta(seconds=expires_seconds)
        else:
            effective_ttl = (
                expires_minutes
                if expires_minutes is not None
                else self._get_default_proxy_token_ttl_minutes(session_type)
            )
            expires_at = datetime.now() + timedelta(minutes=effective_ttl)
        payload = {
            "user_id": user_id,
            "session_id": session_id,
            "tenant_id": tenant_id,
            "provider": provider,
            "session_type": session_type,
            "exp": expires_at.isoformat(),
            "jti": secrets.token_hex(16),
            "reuse_mode": reuse_mode,
        }
        if raw_payload:
            payload.update(raw_payload)

        payload_json = json.dumps(payload, sort_keys=True)
        payload_b64 = b64encode(payload_json.encode()).decode()

        # Sign with HMAC-SHA256
        signature = hmac.new(
            self._encryption_key,
            payload_b64.encode(),
            hashlib.sha256,
        ).hexdigest()

        token = f"{payload_b64}.{signature}"
        self._record_proxy_token_issue(
            token=token,
            payload=payload,
            expires_at=expires_at,
            reuse_mode=reuse_mode,
            metadata=raw_payload if raw_payload else None,
        )
        return token

    def _webui_instance_alive(self, session_id: str | None, user_id: Any) -> bool:
        """Return True when session_id is a webui: token whose instance is alive.

        Used as the authoritative lifecycle signal for WebUI proxy tokens: WebUI
        tokens are issued exactly once at instance start and baked into the child
        process env, so once the backing instance is alive the token must keep
        working for the natural lifetime of that instance even after its fixed
        TTL elapses. Dead/missing instances fall through to the normal expiry
        enforcement so stale tokens cannot outlive their instance.
        """
        if not (session_id and session_id.startswith("webui:") and user_id):
            return False
        from app.services.webui_manager import get_webui_manager

        manager = get_webui_manager()
        instance = manager.get_user_instance(int(user_id))
        if instance and instance.is_alive():
            return True
        logger.warning(
            "WebUI instance not alive for session: %s, user_id: %s",
            session_id,
            user_id,
        )
        return False

    def _session_allows_proxy_token(
        self,
        *,
        session_id: str | None,
        session_type: str,
        user_id: Any,
        now: datetime,
        exp: datetime,
    ) -> bool:
        """Return whether the session lifecycle still allows proxy-token use."""
        # WebUI tokens are tied to instance lifecycle, not the fixed payload exp.
        # An alive instance keeps the token valid past exp; a dead/missing one is
        # rejected here so it cannot outlive its instance, and must NOT fall through
        # to the generic agent_sessions lookup below.
        is_webui = bool(session_id and session_id.startswith("webui:") and user_id)
        if is_webui:
            return self._webui_instance_alive(session_id, user_id)

        # payload exp is a fast pre-filter; the DB expires_at checked in
        # validate_proxy_token is authoritative for non-webui sessions.
        # Issue #1822: Added clock skew tolerance for multi-pod drift scenarios.
        clock_skew = timedelta(seconds=self._get_clock_skew_seconds(session_type))
        if now > exp + clock_skew:
            # Issue #1822: Added session_id and session_type to log for better observability.
            logger.warning(
                "Proxy token expired: session_id=%s, session_type=%s",
                session_id[:8] if session_id else "N/A",
                session_type,
            )
            return False

        if not session_id or session_type == "ha_pool":
            return True

        try:
            conn = self._get_connection()
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT status FROM agent_sessions WHERE session_id = {_param()}",
                (session_id,),
            )
            row = cursor.fetchone()
        except Exception as e:
            # Fail-closed: DB errors must not authorize tokens
            logger.warning(
                "DB error during session status check - failing closed: %s (session_id=%s)",
                type(e).__name__,
                session_id[:8] if session_id else "N/A",
            )
            return False
        finally:
            try:
                conn.close()
            except Exception:
                pass

        if not row:
            # "external" tokens (issued to operator-registered external
            # issuers) must die with their session: no row means the session
            # was stopped or never existed, so fail closed like agent tokens.
            if session_type in {"agent", "terminal", "workflow", "external"}:
                logger.warning("Proxy token session not found: %s", session_id[:8])
                return False
            return True

        status = row[0] if isinstance(row, (list, tuple)) else self._row_get(row, "status")
        if status not in ("active", "paused"):
            logger.warning(
                "Proxy token session not active: %s (status=%s)",
                session_id[:8],
                status,
            )
            return False
        return True

    def validate_proxy_token(self, token: str) -> dict[str, Any] | None:
        """
        Validate a proxy token and extract its payload.

        Args:
            token: The proxy token to validate.

        Returns:
            Dict with token payload or None if invalid/expired.
        """
        conn = None
        try:
            # Handle URL-encoded tokens (Issue #1886)
            # Proxy tokens may be URL-encoded if passed through query params or headers.
            from app.auth.decorators import normalize_token

            decoded_token = normalize_token(token)

            payload = self._decode_proxy_token(decoded_token)
            if not payload:
                return None

            jti = str(payload.get("jti") or "").strip()
            if not jti:
                logger.warning("Proxy token missing jti")
                return None

            # Use single connection for all queries in this validation
            conn = self._get_connection()

            # Get proxy token record
            record = self._get_proxy_token_record_with_conn(conn, jti)
            if not record:
                logger.warning("Proxy token jti not issued by this server: %s", jti[:8])
                return None
            # Use decoded token for hash verification
            if (
                self._row_get(record, "token_hash")
                != hashlib.sha256(decoded_token.encode()).hexdigest()
            ):
                logger.warning("Proxy token hash mismatch for jti=%s", jti[:8])
                return None
            if self._row_get(record, "revoked_at"):
                logger.warning("Proxy token revoked: %s", jti[:8])
                return None

            now = datetime.now()
            exp = datetime.fromisoformat(str(payload["exp"]))
            session_id = payload.get("session_id")
            session_type = payload.get("session_type", "agent")
            user_id = payload.get("user_id")
            record_exp_raw = self._row_get(record, "expires_at")
            record_exp = datetime.fromisoformat(str(record_exp_raw)) if record_exp_raw else exp
            reuse_mode = self._normalize_proxy_token_reuse_mode(
                self._row_get(record, "reuse_mode", payload.get("reuse_mode"))
            )
            # WebUI tokens ride the instance lifecycle: an alive instance keeps an
            # otherwise-expired token valid, so skip the server-record expiry hard
            # reject for live webui sessions and let _session_allows_proxy_token
            # (which also gates on instance-alive) make the call.
            # Issue #1822: Added clock skew tolerance for multi-pod drift scenarios.
            clock_skew = timedelta(seconds=self._get_clock_skew_seconds(str(session_type)))
            if now > record_exp + clock_skew and not self._webui_instance_alive(
                session_id, user_id
            ):
                # Issue #1822: Mark expired single-use tokens as terminated for audit
                if reuse_mode == "single_use":
                    self._mark_single_use_token_terminated_with_conn(conn, jti, "expired", now)
                    conn.commit()
                logger.warning(
                    "Proxy token server record expired: %s (session_id=%s, session_type=%s)",
                    jti[:8],
                    session_id[:8] if session_id else "N/A",
                    session_type,
                )
                return None

            if not self._session_allows_proxy_token_with_conn(
                conn,
                session_id=session_id,
                session_type=str(session_type),
                user_id=user_id,
                now=now,
                exp=exp,
            ):
                return None

            # External tokens (operator-registered issuers) recheck their
            # principal on every request: an admin deactivating the mapped
            # user or tenant must cut off the external server within one
            # request, not at token-expiry time.
            if str(session_type) == "external" and not self._external_principal_alive_with_conn(
                conn, user_id, payload.get("tenant_id")
            ):
                logger.warning(
                    "External proxy token principal no longer active: %s (user_id=%s)",
                    jti[:8],
                    user_id,
                )
                return None

            # Issue #3582: external tokens must carry a valid filter_mode
            # claim. Fail-closed (reject) rather than silently treating a
            # missing/invalid claim as "off" — the legacy-to-filter_mode
            # transition relies on this gate: revoked legacy tokens stay
            # rejected, and only freshly minted (explicitly configured)
            # tokens pass. Scope: external only — webui/agent tokens have
            # no such claim and must remain unaffected.
            if str(session_type) == "external":
                from app.modules.workspace.filter_mode import normalize_filter_mode

                if normalize_filter_mode(payload.get("filter_mode")) is None:
                    logger.warning(
                        "External proxy token missing/invalid filter_mode claim: %s",
                        jti[:8],
                    )
                    return None

            if reuse_mode == "single_use":
                if not self._consume_single_use_proxy_token_with_conn(conn, jti, now):
                    logger.warning("Single-use proxy token replay rejected: %s", jti[:8])
                    return None
            else:
                if self._row_get(record, "consumed_at"):
                    logger.warning("Consumed proxy token replay rejected: %s", jti[:8])
                    return None
                self._touch_proxy_token_record_with_conn(conn, jti, now)

            return cast("dict[str, Any] | None", payload)
        except Exception as e:
            logger.warning(f"Failed to validate proxy token: {e}")
            return None
        finally:
            if conn:
                try:
                    conn.close()
                except Exception:
                    pass

    def _get_proxy_token_record_with_conn(self, conn: Any, jti: str) -> dict[str, Any] | None:
        """Load a proxy-token lifecycle record by JTI using provided connection."""
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT *
                FROM proxy_token_jtis
                WHERE jti = {_param()}
            """,
                (jti,),
            )
            row = cursor.fetchone()
            return dict(row) if isinstance(row, dict) else (dict(row) if row else None)
        except Exception:
            # sqlite3.Row supports ``dict(row)``, psycopg2 RealDictRow already is dict-like.
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT * FROM proxy_token_jtis WHERE jti = {_param()}",
                (jti,),
            )
            row = cursor.fetchone()
            if not row:
                return None
            if isinstance(row, dict):
                return row
            try:
                return dict(row)
            except Exception:
                return None

    def _external_principal_alive_with_conn(self, conn: Any, user_id: Any, tenant_id: Any) -> bool:
        """Whether the mapped user and tenant are still active (external tokens).

        Runs on every request for ``session_type == "external"`` so an admin
        deactivation takes effect immediately instead of at token expiry.
        Fails closed on any database error, mirroring the session-status check.
        """
        if user_id is None or tenant_id is None:
            return False
        try:
            cursor = conn.cursor()
            # Aliased columns: two plain ``deleted_at`` columns collide on
            # dict-style rows (RealDictCursor keeps the last, sqlite3.Row the
            # first), silently dropping one of the two soft-delete checks.
            cursor.execute(
                "SELECT u.is_active, u.deleted_at AS user_deleted_at, "
                "t.status AS tenant_status, t.deleted_at AS tenant_deleted_at "
                f"FROM users u JOIN tenants t ON t.id = u.tenant_id "
                f"WHERE u.id = {_param()} AND u.tenant_id = {_param()}",
                (user_id, tenant_id),
            )
            row = cursor.fetchone()
        except Exception as e:
            logger.warning(
                "DB error during external principal check - failing closed: %s (user_id=%s)",
                type(e).__name__,
                user_id,
            )
            return False
        if not row:
            return False
        if isinstance(row, (list, tuple)):
            is_active, user_deleted, tenant_status, tenant_deleted = row[:4]
        else:
            is_active = self._row_get(row, "is_active")
            user_deleted = self._row_get(row, "user_deleted_at")
            tenant_status = self._row_get(row, "tenant_status")
            tenant_deleted = self._row_get(row, "tenant_deleted_at")
        # Tenant soft-deletion only sets deleted_at (status stays 'active'),
        # so it must be checked explicitly; 'trial' is a live platform state.
        return (
            bool(is_active)
            and not user_deleted
            and not tenant_deleted
            and tenant_status in ("active", "trial")
        )

    def _session_allows_proxy_token_with_conn(
        self,
        conn: Any,
        *,
        session_id: str | None,
        session_type: str,
        user_id: Any,
        now: datetime,
        exp: datetime,
    ) -> bool:
        """Return whether the session lifecycle still allows proxy-token use (with connection)."""
        # WebUI tokens are tied to instance lifecycle, not the fixed payload exp.
        # An alive instance keeps the token valid past exp; a dead/missing one is
        # rejected here so it cannot outlive its instance, and must NOT fall through
        # to the generic agent_sessions lookup below.
        is_webui = bool(session_id and session_id.startswith("webui:") and user_id)
        if is_webui:
            return self._webui_instance_alive(session_id, user_id)

        # payload exp is a fast pre-filter; the DB expires_at checked in
        # validate_proxy_token is authoritative for non-webui sessions.
        # Issue #1822: Added clock skew tolerance for multi-pod drift scenarios.
        clock_skew = timedelta(seconds=self._get_clock_skew_seconds(session_type))
        if now > exp + clock_skew:
            # Issue #1822: Added session_id and session_type to log for better observability.
            logger.warning(
                "Proxy token expired: session_id=%s, session_type=%s",
                session_id[:8] if session_id else "N/A",
                session_type,
            )
            return False

        if not session_id or session_type == "ha_pool":
            return True

        try:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT status FROM agent_sessions WHERE session_id = {_param()}",
                (session_id,),
            )
            row = cursor.fetchone()
        except Exception as e:
            # Fail-closed: DB errors must not authorize tokens
            logger.warning(
                "DB error during session status check - failing closed: %s (session_id=%s)",
                type(e).__name__,
                session_id[:8] if session_id else "N/A",
            )
            return False

        if not row:
            # "external" tokens (issued to operator-registered external
            # issuers) must die with their session: no row means the session
            # was stopped or never existed, so fail closed like agent tokens.
            if session_type in {"agent", "terminal", "workflow", "external"}:
                logger.warning("Proxy token session not found: %s", session_id[:8])
                return False
            return True

        status = row[0] if isinstance(row, (list, tuple)) else self._row_get(row, "status")
        if status not in ("active", "paused"):
            logger.warning(
                "Proxy token session not active: %s (status=%s)",
                session_id[:8],
                status,
            )
            return False
        return True

    def _touch_proxy_token_record_with_conn(self, conn: Any, jti: str, now: datetime) -> None:
        """Update last-seen bookkeeping for a multi-use token (with connection)."""
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE proxy_token_jtis
            SET first_used_at = COALESCE(first_used_at, {_param()}),
                last_used_at = {_param()},
                use_count = COALESCE(use_count, 0) + 1
            WHERE jti = {_param()}
        """,
            (now.isoformat(), now.isoformat(), jti),
        )
        conn.commit()

    def _consume_single_use_proxy_token_with_conn(self, conn: Any, jti: str, now: datetime) -> bool:
        """Atomically consume a single-use token and reject replays (with connection)."""
        cursor = conn.cursor()
        cursor.execute(
            f"""
            UPDATE proxy_token_jtis
            SET first_used_at = COALESCE(first_used_at, {_param()}),
                last_used_at = {_param()},
                consumed_at = {_param()},
                use_count = COALESCE(use_count, 0) + 1
            WHERE jti = {_param()} AND revoked_at IS NULL AND consumed_at IS NULL
        """,
            (now.isoformat(), now.isoformat(), now.isoformat(), jti),
        )
        conn.commit()
        return int(cursor.rowcount or 0) > 0

    def _mark_single_use_token_terminated_with_conn(
        self, conn: Any, jti: str, reason: str, now: datetime
    ) -> bool:
        """Mark a single-use token as terminated (expired without consumption).

        Issue #1822: Ensures expired single-use tokens are properly tracked for
        audit and cleanup purposes.

        Args:
            conn: Database connection
            jti: Token JTI
            reason: Termination reason ('expired' or 'revoked')
            now: Current timestamp

        Returns:
            True if the token was successfully marked, False otherwise.
        """
        try:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                UPDATE proxy_token_jtis
                SET terminated_at = {_param()},
                    termination_reason = {_param()}
                WHERE jti = {_param()}
                  AND reuse_mode = 'single_use'
                  AND terminated_at IS NULL
                  AND consumed_at IS NULL
            """,
                (now.isoformat(), reason, jti),
            )
            # Don't commit here - let the caller handle transaction
            return int(cursor.rowcount or 0) > 0
        except Exception as e:
            logger.warning(
                "Failed to mark single-use token %s as terminated: %s",
                jti[:8],
                e,
            )
            return False

    def cleanup_proxy_token_jtis(self, days_old: int = 7) -> int:
        """
        Clean up expired/consumed/revoked/terminated proxy token records.

        Args:
            days_old: Delete records older than this many days (default: 7).

        Returns:
            int: Number of records deleted.
        """
        conn = self._get_connection()
        try:
            cursor = conn.cursor()
            now = datetime.now()

            # Delete expired records older than days_old
            # Delete consumed records older than 1 day
            # Delete revoked records older than 1 day
            # Issue #1822: Delete terminated records older than configurable days (default 7)
            threshold_expired = (now - timedelta(days=days_old)).isoformat()
            threshold_consumed = (now - timedelta(days=1)).isoformat()
            terminated_days = int(
                os.environ.get("OPENACE_PROXY_TOKEN_CLEANUP_TERMINATED_DAYS", "7")
            )
            threshold_terminated = (now - timedelta(days=terminated_days)).isoformat()

            if is_postgresql():
                # PostgreSQL: Use subquery with LIMIT
                cursor.execute(
                    f"""
                    DELETE FROM proxy_token_jtis
                    WHERE ctid IN (
                        SELECT ctid FROM proxy_token_jtis
                        WHERE (expires_at < {_param()})
                           OR (consumed_at IS NOT NULL AND consumed_at < {_param()})
                           OR (revoked_at IS NOT NULL AND revoked_at < {_param()})
                           OR (terminated_at IS NOT NULL AND terminated_at < {_param()})
                        LIMIT 1000
                    )
                """,
                    (
                        threshold_expired,
                        threshold_consumed,
                        threshold_consumed,
                        threshold_terminated,
                    ),
                )
            else:
                # SQLite: Use rowid subquery with LIMIT
                cursor.execute(
                    f"""
                    DELETE FROM proxy_token_jtis
                    WHERE rowid IN (
                        SELECT rowid FROM proxy_token_jtis
                        WHERE (expires_at < {_param()})
                           OR (consumed_at IS NOT NULL AND consumed_at < {_param()})
                           OR (revoked_at IS NOT NULL AND revoked_at < {_param()})
                           OR (terminated_at IS NOT NULL AND terminated_at < {_param()})
                        LIMIT 1000
                    )
                """,
                    (
                        threshold_expired,
                        threshold_consumed,
                        threshold_consumed,
                        threshold_terminated,
                    ),
                )

            deleted = cursor.rowcount
            conn.commit()

            if deleted > 0:
                logger.info(
                    "Cleaned up %d expired/consumed/revoked/terminated proxy token records",
                    deleted,
                )

            return deleted
        except Exception as e:
            logger.error("Failed to cleanup proxy token records: %s", e)
            return 0
        finally:
            conn.close()

    def _start_proxy_token_cleanup(self) -> None:
        """Start the proxy token cleanup timer (daemon thread)."""
        # Get cleanup interval from environment variable (default: 24 hours)
        cleanup_interval = int(
            os.environ.get("OPENACE_PROXY_TOKEN_CLEANUP_INTERVAL_SECONDS", "86400")
        )

        def _tick():
            try:
                self.cleanup_proxy_token_jtis()
            except Exception as e:
                logger.error("Proxy token cleanup error: %s", e)
            # Reschedule
            timer = threading.Timer(cleanup_interval, _tick)
            timer.daemon = True
            timer.start()

        timer = threading.Timer(cleanup_interval, _tick)
        timer.daemon = True
        timer.start()
        logger.info("Proxy token cleanup timer started (interval=%ds)", cleanup_interval)

    def generate_registration_token(self) -> str:
        """
        Generate a one-time registration token for machine registration.

        Returns:
            256-bit random hex token.
        """
        return secrets.token_hex(32)


# Module-level singleton
_instance: APIKeyProxyService | None = None
_instance_lock = threading.Lock()


def get_api_key_proxy_service() -> APIKeyProxyService:
    """Get the module-level APIKeyProxyService singleton."""
    global _instance
    if _instance is None:
        with _instance_lock:
            if _instance is None:
                _instance = APIKeyProxyService()
    return _instance
