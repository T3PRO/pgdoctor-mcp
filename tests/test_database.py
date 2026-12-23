import threading
import time
from typing import Any

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from pgdoctor import checks, queries
from pgdoctor.cli import main
from pgdoctor.database import Database, NotAllowed, hide_values, only_select


def test_every_problem_is_found(sick: Database) -> None:
    found = {(f.check, f.where): f for f in checks.check_all(sick)}
    assert set(found) == {
        ("numbers running out", "ticket.small"),
        ("dead rows", "junk"),
        ("stale statistics", "junk"),
        ("many full scans", "child"),
        ("invalid index", "broken"),
        ("missing foreign key index", "child.child_parent_id_fkey"),
        ("duplicate index", "child_name"),
        ("duplicate index", "child_name_again"),
        ("unused index", "child_name"),
        ("unused index", "child_name_again"),
        ("unused index", "child_name_made"),
    }
    assert found["numbers running out", "ticket.small"].severity == "high"
    assert found["dead rows", "junk"].evidence["dead"] == 25000
    assert [f.severity for f in checks.check_all(sick)] == sorted(
        (f.severity for f in found.values()), key=lambda s: checks.ORDER[s]
    )


def test_a_healthy_database_has_no_findings(healthy: Database) -> None:
    assert checks.check_all(healthy) == []


def test_suggested_commands_work(sick_admin: str, sick: Database) -> None:
    fixes = [f.suggestion for f in checks.check_all(sick) if f.suggestion.endswith(";")]
    kinds = ("CREATE INDEX", "DROP INDEX", "ANALYZE")
    commands = [fix for fix in fixes if fix.startswith(kinds)]
    assert len(commands) >= 4
    with psycopg.connect(sick_admin, autocommit=True) as conn:
        for command in commands:
            valid = command.replace(" CONCURRENTLY", "")
            with conn.transaction(force_rollback=True):
                conn.execute(valid)


def test_missing_rights_are_reported(sick_admin: str) -> None:
    with psycopg.connect(sick_admin, autocommit=True) as conn:
        conn.execute("DROP ROLE IF EXISTS stranger")
        conn.execute("CREATE ROLE stranger LOGIN PASSWORD 'dev' IN ROLE pg_monitor")
    found = checks.numbers_running_out(Database(make_conninfo(sick_admin, user="stranger")))
    assert [(f.check, f.where) for f in found] == [("no access", "2 sequences")]
    assert "superuser" in checks.own_rights(Database(sick_admin))[0].problem


def test_sessions(sick_admin: str, sick: Database) -> None:
    with psycopg.connect(sick_admin) as conn:
        conn.execute("SELECT count(*) FROM parent WHERE id = 4711")
        time.sleep(0.05)
        found = checks.sessions(sick, idle="0 seconds")
        mine = [f for f in found if f.where == f"pid {conn.info.backend_pid}"]
        assert mine[0].check == "idle transaction"
        assert mine[0].evidence["query"] == "SELECT count(*) FROM parent WHERE id = $1"


class Fake(Database):
    def __init__(self, **row: Any) -> None:
        self.row = row

    def rows(self, sql: str, values: Any = None) -> list[dict[str, Any]]:
        return [self.row]


@pytest.mark.parametrize(("used", "expected"), [(79, []), (80, ["medium"]), (95, ["high"])])
def test_connections(used: int, expected: list[str]) -> None:
    found = checks.connections(Fake(used=used, allowed=100, idle=3))
    assert [f.severity for f in found] == expected


@pytest.mark.parametrize(
    ("age", "expected"), [(300_000_000, []), (400_000_000, ["medium"]), (1_500_000_000, ["high"])]
)
def test_transaction_age(age: int, expected: list[str]) -> None:
    found = checks.transaction_age(Fake(name="d", age=age, freeze=200_000_000))
    assert [f.severity for f in found] == expected


def test_blocking_shows_the_root(sick_admin: str, sick: Database) -> None:
    assert queries.blocking(sick) == []
    with psycopg.connect(sick_admin) as holder, psycopg.connect(sick_admin) as waiter:
        holder.execute("UPDATE parent SET a = 1000 WHERE id = 1")
        sql = "UPDATE parent SET a = 2000 WHERE id = 1"
        thread = threading.Thread(target=waiter.execute, args=(sql,))
        thread.start()
        deadline = time.monotonic() + 5
        while not (rows := queries.blocking(sick)) and time.monotonic() < deadline:
            time.sleep(0.02)
        holder.rollback()
        thread.join()
        waiter.rollback()
        pid = holder.info.backend_pid
    first, second = rows
    assert (first["pid"], first["root"]) == (pid, True)
    assert second["waits_for"] == [pid]
    assert second["query"] == "UPDATE parent SET a = $1 WHERE id = $2"


def test_slow_queries_hide_values(sick_admin: str, sick: Database) -> None:
    with psycopg.connect(sick_admin) as conn:
        conn.execute("SELECT count(*) FROM child WHERE name = 'customer 77' /* ada@x.io */")
    for order in queries._ORDER:
        rows = queries.slow_queries(sick, order, 50)["queries"]
        texts = [row["query"] for row in rows]
        assert "SELECT count(*) FROM child WHERE name = $1" in texts
        assert not any("77" in text or "ada@" in text for text in texts)
    assert len(queries.slow_queries(sick, limit=2)["queries"]) == 2


def test_missing_extension_is_explained(sick_admin: str) -> None:
    result = queries.slow_queries(Database(make_conninfo(sick_admin, dbname="postgres")))
    assert "CREATE EXTENSION" in result["note"]


def test_explain_finds_the_missing_index(sick: Database) -> None:
    result = queries.explain(sick, "SELECT * FROM child WHERE parent_id = 7;")
    assert result["steps"][0]["table"] == "public.child"
    assert "Reads all 20000 rows of public.child to find about" in result["notes"][0]
    fine = queries.explain(sick, "SELECT * FROM child WHERE id = 7")
    assert fine["steps"][0]["index"] == "child_pkey"
    assert "Nothing remarkable" in fine["notes"][0]
    loop = queries.explain(sick, "SELECT 1 FROM child a JOIN child b ON a.parent_id < b.parent_id")
    assert "rows one by one" in loop["notes"][0]


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM child",
        "SELECT 1; DROP TABLE child",
        "SELECT * INTO copy FROM child",
        "SELECT * FROM child FOR UPDATE",
        "EXPLAIN ANALYZE DELETE FROM child",
        "ANALYZE child",
        "(ANALYZE) SELECT 1",
        "COMMIT",
        "",
        "SELEC 1",
    ],
)
def test_only_one_select(sql: str) -> None:
    with pytest.raises(NotAllowed):
        only_select(sql)


def test_the_connection_itself_is_read_only(sick_admin: str, sick: Database) -> None:
    for db in (sick, Database(sick_admin)):
        with pytest.raises(psycopg.errors.ReadOnlySqlTransaction):
            db.rows("CREATE TABLE x (a int)")
    with pytest.raises(psycopg.errors.QueryCanceled):
        sick.rows("SELECT pg_sleep(9)")


def test_describe_table(sick: Database) -> None:
    result = queries.describe_table(sick, "public.child")
    assert [c["name"] for c in result["columns"]] == ["id", "parent_id", "name", "made"]
    assert len(result["indexes"]) == 4
    assert result["numbers"]["live_rows"] == 20000
    for name in ("nope", "child; DROP TABLE child", "'"):
        with pytest.raises((NotAllowed, psycopg.Error)):
            queries.describe_table(sick, name)


@pytest.mark.parametrize(
    ("sql", "hidden"),
    [
        ("SELECT * FROM a WHERE b = 'x' AND c = 5", "SELECT * FROM a WHERE b = $1 AND c = $2"),
        ("SELECT 1 -- ada@x.io", "SELECT $1"),
        ("SELECT /* 'a' */ b", "SELECT b"),
        ("update t set a = 'ada@x", "UPDATE ... (hidden: cannot be parsed)"),
        ("", ""),
        ("SELECT 'größe', 'ü' /* ü */ FROM t", "SELECT $1, $2 FROM t"),
    ],
)
def test_hide_values(sql: str, hidden: str) -> None:
    assert hide_values(sql) == hidden


def test_report(sick_admin: str, sick: Database, capsys: pytest.CaptureFixture[str]) -> None:
    dsn = make_conninfo(sick_admin, user="doctor")
    assert main(["--dsn", dsn, "report"]) == 1
    out = capsys.readouterr().out
    assert "## high: numbers running out (ticket.small)" in out
    assert main(["--dsn", dsn.replace("pgdoctor_sick", "pgdoctor_healthy"), "report"]) in (0, 2)
    assert main(["--dsn", "postgresql://nobody:x@127.0.0.1:1/x", "report"]) == 2
    assert main(["--dsn", "", "report"]) == 2
