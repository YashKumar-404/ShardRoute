"""Local process supervisor shared by the demo, benchmark and tests."""
from contextlib import ExitStack, contextmanager
from pathlib import Path
import http.client
import json
import os
import socket
import subprocess
import time

ROOT = Path(__file__).resolve().parent


def stats(endpoint):
    conn = http.client.HTTPConnection(*endpoint, timeout=2)
    try:
        conn.request("GET", "/v1/stats")
        response = conn.getresponse()
        if response.status != 200:
            raise RuntimeError(f"stats failed on {endpoint}")
        return json.loads(response.read())
    finally:
        conn.close()


def stop(process):
    if process.poll() is None:
        process.terminate()
    try:
        code = process.wait(timeout=4)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
        raise
    if code:
        raise RuntimeError(f"owner {process.pid} exited with {code}")


@contextmanager
def local_nodes(count, workers, policy="token", limit=100, window_ms=1000,
                max_keys=65536, base_port=0):
    with ExitStack() as stack:
        endpoints = []
        for i in range(count):
            port = base_port + i
            if not base_port:
                with socket.socket() as probe:
                    probe.bind(("127.0.0.1", 0))
                    port = probe.getsockname()[1]
            env = dict(os.environ, SR_BIND="127.0.0.1", SR_NODE=str(i), SR_NODES=str(count),
                       SR_LIMIT=str(limit), SR_WINDOW_MS=str(window_ms), SR_POLICY=policy,
                       SR_MAX_KEYS=str(max_keys))
            process = subprocess.Popen([env.get("SERVER", ROOT / "build/shardroute"),
                                        str(port), str(workers)], env=env)
            stack.callback(stop, process)
            endpoint = ("127.0.0.1", port)
            for _ in range(200):
                if process.poll() is not None:
                    raise RuntimeError("owner exited during startup")
                try:
                    info = stats(endpoint)
                    if (info["node"], info["nodes"], info["policy"]) != (i, count, policy):
                        raise RuntimeError("wrong owner configuration")
                    break
                except ConnectionRefusedError:
                    time.sleep(0.01)
            else:
                raise RuntimeError("owner startup timed out")
            endpoints.append(endpoint)
        yield endpoints
