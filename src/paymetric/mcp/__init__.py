"""MCP server package (stdio JSON-RPC tools for metric/lineage access)."""

from .server import PaymetricMCP, build_server

__all__ = ["PaymetricMCP", "build_server"]
