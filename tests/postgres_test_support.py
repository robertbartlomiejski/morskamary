"""Fresh databases on the loopback-only disposable PostgreSQL rehearsal service."""
from __future__ import annotations

import os
from collections.abc import Iterator
from uuid import uuid4

import pytest


@pytest.fixture(name="isolated_postgres_dsn")
def isolated_postgres_dsn() -> Iterator[str]:
    if os.getenv("MOR25_TEST_POSTGRES") != "1":
        pytest.skip("requires the isolated rehearsal PostgreSQL service")
    import psycopg
    from psycopg import sql
    from psycopg.conninfo import make_conninfo

    # This fixed loopback service has no production credentials or configurable
    # remote endpoint. Each invocation owns exactly one disposable database.
    admin_dsn = "postgresql://postgres@127.0.0.1:55432/mor25_fixture"
    name = "mor25_test_" + uuid4().hex
    with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as admin:
        admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    try:
        yield make_conninfo(admin_dsn, dbname=name)
    finally:
        with psycopg.connect(admin_dsn, autocommit=True, connect_timeout=5) as admin:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
