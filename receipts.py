"""Compare a finalized window with application receipts and committed rows."""
import argparse
import base64
import json
import re
import sys
from collections import Counter
from contextlib import ExitStack

from replay_check import audit, check_id, decode, require, slot

ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
CATEGORIES = (
    "missing_both", "received_only", "stored_only",
    "unexpected_receipt", "unexpected_storage", "unexpected_both",
)


def transaction_id(encoded):
    """Convert a canonical ProtoJSON signature (64 bytes) to Solana Base58."""
    require(isinstance(encoded, str) and len(encoded) == 88, "invalid signature")
    raw = base64.b64decode(encoded, validate=True)
    require(len(raw) == 64 and base64.b64encode(raw).decode() == encoded,
            "expected a canonical 64-byte signature")
    value = int.from_bytes(raw, "big")
    digits = []
    while value:
        value, digit = divmod(value, 58)
        digits.append(ALPHABET[digit])
    return "1" * (64 - len(raw.lstrip(b"\0"))) + "".join(reversed(digits))


def yellowstone_row(update):
    """Read the identity fields of one SubscribeUpdate.transaction."""
    require(isinstance(update, dict) and set(update) <= {
        "filters", "transaction", "createdAt", "created_at"
    }, "expected a transaction update")
    tx = update["transaction"]
    n = tx["slot"]
    if isinstance(n, str):
        require(re.fullmatch(r"0|[1-9][0-9]{0,19}", n), "invalid slot")
        n = int(n)
    return {"slot": slot(n), "signature": transaction_id(tx["transaction"]["signature"])}


def rows(stream, label, proto=False):
    for i, line in enumerate(stream, 1):
        if not line.strip():
            continue
        try:
            row = decode(line)
            if proto:
                row = yellowstone_row(row)
            slot(row["slot"])
            check_id(row["signature"])
        except (KeyError, TypeError, ValueError, RecursionError):
            raise ValueError(f"invalid {label} at line {i}") from None
        yield row


def compare(doc, received, stored):
    """Join two sparse discrepancy reports by slot. Repeated arrivals are evidence."""
    def inspect(records, label):
        try:
            return audit(doc, records)
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from None

    incoming = inspect(received, "receipt audit")
    database = inspect(stored, "storage audit")
    left = {x["slot"]: x for x in incoming["issues"]}
    right = {x["slot"]: x for x in database["issues"]}
    totals = Counter(dict.fromkeys(CATEGORIES, 0))
    issues = []
    first = None
    for n in sorted(left.keys() | right.keys()):
        a, b = left.get(n, {}), right.get(n, {})
        absent_a, absent_b = set(a.get("missing", [])), set(b.get("missing", []))
        extra_a, extra_b = set(a.get("unexpected", [])), set(b.get("unexpected", []))
        groups = dict(missing_both=absent_a & absent_b,
                      received_only=absent_b - absent_a,
                      stored_only=absent_a - absent_b,
                      unexpected_receipt=extra_a - extra_b,
                      unexpected_storage=extra_b - extra_a,
                      unexpected_both=extra_a & extra_b)
        totals.update({name: len(ids) for name, ids in groups.items()})
        duplicates = b.get("duplicate_rows", {})
        if first is None and (duplicates or any(groups.values())):
            first = n
        issues.append(dict(slot=n, skipped=(a or b)["skipped"],
                           receipt_repeats=a.get("duplicate_rows", {}),
                           storage_duplicates=duplicates,
                           **{name: sorted(ids) for name, ids in groups.items()}))

    common = ("scope", "after", "through", "expected_ids", "stored_rows", "skipped_slots")
    return dict(status="match" if first is None else "mismatch",
                **{k: database[k] for k in common},
                receipt_rows=incoming["stored_rows"],
                storage_status=database["status"],
                storage_reconciled_through=database["reconciled_through"],
                first_mismatch=first, **totals,
                receipt_repeats=incoming["duplicate_rows"],
                storage_duplicates=database["duplicate_rows"], issues=issues)


def summary(r):
    print("{status}  |  {expected_ids} expected  |  {receipt_rows} receipts  |  "
          "{stored_rows} stored".format(**r))
    print("{missing_both} missing from both  |  {received_only} received only  |  "
          "{stored_only} stored only".format(**r))
    print("unexpected IDs  |  {unexpected_receipt} receipts only  |  "
          "{unexpected_storage} storage only  |  {unexpected_both} both".format(**r))
    print("{receipt_repeats} repeated receipts  |  {storage_duplicates} duplicate stored rows"
          .format(**r))
    print("storage {storage_status}  |  reconciled through {storage_reconciled_through} "
          "of {through}".format(**r))
    if r["first_mismatch"] is not None:
        print("first mismatch at", r["first_mismatch"], "| use --json for IDs")


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("reference", help="finalized reference JSON")
    p.add_argument("receipts", help="received transactions as JSONL or - for stdin")
    p.add_argument("stored", help="committed transactions as JSONL or - for stdin")
    p.add_argument("--yellowstone", action="store_true",
                   help="read receipts as Yellowstone transaction updates in ProtoJSON")
    p.add_argument("--json", action="store_true", help="include IDs and repeat counts")
    args = p.parse_args(argv)
    try:
        require(args.receipts != "-" or args.stored != "-", "only one input can use stdin")
        with open(args.reference, encoding="utf-8") as f:
            doc = decode(f.read())
        with ExitStack() as stack:
            def source(path):
                return sys.stdin if path == "-" else stack.enter_context(open(path, encoding="utf-8"))

            result = compare(doc, rows(source(args.receipts), "receipt", args.yellowstone),
                             rows(source(args.stored), "stored row"))
    except (ValueError, TypeError, KeyError, OSError, RecursionError) as exc:
        reason = (str(exc) if isinstance(exc, ValueError) and not isinstance(exc, UnicodeError)
                  else "invalid or unavailable input")
        print(f"UNRESOLVED  {reason}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        summary(result)
    return int(result["status"] != "match")


if __name__ == "__main__":
    sys.exit(main())
