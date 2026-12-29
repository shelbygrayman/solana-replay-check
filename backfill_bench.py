"""Benchmark sparse and widespread loss against a full replay. No network calls."""
import gc
import json
import platform

from benchmark import measure
from backfill import plan, recover, select
from filter_bench import fixture, capture_blocks


def benchmark():
    blocks, clean, _ = fixture(500, 80)
    doc = capture_blocks(blocks)
    refs = sorted(doc["blocks"], key=lambda b: b["slot"])
    raw = {n: json.dumps(b, separators=(",", ":")).encode() for n, b in blocks.items()}
    report = dict(python=platform.python_version(), system=platform.system(),
                  machine=platform.machine(), blocks=len(blocks), expected_ids=len(clean))
    for name, interval, width in [("clean", 0, 0), ("sparse", 25, 5), ("dense", 1, 1)]:
        dropped = {i for i in range(len(clean))
                   if interval and (i // 30) % interval == 0 and i % 30 < width}
        stored = [row for i, row in enumerate(clean) if i not in dropped]
        truth = {(clean[i]["slot"], clean[i]["signature"]) for i in dropped}
        affected = {n for n, sig in truth}

        def run(targeted):
            calls = []
            result = plan(doc, stored)
            gaps = result["gaps"]

            def fetch(method, params):
                calls.append(params[0])
                return json.loads(raw[params[0]])

            if targeted:
                rows = list(recover(doc, gaps, fetch, limit=len(blocks)))
            else:
                rows = []
                for ref in refs:
                    n = ref["slot"]
                    rows.extend(select(ref, fetch("getBlock", [n]), set(gaps.get(n, [])), False))
            return rows, calls

        case = dict(missing=len(truth))
        for method, targeted in [("full_window", False), ("targeted", True)]:
            (rows, calls), timing = measure(lambda: run(targeted), 7)
            if calls != sorted(affected if targeted else blocks):
                raise RuntimeError("wrong blocks requested")
            if len(rows) != len(truth) or {(r["slot"], r["signature"]) for r in rows} != truth:
                raise RuntimeError("incorrect payload selection")
            case[method] = dict(calls=len(calls), bytes_read=sum(len(raw[n]) for n in calls),
                                **timing)
        report[name] = case
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    # The fixtures are acyclic. Exclude unrelated collection pauses as timeit does.
    gc.disable()
    benchmark()
