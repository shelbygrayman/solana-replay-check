"""Reproduce a filtered replay audit or write a small offline example."""
import argparse
import json
import platform
from pathlib import Path

from benchmark import count_only, measure, token
from replay_check import audit
from yellowstone import VOTE, filtered_capture

PAYER, DEX, VAULT, BLOCKED, OTHER, TABLE = (token(i, 44) for i in range(6))
FILTERS = {"transactions": {
    "swaps": {"accountInclude": [DEX], "accountRequired": [VAULT],
              "accountExclude": [BLOCKED], "failed": False, "vote": False},
    "vault": {"accountInclude": [VAULT], "accountRequired": [OTHER], "failed": False},
}}


def item(i):
    """Eight independent cases. Only 0, 1 and 2 should survive."""
    case = i % 8
    # 0 static, 1 lookup only, 2 overlap, 3 failed, 4 excluded,
    # 5 no vault, 6 vote, 7 unrelated.
    keys = [
        [PAYER, DEX, VAULT], [PAYER, OTHER], [PAYER, DEX, OTHER, VAULT],
        [PAYER, DEX, VAULT], [PAYER, DEX, VAULT, BLOCKED], [PAYER, DEX],
        [PAYER, VOTE], [PAYER, OTHER],
    ][case]
    msg = dict(accountKeys=keys, header={"numRequiredSignatures": 1},
               instructions=[{"programIdIndex": 1}])
    if case == 1:
        msg["addressTableLookups"] = [dict(accountKey=TABLE, writableIndexes=[2], readonlyIndexes=[])]
    return dict(version=0 if case == 1 else "legacy",
                transaction=dict(message=msg, signatures=[token(i + 1, 88)]),
                meta=dict(err="AccountInUse" if case == 3 else None,
                          loadedAddresses=dict(writable=[VAULT] if case == 1 else [], readonly=[])))


def fixture(size=500, width=80):
    blocks, clean, dirty = {}, [], []
    for b in range(size):
        n = b + 901
        start = b * width
        txs = [item(i) for i in range(start, start + width)]
        blocks[n] = dict(slot=n, parentSlot=n-1, blockhash=token(n, 44),
                         previousBlockhash=token(n-1, 44), transactions=txs)
        rows = [dict(slot=n, signature=token(i + 1, 88))
                for i in range(start, start + width) if i % 8 in (0, 1, 2)]
        clean.extend(rows)
        if b % 5 == 0:
            rows.pop()
        elif b % 5 == 1:
            rows.append(rows[0])
        elif b % 5 == 2:
            rows[1] = rows[0]
        elif b % 5 == 3:
            rows[0] = dict(slot=n, signature=token(start + 4, 88))  # failed tx
        dirty.extend(rows)
    return blocks, clean, dirty


def capture_blocks(blocks, filters=FILTERS):
    return filtered_capture(900, max(blocks), filters, lambda method, params: blocks[params[0]])


def example(folder):
    folder.mkdir()
    blocks, clean, dirty = fixture(5, 8)
    for name, data in (("filters", FILTERS), ("blocks", list(blocks.values()))):
        (folder / (name + ".json")).write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    for name, rows in (("clean", clean), ("dirty", dirty)):
        (folder / (name + ".jsonl")).write_text("".join(json.dumps(r) + "\n" for r in rows),
                                                encoding="utf-8")


def benchmark():
    blocks, clean, dirty = fixture()
    doc, selection = measure(lambda: capture_blocks(blocks), 7)
    clean_result = audit(doc, clean)
    if clean_result["status"] != "match" or doc["selection"]["overlapping"] != 5000:
        raise RuntimeError("incorrect selection")
    broad = capture_blocks(blocks, {"transactions": {"one": {"accountInclude": [DEX]}}})
    single = audit(broad, clean)
    if (single["missing"], single["unexpected"]) != (15000, 5000):
        raise RuntimeError("wrong single account control")
    faults = {n for n in blocks if (n - 901) % 5 < 4}
    counts, baseline = measure(lambda: count_only(doc, dirty), 7)
    result, full = measure(lambda: audit(doc, dirty), 7)
    found = {issue["slot"] for issue in result["issues"]}
    if found != faults or counts != {n for n in blocks if (n - 901) % 5 < 2}:
        raise RuntimeError("wrong affected blocks")
    print(json.dumps(dict(python=platform.python_version(), system=platform.system(),
                          arch=platform.machine(), blocks=len(blocks), faults=len(faults),
                          **doc["selection"], stored=len(dirty), selection=selection,
                          one_account_clean=dict(missing=single["missing"], unexpected=single["unexpected"]),
                          counts=dict(**baseline, found=len(counts), clean_flags=len(count_only(doc, clean))),
                          ids=dict(**full, found=len(found), clean_flags=len(clean_result["issues"]))),
                     indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--example", type=Path, help="create a new example directory")
    args = parser.parse_args()
    if args.example:
        example(args.example)
    else:
        benchmark()
