# 0014. An MCP server for AI agents

- Status: Accepted
- Date: 2026-11-30
- Builds on: [0003](0003-hexagonal-architecture.md) (entrypoints over use cases) and [0009](0009-api-and-web-app-now.md) (local only)

## Context

AI chat apps and coding agents can use outside tools through the Model Context Protocol
(MCP), an open standard. An MCP server lists tools (name, description, input and output
JSON Schema) and the agent decides when to call them, in a loop: call a tool, read the
result, decide the next step.

Through the REST API an agent could already read the catalogue, but it would have to
discover the routes, build URLs and parse Problem Details. MCP is the interface made for
agents: the tools describe themselves and the client shows the user what each call will
do.

## Decision

**A new entrypoint, `entrypoints/mcp/`, over the same use cases as the API.** It calls
`BrowseCatalog` and `ManageWatchlist` and adds no rules of its own, so an entry saved from
an agent is checked exactly like one saved from the web UI. `cli.py` wires it to
PostgreSQL, as it does for the API.

**Six tools**, shaped for a language model rather than mirroring the routes:

| Tool | What it does |
|---|---|
| `list_franchises` | Every franchise with its number of anime |
| `search_anime` | Filters, sort and pages, like `GET /v1/anime`; returns summaries |
| `get_anime` | The full details of one anime, synopsis and watchlist entry included |
| `get_watchlist` | The whole watchlist in one call, optionally by status |
| `save_watchlist_entry` | Create or replace an entry |
| `remove_watchlist_entry` | Remove an entry |

- Franchises are given **by name** (ignoring case; a unique part also works), because
  that is how a person asks. An unknown name returns the list of valid ones.
- Results are **small**: a search returns summaries without the synopsis; one anime's
  details come from `get_anime`.
- **Errors the model can act on**: the use cases' errors become MCP tool errors with
  their message (which field, which rule, which values are valid). An unexpected crash
  shows the model only "Error executing tool", never a traceback.
- **Annotations**: the four reading tools are marked read-only; the two watchlist tools
  are marked as changing user data, so clients ask the user before running them.
- Output types are `TypedDict`s, so the SDK publishes an output schema for each tool.

**stdio only.** `animeverse mcp` speaks MCP over stdin and stdout; the client starts it as
a subprocess. Nothing listens on the network, which keeps 0009's "this computer only".
Logs go to stderr, because stdout carries the protocol.

**The official SDK**, `mcp` 2.3.0, pinned exactly. It is the reference implementation of
the protocol, and it already runs on the libraries we use (Pydantic, Starlette, uvicorn).
It adds `httpx2`, `pyjwt`, `sse-starlette`, `jsonschema`, `python-multipart` and
`opentelemetry-api` as transitive dependencies.

**Boundaries enforced by import-linter:** domain, application, infrastructure and config
may not import `mcp`; and a new contract keeps `entrypoints.api` and `entrypoints.mcp`
independent of each other (only `cli.py`, the composition root, knows both).

## Consequences

- An agent can answer "something like Naruto, short and well rated" or "what am I
  watching?" with real data, and keep the watchlist up to date when the user asks.
- The REST API and its contract don't change. The MCP tools are not described in
  `openapi.yaml`: their contract is the tool list the server publishes (`tools/list`),
  checked by `tests/test_mcp.py`.
- A change to a use case reaches both entrypoints; a change to how a tool looks reaches
  only the MCP server.
- `mcp` 2 is a new major version (FastMCP became `MCPServer`), so its API may still move;
  the exact pin and Dependabot keep updates deliberate.
- A public, remote MCP server (HTTP transport) is not built. It would need
  authentication and the read-only rules of [0013](0013-how-a-public-deployment-would-work.md).
