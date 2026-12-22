"""One local benchmark at a time, readable by dashboard and CLI processes."""
import fcntl
import json
import os
from pathlib import Path
import threading
import uuid

from nodes import ROOT


class Busy(Exception):
    pass


class Cancelled(Exception):
    pass


def directory():
    return Path(os.environ.get("SR_LIVE_DIR", ROOT / "build" / "live"))


def snapshot():
    folder = directory()
    try:
        data = json.loads((folder / "latest.json").read_bytes())
    except FileNotFoundError:
        return {"phase": "idle", "samples": []}
    if data["phase"] in ("warmup", "running"):
        # A killed CLI cannot publish a final status. Never leave a stale run
        # looking live after its lock has been released.
        with (folder / "run.lock").open("a") as probe:
            try:
                fcntl.flock(probe, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return data
            data = json.loads((folder / "latest.json").read_bytes())
            if data["phase"] in ("warmup", "running"):
                data.update(phase="error", error="Benchmark interrupted")
    return data


class Live:
    def __init__(self, args, source):
        self.folder = directory()
        self.folder.mkdir(parents=True, exist_ok=True)
        self.cancel = threading.Event()
        self.state = dict(id=uuid.uuid4().hex, source=source, phase="warmup",
                          duration=args.seconds, nodes=args.nodes, policy=args.policy,
                          connections=args.connections, pipeline=args.pipeline, samples=[],
                          target=args.min_rps, min_allowed=args.min_allowed)
        self.lock = (self.folder / "run.lock").open("a")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock.close()
            raise Busy("Another load test is running") from None
        try:
            self.publish()
        except BaseException:
            self.lock.close()
            raise

    def publish(self, **updates):
        self.state.update(updates)
        temp = self.folder / "next.json"
        temp.write_text(json.dumps(self.state, separators=(",", ":")))
        temp.replace(self.folder / "latest.json")

    def sample(self, frame):
        self.state["samples"].append(frame)
        self.publish(phase="running")

    def execute(self, runner, args):
        try:
            result = runner(args, self)
            self.publish(phase="complete", report=result)
            return result
        except (Cancelled, KeyboardInterrupt):
            self.publish(phase="stopped")
            raise
        except Exception as error:
            self.publish(phase="error", error=str(error))
            raise
        finally:
            self.lock.close()
