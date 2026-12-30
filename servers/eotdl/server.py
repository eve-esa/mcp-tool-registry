from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport

mcp = FastMCP("EOTDL Server")

transport = StreamableHttpTransport(
    url="https://mcp.eotdl.com/",
)
client = Client(transport)

@mcp.tool()
async def eotdl_search(query: str) -> str:
    """
    Search for datasets, models, and pipelines in the EOTDL (https://www.eotdl.com/).

    Returns a formatted string of relevant documents.

    Args:
        query: Query string for the retrieval
    """
    async with client:
        result = await client.call_tool("eotdl_search", {
                "query": query,
            })
        if hasattr(result, 'content') and result.content:
            return result.content[0].text if hasattr(result.content[0], 'text') else str(result.content[0])
        return str(result)


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="EOTDL MCP Server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="streamable-http",
        help="Transport type (default: streamable-http)",
    )
    args = parser.parse_args()

    if args.transport == "stdio":
        mcp.run(transport="stdio")
    else:
        # AgentCore calls the container on 0.0.0.0, port=8000, path /mcp.
        # stateless_http covers clients on MCP 2025-11-25 and earlier; later
        # versions are always stateless.
        mcp.run(
            transport="streamable-http",
            host="0.0.0.0",
            port=8000,
            path="/mcp",
            stateless_http=True,
        )
