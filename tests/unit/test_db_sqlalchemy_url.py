"""Regression tests for Issue #3508.

The production requirements ship psycopg2 only. SQLAlchemy 2.x otherwise picks
psycopg3 for a bare ``postgresql://`` URL, so SQLAlchemy consumers must pin the
driver without changing the raw URL used by ``psycopg2.connect()``.
"""

from __future__ import annotations

import pytest
import sqlalchemy as sa

from scripts.shared.db import normalize_sqlalchemy_url


def test_bare_postgresql_url_is_pinned_and_tail_is_byte_exact():
    raw = (
        "postgresql://svc:p%40ss%2Fword@db.example:5432/appdb"
        "?gssencmode=disable&sslmode=require"
    )
    normalized = normalize_sqlalchemy_url(raw)

    assert normalized == "postgresql+psycopg2://" + raw[len("postgresql://") :]
    assert "p%40ss%2Fword" in normalized
    assert "gssencmode=disable" in normalized
    assert "sslmode=require" in normalized


def test_scheme_match_is_case_insensitive_without_rewriting_bytes():
    raw = "PostgreSQL://svc@db.example/appdb?gssencmode=disable"
    assert normalize_sqlalchemy_url(raw) == (
        "postgresql+psycopg2://" + raw[len("PostgreSQL://") :]
    )


@pytest.mark.parametrize(
    "raw",
    [
        "postgresql+psycopg2://svc@db.example/appdb?gssencmode=disable",
        "postgresql+psycopgX://svc@db.example/appdb",
        "sqlite:///:memory:",
        "sqlite:////var/lib/example/ace.db",
        "mysql://svc@db.example/appdb",
        "not-a-url",
    ],
)
def test_non_bare_urls_are_returned_unchanged(raw):
    assert normalize_sqlalchemy_url(raw) == raw


def test_normalization_is_idempotent():
    raw = "postgresql://svc:p%40ss@db.example/appdb?gssencmode=disable"
    once = normalize_sqlalchemy_url(raw)
    assert normalize_sqlalchemy_url(once) == once


def test_create_engine_uses_psycopg2_without_connecting():
    pytest.importorskip("psycopg2")
    raw = "postgresql://svc:p%40ss@db.example/appdb?gssencmode=disable"
    engine = sa.create_engine(normalize_sqlalchemy_url(raw))
    try:
        assert engine.dialect.driver == "psycopg2"
    finally:
        engine.dispose()
