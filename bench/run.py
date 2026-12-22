#!/usr/bin/env python3
"""Launch isolated limiter nodes on loopback, check it, measure it and stop them."""
import argparse
import datetime
import hashlib
import json
import os
from pathlib import Path
import platform
import select
import time
import subprocess
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from nodes import local_nodes, stats
from bench.live import Live, Busy, Cancelled


def number(maximum):
    def convert(s):
        value = int(s)
        if not 1 <= value <= maximum:
            raise argparse.ArgumentTypeError(f"must be in 1..{maximum}")
        return value
    return convert


def stream(cmd, seconds, live):
    deadline = time.monotonic() + seconds + 20
    data = b""
    result = None
    with subprocess.Popen([*cmd, "--stream"], stdout=subprocess.PIPE) as process:
        try:
            while True:
                if live.cancel.is_set():
                    raise Cancelled()
                if time.monotonic() > deadline:
                    raise RuntimeError("Load test timed out")
                if not select.select([process.stdout], [], [], 0.1)[0]:
                    continue
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                data += chunk
                while b"\n" in data:
                    line, data = data.split(b"\n", 1)
                    frame = json.loads(line)
                    if "second" in frame:
                        live.sample(frame)
                    else:
                        result = frame
            if process.wait(timeout=3) or data or not result:
                raise RuntimeError("Load generator failed. See the terminal for details.")
        finally:
            if process.poll() is None:
                process.kill()
    samples = live.state["samples"]
    if (len(samples) != seconds or
            [s["rps"] for s in samples] != result["per_second"] or
            [s["allowed"] for s in samples] != result["allowed_per_second"]):
        raise RuntimeError("Live counts disagree with report")
    for second, sample in enumerate(samples, 1):
        if (sample["second"] != second or sample["allowed"] + sample["denied"] != sample["rps"]
                or any(sum(n[k] for n in sample["by_node"]) != sample[k]
                       for k in ("allowed", "denied", "rps"))):
            raise RuntimeError("Inconsistent live node totals")
    for entry in result["by_node"]:
        for k in ("allowed", "denied"):
            measured = sum(s["by_node"][entry["node"]][k] for s in samples)
            if measured > entry[k]:
                raise RuntimeError("Inconsistent live decision counts")
    return result


def run(args, live=None):
    with local_nodes(args.nodes, args.workers, args.policy) as endpoints:
        ports = ",".join(str(port) for _, port in endpoints)
        cmd = [ROOT / "build/load", ports, str(args.seconds),
               str(args.connections), str(args.pipeline)]
        result = (stream(cmd, args.seconds, live) if live else
                  json.loads(subprocess.check_output(cmd, timeout=args.seconds + 20)))
        for entry, address in zip(result["by_node"], endpoints, strict=True):
            info = stats(address)
            if (entry["node"] != info["node"] or info["full"] or
                    entry["including_warmup"] != [info["allowed"], info["denied"]]):
                raise RuntimeError(f"owner counts disagree on node {entry['node']}")
            entry["active_keys"] = info["keys"]
            entry["expired"] = info["expired"]
    if (result["verified"] != result["allowed"] + result["denied"] or
            len(result["per_second"]) != args.seconds):
        raise RuntimeError("inconsistent measurements")
    tail = result["verified"] - sum(result["per_second"])
    if not 0 <= tail <= args.connections * args.pipeline or result["errors"]:
        raise RuntimeError("inconsistent response counts")
    result["drain_responses"] = tail
    result["min_second"] = min(result["per_second"])
    attempts = (4096 // args.pipeline) * args.pipeline
    result["distinct_users"] = args.connections * (attempts - (attempts + 3) // 4) + args.nodes
    result["traffic"] = "Every fourth request shares one hot user per node, others cycle per connection"
    result["nodes"] = args.nodes
    result["workers_per_node"] = args.workers
    result["policy"] = args.policy
    result["limit"] = 100
    result["window_ms"] = 1000
    result["min_allowed_second"] = min(result["allowed_per_second"])
    result["min_allowed_target"] = args.min_allowed
    result["allowed_rps"] = round(result["allowed"] / result["seconds"], 2)
    result["reconciled"] = True
    result["target_rps"] = args.min_rps
    result["passed"] = (min(result["min_second"], result["rps"]) >= args.min_rps and
                        min(result["min_allowed_second"], result["allowed_rps"]) >= args.min_allowed and
                        result["allowed"] > 0 and result["denied"] > 0)
    return result


def measure(args, live=None):
    cpu = next((line.split(":", 1)[1].strip() for line in Path("/proc/cpuinfo").read_text().splitlines()
                if line.startswith("model name")), platform.machine())
    files = ["src/main.cpp", "src/http.hpp", "src/limiter.hpp", "nodes.py", "bench/load.cpp", "bench/run.py", "bench/live.py", "Makefile"]
    return {
        "started_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "system": platform.system() + " " + platform.release(),
        "cpu": cpu,
        "visible_cpus": len(os.sched_getaffinity(0)),
        "transport": "HTTP/1.1 over TCP 127.0.0.1, keep-alive, no TLS",
        "route": "POST /v1/limit/user/{id}",
        "source_sha256": {path: hashlib.sha256((ROOT / path).read_bytes()).hexdigest() for path in files},
        **run(args, live),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--nodes", type=number(16), default=4)
    parser.add_argument("--workers", type=number(32), default=1, help="threads per owner")
    parser.add_argument("--policy", choices=["token", "sliding"], default="token")
    parser.add_argument("--min-allowed", type=number(10**9), default=0,
                        help="also require this many successful admissions per second")
    parser.add_argument("--connections", type=number(128), default=16)
    parser.add_argument("--seconds", type=number(300), default=10)
    parser.add_argument("--pipeline", type=number(512), default=16)
    parser.add_argument("--min-rps", type=number(10**9), default=0,
                        help="fail if the average or any full second misses this threshold")
    parser.add_argument("--live", action="store_true", help="publish live samples to the local dashboard")
    parser.add_argument("--out", type=Path, help="save a JSON report")
    args = parser.parse_args()
    if args.connections < args.nodes or args.connections % args.nodes:
        parser.error("use an equal positive number of connections per node")
    if args.connections // args.nodes > 20:
        parser.error("at most 20 connections per node to fit the benchmark key budget")
    try:
        report = Live(args, "terminal").execute(measure, args) if args.live else measure(args)
    except Busy as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        return 130
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
