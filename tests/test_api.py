"""Black-box tests against a real loopback server. Python standard library only."""

import concurrent.futures
import http.client
import json
import os
import random
import socket
import subprocess
import time
import unittest

MASK = (1 << 64) - 1


def reference(key):
    x = (key + 0x9E3779B97F4A7C15) & MASK
    for shift, multiplier in [(30, 0xBF58476D1CE4E5B9), (27, 0x94D049BB133111EB)]:
        x = (x ^ (x >> shift)) * multiplier & MASK
    return {"id": str(key), "shard": (x ^ (x >> 31)) % 256}


def request(path, extra=b""):
    return f"GET {path} HTTP/1.1\r\nHost: localhost\r\n".encode() + extra + b"\r\n"


def read_response(stream):
    status = stream.readline()
    if not status.startswith(b"HTTP/1.1 "):
        raise AssertionError(f"bad response: {status!r}")
    headers = http.client.parse_headers(stream)
    body = stream.read(int(headers["Content-Length"]))
    return int(status.split()[1]), headers, json.loads(body)


class TestAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            cls.addr = probe.getsockname()
        cls.server = subprocess.Popen(
            [os.environ.get("SERVER", "build/shardroute"), str(cls.addr[1]), "3"]
        )
        cls.addClassCleanup(cls.stop_server)
        for _ in range(200):
            if cls.server.poll() is not None:
                raise RuntimeError("server exited while starting")
            try:
                with socket.create_connection(cls.addr, timeout=1):
                    return
            except OSError:
                time.sleep(0.01)
        raise RuntimeError("server startup timeout")

    @classmethod
    def stop_server(cls):
        cls.server.terminate()
        if cls.server.wait(timeout=5) != 0:
            raise RuntimeError("server exited abnormally")

    def exchange(self, data):
        with socket.create_connection(self.addr, timeout=3) as sock:
            sock.sendall(data)
            with sock.makefile("rb") as stream:
                return read_response(stream)

    def test_health_and_head(self):
        conn = http.client.HTTPConnection(*self.addr, timeout=3)
        self.addCleanup(conn.close)
        for method in ("HEAD", "GET"):
            conn.request(method, "/healthz")
            response = conn.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(response.getheader("Content-Type"), "application/json")
            self.assertEqual(response.getheader("Content-Length"), "11")
            self.assertEqual(response.read(), b"" if method == "HEAD" else b'{"ok":true}')

    def test_numeric_boundaries(self):
        for key in [0, 1, 42, 2**53 + 1, 2**63, MASK]:
            status, _, body = self.exchange(request(f"/v1/shard/{key}"))
            self.assertEqual((status, body), (200, reference(key)))
        self.assertEqual(reference(42)["shard"], 149)
        for bad in ["", "-1", "+1", "01", "0x42", "2.5", str(MASK + 1), "hello", "10?q=1"]:
            status, _, body = self.exchange(request(f"/v1/shard/{bad}"))
            self.assertEqual((status, body["error"]), (400, "invalid_id"), bad)

    def test_unknown_route_and_method(self):
        self.assertEqual(self.exchange(request("/unknown"))[0], 404)
        result = self.exchange(b"POST /healthz HTTP/1.1\r\nHost: test\r\n\r\n")
        self.assertEqual(result[0], 405)
        self.assertEqual(result[1]["Allow"], "GET, HEAD")

    def test_request_framing(self):
        for fields in [
            b"", b"Host:\r\n", b"Host: x\r\nhOst: y\r\n",
            b"Host: x\r\nContent-Length: 1\r\n",
            b"Host: x\r\nContent-Length: 0\r\nContent-Length: 0\r\n",
            b"Host: x\r\nTransfer-Encoding: chunked\r\n",
            b"Host: x\r\n folded: value\r\n", b"Host: x\r\nX: bad\x00field\r\n",
        ]:
            data = b"GET /healthz HTTP/1.1\r\n" + fields + b"\r\n"
            status, headers, _ = self.exchange(data)
            self.assertEqual(status, 400)
            self.assertEqual(headers["Connection"], "close")
        self.assertEqual(self.exchange(request("/healthz", b"Content-Length: 0\r\n"))[0], 200)

    def test_header_limit_is_per_request(self):
        data = request("/healthz", b"X-Pad: \r\n")
        for size, status in [(8192, 200), (8193, 431)]:
            padded = data.replace(b"X-Pad: ", b"X-Pad: " + b"a" * (size - len(data)))
            self.assertEqual(self.exchange(padded)[0], status)

    def test_partial_reads_and_close(self):
        first = request("/v1/shard/77")
        last = request("/healthz", b"coNNection: keep-alive, Close\r\n")
        with socket.create_connection(self.addr, timeout=2) as sock, sock.makefile("rb") as stream:
            for part in [first[:5], first[5:-2], first[-2:] + last[:3]]:
                sock.sendall(part)
                time.sleep(0.005)
            self.assertEqual(read_response(stream)[2], reference(77))
            sock.sendall(last[3:] + first)
            status, headers, _ = read_response(stream)
            self.assertEqual((status, headers["Connection"]), (200, "close"))
            self.assertEqual(stream.read(), b"")

    def test_backpressure_and_order(self):
        keys = list(range(40000))
        with socket.create_connection(self.addr, timeout=10) as sock, sock.makefile("rb") as stream:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 65536)
            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                writer = pool.submit(sock.sendall, b"".join(request(f"/v1/shard/{k}") for k in keys))
                time.sleep(0.03)
                self.assertEqual(self.exchange(request("/healthz"))[0], 200)
                for key in keys:
                    self.assertEqual(read_response(stream)[2], reference(key))
                writer.result(timeout=3)

    def test_parallel_pipelines(self):
        def check(seed):
            rng = random.Random(seed)
            keys = [rng.getrandbits(64) for _ in range(256)]
            with socket.create_connection(self.addr, timeout=5) as sock, sock.makefile("rb") as stream:
                sock.sendall(b"".join(request(f"/v1/shard/{k}") for k in keys))
                sock.shutdown(socket.SHUT_WR)
                for key in keys:
                    status, _, body = read_response(stream)
                    self.assertEqual((status, body), (200, reference(key)))
                self.assertEqual(stream.read(), b"")
        with concurrent.futures.ThreadPoolExecutor(12) as pool:
            list(pool.map(check, range(24)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
