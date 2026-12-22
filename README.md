# ShardRoute

A C++20 rate limiter for Linux. Give it a user ID or IP address and it returns an allow decision or HTTP 429 with a retry time. Each key maps to one owner, so multiple application servers can share a quota without a database lookup on every request.

[Quick start](#quick-start) · [Benchmark results](#benchmark-results) · [HTTP API](#http-api) · [Python client](#python-client) · [OpenAPI](openapi.yaml)

## Benchmark results

**Both policies admitted over 1 million requests in every measured second.** The slowest second had 2,491,972 admissions for token bucket and 2,141,080 for sliding window. Rejected requests are counted separately.

![Allowed requests per second over 60 seconds for both rate limiters, with a dashed line at one million](docs/throughput.svg)

| Metric | [Token bucket](results/token.json) | [Sliding window](results/sliding.json) | [Token bucket, no pipelining](results/token-sequential.json) |
| --- | ---: | ---: | ---: |
| Timed run | 60 s | 60 s | 30 s |
| Requests per batch | 16 | 16 | 1 |
| Average decisions/s | 3,867,891 | 3,283,848 | 354,136 |
| Average allowed/s | 2,901,318 | 2,463,286 | 266,002 |
| Lowest allowed in one second | 2,491,972 | 2,141,080 | 222,994 |
| Verified responses | 232,077,232 | 197,032,176 | 10,624,254 |
| Allowed (200) | 174,081,924 | 147,798,124 | 7,980,193 |
| Rate limited (429) | 57,995,308 | 49,234,052 | 2,644,061 |
| Validation errors | 0 | 0 | 0 |
| p50 batch latency | 55 µs | 64 µs | 37 µs |
| p95 batch latency | 117 µs | 138 µs | 87 µs |
| p99 batch latency | 162 µs | 180 µs | 148 µs |

**What the numbers mean.** These are aggregate HTTP/1.1 results from four processes and 16 persistent connections on a single Linux host. The client and servers shared the CPU. Latency covers the complete batch, including response validation. With just one request in flight per connection, token bucket averaged 354,136 decisions/s. Networked deployments, TLS and application work can change these results.

<details>
<summary>Hardware, workload and counting rules</summary>

Local Linux 6.18.64, AMD EPYC 9V74, nine visible logical CPUs, G++ 14.2 with -O3. The server and load generator shared one machine. Each run used four processes with one worker each, 16 persistent TCP connections and a two-second excluded warm-up. Results are aggregate across owners. Ports were selected before the timed runs. Both 60-second tests were initiated via the dashboard API with live telemetry enabled. The 30-second comparison used the terminal with live telemetry enabled.

The C++ load client exercises `POST /v1/limit/user/{id}` directly, with 100 permits per 1,000 ms. Every fourth request targets one heavily contended ID per node. The rest cycle through 49,152 additional users. The client precomputes the request corpus and routing. The server parses and verifies ownership, computes the decision and updates state for every request.

The closed-loop client sends a batch of distinct HTTP operations, then waits for every reply before sending the next batch. It checks response order, HTTP status, body length, key, owner, decision flags, remaining quota and timing bounds. The Python harness reconciles client counts including warm-up with each owner's independent counters. Incorrect replies, timeouts, dropped connections, capacity errors and counter mismatches fail the run. Integration tests separately check the exact number of permits under contention.

Per-second counters credit complete verified batches at completion time. Overall throughput includes the last in-flight batches and their drain time. Percentiles measure entire batches, including validation, in microsecond bins capped at 100,000 µs. The maximum is uncapped. These results do not predict the throughput of a sequential Python client, the dashboard, an open-loop workload or a multi-host deployment.

</details>

## Quick start

Use Linux or Ubuntu on WSL2 with a C++20 compiler, GNU Make and Python 3.10+. On Ubuntu 24.04, install the prerequisites with `sudo apt install build-essential python3 git curl`.

```sh
git clone https://github.com/YashKumar-404/ShardRoute.git
cd ShardRoute
make -j2
make cluster
```

Open [localhost:8090](http://localhost:8090) and select **Start Load Test**. Watch live throughput, p50/p95/p99 latency and per-node traffic. To see a quota in action, open **Quota demo** and click **Burst × 10** for user 42. A fresh demo allows five requests and limits the next five.

### Reproduce the benchmark

Run these commands in a second terminal from the same project directory. The first two tests update the dashboard and fail if either the average or any full second falls below 1 million decisions or 1 million admissions per second.

```sh
make verify
python3 bench/run.py --live --policy sliding --seconds 60 --pipeline 16 --min-rps 1000000 --min-allowed 1000000 --out build/sliding.json
python3 bench/run.py --live --seconds 30 --pipeline 1 --out build/sequential.json
```

Run `python3 results/check.py` to verify the saved reports against their source hashes. Run `make test` for the integration suite and `make sanitize` to repeat it with AddressSanitizer and UndefinedBehaviorSanitizer.

<details>
<summary>Dashboard controls, HTTP endpoints and optional browser test</summary>

### Benchmark

Choose **Token bucket** or **Sliding window** and 10, 30 or 60 seconds. Click **Start Load Test**. After two seconds of warm-up, the first point appears at the end of the first measured second. The load generator runs at full speed on loopback. It can keep several CPU cores busy.

- **Throughput** shows verified requests, permits (HTTP 200) and policy denials (HTTP 429) for each full second. **Batch latency** plots p50, p95 and p99 in microseconds from sending a batch through validating all 16 replies. Hover over any interval for exact values.
- **Per-node performance** shows requests per second, grants, denials and share of traffic. During a run, counts cover the most recent full second. On completion the cards and node table switch to averages and totals for the timed run, including the final in-flight batches. Charts keep the individual full seconds.
- **Passed** requires both overall and accepted throughput to reach at least 1 million per second on average and in every full second, with correct replies and reconciled counts. A missed target still produces a report. **Download JSON** saves the samples, configuration and final report.
- **Stop test** releases the temporary workers and keeps partial samples. Reload or reopen the page to see the latest run. Only one live benchmark can run per project folder. A new run replaces the previous snapshot.
- To start from a second terminal in the same folder, run `make verify` for the 60-second test or `make bench` for a 10-second measurement without thresholds. Both update this page. Stop terminal runs with Ctrl+C in that terminal. Custom runs can use `python3 bench/run.py --live --policy sliding --seconds 30`.

The benchmark starts four temporary owner processes at 100 requests per key per second. It makes direct HTTP requests to those processes. The dashboard reads a local snapshot from `build/live/latest.json` twice per second during a run. No user-supplied network target is accepted. The read-only endpoint is `GET /benchmark`. To start a run, send JSON such as `{"policy":"token","seconds":10}` to `POST /benchmark/start`. To stop it, POST the returned JSON containing the run ID to `/benchmark/stop`.

### Quota demo

Select **Quota demo**. Wait for all four demo owners to come online. Leave the user ID at 42 and press **Burst × 10**. On a fresh cluster you should see **5 allowed** and **5 limited**. The default demo policy refills one token every two seconds. Try the IP selector to exercise a separate quota. Benchmark traffic leaves these quotas untouched.

The console is a local demonstration client. It starts four independent C++ processes on 127.0.0.1 ports 8081 through 8084. Ctrl+C stops the demo. To try an exact rolling window instead, stop it and run

```sh
python3 demo.py --policy sliding --limit 5 --window-ms 10000
```

- Optional browser check after building, with ports 8081–8084 and 8090 free, is `python3 tests/browser_check.py`. It requires Python Playwright and Chromium. Set `CHROMIUM` to the executable path if using a system installation. These dependencies are only for UI automation.

</details>

## HTTP API

### Send a request directly

On the four-node demo, user 42 maps to virtual shard 149 and node 1 on port 8082. In a second Ubuntu terminal, run

```sh
curl -i -X POST http://127.0.0.1:8082/v1/limit/user/42
curl -s http://127.0.0.1:8082/v1/stats
```

A fresh token bucket returns

```json
{"allowed":true,"key":"user/42","node":1,"limit":5,"remaining":4,"reset_in_ms":2000,"retry_after_ms":0}
```

When exhausted, the API returns HTTP 429 with `allowed: false`, a millisecond retry estimate and a `Retry-After` header rounded up to seconds. Other callers can claim newly available quota. `reset_in_ms` estimates time to a completely full quota if there are no further admissions.

| Route | Behavior |
| --- | --- |
| `POST /v1/limit/user/{id}` | Spend one unit for a canonical unsigned decimal uint64 |
| `POST /v1/limit/ip/{address}` | Spend one unit for an IPv4 or IPv6 literal |
| `GET /v1/stats` | Node topology, policy, live keys and cumulative decision, expiry and capacity counters |
| `GET /v1/shard/{id}` | Original deterministic shard lookup with no quota cost |
| `GET /healthz` | Node liveness only |

Checks use empty POST requests because they change state. The service supports a limited HTTP/1.1 subset with persistent connections, pipelining and HEAD on read-only routes. The 8 KiB request header cap includes the request line. Bodies, transfer encoding, duplicate length fields, query parameters on keys and IPv6 zone suffixes are unsupported. See [openapi.yaml](openapi.yaml).

| Status | Meaning |
| --- | --- |
| 200 | Permit granted, or a read succeeded |
| 429 | Denied by policy. No permit spent |
| 421 | Wrong node. Inspect the zero-based `owner` field and fix the membership configuration |
| 503 | Key table full. No live quota is discarded to admit a new key |
| 400 / 404 / 405 / 431 | Bad request, unknown path, unsupported method or oversized header |

## Python client

Use one [client](client.py) per thread with the same ordered list of owners everywhere. The owner list may contain private hostnames instead of localhost. This client is a synchronous integration example. It does not implement a pipelined connection pool.

```python
from client import Client, Unavailable

owners = [("127.0.0.1", port) for port in range(8081, 8085)]
with Client(owners, timeout=1) as limiter:
    try:
        result = limiter.check("user", 42)
        # Or use limiter.check("ip", "2001:db8::7") for an IP policy.
    except Unavailable:
        print("503 — quota state unavailable")
    else:
        if result.allowed:
            print("Continue", result.remaining)
        else:
            print("429 — retry in", result.retry_after_ms, "ms")
```

Only admit the operation on an explicit successful decision. A timeout can happen after a permit was spent, so the client raises `Unavailable` without retrying on a different node. Validate input before calling. The client raises `ValueError` on malformed keys.

## How decisions stay consistent

1. The caller supplies an authenticated user ID or an IP obtained by the trusted backend. The limiter does not infer identity from request headers. IP literals are normalized to address bytes and IPv4-mapped IPv6 addresses share the same quota as IPv4.
2. The client hashes the key to one of 256 virtual shards, then routes to `shard % node_count`. The owner independently verifies the mapping. State uses the full key, including the user or IP namespace. A hash collision cannot merge two quotas.
3. A lock per virtual shard serializes quota updates across threads. Time is read from a monotonic clock under that lock. Worker threads share one listener and keep independent epoll sets and connection buffers.
4. **Token bucket** starts full and continuously refills at `limit / window`. Integer credits preserve fractional tokens. **Sliding window** stores accepted timestamps in a bounded per-key ring and drops events at or before the left boundary. Denials never spend permits.
5. A worker removes keys after a full idle window, checking about once per second. At that point both policies already grant a full quota. Capacity can temporarily be exhausted until the next sweep.

**Operational boundaries.** Membership is static. Keep exactly one authoritative instance per node index and use identical policy settings. Restarting an owner resets its in-memory counters and quotas. There is no replication, consensus or automatic rebalancing. Losing a node makes its keys unavailable. For planned membership or policy changes, stop admission, wait a full old window and restart all nodes and callers with the new configuration. Avoid round-robin load balancing across owners.

The service is intended for trusted backends on private networks. It has no built-in TLS, authentication or durable state. Keep public clients away from owner and dashboard ports. The benchmark excludes external network latency, TLS, upstream work, storage, proxies and replication. There are no paid APIs or hosted dependencies. Hardware, electricity and any infrastructure you choose to run are outside the software.

## Configuration

`make run` starts a single node on localhost port 8080. Or use `./build/shardroute PORT WORKERS` with 1–32 worker threads. A standalone server accepts these environment variables.

| Variable | Default | Meaning |
| --- | --- | --- |
| SR_BIND | 127.0.0.1 | Listen IPv4 address |
| SR_NODES | 1 | Fixed cluster size, 1–256 |
| SR_NODE | 0 | Owner index from 0 to SR_NODES minus one |
| SR_POLICY | token | token or sliding |
| SR_LIMIT | 100 | Burst capacity or rolling-window maximum, 1–10,000 |
| SR_WINDOW_MS | 1000 | Window length, 1–86,400,000 ms |
| SR_MAX_KEYS | 65536 | Per-process key cap, 1–1,000,000 |

In sliding mode the product of limit and key cap cannot exceed 16 million timestamps. The benchmark and native demo launchers explicitly set their own configuration. To run multiple machines, assign distinct SR_NODE values and bind each node to its private address. The application should use the same address order everywhere.

### Optional Docker Compose

With Docker Engine and Compose available, stop any running native demo and use `docker compose up --build`. The dashboard and four published owner ports bind to host loopback. For sliding windows run `SR_POLICY=sliding docker compose up --build`. Shut down with `docker compose down`. The first build needs network access to download the base images. Load tests launched in the browser run inside the dashboard container, using a temporary filesystem for snapshots. A separate host-side CLI uses its own snapshot directory.
