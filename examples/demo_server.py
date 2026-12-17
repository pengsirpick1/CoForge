"""Local stdio demo. No network or project access needed."""
from mcp.server.fastmcp import FastMCP

server = FastMCP("demo", log_level="WARNING")


@server.tool()
def error_rate(failed: int, total: int) -> str:
    """Return the percentage of failed requests in a sample."""
    if not 0 <= failed <= total or total <= 0:
        raise ValueError("Expected 0 <= failed <= total and total > 0")
    return f"{failed / total:.2%}"


if __name__ == "__main__":
    server.run(transport="stdio")
