import concurrent.futures
import http.client
import json
import socket
import time
import unittest

from client import Client, route, Unavailable
from nodes import local_nodes, stats


def check(ep, path, method="POST"):
    conn = http.client.HTTPConnection(*ep, timeout=2)
    try:
        conn.request(method, "/v1/limit/" + path, body=b"")
        res = conn.getresponse()
        payload = res.read()
        return res.status, res.headers, json.loads(payload) if payload else None
    finally:
        conn.close()


class Limits(unittest.TestCase):
    def test_simultaneous_checks_cannot_multiply_quota(self):
        for policy in ("token", "sliding"):
            with self.subTest(policy=policy), local_nodes(4, 3, policy, 20, 3600000) as peers:
                def burst(_):
                    with Client(peers) as client:
                        return [client.check("user", 42) for _ in range(25)]
                with concurrent.futures.ThreadPoolExecutor(16) as pool:
                    decisions = sum(pool.map(burst, range(16)), [])
                self.assertEqual({d.node for d in decisions}, {149 % 4})
                self.assertEqual(sorted(d.remaining for d in decisions if d.allowed), list(range(20)))
                self.assertEqual(sum(not d.allowed for d in decisions), 380)
                self.assertEqual(sum(stats(ep)["keys"] for ep in peers), 1)

    def test_misdirected_request_does_not_spend(self):
        with local_nodes(4, 1, limit=1, window_ms=60000) as peers:
            for node in [0, 2, 3]:
                code, _, data = check(peers[node], "user/42")
                self.assertEqual((code, data["owner"]), (421, 1))
                self.assertEqual(stats(peers[node])["keys"], 0)
            self.assertEqual(check(peers[1], "user/42")[0], 200)
            code, headers, data = check(peers[1], "user/42")
            self.assertEqual(code, 429)
            self.assertFalse(data["allowed"])
            self.assertGreater(data["retry_after_ms"], 0)
            self.assertEqual(int(headers["Retry-After"]), (data["retry_after_ms"] + 999) // 1000)
            self.assertEqual(headers["Cache-Control"], "no-store")

    def test_per_user_and_normalized_ip_routing(self):
        with local_nodes(4, 2, limit=1, window_ms=60000) as peers, Client(peers) as client:
            for kind, value in [("user", 1), ("ip", "0.0.0.1"), ("ip", "::1"),
                                ("ip", "2001:db8::7"), ("user", 2**64 - 1)]:
                self.assertTrue(client.check(kind, value).allowed)
                self.assertFalse(client.check(kind, value).allowed)
            for equivalent in ["::ffff:0.0.0.1", "2001:0db8:0:0:0:0:0:7"]:
                node, _ = route("ip", equivalent, 4)
                self.assertEqual(check(peers[node], "ip/" + equivalent)[0], 429)
            self.assertEqual(sum(stats(ep)["keys"] for ep in peers), 5)

    def test_window_policies(self):
        for policy in ("sliding", "token"):
            with self.subTest(policy=policy), local_nodes(1, 2, policy, 2, 800) as peers, Client(peers) as c:
                self.assertTrue(c.check("user", 7).allowed)
                self.assertTrue(c.check("user", 7).allowed)
                self.assertFalse(c.check("user", 7).allowed)
                time.sleep(.47)
                decision = c.check("user", 7)
                self.assertEqual(decision.allowed, policy == "token")
                time.sleep(.41)
                self.assertTrue(c.check("user", 7).allowed)
                self.assertEqual(c.check("user", 7).allowed, policy == "sliding")
                self.assertFalse(c.check("user", 7).allowed)

    def test_denials_do_not_extend_sliding_window(self):
        with local_nodes(1, 1, "sliding", 1, 300) as peers, Client(peers) as c:
            self.assertTrue(c.check("user", 7).allowed)
            time.sleep(.19)
            self.assertFalse(c.check("user", 7).allowed)
            time.sleep(.16)
            self.assertTrue(c.check("user", 7).allowed)

    def test_full_table_does_not_evict_live_limits_and_reclaims_idle_keys(self):
        with local_nodes(1, 1, "sliding", 1, 500, max_keys=1) as peers:
            ep = peers[0]
            self.assertEqual(check(ep, "user/1")[0], 200)
            self.assertEqual(check(ep, "user/2")[0], 503)
            self.assertEqual(check(ep, "user/1")[0], 429)
            with Client(peers) as c, self.assertRaises(Unavailable):
                c.check("user", 2)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and stats(ep)["keys"]:
                time.sleep(.05)
            self.assertEqual(stats(ep)["expired"], 1)
            self.assertEqual(check(ep, "user/2")[0], 200)

    def test_fail_closed(self):
        with local_nodes(2, 1) as peers, socket.socket() as unavailable:
            unavailable.bind(("127.0.0.1", 0))
            with Client([peers[0], unavailable.getsockname()]) as c, self.assertRaises(Unavailable):
                c.check("user", 42)
            self.assertEqual(stats(peers[0])["keys"], 0)

    def test_invalid_keys_and_read_only_methods_do_not_charge(self):
        with local_nodes(1, 1) as peers:
            for path in ["user/", "user/00", "user/18446744073709551616", "user/-1",
                         "ip/999.0.0.1", "ip/fe80::1%eth0", "ip/::xyz", "other/42"]:
                self.assertEqual(check(peers[0], path)[0], 400)
            for method in ("GET", "HEAD", "PUT"):
                code, headers, _ = check(peers[0], "user/4", method)
                self.assertEqual((code, headers["Allow"]), (405, "POST"))
            self.assertEqual(stats(peers[0])["keys"], 0)
