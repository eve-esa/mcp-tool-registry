"""Test the SerpAPI MCP server."""

import asyncio
import json
import os

from dotenv import load_dotenv
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

load_dotenv()

BASE_URL = "http://localhost:8000/mcp"
TIMEOUT = 30.0
API_KEY = os.getenv("SERPAPI_API_KEY", "")


async def main():
    if not API_KEY:
        print("Error: SERPAPI_API_KEY not set in .env")
        return

    async with Client(
        StreamableHttpTransport(BASE_URL, headers={"X-API-Key": API_KEY}),
        timeout=TIMEOUT,
    ) as client:
        tools = await client.list_tools()
        print("Tools:", [t.name for t in tools])

        result = await client.call_tool("search_google", {
            "query": "Python programming language",
            "num": 5
        })

        data = json.loads(result.content[0].text)

        if "error" in data:
            print(f"Error: {data['error']}")
            return

        print(f"Got {len(data['results'])} results:")
        for i, r in enumerate(data["results"], 1):
            print(f"{i}. {r['title']}")
            print(f"   {r['url']}")
            if r["snippet"]:
                print(f"   {r['snippet'][:100]}...")
            print()


if __name__ == "__main__":
    asyncio.run(main())
