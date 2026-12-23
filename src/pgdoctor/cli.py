"""Command line: serve (for an AI assistant) and report (for you)."""

from __future__ import annotations

import argparse
import os
import sys
from collections.abc import Sequence

import psycopg

from .checks import Finding, check_all
from .database import Database


def as_markdown(findings: Sequence[Finding]) -> str:
    if not findings:
        return "No problems found."
    lines = [f"# {len(findings)} findings", ""]
    for finding in findings:
        evidence = ", ".join(f"{key}: {value}" for key, value in finding.evidence.items())
        lines.append(f"## {finding.severity}: {finding.check} ({finding.where})")
        lines += ["", finding.problem]
        lines += [f"Evidence: {evidence}"] if evidence else []
        lines += ["", f"    {finding.suggestion}", ""]
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="pgdoctor", description=__doc__)
    parser.add_argument("--dsn", default=os.environ.get("PGDOCTOR_DSN", ""))
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("serve", help="start the MCP server on standard input and output")
    commands.add_parser("report", help="print all findings, exit code 1 if one is serious")
    args = parser.parse_args(argv)
    if not args.dsn:
        print("pgdoctor: set PGDOCTOR_DSN or give --dsn", file=sys.stderr)
        return 2
    db = Database(args.dsn)
    if args.command == "serve":
        from .server import create_server

        create_server(db).run("stdio")
        return 0
    try:
        findings = check_all(db)
    except psycopg.Error as error:
        print(f"pgdoctor: {str(error).splitlines()[0]}", file=sys.stderr)
        return 2
    print(as_markdown(findings))
    return int(any(finding.severity == "high" for finding in findings))


if __name__ == "__main__":
    raise SystemExit(main())
