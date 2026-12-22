"""Audit the recorded raw benchmark data and the local source versions."""
import hashlib
import json
from pathlib import Path

root = Path(__file__).resolve().parents[1]
for name in ("token", "sliding", "token-sequential"):
    data = json.loads((root / "results" / (name + ".json")).read_text())
    for filename, digest in data["source_sha256"].items():
        assert hashlib.sha256((root / filename).read_bytes()).hexdigest() == digest, filename
    assert data["passed"] and data["reconciled"] and data["errors"] == 0
    assert data["verified"] == data["allowed"] + data["denied"]
    assert data["verified"] == sum(data["per_second"]) + data["drain_responses"]
    assert 0 <= data["allowed"] - sum(data["allowed_per_second"]) <= data["drain_responses"]
    assert abs(data["verified"] / data["seconds"] - data["rps"]) < 1
    assert len(data["by_node"]) == data["nodes"] == 4
    for category in ("allowed", "denied"):
        assert sum(n[category] for n in data["by_node"]) == data[category]
    if name != "token-sequential":
        assert len(data["per_second"]) == len(data["allowed_per_second"]) == 60
        assert min(data["per_second"]) == data["min_second"] >= 1000000
        assert min(data["allowed_per_second"]) == data["min_allowed_second"] >= 1000000
    print(f"{name}: {data['verified']:,} decisions, {data['rps']:,.0f}/s, verified")
