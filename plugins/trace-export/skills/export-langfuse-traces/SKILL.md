---
name: export-langfuse-traces
description: >-
  Export traces, with their observations and scores, from Langfuse Cloud or a self-hosted Langfuse into local JSONL files, through the Langfuse public API and the script bundled with this skill. Read-only on Langfuse. Use when the user wants to export, download, dump, back up or migrate traces out of Langfuse.
license: MIT
---

# Export Langfuse traces

Copy traces out of a Langfuse project into local files: one JSON line per trace, holding its observations and scores, plus a manifest of what was exported.

The export runs through `scripts/export_langfuse_traces.py`, which ships with this skill. Your part is to find out where Langfuse runs, get the user's keys to the script without seeing them, explain what the API can and can't return, run the export, repair or replace the script if the Langfuse API has moved on, and leave nothing behind but the export.

Four rules hold throughout:

- **Read-only.** Send Langfuse nothing but `GET` requests. Never create, change or delete anything there, API keys included.
- **You never see the keys.** They go from the user into a file through the script's local form, and from that file into the script. Don't open, print, search or copy that file, don't ask for keys in the chat, and never put a key in a command line or in your replies.
- **Traces are sensitive.** They hold prompts, completions and user identifiers. Write them where the user chose, and describe the export by counts and field names: don't paste trace content into the conversation.
- **Leave nothing behind.** Assume the user wants no sign of this task on their disk afterwards, apart from the export itself. Everything temporary lives in one scratch folder that Step 7 deletes, however the skill ends. Change nothing in the user's project: no env files, no `.gitignore` edits, unless they ask.

## Langfuse facts

Last verified: 2026-12-04, against Langfuse Cloud v4.94.0 and the v3.199.0 spec. Every instance serves the spec for its own version at `<base-url>/generated/api/openapi.yml`.

| Fact | Value |
| --- | --- |
| Cloud base URLs | One per region: EU `https://cloud.langfuse.com`, US `https://us.cloud.langfuse.com`, Japan `https://jp.cloud.langfuse.com`, HIPAA `https://hipaa.cloud.langfuse.com`. Data and keys belong to one region, so keys are refused at any other region's URL |
| Auth | API keys only, as HTTP Basic: public key (`pk-lf-…`) as username, secret key (`sk-lf-…`) as password. A key pair belongs to one project |
| Key presets | A new key can be limited to **Viewer** (read-only), which is all an export needs |
| Current API ("v4") | `GET /api/public/v2/observations` (cursor pages, at most 1000 rows, newest first) and `GET /api/public/v3/scores` (cursor pages, at most 100). There are no trace objects: a trace is its observations grouped by `traceId`, and its root is the one with no `parentObservationId`. Langfuse Cloud, and self-hosted v4 and later |
| Legacy API | `GET /api/public/traces` (`page`/`limit`) and `GET /api/public/traces/{id}` (the trace with its observations and scores). Removed from Cloud on 2026-11-16. Still served by self-hosted v3, and by v4 in `legacy` or `dual` write mode |
| Identity | `GET /api/public/projects` returns the project the keys belong to, with its organization |
| Health | `GET /api/public/health`, no auth, returns `status` and `version` |
| Cloud data access window | The API returns only recent data: the last 30 days on Hobby, 90 on Core, 3 years on Pro and Enterprise. Older data is still stored, and the tracing table in the UI can show it, but the API leaves it out with no error, header or other notice. Upgrading the plan makes it readable again. Self-hosted has no window |
| Cloud limits | Per organization, per minute: Hobby 30 requests, Core 100, Pro and Enterprise 1000. Over the limit: `429` with `Retry-After`. Responses are capped at 5 MB. Self-hosted has no limits |

## The script

Python 3.9 or later, standard library only. Find it in this order:

1. `${CLAUDE_SKILL_DIR}/scripts/export_langfuse_traces.py`, or `scripts/export_langfuse_traces.py` beside this file.
2. If it isn't there (this file was installed alone), download it into the scratch folder:
   `https://raw.githubusercontent.com/moyai-gray/agent-observability-skills/main/plugins/trace-export/skills/export-langfuse-traces/scripts/export_langfuse_traces.py`
3. If it can't be had, or there is no Python, go to "When the script fails", case 3.

It has three commands. `--help` on each lists every option.

```sh
python3 <script> credentials --base-url <url> --dir <scratch>
python3 <script> check  --base-url <url> [--env-file <file>]
python3 <script> export --base-url <url> [--env-file <file>] --out <dir> \
    (--since 7d | --since ever | --from <time> [--to <time>] | --trace-id <id> …) \
    [--user-id …] [--session-id …] [--trace-name …] [--tag …] [--environment …]
```

- **Credentials** are `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY`, read from the environment or from `--env-file`. It takes only the `LANGFUSE_*` names from that file.
- **`credentials`** serves a form on `127.0.0.1` where the user pastes their keys, and writes them to `<scratch>/.env`, readable only by the user. It prints one JSON line when the form is up (`event: listening`, with `url` and `envFile`) and one when it ends, then exits: `event: saved` with `envFile`, the `names` saved, `baseUrl`, `verified` and `projects` (exit `0`), or `event: timeout` when nobody saved the form within 15 minutes (exit `1`). Nothing it prints contains a key. Before saving it checks the keys against Langfuse and shows the user any problem in the form itself: a missing key, swapped keys, or keys Langfuse refuses.
- **`check`** prints JSON: the server `health`, and, when credentials are set, the project they belong to (`auth.ok`, `auth.projects`), which export API answers (`apis`, `recommendedApi`), and `dataAccessDays`: how many days back the plan lets the API read (30 or 90), or `null` when no such limit shows. Without credentials it reports `health` only, with `auth.ok: null`.
- **`export`** picks the API by itself (`--api auto`), waits out rate limits, halves its page size when a page is refused as too large, and prints the manifest when done. Progress goes to stderr.

Exit codes: `0` done. `2` bad arguments or configuration. `3` credentials rejected. `4` the API answered in a way the script doesn't expect. `5` network failure, or the server kept failing.

### What it writes

In `--out`, created private to the user:

- **`traces.jsonl`**: one trace per line. Every line has `id`, `api` (`v4` or `legacy`), `timestamp`, `name`, `userId`, `sessionId`, `environment`, `release`, `version`, `tags`, `input`, `output`, `metadata`, `totalCost`, `latency`, `observations` and `scores`. Observations and scores are the API's own objects, unaltered.
  - With the `v4` API the trace-level fields are derived: taken from the root observation, with `totalCost` summed over the observations. `input` and `output` are raw strings, as that API returns them. `partial: true` marks a trace with no root observation among the rows fetched.
  - With the `legacy` API each line is the trace object as Langfuse returns it, so `input` and `output` are parsed JSON and scores have the older flat shape.
- **`manifest.json`**: `baseUrl`, `langfuseVersion`, `projects`, `api`, `dataAccessDays`, `window`, `filters`, `counts` (`traces`, `observations`, `scores`, `partialTraces`), `requests` and `warnings`. No credentials.

It refuses to overwrite an existing `traces.jsonl` without `--force`.

## The scratch folder

Before anything else, make one private folder for everything temporary. Make it **where you normally keep scratch files**: the scratchpad or temp directory your harness gives this session, if it gives one, and otherwise the system temp directory.

```sh
mktemp -d "<your scratch location>/langfuse-export.XXXXXX"     # if you have one
mktemp -d "${TMPDIR:-/tmp}/langfuse-export.XXXXXX"             # otherwise
```

Below it is called `<scratch>`. The keys file, a downloaded or patched copy of the script, the trial export and any log go there and nowhere else. Never put the keys file, or anything else temporary, in the user's home directory (no `~/.langfuse-export.env` or the like), in their project, or beside this skill. Step 7 deletes the folder.

## Asking the user

Ask with AskUserQuestion when available (one step's questions in one call, recommended option first), otherwise as a short numbered list in chat. Wait for the answers before acting.

## Step 1: Find where Langfuse runs

Ask two things, and always ask them, even when the project's env files suggest the answers:

- **Hosted or self-hosted**: Langfuse Cloud, or a Langfuse they run themselves.
- **The base URL**, in both cases: the address they open Langfuse at.
  - **Cloud** has a different base URL per region, and data and keys from one region don't exist in another. Offer the four from "Langfuse facts" as the choices: EU `https://cloud.langfuse.com`, US `https://us.cloud.langfuse.com`, Japan `https://jp.cloud.langfuse.com`, HIPAA `https://hipaa.cloud.langfuse.com`. The address bar shows which one they use.
  - **Self-hosted**: their own, such as `https://langfuse.example.com`. A deployment under a path keeps the path.

If the project's env files hold a `LANGFUSE_BASE_URL` or `LANGFUSE_HOST` value, offer it as the recommended choice. Don't guess a region from anything else, and don't try regions in turn to see which accepts the keys.

Pass the answer as `--base-url` on every script call.

Done when you hold the base URL and know whether it is Cloud or self-hosted.

## Step 2: Get the API keys

Langfuse's API takes API keys, a public and secret key pair, and nothing else. The user gives them to a form on their own machine. You get a file path.

1. **Start the form**, as a background task, because it runs until the form is saved:

   ```sh
   python3 <script> credentials --base-url <url> --dir <scratch>
   ```

   Its first line of output is JSON with the form's `url` and the `envFile` it will write, `<scratch>/.env`. It also opens the form in the user's browser. Without background tasks, start it with `> <scratch>/form.log 2>&1 &` and read that file.
2. **Tell the user what to do**, in these words or close to them, with the real URL:

   > A form for your Langfuse API keys has opened in your browser. If it hasn't, open `<url>`.
   >
   > In Langfuse, open your project's settings, go to **API Keys** and create a new API key. A read-only **Viewer** key is enough. In the dialog that shows the new key, under **Usage instructions**, choose **.env** and copy its content. Paste that into the form's **Paste .env** tab and press **Save keys**.
   >
   > If you have a public key and secret key from somewhere else, use the **Enter keys separately** tab instead.
   >
   > The keys go into a temporary file on your machine. I don't read it, and I delete it when the export is done.
3. **Wait for the command to end**, then read its last line of output.
   - `event: saved`: the keys are in `envFile`. `verified: true` means Langfuse accepted them, for the project in `projects`.
   - `event: timeout` (exit `1`): nobody saved the form. Ask whether to open it again or to stop.
   - If `baseUrl` differs from the Step 1 answer, it came with the keys, in Langfuse's own `.env` content, so it is the right one. Use it from here on and tell the user.
4. **Run `check`** with `--base-url <url> --env-file <scratch>/.env`. It must show `auth.ok: true`. Keep its output: Step 3 reads it.
5. **Confirm the project.** Tell the user the project and organization names from `auth.projects` and confirm that is the project to export: a key pair reaches one project, so several projects mean several runs, each with its own keys and output directory. If it is the wrong project, delete `<scratch>/.env` (the form won't overwrite it) and start the form again.

Two other ways to get keys, for when the form doesn't fit:

- **Keys already in the project.** Look by name only, without reading values: `grep -l '^\(export \)\?LANGFUSE_SECRET_KEY=' .env* 2>/dev/null`. If a file matches, offer it next to the form, and if the user picks it, pass it as `--env-file` and leave it as it is.
- **The user can't reach the form**, because their browser isn't on the machine you run on (SSH, a container, a cloud session). Stop the form, and ask them to create `<scratch>/.env` on your machine themselves, holding `LANGFUSE_PUBLIC_KEY=…` and `LANGFUSE_SECRET_KEY=…`, and to tell you when it's there.

Exit code `3` from `check` means the keys were refused. The usual causes are a base URL for another region or another instance, a public and secret key from different pairs, or a revoked key.

Done when `check` shows `auth.ok: true` for the project the user means.

## Step 3: Tell the user how far back the API can read

On Langfuse Cloud the plan sets a **data access window**: the API returns only the most recent days of data and leaves out everything older, without an error or any other sign. The Langfuse UI can go on showing those older traces, so a user who sees them there will expect them in the export. Settle this before a range is chosen, and say what you found in every case, in plain words.

Read `dataAccessDays` from the `check` output:

- **A number** (`30` or `90`): work out the cutoff date, today minus that many days, and tell the user:
  - their Langfuse plan lets the API read only the last that many days, so nothing that started before the cutoff date can be exported through the API
  - older traces are not deleted: Langfuse still stores them, and they may still appear in the Langfuse UI
  - a plan with a longer window makes them readable again (Hobby 30 days, Core 90 days, Pro and Enterprise 3 years), and the export can be rerun after an upgrade

  Then act on what they asked for:
  - **Their request reaches back past the cutoff** (a start date before it, "everything", or trace IDs older than it): ask whether to export what is readable, the last that many days, or to stop so they can change plan first. Don't run an export for a range that lies wholly before the cutoff: it can only return nothing.
  - **Their request fits inside the window**, or they haven't named a range yet: go on, and offer no range longer than the window in Step 4.
- **`null`** on Langfuse Cloud: no limit showed within the 90 days the script probes. Tell the user the API reads back at least 90 days, and that on Pro and Enterprise plans Langfuse documents a 3-year window, which matters only if they want data older than that.
- **`null`** on self-hosted: there is no data access window. Say so in one line.

Done when the user has been told the window, or that there is none, and, where their request reached past it, has chosen what to do.

## Step 4: Choose what to export

Ask, skipping anything the user's request or Step 3 already settled:

- **The time range**. Default: the last 7 days. For everything the API can read, use `--since <dataAccessDays>d` when Step 3 found a window and `--since ever` when it found none.
- **Any narrowing**: by user, session, trace name, tag or environment, or specific trace IDs.
- **Where to write it**: default `./langfuse-export`. This is the one thing the task leaves on disk. If that place is inside a git repository and `git check-ignore <dir>` doesn't match, say that the export could get committed and ask where to write it instead. Edit `.gitignore` only if they ask.

Done when you hold a range or trace IDs, and an output directory.

## Step 5: Export

1. **Trial run**, when the range is longer than a day: export the last hour into the scratch folder (`--since 1h --out <scratch>/trial`). It proves the credentials, the API choice and the output shape in a few requests. Zero traces in an hour is a fine result.
2. **Full run** with the user's range and filters: `--from` and `--to`, or `--since`.
   - On Langfuse Cloud's Hobby plan the script spends much of its time waiting on the rate limit. Let it.
   - For a large export, split the range into consecutive `--from`/`--to` windows, one output directory each. A window's end is exclusive, so adjacent windows don't overlap.
3. **Read `manifest.json`**, above all `warnings`:
   - **The plan hides older data**: the range reached past the data access window after all, so the export holds only what the API would return. Nothing in the script or its options can fetch the rest. Give the user the cutoff date from the warning and the Step 3 explanation. Zero traces with this warning means all the project's traces are older than the window, not that the project is empty.
   - **Metadata truncated**: the current API cuts metadata values at 200 characters unless their key is named. Rerun with the `--expand-metadata` list the warning gives.
   - **Partial traces**: traces with no root observation in the rows fetched. Widen `--pad` (default `1h`) when traces can run longer than that. With `--user-id`, `--session-id` or `--environment`, a filter matches observations one by one, so a trace whose observations don't all carry the value comes out in part: re-export those traces whole with `--trace-id`.
   - **Scores not exported**: the traces are complete without them. Handle the error as in "When the script fails", then rerun.
   - **No traces, and the other API also answers**: rerun with the `--api` value the warning names. This happens on a self-hosted v4 that still writes in legacy mode.

Done when the script exits `0` and every warning is either resolved or carried into the report.

## When the script fails

Read the `ERROR` line: it names the request and quotes the response.

- **Exit `2`**: a wrong or missing input. Fix the command.
- **Exit `3`**: credentials. Go back to Step 2.
- **Exit `5`**: the server can't be reached or keeps failing. Check the base URL, VPN and proxy. For a self-hosted instance with a private certificate authority, set `SSL_CERT_FILE` to its CA bundle. Don't turn certificate checking off.
- **Exit `4`, a Python traceback, or output that is plainly wrong**: the API differs from what the script expects, because Langfuse changed it or this instance runs a version the script hasn't met. Work through the cases below in order.

**1. Find the difference.** Fetch this instance's spec, `<base-url>/generated/api/openapi.yml`, and read the entry for the failing endpoint. Compare it with the request in the error and with the block of constants at the top of the script ("The Langfuse API surface"), where every path, parameter and limit lives.

**2. A simple breaking change: patch a copy.** Simple means the script's shape still fits: a path that moved or gained a version, a renamed or removed parameter, a new required parameter with an obvious value, a renamed response key, a lower page limit, a field group that was added or dropped. Copy the script into the scratch folder, change the copy, and run that. Leave the installed script alone: it is shared with other projects and replaced on update. Rerun the trial from Step 5 before the full range.

**3. Anything bigger: write your own.** When the endpoint is gone with no drop-in successor, pagination or auth works differently, patching twice hasn't fixed it, or the script or Python isn't available, write an exporter for this run against the spec, in the scratch folder, in whatever runtime the machine has. Keep to this skill's contract: `GET` requests only, credentials from the environment, bounded time range, the `traces.jsonl` and `manifest.json` shapes from "What it writes", waiting on `429` as `Retry-After` says, and following pagination until the API says there is no more.

**4. If that fails too, stop.** Report the errors, and name Langfuse's own exports as the way forward: the batch export button on the traces table in the UI, or the scheduled export to blob storage.

A patched or rewritten exporter goes into the report as text, the diff or the whole file, before Step 7 deletes it, so the fix can be sent upstream to https://github.com/moyai-gray/agent-observability-skills.

## Step 6: Check the export

Check the result without printing trace content:

- `wc -l <out>/traces.jsonl` equals `counts.traces` in the manifest.
- The first line parses and has the keys from "What it writes": list its keys, and the keys of its first observation, not their values.
- If the user can see a trace count for the same range and filters in the Langfuse UI, compare. A small difference at the edges of the range is normal: the UI's range and the script's may round differently. A large one, with the UI showing more, points to the plan's data access window: run `check` again and go back to Step 3.

## Step 7: Clean up

Run this however the skill ends: after a finished export, after a failure, and when the user stops partway.

1. **Stop the form** if its process is still running.
2. **Take what the report needs** out of the scratch folder first, as text in your reply: the diff of a patched script, or a rewritten exporter. Never the keys file.
3. **Delete the scratch folder**: `rm -rf <scratch>`, then confirm it is gone with `ls <scratch>`.
4. **Check the output directory** holds only `traces.jsonl` and `manifest.json`. An interrupted run can leave `.spool.sqlite*` or `traces.jsonl.partial` there: delete them. If no export was written, delete the directory you created for it.
5. **Undo anything else** you created or changed for this task outside those two places.

What stays is the export, where the user asked for it. If they don't want that kept either, they say so and you delete it too.

One thing outside the disk remains: the API key in Langfuse. If the user created it for this export, tell them they can delete it under API Keys in the project's settings.

## Step 8: Report

- the Langfuse instance (base URL, version), the project and organization, and how the keys were supplied (the form, or an env file of the project's)
- the range and filters, and the API used (`v4` or `legacy`)
- the data access window from Step 3: its length and cutoff date, or that there is none, and whether anything the user asked for fell outside it
- the counts: traces, observations, scores, partial traces
- the output directory and its two files, and whether git could pick it up
- every remaining warning, and what would resolve it
- whether the script ran as shipped, patched (with the diff) or rewritten (with the code), and why
- the cleanup: that the scratch folder and the keys file in it are deleted, what is left on disk (the export, and where), and that the Langfuse API key still exists until they delete it
- what the export doesn't hold: sessions as objects (group traces by `sessionId`), session-level scores, prompts, datasets, and the files behind media attachments
- anything skipped, and why
