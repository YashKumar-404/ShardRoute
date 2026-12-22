"""Check that throughput cannot pass by counting failed or unverified replies."""
import concurrent.futures
import json
import socket
import subprocess
import unittest


class TestBenchmark(unittest.TestCase):
    def test_invalid_decision_fails_even_on_200(self):
        # A stale routing response cannot count as a successful rate check.
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            listener.listen()
            listener.settimeout(3)
            port = listener.getsockname()[1]

            def serve_bad_reply():
                conn, _ = listener.accept()
                with conn:
                    conn.settimeout(3)
                    conn.recv(4096)
                    data = b'{"id":"100000000","shard":999}'
                    conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: %d\r\n\r\n" % len(data) + data)

            with concurrent.futures.ThreadPoolExecutor(1) as pool:
                server = pool.submit(serve_bad_reply)
                p = subprocess.run(["build/load", str(port), "1", "1", "1"],
                                   capture_output=True, timeout=5)
                server.result()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b"unexpected response", p.stderr)
        self.assertFalse(p.stdout)

    def test_threshold_and_accounting(self):
        p = subprocess.run(["python3", "bench/run.py", "--seconds", "1",
                            "--nodes", "2", "--connections", "2", "--pipeline", "4", "--min-rps", "1000000000"],
                           capture_output=True, timeout=12)
        result = json.loads(p.stdout)
        self.assertEqual(p.returncode, 1)
        self.assertFalse(result["passed"])
        self.assertEqual(result["verified"], sum(result["per_second"]) + result["drain_responses"])
        self.assertLessEqual(result["drain_responses"], 8)
        self.assertGreater(result["verified"], 0)
        self.assertEqual(result["errors"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
