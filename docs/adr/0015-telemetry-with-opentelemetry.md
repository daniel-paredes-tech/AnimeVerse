# 0015. Telemetry with OpenTelemetry, seen in a local Grafana

- Status: Accepted
- Date: 2026-11-30
- Builds on: [0003](0003-hexagonal-architecture.md), [0013](0013-how-a-public-deployment-would-work.md) (what a deployment needs)

## Context

Until now the only way to know what AnimeVerse did was to read its logs in the terminal.
Questions like "which route is slow?", "how long does AniList take?" or "what did the last
import do?" had no answer without adding prints. A deployment (0013) will need these
answers too, from a monitoring service instead of a terminal.

OpenTelemetry is the open standard for traces, metrics and logs: the application sends
them over OTLP to a collector, and the collector forwards them to any backend (Grafana,
a cloud provider's monitoring service...). The application doesn't know which backend.

## Decision

**OpenTelemetry in the application, off by default.** It is on only when
`OTEL_EXPORTER_OTLP_ENDPOINT` (the standard variable) is set. Then `import`, `serve` and
`mcp` send, over OTLP/HTTP:

| Signal | What |
|---|---|
| Traces | A span per API request (FastAPI), per AniList call (httpx), per SQL statement (psycopg: the statement only, never the values, since every query is parameterized), per MCP tool call (the MCP SDK creates those itself), and one span for each import run that contains its calls |
| Metrics | Request rate and duration per route and status code; AniList call duration; the results of the last import per franchise and outcome (new, refreshed, excluded, rejected, not saved, deleted), failed franchises and duration |
| Logs | Every log record, with the trace and span ids of the request that wrote it |

- **The stable HTTP attribute names** (`http.route`, `http.server.request.duration` in
  seconds). The instrumentations still default to the old ones, so the code opts in with
  `OTEL_SEMCONV_STABILITY_OPT_IN=http`.
- **Import results are gauges**, not counters: an import is a short process that exports
  once, so each run replaces the last values, which is what a dashboard shows.
  `service.instance.id` is the host name, not a random id per process, so successive runs
  continue the same series.
- **Exports time out after 3 seconds** (the default is 10), so a command doesn't hang when
  it finishes if the collector is down. It logs that the export failed and goes on.

**Only the entrypoints know OpenTelemetry's SDK.** `entrypoints/telemetry.py` builds the
providers and instruments the libraries; `cli.py` starts and stops it. The domain and the
application never import `opentelemetry` (a new import-linter rule): the import metrics
come from the reports the use case already returns. When telemetry is off, the
OpenTelemetry API is a no-op, so the code has no "if telemetry" branches beyond start-up.

**Grafana locally, in one container.** `docker compose --profile telemetry up -d` starts
`grafana/otel-lgtm` (collector, Prometheus, Tempo, Loki and Grafana), bound to 127.0.0.1,
with an AnimeVerse dashboard loaded from `telemetry/`. It is for local use only: that
image lets anyone in as admin, and it is not a production setup.

**Dependencies**, pinned exactly: `opentelemetry-sdk` and
`opentelemetry-exporter-otlp-proto-http` (1.45.2), and the instrumentations for FastAPI,
httpx, psycopg and logging (0.66b2; OpenTelemetry versions its contrib packages as 0.x
betas, although they are widely used). OTLP over HTTP, not gRPC, to avoid the gRPC
dependency.

## Consequences

- The dashboard answers the questions above, and a trace shows every SQL statement and
  AniList call behind one request or import, next to its logs.
- Moving to AWS needs no code change: point `OTEL_EXPORTER_OTLP_ENDPOINT` at a collector
  there (for example the ADOT collector as a sidecar) and pick the backend.
- Six more dependencies. The instrumentations patch httpx and psycopg while telemetry is
  on; `shutdown()` removes the patches.
- The logs instrumentation is newer than the rest (the SDK's own log handler is
  deprecated in favour of it), so its API may still change.
- Tests check what is sent with in-memory exporters; they never need Grafana.
