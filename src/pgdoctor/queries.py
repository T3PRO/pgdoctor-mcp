"""Slow queries, query plans, lock chains and table details."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any, Literal

from .database import Database, NotAllowed, Row, hide_values, only_select

OrderBy = Literal["total_time", "mean_time", "calls", "blocks_read"]
_ORDER = {
    "total_time": "s.total_exec_time",
    "mean_time": "s.mean_exec_time",
    "calls": "s.calls",
    "blocks_read": "s.shared_blks_read",
}


def slow_queries(db: Database, order_by: OrderBy = "total_time", limit: int = 10) -> Row:
    if not db.rows("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'"):
        return {
            "queries": [],
            "note": "The extension pg_stat_statements is missing. Add it to"
            " shared_preload_libraries, restart, then run CREATE EXTENSION pg_stat_statements;",
        }
    rows = db.rows(
        f"""
        SELECT s.queryid::text AS id, s.query, s.calls, s.rows,
               round(s.total_exec_time)::bigint AS total_ms,
               round(s.mean_exec_time::numeric, 2)::float AS mean_ms,
               round((100 * s.total_exec_time / nullif(sum(s.total_exec_time) OVER (), 0))::numeric,
                     1)::float AS percent_of_time,
               s.shared_blks_hit AS blocks_from_cache, s.shared_blks_read AS blocks_read
        FROM pg_stat_statements s
        WHERE s.dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
          AND s.query !~* '^\\s*(explain|begin|commit|rollback|set|show)\\M'
        ORDER BY {_ORDER[order_by]} DESC LIMIT %(limit)s
        """,
        {"limit": max(1, min(limit, 50))},
    )
    return {"queries": [{**row, "query": hide_values(row["query"])} for row in rows]}


def blocking(db: Database) -> list[Row]:
    """Who waits for whom. `root` is true for a session that blocks others and waits for nobody."""
    rows = db.rows(
        """
        WITH waiting AS (
            SELECT pid, pg_blocking_pids(pid) AS blockers FROM pg_stat_activity
            WHERE wait_event_type = 'Lock')
        SELECT a.pid, coalesce(w.blockers, '{}') AS waits_for, w.pid IS NULL AS root, a.state,
               extract(epoch FROM now() - a.xact_start)::int AS transaction_seconds, a.query
        FROM pg_stat_activity a LEFT JOIN waiting w USING (pid)
        WHERE w.pid IS NOT NULL OR a.pid IN (SELECT unnest(blockers) FROM waiting)
        ORDER BY root DESC, a.xact_start
        """
    )
    return [{**row, "query": hide_values(row["query"])} for row in rows]


def _walk(node: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield node
    for child in node.get("Plans", ()):
        yield from _walk(child)


def explain(db: Database, sql: str) -> Row:
    """The plan and what is remarkable in it. The query itself never runs."""
    select = only_select(sql)
    plan = db.one(f"EXPLAIN (FORMAT JSON, VERBOSE) {select}")["QUERY PLAN"][0]["Plan"]
    steps, notes = [], []
    for node in _walk(plan):
        table = f"{node['Schema']}.{node['Relation Name']}" if "Relation Name" in node else None
        condition = node.get("Index Cond") or node.get("Hash Cond") or node.get("Merge Cond")
        step = {
            "step": node["Node Type"],
            "table": table,
            "index": node.get("Index Name"),
            "condition": condition,
            "filter": node.get("Filter"),
            "rows": node["Plan Rows"],
            "cost": node["Total Cost"],
        }
        steps.append({key: value for key, value in step.items() if value is not None})
        if node["Node Type"] in ("Seq Scan", "Parallel Seq Scan") and node.get("Filter"):
            size = db.one(
                "SELECT greatest(reltuples, 0)::bigint AS n FROM pg_class"
                " WHERE oid = to_regclass(format('%%I.%%I', %(schema)s::text, %(name)s::text))",
                {"schema": node["Schema"], "name": node["Relation Name"]},
            )["n"]
            if size >= 10_000 and node["Plan Rows"] < 0.05 * size:
                notes.append(
                    f"Reads all {size} rows of {table} to find about {node['Plan Rows']}."
                    f" An index that fits this filter would help: {node['Filter']}"
                )
        if node["Node Type"] == "Nested Loop" and "Join Filter" in node:
            outer, inner = (child["Plan Rows"] for child in node["Plans"][:2])
            if outer * inner >= 1_000_000:
                notes.append(
                    f"Compares about {outer} x {inner} rows one by one: {node['Join Filter']}"
                )
    return {
        "total_cost": plan["Total Cost"],
        "expected_rows": plan["Plan Rows"],
        "steps": steps,
        "notes": notes or ["Nothing remarkable. The numbers are estimates, the query did not run."],
    }


def describe_table(db: Database, name: str) -> Row:
    """Columns, indexes, size and activity. Never a value from the table."""
    found = db.one("SELECT to_regclass(%(name)s)::oid AS oid", {"name": name})["oid"]
    if found is None:
        raise NotAllowed(f"there is no table {name!r}: use schema.table")
    values = {"oid": found}
    columns = db.rows(
        """
        SELECT attname AS name, format_type(atttypid, atttypmod) AS type, attnotnull AS required
        FROM pg_attribute WHERE attrelid = %(oid)s AND attnum > 0 AND NOT attisdropped
        ORDER BY attnum
        """,
        values,
    )
    indexes = db.rows(
        """
        SELECT pg_get_indexdef(i.indexrelid) AS definition, i.indisvalid AS valid,
               pg_relation_size(i.indexrelid) AS bytes, coalesce(s.idx_scan, 0) AS scans
        FROM pg_index i LEFT JOIN pg_stat_user_indexes s USING (indexrelid)
        WHERE i.indrelid = %(oid)s ORDER BY 3 DESC
        """,
        values,
    )
    numbers = db.rows(
        """
        SELECT pg_total_relation_size(relid) AS bytes, n_live_tup AS live_rows,
               n_dead_tup AS dead_rows, seq_scan AS full_scans, idx_scan AS index_scans,
               n_tup_ins AS inserted, n_tup_upd AS updated, n_tup_del AS deleted,
               coalesce(last_autovacuum, last_vacuum)::text AS last_vacuum,
               coalesce(last_autoanalyze, last_analyze)::text AS last_analyze
        FROM pg_stat_user_tables WHERE relid = %(oid)s
        """,
        values,
    )
    return {"columns": columns, "indexes": indexes, "numbers": numbers[0] if numbers else {}}
