"""The MCP server: AnimeVerse's catalogue and watchlist as tools for AI agents (ADR 0014).

MCP (Model Context Protocol) is to an agent what the REST API is to the web UI: another
entrypoint over the same use cases (BrowseCatalog, ManageWatchlist). It adds no rules of
its own; it only shapes the tools so that a language model can use them well:

- few tools, each with one clear job and a description that says when to use it;
- franchises by name (as a person says them), not by internal id;
- small answers: a search returns summaries, get_anime the details of one anime;
- errors the model can act on (what was wrong, and the valid values), never a traceback;
- annotations that tell the client which tools only read and which change user data.

It runs over stdio (`animeverse mcp`): the client starts it as a subprocess, so nothing
listens on the network.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from typing import Annotated, Literal

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from pydantic import Field

from animeverse.application.catalog import MAX_PAGE_SIZE, BrowseCatalog
from animeverse.application.errors import InvalidInput, NotFound
from animeverse.application.ports import AnimeFilters, PageRequest, Sort, SortField, StoreUnavailable
from animeverse.application.watchlist import ManageWatchlist
from animeverse.domain.watchlist import MAX_NOTES_LENGTH, MAX_RATING, MIN_RATING, WatchlistEntry, WatchStatus
from animeverse.entrypoints.mcp import views

INSTRUCTIONS = """\
AnimeVerse is the user's local anime catalogue: anime from a few franchises (Naruto, One Piece,
Dragon Ball...), imported from AniList, plus the user's personal watchlist.

- Use list_franchises to see which franchises exist, and search_anime to find anime (by words in
  the title, franchise, format, year, score, or watchlist status). Results are summaries; call
  get_anime for the synopsis and full details of one anime.
- `id` in every result is AnimeVerse's anime id: use it with get_anime and the watchlist tools.
- get_watchlist shows what the user is planning, watching, finished, paused or dropped.
- save_watchlist_entry and remove_watchlist_entry change the user's own data: only use them when
  the user asks for it.
- Scores are 0-10 (AniList's weighted score). Popularity is how many AniList users have the anime
  on their list.
"""

DB_DOWN = "The AnimeVerse database is not reachable. Ask the user to start it with `docker compose up -d`."
WATCHLIST_PAGE_SIZE = MAX_PAGE_SIZE
MAX_WATCHLIST_ITEMS = 1000  # a safety stop; one person's watchlist is far smaller

SortOption = Literal["-popularity", "popularity", "-score", "score", "-start_year", "start_year", "title", "-title"]
FormatOption = Literal["TV", "TV_SHORT", "MOVIE", "SPECIAL", "OVA", "ONA", "MUSIC"]
ReleaseStatusOption = Literal["FINISHED", "RELEASING", "NOT_YET_RELEASED", "CANCELLED", "HIATUS"]
WatchStatusOption = Literal["planning", "watching", "completed", "paused", "dropped"]

# Parameters shared by several tools. The description is what the model reads.
AnimeId = Annotated[int, Field(description="The anime's id: the `id` in search_anime results.")]
WatchStatusParam = Annotated[WatchStatusOption, Field(description="planning, watching, completed, paused or dropped.")]

READ_ONLY = ToolAnnotations(read_only_hint=True, idempotent_hint=True, open_world_hint=False)
SAVES_USER_DATA = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=True, open_world_hint=False
)  # destructive: it replaces an existing entry
DELETES_USER_DATA = ToolAnnotations(
    read_only_hint=False, destructive_hint=True, idempotent_hint=False, open_world_hint=False
)


def create_server(catalog: BrowseCatalog, watchlist: ManageWatchlist) -> MCPServer:
    server = MCPServer(name="animeverse", title="AnimeVerse", instructions=INSTRUCTIONS)

    @server.tool(title="List franchises", annotations=READ_ONLY)
    def list_franchises() -> list[views.FranchiseView]:
        """Every franchise in the catalogue, alphabetical, with its number of anime."""
        with _tool_errors():
            return [views.franchise_view(f) for f in catalog.list_franchises()]

    @server.tool(title="Search anime", annotations=READ_ONLY)
    def search_anime(
        text: Annotated[str | None, Field(description="Words in any title (romaji, English or Japanese).")] = None,
        franchise: Annotated[str | None, Field(description="Franchise name, e.g. 'Naruto' (list_franchises).")] = None,
        format: Annotated[FormatOption | None, Field(description="Only this format.")] = None,
        status: Annotated[ReleaseStatusOption | None, Field(description="Only this release status.")] = None,
        year_from: Annotated[int | None, Field(description="Started in this year or later.")] = None,
        year_to: Annotated[int | None, Field(description="Started in this year or earlier.")] = None,
        min_score: Annotated[float | None, Field(ge=0, le=10, description="Score (0-10) at least this.")] = None,
        on_watchlist: Annotated[
            bool | None, Field(description="true: only anime on the user's watchlist; false: only the others.")
        ] = None,
        watchlist_status: Annotated[
            WatchStatusOption | None, Field(description="Only anime whose watchlist entry has this status.")
        ] = None,
        sort: Annotated[SortOption, Field(description="Order; '-' means descending.")] = "-popularity",
        page: Annotated[int, Field(ge=1, description="Page number, from 1.")] = 1,
        page_size: Annotated[int, Field(ge=1, le=MAX_PAGE_SIZE, description="Results per page.")] = 10,
    ) -> views.SearchResults:
        """Find anime in the catalogue. Every filter is optional and they combine with AND.

        Returns summaries (no synopsis): use get_anime for the details of one.
        """
        with _tool_errors():
            filters = AnimeFilters(
                text=text,
                franchise_id=_franchise_id(catalog, franchise) if franchise else None,
                status=status,
                format=format,
                year_from=year_from,
                year_to=year_to,
                min_score=Decimal(str(min_score)) if min_score is not None else None,
                on_watchlist=on_watchlist,
                watchlist_status=WatchStatus(watchlist_status) if watchlist_status else None,
            )
            found = catalog.list_anime(filters, _sort(sort), PageRequest(page, page_size))
            return {
                "total": found.total_items,
                "page": page,
                "total_pages": found.total_pages,
                "results": [views.summary(item) for item in found.items],
            }

    @server.tool(title="Get anime details", annotations=READ_ONLY)
    def get_anime(anime_id: AnimeId) -> views.AnimeDetails:
        """Full details of one anime: titles, synopsis, dates, franchises and the user's watchlist entry."""
        with _tool_errors():
            return views.details(catalog.get_anime(anime_id))

    @server.tool(title="Get the watchlist", annotations=READ_ONLY)
    def get_watchlist(
        status: Annotated[WatchStatusOption | None, Field(description="Only entries with this status.")] = None,
    ) -> views.WatchlistView:
        """The user's watchlist: every anime on it with status, episodes watched, rating and notes.

        Most recently updated first.
        """
        with _tool_errors():
            items = _whole_watchlist(catalog, WatchStatus(status) if status else None)
            items.sort(key=lambda item: item["entry"]["updated_at"], reverse=True)
            return {"total": len(items), "items": items}

    @server.tool(title="Save a watchlist entry", annotations=SAVES_USER_DATA)
    def save_watchlist_entry(
        anime_id: AnimeId,
        status: WatchStatusParam,
        episodes_watched: Annotated[
            int, Field(ge=0, description="Episodes watched: 0 for planning, all of them for completed.")
        ] = 0,
        rating: Annotated[
            int | None, Field(ge=MIN_RATING, le=MAX_RATING, description="The user's rating 1-10, or null for none.")
        ] = None,
        notes: Annotated[
            str | None, Field(max_length=MAX_NOTES_LENGTH, description="The user's notes, or null for none.")
        ] = None,
    ) -> views.SavedEntryView:
        """Add an anime to the user's watchlist, or replace its entry. Only when the user asks.

        It replaces the whole entry: to change one value, first read the current entry with
        get_anime and pass the values to keep.
        """
        with _tool_errors():
            entry = WatchlistEntry(WatchStatus(status), episodes_watched, rating, notes)
            saved = watchlist.save(anime_id, entry)
            return {
                "created": saved.created,
                "anime_id": anime_id,
                "title": catalog.get_anime(anime_id).anime.title,
                "entry": views.entry_view(saved.stored),
            }

    @server.tool(title="Remove a watchlist entry", annotations=DELETES_USER_DATA)
    def remove_watchlist_entry(anime_id: AnimeId) -> views.RemovedEntryView:
        """Remove an anime from the user's watchlist, losing its status, rating and notes. Only when the user asks."""
        with _tool_errors():
            watchlist.remove(anime_id)
            return {"removed": True, "anime_id": anime_id}

    return server


@contextmanager
def _tool_errors() -> Iterator[None]:
    """Turn the use cases' errors into ToolError: the model reads the message and can fix its call."""
    try:
        yield
    except NotFound as exc:
        raise ToolError(str(exc)) from exc
    except InvalidInput as exc:
        problems = "; ".join(f"{v.field}: {v.message}" for v in exc.violations)
        raise ToolError(f"Invalid input. {problems}") from exc
    except StoreUnavailable as exc:
        raise ToolError(DB_DOWN) from exc


def _franchise_id(catalog: BrowseCatalog, name: str) -> int:
    """The id of the franchise with this name, ignoring case; a unique partial match also works."""
    franchises = catalog.list_franchises()
    wanted = name.strip().casefold()
    exact = [f for f in franchises if f.name.casefold() == wanted]
    partial = [f for f in franchises if wanted in f.name.casefold()]
    matches = exact or partial
    if len(matches) == 1:
        return matches[0].id
    known = ", ".join(f.name for f in franchises)
    raise ToolError(f"No single franchise matches {name!r}. The franchises are: {known}.")


def _sort(option: str) -> Sort:
    return Sort(field=SortField(option.removeprefix("-")), descending=option.startswith("-"))


def _whole_watchlist(catalog: BrowseCatalog, status: WatchStatus | None) -> list[views.WatchlistItem]:
    filters = AnimeFilters(on_watchlist=True, watchlist_status=status)
    sort = Sort(SortField.TITLE, descending=False)
    items: list[views.WatchlistItem] = []
    page = 1
    while len(items) < MAX_WATCHLIST_ITEMS:
        found = catalog.list_anime(filters, sort, PageRequest(page, WATCHLIST_PAGE_SIZE))
        items += [views.watchlist_item(a, a.watchlist_entry) for a in found.items if a.watchlist_entry]
        if page >= found.total_pages:
            break
        page += 1
    return items
