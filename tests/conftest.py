import os
from collections.abc import Iterator

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from pgdoctor.database import Database

ADMIN = os.environ.get("PGDOCTOR_TEST_DSN", "")
SICK = """
CREATE EXTENSION pg_stat_statements;
CREATE TABLE parent (id int PRIMARY KEY, a int, b int, UNIQUE (a, b));
INSERT INTO parent SELECT n, n, n FROM generate_series(1, 100) n;
CREATE TABLE child (id int PRIMARY KEY, parent_id int REFERENCES parent, name text, made date);
INSERT INTO child SELECT n, n % 100 + 1, 'customer ' || n, '2026-01-01' FROM
    generate_series(1, 20000) n;
CREATE INDEX child_name ON child (name);
CREATE INDEX child_name_again ON child (name);
CREATE INDEX child_name_made ON child (name, made);
CREATE TABLE junk (id int) WITH (autovacuum_enabled = false);
INSERT INTO junk SELECT generate_series(1, 30000);
DELETE FROM junk WHERE id > 5000;
CREATE TABLE twice (id int);
INSERT INTO twice VALUES (1), (1);
CREATE TABLE ticket (id serial PRIMARY KEY, small smallserial);
SELECT setval('ticket_small_seq', 30000);
"""
HEALTHY = """
CREATE EXTENSION pg_stat_statements;
CREATE TABLE parent (id int PRIMARY KEY, a int, b int, UNIQUE (a, b));
CREATE TABLE child (id bigserial PRIMARY KEY, parent_id int REFERENCES parent, a int, b int,
    name text, made date, FOREIGN KEY (a, b) REFERENCES parent (a, b));
CREATE INDEX ON child (parent_id);
CREATE INDEX ON child (b, a, made);
-- These look alike but each one serves other queries.
CREATE INDEX ON child (name);
CREATE INDEX ON child (name text_pattern_ops, made);
CREATE INDEX ON child (name DESC, made);
CREATE INDEX ON child (name) WHERE made IS NULL;
CREATE INDEX ON child (name) INCLUDE (made);
CREATE INDEX ON child (lower(name));
CREATE INDEX ON child USING hash (name);
"""


def _create(name: str, setup: str) -> str:
    with psycopg.connect(ADMIN, autocommit=True) as conn:
        conn.execute(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
        conn.execute(f"CREATE DATABASE {name}")
        if not conn.execute("SELECT 1 FROM pg_roles WHERE rolname = 'doctor'").fetchone():
            conn.execute("CREATE ROLE doctor LOGIN PASSWORD 'dev' IN ROLE pg_monitor")
    dsn = make_conninfo(ADMIN, dbname=name)
    with psycopg.connect(dsn, autocommit=True) as conn:
        conn.execute(setup)
        conn.execute("GRANT SELECT ON ALL TABLES IN SCHEMA public TO doctor")
        conn.execute("GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO doctor")
    return dsn


@pytest.fixture(scope="session")
def sick_admin() -> Iterator[str]:
    if not ADMIN:
        pytest.skip("set PGDOCTOR_TEST_DSN to a PostgreSQL superuser")
    dsn = _create("pgdoctor_sick", SICK)
    with psycopg.connect(dsn, autocommit=True) as conn:
        with pytest.raises(psycopg.errors.UniqueViolation):
            conn.execute("CREATE UNIQUE INDEX CONCURRENTLY broken ON twice (id)")
        conn.execute("ANALYZE parent, child")
        conn.execute("SET enable_indexscan = off; SET enable_indexonlyscan = off")
        for _ in range(60):
            conn.execute("SELECT count(made) FROM child WHERE made > '2020-01-01'")
        conn.execute("SELECT pg_stat_force_next_flush()")
    yield dsn


@pytest.fixture(scope="session")
def sick(sick_admin: str) -> Database:
    """Connected as a role with only pg_monitor and SELECT."""
    return Database(make_conninfo(sick_admin, user="doctor"))


@pytest.fixture(scope="session")
def healthy() -> Database:
    if not ADMIN:
        pytest.skip("set PGDOCTOR_TEST_DSN to a PostgreSQL superuser")
    return Database(make_conninfo(_create("pgdoctor_healthy", HEALTHY), user="doctor"))
