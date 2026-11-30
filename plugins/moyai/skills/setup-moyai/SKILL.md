---
name: setup-moyai
description: Send an LLM app's or agent's OpenTelemetry traces to the moyai OTLP collector, starting from whatever telemetry the project has now (none, an OTel SDK, an OTel Collector, or a vendor SDK like Langfuse, Logfire or Traceloop). Use when the user wants to connect to moyai, send traces to moyai, or switch or add moyai as their observability backend.
license: MIT
---

# Setup moyai

Move the project from its **starting point** (whatever telemetry it has today) to exporting GenAI traces to the moyai OTLP collector. Everything goes through standard OTLP and `OTEL_*` env vars, so the app stays vendor-neutral: moyai is a destination, never a code dependency.

## The moyai collector

Last verified: 2026-11-27. Every moyai-specific fact lives here.

| Fact | Value |
| --- | --- |
| Endpoint (base URL) | `https://api.moyai.ai/otlp`. SDKs append `/v1/traces`; a per-signal URL is `https://api.moyai.ai/otlp/v1/traces` |
| Protocol | OTLP over HTTP only, `http/protobuf` or `http/json`. **No gRPC** |
| Auth | `Authorization: Bearer <key>`. In `OTEL_EXPORTER_OTLP_HEADERS` form: `Authorization=Bearer%20<key>` |
| Signals | **Traces only.** Turn metrics and logs off for moyai: its logs path is reserved for Claude Cowork and would mangle app logs |
| Resource attributes | None required: the key decides the tenant. moyai overwrites any `moyai.*` attributes, so never set them |
| Request size | 16 MiB per export request |
| Key check | `GET https://api.moyai.ai/signup/status` with the auth header returns the tenant's tier (`provisional` or `full`) and expiry |

### Getting a key

Offer these in order, first that fits:

1. **The user has a key**: they paste it, or say they'll set `MOYAI_API_KEY` themselves.
2. **The user has a moyai account** and the signed-in moyai MCP connector (`https://api.moyai.ai/mcp`) is connected: `list_organizations`, then `create_api_key(organization_id)` (admins only). The key is shown once.
3. **No account**: create a temporary tenant, with the user's go-ahead first. Use the moyai-agent MCP connector's `sign_up(name)` tool if connected (`claude mcp add --transport http moyai-agent https://api.moyai.ai/mcp/agent`), else `curl -s -X POST https://api.moyai.ai/signup -H 'Content-Type: application/json' -d '{"name":"<project>"}'`. **Call it once**: every call creates a new tenant. The response has `apiKey`, `otlpEndpoint`, `otlpHeaders`, `expiresAt` and `claimUrl`. The tenant is provisional: 50 MiB of traces per UTC day, kept 7 days, key stops working after 7 days. To keep it, a person opens `claimUrl` and signs in. `claimUrl` is a secret (whoever opens it becomes admin): give it to the user in your reply, never write it to a file.

The key is a secret. It goes only in a gitignored env file (check with `git check-ignore <file>`) or the user's deploy environment, and every key you write gets a placeholder line in `.env.example`.

## Asking the user

Ask with AskUserQuestion when available (one step's questions in one call, recommended option first), otherwise as a short numbered list in chat. Wait for the answers before acting.

## Step 1: Find the starting point

Survey each **unit** (a separately launched program: app, service, worker). For each, record:

- how it calls LLMs: through an SDK (Vercel AI SDK, a provider's official SDK, an agent framework, a gateway library like LiteLLM), or as **raw HTTP** (requests to an inference API that the app builds itself with `fetch`, `httpx`, `requests`, `curl` or an in-house wrapper, or makes through a third-party HTTP client that isn't one of those SDKs)
- its telemetry: an OTel SDK setup (`NodeSDK`, `@vercel/otel`, `TracerProvider`, `opentelemetry-instrument`), GenAI instrumentation packages, `OTEL_*` env vars and where they point, an OTel Collector it exports to (a collector config YAML, an `otel/opentelemetry-collector*` image in compose or k8s), vendor SDKs (Langfuse, LangSmith, Logfire, Traceloop, Phoenix, Datadog, Sentry)
- its env mechanism: `.env*` files and their `.gitignore` coverage, deploy config

Then classify each unit into exactly one starting point:

| Starting point | Signs |
| --- | --- |
| **no LLM calls** | nothing calls a model |
| **no LLM telemetry** | no OTel at all, or OTel that has no GenAI instrumentation for the unit's LLM library |
| **moyai already** | OTLP already points at `api.moyai.ai` |
| **collector** | the app exports OTLP to an OTel Collector the team runs |
| **other backend** | the OTel SDK exports OTLP directly to another backend |
| **vendor SDK** | a vendor SDK owns tracing |

Done when every unit has one starting point. When unsure whether the existing instrumentation covers the unit's LLM library at its installed version, classify it **no LLM telemetry**: that branch hands off to a skill that knows the coverage.

A **no LLM telemetry** unit whose LLM calls are all raw HTTP can't be connected: `/setup-agent-observability` only instruments apps that call LLMs through an SDK or framework. Exclude it, and tell the user that raw HTTP requests aren't supported. List its call sites, name the SDK that fits each endpoint (`openai` for an OpenAI-compatible `/chat/completions`, `anthropic` for `/messages`, `google-genai` for `:generateContent`), and say to rerun `/setup-moyai` after switching. A unit with both SDK and raw-HTTP calls goes ahead; the handoff reports the raw-HTTP sites it skipped.

If no unit calls a model, tell the user moyai has nothing to trace here, say what you searched, and stop. If every unit that calls a model was excluded for raw HTTP, stop here, before getting a key. If several units call models, list them with their starting points and ask which to connect (default: all).

## Step 2: Gather

Ask, in one batch, what the chosen branches need:

- **API key**: which route from "Getting a key" applies. Recommend the first that fits.
- **Replace or add** (only for **collector**, **other backend** or **vendor SDK**): name the current destination and ask whether moyai should **replace** it or be **added** alongside. Recommend add, so nothing the team uses today goes dark.
- **Service name**, only when a unit's name doesn't make an obvious `OTEL_SERVICE_NAME`.

Then get the key by the chosen route. Done when every question has an answer and you hold a key (or the user has said they'll set it).

## Step 3: Connect

Follow the branch for each unit's starting point.

### no LLM telemetry

The unit first needs GenAI instrumentation, which is what `/setup-agent-observability` does. Run it if it's available as a skill, passing moyai as the destination (endpoint `https://api.moyai.ai/otlp`, protocol `http/protobuf`, header `Authorization=Bearer%20<key>`, traces only) so it skips its destination question. If it isn't installed, tell the user to install it (`/plugin install agent-observability@moyai`, or the curl install at https://github.com/moyai-gray/agent-observability-skills) and rerun `/setup-moyai` afterwards, then stop for this unit. When it has run, continue at Step 4.

### moyai already

Check the env against the table (endpoint, HTTP protocol, header format, metrics and logs off), fix anything that's off, and go to Step 4.

### other backend, replace

Configuration only. In the unit's env file set:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=https://api.moyai.ai/otlp
OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20<key>
OTEL_METRICS_EXPORTER=none
OTEL_LOGS_EXPORTER=none
```

If the setup hard-codes the old destination in code (an exporter built with `url:` or `endpoint=`), change it to read env instead: construct the exporter with no URL argument and it reads `OTEL_EXPORTER_OTLP_*`. If it uses a gRPC exporter, switch to the HTTP one (`@opentelemetry/exporter-trace-otlp-proto`, Python `opentelemetry-exporter-otlp-proto-http`). If metrics or logs exporters are built in code, remove them only with the user's agreement; otherwise leave them pointed at the old backend and say so in the report.

### other backend, add

`OTEL_EXPORTER_OTLP_*` already belongs to the existing destination, so moyai gets its own env vars and its own trace exporter:

- Env: `MOYAI_OTLP_ENDPOINT=https://api.moyai.ai/otlp` and `MOYAI_API_KEY=<key>`.
- Code: on the existing tracer provider, add a second batch span processor with an OTLP **HTTP** trace exporter, URL `$MOYAI_OTLP_ENDPOINT/v1/traces`, header `Authorization: Bearer $MOYAI_API_KEY`.
  - Node: pass `spanProcessors: [<existing>, new BatchSpanProcessor(new OTLPTraceExporter({ url, headers }))]` to `NodeSDK`, with `OTLPTraceExporter` from `@opentelemetry/exporter-trace-otlp-proto`. Passing `spanProcessors` replaces the env-built default exporter, so keep the existing one in the list, built the same way it was.
  - Python: `provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url, headers={"Authorization": f"Bearer {key}"})))`, with `OTLPSpanExporter` from `opentelemetry.exporter.otlp.proto.http.trace_exporter`.
- Metrics and logs stay with the existing destination only.

One tracer provider per process, always: extend the existing one, never start a second SDK.

### collector

Change the collector config, not the app. Add an exporter and put it in the **traces** pipelines only:

```yaml
exporters:
  otlphttp/moyai:
    endpoint: https://api.moyai.ai/otlp     # the exporter appends /v1/traces
    headers:
      Authorization: "Bearer ${env:MOYAI_API_KEY}"

service:
  pipelines:
    traces:
      exporters: [<existing exporters>, otlphttp/moyai]   # replace: [otlphttp/moyai]
```

Put `MOYAI_API_KEY` in the collector's environment (compose `environment:`/`env_file:`, a k8s Secret). If the collector config lives outside this repo, give the user the snippet in the report instead.

Then check the app side: the unit must actually emit GenAI spans into the collector. If it doesn't, treat the unit as **no LLM telemetry** first.

### vendor SDK

Many vendor SDKs export OTLP and can be pointed at moyai. Look up the vendor's current docs for its OTLP export option and use it, always over HTTP and for traces only:

- **Traceloop SDK**: `TRACELOOP_BASE_URL=https://api.moyai.ai/otlp` and `TRACELOOP_HEADERS=Authorization=Bearer%20<key>` (replace), or an extra exporter passed to `Traceloop.init` (add).
- **Phoenix `phoenix.otel.register`**: its `endpoint` (`https://api.moyai.ai/otlp/v1/traces`) and `headers` (replace), or an extra span processor on the provider it returns (add).
- **Logfire**: `send_to_logfire=False` plus the `OTEL_*` vars from **other backend, replace** (replace), or `additional_span_processors` with the exporter from **other backend, add** (add).
- **Langfuse (v3+, OTel-based)**: add the span processor from **other backend, add** on the global tracer provider (add only; Langfuse has no replace mode).
- **Datadog, Sentry, LangSmith, others**: these don't hand their LLM spans to an OTLP exporter cleanly. Tell the user, and offer to move the unit to vendor-neutral OTel with `/setup-agent-observability` (as in **no LLM telemetry**), keeping the vendor SDK alongside unless they say otherwise.

Done with Step 3 when every chosen unit is configured for moyai and builds or typechecks.

## Step 4: Verify

1. **Probe.** Check the key against the collector. An empty export is valid OTLP, so a healthy endpoint answers `200`:

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' -X POST https://api.moyai.ai/otlp/v1/traces \
     -H "Authorization: Bearer $MOYAI_API_KEY" -H 'Content-Type: application/json' -d '{"resourceSpans":[]}'
   ```

   401 means the key was refused: wrong, expired (a provisional key lasts 7 days), or a provisional tenant over its 50 MiB daily quota. The response body says which; fix it with the user before going on. 404 means the URL is wrong.
2. **Real call.** Trigger one real LLM call per unit, the cheapest existing way (a test, a script, the dev server plus one `curl`), with the unit's real env loaded. Where the setup reads `OTEL_TRACES_EXPORTER`, run it with `OTEL_TRACES_EXPORTER=otlp,console` so the spans also print: check that the LLM span nests under the request or agent span and carries `gen_ai.request.model` and token usage. Watch the output for export errors, read as in the probe.
3. **Confirm arrival.** If the signed-in moyai MCP connector is connected, call `check_traces(organization_id)` and expect `received: true`. Otherwise, a clean run with no export errors after a `200` probe is the evidence: say so. For **add**, also confirm the existing destination still receives traces.

If you can't run it (missing API keys, infrastructure you can't start), say so plainly and give the user the exact command and what to look for.

## Step 5: Report

Leave the changes uncommitted and report per unit:

- starting point and branch taken (replace or add)
- files changed, and the collector snippet if the config lives elsewhere
- env vars written and where, and the exact vars the user must set in each deploy environment
- that moyai receives traces only, and where metrics and logs go now
- verification result
- for a temporary tenant: its expiry, its limits, and the `claimUrl` with a note that it's a secret and how claiming keeps the tenant
- anything skipped, and why
