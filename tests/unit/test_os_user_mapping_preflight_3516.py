"""Unit tests for os_user identity-mapping validation (Issue #3516)."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


VALIDATOR = _load(
    "os_user_mapping_preflight3516",
    ROOT / "app" / "services" / "os_user_mapping_preflight.py",
)
validate_mapping = VALIDATOR.validate_mapping
collect_findings = VALIDATOR.collect_findings


class _FakePwd:
    def __init__(self, accounts, shells=None):
        self.accounts = accounts
        self.shells = shells or {}

    def getpwnam(self, name):
        if name not in self.accounts:
            raise KeyError(name)
        return SimpleNamespace(
            pw_uid=self.accounts[name], pw_shell=self.shells.get(name, "/bin/bash")
        )


@pytest.fixture
def fake_pwd(monkeypatch):
    def _install(accounts, shells=None):
        monkeypatch.setitem(sys.modules, "pwd", _FakePwd(accounts, shells))

    return _install


def test_service_account_uid_below_floor_is_rejected(fake_pwd):
    fake_pwd({"openace": 987, "openace-admin": 1500})
    findings = validate_mapping("admin", "openace", service_account="openace")
    assert findings
    assert findings[0].code == "reserved_system_account"
    assert "UID 987" in findings[0].message


def test_regular_account_is_accepted(fake_pwd):
    fake_pwd({"openace-admin": 1500})
    assert validate_mapping("admin", "openace-admin") == []


def test_missing_account_is_rejected(fake_pwd):
    fake_pwd({})
    findings = validate_mapping("admin", "ghost")
    assert findings and findings[0].code == "identity_account_missing"


def test_root_account_is_rejected(fake_pwd):
    fake_pwd({"root": 0})
    findings = validate_mapping("admin", "root")
    assert findings and findings[0].code == "privileged_system_account"


def test_nologin_shell_is_rejected(fake_pwd):
    fake_pwd({"svc": 1200}, {"svc": "/usr/sbin/nologin"})
    findings = validate_mapping("admin", "svc")
    assert findings and findings[0].code == "account_shell_unavailable"


def test_empty_mapping_has_no_findings(fake_pwd):
    fake_pwd({})
    assert validate_mapping("admin", None) == []
    assert validate_mapping("admin", "  ") == []


def test_duplicate_mapping_is_reported(fake_pwd):
    fake_pwd({"shared": 1500})
    findings = collect_findings([("alice", "shared"), ("bob", "shared")])
    assert any(f.code == "duplicate_system_account" for f in findings)


def test_cli_script_reports_findings_json(monkeypatch, tmp_path, capsys):
    """Installer preflight exits non-zero and reports findings as JSON."""
    module = _load("preflight3516", ROOT / "scripts" / "preflight_os_user_mapping.py")
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({"openace": 987}))
    # The script bound collect_findings at import time; patch that binding.
    monkeypatch.setattr(
        module,
        "collect_findings",
        lambda rows, service_account=None: VALIDATOR.collect_findings(
            rows, service_account=service_account
        ),
        raising=False,
    )

    class FakeDB:
        @staticmethod
        def get_connection():
            class Conn:
                def cursor(self):
                    return self

                def execute(self, *args, **kwargs):
                    return self

                def fetchall(self):
                    return [("admin", "openace")]

                def close(self):
                    pass

            return Conn()

        @staticmethod
        def _convert_sql(sql):
            return sql

    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(db=FakeDB))
    monkeypatch.setenv("OPENACE_SERVICE_ACCOUNT", "openace")
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "os_user"}}}', encoding="utf-8")

    rc = module.main(["--config", str(config), "--json"])
    assert rc == 1
    payload = capsys.readouterr().out
    assert "reserved_system_account" in payload


def test_cli_script_skips_non_os_user(monkeypatch, tmp_path, capsys):
    module = _load("preflight3516b", ROOT / "scripts" / "preflight_os_user_mapping.py")
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({"openace": 987}))
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "none"}}}', encoding="utf-8")
    rc = module.main(["--config", str(config), "--json"])
    assert rc == 0
    assert "skipped" in capsys.readouterr().out


def test_preflight_imports_without_app_and_reports_reserved(
    fake_pwd, monkeypatch, tmp_path, capsys
):
    """Issue #3521: direct validator load works with app/sqlalchemy blocked."""
    monkeypatch.setitem(sys.modules, "app", None)
    monkeypatch.setitem(sys.modules, "sqlalchemy", None)
    # The validator calls pwd.getpwnam() at validation time; fake a UID < 1000
    # so the result is deterministic on every host (no reliance on real users).
    fake_pwd({"openace": 987})
    module = _load("preflight3521", ROOT / "scripts" / "preflight_os_user_mapping.py")

    class FakeDB:
        @staticmethod
        def get_connection():
            class Conn:
                def cursor(self):
                    return self

                def execute(self, *args, **kwargs):
                    return self

                def fetchall(self):
                    return [("admin", "openace")]

                def close(self):
                    pass

            return Conn()

        @staticmethod
        def _convert_sql(sql):
            return sql

    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(db=FakeDB))
    monkeypatch.setenv("OPENACE_SERVICE_ACCOUNT", "openace")
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "os_user"}}}', encoding="utf-8")

    rc = module.main(["--config", str(config), "--json"])
    assert rc == 1
    assert "reserved_system_account" in capsys.readouterr().out


def test_cli_script_skip_path_works_under_no_site(tmp_path):
    """Issue #3521: -S covers the skip path only (os_user -S path still needs requests)."""
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "none"}}}', encoding="utf-8")
    env = dict(os.environ)
    env.pop("OPENACE_CONFIG_DIR", None)
    proc = subprocess.run(
        [
            sys.executable,
            "-S",
            str(ROOT / "scripts" / "preflight_os_user_mapping.py"),
            "--config",
            str(config),
            "--json",
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(ROOT),
    )
    assert proc.returncode == 0, proc.stderr
    # Non-JSON branch prints "Skip: workspace isolation level is not os_user"
    # (no lowercase "skipped"); --json is required for this assertion.
    assert "skipped" in proc.stdout
    assert "sqlalchemy" not in proc.stderr


def test_db_path_uses_runtime_home(monkeypatch, tmp_path):
    """Issue #3521: DB location follows the runtime HOME (the service account after su)."""
    service_home = tmp_path / "service-home"
    service_home.mkdir()
    monkeypatch.setenv("HOME", str(service_home))
    # Windows expanduser() consults USERPROFILE rather than HOME.
    monkeypatch.setenv("USERPROFILE", str(service_home))
    monkeypatch.delenv("OPENACE_CONFIG_DIR", raising=False)
    cfg = _load("shared_config3521", ROOT / "scripts" / "shared" / "config.py")
    assert os.path.normpath(cfg.CONFIG_DIR) == os.path.normpath(service_home / ".open-ace")
    assert os.path.normpath(cfg.DB_PATH) == os.path.normpath(service_home / ".open-ace" / "ace.db")


class _DictRow(dict):
    """Stand-in for psycopg2 RealDictRow (dict subclass, string keys only)."""


class _FakeDBModule:
    """Minimal DB module for both the installer script and the app validator."""

    def __init__(self, rows=None, error=None):
        self.rows = rows or []
        self.error = error

    @staticmethod
    def _convert_sql(sql):
        return sql

    def get_connection(self):
        if self.error is not None:
            raise self.error

        class _Conn:
            def __init__(self, rows):
                self._rows = rows

            def cursor(self):
                return self

            def execute(self, *args, **kwargs):
                return self

            def fetchall(self):
                return list(self._rows)

            def close(self):
                pass

        return _Conn(self.rows)


def test_normalize_mapping_row_dict_style():
    """Issue #3527: PostgreSQL RealDictRow rows are Mapping-like."""
    row = _DictRow(username="admin", system_account="workspace-user")
    assert VALIDATOR.normalize_mapping_row(row) == ("admin", "workspace-user")
    assert VALIDATOR.normalize_mapping_row({"username": "admin", "system_account": None}) == (
        "admin",
        None,
    )


def test_normalize_mapping_row_tuple_style():
    """Issue #3527: tuple/list rows keep working (sqlite tests and stubs)."""
    assert VALIDATOR.normalize_mapping_row(("admin", "workspace-user")) == (
        "admin",
        "workspace-user",
    )
    assert VALIDATOR.normalize_mapping_row(["admin", None]) == ("admin", None)


def test_normalize_mapping_row_sqlite_row_style():
    """Issue #3527: sqlite3.Row supports positional access but is not a Mapping."""
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    row = conn.execute("SELECT 'admin' AS username, 'acct' AS system_account").fetchone()
    assert VALIDATOR.normalize_mapping_row(row) == ("admin", "acct")
    conn.close()


def test_cli_dict_style_rows_pass_when_accounts_valid(fake_pwd, monkeypatch, tmp_path, capsys):
    """Issue #3527: valid mappings must pass once dict rows are read correctly."""
    fake_pwd({"workspace-user": 1500})
    module = _load("preflight3527dict", ROOT / "scripts" / "preflight_os_user_mapping.py")
    rows = [_DictRow(username="admin", system_account="workspace-user")]
    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(db=_FakeDBModule(rows)))
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "os_user"}}}', encoding="utf-8")

    rc = module.main(["--config", str(config), "--json"])

    assert rc == 0
    assert json.loads(capsys.readouterr().out)["findings"] == []


def test_cli_tuple_style_rows_still_supported(fake_pwd, monkeypatch, tmp_path, capsys):
    """Issue #3527: positional rows remain supported after the dict-row fix."""
    fake_pwd({"workspace-user": 987})
    module = _load("preflight3527tuple", ROOT / "scripts" / "preflight_os_user_mapping.py")
    rows = [("admin", "workspace-user")]
    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(db=_FakeDBModule(rows)))
    monkeypatch.setenv("OPENACE_SERVICE_ACCOUNT", "workspace-user")
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "os_user"}}}', encoding="utf-8")

    rc = module.main(["--config", str(config), "--json"])

    assert rc == 1
    assert "reserved_system_account" in capsys.readouterr().out


def test_cli_db_error_reports_type_and_redacts_credentials(monkeypatch, tmp_path, capsys):
    """Issue #3527: read failures keep exit code 2 but expose a useful, safe error."""
    module = _load("preflight3527error", ROOT / "scripts" / "preflight_os_user_mapping.py")
    error = RuntimeError(
        "connect failed: postgresql://svc:SYNTHETIC_SECRET@db.internal:5432/ace"
        "?password=SYNTHETIC_PW"
    )
    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(db=_FakeDBModule(error=error)))
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "os_user"}}}', encoding="utf-8")

    rc = module.main(["--config", str(config)])

    err = capsys.readouterr().err
    assert rc == 2
    assert "RuntimeError: connect failed" in err
    assert "SYNTHETIC_SECRET" not in err
    assert "SYNTHETIC_PW" not in err
    assert "***@" in err
    assert "password=***" in err


def _install_fake_app_db(monkeypatch, fake_db):
    monkeypatch.setitem(sys.modules, "app", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "app.repositories", SimpleNamespace(database=fake_db))
    monkeypatch.setitem(sys.modules, "app.repositories.database", fake_db)


def test_collect_db_findings_with_dict_rows(fake_pwd, monkeypatch):
    """Issue #3527: the app-side warning path also reads PostgreSQL rows correctly."""
    fake_pwd({"workspace-user": 1500})
    rows = [_DictRow(username="admin", system_account="workspace-user")]
    _install_fake_app_db(monkeypatch, _FakeDBModule(rows))

    assert VALIDATOR.collect_db_findings() == []


def test_collect_db_findings_with_tuple_rows_reports_missing_account(fake_pwd, monkeypatch):
    """Issue #3527: findings are still produced for invalid positional rows."""
    fake_pwd({})
    _install_fake_app_db(monkeypatch, _FakeDBModule([("admin", "ghost")]))

    findings = VALIDATOR.collect_db_findings()

    assert len(findings) == 1
    assert findings[0].code == "identity_account_missing"


@pytest.mark.parametrize(
    ("raw", "secret", "redacted_marker"),
    [
        ("postgresql://svc:SYNTHETIC_A@db:5432/ace", "SYNTHETIC_A", "***@"),
        ("postgresql://u:p@ss@db:5432/ace", "p@ss@", "***@"),
        ("password=SYNTHETIC_B", "SYNTHETIC_B", "password=***"),
        ("passwd=SYNTHETIC_C", "SYNTHETIC_C", "passwd=***"),
        ("pwd=SYNTHETIC_D", "SYNTHETIC_D", "pwd=***"),
        ("password = SYNTHETIC_E", "SYNTHETIC_E", "password = ***"),
        ('{"password": "SYNTHETIC_F"}', "SYNTHETIC_F", '"password": "***"'),
        (
            '{"password": "SYNTHETIC_I with spaces"}',
            "SYNTHETIC_I",
            '"password": "***"',
        ),
        ("pass=SYNTHETIC_G&PGPASSWORD=SYNTHETIC_H", "SYNTHETIC_G", "pass=***"),
        (
            "postgresql://user:SYNTHETIC_J@/ace?host=/socket",
            "SYNTHETIC_J",
            "***@",
        ),
    ],
)
def test_sanitize_db_error_redacts_common_credential_forms(raw, secret, redacted_marker):
    """Issue #3527: DSN and parameter credentials must not reach the log."""
    sanitized = VALIDATOR.sanitize_db_error(raw)

    assert secret not in sanitized
    assert redacted_marker in sanitized


def test_sanitize_db_error_keeps_plain_diagnostics():
    assert VALIDATOR.sanitize_db_error("connection refused after 3 attempts") == (
        "connection refused after 3 attempts"
    )
    assert VALIDATOR.sanitize_db_error("bypass=enabled") == "bypass=enabled"


def test_normalize_mapping_row_mapping_without_column_names():
    """Issue #3527: missing column names fail clearly instead of mispairing."""
    for row in (
        _DictRow(username="admin", other="workspace-user"),
        _DictRow(id=7, username="admin"),
        _DictRow(username="admin"),
    ):
        with pytest.raises(ValueError, match="username/system_account"):
            VALIDATOR.normalize_mapping_row(row)
