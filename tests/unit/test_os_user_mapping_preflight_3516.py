"""Unit tests for os_user identity-mapping validation (Issue #3516)."""

from __future__ import annotations

import importlib.util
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
        monkeypatch.setattr(VALIDATOR, "pwd", _FakePwd(accounts, shells), raising=False)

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
    monkeypatch.setattr(VALIDATOR, "pwd", _FakePwd({"openace": 987}), raising=False)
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

    sys.modules["shared"] = SimpleNamespace(db=FakeDB)
    monkeypatch.setenv("OPENACE_SERVICE_ACCOUNT", "openace")
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "os_user"}}}', encoding="utf-8")

    rc = module.main(["--config", str(config), "--json"])
    assert rc == 1
    payload = capsys.readouterr().out
    assert "reserved_system_account" in payload


def test_cli_script_skips_non_os_user(monkeypatch, tmp_path, capsys):
    module = _load("preflight3516b", ROOT / "scripts" / "preflight_os_user_mapping.py")
    monkeypatch.setattr(module, "pwd", _FakePwd({"openace": 987}), raising=False)
    config = tmp_path / "config.json"
    config.write_text('{"workspace": {"isolation": {"level": "none"}}}', encoding="utf-8")
    rc = module.main(["--config", str(config), "--json"])
    assert rc == 0
    assert "skipped" in capsys.readouterr().out
