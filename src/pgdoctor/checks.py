"""The checks. Each returns findings with the numbers behind them and a command to consider."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from .database import Database, hide_values

Severity = Literal["high", "medium", "low"]
ORDER: dict[Severity, int] = {"high": 0, "medium": 1, "low": 2}
USER_SCHEMAS = "n.nspname !~ '^pg_' AND n.nspname <> 'information_schema'"


@dataclass(frozen=True)
class Finding:
    check: str
    severity: Severity
    where: str
    problem: str
    suggestion: str
    evidence: dict[str, Any] = field(default_factory=dict)


def missing_foreign_key_indexes(db: Database) -> list[Finding]:
    rows = db.rows(
        f"""
        SELECT c.conrelid::regclass::text AS "table", c.conname AS name,
               array_agg(quote_ident(a.attname) ORDER BY k.position) AS columns,
               greatest(t.reltuples, 0)::bigint AS rows, c.confrelid::regclass::text AS parent
        FROM pg_constraint c
        JOIN pg_class t ON t.oid = c.conrelid
        JOIN pg_namespace n ON n.oid = t.relnamespace
        CROSS JOIN LATERAL unnest(c.conkey) WITH ORDINALITY AS k (number, position)
        JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = k.number
        WHERE c.contype = 'f' AND c.conparentid = 0 AND {USER_SCHEMAS}
          AND NOT EXISTS (
              -- The key columns must come first in the index, in any order.
              SELECT 1 FROM pg_index i
              WHERE i.indrelid = c.conrelid AND i.indisvalid AND i.indpred IS NULL
                AND (i.indkey::int2[])[0:cardinality(c.conkey) - 1] @> c.conkey)
        GROUP BY c.oid, t.reltuples ORDER BY t.reltuples DESC
        """
    )
    return [
        Finding(
            "missing foreign key index",
            "medium" if row["rows"] >= 10_000 else "low",
            f"{row['table']}.{row['name']}",
            f"Deleting or changing a row in {row['parent']} reads all of {row['table']}.",
            f"CREATE INDEX CONCURRENTLY ON {row['table']} ({', '.join(row['columns'])});",
            {"rows": row["rows"]},
        )
        for row in rows
    ]


def duplicate_indexes(db: Database) -> list[Finding]:
    rows = db.rows(
        f"""
        WITH x AS (
            SELECT i.*, i.indexrelid::regclass::text AS name, i.indrelid::regclass::text AS tab,
                   pg_relation_size(i.indexrelid) AS bytes, am.amname,
                   array_to_string(i.indkey::int2[], ' ') || ' ' AS keys,
                   coalesce(pg_get_expr(i.indexprs, i.indrelid), '') AS expressions,
                   coalesce(pg_get_expr(i.indpred, i.indrelid), '') AS predicate,
                   EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid) AS needed
            FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
            JOIN pg_am am ON am.oid = c.relam JOIN pg_namespace n ON n.oid = c.relnamespace
            WHERE i.indisvalid AND {USER_SCHEMAS})
        SELECT a.name, a.tab AS "table", a.bytes, b.name AS kept, a.keys = b.keys AS same
        FROM x a JOIN x b ON a.indrelid = b.indrelid AND a.indexrelid <> b.indexrelid
        WHERE a.amname = b.amname AND a.predicate = b.predicate AND a.expressions = b.expressions
          AND NOT a.needed AND NOT a.indisreplident
          AND a.indnatts = a.indnkeyatts AND b.indnatts = b.indnkeyatts
          AND (  -- the same index, or the first columns of a longer one
              (a.keys = b.keys AND a.indclass = b.indclass AND a.indoption = b.indoption
               AND a.indcollation = b.indcollation AND (b.indisunique OR NOT a.indisunique)
               AND (b.needed OR b.indisunique > a.indisunique OR a.indexrelid > b.indexrelid))
              OR (a.amname = 'btree' AND NOT a.indisunique AND a.expressions = ''
                  AND a.keys <> b.keys AND starts_with(b.keys, a.keys)
                  AND starts_with(b.indclass::text || ' ', a.indclass::text || ' ')
                  AND starts_with(b.indcollation::text || ' ', a.indcollation::text || ' ')
                  AND starts_with(b.indoption::text || ' ', a.indoption::text || ' ')))
        ORDER BY a.bytes DESC, a.name, b.name
        """
    )
    best = {row["name"]: row for row in reversed(rows)}
    return [
        Finding(
            "duplicate index",
            "medium" if row["bytes"] >= 100 * 1024 * 1024 else "low",
            row["name"],
            f"{row['kept']} "
            + ("is the same index." if row["same"] else "starts with its columns."),
            f"DROP INDEX CONCURRENTLY {row['name']};",
            {"table": row["table"], "bytes": row["bytes"]},
        )
        for row in best.values()
    ]


def unused_indexes(db: Database) -> list[Finding]:
    rows = db.rows(
        f"""
        SELECT i.indexrelid::regclass::text AS name, i.indrelid::regclass::text AS "table",
               pg_relation_size(i.indexrelid) AS bytes,
               s.n_tup_ins + s.n_tup_upd + s.n_tup_del AS writes,
               extract(day FROM now() - coalesce(d.stats_reset, pg_postmaster_start_time()))::int
                   AS days
        FROM pg_index i
        JOIN pg_stat_user_indexes u USING (indexrelid)
        JOIN pg_stat_user_tables s ON s.relid = i.indrelid
        JOIN pg_class c ON c.oid = i.indexrelid JOIN pg_namespace n ON n.oid = c.relnamespace
        JOIN pg_stat_database d ON d.datname = current_database()
        WHERE u.idx_scan = 0 AND NOT i.indisunique AND i.indisvalid AND NOT i.indisreplident
          AND {USER_SCHEMAS} AND pg_relation_size(i.indexrelid) >= 64 * 1024
          AND NOT EXISTS (SELECT 1 FROM pg_constraint c WHERE c.conindid = i.indexrelid)
        ORDER BY 3 DESC
        """
    )
    findings = []
    for row in rows:
        enough = row["days"] >= 30
        age = f"in {row['days']} days of statistics"
        findings.append(
            Finding(
                "unused index",
                "medium" if enough and row["bytes"] >= 100 * 1024 * 1024 else "low",
                row["name"],
                f"No query used it {age}, but every write to {row['table']} updates it.",
                f"DROP INDEX CONCURRENTLY {row['name']};"
                if enough
                else "Wait for 30 days of statistics, and look at the replicas too.",
                {key: row[key] for key in ("bytes", "writes", "days")},
            )
        )
    return findings


def invalid_indexes(db: Database) -> list[Finding]:
    rows = db.rows(
        f"""
        SELECT i.indexrelid::regclass::text AS name, i.indrelid::regclass::text AS "table"
        FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
        WHERE NOT i.indisvalid AND c.relkind = 'i' AND {USER_SCHEMAS}
          AND NOT EXISTS (SELECT 1 FROM pg_stat_progress_create_index p
                          WHERE p.index_relid = i.indexrelid)
        """
    )
    return [
        Finding(
            "invalid index",
            "medium",
            row["name"],
            f"Building it on {row['table']} failed. Queries ignore it, writes still update it.",
            f"REINDEX INDEX CONCURRENTLY {row['name']};",
        )
        for row in rows
    ]


def dead_rows(db: Database) -> list[Finding]:
    rows = db.rows(
        """
        SELECT relid::regclass::text AS "table", n_live_tup AS live, n_dead_tup AS dead,
               coalesce(last_autovacuum, last_vacuum)::text AS last_vacuum
        FROM pg_stat_user_tables
        WHERE n_dead_tup >= 10000 AND n_dead_tup > 0.2 * n_live_tup ORDER BY n_dead_tup DESC
        """
    )
    return [
        Finding(
            "dead rows",
            "high" if row["dead"] > row["live"] else "medium",
            row["table"],
            "Many deleted or old rows were not cleaned up, so scans read them for nothing.",
            f"VACUUM (ANALYZE) {row['table']}; then look for old open transactions, which stop"
            " the cleanup, and lower autovacuum_vacuum_scale_factor for this table.",
            {key: row[key] for key in ("live", "dead", "last_vacuum")},
        )
        for row in rows
    ]


def stale_statistics(db: Database) -> list[Finding]:
    rows = db.rows(
        """
        SELECT relid::regclass::text AS "table", n_live_tup AS live, n_mod_since_analyze AS changed,
               coalesce(last_autoanalyze, last_analyze)::text AS last_analyze
        FROM pg_stat_user_tables
        WHERE n_live_tup >= 1000 AND n_mod_since_analyze > 0.3 * n_live_tup
        ORDER BY n_mod_since_analyze DESC
        """
    )
    return [
        Finding(
            "stale statistics",
            "medium" if row["last_analyze"] is None else "low",
            row["table"],
            "Much changed since the last ANALYZE, so the planner works with wrong numbers.",
            f"ANALYZE {row['table']};",
            {key: row[key] for key in ("live", "changed", "last_analyze")},
        )
        for row in rows
    ]


def many_full_scans(db: Database) -> list[Finding]:
    rows = db.rows(
        """
        SELECT relid::regclass::text AS "table", n_live_tup AS live, seq_scan AS full_scans,
               coalesce(idx_scan, 0) AS index_scans, seq_tup_read / seq_scan AS rows_per_scan
        FROM pg_stat_user_tables
        WHERE seq_scan >= 50 AND n_live_tup >= 10000 AND seq_scan > coalesce(idx_scan, 0)
          AND seq_tup_read / seq_scan > 0.5 * n_live_tup
        ORDER BY seq_tup_read DESC
        """
    )
    return [
        Finding(
            "many full scans",
            "medium",
            row["table"],
            "Queries often read the whole table.",
            "Find them with slow_queries, then see with explain_query which filter needs an index.",
            {key: row[key] for key in ("live", "full_scans", "index_scans", "rows_per_scan")},
        )
        for row in rows
    ]


def numbers_running_out(db: Database) -> list[Finding]:
    rows = db.rows(
        f"""
        SELECT a.attrelid::regclass::text AS "table", quote_ident(a.attname) AS "column",
               format_type(a.atttypid, NULL) AS type, s.last_value,
               has_sequence_privilege(q.oid, 'SELECT, USAGE') AS visible,
               least(s.max_value, CASE a.atttypid WHEN 'int2'::regtype THEN 32767
                     WHEN 'int4'::regtype THEN 2147483647 ELSE s.max_value END) AS highest
        FROM pg_depend d
        JOIN pg_class q ON q.oid = d.objid AND q.relkind = 'S'
        JOIN pg_namespace n ON n.oid = q.relnamespace
        JOIN pg_sequences s ON s.schemaname = n.nspname AND s.sequencename = q.relname
        JOIN pg_attribute a ON a.attrelid = d.refobjid AND a.attnum = d.refobjsubid
        WHERE d.classid = 'pg_class'::regclass AND d.refclassid = 'pg_class'::regclass
          AND d.deptype IN ('a', 'i') AND NOT s.cycle
          AND s.increment_by > 0 AND {USER_SCHEMAS}
        """
    )
    findings = []
    if hidden := sum(not row["visible"] for row in rows):
        findings.append(
            Finding(
                "no access",
                "low",
                f"{hidden} sequences",
                "This role cannot read them, so numbers that run out would not be noticed.",
                "GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO pgdoctor;",
            )
        )
    for row in rows:
        used = float(row["last_value"] or 0) / float(row["highest"])
        if used >= 0.5:
            findings.append(
                Finding(
                    "numbers running out",
                    "high" if used >= 0.8 else "medium",
                    f"{row['table']}.{row['column']}",
                    f"{used:.0%} of the {row['type']} range is used. At 100% every insert fails.",
                    "Move the column to bigint: add a new column, copy in batches, then switch.",
                    {"last_value": row["last_value"], "highest": int(row["highest"])},
                )
            )
    return findings


def transaction_age(db: Database) -> list[Finding]:
    rows = db.rows(
        """
        SELECT datname AS name, age(datfrozenxid) AS age,
               current_setting('autovacuum_freeze_max_age')::bigint AS freeze
        FROM pg_database WHERE datallowconn ORDER BY 2 DESC
        """
    )
    return [
        Finding(
            "transaction numbers running out",
            "high" if row["age"] >= 1_000_000_000 else "medium",
            row["name"],
            "Old rows are not frozen. PostgreSQL refuses writes at about 2.1 billion.",
            "Find what stops autovacuum: old or prepared transactions, or replication slots.",
            {"age": row["age"]},
        )
        for row in rows
        if row["age"] > 1.5 * row["freeze"]
    ]


def sessions(db: Database, idle: str = "60 seconds", active: str = "5 minutes") -> list[Finding]:
    rows = db.rows(
        """
        SELECT pid, state, extract(epoch FROM now() - xact_start)::int AS transaction_seconds,
               extract(epoch FROM now() - state_change)::int AS state_seconds, query
        FROM pg_stat_activity
        WHERE backend_type = 'client backend' AND pid <> pg_backend_pid()
          AND ((state LIKE 'idle in transaction%%' AND now() - state_change > %(idle)s::interval)
               OR (state = 'active' AND now() - xact_start > %(active)s::interval))
        ORDER BY xact_start
        """,
        {"idle": idle, "active": active},
    )
    findings = []
    for row in rows:
        waits = row["state"] != "active"
        findings.append(
            Finding(
                "idle transaction" if waits else "long query",
                "high" if row["transaction_seconds"] >= 900 else "medium",
                f"pid {row['pid']}",
                "The transaction is open but does nothing. It keeps its locks and stops cleanup."
                if waits
                else "One statement has been running for a long time.",
                "Fix the application: commit before slow work. As a safety net, set"
                " idle_in_transaction_session_timeout."
                if waits
                else f"Look at its plan. To stop it: SELECT pg_cancel_backend({row['pid']});",
                {
                    "transaction_seconds": row["transaction_seconds"],
                    "query": hide_values(row["query"]),
                },
            )
        )
    return findings


def connections(db: Database) -> list[Finding]:
    row = db.one(
        """
        SELECT count(*) AS used, current_setting('max_connections')::int AS allowed,
               count(*) FILTER (WHERE state = 'idle') AS idle
        FROM pg_stat_activity WHERE backend_type = 'client backend'
        """
    )
    if row["used"] < 0.8 * row["allowed"]:
        return []
    return [
        Finding(
            "connections",
            "high" if row["used"] >= 0.95 * row["allowed"] else "medium",
            "server",
            f"{row['used']} of {row['allowed']} connections are in use, {row['idle']} are idle.",
            "Use a connection pool such as PgBouncer before you raise max_connections.",
            row,
        )
    ]


def own_rights(db: Database) -> list[Finding]:
    row = db.one("SELECT rolname, rolsuper FROM pg_roles WHERE rolname = current_user")
    if not row["rolsuper"]:
        return []
    return [
        Finding(
            "own rights",
            "medium",
            f"role {row['rolname']}",
            "pgdoctor is connected as a superuser, which it does not need.",
            "CREATE ROLE pgdoctor LOGIN PASSWORD '...' IN ROLE pg_monitor;",
        )
    ]


CHECKS: tuple[Callable[[Database], list[Finding]], ...] = (
    sessions,
    connections,
    transaction_age,
    numbers_running_out,
    dead_rows,
    stale_statistics,
    many_full_scans,
    invalid_indexes,
    missing_foreign_key_indexes,
    duplicate_indexes,
    unused_indexes,
    own_rights,
)


def check_all(db: Database) -> list[Finding]:
    return sorted((f for check in CHECKS for f in check(db)), key=lambda f: ORDER[f.severity])
