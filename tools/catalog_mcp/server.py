"""Noesis least-privilege MCP capability catalog."""

from __future__ import annotations

import sys
import time
from pathlib import Path

from fastmcp import FastMCP

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

mcp = FastMCP("noesis-catalog")


_CACHE: dict[frozenset[str], tuple[float, dict]] = {}
_CACHE_SECONDS = 60.0


def _caller_scopes() -> set[str]:
    """Caller scopes: the access token's, else NOESIS_MCP_SCOPES (default public + knowledge:read)."""
    try:
        from fastmcp.server.dependencies import get_access_token

        token = get_access_token()
    except Exception:  # noqa: BLE001 - stdio has no token
        token = None
    if token is not None and token.scopes:
        return set(token.scopes)
    from src.config.env import resolve_env

    raw = resolve_env("MCP_SCOPES", "public,knowledge:read") or ""
    return {value.strip() for value in raw.split(",") if value.strip()}


def _effective_scopes(requested: list[str] | None) -> frozenset[str]:
    granted = _caller_scopes()
    return frozenset(granted if requested is None else granted & set(requested))


async def _usable_catalog(scopes: frozenset[str]) -> dict:
    cached = _CACHE.get(scopes)
    if cached is not None and time.monotonic() - cached[0] < _CACHE_SECONDS:
        return cached[1]
    from src.mcp_host.catalog import build_catalog

    conn = _readonly_warehouse()
    try:
        catalog = await build_catalog(conn=conn, granted_scopes=scopes, include_unusable=False)
    finally:
        if conn is not None:
            conn.close()
    _CACHE[scopes] = (time.monotonic(), catalog)
    return catalog


def _readonly_warehouse():
    try:
        import duckdb

        from src.config.env import warehouse_path

        path = Path(warehouse_path() or "")
        return duckdb.connect(str(path), read_only=True) if path.is_file() else None
    except Exception:  # noqa: BLE001 - discovery remains available without data
        return None


@mcp.tool()
async def catalog_search(query: str, scopes: list[str] | None = None, max_results: int = 8) -> dict:
    """Find usable Noesis tools by keyword: compact [tool, scope, offline, summary] rows
    grouped by server, at most 600 bytes for 8 matches.

    Args:
        query: keywords, e.g. "dataset lineage" or "court decisions".
        scopes: narrow to these scopes (never widens what the caller holds).
        max_results: 1-20 rows (default 8).
    """
    from src.config.env import person_research_enabled
    from src.mcp_host.catalog_cards import search_cards

    effective = _effective_scopes(scopes)
    try:
        return search_cards(await _usable_catalog(effective), query, effective, max_results=max_results,
                            person_research=person_research_enabled())
    except ValueError as exc:
        return {"error": str(exc)}


@mcp.tool()
async def catalog_schema(server: str, tool_name: str, scopes: list[str] | None = None) -> dict:
    """Full input/output schema of one tool found with catalog_search.

    Args:
        server: server name as catalog_search shows it (e.g. "knowledge-engine").
        tool_name: tool name.
        scopes: narrow to these scopes (never widens what the caller holds).
    """
    from src.config.env import person_research_enabled
    from src.mcp_host.catalog_cards import tool_schema

    effective = _effective_scopes(scopes)
    return tool_schema(await _usable_catalog(effective), server, tool_name, effective,
                       person_research=person_research_enabled())


@mcp.tool()
async def capability_catalog() -> dict:
    """Discover usable public/read Noesis capabilities.

    The result is generated from registered MCP servers and their live tool
    schemas. Operator mutations, disabled packs, empty data capabilities, and
    private domain or namespace identifiers are omitted.
    """
    from src.mcp_host.catalog import build_catalog

    conn = None
    try:
        import duckdb

        from src.config.env import warehouse_path

        path = Path(warehouse_path() or "")
        if path.is_file():
            conn = duckdb.connect(str(path), read_only=True)
    except Exception:  # noqa: BLE001 - discovery remains available without data
        conn = None
    try:
        return await build_catalog(conn=conn, include_unusable=False)
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    from src.mcp_host.transport import run_server

    run_server(mcp)
