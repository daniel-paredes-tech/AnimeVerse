"""What the MCP tools return: the application's models turned into small JSON objects.

The reader is a language model, so the views are compact. A search result is a
summary (no synopsis, no dates), and get_anime gives the full detail of one anime.
Every view is a TypedDict, so the MCP SDK publishes its JSON Schema as the tool's
output schema and the client knows the shape before calling. It comes from
typing_extensions, not typing: Pydantic (which builds the schema) refuses
typing.TypedDict on Python < 3.12.
"""

from datetime import date, datetime

from typing_extensions import TypedDict

from animeverse.application.ports import CatalogAnime, FranchiseCount, StoredWatchlistEntry


class WatchlistEntryView(TypedDict):
    status: str
    episodes_watched: int
    rating: int | None
    notes: str | None
    updated_at: str


class AnimeSummary(TypedDict):
    id: int
    title: str
    title_english: str | None
    format: str | None
    status: str | None
    episodes: int | None
    start_year: int | None
    score: float | None
    popularity: int | None
    franchises: list[str]
    watchlist_status: str | None


class AnimeDetails(TypedDict):
    id: int
    title: str
    title_english: str | None
    title_japanese: str | None
    format: str | None
    status: str | None
    episodes: int | None
    start_year: int | None
    end_year: int | None
    aired_from: str | None
    aired_to: str | None
    score: float | None
    popularity: int | None
    synopsis: str | None
    franchises: list[str]
    anilist_url: str | None
    watchlist_entry: WatchlistEntryView | None


class SearchResults(TypedDict):
    total: int
    page: int
    total_pages: int
    results: list[AnimeSummary]


class FranchiseView(TypedDict):
    name: str
    anime_count: int


class WatchlistItem(TypedDict):
    anime_id: int
    title: str
    episodes: int | None
    entry: WatchlistEntryView


class WatchlistView(TypedDict):
    total: int
    items: list[WatchlistItem]


class SavedEntryView(TypedDict):
    created: bool
    anime_id: int
    title: str
    entry: WatchlistEntryView


class RemovedEntryView(TypedDict):
    removed: bool
    anime_id: int


def summary(item: CatalogAnime) -> AnimeSummary:
    anime = item.anime
    return {
        "id": item.id,
        "title": anime.title,
        "title_english": anime.title_english,
        "format": anime.type,
        "status": anime.status,
        "episodes": anime.episodes,
        "start_year": anime.start_year,
        "score": float(anime.score) if anime.score is not None else None,
        "popularity": anime.popularity,
        "franchises": [f.name for f in item.franchises],
        "watchlist_status": item.watchlist_entry.entry.status.value if item.watchlist_entry else None,
    }


def details(item: CatalogAnime) -> AnimeDetails:
    anime = item.anime
    return {
        "id": item.id,
        "title": anime.title,
        "title_english": anime.title_english,
        "title_japanese": anime.title_japanese,
        "format": anime.type,
        "status": anime.status,
        "episodes": anime.episodes,
        "start_year": anime.start_year,
        "end_year": anime.end_year,
        "aired_from": _iso_date(anime.aired_from),
        "aired_to": _iso_date(anime.aired_to),
        "score": float(anime.score) if anime.score is not None else None,
        "popularity": anime.popularity,
        "synopsis": anime.synopsis,
        "franchises": [f.name for f in item.franchises],
        "anilist_url": anime.anilist_url,
        "watchlist_entry": entry_view(item.watchlist_entry) if item.watchlist_entry else None,
    }


def franchise_view(franchise: FranchiseCount) -> FranchiseView:
    return {"name": franchise.name, "anime_count": franchise.anime_count}


def watchlist_item(item: CatalogAnime, stored: StoredWatchlistEntry) -> WatchlistItem:
    return {
        "anime_id": item.id,
        "title": item.anime.title,
        "episodes": item.anime.episodes,
        "entry": entry_view(stored),
    }


def entry_view(stored: StoredWatchlistEntry) -> WatchlistEntryView:
    entry = stored.entry
    return {
        "status": entry.status.value,
        "episodes_watched": entry.episodes_watched,
        "rating": entry.rating,
        "notes": entry.notes,
        "updated_at": _iso_datetime(stored.updated_at),
    }


def _iso_date(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def _iso_datetime(value: datetime) -> str:
    return value.isoformat(timespec="seconds")
