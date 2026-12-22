"""Integration checks for the web controls and the CLI publisher."""
import concurrent.futures
import http.client
from http.server import ThreadingHTTPServer
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from demo import Dashboard, LoadTests
from nodes import ROOT


class BenchmarkControls(unittest.TestCase):
    settings = {"seconds": 10, "policy": "token"}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        env = patch.dict(os.environ, SR_LIVE_DIR=folder.name)
        env.start()
        self.addCleanup(env.stop)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Dashboard)
        self.httpd.tests = LoadTests()
        self.httpd.page = (ROOT / "dashboard/index.html").read_bytes()
        self.server_thread = threading.Thread(target=self.httpd.serve_forever)
        self.server_thread.start()

    def tearDown(self):
        self.httpd.shutdown()
        self.server_thread.join()
        self.httpd.tests.close()
        self.httpd.server_close()

    def fetch(self, action="", body=None, **headers):
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=4)
        try:
            if body is None:
                conn.request("GET", "/benchmark")
            else:
                conn.request("POST", "/benchmark/" + action, json.dumps(body),
                             {"Content-Type": "application/json", **headers})
            response = conn.getresponse()
            return response.status, json.loads(response.read())
        finally:
            conn.close()

    def wait_phase(self, phase, timeout=10):
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            _, state = self.fetch()
            if state["phase"] == phase:
                return state
            if state["phase"] == "error":
                self.fail(state["error"])
            time.sleep(.05)
        self.fail("Phase not reached: " + phase)

    def test_restricted_settings(self):
        self.assertEqual(self.fetch()[1]["phase"], "idle")
        for bad in ({"seconds": 1}, {"seconds": 10.0}, {"policy": "unknown"},
                    {"host": "example.invalid"}, {"port": 1}, {"seconds": 301}):
            self.assertEqual(self.fetch("start", self.settings | bad)[0], 400)
        self.assertEqual(self.fetch("start", self.settings, Origin="http://example.invalid")[0], 403)
        self.assertEqual(self.fetch()[1]["phase"], "idle")

    def test_start_contention_and_stop(self):
        with concurrent.futures.ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda _: self.fetch("start", self.settings), range(2)))
        self.assertEqual(sorted(status for status, _ in replies), [202, 409])
        current = next(body for code, body in replies if code == 202)
        self.assertEqual(self.fetch("stop", {"id": "stale"})[0], 409)
        state = self.wait_phase("running")
        self.assertEqual(state["id"], current["id"])
        self.assertEqual(len(state["samples"][0]["by_node"]), 4)
        self.assertEqual(self.fetch("stop", current)[0], 202)
        stopped = self.wait_phase("stopped")
        self.assertNotIn("report", stopped)
        self.assertEqual(stopped["samples"][0], state["samples"][0])

    def test_cli_live_counts_and_percentiles(self):
        with subprocess.Popen(["python3", "bench/run.py", "--seconds", "3", "--live",
                               "--policy", "sliding", "--connections", "4", "--nodes", "2"],
                              stdout=subprocess.PIPE) as proc:
            running = self.wait_phase("running")
            self.assertEqual(running["source"], "terminal")
            self.assertEqual(self.fetch("start", self.settings)[0], 409)
            output, _ = proc.communicate(timeout=12)
            self.assertEqual(proc.returncode, 0)
        complete = self.wait_phase("complete")
        report = json.loads(output)
        self.assertEqual(complete["report"], report)
        self.assertEqual(complete["samples"][:len(running["samples"])], running["samples"])
        self.assertEqual(len(complete["samples"]), 3)
        for i, s in enumerate(complete["samples"]):
            self.assertEqual(s["rps"], report["per_second"][i])
            self.assertEqual(s["allowed"], report["allowed_per_second"][i])
            self.assertEqual(s["rps"], sum(n["rps"] for n in s["by_node"]))
            self.assertEqual(len(s["by_node"]), 2)
            p = s["batch_us"]
            self.assertTrue(0 <= p["p50"] <= p["p95"] <= p["p99"] <= report["batch_us"]["max"])
        self.assertTrue(report["reconciled"])
