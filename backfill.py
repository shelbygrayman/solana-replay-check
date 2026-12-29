"""Plan missing Solana IDs offline or stage verified RPC payloads in a new JSONL file."""
import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from replay_check import audit, check_id, decode, read_rows, require, rpc, slot
from yellowstone import array, offline, transaction

DEFAULT_LIMIT = 25


def plan(doc, rows):
    """Always derive work from the original inputs, never from an edited report."""
    report = audit(doc, rows)
    gaps = {i["slot"]: i["missing"] for i in report["issues"] if i["missing"]}
    fields = ("status", "scope", "after", "through", "reconciled_through",
              "missing", "unexpected", "duplicate_rows")
    return dict(**{k: report[k] for k in fields}, blocks_needed=len(gaps), gaps=gaps)


def select(ref, block, wanted, full_scope):
    """Match block identity and all in-scope IDs before releasing any payload."""
    n = ref["slot"]
    require(isinstance(block, dict), f"block unavailable at {n}")
    require(slot(block.get("slot", n)) == n and slot(block["parentSlot"]) == ref["parentSlot"]
            and block["blockhash"] == ref["blockhash"]
            and block["previousBlockhash"] == ref["previousBlockhash"],
            f"wrong block or parent at {n}")
    seen, selected = set(), []
    for index, item in enumerate(array(block["transactions"])):
        sigs = array(item["transaction"]["signatures"])
        require(sigs, f"missing transaction ID at {n}")
        sig = check_id(sigs[0])
        require(sig not in seen, f"duplicate RPC transaction at {n}")
        seen.add(sig)
        if sig in wanted:
            transaction(item)  # Check version, metadata, message and lookup structure.
            selected.append(dict(slot=n, signature=sig, blockhash=ref["blockhash"],
                                 index=index, payload=item))
    expected = set(ref["signatures"])
    require(expected <= seen and (not full_scope or expected == seen),
            f"RPC transaction set disagrees at {n}")
    require(len(selected) == len(wanted), f"incomplete backfill at {n}")
    return selected


def recover(doc, gaps, call=rpc, limit=DEFAULT_LIMIT):
    """Fetch one finalized block per affected slot, in ascending order."""
    require(0 <= len(gaps) <= limit, f"need {len(gaps)} blocks, limit is {limit}")
    refs = {b["slot"]: b for b in doc["blocks"]}
    for n in sorted(gaps):
        options = dict(commitment="finalized", transactionDetails="full",
                       encoding="json", maxSupportedTransactionVersion=1, rewards=False)
        block = call("getBlock", [n, options])
        yield from select(refs[n], block, set(gaps[n]), doc["scope"] == "all")


def stage(path, records):
    """Publish with a no-clobber hard link only after every block succeeds."""
    require(not os.path.lexists(path), "output already exists")
    with tempfile.TemporaryDirectory(dir=path.parent) as folder:
        temp = Path(folder) / "payloads"
        with temp.open("x", encoding="utf-8") as f:
            os.chmod(temp, 0o600)
            count = 0
            for record in records:
                print(json.dumps(record, allow_nan=False, separators=(",", ":")), file=f)
                count += 1
            f.flush()
            os.fsync(f.fileno())
        os.link(temp, path)
    return count


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("reference", type=Path)
    p.add_argument("stored", help="committed rows, or - for stdin")
    p.add_argument("--output", type=Path, help="stage to a new file, otherwise only plan")
    p.add_argument("--blocks", type=Path, help="read saved full JSON blocks instead of RPC")
    p.add_argument("--max-blocks", type=int, default=DEFAULT_LIMIT)
    p.add_argument("--json", action="store_true", help="include exact missing IDs")
    args = p.parse_args(argv)
    try:
        require(args.max_blocks >= 0, "negative block limit")
        require(not args.blocks or args.output, "--blocks requires --output")
        doc = decode(args.reference.read_text(encoding="utf-8"))
        if args.stored == "-":
            result = plan(doc, read_rows(sys.stdin))
        else:
            with open(args.stored, encoding="utf-8") as f:
                result = plan(doc, read_rows(f))
        result["staged"] = 0
        if args.output:
            call = offline(args.blocks)[0] if args.blocks else rpc
            records = recover(doc, result["gaps"], call, args.max_blocks)
            result["staged"] = stage(args.output, records)
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as exc:
        reason = (str(exc) if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError)
                  else "unavailable input, invalid evidence or output error")
        print(f"UNRESOLVED  {reason}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        print("{missing} missing  |  blocks needed {blocks_needed}  |  {staged} staged".format(**result))
        print("{duplicate_rows} duplicate rows  |  {unexpected} unexpected  |  "
              "reconciled through {reconciled_through}".format(**result))
    return int(result["status"] != "match")


if __name__ == "__main__":
    sys.exit(main())
