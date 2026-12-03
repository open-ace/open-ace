"""Unit tests for init_db's guarded admin mapping replacement (Issue #3516)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"


@pytest.fixture
def init_db(monkeypatch):
    """Load scripts/init_db.py with a fake shared.db module."""

    class FakeDB:
        existing: dict = {}

        @staticmethod
        def get_user_by_username(username):
            return FakeDB.existing.get(username)

        @staticmethod
        def update_user(user_id, system_account=None):
            FakeDB.existing["_updates"] = FakeDB.existing.get("_updates", [])
            FakeDB.existing["_updates"].append(system_account)

        @staticmethod
        def create_user_with_is_active(**kwargs):
            FakeDB.existing["_created"] = kwargs
            return True

        @staticmethod
        def get_connection():
            raise AssertionError("not used")

    monkeypatch.setitem(sys.modules, "shared", SimpleNamespace(db=FakeDB))
    spec = importlib.util.spec_from_file_location("init_db3516", SCRIPTS / "init_db.py")
    module = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(module)
    module.db = FakeDB
    FakeDB.existing = {}
    return module, FakeDB


class _FakePwd:
    def __init__(self, accounts):
        self.accounts = accounts

    def getpwnam(self, name):
        if name not in self.accounts:
            raise KeyError(name)
        return SimpleNamespace(pw_uid=self.accounts[name])


def test_replace_flag_updates_reserved_mapping(init_db, monkeypatch):
    module, fake = init_db
    fake.existing["admin"] = {"id": 1, "system_account": "openace"}
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({"openace": 987}))

    ok, is_new = module.create_default_admin(
        system_account="openace-admin", replace_reserved_mapping=True
    )
    assert ok and not is_new
    assert fake.existing["_updates"] == ["openace-admin"]


def test_replace_flag_keeps_regular_custom_mapping(init_db, monkeypatch):
    module, fake = init_db
    fake.existing["admin"] = {"id": 1, "system_account": "existing-user"}
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({"existing-user": 1500}))

    ok, _ = module.create_default_admin(
        system_account="openace-admin", replace_reserved_mapping=True
    )
    assert ok
    assert fake.existing.get("_updates", []) == []


def test_without_flag_does_not_replace_reserved_mapping(init_db, monkeypatch):
    module, fake = init_db
    fake.existing["admin"] = {"id": 1, "system_account": "openace"}
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({"openace": 987}))

    module.create_default_admin(system_account="openace-admin")
    assert fake.existing.get("_updates", []) == []


def test_missing_account_mapping_is_replaced_on_linux(init_db, monkeypatch):
    """A mapping to a deleted account must be replaced (Issue #3516)."""
    module, fake = init_db
    fake.existing["admin"] = {"id": 1, "system_account": "stale-user"}
    fake_pwd = _FakePwd({})
    monkeypatch.setitem(sys.modules, "pwd", fake_pwd)  # emulate Linux pwd module

    ok, _ = module.create_default_admin(
        system_account="openace-admin", replace_reserved_mapping=True
    )
    assert ok
    assert fake.existing["_updates"] == ["openace-admin"]


def test_null_mapping_is_filled_without_flag(init_db, monkeypatch):
    module, fake = init_db
    fake.existing["admin"] = {"id": 1, "system_account": None}
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({}))

    module.create_default_admin(system_account="openace-admin")
    assert fake.existing["_updates"] == ["openace-admin"]


def test_new_admin_uses_provided_account(init_db, monkeypatch):
    module, fake = init_db
    monkeypatch.setitem(sys.modules, "pwd", _FakePwd({}))
    ok, is_new = module.create_default_admin(system_account="openace-admin")
    assert ok and is_new
    assert fake.existing["_created"]["system_account"] == "openace-admin"


def test_main_prefers_dedicated_account_env(init_db, monkeypatch):
    module, fake = init_db
    monkeypatch.setenv("OPENACE_ADMIN_SYSTEM_ACCOUNT", "openace-admin")
    monkeypatch.setenv("OPENACE_SYSTEM_ACCOUNT", "openace")
    monkeypatch.setenv("OPENACE_ADMIN_MAPPING_REPLACE_RESERVED", "1")
    monkeypatch.setattr(module, "pwd", _FakePwd({}), raising=False)
    monkeypatch.setattr(sys, "argv", ["init_db.py"])

    monkeypatch.setattr(module, "create_default_tenant", lambda: True)
    captured = {}
    monkeypatch.setattr(
        module,
        "create_default_admin",
        lambda **kwargs: captured.update(kwargs) or (True, True),
    )
    module.main()
    assert captured["system_account"] == "openace-admin"
    assert captured["replace_reserved_mapping"] is True
