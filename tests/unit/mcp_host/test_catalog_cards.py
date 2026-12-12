"""Compact capability cards: policy filtering, surface gates, byte bounds and server scope narrowing."""

from __future__ import annotations

import asyncio
import json

import pytest

from src.mcp_host.catalog import build_catalog
from src.mcp_host.catalog_cards import (
    OSINT_GATED_SCOPE,
    PERSON_RESEARCH_SCOPE,
    osint_gated_tools,
    search_cards,
    tool_schema,
)


def tool(server, name, description, scopes=("knowledge:read",), state="available"):
    return {"id": f"{server}.{name}", "server": server, "name": name, "description": description,
            "required_scopes": list(scopes), "state": state, "mutability": "read",
            "input_schema": {"type": "object", "properties": {}}, "output_schema": {"type": "object"}}


GATED = min(osint_gated_tools())
CATALOG = {"tools": [
    tool("noesis-knowledge-engine", "search_datasets", "Search registered datasets by keyword. More text."),
    tool("noesis-knowledge-engine", "datasets_for_paper", "Datasets a paper cites."),
    tool("noesis-knowledge-engine", "dataset_lineage_admin", "Rewrite dataset lineage.", scopes=("operator",)),
    tool("noesis-knowledge-engine", "dataset_disabled_pack", "Datasets from a disabled pack.", state="disabled"),
    tool("noesis-osint", GATED, "Review-gated dataset of events."),
    tool("noesis-knowledge-engine", "bafin_notice_dataset", "BaFin notice dataset with person matches."),
]}


def rows(result):
    return [[server, *row] for server, group in result["servers"].items() for row in group]


def names(result):
    return [row[1] for row in rows(result)]


def test_the_gated_osint_tools_are_read_from_the_server_source():
    assert {"geolocate_claims", "movement_window"} <= osint_gated_tools()


def test_search_returns_only_usable_tools_the_caller_may_see():
    found = names(search_cards(CATALOG, "dataset", {"public", "knowledge:read"}))
    assert "search_datasets" in found and "datasets_for_paper" in found
    assert "dataset_lineage_admin" not in found      # unauthorized
    assert "dataset_disabled_pack" not in found      # disabled pack
    assert GATED not in found                         # review-gated surface
    assert "bafin_notice_dataset" in found            # person research off: minimised, visible


def test_surface_gates_open_only_with_their_scopes():
    reader = {"public", "knowledge:read"}
    assert GATED in names(search_cards(CATALOG, "dataset", reader | {OSINT_GATED_SCOPE}))
    person_mode = names(search_cards(CATALOG, "dataset", reader, person_research=True))
    assert "bafin_notice_dataset" not in person_mode
    assert "bafin_notice_dataset" in names(search_cards(CATALOG, "dataset", reader | {PERSON_RESEARCH_SCOPE},
                                                        person_research=True))


def test_rows_are_compact_and_ranked_by_name_match():
    result = search_cards(CATALOG, "search datasets", {"public", "knowledge:read"})
    assert result["cols"] == ["tool", "scope", "offline", "summary"]
    assert rows(result)[0] == ["knowledge-engine", "search_datasets", "knowledge:read", 1,
                               "Search registered datasets by keyword."]


def test_schema_on_demand_answers_not_found_alike_for_missing_and_forbidden():
    reader = {"public", "knowledge:read"}
    found = tool_schema(CATALOG, "knowledge-engine", "search_datasets", reader)
    assert found["input_schema"] == {"type": "object", "properties": {}}
    assert tool_schema(CATALOG, "knowledge-engine", "dataset_lineage_admin", reader) == {"error": "not_found"}
    assert tool_schema(CATALOG, "noesis-knowledge-engine", "nope", reader) == {"error": "not_found"}


def test_eight_matches_stay_under_600_bytes_on_the_real_catalog():
    catalog = asyncio.run(build_catalog(enabled_pack_names={"news"}, configured_backends=set(),
                                        include_unusable=False))
    for query in ("dataset", "court decisions", "claims evidence", "sanctions"):
        result = search_cards(catalog, query, {"public", "knowledge:read"})
        size = len(json.dumps(result, separators=(",", ":"), ensure_ascii=False).encode())
        assert size <= 600, (query, size)
        assert len(rows(result)) == 8 or "more" not in result, query
        print(query, size, [row[4] for row in rows(result)][:3])


@pytest.mark.parametrize("bad", [{"query": " "}, {"max_results": 0}, {"max_results": 21}, {"max_bytes": 10}])
def test_invalid_arguments_are_rejected(bad):
    arguments = {"query": "dataset", **bad}
    with pytest.raises(ValueError):
        search_cards(CATALOG, arguments.pop("query"), {"knowledge:read"}, **arguments)


def test_server_scopes_can_only_narrow(monkeypatch):
    from tools.catalog_mcp import server

    monkeypatch.setenv("NOESIS_MCP_SCOPES", "public,knowledge:read")
    assert server._effective_scopes(None) == {"public", "knowledge:read"}
    assert server._effective_scopes(["knowledge:read", "operator", OSINT_GATED_SCOPE]) == {"knowledge:read"}
