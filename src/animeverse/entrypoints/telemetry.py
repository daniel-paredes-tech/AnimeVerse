"""Telemetry: traces, metrics and logs with OpenTelemetry, sent to a collector over OTLP (ADR 0015).

Off by default. When OTEL_EXPORTER_OTLP_ENDPOINT is set, cli.py calls start_telemetry()
and every command reports:

- traces: one span per API request (FastAPI), per AniList call (httpx), per SQL statement
  (psycopg, the statement text only: queries are parameterized, so no values) and per MCP
  tool call (the MCP SDK creates those spans itself);
- metrics: request rate and duration per route (FastAPI), AniList call duration (httpx),
  and the results of the last import (record_import below);
- logs: every log record, with the trace and span ids of the request that wrote it.

Only this module and cli.py know OpenTelemetry's SDK. The domain and the application
never import it (import-linter), and the import results come from the reports the use
case already returns. When telemetry is off, the OpenTelemetry API is a no-op, so
record_import() and the spans in cli.py cost nothing.
"""

import logging
import os
import socket
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version

from fastapi import FastAPI
from opentelemetry import _logs, metrics, trace
from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.instrumentation.logging.handler import LoggingHandler
from opentelemetry.instrumentation.psycopg import PsycopgInstrumentor
from opentelemetry.sdk._logs import LoggerProvider
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor, LogRecordExporter
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import MetricReader, PeriodicExportingMetricReader
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SpanExporter

from animeverse.application.import_catalog import FranchiseReport
from animeverse.config.settings import TelemetrySettings

INSTRUMENTATION_NAME = "animeverse"
METRICS_EXPORT_INTERVAL_MS = 10_000
# Seconds an export may take, retries included (the default is 10). A local collector answers
# in milliseconds; this keeps a command from hanging when it finishes if the collector is down.
EXPORT_TIMEOUT_S = 3
# The web UI's static files: thousands of spans that say nothing about the application.
EXCLUDED_URLS = "/assets/"
# The instrumentations still default to the old HTTP attribute names (http.method,
# http.server.duration in ms). This opts into the stable ones (http.request.method,
# http.route, http.server.request.duration in seconds). Read once, at the first instrument().
SEMCONV_OPT_IN = ("OTEL_SEMCONV_STABILITY_OPT_IN", "http")


@dataclass
class Telemetry:
    """The SDK's three providers, and the hooks that connect them to our libraries."""

    tracer_provider: TracerProvider
    meter_provider: MeterProvider
    logger_provider: LoggerProvider
    _log_handler: logging.Handler | None = field(default=None, init=False)
    _libraries_instrumented: bool = field(default=False, init=False)

    def instrument_libraries(self) -> None:
        """Trace and measure every httpx request (AniList) and every psycopg query."""
        HTTPXClientInstrumentor().instrument(tracer_provider=self.tracer_provider, meter_provider=self.meter_provider)
        PsycopgInstrumentor().instrument(tracer_provider=self.tracer_provider, meter_provider=self.meter_provider)
        self._libraries_instrumented = True

    def instrument_app(self, app: FastAPI) -> None:
        """Trace and measure every request the API serves (static web UI files excluded)."""
        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=self.tracer_provider,
            meter_provider=self.meter_provider,
            excluded_urls=EXCLUDED_URLS,
        )

    def send_logs(self) -> None:
        """Send every log record of the root logger to the collector too (stderr keeps them)."""
        handler = LoggingHandler(logger_provider=self.logger_provider)
        # The exporter logs its own failures; sending those through itself would loop.
        handler.addFilter(lambda record: not record.name.startswith("opentelemetry"))
        logging.getLogger().addHandler(handler)
        self._log_handler = handler

    def make_global(self) -> None:
        """Let code that uses the OpenTelemetry API (cli.py, the MCP SDK) find these providers."""
        trace.set_tracer_provider(self.tracer_provider)
        metrics.set_meter_provider(self.meter_provider)
        _logs.set_logger_provider(self.logger_provider)

    def shutdown(self) -> None:
        """Send what is still buffered, then stop. Call it before the process ends."""
        if self._log_handler is not None:
            logging.getLogger().removeHandler(self._log_handler)
            self._log_handler = None
        if self._libraries_instrumented:
            HTTPXClientInstrumentor().uninstrument()
            PsycopgInstrumentor().uninstrument()
            self._libraries_instrumented = False
        self.tracer_provider.shutdown()
        self.meter_provider.shutdown()
        self.logger_provider.shutdown()


def create_telemetry(
    service_name: str,
    span_exporter: SpanExporter,
    metric_reader: MetricReader,
    log_exporter: LogRecordExporter,
) -> Telemetry:
    """The providers, sending to the given exporters. Nothing global is touched yet.

    (Except one environment variable: the stable HTTP attribute names, see SEMCONV_OPT_IN,
    unless the environment already chose.)
    """
    os.environ.setdefault(*SEMCONV_OPT_IN)
    resource = Resource.create(
        {
            "service.name": service_name,
            "service.version": _our_version(),
            # The machine (or container), not a new random id per process: then an import,
            # which exports once and exits, continues the same metric series as the last one.
            "service.instance.id": socket.gethostname(),
        }
    )
    tracer_provider = TracerProvider(resource=resource)
    tracer_provider.add_span_processor(BatchSpanProcessor(span_exporter))
    meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
    logger_provider = LoggerProvider(resource=resource)
    logger_provider.add_log_record_processor(BatchLogRecordProcessor(log_exporter))
    return Telemetry(tracer_provider, meter_provider, logger_provider)


def start_telemetry(settings: TelemetrySettings) -> Telemetry:
    """Telemetry sent over OTLP/HTTP to settings.endpoint, connected to everything."""
    endpoint = settings.endpoint
    telemetry = create_telemetry(
        settings.service_name,
        OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces", timeout=EXPORT_TIMEOUT_S),
        PeriodicExportingMetricReader(
            OTLPMetricExporter(endpoint=f"{endpoint}/v1/metrics", timeout=EXPORT_TIMEOUT_S),
            export_interval_millis=METRICS_EXPORT_INTERVAL_MS,
        ),
        OTLPLogExporter(endpoint=f"{endpoint}/v1/logs", timeout=EXPORT_TIMEOUT_S),
    )
    telemetry.make_global()
    telemetry.instrument_libraries()
    telemetry.send_logs()
    return telemetry


def record_import(
    reports: Sequence[FranchiseReport], duration_seconds: float, meter: metrics.Meter | None = None
) -> None:
    """Record the results of an import run as metrics.

    Gauges, not counters: an import is a short process that exports once, so each run
    replaces the previous values ("the last import found 26 Naruto anime"), which is
    what a dashboard needs to show.
    """
    meter = meter or metrics.get_meter(INSTRUMENTATION_NAME)
    anime = meter.create_gauge(
        "animeverse.import.anime", unit="{anime}", description="Anime per franchise and outcome in the last import"
    )
    failed = meter.create_gauge(
        "animeverse.import.franchise.failed",
        unit="{franchise}",
        description="1 if the franchise failed in the last import, else 0",
    )
    duration = meter.create_gauge("animeverse.import.duration", unit="s", description="How long the last import took")

    for report in reports:
        outcomes = {
            "new": report.new,
            "refreshed": report.refreshed,
            "rejected": len(report.rejected),
            "excluded": len(report.excluded),
            "not_saved": len(report.unsaved),
            "unlinked": len(report.unlinked),
            "deleted": sum(1 for u in report.unlinked if u.deleted),
        }
        for outcome, count in outcomes.items():
            anime.set(count, {"franchise": report.name, "outcome": outcome})
        failed.set(1 if report.failed else 0, {"franchise": report.name})
    duration.set(duration_seconds)


def _our_version() -> str:
    try:
        return version("animeverse")
    except PackageNotFoundError:  # running from a source tree that isn't installed
        return "unknown"
