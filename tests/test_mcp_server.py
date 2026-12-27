"""End-to-end: spawn the real MCP server over stdio and call the `health` tool."""

import json
import sys

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from getajob.config import DATA_DIR_ENV


def test_health_tool_over_stdio(tmp_path):
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "getajob", "mcp"],
        env={DATA_DIR_ENV: str(tmp_path / "data"), "PYTHONUTF8": "1"},
        cwd=str(tmp_path),
    )

    async def run():
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {
                "health",
                "ingest_resume",
                "ingest_github",
                "ingest_portfolio",
                "get_profile",
                "save_profile",
                "get_searches",
                "save_search",
                "delete_search",
                "discover_jobs",
                "list_jobs",
                "get_job",
                "get_shortlist",
                "get_review_queue",
                "get_quick_reads",
                "save_quick_reads",
                "save_reviews",
                "update_application",
                "list_applications",
            } <= {t.name for t in tools.tools}
            result = await session.call_tool("health", {})
            assert not result.is_error if hasattr(result, "is_error") else not result.isError
            structured = getattr(result, "structured_content", None) or getattr(
                result, "structuredContent", None
            )
            return structured or json.loads(result.content[0].text)

    report = anyio.run(run)
    assert report["status"] == "ok"  # the server migrates the DB on startup
    assert report["data_dir"] == str((tmp_path / "data").resolve())
