"""Run the Langfuse export script against an in-process mock of the Langfuse public API.

    python3 tests/trace-export/test_export_langfuse_traces.py

The mock follows the shapes in Langfuse's OpenAPI spec (v4.94.0 for the current API,
v3.199.0 for the legacy one). It checks the script's logic, not Langfuse itself.
"""
import base64
import contextlib
import datetime
import http.server
import importlib.util
import io
import json
import os
import pathlib
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "plugins/trace-export/skills/export-langfuse-traces/scripts/export_langfuse_traces.py"
spec = importlib.util.spec_from_file_location("export_langfuse_traces", SCRIPT)
script = importlib.util.module_from_spec(spec)
spec.loader.exec_module(script)

GOOD_AUTH = "Basic " + base64.b64encode(b"pk-lf-test:sk-lf-test").decode()


def observation(trace, obs, start, parent=None, **extra):
    row = {"id": obs, "traceId": trace, "startTime": start, "endTime": start, "type": "SPAN",
           "parentObservationId": parent, "name": obs, "userId": "u1", "sessionId": None,
           "environment": "default", "input": '{"q": 1}', "output": "ok", "totalCost": 0.5}
    row.update(extra)
    return row


# Newest first, as the API returns them. Window under test: 2026-12-01 .. 2026-12-02.
OBSERVATIONS = [
    observation("t-late", "late-root", "2026-12-02T00:30:00.000Z"),  # root after the window
    observation("t-b", "b-child", "2026-12-02T00:10:00.000Z", parent="b-root"),  # straddles the end
    observation("t-b", "b-root", "2026-12-01T23:50:00.000Z", traceName="trace-b", tags=["x"]),
    observation("t-a", "a-child", "2026-12-01T10:00:01.000Z", parent="a-root",
                metadata={"big": "m" * 200, "small": "s"}),
    observation("t-a", "a-root", "2026-12-01T10:00:00.000Z", traceName="trace-a"),
    observation("t-orphan", "orphan-child", "2026-12-01T00:05:00.000Z", parent="gone"),  # no root
    observation("t-early", "early-root", "2026-11-30T23:30:00.000Z"),  # root before the window
]
SCORES = [
    {"id": "s1", "name": "quality", "value": 1, "dataType": "NUMERIC", "subject": {"kind": "trace", "id": "t-a"}},
    {"id": "s2", "name": "tone", "value": "good", "dataType": "CATEGORICAL",
     "subject": {"kind": "observation", "id": "b-child", "traceId": "t-b"}},
]
LEGACY_TRACES = [
    {"id": "L%d" % n, "timestamp": "2026-12-01T0%d:00:00.000Z" % n, "name": "legacy", "input": {"q": n},
     "observations": [{"id": "L%d-o" % n, "traceId": "L%d" % n, "type": "GENERATION"}],
     "scores": [{"id": "L%d-s" % n, "name": "quality", "value": 1}]}
    for n in range(1, 4)
]


class Mock(http.server.BaseHTTPRequestHandler):
    mode = "v4"  # v4 | legacy | broken
    hits = []
    rate_limited_once = False
    max_limit = 1000
    access_days = None  # the plan's data access window

    def log_message(self, *args):
        pass

    def reply(self, status, body, headers=None):
        payload = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        cls = type(self)
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        cls.hits.append((url.path, query))
        path = url.path
        if path == "/api/public/health":
            return self.reply(200, {"status": "OK", "version": "3.199.0" if cls.mode == "legacy" else "4.94.0"})
        if self.headers.get("Authorization") != GOOD_AUTH:
            return self.reply(401, {"message": "Invalid credentials"}, {"WWW-Authenticate": 'Basic realm="x"'})
        if path == "/api/public/projects":
            return self.reply(200, {"data": [{"id": "p1", "name": "demo", "organization": {"id": "o1", "name": "org"}}]})
        if path == "/api/public/v2/metrics" and cls.mode == "v4":
            end = datetime.datetime.fromisoformat(json.loads(query["query"][0])["toTimestamp"].replace("Z", "+00:00"))
            age = (datetime.datetime.now(datetime.timezone.utc) - end).days
            if cls.access_days and age >= cls.access_days:
                return self.reply(400, {"message": "Invalid query: fromTimestamp must be before toTimestamp"})
            return self.reply(200, {"data": [{"count_count": 0}]})
        if path == "/api/public/v2/observations" and cls.mode == "v4":
            return self.observations(query)
        if path == "/api/public/v3/scores" and cls.mode == "v4":
            wanted = set(query.get("traceId", [""])[0].split(","))
            rows = [s for s in SCORES if (s["subject"].get("traceId") or s["subject"]["id"]) in wanted]
            return self.reply(200, {"data": rows, "meta": {"limit": 100}})
        if path == "/api/public/traces" and cls.mode == "legacy":
            page, limit = int(query.get("page", ["1"])[0]), 2
            rows = LEGACY_TRACES[(page - 1) * limit: page * limit]
            return self.reply(200, {"data": [{"id": t["id"]} for t in rows],
                                    "meta": {"page": page, "limit": limit, "totalItems": 3, "totalPages": 2}})
        if path.startswith("/api/public/traces/") and cls.mode == "legacy":
            found = [t for t in LEGACY_TRACES if t["id"] == path.rsplit("/", 1)[1]]
            return self.reply(200, found[0]) if found else self.reply(404, {"message": "not found"})
        return self.reply(404, {"message": "Removed"})

    def observations(self, query):
        cls = type(self)
        limit = int(query.get("limit", ["50"])[0])
        if limit > cls.max_limit:
            return self.reply(400, {"message": "limit must be at most %d" % cls.max_limit})
        if not cls.rate_limited_once and "cursor" in query:
            cls.rate_limited_once = True
            return self.reply(429, {"message": "slow down"}, {"Retry-After": "1"})
        rows = list(OBSERVATIONS)
        if "traceId" in query:
            rows = [r for r in rows if r["traceId"] == query["traceId"][0]]
        if "fromStartTime" in query:
            rows = [r for r in rows if query["fromStartTime"][0] <= r["startTime"] < query["toStartTime"][0]]
        # Two rows a page, with an empty page that still carries a cursor in the middle.
        cursor = query.get("cursor", ["0"])[0]
        if cursor == "2":
            return self.reply(200, {"data": [], "meta": {"cursor": "2skipped", "comment": "keep going"}})
        offset = int(cursor.replace("skipped", ""))
        page = rows[offset: offset + 2]
        meta = {"cursor": str(offset + 2)} if offset + 2 < len(rows) else {}
        return self.reply(200, {"data": page, "meta": meta})


class ExportTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Mock.mode, Mock.hits, Mock.rate_limited_once, Mock.max_limit, Mock.access_days = "v4", [], False, 1000, None
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "out")
        for name in ("LANGFUSE_BASE_URL", "LANGFUSE_HOST"):
            os.environ.pop(name, None)
        os.environ.update(LANGFUSE_PUBLIC_KEY="pk-lf-test", LANGFUSE_SECRET_KEY="sk-lf-test")

    def tearDown(self):
        self.tmp.cleanup()

    def run_script(self, *argv):
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = script.main(list(argv))
        return code, stdout.getvalue(), stderr.getvalue()

    def export(self, *extra):
        code, stdout, stderr = self.run_script(
            "export", "--base-url", self.base, "--out", self.out,
            "--from", "2026-12-01", "--to", "2026-12-02", *extra)
        traces = {}
        path = os.path.join(self.out, "traces.jsonl")
        if os.path.exists(path):
            with open(path) as handle:
                traces = {t["id"]: t for t in map(json.loads, handle)}
        return code, traces, stderr

    def manifest(self):
        with open(os.path.join(self.out, "manifest.json")) as handle:
            return json.load(handle)

    def test_v4_groups_observations_into_traces(self):
        code, traces, stderr = self.export()
        self.assertEqual(code, 0, stderr)
        # t-early and t-late have roots outside the window; t-b straddles the end and comes out whole.
        self.assertEqual(sorted(traces), ["t-a", "t-b", "t-orphan"])
        self.assertEqual([o["id"] for o in traces["t-b"]["observations"]], ["b-root", "b-child"])
        self.assertEqual(traces["t-a"]["name"], "trace-a")
        self.assertEqual(traces["t-a"]["input"], '{"q": 1}')
        self.assertEqual(traces["t-a"]["totalCost"], 1.0)
        self.assertEqual(traces["t-a"]["latency"], 1.0)
        self.assertEqual(traces["t-b"]["tags"], ["x"])
        self.assertEqual([s["id"] for s in traces["t-a"]["scores"]], ["s1"])
        self.assertEqual([s["id"] for s in traces["t-b"]["scores"]], ["s2"])
        self.assertFalse(traces["t-a"]["partial"])
        self.assertTrue(traces["t-orphan"]["partial"])
        self.assertIsNone(traces["t-orphan"]["input"])

        manifest = self.manifest()
        self.assertEqual(manifest["api"], "v4")
        self.assertEqual(manifest["counts"], {"traces": 3, "observations": 5, "scores": 2, "partialTraces": 1})
        self.assertEqual(manifest["projects"][0]["name"], "demo")
        self.assertTrue(any("--expand-metadata big" in w for w in manifest["warnings"]), manifest["warnings"])
        self.assertTrue(any("no root observation" in w for w in manifest["warnings"]))
        self.assertNotIn("sk-lf-test", json.dumps(manifest))
        self.assertEqual(sorted(os.listdir(self.out)), ["manifest.json", "traces.jsonl"])
        self.assertTrue(Mock.rate_limited_once)  # the 429 was retried

        # The request carried the padded window and every field group.
        query = next(q for p, q in Mock.hits if p == "/api/public/v2/observations" and "fields" in q)
        self.assertEqual(query["fromStartTime"], ["2026-11-30T23:00:00.000Z"])
        self.assertEqual(query["toStartTime"], ["2026-12-02T01:00:00.000Z"])
        self.assertIn("trace_context", query["fields"][0])

    def test_v4_halves_the_page_size_when_the_limit_is_refused(self):
        Mock.max_limit = 100
        code, traces, stderr = self.export("--api", "v4")
        self.assertEqual(code, 0, stderr)
        self.assertEqual(len(traces), 3)
        self.assertIn("retrying with limit=62", stderr)

    def test_v4_trace_ids_and_filters(self):
        code, _, stderr = self.run_script(
            "export", "--base-url", self.base, "--out", self.out, "--api", "v4",
            "--trace-id", "t-early", "--trace-name", "n", "--tag", "a", "--tag", "b")
        self.assertEqual(code, 0, stderr)
        with open(os.path.join(self.out, "traces.jsonl")) as handle:
            self.assertEqual([json.loads(line)["id"] for line in handle], ["t-early"])
        query = next(q for p, q in Mock.hits if p == "/api/public/v2/observations")
        self.assertNotIn("fromStartTime", query)
        self.assertEqual(json.loads(query["filter"][0]), [
            {"type": "string", "column": "traceName", "operator": "=", "value": "n"},
            {"type": "arrayOptions", "column": "traceTags", "operator": "all of", "value": ["a", "b"]}])

    def test_since_ever_takes_everything(self):
        code, _, stderr = self.run_script("export", "--base-url", self.base, "--out", self.out, "--since", "ever")
        self.assertEqual(code, 0, stderr)
        manifest = self.manifest()
        self.assertEqual(manifest["window"]["from"], "2020-01-01T00:00:00.000Z")
        self.assertEqual(manifest["counts"]["traces"], 5)
        self.assertEqual(self.run_script("export", "--base-url", self.base, "--out", self.out, "--since", "never")[0], 2)

    def test_plan_data_access_window_is_reported(self):
        for plan_days in (30, 90):
            Mock.access_days = plan_days
            code, _, stderr = self.run_script(
                "export", "--base-url", self.base, "--out", self.out, "--since", "ever", "--force")
            self.assertEqual(code, 0, stderr)
            manifest = self.manifest()
            self.assertEqual(manifest["dataAccessDays"], plan_days)
            self.assertTrue(any("only the last %d days" % plan_days in w for w in manifest["warnings"]))
            self.assertEqual(json.loads(self.run_script("check", "--base-url", self.base)[1])["dataAccessDays"], plan_days)
        # A range inside the window gets no warning, and no probe beyond the first.
        Mock.access_days, Mock.hits = 30, []
        code, _, stderr = self.run_script(
            "export", "--base-url", self.base, "--out", self.out, "--since", "7d", "--force")
        self.assertEqual(code, 0, stderr)
        self.assertFalse(any("only the last" in w for w in self.manifest()["warnings"]))
        self.assertIsNone(self.manifest()["dataAccessDays"])
        self.assertEqual([p for p, _ in Mock.hits if p.endswith("/metrics")], [])

    def test_legacy_is_picked_for_v3_and_fetches_each_trace(self):
        Mock.mode = "legacy"
        code, traces, stderr = self.export()
        self.assertEqual(code, 0, stderr)
        self.assertEqual(sorted(traces), ["L1", "L2", "L3"])
        self.assertEqual(traces["L1"]["api"], "legacy")
        self.assertEqual(traces["L1"]["input"], {"q": 1})
        self.assertEqual(self.manifest()["counts"], {"traces": 3, "observations": 3, "scores": 3, "partialTraces": 0})
        self.assertEqual(self.manifest()["langfuseVersion"], "3.199.0")

    def test_changed_api_exits_4_and_leaves_no_export(self):
        Mock.mode = "broken"
        code, traces, stderr = self.export("--api", "v4")
        self.assertEqual(code, 4)
        self.assertIn("ERROR [contract]", stderr)
        self.assertIn("/api/public/v2/observations", stderr)
        self.assertIn("openapi.yml", stderr)
        self.assertEqual(os.listdir(self.out), [])
        code, _, stderr = self.export()  # auto: neither API answers
        self.assertEqual(code, 4)

    def test_bad_credentials_exit_3_and_missing_ones_exit_2(self):
        os.environ["LANGFUSE_SECRET_KEY"] = "wrong"
        self.assertEqual(self.export()[0], 3)
        del os.environ["LANGFUSE_SECRET_KEY"], os.environ["LANGFUSE_PUBLIC_KEY"]
        self.assertEqual(self.export()[0], 2)
        self.assertEqual(self.run_script("export", "--out", self.out)[0], 2)  # no base URL

    def test_existing_export_is_not_overwritten(self):
        self.assertEqual(self.export()[0], 0)
        self.assertEqual(self.export()[0], 2)
        self.assertEqual(self.export("--force")[0], 0)

    def test_env_file_supplies_credentials(self):
        del os.environ["LANGFUSE_SECRET_KEY"], os.environ["LANGFUSE_PUBLIC_KEY"]
        env_file = os.path.join(self.tmp.name, ".env")
        with open(env_file, "w") as handle:
            handle.write('export LANGFUSE_PUBLIC_KEY="pk-lf-test"\nLANGFUSE_SECRET_KEY=sk-lf-test # note\n'
                         "LANGFUSE_BASE_URL=%s/api/public\nOTHER=1\n" % self.base)
        code, stdout, stderr = self.run_script("check", "--env-file", env_file)
        self.assertEqual(code, 0, stderr)
        result = json.loads(stdout)
        self.assertEqual(result["baseUrl"], self.base)
        self.assertEqual(result["auth"], {"ok": True, "projects": [
            {"id": "p1", "name": "demo", "organization": {"id": "o1", "name": "org"}}]})
        self.assertEqual(result["apis"], {"v4": True, "legacy": False})
        self.assertEqual(result["recommendedApi"], "v4")
        self.assertIsNone(result["dataAccessDays"])
        self.assertNotIn("sk-lf-test", stdout + stderr)

    def test_check_without_credentials_reports_health_only(self):
        del os.environ["LANGFUSE_SECRET_KEY"], os.environ["LANGFUSE_PUBLIC_KEY"]
        code, stdout, _ = self.run_script("check", "--base-url", self.base)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(stdout), {
            "baseUrl": self.base, "health": {"status": "OK", "version": "4.94.0"}, "auth": {"ok": None}})

    def test_check_with_bad_credentials_exits_3(self):
        os.environ["LANGFUSE_SECRET_KEY"] = "wrong"
        code, stdout, _ = self.run_script("check", "--base-url", self.base)
        self.assertEqual(code, 3)
        self.assertEqual(json.loads(stdout)["auth"], {"ok": False})


class CredentialsFormTest(unittest.TestCase):
    """Runs `credentials` as a real process and plays the browser."""

    @classmethod
    def setUpClass(cls):
        cls.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Mock)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.base = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        Mock.mode = "v4"
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(self.tmp.name, "scratch")

    def tearDown(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.communicate()
        self.tmp.cleanup()

    def start(self, *extra):
        self.process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "credentials", "--no-browser", "--dir", self.dir, *extra],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.first = json.loads(self.process.stdout.readline())
        return self.first["url"]

    def request(self, url, fields=None, headers=None):
        """A GET, or with fields a POST carrying the Origin a browser sends from the form."""
        data = urllib.parse.urlencode(fields).encode() if fields is not None else None
        if data is not None and headers is None:
            headers = {"Origin": url.rsplit("/", 2)[0]}
        request = urllib.request.Request(url, data=data, headers=headers or {})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                self.response_headers = response.headers
                return response.status, response.read().decode()
        except urllib.error.HTTPError as error:
            with error:
                return error.code, error.read().decode()

    def finish(self):
        stdout, stderr = self.process.communicate(timeout=15)
        return self.process.returncode, [json.loads(line) for line in stdout.splitlines()], stdout + stderr

    def test_pasted_env_is_saved_privately_and_never_printed(self):
        url = self.start("--base-url", "https://cloud.langfuse.com")
        env_file = os.path.join(self.dir, ".env")
        self.assertEqual(self.first["envFile"], env_file)
        status, page = self.request(url)
        self.assertEqual(status, 200)
        # "no-referrer" would make browsers post the form with "Origin: null", which is refused.
        self.assertEqual(self.response_headers["Referrer-Policy"], "same-origin")
        self.assertIn("Usage instructions", page)
        self.assertIn("Paste .env", page)
        self.assertIn("Enter keys separately", page)
        self.assertIn('value="https://cloud.langfuse.com"', page)

        pasted = ('LANGFUSE_SECRET_KEY = "sk-lf-test"\nLANGFUSE_PUBLIC_KEY = "pk-lf-test"\n'
                  'LANGFUSE_BASE_URL = "%s"\nOPENAI_API_KEY=sk-other\n' % self.base)
        status, page = self.request(url, {"mode": "env", "env": pasted})
        self.assertEqual(status, 200)
        self.assertIn("Keys saved", page)
        self.assertIn("project demo", page)
        self.assertNotIn("sk-lf-test", page)

        code, events, output = self.finish()
        self.assertEqual(code, 0)
        self.assertEqual(events, [{
            "event": "saved", "envFile": env_file, "baseUrl": self.base, "verified": True, "note": None,
            "names": ["LANGFUSE_BASE_URL", "LANGFUSE_PUBLIC_KEY", "LANGFUSE_SECRET_KEY"],
            "projects": [{"id": "p1", "name": "demo", "organization": {"id": "o1", "name": "org"}}]}])
        self.assertNotIn("sk-lf-test", output)
        self.assertNotIn("pk-lf-test", output)
        with open(env_file) as handle:
            self.assertEqual(handle.read(), "LANGFUSE_BASE_URL=%s\nLANGFUSE_PUBLIC_KEY=pk-lf-test\n"
                                            "LANGFUSE_SECRET_KEY=sk-lf-test\n" % self.base)
        self.assertEqual(stat.S_IMODE(os.stat(env_file).st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)
        # The saved file works as --env-file.
        self.assertEqual(script.read_env_file(env_file)["LANGFUSE_SECRET_KEY"], "sk-lf-test")

    def test_separate_keys_tab(self):
        url = self.start("--base-url", self.base)
        status, page = self.request(url, {"mode": "keys", "public_key": " pk-lf-test ", "secret_key": "sk-lf-test",
                                          "base_url": self.base, "env": "ignored"})
        self.assertIn("Keys saved", page)
        code, events, _ = self.finish()
        self.assertEqual((code, events[0]["verified"], events[0]["baseUrl"]), (0, True, self.base))

    def test_bad_input_shows_an_error_and_saves_nothing(self):
        url = self.start("--base-url", self.base)
        env_file = os.path.join(self.dir, ".env")
        for fields, message in [
            ({"mode": "env", "env": "LANGFUSE_PUBLIC_KEY=pk-lf-test"}, "Missing LANGFUSE_SECRET_KEY"),
            ({"mode": "keys", "public_key": "sk-lf-test", "secret_key": "pk-lf-test"}, "look swapped"),
            ({"mode": "keys", "public_key": "pk-lf-test", "secret_key": "sk-lf-wrong"}, "refused these keys"),
        ]:
            status, page = self.request(url, fields)
            self.assertEqual(status, 200)
            self.assertIn(message, page)
            self.assertNotIn("sk-lf-wrong", page)
            self.assertFalse(os.path.exists(env_file))
        # The form is still up, and a good submission goes through.
        self.assertIn("Keys saved", self.request(url, {"mode": "keys", "public_key": "pk-lf-test",
                                                       "secret_key": "sk-lf-test"})[1])
        self.assertEqual(self.finish()[0], 0)

    def test_only_the_printed_address_is_served(self):
        url = self.start()
        origin = url.rsplit("/", 2)[0]
        self.assertEqual(self.request(origin + "/")[0], 404)
        self.assertEqual(self.request(origin + "/wrong-token/")[0], 404)
        self.assertEqual(self.request(url, headers={"Host": "evil.example"})[0], 403)
        good = {"mode": "keys", "public_key": "pk-lf-test", "secret_key": "sk-lf-test"}
        self.assertEqual(self.request(url, good, headers={"Origin": "https://evil.example"})[0], 403)
        self.assertEqual(self.request(url, good, headers={"Origin": "null"})[0], 403)
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".env")))
        # Without a base URL the keys are saved unchecked. A client that sends no Origin at all is let in.
        self.assertEqual(self.request(url, good, headers={})[0], 200)
        code, events, _ = self.finish()
        self.assertEqual((code, events[0]["verified"], events[0]["baseUrl"]), (0, None, None))

    def test_gives_up_after_the_wait(self):
        self.start("--wait", "1")
        code, events, _ = self.finish()
        self.assertEqual((code, events), (1, [{"event": "timeout", "envFile": None}]))
        self.assertFalse(os.path.exists(os.path.join(self.dir, ".env")))

    def test_existing_env_file_is_not_overwritten(self):
        os.makedirs(self.dir)
        with open(os.path.join(self.dir, ".env"), "w") as handle:
            handle.write("KEEP=1\n")
        self.process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "credentials", "--no-browser", "--dir", self.dir],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.assertEqual(self.process.wait(timeout=10), 2)


if __name__ == "__main__":
    unittest.main()
