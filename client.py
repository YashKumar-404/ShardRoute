"""Reference client. Use one Client per thread and a stable, ordered endpoint list."""
from dataclasses import dataclass
import http.client
import ipaddress
import json

MASK = (1 << 64) - 1


def mix(x):
    x = (x + 0x9E3779B97F4A7C15) & MASK
    x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & MASK
    x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & MASK
    return x ^ (x >> 31)


def route(kind, value, nodes):
    if not 1 <= nodes <= 256:
        raise ValueError("expected 1..256 nodes")
    raw = str(value)
    if kind == "user":
        if not raw.isascii() or not raw.isdecimal() or len(raw) > 20:
            raise ValueError("expected an unsigned decimal user ID")
        key = int(raw)
        if key > MASK or str(key) != raw:
            raise ValueError("expected a canonical uint64")
        slot = mix(key)
    elif kind == "ip":
        if "%" in raw:
            raise ValueError("IPv6 zone identifiers are unsupported")
        ip = ipaddress.ip_address(raw)
        if ip.version == 6 and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        raw = str(ip)
        key = int(ip)
        slot = mix((key & MASK) ^ mix(key >> 64) ^ (1 if ip.version == 4 else 2))
    else:
        raise ValueError("expected user or ip")
    return (slot & 255) % nodes, f"{kind}/{raw}"


class Unavailable(Exception):
    """Indeterminate outcome. Refuse the operation and do not retry automatically."""


@dataclass(frozen=True)
class Decision:
    allowed: bool
    key: str
    node: int
    limit: int
    remaining: int
    reset_in_ms: int
    retry_after_ms: int


class Client:
    def __init__(self, endpoints, timeout=2):
        endpoints = tuple(endpoints)
        if not 1 <= len(endpoints) <= 256 or len(set(endpoints)) != len(endpoints):
            raise ValueError("expected distinct (host, port) pairs")
        self.connections = [http.client.HTTPConnection(*ep, timeout=timeout) for ep in endpoints]

    def check(self, kind, value):
        owner, key = route(kind, value, len(self.connections))
        conn = self.connections[owner]
        try:
            conn.request("POST", "/v1/limit/" + key, body=b"")
            response = conn.getresponse()
            payload = response.read(4096)
            if response.status not in (200, 429):
                raise Unavailable(f"owner {owner} returned HTTP {response.status}")
            decision = Decision(**json.loads(payload))
            if (decision.allowed is not (response.status == 200) or
                    decision.key != key or decision.node != owner or
                    not 0 <= decision.remaining < decision.limit or
                    (decision.retry_after_ms == 0) != decision.allowed):
                raise Unavailable("inconsistent decision")
            return decision
        except Unavailable:
            conn.close()
            raise
        except (OSError, http.client.HTTPException, ValueError, TypeError) as exc:
            conn.close()
            raise Unavailable(f"owner {owner} unavailable") from exc

    def close(self):
        for conn in self.connections:
            conn.close()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.close()
