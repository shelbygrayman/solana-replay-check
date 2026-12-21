"""Deterministic correctness and timing benchmark. No network calls."""
import argparse
import json
import platform
import statistics
import sys
import time
from collections import Counter

from replay_check import audit

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"


def token(i, width=87):
    digits = ""
    while i:
        i, r = divmod(i, 58)
        digits = ALPHABET[r] + digits
    return "2" * (width - 8) + digits.rjust(8, "1")


def fixture(count=1000, width=100):
    blocks, rows = [], []
    parent = 900
    for i in range(count):
        n = parent + (2 if i % 10 == 1 else 1)
        ids = [token(i * width + j + 1) for j in range(width)]
        blocks.append(dict(slot=n, parentSlot=parent, blockhash=token(n, 43),
                           previousBlockhash=token(parent, 43), signatures=ids))
        rows.extend(dict(slot=n, signature=s) for s in ids)
        parent = n
    return dict(after=900, through=parent, commitment="finalized",
                scope="all", blocks=blocks), rows


def count_only(doc, rows):
    counts = Counter(r["slot"] for r in rows)
    return {b["slot"] for b in doc["blocks"]
            if counts.pop(b["slot"], 0) != len(b["signatures"])} | set(counts)


def measure(func, repeats):
    func()
    times = []
    for _ in range(repeats):
        start = time.perf_counter_ns()
        value = func()
        times.append(round((time.perf_counter_ns() - start) / 1e6, 3))
    return value, dict(median_ms=statistics.median(times), runs_ms=times)


def benchmark():
    doc, clean = fixture()
    clean = json.loads(json.dumps(clean))
    rows = clean.copy()
    truth = set()
    for i in range(0, 1000, 10):
        # Four disjoint faults per group. Apply deletions last to preserve offsets.
        j = i * 100
        rows[j] = rows[j + 1].copy()
        rows[j + 100] = dict(slot=rows[j + 100]["slot"], signature=token(200000 + i))
        truth.update(rows[k]["slot"] for k in (j, j + 100, j + 200, j + 300))
    for i in reversed(range(0, 1000, 10)):
        j = i * 100
        rows.insert(j + 300, rows[j + 300].copy())
        del rows[j + 200]

    def by_id(data):
        result = audit(doc, data)
        return {issue["slot"] for issue in result["issues"]}

    report = dict(python=sys.version.split()[0], system=platform.system(),
                  machine=platform.machine(), blocks=1000, expected_ids=len(clean),
                  stored_rows=len(rows), affected_blocks=len(truth))
    for name, fn in [("count_only", lambda data: count_only(doc, data)),
                     ("replay_check", by_id)]:
        bad, timing = measure(lambda: fn(rows), 7)
        false_alarms = fn(clean)
        if false_alarms or bad - truth or len(bad) != (400 if name == "replay_check" else 200):
            raise RuntimeError(f"{name} failed correctness check")
        report[name] = dict(detected=len(bad & truth), missed=len(truth - bad),
                            clean_false_alarms=len(false_alarms), **timing)
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--example", action="store_true", help="write example files here")
    args = parser.parse_args()
    if args.example:
        doc, rows = fixture(3, 2)
        with open("reference.json", "x") as out:
            print(json.dumps(doc, indent=2), file=out)
        with open("stored.jsonl", "x") as out:
            rows[2] = rows[3].copy()
            for row in rows:
                print(json.dumps(row), file=out)
    else:
        benchmark()
