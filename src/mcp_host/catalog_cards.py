"""Compact capability cards for progressive disclosure over the generated catalog.

``search_cards`` returns one short row per matching tool and ``tool_schema`` returns one tool's
schemas on demand, so an agent harness can discover across every registered server without
loading 2,000+ JSON schemas into its context. Both apply the catalog's own policy (scopes,
disabled packs, data readiness) and add two surface gates:

* OSINT tools registered behind ``NOESIS_OSINT_GATED_TOOLS`` need ``knowledge:osint:gated``.
* While ``NOESIS_PERSON_RESEARCH`` is on, the person-level surfaces it unlocks need
  ``knowledge:person-research``; with it off, their minimisation rules keep them safe.
"""

from __future__ import annotations

import ast
import json
import re
from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from typing import Any

from src.mcp_host.config import REPO_ROOT

OSINT_SERVER = "noesis-osint"
OSINT_GATED_SCOPE = "knowledge:osint:gated"
PERSON_RESEARCH_SCOPE = "knowledge:person-research"
# Modules whose natural-person rules NOESIS_PERSON_RESEARCH lifts (src/config/env.py).
PERSON_RESEARCH_MARKERS = ("movement", "onchain", "campaign_finance", "bafin", "enforcement",
                           "court", "extractives", "offshore")
NETWORK_PREFIXES = ("acquire_", "fetch_", "harvest_", "sync_", "poll_", "refresh_", "request_", "run_",
                    "check_save_page_now", "check_web_archive")
COLUMNS = ["tool", "scope", "offline", "summary"]
MAX_RESULTS = 20


@lru_cache(maxsize=1)
def osint_gated_tools(server_file: Path = REPO_ROOT / "tools/osint_mcp/server.py") -> frozenset[str]:
    """Names of tools defined under ``if _gated_enabled():`` in the OSINT server, read from its AST."""
    names: set[str] = set()

    def gated(test: ast.expr) -> bool:
        return isinstance(test, ast.Call) and getattr(test.func, "id", None) == "_gated_enabled"

    def collect(nodes: Iterable[ast.stmt], inside: bool) -> None:
        for node in nodes:
            if isinstance(node, ast.If):
                collect(node.body, inside or gated(node.test))
                collect(node.orelse, inside)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if inside:
                    names.add(node.name)
                collect(node.body, inside)
    collect(ast.parse(server_file.read_text()).body, False)
    return frozenset(names)


def surface_scopes(tool: Mapping[str, Any], *, person_research: bool) -> list[str]:
    """Scopes a tool needs beyond the catalog's own ``required_scopes``."""
    extra = []
    if tool["server"] == OSINT_SERVER and tool["name"] in osint_gated_tools():
        extra.append(OSINT_GATED_SCOPE)
    if person_research and any(marker in tool["name"] for marker in PERSON_RESEARCH_MARKERS):
        extra.append(PERSON_RESEARCH_SCOPE)
    return extra


def visible_tools(catalog: Mapping[str, Any], scopes: Iterable[str], *,
                  person_research: bool) -> list[dict[str, Any]]:
    granted = set(scopes)
    tools = []
    for tool in catalog["tools"]:
        if tool.get("state") != "available":
            continue
        needed = set(tool.get("required_scopes") or []) | set(surface_scopes(tool, person_research=person_research))
        if needed <= granted:
            tools.append(tool)
    return tools


def _short(server: str) -> str:
    return server.removeprefix("noesis-") if server != "noesis" else server


def _offline(tool: Mapping[str, Any]) -> int:
    return 0 if tool["name"].startswith(NETWORK_PREFIXES) else 1


def _rank(tools: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    terms = [t for t in re.split(r"[^a-z0-9]+", query.lower()) if len(t) > 1]

    def score(tool: Mapping[str, Any]) -> int:
        name, server = tool["name"].lower(), tool["server"].lower()
        text = (tool.get("description") or "").lower()
        return sum(5 * (term in name) + 2 * (term in server) + (term in text) for term in terms)
    scored = [(score(tool), tool["id"], tool) for tool in tools]
    return [tool for value, _, tool in sorted(scored, key=lambda item: (-item[0], item[1])) if value > 0]


def _summary(tool: Mapping[str, Any]) -> str:
    text = " ".join((tool.get("description") or "").split())
    first = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0]
    return first[:80]


def _encode(rows: list[tuple[str, list[Any]]], more: int) -> bytes:
    # Rows are grouped under their server: the server name is not repeated per row.
    servers: dict[str, list[list[Any]]] = {}
    for server, row in rows:
        servers.setdefault(server, []).append(row)
    body: dict[str, Any] = {"cols": COLUMNS, "servers": servers}
    if more:
        body["more"] = more
    return json.dumps(body, separators=(",", ":"), ensure_ascii=False).encode()


def search_cards(catalog: Mapping[str, Any], query: str, scopes: Iterable[str], *, max_results: int = 8,
                 max_bytes: int = 600, person_research: bool = False) -> dict[str, Any]:
    """Up to ``max_results`` matches as compact rows grouped by server, the whole response within ``max_bytes``.

    Summaries (at most 80 characters) are shortened evenly until the response fits; rows are
    dropped (and counted in ``more``) only if even empty summaries do not fit.
    """
    if not isinstance(query, str) or not query.strip():
        raise ValueError("query required")
    if type(max_results) is not int or not 1 <= max_results <= MAX_RESULTS:
        raise ValueError(f"max_results must be 1..{MAX_RESULTS}")
    if type(max_bytes) is not int or not 200 <= max_bytes <= 4096:
        raise ValueError("max_bytes must be 200..4096")
    ranked = _rank(visible_tools(catalog, scopes, person_research=person_research), query)
    chosen, more = ranked[:max_results], max(len(ranked) - max_results, 0)
    full = [_summary(tool) for tool in chosen]
    while chosen:
        for width in range(max((len(s) for s in full), default=0), -1, -1):
            rows = [(_short(tool["server"]), [tool["name"], ",".join(tool.get("required_scopes") or []) or "public",
                                              _offline(tool), summary[:width]]) for tool, summary in zip(chosen, full)]
            if len(_encode(rows, more)) <= max_bytes:
                return json.loads(_encode(rows, more))
        chosen, full, more = chosen[:-1], full[:-1], more + 1
    return json.loads(_encode([], more))


def tool_schema(catalog: Mapping[str, Any], server: str, tool_name: str, scopes: Iterable[str], *,
                person_research: bool = False) -> dict[str, Any]:
    """One tool's schemas, or ``not_found`` — the same answer for missing and not permitted."""
    canonical = server if server == "noesis" or server.startswith("noesis-") else f"noesis-{server}"
    for tool in visible_tools(catalog, scopes, person_research=person_research):
        if tool["server"] == canonical and tool["name"] == tool_name:
            return {"id": tool["id"], "description": tool.get("description") or "",
                    "required_scopes": tool.get("required_scopes") or [],
                    "input_schema": tool["input_schema"], "output_schema": tool.get("output_schema"),
                    "mutability": tool.get("mutability"), "offline": bool(_offline(tool))}
    return {"error": "not_found"}
