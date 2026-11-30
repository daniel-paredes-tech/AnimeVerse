"""Telemetry (ADR 0015): what the application sends, checked with in-memory exporters.

Nothing here needs a collector or Grafana. The providers are passed explicitly and never
made global, because OpenTelemetry allows setting the global ones only once per process.
"""

import logging
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import httpx
import psycopg
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk._logs.export import InMemoryLogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from animeverse.application.catalog import BrowseCatalog
from animeverse.application.import_catalog import FranchiseReport
from animeverse.application.ports import UnlinkedAnime
from animeverse.application.watchlist import ManageWatchlist
from animeverse.entrypoints.api.app import create_app
from animeverse.entrypoints.telemetry import Telemetry, create_telemetry, record_import
from animeverse.infrastructure.postgres.connection import connect
from tests.fakes import InMemoryCatalogStore


class Exporters:
    def __init__(self) -> None:
        self.spans = InMemorySpanExporter()
        self.metrics = InMemoryMetricReader()
        self.logs = InMemoryLogRecordExporter()


@pytest.fixture
def exporters() -> Exporters:
    return Exporters()


@pytest.fixture
def telemetry(exporters) -> Iterator[Telemetry]:
    telemetry = create_telemetry("animeverse-test", exporters.spans, exporters.metrics, exporters.logs)
    yield telemetry
    telemetry.shutdown()


def finished_spans(telemetry: Telemetry, exporters: Exporters) -> list:
    telemetry.tracer_provider.force_flush()
    return list(exporters.spans.get_finished_spans())


def metric_points(reader: InMemoryMetricReader) -> dict[str, list]:
    """Every metric collected so far: name -> its data points."""
    points: dict[str, list] = {}
    data = reader.get_metrics_data()
    for resource_metrics in data.resource_metrics if data else []:
        for scope in resource_metrics.scope_metrics:
            for metric in scope.metrics:
                points.setdefault(metric.name, []).extend(metric.data.data_points)
    return points


# --- The API ------------------------------------------------------------------------------------


def test_api_requests_become_spans_and_duration_metrics(telemetry, exporters):
    store = InMemoryCatalogStore()
    app = create_app(BrowseCatalog(store), ManageWatchlist(store, store), b"openapi: 3.1.0\n")
    telemetry.instrument_app(app)
    client = TestClient(app, base_url="http://localhost")

    assert client.get("/v1/franchises").status_code == 200
    client.get("/assets/app.js")  # static web UI file: excluded

    server_spans = [s for s in finished_spans(telemetry, exporters) if s.attributes.get("http.route")]
    assert [s.attributes["http.route"] for s in server_spans] == ["/v1/franchises"]
    assert server_spans[0].resource.attributes["service.name"] == "animeverse-test"
    durations = metric_points(exporters.metrics)["http.server.request.duration"]
    assert {p.attributes["http.route"] for p in durations} == {"/v1/franchises"}


# --- Libraries: httpx (AniList) and psycopg (PostgreSQL) ------------------------------------------


class _Ok(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:  # keep the test output quiet
        pass


@pytest.fixture
def local_http_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}/"
    server.shutdown()


def test_httpx_requests_become_client_spans(telemetry, exporters, local_http_server):
    telemetry.instrument_libraries()

    with httpx.Client() as client:
        client.get(local_http_server)

    client_spans = [s for s in finished_spans(telemetry, exporters) if s.attributes.get("http.request.method") == "GET"]
    assert len(client_spans) == 1
    assert client_spans[0].attributes["http.response.status_code"] == 200


def test_sql_statements_become_spans_without_their_values(telemetry, exporters, test_db_settings):
    telemetry.instrument_libraries()

    with connect(test_db_settings) as conn:
        conn.execute("SELECT %s::text", ("a secret value",))

    statements = [s.attributes.get("db.statement", "") for s in finished_spans(telemetry, exporters)]
    assert any("SELECT %s::text" in statement for statement in statements)
    assert not any("a secret value" in statement for statement in statements)


def test_shutdown_removes_the_instrumentation(telemetry, exporters, test_db_settings):
    telemetry.instrument_libraries()
    telemetry.shutdown()

    with connect(test_db_settings) as conn:
        conn.execute("SELECT 1")

    assert exporters.spans.get_finished_spans() == ()
    assert type(psycopg.connect(**_conninfo(test_db_settings))).__module__.startswith("psycopg")


def _conninfo(settings) -> dict[str, object]:
    return {
        "host": settings.host,
        "port": settings.port,
        "user": settings.user,
        "password": settings.password,
        "dbname": settings.dbname,
    }


# --- Logs ---------------------------------------------------------------------------------------


def test_log_records_are_sent_until_shutdown(telemetry, exporters):
    logger = logging.getLogger("animeverse.test")
    logger.setLevel(logging.INFO)
    telemetry.send_logs()

    logger.info("Importing %s", "Naruto")
    logging.getLogger("opentelemetry.exporter.test").warning("exporter trouble")  # never sent through itself
    telemetry.logger_provider.force_flush()
    bodies = [record.log_record.body for record in exporters.logs.get_finished_logs()]
    telemetry.shutdown()
    logger.info("after shutdown")

    assert bodies == ["Importing Naruto"]
    assert len(exporters.logs.get_finished_logs()) == 1


# --- Import metrics -----------------------------------------------------------------------------


def test_record_import_sets_one_gauge_per_franchise_and_outcome():
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    naruto = FranchiseReport(
        "Naruto",
        new=2,
        refreshed=24,
        unlinked=[UnlinkedAnime(1, "Gone", deleted=True), UnlinkedAnime(2, "Kept", deleted=False)],
    )
    broken = FranchiseReport("One Piece", failed=True, error="AniList is down")

    record_import([naruto, broken], 12.5, meter)

    points = metric_points(reader)
    anime = {(p.attributes["franchise"], p.attributes["outcome"]): p.value for p in points["animeverse.import.anime"]}
    assert anime[("Naruto", "new")] == 2
    assert anime[("Naruto", "refreshed")] == 24
    assert anime[("Naruto", "unlinked")] == 2
    assert anime[("Naruto", "deleted")] == 1
    assert anime[("One Piece", "refreshed")] == 0
    failed = {p.attributes["franchise"]: p.value for p in points["animeverse.import.franchise.failed"]}
    assert failed == {"Naruto": 0, "One Piece": 1}
    assert [p.value for p in points["animeverse.import.duration"]] == [12.5]
