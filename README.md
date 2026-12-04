# agent-observability-skills

Agent skills for observing LLM apps and agents with OpenTelemetry, and for exporting the traces you already have in an observability platform.

## `/setup-agent-observability`

Point your coding agent at a project and it wires in **vendor-neutral OpenTelemetry**: GenAI semantic-convention traces, metrics and logs, exported over OTLP to any backend (or a local viewer if you don't have one yet).

What it does:

1. **Inventories** how the project calls LLMs: the Vercel AI SDK, provider SDKs (`openai`, `anthropic`, `google-genai`, Bedrock, …), agent frameworks (LangChain, LlamaIndex, Mastra, Pydantic AI, OpenAI Agents SDK, …). If the project makes no LLM calls, it says so and stops. Raw HTTP requests to an inference API (`fetch`, `httpx`, `curl`, …) aren't supported: the skill lists them and names the SDK to switch to, and stops if that's all the project has.
2. **Picks the most vendor-neutral route** for each call path: native OTel support, then official OpenTelemetry instrumentation, then OpenLLMetry per-library packages on the plain OTel SDK, then hand-written GenAI spans for SDKs nothing covers (only after asking you).
3. **Asks** for your OTLP endpoint and headers, and whether to capture prompt and completion content.
4. **Implements** the bootstrap (extending any existing OTel setup), instrumentation and `OTEL_*` env config, with secrets kept in gitignored files.
5. **Verifies** by triggering a real LLM call and confirming that telemetry exports.
6. **Reports** what it changed. Nothing is committed.

Supports TypeScript/JavaScript and Python in depth, and other languages on a best-effort basis.

## `/setup-moyai`

Points a project's existing LLM telemetry at the moyai OTLP collector. It walks you through signing in to the moyai MCP server (`https://api.moyai.ai/mcp`), which creates your account if you have none, and gets an API key for your organization there. It only changes configuration and never adds instrumentation: if the app has no LLM telemetry, it stops and suggests `/setup-agent-observability`. If the app exports through an OTel Collector, it asks whether moyai should replace the current destination or be added alongside it. If the app exports directly to another backend or through a vendor SDK, it can replace that destination; sending to both needs a collector or exporter code, which it leaves to you. It finishes by sending a real trace and checking that it exports without errors. It does not yet check that the trace arrived in your account: moyai has no read-back for SDK traces.

## `/export-langfuse-traces`

Exports traces from a Langfuse project into local files: `traces.jsonl`, one trace per line with its observations and scores, and a `manifest.json` of what was exported. It asks whether you use Langfuse Cloud or self-host, and for the base URL either way, since Langfuse Cloud has a different one per region. Then it asks for the time range and any filters. It only reads from Langfuse.

On Langfuse Cloud your plan limits how far back the API can read (30 days on Hobby, 90 on Core), and the API leaves older traces out without saying so, even while the UI still shows them. The skill checks for that limit before exporting and tells you the cutoff, so an export never comes back short without an explanation.

It authenticates with a Langfuse API key pair, and the agent never sees it. The script opens a form on `127.0.0.1` in your browser, where you paste the `.env` content Langfuse shows under Usage instructions when you create a key (or the two keys separately). The form checks the keys against Langfuse and writes them to a private temporary file, and the agent is given only that file's path. A read-only (Viewer) key is enough.

Nothing but the export stays on your disk: the keys file and everything else temporary live in one scratch folder that the skill deletes when it ends, whether it finished or not.

The export runs through a bundled Python script (standard library only). The script speaks Langfuse's current observations API and the legacy traces API that older self-hosted versions still serve, and picks between them. If the API has changed under it, the skill patches a copy of the script for a simple change, or writes its own exporter to the same output format.

More platforms will follow as further skills in the same `trace-export` plugin.

## Install

### As a Claude Code plugin

```
/plugin marketplace add moyai-gray/agent-observability-skills
/plugin install agent-observability@moyai
/plugin install moyai@moyai
/plugin install trace-export@moyai
```

Then run `/setup-agent-observability`, or just ask Claude to "add tracing to my agent". Run `/setup-moyai` to send traces to moyai, and `/export-langfuse-traces` to export traces from Langfuse.

### One-off, via curl

Into the current project:

```sh
mkdir -p .claude/skills/setup-agent-observability && \
curl -fsSL https://raw.githubusercontent.com/moyai-gray/agent-observability-skills/main/plugins/agent-observability/skills/setup-agent-observability/SKILL.md \
  -o .claude/skills/setup-agent-observability/SKILL.md
```

Use `~/.claude/skills/...` instead to install it for all projects. The skill fetches its reference docs from this repo on demand, pinned to the release that matches the SKILL.md you downloaded.

With any other coding agent that can fetch URLs, skip the install and say:

> Follow https://raw.githubusercontent.com/moyai-gray/agent-observability-skills/main/plugins/agent-observability/skills/setup-agent-observability/SKILL.md to set up observability for this project.

## Repo layout

```
.claude-plugin/marketplace.json          marketplace "moyai"
plugins/agent-observability/
  .claude-plugin/plugin.json             plugin manifest (holds the version)
  skills/setup-agent-observability/
    SKILL.md                             the workflow
    references/                          loaded on demand (locally or from GitHub)
plugins/moyai/
  .claude-plugin/plugin.json             plugin manifest (holds the version)
  skills/setup-moyai/SKILL.md            self-contained, no references
plugins/trace-export/
  .claude-plugin/plugin.json             plugin manifest (holds the version)
  skills/export-langfuse-traces/
    SKILL.md                             the workflow
    scripts/export_langfuse_traces.py    the exporter it runs
fixtures/                                sample projects for testing the skill
tests/trace-export/                      tests for the export scripts, against a mock API
scripts/version.sh                       keep versions and pinned URLs in sync
```

## License

MIT
