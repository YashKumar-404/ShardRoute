"""Exercise the same four-process path used by the interactive console."""
import http.client
from http.server import ThreadingHTTPServer
import json
import threading
import unittest

from demo import Dashboard
from nodes import ROOT, local_nodes


class Demo(unittest.TestCase):
    def test_burst_and_stats(self):
        with local_nodes(4, 1, "token", 5, 60000) as endpoints, \
                ThreadingHTTPServer(("127.0.0.1", 0), Dashboard) as httpd:
            httpd.endpoints = endpoints
            httpd.page = (ROOT / "dashboard/index.html").read_bytes()
            thread = threading.Thread(target=httpd.serve_forever)
            thread.start()
            try:
                def fetch(path, data=None):
                    conn = http.client.HTTPConnection(*httpd.server_address, timeout=3)
                    try:
                        if data is None:
                            conn.request("GET", path)
                        else:
                            conn.request("POST", path, json.dumps(data),
                                         {"Content-Type": "application/json"})
                        response = conn.getresponse()
                        return response.status, response.read()
                    finally:
                        conn.close()

                self.assertIn(b"Cluster overview", fetch("/")[1])
                codes = [fetch("/check", {"kind": "user", "value": "42"})[0] for _ in range(10)]
                self.assertEqual(codes, [200] * 5 + [429] * 5)
                self.assertEqual(fetch("/check", {"kind": "ip", "value": "invalid"})[0], 400)
                nodes = json.loads(fetch("/stats")[1])
                self.assertEqual(len(nodes), 4)
                self.assertEqual(nodes[1]["allowed"], 5)
                self.assertEqual(nodes[1]["denied"], 5)
                self.assertEqual(sum(n["keys"] for n in nodes), 1)
            finally:
                httpd.shutdown()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
