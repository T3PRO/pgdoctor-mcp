"""Every query goes through here: read-only, with short time limits, one transaction each."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import psycopg
from pglast import ast, parse_sql
from pglast.parser import ParseError, normalize, scan
from psycopg.rows import dict_row

Row = dict[str, Any]


class NotAllowed(ValueError):
    """This statement is not a plain SELECT."""


class Database:
    def __init__(self, dsn: str) -> None:
        self._dsn = dsn

    def rows(self, sql: str, values: Mapping[str, Any] | None = None) -> list[Row]:
        with psycopg.connect(
            self._dsn,
            application_name="pgdoctor",
            connect_timeout=5,
            options="-c default_transaction_read_only=on -c statement_timeout=5s"
            " -c lock_timeout=1s -c idle_in_transaction_session_timeout=10s",
            row_factory=dict_row,
        ) as conn:
            conn.read_only = True
            return conn.execute(sql.encode(), values).fetchall()

    def one(self, sql: str, values: Mapping[str, Any] | None = None) -> Row:
        return self.rows(sql, values)[0]


def hide_values(sql: str, limit: int = 600) -> str:
    """Replace every constant with $1, $2, ... and drop comments: both can hold customer data."""
    try:
        clean = normalize(sql)
        for token in reversed(scan(clean)):
            if token.name in ("SQL_COMMENT", "C_COMMENT"):
                clean = clean[: token.start] + clean[token.end + 1 :]
    except (ParseError, ValueError):
        # PostgreSQL cuts long statements, and a part cannot be parsed. Guessing could leak a value.
        word = re.match(r"\s*([A-Za-z]+)", sql)
        return f"{word[1].upper() if word else 'statement'} ... (hidden: cannot be parsed)"
    clean = " ".join(clean.split())
    return clean if len(clean) <= limit else f"{clean[:limit]} ..."


def only_select(sql: str) -> str:
    """Accept one plain SELECT. EXPLAIN does not run it, but a second statement would run."""
    try:
        statements = parse_sql(sql)
    except ParseError as error:
        raise NotAllowed(f"this SQL cannot be parsed: {error.args[0]}") from error
    if len(statements) != 1 or not isinstance(statements[0].stmt, ast.SelectStmt):
        raise NotAllowed("give exactly one SELECT statement")
    select = statements[0].stmt
    if select.intoClause or select.lockingClause:
        raise NotAllowed("SELECT INTO and FOR UPDATE are not allowed")
    return sql.strip().rstrip(";")
