"""Compare count, storage and receipt checks on identical synthetic windows."""
import json
import platform
from io import StringIO

from benchmark import count_only, fixture, measure, token
from receipts import compare, rows
from replay_check import audit, decode


def scenario():
    doc, clean = fixture(1000, 100)
    received, stored = clean.copy(), clean.copy()
    expected = {}
    for i in range(0, len(clean), 100):
        case = (i // 100) % 10
        if case >= 5:
            continue
        n = clean[i]["slot"]
        other = dict(slot=n, signature=token(200000 + i))
        if case == 0:
            received[i] = stored[i] = clean[i + 1]
        elif case == 1:
            stored[i] = clean[i + 1]
        elif case == 2:
            received[i] = clean[i + 1]
        elif case == 3:
            received[i] = stored[i] = other
        else:
            received[i] = other
            stored[i] = dict(slot=n, signature=token(300000 + i))
        expected[n] = case
    return doc, clean, received, stored, expected


def benchmark():
    doc, clean, received, stored, expected = scenario()
    # Independent input objects prevent shortcuts from shared string identity.
    ref = json.dumps(doc)
    logs = ["".join(json.dumps(row) + "\n" for row in data) for data in (received, stored)]
    received, stored = [list(rows(StringIO(log), "row")) for log in logs]
    counts, t_count = measure(lambda: count_only(doc, stored), 7)
    db, t_db = measure(lambda: audit(doc, stored), 7)
    result, t_all = measure(lambda: compare(doc, received, stored), 7)

    def from_text():
        return compare(decode(ref), rows(StringIO(logs[0]), "receipt"),
                       rows(StringIO(logs[1]), "stored row"))

    parsed, t_text = measure(from_text, 7)
    db_flags = {x["slot"] for x in db["issues"]}
    flags = {x["slot"] for x in result["issues"]}
    if (counts or db_flags != {n for n, case in expected.items() if case != 2}
            or flags != set(expected) or parsed != result):
        raise RuntimeError("wrong affected slots")
    truth = dict(missing_both=300, received_only=100, stored_only=100,
                 unexpected_receipt=100, unexpected_storage=100, unexpected_both=100,
                 receipt_repeats=200, storage_duplicates=200)
    if any(result[key] != total for key, total in truth.items()):
        raise RuntimeError("wrong discrepancy counts")
    control = compare(doc, clean + clean, clean)
    if (compare(doc, clean, clean)["issues"] or control["status"] != "match"
            or control["receipt_repeats"] != len(clean)):
        raise RuntimeError("clean or repeated receipt control failed")
    print(json.dumps(dict(python=platform.python_version(), system=platform.system(),
                          machine=platform.machine(), blocks=len(doc["blocks"]),
                          expected_ids=len(clean), receipt_rows=len(received),
                          stored_rows=len(stored), affected=len(expected), **truth,
                          clean_flags=0, repeat_only_flags=0,
                          counts=dict(found=len(counts), **t_count),
                          storage=dict(found=len(db_flags), **t_db),
                          receipts=dict(found=len(flags), **t_all),
                          receipts_from_text=t_text), indent=2))


if __name__ == "__main__":
    benchmark()
