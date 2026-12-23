# pgdoctor-mcp

An MCP server that lets an AI assistant find out why your PostgreSQL is slow, without the power to
change anything or to read your data.

```
You:        The shop is slow since this morning. Can you look?
Assistant:  (check_health, slow_queries, explain_query)
            71% of the database time goes to one query. It reads all 20,000 rows of `child` to find
            about 200, because `parent_id` has no index. This would help, and it does not block
            writes:
                CREATE INDEX CONCURRENTLY ON child (parent_id);
```

This conversation is an illustration. The tools and their results are real, and `pgdoctor report`
shows the same findings without any AI.

## Start

Create a role that can see statistics but no more:

```sql
CREATE EXTENSION IF NOT EXISTS pg_stat_statements;
CREATE ROLE pgdoctor LOGIN PASSWORD '...' IN ROLE pg_monitor;
GRANT SELECT ON ALL SEQUENCES IN SCHEMA public TO pgdoctor;
-- Only for explain_query. PostgreSQL asks for this right even if the query does not run.
GRANT SELECT ON ALL TABLES IN SCHEMA public TO pgdoctor;
```

See the findings yourself:

```bash
uv sync
PGDOCTOR_DSN=postgresql://pgdoctor:...@localhost/shop uv run pgdoctor report
```

Add it to an MCP client. For Claude Code:

```bash
claude mcp add pgdoctor --env PGDOCTOR_DSN=postgresql://... -- uv --directory /path/to/pgdoctor-mcp run pgdoctor serve
```

## Tools

| Tool | Answers |
|---|---|
| `check_health` | What is wrong? Problems with evidence, worst first |
| `slow_queries` | Where does the time go? |
| `explain_query` | Why is this query slow? |
| `find_blocking` | Who waits for whom right now? |
| `describe_table` | Columns, indexes, size and activity |

`check_health` looks for idle transactions, long queries, connection limits, dead rows, old
statistics, tables that are often read in full, invalid, duplicate and unused indexes, foreign keys
without an index, integer keys that run out, and transaction number wraparound.

## Safety

There is no "run this SQL" tool. That is the main design decision: an assistant can be misled by a
text that it reads, so it should not hold that power.

| Risk | What prevents it |
|---|---|
| The assistant changes something | No tool can. Sessions are read-only, and `explain_query` accepts one plain `SELECT` and never uses `ANALYZE`, so the query does not run. |
| Customer data reaches the model | Queries often contain names and emails. All constants become `$1`, comments are removed, and a query that cannot be parsed is hidden. No tool returns a row of a table. |
| A check slows the database down | 5 seconds per query, 1 second for a lock |
| Too many rights | It reports when it runs as a superuser, and also when a missing right makes it blind |

Table and column names do reach the model.

## Good advice, not noise

A checker that is often wrong gets ignored. One test database has every problem, and each one must
be found. A second one has cases that only look like problems, and the result must be empty. For
example, these indexes look like duplicates but are not:

```sql
CREATE INDEX ON child (name);
CREATE INDEX ON child (name text_pattern_ops, made);   -- for LIKE 'abc%'
CREATE INDEX ON child (name) WHERE made IS NULL;
```

An unused index is only suggested for removal after 30 days of statistics.

## Limits

- Plans are estimates. A query can be slow for reasons that only `EXPLAIN ANALYZE` shows.
- Statistics on one server do not show the use of an index on a replica.
- Expression indexes are compared as a whole, not column by column.
- The thresholds, such as 20% dead rows, are common rules of thumb. They are easy to find in
  `checks.py`.

## Development

```bash
docker run --rm -d -p 55433:5432 -e POSTGRES_PASSWORD=dev postgres:17-alpine \
  -c shared_preload_libraries=pg_stat_statements
PGDOCTOR_TEST_DSN=postgresql://postgres:dev@localhost:55433/postgres uv run pytest
```

42 tests against a real PostgreSQL, 97% line coverage, `mypy --strict`. One test starts the server
as a separate process and talks to it like a real client. MIT license.
