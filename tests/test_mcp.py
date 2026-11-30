"""Behaviour of the MCP server, with the in-memory store: no database, no network.

Each test talks to the server the way an agent would: through an MCP client
connected in-process (the SDK's Client accepts the server object directly),
so tool schemas, validation and error results are the real ones.

All anime below are made-up test data.
"""

import asyncio
from decimal import Decimal
from typing import Any

import pytest
from mcp import Client
from mcp.server.mcpserver import MCPServer
from mcp_types import CallToolResult, TextContent

from animeverse.application.catalog import BrowseCatalog
from animeverse.application.watchlist import ManageWatchlist
from animeverse.domain.models import Anime, Franchise
from animeverse.entrypoints.mcp.server import DB_DOWN, create_server
from tests.fakes import InMemoryCatalogStore

TOOLS = {
    "list_franchises",
    "search_anime",
    "get_anime",
    "get_watchlist",
    "save_watchlist_entry",
    "remove_watchlist_entry",
}


@pytest.fixture
def store() -> InMemoryCatalogStore:
    store = InMemoryCatalogStore()
    with store.session() as session:
        naruto = session.save_franchise(Franchise("Naruto", "Naruto"))
        titan = session.save_franchise(Franchise("Attack on Titan", "Attack on Titan"))
        session.save_member(
            naruto,
            Anime(
                anilist_id=900001,
                title="Test Ninja",
                title_english="Test Ninja EN",
                type="TV",
                status="FINISHED",
                episodes=24,
                score=Decimal("8.20"),
                popularity=300,
                start_year=2002,
                synopsis="A made-up ninja story.",
            ),
        )
        session.save_member(naruto, Anime(anilist_id=900002, title="Ninja Movie", type="MOVIE", popularity=200))
        session.save_member(titan, Anime(anilist_id=900003, title="Wall Story", type="TV", episodes=12, popularity=100))
    return store


@pytest.fixture
def server(store) -> MCPServer:
    return create_server(BrowseCatalog(store), ManageWatchlist(store, store))


def call(server: MCPServer, tool: str, **arguments: Any) -> CallToolResult:
    async def run() -> CallToolResult:
        async with Client(server) as client:
            return await client.call_tool(tool, arguments)

    return asyncio.run(run())


def data(result: CallToolResult) -> Any:
    """The structured result of a successful call (a list is wrapped as {"result": [...]})."""
    assert not result.is_error, error_text(result)
    assert result.structured_content is not None
    return result.structured_content


def error_text(result: CallToolResult) -> str:
    return " ".join(c.text for c in result.content if isinstance(c, TextContent))


def failed(result: CallToolResult) -> str:
    assert result.is_error
    return error_text(result)


def anime_id(store: InMemoryCatalogStore, anilist_id: int) -> int:
    return store.anime_id_of(anilist_id)


# --- The tools themselves ---------------------------------------------------------------------


def test_the_server_offers_six_described_tools(server):
    async def list_tools():
        async with Client(server) as client:
            return (await client.list_tools()).tools, client.instructions

    tools, instructions = asyncio.run(list_tools())

    assert {t.name for t in tools} == TOOLS
    assert all(t.description and t.output_schema for t in tools)
    assert instructions and "watchlist" in instructions


def test_only_the_watchlist_writers_are_marked_as_changing_data(server):
    async def list_tools():
        async with Client(server) as client:
            return (await client.list_tools()).tools

    annotations = {t.name: t.annotations for t in asyncio.run(list_tools())}

    writers = {"save_watchlist_entry", "remove_watchlist_entry"}
    assert all(annotations[name].read_only_hint for name in TOOLS - writers)
    assert all(not annotations[name].read_only_hint and annotations[name].destructive_hint for name in writers)


# --- Reading the catalogue --------------------------------------------------------------------


def test_list_franchises(server):
    assert data(call(server, "list_franchises"))["result"] == [
        {"name": "Attack on Titan", "anime_count": 1},
        {"name": "Naruto", "anime_count": 2},
    ]


def test_search_returns_summaries_most_popular_first(server, store):
    found = data(call(server, "search_anime"))

    assert found["total"] == 3
    assert found["total_pages"] == 1
    assert [a["title"] for a in found["results"]] == ["Test Ninja", "Ninja Movie", "Wall Story"]
    assert found["results"][0] == {
        "id": anime_id(store, 900001),
        "title": "Test Ninja",
        "title_english": "Test Ninja EN",
        "format": "TV",
        "status": "FINISHED",
        "episodes": 24,
        "start_year": 2002,
        "score": 8.2,
        "popularity": 300,
        "franchises": ["Naruto"],
        "watchlist_status": None,
    }


def test_search_by_text_format_and_sort(server):
    found = data(call(server, "search_anime", text="ninja", format="TV"))
    assert [a["title"] for a in found["results"]] == ["Test Ninja"]

    by_title = data(call(server, "search_anime", sort="title"))
    assert [a["title"] for a in by_title["results"]] == ["Ninja Movie", "Test Ninja", "Wall Story"]


@pytest.mark.parametrize("name", ["Attack on Titan", "attack on titan", "titan"])
def test_search_by_franchise_name_ignores_case_and_accepts_a_unique_part(server, name):
    found = data(call(server, "search_anime", franchise=name))

    assert [a["title"] for a in found["results"]] == ["Wall Story"]


def test_an_unknown_franchise_lists_the_valid_ones(server):
    message = failed(call(server, "search_anime", franchise="Bleach"))

    assert "Attack on Titan, Naruto" in message


def test_an_impossible_year_range_says_what_is_wrong(server):
    message = failed(call(server, "search_anime", year_from=2010, year_to=2000))

    assert "year_to" in message


def test_page_size_is_limited_by_the_schema(server):
    assert failed(call(server, "search_anime", page_size=500))


def test_pages(server):
    second = data(call(server, "search_anime", page=2, page_size=2))

    assert second["page"] == 2
    assert second["total_pages"] == 2
    assert [a["title"] for a in second["results"]] == ["Wall Story"]


def test_get_anime_has_the_details(server, store):
    details = data(call(server, "get_anime", anime_id=anime_id(store, 900001)))

    assert details["synopsis"] == "A made-up ninja story."
    assert details["franchises"] == ["Naruto"]
    assert details["watchlist_entry"] is None


def test_get_anime_that_does_not_exist(server):
    assert "There is no anime with id 999" in failed(call(server, "get_anime", anime_id=999))


# --- The watchlist ----------------------------------------------------------------------------


def test_save_creates_then_replaces_an_entry(server, store):
    ninja = anime_id(store, 900001)

    created = data(call(server, "save_watchlist_entry", anime_id=ninja, status="watching", episodes_watched=5))
    replaced = data(
        call(server, "save_watchlist_entry", anime_id=ninja, status="watching", episodes_watched=6, rating=9)
    )

    assert created["created"] is True
    assert created["title"] == "Test Ninja"
    assert replaced["created"] is False
    assert replaced["entry"]["episodes_watched"] == 6
    assert replaced["entry"]["rating"] == 9
    assert data(call(server, "get_anime", anime_id=ninja))["watchlist_entry"]["episodes_watched"] == 6


def test_save_breaking_a_rule_explains_it_and_saves_nothing(server, store):
    wall = anime_id(store, 900003)

    message = failed(call(server, "save_watchlist_entry", anime_id=wall, status="completed", episodes_watched=3))

    assert "episodes_watched" in message
    assert data(call(server, "get_watchlist"))["total"] == 0


def test_save_for_an_anime_that_does_not_exist(server):
    assert "There is no anime with id 999" in failed(
        call(server, "save_watchlist_entry", anime_id=999, status="planning")
    )


def test_get_watchlist_and_filter_it_by_status(server, store):
    call(server, "save_watchlist_entry", anime_id=anime_id(store, 900001), status="watching", episodes_watched=1)
    call(server, "save_watchlist_entry", anime_id=anime_id(store, 900003), status="completed", episodes_watched=12)

    everything = data(call(server, "get_watchlist"))
    completed = data(call(server, "get_watchlist", status="completed"))

    assert everything["total"] == 2
    assert [i["title"] for i in completed["items"]] == ["Wall Story"]
    assert completed["items"][0]["entry"]["status"] == "completed"
    on_list = data(call(server, "search_anime", on_watchlist=True))
    assert {a["watchlist_status"] for a in on_list["results"]} == {"watching", "completed"}


def test_remove_an_entry_then_removing_it_again_fails(server, store):
    ninja = anime_id(store, 900001)
    call(server, "save_watchlist_entry", anime_id=ninja, status="planning")

    assert data(call(server, "remove_watchlist_entry", anime_id=ninja)) == {"removed": True, "anime_id": ninja}
    assert "not on your watchlist" in failed(call(server, "remove_watchlist_entry", anime_id=ninja))


# --- Failures -----------------------------------------------------------------------------------


def test_a_database_that_is_down_is_explained_to_the_agent(server, store):
    store.unavailable = True

    assert DB_DOWN in failed(call(server, "search_anime"))
