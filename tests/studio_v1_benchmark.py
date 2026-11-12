"""Disposable synthetic worker latency measurements for the v1 release gates."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
import shutil
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import server  # noqa: E402


def measure(project: Path, path: str, content: str, *, samples: int = 40) -> dict:
    client = server.LintClient(project)
    position = {"line": len(content.split("\n")) - 2, "character": 11}
    result = {}
    try:
        for action in ("diagnostics", "completion"):
            buffer = content if action == "completion" else content.replace("SELECT o. ", "SELECT o.amount ")
            payload = {"path": path, "content": buffer, "position": position}
            started = time.perf_counter()
            reply = client.request(action, payload)
            cold = (time.perf_counter() - started) * 1000
            assert "unavailable" not in reply, reply
            values = []
            for version in range(samples):
                started = time.perf_counter()
                reply = client.request(action, payload, version=version)
                values.append((time.perf_counter() - started) * 1000)
                assert "unavailable" not in reply, reply
                if action == "completion":
                    assert reply["items"], reply
            ordered = sorted(values)
            result[action] = {
                "first_request_ms": round(cold, 3), "warm_samples": samples,
                "warm_p50_ms": round(ordered[math.ceil(samples * .5) - 1], 3),
                "warm_p95_ms": round(ordered[math.ceil(samples * .95) - 1], 3),
                "warm_max_ms": round(max(values), 3),
                "samples_ms": [round(value, 3) for value in values],
            }
    finally:
        client.close()
    return result


def main() -> None:
    with tempfile.TemporaryDirectory(prefix="studio-v1-benchmark-") as temporary:
        root = Path(temporary)
        demo = root / "demo"
        shutil.copytree(ROOT / "demo", demo,
                        ignore=shutil.ignore_patterns("target", ".seeknal", "logs", "__pycache__"))
        content = "kind: transform\nname: completion_bench\ninputs:\n  - ref: source.orders\ntransform: |\n  SELECT o. FROM source.orders o\n"
        demo_result = measure(demo, "seeknal/transforms/clean_orders.yml", content)
        large = root / "large"
        sources = large / "seeknal" / "sources"
        sources.mkdir(parents=True)
        for number in range(1999):
            (sources / f"node_{number}.yml").write_text(
                f"kind: source\nname: node_{number}\ncolumns:\n  amount:\n    dtype: integer\n"
            )
        (sources / "orders.yml").write_text("kind: source\nname: orders\ncolumns:\n  amount:\n    dtype: integer\n")
        large_result = measure(large, "seeknal/transforms/bench.yml", content)
        receipt = {
            "measurement": "LintClient request through JSONL worker; includes fresh file-signature scan; excludes HTTP and rendering",
            "cold_condition": "first diagnostics starts worker/index; first completion follows warmed diagnostics",
            "python": str(server.PYTHON), "seeknal_version": server.seeknal_version(),
            "source_sha256": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest()
                              for name in ("server.py", "engine_bridge.py", "studio_lint.py")},
            "demo": demo_result, "generated_2000_files": large_result,
        }
        destination = ROOT / "evidence" / "studio-v1" / "worker-latency.json"
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(receipt, indent=2) + "\n")
        print(json.dumps({key: receipt[key] for key in ("demo", "generated_2000_files")}, indent=2))
        assert demo_result["diagnostics"]["warm_p95_ms"] < 60, "demo warm lint exceeds 60 ms"
        assert large_result["diagnostics"]["warm_p95_ms"] < 300, "2,000-file warm lint exceeds 300 ms"


if __name__ == "__main__":
    main()
