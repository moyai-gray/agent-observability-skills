#!/usr/bin/env python3
"""Export traces from Langfuse (Cloud or self-hosted) through its public API.

Read-only: it sends GET requests only. Python 3.9+, standard library only.

    export_langfuse_traces.py credentials --base-url https://cloud.langfuse.com
    export_langfuse_traces.py check  --base-url https://cloud.langfuse.com --env-file <file>
    export_langfuse_traces.py export --base-url https://langfuse.example.com \
        --since 7d --out ./langfuse-export

Connection
    --base-url URL: the address Langfuse is opened at. Langfuse Cloud has one per
    region (https://cloud.langfuse.com, https://us.cloud.langfuse.com, ...).
    Without it, LANGFUSE_BASE_URL (or LANGFUSE_HOST) from the environment.

Credentials (never accepted as arguments, so they stay out of shell history)
    LANGFUSE_PUBLIC_KEY + LANGFUSE_SECRET_KEY, sent as HTTP Basic auth.
    Read from the environment, or from --env-file (which wins over the
    environment for the LANGFUSE_* names it sets). The "credentials" command
    gets them from the user without showing them to whoever runs this script:
    it serves a form on 127.0.0.1, writes what the user pastes there to a
    private .env file in a new temp folder, and prints that file's path.

Output (in --out)
    traces.jsonl   one JSON object per line, one line per trace: trace-level
                   fields plus "observations" and "scores" arrays
    manifest.json  what was exported: source, window, filters, counts, warnings

Exit codes
    0 ok   1 credentials: no form was saved in time
    2 bad arguments or configuration   3 credentials rejected
    4 the API answered in a way this script does not expect (it may have changed)
    5 network failure, or the server kept failing
"""
from __future__ import annotations

import argparse
import base64
import datetime as dt
import hmac
import html
import http.client
import http.server
import itertools
import json
import os
import re
import secrets
import socket
import sqlite3
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import webbrowser

SCRIPT_VERSION = "0.1.1"

# --- The Langfuse API surface ------------------------------------------------
# Everything Langfuse-specific that an API change could touch is named here.
# Each instance serves its own spec at <base-url>/generated/api/openapi.yml.

API_PREFIX = "/api/public"
EP_HEALTH = "/health"  # unauthenticated: {"status", "version"}
EP_PROJECTS = "/projects"  # {"data": [{"id", "name", "organization"}]}

# Current API ("v4"): Langfuse Cloud, and self-hosted v4 and later.
EP_OBSERVATIONS = "/v2/observations"  # cursor pages: {"data", "meta": {"cursor"?}}
OBS_FIELD_GROUPS = [
    "core", "basic", "time", "io", "metadata", "model", "usage", "prompt",
    "metrics", "trace_context",
]
OBS_PAGE_MAX = 1000
OBS_PAGE_DEFAULT = 500
EP_SCORES = "/v3/scores"  # cursor pages; traceId takes a comma-separated list
SCORE_FIELD_GROUPS = ["details", "subject", "annotation"]
SCORE_PAGE = 100
SCORE_TRACE_BATCH = 50
METADATA_TRUNCATED_AT = 200  # characters, unless the key is in expandMetadata
EARLIEST = "2020-01-01"  # --since ever: the API searches no further back than this

# Langfuse Cloud plans let the API read only recent data (the "data access window") and
# hide the rest without saying so: older rows are simply absent. The one visible sign is
# that a metrics query ending before the window fails with CLAMP_ERROR.
EP_METRICS = "/v2/metrics"
DATA_ACCESS_WINDOWS = [30, 90]  # days: Hobby, Core. Longer windows are not probed
CLAMP_ERROR = "fromTimestamp must be before toTimestamp"

# Legacy API: self-hosted v3, and v4 running in "legacy" or "dual" write mode.
EP_TRACES_LEGACY = "/traces"  # page/limit: {"data", "meta": {"totalPages"}}
LEGACY_PAGE = 50

USER_AGENT = "langfuse-trace-export/" + SCRIPT_VERSION
UTC = dt.timezone.utc


# --- Errors --------------------------------------------------------------------

class ExportError(Exception):
    code = 1
    kind = "error"


class ConfigError(ExportError):
    code = 2
    kind = "config"


class AuthError(ExportError):
    code = 3
    kind = "auth"


class ContractError(ExportError):
    """The API answered, but not the way this script expects."""
    code = 4
    kind = "contract"

    def __init__(self, message, status=None, shrinkable=False):
        super().__init__(message)
        self.status = status
        self.shrinkable = shrinkable


class NetworkError(ExportError):
    code = 5
    kind = "network"

    def __init__(self, message, shrinkable=False):
        super().__init__(message)
        self.shrinkable = shrinkable


def log(message):
    print(message, file=sys.stderr, flush=True)


# --- Time ----------------------------------------------------------------------

def parse_time(value):
    """Parse an ISO 8601 date or datetime; a value without an offset is UTC."""
    text = str(value).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text += "T00:00:00"
    text = re.sub(r"[zZ]$", "+00:00", text)
    text = re.sub(r"\.(\d+)", lambda m: "." + (m.group(1) + "000000")[:6], text)
    parsed = dt.datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def try_parse_time(value):
    try:
        return parse_time(value)
    except (TypeError, ValueError):
        return None


def format_time(value):
    return value.strftime("%Y-%m-%dT%H:%M:%S.") + "%03dZ" % (value.microsecond // 1000)


def parse_duration(value):
    match = re.fullmatch(r"(\d+)([mhdw])", str(value).strip().lower())
    if not match:
        raise ConfigError("not a duration: %r (use forms like 30m, 24h, 7d, 2w)" % (value,))
    unit = {"m": "minutes", "h": "hours", "d": "days", "w": "weeks"}[match.group(2)]
    return dt.timedelta(**{unit: int(match.group(1))})


# --- Configuration ---------------------------------------------------------------

def read_env_file(path):
    try:
        with open(path, encoding="utf-8") as handle:
            return parse_env_text(handle.read())
    except OSError as error:
        raise ConfigError("cannot read --env-file %s: %s" % (path, error))


def parse_env_text(text):
    """The LANGFUSE_* settings in dotenv text. Other names are dropped."""
    values = {}
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, value = line.split("=", 1)
        key, value = key.strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        else:
            value = value.split(" #", 1)[0].strip()
        if key.startswith("LANGFUSE_"):
            values[key] = value
    return values


def normalize_base_url(url):
    url = url.strip().rstrip("/")
    if url.endswith(API_PREFIX):
        url = url[: -len(API_PREFIX)]
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError("base URL must look like https://host[:port][/path], got %r" % url)
    return url


def resolve_config(args):
    env = dict(os.environ)
    if args.env_file:
        env.update(read_env_file(args.env_file))
    base_url = args.base_url or env.get("LANGFUSE_BASE_URL") or env.get("LANGFUSE_HOST")
    if not base_url:
        raise ConfigError("no base URL: pass --base-url, or set LANGFUSE_BASE_URL")
    base_url = normalize_base_url(base_url)

    public_key, secret_key = env.get("LANGFUSE_PUBLIC_KEY"), env.get("LANGFUSE_SECRET_KEY")
    if public_key and secret_key:
        pair = ("%s:%s" % (public_key, secret_key)).encode("utf-8")
        header = "Basic " + base64.b64encode(pair).decode("ascii")
    elif public_key or secret_key:
        raise ConfigError("set both LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY")
    else:
        header = None

    host = urllib.parse.urlsplit(base_url).hostname or ""
    if header and base_url.startswith("http://") and host not in ("localhost", "127.0.0.1", "::1"):
        log("WARNING: sending credentials over plain http to %s" % host)
    return base_url, header


# --- HTTP ------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # urllib would resend the Authorization header to wherever a redirect points.
    def redirect_request(self, *args, **kwargs):
        return None


class Client:
    def __init__(self, base_url, auth_header, timeout=90, retries=4):
        self.base_url = base_url
        self.auth_header = auth_header
        self.timeout = timeout
        self.retries = retries
        self.requests = 0
        self._opener = urllib.request.build_opener(_NoRedirect)

    def url(self, path, params=None, api=True):
        url = self.base_url + (API_PREFIX if api else "") + path
        if params:
            clean = {k: v for k, v in params.items() if v is not None and v != []}
            url += "?" + urllib.parse.urlencode(clean, doseq=True)
        return url

    def raw(self, url, auth=True):
        """One GET. Returns (status, headers, text) for any HTTP status."""
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if auth and self.auth_header:
            headers["Authorization"] = self.auth_header
        request = urllib.request.Request(url, headers=headers, method="GET")
        self.requests += 1
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                return response.status, response.headers, response.read().decode("utf-8", "replace")
        except urllib.error.HTTPError as error:
            return error.code, error.headers, error.read().decode("utf-8", "replace")
        except (OSError, http.client.HTTPException) as error:  # URLError is an OSError
            reason = getattr(error, "reason", None) or error
            timed_out = isinstance(error, (TimeoutError, socket.timeout)) or isinstance(
                reason, (TimeoutError, socket.timeout))
            raise NetworkError("GET %s failed: %s" % (url, reason), shrinkable=timed_out)

    def get_json(self, path, params=None):
        url = self.url(path, params)
        rate_waits = failures = 0
        while True:
            try:
                status, headers, text = self.raw(url)
            except NetworkError:
                failures += 1
                if failures > self.retries:
                    raise
                time.sleep(min(2 ** failures, 30))
                continue
            if status == 200:
                try:
                    return json.loads(text)
                except ValueError:
                    raise ContractError("GET %s -> 200 but the body is not JSON: %s" % (url, text[:300]), 200)
            if status == 429:
                rate_waits += 1
                if rate_waits > 30:
                    raise NetworkError("GET %s -> still rate limited after %d waits" % (url, rate_waits - 1))
                wait = _retry_after(headers)
                log("rate limited, waiting %ds" % wait)
                time.sleep(wait)
                continue
            if status >= 500:
                failures += 1
                if failures > self.retries:
                    raise NetworkError("GET %s -> %d: %s" % (url, status, text[:500]), shrinkable=True)
                time.sleep(min(2 ** failures, 30))
                continue
            if status in (401, 403):
                raise AuthError("GET %s -> %d: %s" % (url, status, text[:500]))
            if 300 <= status < 400:
                raise ContractError(
                    "GET %s -> %d redirect to %s: use the final URL as the base URL"
                    % (url, status, headers.get("Location")), status)
            too_big = status == 413 or (
                status in (400, 422) and re.search(r"limit|too large|size", text, re.I) is not None)
            raise ContractError("GET %s -> %d: %s" % (url, status, text[:500]), status, shrinkable=too_big)


def _retry_after(headers):
    try:
        return max(1, min(int(float(headers.get("Retry-After", ""))), 300))
    except (TypeError, ValueError):
        return 15


def cursor_pages(client, path, params, limit, what):
    """Yield each page's "data" list, following meta.cursor until it is absent."""
    cursor = None
    while True:
        query = dict(params, limit=limit)
        if cursor:
            query["cursor"] = cursor
        try:
            body = client.get_json(path, query)
        except (ContractError, NetworkError) as error:
            if error.shrinkable and limit > 1:
                limit = max(1, limit // 2)
                log("%s: page failed (%s); retrying with limit=%d" % (what, str(error)[:160], limit))
                continue
            raise
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            raise ContractError("GET %s: expected {\"data\": [...]}, got %s" % (path, json.dumps(body)[:300]))
        yield data
        meta = body.get("meta")
        following = meta.get("cursor") if isinstance(meta, dict) else None
        if not following:
            return
        if following == cursor:
            raise ContractError("GET %s: the cursor did not advance" % path)
        cursor = following


# --- Discovery -------------------------------------------------------------------

def get_health(client):
    try:
        status, _, text = client.raw(client.url(EP_HEALTH), auth=False)
        body = json.loads(text)
    except (NetworkError, ValueError):
        return None
    if status != 200 or not isinstance(body, dict):
        return None
    return {"status": body.get("status"), "version": body.get("version")}


def get_projects(client):
    body = client.get_json(EP_PROJECTS)
    data = body.get("data") if isinstance(body, dict) else None
    if not isinstance(data, list):
        raise ContractError("GET %s: expected {\"data\": [...]}, got %s" % (EP_PROJECTS, json.dumps(body)[:300]))
    return [{"id": p.get("id"), "name": p.get("name"), "organization": p.get("organization")}
            for p in data if isinstance(p, dict)]


def probe(client, path, params):
    try:
        body = client.get_json(path, params)
    except AuthError:
        raise
    except ExportError:
        return False
    return isinstance(body, dict) and isinstance(body.get("data"), list)


def probe_apis(client):
    recent = format_time(dt.datetime.now(UTC) - dt.timedelta(hours=1))
    return {
        "v4": probe(client, EP_OBSERVATIONS, {"limit": 1, "fromStartTime": recent}),
        "legacy": probe(client, EP_TRACES_LEGACY, {"limit": 1, "page": 1}),
    }


def data_access_days(client, window_start=None):
    """Days of data the plan lets the API read, or None when no limit shows.

    Probes only the limits that would cut into a range starting at window_start.
    """
    now = dt.datetime.now(UTC)
    for days in DATA_ACCESS_WINDOWS:
        end = now - dt.timedelta(days=days + 1)
        if window_start and window_start > end:
            return None
        query = {"view": "observations", "metrics": [{"measure": "count", "aggregation": "count"}],
                 "fromTimestamp": format_time(end - dt.timedelta(days=1)), "toTimestamp": format_time(end)}
        try:
            status, _, text = client.raw(client.url(EP_METRICS, {"query": json.dumps(query)}))
        except NetworkError:
            return None
        if status == 400 and CLAMP_ERROR in text:
            return days
        if status != 200:
            return None
    return None


def pick_api(apis, version):
    major = re.match(r"\d+", version or "")
    order = ["legacy", "v4"] if major and int(major.group()) < 4 else ["v4", "legacy"]
    for name in order:
        if apis.get(name):
            return name
    return None


# --- Export: current API (observations, grouped into traces) ------------------------

class Spool:
    """Observations arrive newest-first across all traces; SQLite groups them on disk."""

    def __init__(self, path):
        self.path = path
        if os.path.exists(path):
            os.remove(path)
        self.db = sqlite3.connect(path)
        self.db.executescript(
            "CREATE TABLE obs (trace_id TEXT, id TEXT, start_time TEXT, is_root INTEGER, body TEXT,"
            " PRIMARY KEY (trace_id, id));"
            "CREATE TABLE score (trace_id TEXT, id TEXT, body TEXT, PRIMARY KEY (trace_id, id));"
            "CREATE TABLE keep (trace_id TEXT PRIMARY KEY, ts TEXT, partial INTEGER);"
        )

    def add_observations(self, rows):
        skipped = 0
        batch = []
        for row in rows:
            if not isinstance(row, dict) or not row.get("traceId") or not row.get("id"):
                skipped += 1
                continue
            batch.append((row["traceId"], row["id"], row.get("startTime") or "",
                          0 if row.get("parentObservationId") else 1, json.dumps(row)))
        self.db.executemany("INSERT OR REPLACE INTO obs VALUES (?, ?, ?, ?, ?)", batch)
        self.db.commit()
        return len(batch), skipped

    def close(self):
        self.db.close()
        for suffix in ("", "-journal", "-wal", "-shm"):
            if os.path.exists(self.path + suffix):
                os.remove(self.path + suffix)


def score_trace_id(score):
    subject = score.get("subject")
    if not isinstance(subject, dict):
        return score.get("traceId")
    return subject.get("traceId") or (subject.get("id") if subject.get("kind") == "trace" else None)


def build_trace(trace_id, observations, scores, partial):
    """Derive the trace-level fields that the current API no longer returns."""
    root = observations[0]  # sorted root first, then by start time

    def first(key):
        return next((o[key] for o in observations if o.get(key) not in (None, "", [])), None)

    cost = [o["totalCost"] for o in observations if isinstance(o.get("totalCost"), (int, float))]
    starts = [t for t in (try_parse_time(o.get("startTime")) for o in observations) if t]
    ends = [t for t in (try_parse_time(o.get("endTime")) for o in observations) if t]
    return {
        "id": trace_id,
        "api": "v4",
        "timestamp": root.get("startTime"),
        "name": first("traceName") or (None if partial else root.get("name")),
        "userId": first("userId"),
        "sessionId": first("sessionId"),
        "environment": first("environment"),
        "release": first("release"),
        "version": first("version"),
        "tags": first("tags") or [],
        "input": None if partial else root.get("input"),
        "output": None if partial else root.get("output"),
        "metadata": None if partial else root.get("metadata"),
        "totalCost": sum(cost) if cost else None,
        "latency": (max(ends) - min(starts)).total_seconds() if starts and ends else None,
        "partial": partial,
        "observations": observations,
        "scores": scores,
    }


def export_v4(client, args, window, out_file, warnings):
    spool = Spool(os.path.join(args.out, ".spool.sqlite"))
    try:
        return _export_v4(client, args, window, out_file, warnings, spool)
    finally:
        spool.close()


def _export_v4(client, args, window, out_file, warnings, spool):
    base = {"fields": ",".join(OBS_FIELD_GROUPS), "expandMetadata": args.expand_metadata,
            "userId": args.user_id, "sessionId": args.session_id, "environment": args.environment}
    conditions = []
    if args.trace_name:
        conditions.append({"type": "string", "column": "traceName", "operator": "=", "value": args.trace_name})
    if args.tag:
        conditions.append({"type": "arrayOptions", "column": "traceTags", "operator": "all of", "value": args.tag})
    if conditions:
        base["filter"] = json.dumps(conditions)

    if args.trace_id:
        queries = [dict(base, traceId=trace_id) for trace_id in args.trace_id]
    else:
        # Fetch a margin on both sides so traces that straddle the window come out whole.
        queries = [dict(base, fromStartTime=format_time(window[0] - args.pad),
                        toStartTime=format_time(window[1] + args.pad))]
    fetched = skipped = 0
    for query in queries:
        for page in cursor_pages(client, EP_OBSERVATIONS, query, args.page_size, "observations"):
            added, bad = spool.add_observations(page)
            fetched, skipped = fetched + added, skipped + bad
            log("observations fetched: %d" % fetched)
    if skipped:
        warnings.append("%d observation rows had no id or traceId and were skipped" % skipped)

    # A trace belongs to the window when its root (else its earliest) observation starts inside it.
    db = spool.db
    rows = db.execute(
        "SELECT trace_id, MIN(CASE WHEN is_root = 1 THEN start_time END), MIN(start_time) FROM obs GROUP BY trace_id"
    ).fetchall()
    keep = []
    for trace_id, root_start, first_start in rows:
        started = try_parse_time(root_start or first_start)
        if window and not args.trace_id and started and not (window[0] <= started < window[1]):
            continue
        keep.append((trace_id, root_start or first_start, 0 if root_start else 1))
    db.executemany("INSERT INTO keep VALUES (?, ?, ?)", keep)
    db.commit()

    score_count = 0
    if not args.no_scores and keep:
        try:
            score_count = fetch_scores(client, db, [row[0] for row in keep])
        except (ContractError, NetworkError) as error:
            warnings.append("scores were not exported: %s" % str(error)[:400])

    counts = {"traces": 0, "observations": 0, "scores": 0, "partialTraces": 0}
    truncated_keys = set()
    cursor = db.execute(
        "SELECT o.trace_id, k.partial, o.body FROM obs o JOIN keep k ON k.trace_id = o.trace_id"
        " ORDER BY k.ts, o.trace_id, o.is_root DESC, o.start_time, o.id"
    )
    for trace_id, group in itertools.groupby(cursor, key=lambda row: row[0]):
        group = list(group)
        partial = bool(group[0][1])
        observations = [json.loads(row[2]) for row in group]
        scores = [json.loads(row[0]) for row in
                  db.execute("SELECT body FROM score WHERE trace_id = ? ORDER BY id", (trace_id,))]
        for observation in observations:
            metadata = observation.get("metadata")
            if isinstance(metadata, dict):
                truncated_keys.update(k for k, v in metadata.items()
                                      if isinstance(v, str) and len(v) >= METADATA_TRUNCATED_AT)
        out_file.write(json.dumps(build_trace(trace_id, observations, scores, partial)) + "\n")
        counts["traces"] += 1
        counts["observations"] += len(observations)
        counts["scores"] += len(scores)
        counts["partialTraces"] += partial
    if score_count != counts["scores"]:
        warnings.append("%d fetched scores matched no exported trace" % (score_count - counts["scores"]))
    truncated_keys -= set((args.expand_metadata or "").split(","))
    if truncated_keys:
        warnings.append(
            "metadata values of %d+ characters are truncated unless their key is named: rerun with "
            "--expand-metadata %s" % (METADATA_TRUNCATED_AT, ",".join(sorted(truncated_keys)[:50])))
    if counts["partialTraces"]:
        warnings.append(
            "%d traces have no root observation in the fetched range (\"partial\": true): they may "
            "start before the window (widen --pad), match a filter only in part, or have a root "
            "that was never ingested" % counts["partialTraces"])
    return counts


def fetch_scores(client, db, trace_ids):
    total = 0
    for start in range(0, len(trace_ids), SCORE_TRACE_BATCH):
        batch = trace_ids[start:start + SCORE_TRACE_BATCH]
        params = {"traceId": ",".join(batch), "fields": ",".join(SCORE_FIELD_GROUPS)}
        for page in cursor_pages(client, EP_SCORES, params, SCORE_PAGE, "scores"):
            rows = [(score_trace_id(s), s.get("id"), json.dumps(s)) for s in page if isinstance(s, dict)]
            rows = [row for row in rows if row[0] and row[1]]
            db.executemany("INSERT OR REPLACE INTO score VALUES (?, ?, ?)", rows)
            total += len(rows)
        db.commit()
        log("scores fetched: %d" % total)
    return db.execute("SELECT COUNT(*) FROM score").fetchone()[0]


# --- Export: legacy API (trace list, then each trace in full) -----------------------

def export_legacy(client, args, window, out_file, warnings):
    counts = {"traces": 0, "observations": 0, "scores": 0, "partialTraces": 0}

    def write(trace_id):
        path = EP_TRACES_LEGACY + "/" + urllib.parse.quote(str(trace_id), safe="")
        try:
            trace = client.get_json(path)
        except ContractError as error:
            if error.status != 404:
                raise
            warnings.append("trace %s was listed but is gone (404)" % trace_id)
            return
        if not isinstance(trace, dict):
            raise ContractError("GET %s: expected a trace object, got %s" % (path, json.dumps(trace)[:300]))
        trace = dict(trace, api="legacy")
        trace.setdefault("id", trace_id)
        out_file.write(json.dumps(trace) + "\n")
        counts["traces"] += 1
        counts["observations"] += len(trace.get("observations") or [])
        counts["scores"] += len(trace.get("scores") or [])
        if counts["traces"] % 25 == 0:
            log("traces fetched: %d" % counts["traces"])

    if args.trace_id:
        for trace_id in args.trace_id:
            write(trace_id)
        return counts

    params = {"limit": LEGACY_PAGE, "fromTimestamp": format_time(window[0]),
              "toTimestamp": format_time(window[1]), "userId": args.user_id,
              "sessionId": args.session_id, "name": args.trace_name, "tags": args.tag,
              "environment": args.environment}
    seen = set()
    page = 1
    while True:
        body = client.get_json(EP_TRACES_LEGACY, dict(params, page=page))
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list):
            raise ContractError("GET %s: expected {\"data\": [...]}, got %s" % (EP_TRACES_LEGACY, json.dumps(body)[:300]))
        for item in data:
            trace_id = item.get("id") if isinstance(item, dict) else None
            if trace_id and trace_id not in seen:
                seen.add(trace_id)
                write(trace_id)
        meta = body.get("meta") if isinstance(body.get("meta"), dict) else {}
        total_pages = meta.get("totalPages")
        if not data or (isinstance(total_pages, int) and page >= total_pages):
            return counts
        page += 1


# --- Credentials form ---------------------------------------------------------------
# A page on 127.0.0.1 where the user pastes their keys. The keys go from the browser
# into a private file. Nothing this command prints contains them.

FORM_PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Langfuse API keys</title>
<style>
  :root { color-scheme: light dark; --line: #8884; --accent: #2563eb; --bad: #b91c1c; --ok: #15803d; }
  body { font: 16px/1.5 system-ui, sans-serif; max-width: 42rem; margin: 3rem auto; padding: 0 1.25rem; }
  h1 { font-size: 1.4rem; margin: 0 0 .25rem; }
  ol { padding-left: 1.25rem; }
  li { margin: .3rem 0; }
  code { font: .9em ui-monospace, monospace; background: #8882; padding: .1em .3em; border-radius: 4px; }
  .note { opacity: .75; font-size: .875rem; }
  .error { border: 1px solid var(--bad); color: var(--bad); padding: .6rem .8rem; border-radius: 6px; }
  .done { border: 1px solid var(--ok); padding: .6rem .8rem; border-radius: 6px; }
  .tab { position: absolute; opacity: 0; }
  .tab + label { display: inline-block; padding: .45rem .9rem; border: 1px solid var(--line);
    border-bottom: 0; border-radius: 6px 6px 0 0; cursor: pointer; opacity: .7; }
  .tab:checked + label { opacity: 1; font-weight: 600; border-top: 2px solid var(--accent); }
  .tab:focus-visible + label { outline: 2px solid var(--accent); }
  .panel { display: none; border: 1px solid var(--line); border-radius: 0 6px 6px 6px; padding: 1rem; }
  #tab-env:checked ~ #panel-env, #tab-keys:checked ~ #panel-keys { display: block; }
  label.field { display: block; margin: .6rem 0 .2rem; font-weight: 600; }
  textarea, input[type=text], input[type=password] { width: 100%; box-sizing: border-box; padding: .5rem;
    font: .9rem ui-monospace, monospace; border: 1px solid var(--line); border-radius: 6px; }
  button { margin-top: 1rem; padding: .6rem 1.2rem; font: inherit; font-weight: 600; color: #fff;
    background: var(--accent); border: 0; border-radius: 6px; cursor: pointer; }
</style>
</head>
<body>
<h1>Langfuse API keys</h1>
<p>For the trace export your coding agent is running.</p>
__ERROR__
<ol>
  <li>In Langfuse, open your project's settings, go to <b>API Keys</b> and create a new API key.
      A read-only (<b>Viewer</b>) key is enough.</li>
  <li>In the dialog that shows the new key, under <b>Usage instructions</b>, choose <b>.env</b>
      and copy its content. Langfuse shows the secret key only this once.</li>
  <li>Paste it below and save.</li>
</ol>
<form method="post" action="" autocomplete="off">
  <input class="tab" type="radio" name="mode" id="tab-env" value="env" checked>
  <label for="tab-env">Paste .env</label>
  <input class="tab" type="radio" name="mode" id="tab-keys" value="keys">
  <label for="tab-keys">Enter keys separately</label>
  <div class="panel" id="panel-env">
    <label class="field" for="env">The <code>.env</code> content from Usage instructions</label>
    <textarea id="env" name="env" rows="5" spellcheck="false" autocomplete="off"
      placeholder='LANGFUSE_SECRET_KEY="sk-lf-..."&#10;LANGFUSE_PUBLIC_KEY="pk-lf-..."&#10;LANGFUSE_BASE_URL="https://cloud.langfuse.com"'></textarea>
    <p class="note">Only the <code>LANGFUSE_</code> lines are kept.</p>
  </div>
  <div class="panel" id="panel-keys">
    <label class="field" for="public_key">Public key</label>
    <input type="text" id="public_key" name="public_key" placeholder="pk-lf-..." spellcheck="false" autocomplete="off">
    <label class="field" for="secret_key">Secret key</label>
    <input type="password" id="secret_key" name="secret_key" placeholder="sk-lf-..." autocomplete="off">
    <label class="field" for="base_url">Base URL</label>
    <input type="text" id="base_url" name="base_url" value="__BASE_URL__" spellcheck="false" autocomplete="off"
      placeholder="https://cloud.langfuse.com">
  </div>
  <button type="submit">Save keys</button>
</form>
<p class="note">This page is served from your own computer and goes away once the keys are saved.
They are written to <code>__ENV_FILE__</code>, readable only by you. The agent is given that
path and the names of the settings in the file, not the keys, and deletes the file when the
export is finished.</p>
</body>
</html>
"""

DONE_PAGE = """<!doctype html>
<html lang="en"><head><meta charset="utf-8"><title>Langfuse API keys saved</title>
<style>:root { color-scheme: light dark; } body { font: 16px/1.5 system-ui, sans-serif; max-width: 42rem;
margin: 3rem auto; padding: 0 1.25rem; } .done { border: 1px solid #15803d; padding: .6rem .8rem; border-radius: 6px; }
</style></head><body><h1>Keys saved</h1><p class="done">__MESSAGE__</p>
<p>You can close this tab and go back to your agent.</p></body></html>
"""

FORM_BODY_MAX = 64 * 1024


def read_form_values(fields, default_base_url):
    """Turn a submitted form into the LANGFUSE_* values to save, or raise ConfigError."""
    def field(name):
        return (fields.get(name) or [""])[0].strip()

    if field("mode") == "keys":
        values = {"LANGFUSE_PUBLIC_KEY": field("public_key"), "LANGFUSE_SECRET_KEY": field("secret_key"),
                  "LANGFUSE_BASE_URL": field("base_url")}
    else:
        values = parse_env_text(field("env"))
        if not values.get("LANGFUSE_BASE_URL") and values.get("LANGFUSE_HOST"):
            values["LANGFUSE_BASE_URL"] = values["LANGFUSE_HOST"]
    public_key, secret_key = values.get("LANGFUSE_PUBLIC_KEY", ""), values.get("LANGFUSE_SECRET_KEY", "")
    missing = [name for name, value in (("LANGFUSE_PUBLIC_KEY", public_key), ("LANGFUSE_SECRET_KEY", secret_key))
               if not value]
    if missing:
        raise ConfigError("Missing %s. Both the public key and the secret key are needed." % " and ".join(missing))
    if public_key.startswith("sk-") or secret_key.startswith("pk-"):
        raise ConfigError("The public key (pk-lf-...) and the secret key (sk-lf-...) look swapped.")
    if re.search(r"[\s'\"#]", public_key + secret_key):
        raise ConfigError("A key contains a space, quote or # character, so it was not copied whole.")
    base_url = values.get("LANGFUSE_BASE_URL") or default_base_url
    saved = {"LANGFUSE_PUBLIC_KEY": public_key, "LANGFUSE_SECRET_KEY": secret_key}
    if base_url:
        try:
            saved["LANGFUSE_BASE_URL"] = normalize_base_url(base_url)
        except ConfigError:
            raise ConfigError("The base URL must look like https://cloud.langfuse.com.")
    return saved


def command_credentials(args):
    default_base_url = normalize_base_url(args.base_url) if args.base_url else None
    env_dir = args.dir or tempfile.mkdtemp(prefix="langfuse-export-")
    os.makedirs(env_dir, mode=0o700, exist_ok=True)
    env_path = os.path.join(env_dir, ".env")
    if os.path.exists(env_path):
        raise ConfigError("%s already exists: choose another --dir" % env_path)
    token = secrets.token_urlsafe(24)
    state = {"result": None}

    class Handler(http.server.BaseHTTPRequestHandler):
        timeout = 10

        def log_message(self, *args_):
            pass

        def page(self, status, body):
            payload = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            # Not "no-referrer": under that policy browsers send "Origin: null" with the
            # form, and allowed() would refuse the user's own save.
            self.send_header("Referrer-Policy", "same-origin")
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("Content-Security-Policy",
                             "default-src 'none'; style-src 'unsafe-inline'; form-action 'self'")
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(payload)
            self.wfile.flush()

        def form(self, error=None):
            block = '<p class="error">%s</p>' % html.escape(error) if error else ""
            self.page(200, FORM_PAGE.replace("__ERROR__", block)
                      .replace("__BASE_URL__", html.escape(default_base_url or "", quote=True))
                      .replace("__ENV_FILE__", html.escape(env_path)))

        def allowed(self):
            # Only this machine's browser, on the address printed at start, may talk to the form.
            port = self.server.server_port
            hosts = ("127.0.0.1:%d" % port, "localhost:%d" % port)
            origin = self.headers.get("Origin")
            if self.headers.get("Host") not in hosts or (origin and origin not in ["http://" + h for h in hosts]):
                self.page(403, "<p>Forbidden</p>")
                return False
            prefix = "/%s/" % token
            if not hmac.compare_digest(self.path.split("?")[0].encode(), prefix.encode()):
                self.page(404, "<p>Not found</p>")
                return False
            return True

        def do_GET(self):
            if self.allowed():
                self.form()

        def do_POST(self):
            if not self.allowed() or state["result"]:
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = -1
            if not 0 <= length <= FORM_BODY_MAX:
                return self.page(413, "<p>Too large</p>")
            fields = urllib.parse.parse_qs(self.rfile.read(length).decode("utf-8", "replace"), keep_blank_values=True)
            try:
                saved = read_form_values(fields, default_base_url)
            except ConfigError as error:
                return self.form(str(error))

            base_url = saved.get("LANGFUSE_BASE_URL")
            verified, projects, note = None, [], None
            if base_url:
                pair = ("%s:%s" % (saved["LANGFUSE_PUBLIC_KEY"], saved["LANGFUSE_SECRET_KEY"])).encode("utf-8")
                client = Client(base_url, "Basic " + base64.b64encode(pair).decode("ascii"), timeout=20, retries=1)
                try:
                    projects, verified = get_projects(client), True
                except AuthError:
                    return self.form(
                        "Langfuse at %s refused these keys. Check that both keys come from the same key "
                        "pair, and that the base URL is the one you open Langfuse at." % base_url)
                except ExportError as error:
                    verified, note = False, "could not check the keys against %s: %s" % (base_url, str(error)[:200])

            descriptor = os.open(env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                for name in sorted(saved):
                    handle.write("%s=%s\n" % (name, saved[name]))
            names = ", ".join(p.get("name") or "?" for p in projects)
            message = ("Langfuse accepted them: project %s." % names if verified
                       else "They have not been checked against Langfuse yet; your agent does that next.")
            self.page(200, DONE_PAGE.replace("__MESSAGE__", html.escape(message)))
            state["result"] = {"event": "saved", "envFile": env_path, "names": sorted(saved),
                               "baseUrl": base_url, "verified": verified, "projects": projects, "note": note}

    server = http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    server.timeout = 0.5
    url = "http://127.0.0.1:%d/%s/" % (server.server_port, token)
    print(json.dumps({"event": "listening", "url": url, "envFile": env_path, "waitSeconds": args.wait}), flush=True)
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:  # no browser on this machine: the URL above still works
            pass
    deadline = time.monotonic() + args.wait
    try:
        while state["result"] is None and time.monotonic() < deadline:
            server.handle_request()
        time.sleep(0.3)  # let the last page reach the browser
    finally:
        server.server_close()
    if state["result"] is None:
        if not args.dir and not os.listdir(env_dir):
            os.rmdir(env_dir)
        print(json.dumps({"event": "timeout", "envFile": None}), flush=True)
        return 1
    print(json.dumps(state["result"]), flush=True)
    return 0


# --- Commands --------------------------------------------------------------------

def command_check(args):
    base_url, header = resolve_config(args)
    client = Client(base_url, header, timeout=args.timeout)
    result = {"baseUrl": base_url, "health": get_health(client), "auth": {"ok": None}}
    failure = None
    if header:
        try:
            result["auth"]["projects"] = get_projects(client)
            result["auth"]["ok"] = True
            result["apis"] = probe_apis(client)
            result["recommendedApi"] = pick_api(result["apis"], (result["health"] or {}).get("version"))
            result["dataAccessDays"] = data_access_days(client) if result["apis"]["v4"] else None
        except AuthError as error:
            result["auth"]["ok"] = False
            failure = error
    print(json.dumps(result, indent=2))
    if failure:
        raise failure
    return 0


def command_export(args):
    base_url, header = resolve_config(args)
    if not header:
        raise ConfigError("no credentials: set LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY "
                          "in the environment or in --env-file")
    if not 1 <= args.page_size <= OBS_PAGE_MAX:
        raise ConfigError("--page-size must be between 1 and %d" % OBS_PAGE_MAX)
    args.pad = parse_duration(args.pad)

    now = dt.datetime.now(UTC)
    window = None
    if not args.trace_id:
        try:
            end = parse_time(args.to) if args.to else now
            if args.since and args.from_:
                raise ConfigError("pass --from or --since, not both")
            if args.from_:
                start = parse_time(args.from_)
            elif (args.since or "").strip().lower() == "ever":
                start = parse_time(EARLIEST)
            else:
                start = end - parse_duration(args.since or "7d")
        except ValueError as error:
            raise ConfigError("not an ISO 8601 date or datetime: %s" % error)
        if start >= end:
            raise ConfigError("the window is empty: --from %s is not before --to %s"
                              % (format_time(start), format_time(end)))
        window = (start, end)

    traces_path = os.path.join(args.out, "traces.jsonl")
    if os.path.exists(traces_path) and not args.force:
        raise ConfigError("%s already exists: choose another --out, or pass --force to overwrite" % traces_path)
    os.makedirs(args.out, mode=0o700, exist_ok=True)

    client = Client(base_url, header, timeout=args.timeout)
    health = get_health(client)
    version = (health or {}).get("version")
    warnings = []
    try:
        projects = get_projects(client)
    except ContractError as error:
        projects = []
        warnings.append("could not read the project: %s" % str(error)[:300])

    api, other_api_works = args.api, None
    if api == "auto":
        apis = probe_apis(client)
        api = pick_api(apis, version)
        if not api:
            raise ContractError(
                "neither GET %s nor GET %s answered as expected on %s (Langfuse %s)"
                % (EP_OBSERVATIONS, EP_TRACES_LEGACY, base_url, version or "version unknown"))
        other_api_works = apis["legacy" if api == "v4" else "v4"]
    log("exporting from %s (Langfuse %s) with the %s API" % (base_url, version or "version unknown", api))

    access_days = data_access_days(client, window[0] if window else None) if api == "v4" else None
    if access_days:
        floor = now - dt.timedelta(days=access_days)
        if not window or window[0] < floor:
            warnings.append(
                "this Langfuse plan lets the API read only the last %d days: anything that started "
                "before %s is missing from this export, though Langfuse still stores it. A plan "
                "with a longer data access window makes it readable" % (access_days, format_time(floor)))

    partial_path = traces_path + ".partial"
    descriptor = os.open(partial_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as out_file:
            exporter = export_v4 if api == "v4" else export_legacy
            counts = exporter(client, args, window, out_file, warnings)
        os.replace(partial_path, traces_path)
    finally:
        if os.path.exists(partial_path):
            os.remove(partial_path)

    if counts["traces"] == 0 and other_api_works:
        warnings.append(
            "no traces found with the %s API, and the other API also answers on this instance: "
            "rerun with --api %s" % (api, "legacy" if api == "v4" else "v4"))
    filters = {"userId": args.user_id, "sessionId": args.session_id, "traceName": args.trace_name,
               "tags": args.tag, "environment": args.environment, "traceIds": args.trace_id}
    manifest = {
        "tool": "export_langfuse_traces.py",
        "toolVersion": SCRIPT_VERSION,
        "exportedAt": format_time(now),
        "baseUrl": base_url,
        "langfuseVersion": version,
        "projects": projects,
        "api": api,
        "dataAccessDays": access_days,
        "window": {"from": format_time(window[0]), "to": format_time(window[1])} if window else None,
        "filters": {k: v for k, v in filters.items() if v},
        "counts": counts,
        "requests": client.requests,
        "files": {"traces": "traces.jsonl"},
        "warnings": warnings,
    }
    descriptor = os.open(os.path.join(args.out, "manifest.json"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        json.dump(manifest, handle, indent=2)
        handle.write("\n")
    for warning in warnings:
        log("WARNING: " + warning)
    print(json.dumps(manifest, indent=2))
    return 0


def build_parser():
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--base-url", help="where Langfuse is opened, e.g. https://cloud.langfuse.com "
                                           "or https://langfuse.example.com")
    common.add_argument("--env-file", help="dotenv file to read LANGFUSE_* values from")
    common.add_argument("--timeout", type=int, default=90, help="seconds per request (default 90)")

    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--version", action="version", version=SCRIPT_VERSION)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser(
        "check", parents=[common],
        help="report the server version and, with credentials, the project they belong to, "
             "which export API answers, and how many days back the plan lets the API read")

    credentials = commands.add_parser(
        "credentials",
        help="serve a form on 127.0.0.1 for the user to paste their API keys into, save them to a "
             "private .env file, and print its path (never the keys). Runs until the form is saved")
    credentials.add_argument("--base-url", help="the base URL to prefill and to check the keys against")
    credentials.add_argument("--dir", help="folder for the .env file (default: a new private temp folder)")
    credentials.add_argument("--wait", type=int, default=900, metavar="SECONDS",
                             help="give up after this long without a saved form (default 900)")
    credentials.add_argument("--port", type=int, default=0, help="port to listen on (default: any free port)")
    credentials.add_argument("--no-browser", action="store_true", help="do not open the form in a browser")

    export = commands.add_parser("export", parents=[common], help="export traces to --out")
    export.add_argument("--out", required=True, help="output directory")
    export.add_argument("--from", dest="from_", metavar="TIME", help="window start, ISO 8601 (UTC if no offset)")
    export.add_argument("--to", metavar="TIME", help="window end, exclusive (default: now)")
    export.add_argument("--since", metavar="DURATION", help="window start as an age: 30m, 24h, 7d, 2w (default 7d), or \"ever\" for everything")
    export.add_argument("--trace-id", action="append", help="export this trace, ignoring the window; repeatable")
    export.add_argument("--user-id")
    export.add_argument("--session-id")
    export.add_argument("--trace-name")
    export.add_argument("--tag", action="append", help="trace tag; repeat to require several")
    export.add_argument("--environment", action="append", help="repeat to allow several")
    export.add_argument("--api", choices=["auto", "v4", "legacy"], default="auto",
                        help="v4: /v2/observations + /v3/scores. legacy: /traces. auto (default) "
                             "picks by server version and by which endpoint answers")
    export.add_argument("--page-size", type=int, default=OBS_PAGE_DEFAULT,
                        help="observations per request with the v4 API (default %d, max %d); "
                             "halved automatically when a page is too large" % (OBS_PAGE_DEFAULT, OBS_PAGE_MAX))
    export.add_argument("--pad", default="1h", metavar="DURATION",
                        help="v4 API: also fetch this long before and after the window, so traces "
                             "that straddle it come out whole (default 1h)")
    export.add_argument("--expand-metadata", metavar="KEYS",
                        help="v4 API: comma-separated metadata keys to return untruncated")
    export.add_argument("--no-scores", action="store_true", help="v4 API: skip scores")
    export.add_argument("--force", action="store_true", help="overwrite an existing export in --out")
    return parser


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        command = {"check": command_check, "export": command_export, "credentials": command_credentials}
        return command[args.command](args)
    except ExportError as error:
        log("ERROR [%s] %s" % (error.kind, error))
        if isinstance(error, ContractError):
            log("HINT: the API may differ from what this script expects. Compare the request above "
                "with this instance's spec at <base-url>/generated/api/openapi.yml")
        return error.code
    except KeyboardInterrupt:
        log("interrupted")
        return 130


if __name__ == "__main__":
    sys.exit(main())
