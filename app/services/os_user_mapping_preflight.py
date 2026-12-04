"""Shared os_user identity-mapping validation (Issue #3516).

Single source of truth for the read-only validation used by both the installer
preflight script and the application startup warning. No account creation
happens here (Issue #3130).
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

RESERVED_UID_FLOOR = 1000
RESERVED_ACCOUNTS = {"root"}

_DSN_USERINFO_RE = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*://)([^/\s]*)@")
_QUOTED_SECRET_RE = re.compile(
    r"(([\"']?)(?<![\w])(?:password|passwd|pwd|pass|PGPASSWORD)\2\s*[:=]\s*)([\"'])(.*?)\3",
    re.IGNORECASE,
)
_UNQUOTED_SECRET_RE = re.compile(
    r"(([\"']?)(?<![\w])(?:password|passwd|pwd|pass|PGPASSWORD)\2\s*[:=]\s*)[^&\"'\s,}]+",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MappingFinding:
    """A single invalid ``system_account`` mapping and its remediation."""

    username: str
    system_account: str
    code: str
    message: str

    def public_dict(self) -> dict[str, str]:
        return asdict(self)


def sanitize_db_error(text: str) -> str:
    """Redact connection credentials from a database error message."""
    redacted = _DSN_USERINFO_RE.sub(r"\1***@", text)
    redacted = _QUOTED_SECRET_RE.sub(r"\1\3***\3", redacted)
    return _UNQUOTED_SECRET_RE.sub(r"\1***", redacted)


def normalize_mapping_row(row: Any) -> tuple[str, str | None]:
    """Return (username, system_account) from a DB row of any supported shape.

    psycopg2's RealDictRow is a Mapping and supports string keys only, whereas
    sqlite3.Row, tuples and lists are positional. Decide by row shape instead
    of mixing named and positional access on the same row.
    """
    if isinstance(row, Mapping):
        try:
            username = row["username"]
            account = row["system_account"]
        except KeyError:
            # Do not guess from arbitrary Mapping values: a different column
            # order could silently pair the wrong fields. The fixed SELECT
            # always returns both names, so this is a clear misconfiguration.
            raise ValueError("os_user mapping row lacks username/system_account columns") from None
    else:
        username = row[0]
        account = row[1]
    return (str(username), str(account) if account is not None else None)


def validate_mapping(
    username: str,
    system_account: str | None,
    *,
    service_account: str | None = None,
) -> list[MappingFinding]:
    """Validate one ``system_account`` mapping without changing it."""
    if not system_account or not system_account.strip():
        return []
    account = system_account.strip()
    if account in RESERVED_ACCOUNTS:
        return [
            MappingFinding(
                username,
                account,
                "privileged_system_account",
                "Workspace account is a privileged account; map to a regular account (UID >= 1000).",
            )
        ]
    try:
        import pwd

        pw = pwd.getpwnam(account)
    except (KeyError, ImportError, AttributeError):
        return [
            MappingFinding(
                username,
                account,
                "identity_account_missing",
                "Workspace account does not exist on this host; create it as a regular account (UID >= 1000) before mapping.",
            )
        ]
    if pw.pw_uid == 0:
        return [
            MappingFinding(
                username,
                account,
                "privileged_system_account",
                "Workspace account resolves to UID 0; map to a regular account (UID >= 1000).",
            )
        ]
    if pw.pw_uid < RESERVED_UID_FLOOR:
        hint = (
            "Re-run the installer or set OPENACE_ADMIN_SYSTEM_ACCOUNT to a dedicated account."
            if service_account and account == service_account
            else "Map to a regular account (UID >= 1000)."
        )
        return [
            MappingFinding(
                username,
                account,
                "reserved_system_account",
                f"Workspace account '{account}' has reserved UID {pw.pw_uid}. {hint}",
            )
        ]
    shell = pw.pw_shell or ""
    if shell.endswith("nologin") or shell.endswith("/false"):
        return [
            MappingFinding(
                username,
                account,
                "account_shell_unavailable",
                f"Workspace account '{account}' has no login shell; use /bin/bash.",
            )
        ]
    return []


def collect_findings(
    rows: Iterable[tuple[str, str | None]],
    *,
    service_account: str | None = None,
) -> list[MappingFinding]:
    """Validate all ``(username, system_account)`` rows, checking duplicates."""
    findings: list[MappingFinding] = []
    seen: dict[str, str] = {}
    for username, account in rows:
        if not account or not account.strip():
            continue
        normalized = account.strip()
        if normalized in seen and seen[normalized] != username:
            findings.append(
                MappingFinding(
                    username,
                    normalized,
                    "duplicate_system_account",
                    f"Workspace account '{normalized}' is also mapped to '{seen[normalized]}'; each user needs a distinct account.",
                )
            )
        else:
            seen[normalized] = username
        findings.extend(validate_mapping(username, account, service_account=service_account))
    return findings


def collect_db_findings() -> list[MappingFinding]:
    """Read current user mappings from the database and validate them."""
    from app.repositories import database as db

    conn = db.get_connection()
    try:
        cur = conn.cursor()
        # This SELECT has no placeholders, so no dialect conversion is needed.
        # The application database layer does not expose _convert_sql().
        cur.execute("SELECT username, system_account FROM users")
        rows = [normalize_mapping_row(r) for r in cur.fetchall()]
    finally:
        conn.close()
    service_account = os.environ.get("OPENACE_SERVICE_ACCOUNT") or os.environ.get(
        "OPENACE_SYSTEM_ACCOUNT"
    )
    return collect_findings(rows, service_account=service_account)
