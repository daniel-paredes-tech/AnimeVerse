"""The `animeverse` command, and the composition root.

    animeverse migrate           bring the database schema up to date (run it first)
    animeverse import            import every configured franchise from AniList
    animeverse serve [--open]    the web UI and REST API at http://localhost:8000 (this computer only)
    animeverse mcp               the MCP server for AI agents, over stdio (started by the MCP client)

This is the only module that chooses concrete implementations: AniList as
the data source, PostgreSQL as the store. Swapping either one (another API,
a database in the cloud) means changing the wiring here, not the use cases.

Telemetry (ADR 0015) is started here too, only when OTEL_EXPORTER_OTLP_ENDPOINT is set,
and shut down before the command returns so nothing buffered is lost.

Exit codes: 0 = success, 1 = at least one franchise failed,
2 = could not start (missing settings or contract file, database unreachable, port busy).
`migrate` returns 0 or 2; `mcp` returns 0 when the client closes it, or 2.
"""

import argparse
import logging
import time
from collections.abc import Sequence

import psycopg
from opentelemetry import trace

from animeverse.application.catalog import BrowseCatalog
from animeverse.application.import_catalog import ImportCatalog
from animeverse.application.ports import StoreUnavailable
from animeverse.application.watchlist import ManageWatchlist
from animeverse.config.franchises import FRANCHISES
from animeverse.config.settings import (
    ConfigError,
    DatabaseSettings,
    load_database_settings,
    load_log_level,
    load_openapi_path,
    load_telemetry_settings,
    load_web_dist,
)
from animeverse.entrypoints.api.app import create_app
from animeverse.entrypoints.api.server import DEFAULT_PORT, serve
from animeverse.entrypoints.mcp.server import create_server
from animeverse.entrypoints.report import format_report
from animeverse.entrypoints.telemetry import Telemetry, record_import, start_telemetry
from animeverse.infrastructure.anilist.client import AniListClient
from animeverse.infrastructure.anilist.source import AniListSource
from animeverse.infrastructure.postgres.connection import connect
from animeverse.infrastructure.postgres.migrate import upgrade_to_latest
from animeverse.infrastructure.postgres.store import (
    PostgresCatalogQuery,
    PostgresCatalogStore,
    PostgresWatchlistStore,
)

logger = logging.getLogger("animeverse")

EXIT_OK, EXIT_FAILED, EXIT_CANNOT_START = 0, 1, 2


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="animeverse", description="Anime from AniList, stored in PostgreSQL.")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="bring the database schema up to date")
    commands.add_parser("import", help="import every configured franchise from AniList")
    serve_parser = commands.add_parser("serve", help="the web UI and REST API, on this computer only")
    serve_parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"port to use (default {DEFAULT_PORT})")
    serve_parser.add_argument("--open", action="store_true", help="open it in your default browser")
    commands.add_parser("mcp", help="the MCP server for AI agents, over stdio (an MCP client starts it)")
    args = parser.parse_args(argv)

    logging.basicConfig(format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")
    try:
        logging.getLogger().setLevel(load_log_level())
        settings = load_database_settings()
        telemetry_settings = load_telemetry_settings()
    except ConfigError as exc:
        logger.error("Configuration problem: %s", exc)
        return EXIT_CANNOT_START

    if args.command == "migrate":
        return run_migrate(settings)

    telemetry = start_telemetry(telemetry_settings) if telemetry_settings else None
    try:
        if args.command == "import":
            return run_import(settings)
        if args.command == "mcp":
            return run_mcp(settings)
        return run_serve(settings, port=args.port, open_browser=args.open, telemetry=telemetry)
    finally:
        if telemetry is not None:
            telemetry.shutdown()


def run_migrate(settings: DatabaseSettings) -> int:
    try:
        upgrade_to_latest(settings)
    except StoreUnavailable as exc:
        logger.error("Cannot connect to the database (is it running? 'docker compose ps'): %s", exc)
        return EXIT_CANNOT_START
    logger.info("Database schema is up to date.")
    return EXIT_OK


def run_serve(settings: DatabaseSettings, port: int, open_browser: bool, telemetry: Telemetry | None = None) -> int:
    """Wire the API to PostgreSQL and serve it.

    The database is not checked here: while it is down, every request is
    answered with a 503 problem explaining it, and it works again as soon as
    the database is back.
    """
    try:
        contract = load_openapi_path().read_bytes()
    except ConfigError as exc:
        logger.error("Configuration problem: %s", exc)
        return EXIT_CANNOT_START

    def open_connection() -> psycopg.Connection:
        return connect(settings)

    web_dist = load_web_dist()
    if web_dist is None:
        logger.info("No built web UI found (run `npm run build` in web/): serving the API only.")

    query = PostgresCatalogQuery(open_connection)
    watchlist = ManageWatchlist(query, PostgresWatchlistStore(open_connection))
    app = create_app(BrowseCatalog(query), watchlist, contract, web_dist=web_dist)
    if telemetry is not None:
        telemetry.instrument_app(app)
    return serve(app, port=port, open_browser=open_browser, has_ui=web_dist is not None)


def run_mcp(settings: DatabaseSettings) -> int:
    """Wire the MCP server to PostgreSQL and serve it over stdin/stdout.

    stdout carries the protocol, so nothing else may print there: logs go to
    stderr (logging's default). Like `serve`, the database is not checked
    here: while it is down, every tool answers with an error saying so.
    """

    def open_connection() -> psycopg.Connection:
        return connect(settings)

    query = PostgresCatalogQuery(open_connection)
    watchlist = ManageWatchlist(query, PostgresWatchlistStore(open_connection))
    create_server(BrowseCatalog(query), watchlist).run()
    return EXIT_OK


def run_import(settings: DatabaseSettings) -> int:
    try:
        conn = connect(settings)
    except StoreUnavailable as exc:
        logger.error("Cannot connect to the database (is it running? 'docker compose ps'): %s", exc)
        return EXIT_CANNOT_START

    started = time.monotonic()
    # One trace for the whole run: the AniList calls and SQL statements become its children.
    # Without telemetry the OpenTelemetry API does nothing here.
    with trace.get_tracer("animeverse").start_as_current_span("animeverse import"), conn, AniListClient() as client:
        use_case = ImportCatalog(AniListSource(client), PostgresCatalogStore(conn))
        reports = use_case.run(FRANCHISES)
    record_import(reports, time.monotonic() - started)

    print()
    print(format_report(reports))
    return EXIT_FAILED if any(r.failed for r in reports) else EXIT_OK
