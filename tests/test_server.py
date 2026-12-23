import json
import sys
from typing import Any

import pytest
from mcp import Client, StdioServerParameters
from psycopg.conninfo import make_conninfo

from pgdoctor.database import Database
from pgdoctor.server import create_server


def data(result: Any) -> Any:
    assert not result.is_error, result.content
    found = result.structured_content
    return found["result"] if set(found) == {"result"} else found


async def test_tools_are_marked_read_only(sick: Database) -> None:
    async with Client(create_server(sick)) as client:
        tools = (await client.list_tools()).tools
        assert {tool.name for tool in tools} == {
            "check_health", "slow_queries", "explain_query", "find_blocking", "describe_table",
        }  # fmt: skip
        assert all(tool.annotations and tool.annotations.read_only_hint for tool in tools)
        assert all(tool.description for tool in tools)


async def test_a_diagnosis(sick: Database) -> None:
    async with Client(create_server(sick)) as client:
        findings = data(await client.call_tool("check_health", {}))
        assert findings[0]["check"] == "numbers running out"
        sql = "SELECT * FROM child WHERE parent_id = 7"
        plan = data(await client.call_tool("explain_query", {"sql": sql}))
        assert "An index that fits this filter would help" in plan["notes"][0]
        table = data(await client.call_tool("describe_table", {"name": "child"}))
        assert table["columns"][0]["name"] == "id"
        assert data(await client.call_tool("find_blocking", {})) == []
        slow = data(await client.call_tool("slow_queries", {"order_by": "calls", "limit": 3}))
        assert len(slow["queries"]) == 3


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("explain_query", {"sql": "DROP TABLE child"}),
        ("explain_query", {"sql": "SELECT nope FROM child WHERE name = 'ada@x.io'"}),
        ("describe_table", {"name": "nope"}),
        ("slow_queries", {"limit": 1000}),
        ("slow_queries", {"order_by": "x; DROP TABLE child"}),
    ],
)
async def test_errors_are_answers(sick: Database, tool: str, arguments: dict[str, Any]) -> None:
    async with Client(create_server(sick)) as client:
        result = await client.call_tool(tool, arguments)
        assert result.is_error
        assert "ada@x.io" not in str(result.content)
        assert not (await client.call_tool("find_blocking", {})).is_error


async def test_real_process(sick_admin: str) -> None:
    server = StdioServerParameters(
        command=sys.executable,
        args=["-m", "pgdoctor.cli", "serve"],
        env={"PGDOCTOR_DSN": make_conninfo(sick_admin, user="doctor")},
    )
    async with Client(server) as client:
        result = await client.call_tool("check_health", {})
        assert "numbers running out" in json.dumps(result.structured_content)
