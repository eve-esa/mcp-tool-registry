"""Test the EO Dashboard MCP server."""

import asyncio
import os

from dotenv import load_dotenv
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

load_dotenv()

BASE_URL = os.getenv("EODASHBOARD_BASE_URL", "http://localhost:8000/mcp")
TIMEOUT = 60.0


def _print_block(title: str, content: str, max_chars: int = 1000) -> None:
    print(f"\n=== {title} ===")
    if len(content) <= max_chars:
        print(content)
    else:
        print(content[:max_chars] + "\n... (truncated)")


async def main():
    print(f"Connecting to {BASE_URL}")

    async with Client(StreamableHttpTransport(BASE_URL), timeout=TIMEOUT) as client:
        tools = await client.list_tools()
        tool_names = [t.name for t in tools]
        print("Tools:", tool_names)

        expected_tools = {
            "list_narratives",
            "search_narratives",
            "get_narrative_content",
            "list_themes",
            "get_narrative_indicators",
            "search_collections",
            "get_collection_items",
            "find_narratives_for_indicator",
        }
        missing = sorted(expected_tools.difference(tool_names))
        if missing:
            print(f"Missing expected tools: {missing}")
            return

        res_themes = await client.call_tool("list_themes", {})
        _print_block("list_themes", res_themes.content[0].text)

        res_narr = await client.call_tool("search_narratives", {"keyword": "oceans"})
        _print_block("search_narratives(keyword='oceans')", res_narr.content[0].text)

        res_coll = await client.call_tool(
            "search_collections", {"keyword": "co2", "theme": "atmosphere"}
        )
        _print_block(
            "search_collections(keyword='co2', theme='atmosphere')",
            res_coll.content[0].text,
        )

        print("\nEO Dashboard MCP test completed.")


if __name__ == "__main__":
    asyncio.run(main())
