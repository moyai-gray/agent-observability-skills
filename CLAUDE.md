# agent-observability-skills

A Claude Code plugin marketplace (`.claude-plugin/marketplace.json`, marketplace name `moyai`) shipping three plugins:

- `agent-observability`, with the vendor-neutral skill `setup-agent-observability`. It is also distributed as a single curl-able `SKILL.md`, so it must work on its own.
- `moyai`, with `setup-moyai`, which points an app's existing LLM telemetry at the moyai OTLP collector. It is configuration-only (decided 2026-12-01): it never adds instrumentation and never runs another skill, and for an app with no LLM telemetry it ends early and suggests `/setup-agent-observability` to the user. It is one self-contained `SKILL.md` with no `references/`: moyai facts live in its "The moyai collector" and "The moyai account" sections (re-verify them against the easterisland repo: `src/otelcol/config.yaml` and `src/otel/entrypoints/mcp_server.py`).
- `trace-export`, with one skill per observability platform that exports its traces to local files. So far: `export-langfuse-traces`. Each skill is a `SKILL.md` plus one exporter script in `scripts/`, and stands alone: no shared code between platforms.

`setup-moyai`'s Step 4 stops at the export on purpose (decided 2026-12-01, temporary): easterisland can't read SDK-exported traces back. Its trace store and trace lake tools don't include them, and `check_setup` covers only trial organizations and stays true once any trace is stored. When easterisland gains a read-back for SDK traces, add an arrival check to Step 4 and update its report line and the README.

The "Constraints", "Releasing" and "Testing the skill" sections below are for `setup-agent-observability`; `trace-export` has its own section at the end. `setup-moyai` and `trace-export` are each versioned only in their own `plugin.json`: bump it there when a skill or script changes. An export script also carries its own `SCRIPT_VERSION`, which goes into the manifests it writes.

## Constraints the skill depends on

- **SKILL.md stands alone.** A curl install gets only SKILL.md. Every reference it needs is loaded through its "Loading references" procedure: local `references/` first, else raw GitHub pinned to tag `v<version>`, else `main`. Any new reference file must be reached through that procedure, never by a bare relative path.
- **Vendor-neutral first.** Route order is native → official OpenTelemetry → OpenLLMetry per-library packages on the plain OTel SDK → OpenInference → manual GenAI-semconv spans. Configuration goes through standard `OTEL_*` env vars. Vendor bootstraps (`traceloop-sdk`, `phoenix.otel`, Logfire, Langfuse SDKs) stay out of the skill's output.
- **Facts live in references, not SKILL.md.** Package names, versions and APIs churn. Keep them in `references/*.md` (mostly `instrumentation-matrix.md`) so a fix is a one-file edit, and date the "last verified" line at the top of a reference when you re-verify it.
- **Claude-first, degrades gracefully.** Claude Code tool names (AskUserQuestion, `${CLAUDE_SKILL_DIR}`) are fine, but each instruction must still make sense to an agent without them.

## Releasing

The version lives in `plugin.json` and twice in SKILL.md (the `Skill version:` line and the pinned reference URL). Keep them in sync with `scripts/version.sh`:

```sh
scripts/version.sh check
scripts/version.sh set 0.2.0
git commit -am "Release v0.2.0" && git tag v0.2.0 && git push && git push origin v0.2.0
```

Push the tag together with the bump commit: until the tag exists, curl users of `main` fall back to fetching references from `main`. Bump the version on every release, because marketplace users only receive updates when `plugin.json`'s version changes.

Validate before tagging:

```sh
claude plugin validate . --strict
claude plugin validate ./plugins/agent-observability --strict
```

## Testing the skill

`fixtures/` holds small projects, one per branch of the skill. `fixtures/README.md` lists the behavior each one should produce. Copy a fixture somewhere scratch, run the skill on it, and compare the outcome to that list.

## Trace export skills

- **The script does the export; the skill handles the people and the breakage.** The SKILL.md asks where the platform runs, gets credentials to the script, and says what to do when the script fails: patch a copy for a simple API change, write an equivalent for anything bigger. For that to work, each script keeps everything platform-specific (paths, parameters, limits) in one block of constants at the top, exits `4` when the API answers unexpectedly, and names the request and response in the error.
- **Read-only, and no secrets in arguments.** Scripts send only `GET` requests and take credentials from the environment or `--env-file`, never from the command line.
- **The agent never reads the keys** (decided 2026-12-04). The script's `credentials` command serves a form on `127.0.0.1`, the user pastes the `.env` content from Langfuse's Usage instructions (or the two keys on a second tab), and the script writes a private `.env` and prints only its path and the setting names. Keep it that way: nothing a script prints may contain a key, and the skill never tells the agent to open the keys file.
- **No trace left on disk** (decided 2026-12-04). The skill assumes the user wants nothing from the task to persist except the export itself. Everything temporary goes in one `mktemp -d` scratch folder that the skill's cleanup step deletes on every way out, and the skill changes no project files unless asked. Keeping the export is my reading of that decision: the user's words were "no trace of the task to persist on their disk".
- **API keys only for Langfuse** (decided 2026-12-04). Langfuse has no OAuth for its API, so `export-langfuse-traces` and its script carry no OAuth detection and no bearer-token support.
- **Langfuse Cloud hides data older than the plan's data access window from the API, silently** (found 2026-12-04 on a Hobby project: 11.5K observations in the UI, none from the API). The script's only signal is a side effect: a metrics query that ends before the window fails with "fromTimestamp must be before toTimestamp" (`data_access_days`). If Langfuse adds a real signal, such as a response header or a plan field, switch to it.
- **Platform facts live in the skill's facts table**, dated with "Last verified". For Langfuse, re-verify against `https://cloud.langfuse.com/generated/api/openapi.yml` and https://langfuse.com/faq/all/deprecated-api-migration.
- **Curl installs get only SKILL.md**, which then downloads its script from `main` on GitHub. Keep that URL in the skill's "The script" section correct if files move.

Test a script change with `python3 tests/trace-export/test_export_langfuse_traces.py`. It runs the script against a mock of the Langfuse API built from the spec, so it checks the script's logic and not Langfuse itself: a change to how the script talks to Langfuse also needs one run against a real project. The form tests post with the `Origin` header a browser sends. A change to the form's response headers or its request checks also needs one save from a real browser: on 2026-12-04 the form refused every real save, because `Referrer-Policy: no-referrer` made browsers send `Origin: null`, while the tests, which sent no `Origin`, passed.
