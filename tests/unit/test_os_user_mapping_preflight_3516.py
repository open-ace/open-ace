"""Unit tests for os_user identity-mapping validation (Issue #3516)."""

from __future__ import annotations

import importlib.util
import os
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
