#!/usr/bin/env python3
"""Read-only preflight for os_user workspace identity mappings (Issue #3516).

A package/systemd deployment maps each workspace user to a real host OS
account. The ``os_user`` isolation gate requires that account to exist, be a
regular (UID >= 1000) account, and have a login shell. A default install used
to map ``admin`` to the service account itself (UID < 1000), which made the
workspace return ``reserved_system_account`` and a generic frontend error.

This module performs **no** account creation (Issue #3130: the web/admin side
must never provision host accounts). It only validates and reports; callers
decide whether a finding is fatal (installer) or a warning (running app).

Usage:
    python scripts/preflight_os_user_mapping.py --config <path> [--json]

Exit codes: 0 = no findings, 1 = invalid mappings found, 2 = usage error.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import sys
from pathlib import Path

# Issue #3521: load the read-only validator directly from its file instead of
# importing ``app.services``. Importing the app package would pull in
# sqlalchemy/flask via app/__init__.py and fail when the installer runs as a
# different user than the service account. The validator module is stdlib-only
# and stays the single source of truth; no package-import fallback (that would
# reintroduce the very coupling being removed).
_VALIDATOR_NAME = "_openace_os_user_mapping_preflight"
_validator_path = (
    Path(__file__).resolve().parent.parent / "app" / "services" / "os_user_mapping_preflight.py"
)
_spec = importlib.util.spec_from_file_location(_VALIDATOR_NAME, _validator_path)
if _spec is None or _spec.loader is None:
    raise RuntimeError(f"Cannot load os_user mapping validator from {_validator_path}")
_validator = importlib.util.module_from_spec(_spec)
sys.modules[_VALIDATOR_NAME] = _validator
_spec.loader.exec_module(_validator)
collect_findings = _validator.collect_findings
normalize_mapping_row = _validator.normalize_mapping_row
sanitize_db_error = _validator.sanitize_db_error


def _is_os_user_level(config_path: str | os.PathLike[str]) -> bool:
    """Return True when config enables os_user isolation (or has no config)."""
    try:
        data = json.loads(Path(config_path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True  # no config yet (fresh install): default multi-user is os_user
    workspace = data.get("workspace") if isinstance(data, dict) else None
    if not isinstance(workspace, dict):
        return True
    isolation = workspace.get("isolation")
    if isinstance(isolation, str):
        level = isolation
    elif isinstance(isolation, dict):
        level = isolation.get("level", "")
    else:
        level = ""
    return str(level).strip().lower() in ("", "os_user")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", help="Path to config.json (used to detect os_user level)")
    parser.add_argument("--json", action="store_true", help="Emit findings as JSON")
    args = parser.parse_args(argv)

    if args.config and not _is_os_user_level(args.config):
        if args.json:
            print(json.dumps({"findings": [], "skipped": "isolation level is not os_user"}))
        else:
            print("Skip: workspace isolation level is not os_user")
        return 0

    script_dir = str(Path(__file__).resolve().parent)
    if script_dir not in sys.path:
        sys.path.insert(0, script_dir)
    try:
        from shared import db  # type: ignore
    except ImportError as exc:
        print(f"Cannot import database helper: {exc}", file=sys.stderr)
        return 2

    try:
        conn = db.get_connection()
        cur = conn.cursor()
        cur.execute(db._convert_sql("SELECT username, system_account FROM users"))
        rows = [normalize_mapping_row(r) for r in cur.fetchall()]
        conn.close()
    except Exception as exc:
        detail = sanitize_db_error(str(exc))
        print(f"Cannot read user mappings: {type(exc).__name__}: {detail}", file=sys.stderr)
        return 2

    service_account = os.environ.get("OPENACE_SERVICE_ACCOUNT") or os.environ.get(
        "OPENACE_SYSTEM_ACCOUNT"
    )
    findings = collect_findings(rows, service_account=service_account)

    if args.json:
        print(json.dumps({"findings": [f.public_dict() for f in findings]}, ensure_ascii=False))
    else:
        for finding in findings:
            print(f"[{finding.code}] {finding.username}: {finding.message}")
        print(f"os_user mapping preflight: {len(findings)} finding(s)")
    return 1 if findings else 0


if __name__ == "__main__":
    raise SystemExit(main())
