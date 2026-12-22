"""Local control panel and interactive client. The benchmark calls owners directly."""
import argparse
from dataclasses import asdict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import http.client
import os
import signal
import threading
import traceback

from bench.live import Busy, Cancelled, Live, snapshot
from bench.run import measure

from client import Client, Unavailable
from nodes import ROOT, local_nodes, stats


class LoadTests:
    def __init__(self):
        self.guard = threading.Lock()
        self.job = self.thread = None
        self.closed = False

    def start(self, data):
        if (set(data) != {"seconds", "policy"} or type(data["seconds"]) is not int
                or data["seconds"] not in (10, 30, 60) or data["policy"] not in ("token", "sliding")):
            raise ValueError("Choose a policy and a duration of 10, 30 or 60 seconds.")
        args = argparse.Namespace(**data, nodes=4, workers=1, connections=16,
                                  pipeline=16, min_rps=1000000, min_allowed=1000000)
        with self.guard:
            if self.closed or (self.thread and self.thread.is_alive()):
                raise Busy("A load test is already running")
            self.job = Live(args, "dashboard")
            self.thread = threading.Thread(target=self.work, args=(self.job, args), daemon=False)
            self.thread.start()
            return self.job.state["id"]

    @staticmethod
    def work(job, args):
        try:
            job.execute(measure, args)
        except Cancelled:
            pass
        except Exception:
            traceback.print_exc()

    def stop(self, run_id):
        with self.guard:
            if not self.thread or not self.thread.is_alive() or run_id != self.job.state["id"]:
                raise Busy("This dashboard run is no longer active")
            self.job.cancel.set()

    def close(self):
        with self.guard:
            self.closed = True
            if self.job:
                self.job.cancel.set()
        if self.thread:
            self.thread.join()


class Dashboard(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send(self, status, data):
        html = isinstance(data, bytes)
        body = data if html else json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", ("text/html" if html else "application/json") + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; connect-src 'self'; style-src 'unsafe-inline'; "
                         "script-src 'unsafe-inline'; frame-ancestors 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            self.send(200, self.server.page)
        elif self.path == "/benchmark":
            self.send(200, snapshot())
        elif self.path == "/stats":
            nodes = []
            for i, ep in enumerate(self.server.endpoints):
                try:
                    nodes.append(stats(ep))
                except (OSError, ValueError, http.client.HTTPException):
                    nodes.append({"node": i, "unavailable": True})
            self.send(200, nodes)
        else:
            self.send(404, {"error": "unknown path"})

    def do_POST(self):
        if self.path not in ("/check", "/benchmark/start", "/benchmark/stop"):
            return self.send(404, {"error": "unknown path"})
        if self.headers.get_content_type() != "application/json":
            return self.send(400, {"error": "expected JSON"})
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        if (host.split(":")[0] not in ("localhost", "127.0.0.1") or
                (origin and origin != "http://" + host)):
            return self.send(403, {"error": "Use the local dashboard."})
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 < length <= 256:
                raise ValueError("invalid length")
            data = json.loads(self.rfile.read(length))
            if not isinstance(data, dict):
                raise ValueError("expected object")
            if self.path == "/benchmark/start":
                return self.send(202, {"id": self.server.tests.start(data)})
            if self.path == "/benchmark/stop":
                self.server.tests.stop(data["id"])
                return self.send(202, {"stopping": True})
            with Client(self.server.endpoints) as api:
                result = api.check(data["kind"], data["value"])
            self.send(200 if result.allowed else 429, asdict(result))
        except Busy as exc:
            self.send(409, {"error": str(exc)})
        except Unavailable as exc:
            self.send(503, {"error": str(exc)})
        except (KeyError, TypeError, ValueError):
            self.send(400, {"error": "Enter a valid user ID or IP address." if self.path == "/check"
                                   else "Invalid load test settings."})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", choices=["token", "sliding"], default="token")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--window-ms", type=int, default=10000)
    parser.add_argument("--nodes", type=int, choices=range(1, 17), default=4)
    parser.add_argument("--port", type=int, default=8090)
    parser.add_argument("--base-port", type=int, default=8081)
    args = parser.parse_args()
    # Keep the dashboard and owner ports private on the host. The container
    # publishes them on host loopback only via Compose.
    if os.environ.get("SR_DEMO_CONTAINERS") == "1":
        from contextlib import nullcontext
        cluster = nullcontext([(f"node{i}", 8080) for i in range(args.nodes)])
        bind = "0.0.0.0"
    else:
        cluster = local_nodes(args.nodes, 1, policy=args.policy, limit=args.limit,
                              window_ms=args.window_ms, base_port=args.base_port)
        bind = "127.0.0.1"
    with cluster as endpoints, ThreadingHTTPServer((bind, args.port), Dashboard) as server:
        server.page = (ROOT / "dashboard" / "index.html").read_bytes()
        server.endpoints = endpoints
        server.tests = LoadTests()
        print(f"Dashboard http://127.0.0.1:{args.port}", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.tests.close()


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    main()
