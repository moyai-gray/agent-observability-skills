---
name: setup-moyai
description: >-
  Point an LLM app's or agent's existing OpenTelemetry tracing at the moyai OTLP collector by changing configuration only (an OTel SDK, an OTel Collector, or a vendor SDK like Traceloop, Phoenix or Logfire). It never adds instrumentation: for an app with no LLM telemetry it ends early and suggests /setup-agent-observability. Use when the user wants to connect to moyai, send traces to moyai, or switch or add moyai as their observability backend.
license: MIT
---

# Setup moyai

Point the LLM telemetry a project **already emits** at the moyai OTLP collector, into the user's moyai account.

This skill is **configuration-only**. It changes where existing traces go, by editing values: env vars, collector config, and a destination written into existing code (a URL, headers, the exporter's protocol). The telemetry itself is someone else's job: a unit that would need new telemetry code (instrumentation, spans, an OTel SDK setup, an extra exporter or span processor) is **out of scope**: end early for it and tell the user what would bring it into scope, usually `/setup-agent-observability`, which they run themselves. This skill runs no other skill.

Everything goes through standard OTLP and `OTEL_*` env vars, so the app stays vendor-neutral: moyai is a destination, never a code dependency.

## The moyai collector

Last verified: 2026-12-07. Every moyai-specific fact lives here and in "The moyai account".

| Fact | Value |
| --- | --- |
| Endpoint (base URL) | `https://api.moyai.ai/otlp`. SDKs append `/v1/traces`; a per-signal URL is `https://api.moyai.ai/otlp/v1/traces` |
| Protocol | OTLP over HTTP only. Use `http/json` by default; `http/protobuf` is also accepted, for exporters that can't send JSON. **No gRPC** |
| Auth | `Authorization: Bearer <key>`. In `OTEL_EXPORTER_OTLP_HEADERS` form: `Authorization=Bearer%20<key>` |
| Signals | **Traces only.** Turn metrics and logs off for moyai: its logs path is reserved for Claude Cowork and would mangle app logs |
| Resource attributes | None required: the key decides the tenant. moyai overwrites any `moyai.*` attributes, so never set them |
| Request size | 16 MiB per export request |
| Key check | `GET https://api.moyai.ai/signup/status` with the auth header returns the key's `organizationId`, its `tier` (`provisional` or `full`) and `expiresAt` |

The key is a secret. It goes only in a gitignored env file (check with `git check-ignore <file>`) or the user's deploy environment, and every key you write gets a placeholder line in `.env.example`.

## The moyai account

Last verified: 2026-12-01.

A person reaches their moyai account through the **moyai MCP server**: `https://api.moyai.ai/mcp`, streamable HTTP, OAuth sign-in. Signing in is also the signup: a first sign-in creates the account. Every tool acts as the signed-in person.

| Tool | Use |
| --- | --- |
| `list_organizations()` | Their organizations, each with `organizationId`, `name`, `role` (`admin` or `member`), `tier` (`trial` or `full`) and `expiresAt` |
| `create_organization(name)` | Creates a **trial** organization with them as admin. A person gets one trial, ever: a later call returns the same one with `created: false`, expired or not |
| `create_api_key(organization_id, name)` | Admins only. A `name` you choose is all lowercase with no spaces, like `new-api-key`. Returns `apiKey`, shown once. The `coworkMonitoring` values beside it are for Claude Cowork: leave them |

A **trial** organization (the collector and `/signup/status` call its tier `provisional`) takes 50 MiB of traces per UTC day and keeps them 7 days, and its keys are refused after `expiresAt`, 7 days after it was created. Paying for it in observatory (`https://observatory.moyai.ai`) makes it **full**.

Each person gets 20 `list_organizations` and 10 `create_api_key` calls per hour, so call each once per step that needs it.

### Signing in

Signed in means `list_organizations` returns a result. To get there:

1. **Look for the server.** Search your tools for `list_organizations`; its full name carries the server's name, as in `mcp__moyai__list_organizations`. (`moyai-agent`, whose only tool is `sign_up`, is a different server.) Found: call it. A result means signed in; a "Not signed in" error means go to 3.
2. **Add it.** In Claude Code, run `claude mcp add --transport http moyai https://api.moyai.ai/mcp`. In claude.ai or Claude Desktop, the user adds a custom connector with that URL under Settings → Connectors. In any other client, it's a remote MCP server at that URL.
3. **Have the user sign in.** Only they can. Tell them: run `/mcp`, select `moyai`, choose to authenticate, and finish on the sign-in page that opens in the browser (if none opens, `/mcp` shows the URL to copy). Someone new to moyai signs up on that same page. From a shell, `claude mcp login moyai` does the same. Wait until they say it's done.
4. **Check.** Call `list_organizations`. If its tools are still missing from your list, run `claude mcp list`: `Needs authentication` means step 3 didn't finish. If it shows as connected, this session hasn't loaded the server: ask the user to reconnect it from `/mcp`, and if that doesn't bring the tools, to restart the session (`claude --continue`) and run `/setup-moyai` again.

### Without signing in

When nobody can sign in (the user declines, or the agent runs unattended), a key alone still gets traces flowing. Two routes:

- **The user's own key**: they paste it, or say they'll set `MOYAI_API_KEY` themselves.
- **A temporary tenant**, with the user's go-ahead first. Use the `sign_up(name)` tool of the moyai-agent MCP server if connected (`claude mcp add --transport http moyai-agent https://api.moyai.ai/mcp/agent`, no sign-in), else `curl -s -X POST https://api.moyai.ai/signup -H 'Content-Type: application/json' -d '{"name":"<project>"}'`. **Call it once**: every call creates a new tenant. The response has `apiKey`, `otlpEndpoint`, `otlpHeaders`, `expiresAt` and `claimUrl`. The tenant has a trial's limits. To keep it, a person opens `claimUrl` and signs in, which makes them its admin and the tenant full. `claimUrl` is a secret (whoever opens it becomes admin): give it to the user in your reply, never write it to a file.

## Asking the user

Ask with AskUserQuestion when available (one step's questions in one call, recommended option first), otherwise as a short numbered list in chat. Wait for the answers before acting.

## Step 1: Find the starting point

Survey each **unit** (a separately launched program: app, service, worker). For each, record:

- how it calls LLMs: through an SDK (Vercel AI SDK, a provider's official SDK, an agent framework, a gateway library like LiteLLM), or as **raw HTTP** (requests to an inference API that the app builds itself with `fetch`, `httpx`, `requests`, `curl` or an in-house wrapper, or makes through a third-party HTTP client that isn't one of those SDKs)
- its telemetry: an OTel SDK setup (`NodeSDK`, `@vercel/otel`, `TracerProvider`, `opentelemetry-instrument`), GenAI instrumentation packages, `OTEL_*` env vars and where they point, an OTel Collector it exports to (a collector config YAML, an `otel/opentelemetry-collector*` image in compose or k8s), vendor SDKs (Langfuse, LangSmith, Logfire, Traceloop, Phoenix, Datadog, Sentry)
- its env mechanism: `.env*` files and their `.gitignore` coverage, deploy config

Then classify each unit by the first row that fits:

| Starting point | Signs | Then |
| --- | --- | --- |
| **no LLM calls** | nothing calls a model | out of scope |
| **no LLM telemetry** | nothing produces spans for the unit's LLM calls: no OTel at all, or an OTel setup with no GenAI instrumentation covering its LLM library, and no vendor SDK tracing them | out of scope |
| **moyai already** | OTLP already points at `api.moyai.ai` | Step 3 |
| **collector** | the app exports OTLP to an OTel Collector the team runs | Step 3 |
| **other backend** | the OTel SDK exports OTLP directly to another backend | Step 3 |
| **vendor SDK** | a vendor SDK owns tracing | Step 3 |

When you can't tell whether the existing instrumentation covers the unit's LLM library at its installed version, classify it **no LLM telemetry** and say what was unclear, so the user can correct you.

### Out of scope: end early

An out-of-scope unit can't be connected by configuration. Leave it untouched and tell the user why:

- **no LLM calls**: moyai has nothing to trace here. Say what you searched.
- **no LLM telemetry**: the unit needs LLM instrumentation before moyai has anything to receive, and this skill doesn't add it. Suggest that they run `/setup-agent-observability` and then `/setup-moyai` again. If it isn't among your skills, add how to install it: `/plugin install agent-observability@moyai`, or the curl install at https://github.com/moyai-gray/agent-observability-skills. Running it is their call: the suggestion is where this skill's part ends.
  If all the unit's LLM calls are raw HTTP, add that `/setup-agent-observability` covers only calls made through an SDK or framework. List the call sites and name the SDK that fits each endpoint (`openai` for an OpenAI-compatible `/chat/completions` or `/embeddings`, `anthropic` for `/messages`, `google-genai` for `:generateContent`).

If no unit is left to connect, stop here, before the account step, with nothing changed. Whenever the skill ends with no unit connected, the end-early messages are the whole report. If several are left, list them with their starting points and ask which to connect (default: all).

## Step 2: Gather

Ask **replace or add** first, because its answer can leave no unit to connect. Then ask the rest in one batch.

- **Replace or add**, naming the current destination:
  - **collector**: should moyai **replace** it or be **added** alongside? Recommend add, so nothing the team uses today goes dark. Say that either choice applies to every service exporting through that collector.
  - **other backend** or **vendor SDK**: configuration gives these one destination, so moyai can only **replace** the current one. Ask whether to replace it. If the user wants both, the unit is out of scope: end early for it and tell them the two ways to get there. One is an OTel Collector in front of both destinations, after which `/setup-moyai` connects it as a **collector**. The other is a second trace exporter they add to their own setup, with this warning: OTel SDK exporters also send everything in `OTEL_EXPORTER_OTLP_HEADERS`, so an exporter added the plain way hands the existing backend's credentials to moyai.
- **moyai account**: sign in to moyai, or go without (a route from "Without signing in"). Recommend signing in: it gives the user an account that owns the traces, and issues the key. Skip the question when `list_organizations` already answers.
- **Service name**, only when a unit's name doesn't make an obvious `OTEL_SERVICE_NAME`.

Then, for sign-in:

1. **Sign the user in**, following "Signing in".
2. **Pick the organization** from `list_organizations`:
   - one they administer: use it. Several: ask which.
   - none: confirm a name with the user, tell them the trial's limits, and `create_organization(name)`.
   - only organizations where they are a `member`: only an admin can create a key. They get one from an admin, or create their own trial organization.
   - a trial past its `expiresAt` refuses its keys. Tell the user it needs upgrading in observatory, and stop until an organization can take traces.
3. **Get the key**: `create_api_key(organization_id, name)`, named for the project in that lowercase, no-spaces form (`<project>-otlp`). If the user already holds a key for that organization, use theirs instead; `/signup/status` names the organization a key belongs to.

Done when every question has an answer and you hold a key (or the user has said they'll set it), plus, when signed in, the organization it belongs to.

## Step 3: Connect

Follow the branch for each unit's starting point. Every branch changes the destination only. If one turns out to need more than that for a unit (new instrumentation, a new SDK setup), end early for that unit as in Step 1.

### moyai already

Check the env against the table (endpoint, HTTP protocol, header format, metrics and logs off), fix anything that's off, and go to Step 4. A working `http/protobuf` setup isn't off: leave it.

### other backend

In the unit's env file set these, and keep the lines they replace, commented out, so the old destination can be restored:

```sh
OTEL_EXPORTER_OTLP_ENDPOINT=https://api.moyai.ai/otlp
OTEL_EXPORTER_OTLP_PROTOCOL=http/json
OTEL_EXPORTER_OTLP_HEADERS=Authorization=Bearer%20<key>
OTEL_METRICS_EXPORTER=none
OTEL_LOGS_EXPORTER=none
```

If the setup hard-codes the old destination in code (an exporter built with `url:` or `endpoint=`), change it to read env instead: construct the exporter with no URL argument and it reads `OTEL_EXPORTER_OTLP_*`. Only some OTel SDKs can send OTLP as JSON. JavaScript can (`NodeSDK` and `@vercel/otel` read the protocol from env; a hand-built exporter needs `@opentelemetry/exporter-trace-otlp-http`). Python and Go can't: Python's `opentelemetry-instrument` stops with `Unsupported OTLP protocol 'http/json'`, and Go's `autoexport` accepts only `grpc` and `http/protobuf`. When the unit's SDK has no JSON exporter, or it would take more than a configuration change to get one, set `http/protobuf` instead. If it uses a gRPC exporter, switch to the HTTP one (`@opentelemetry/exporter-trace-otlp-http`, Python `opentelemetry-exporter-otlp-proto-http`). If metrics or logs exporters are built in code, remove them only with the user's agreement; otherwise leave them pointed at the old backend and say so in the report.

### collector

Change the collector config, not the app. Add an exporter and put it in the **traces** pipelines only:

```yaml
exporters:
  otlphttp/moyai:
    endpoint: https://api.moyai.ai/otlp     # the exporter appends /v1/traces
    encoding: json
    headers:
      Authorization: "Bearer ${env:MOYAI_API_KEY}"

service:
  pipelines:
    traces:
      exporters: [<existing exporters>, otlphttp/moyai]   # replace: [otlphttp/moyai]
```

Put `MOYAI_API_KEY` in the collector's environment (compose `environment:`/`env_file:`, a k8s Secret), with its placeholder in the example file beside that env file. If a collector binary or image is at hand, check the result with `otelcol validate --config <file>`. In Step 4, moyai export errors show in the collector's logs, not the app's. If the collector config lives outside this repo, give the user the snippet in the report instead.

### vendor SDK

Some vendor SDKs export OTLP and take their destination from configuration. Look up the vendor's current docs for that option and point it at moyai, over HTTP and for traces only. Leave the SDK's own encoding as it is: moyai accepts both, and vendor SDKs often can't send JSON.

- **Traceloop SDK**: `TRACELOOP_BASE_URL=https://api.moyai.ai/otlp` and `TRACELOOP_HEADERS=Authorization=Bearer%20<key>`.
- **Phoenix `phoenix.otel.register`**: its `endpoint` (`https://api.moyai.ai/otlp/v1/traces`) and `headers`.
- **Logfire**: `send_to_logfire=False` plus the `OTEL_*` vars from **other backend**.
- **Langfuse, Datadog, Sentry, LangSmith, others**: these have no setting that sends their LLM spans to another OTLP destination, so reaching moyai is more than a configuration change. End early for the unit: say so, and suggest `/setup-agent-observability` for vendor-neutral LLM telemetry beside the vendor SDK.

Done with Step 3 when every chosen unit is configured for moyai and builds or typechecks.

## Step 4: Check the export

moyai can't yet read SDK-exported traces back, so this step checks the sending side only: the key is accepted and the app exports real spans without errors.

1. **Probe.** Check the key against the collector. An empty export is valid OTLP, so a healthy endpoint answers `200`:

   ```sh
   curl -s -o /dev/null -w '%{http_code}\n' -X POST https://api.moyai.ai/otlp/v1/traces \
     -H 'Authorization: Bearer <key>' -H 'Content-Type: application/json' -d '{"resourceSpans":[]}'
   ```

   Put the key in place of `<key>`. For a pasted key, `GET https://api.moyai.ai/signup/status` with the same header then gives its organization ID and tier for the report.

   401 means the key was refused: wrong, expired (a trial's keys last 7 days), or a trial over its 50 MiB daily quota. The response body says which; fix it with the user before going on. 404 means the URL is wrong.
2. **Real call.** Trigger one real LLM call per unit, the cheapest existing way (a test, a script, the dev server plus one `curl`), with the unit's real env loaded. Where the setup reads `OTEL_TRACES_EXPORTER`, run it with `OTEL_TRACES_EXPORTER=otlp,console` so the spans also print: check that the LLM span carries the model and token usage (as `gen_ai.*`, or under the names its instrumentation uses) and nests under the request or agent span where there is one. Let the process flush before it exits (a short script needs the tracer provider shut down), and watch the output for export errors, read as in the probe. For a collector **add**, ask the user to confirm that the existing destination still shows the trace.

Done when the probe answers `200` and each unit's real call printed its LLM span and exported with no errors. That shows the collector accepted the spans, which is as far as this step goes: call the result "exported without errors", and leave "arrived" and "verified in moyai" unsaid.

If you can't run it (missing API keys, infrastructure you can't start), say so plainly and give the user the exact command and what to look for.

## Step 5: Report

Leave the changes uncommitted and report per unit:

- starting point and branch taken (replace or add)
- files changed, and the collector snippet if the config lives elsewhere
- env vars written and where, and the exact vars the user must set in each deploy environment
- that moyai receives traces only, and where metrics and logs go now
- Step 4's result: exported without errors, or what failed. Add that moyai has no read-back for SDK traces yet, so arrival in the account was not checked
- the moyai organization the traces go to: its name, ID and tier when signed in, or for a pasted key the ID and tier that `/signup/status` returns. For a trial also its expiry, its limits and that paying in observatory keeps it
- the moyai MCP server, if you added it to the user's client
- for a temporary tenant: its expiry, its limits, and the `claimUrl` with a note that it's a secret and how claiming keeps the tenant
- units left out of scope, each with the reason and what you suggested
- anything else skipped, and why
