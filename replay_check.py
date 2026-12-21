"""Audit committed Solana transaction IDs against a finalized block window."""
import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

BASE58 = r"[1-9A-HJ-NP-Za-km-z]"
SIG = re.compile(BASE58 + r"{64,88}")
HASH = re.compile(BASE58 + r"{32,44}")
LIMIT = 10000


def require(condition, message):
    if not condition:
        raise ValueError(message)


def slot(n):
    require(type(n) is int and 0 <= n < 2**64, "expected an unsigned integer slot")
    return n


def check_id(value, pattern=SIG):
    require(isinstance(value, str) and pattern.fullmatch(value),
            "invalid signature or block/account identifier")
    return value


def window(after, through):
    require(0 < slot(through) - slot(after) <= LIMIT,
            f"window must contain 1 to {LIMIT} slots")


def reference(doc):
    """Walk the complete parent chain before treating any absent slot as skipped."""
    after, through = doc["after"], doc["through"]
    window(after, through)
    require(doc["commitment"] == "finalized", "expected finalized reference")
    require(isinstance(doc["scope"], str) and doc["scope"].strip(), "missing scope")
    blocks = doc["blocks"]
    require(isinstance(blocks, list), "expected blocks array")
    by_slot = {}
    hashes = set()
    for b in blocks:
        n = slot(b["slot"])
        require(after < n <= through and n not in by_slot, "unexpected or repeated block")
        h = check_id(b["blockhash"], HASH)
        require(h not in hashes, "repeated blockhash")
        hashes.add(h)
        by_slot[n] = b

    n, child_link = through, None
    expected = {}
    while n > after:
        require(n in by_slot, f"missing reference block at {n}")
        b = by_slot.pop(n)
        require(child_link is None or b["blockhash"] == child_link,
                f"broken blockhash link at {n}")
        parent = slot(b["parentSlot"])
        require(parent < n, f"invalid parent at {n}")
        child_link = check_id(b["previousBlockhash"], HASH)
        require(child_link != "1" * 32 and child_link != b["blockhash"],
                f"unavailable or invalid previous hash at {n}")
        ids = b["signatures"]
        require(isinstance(ids, list), f"invalid signatures at {n}")
        expected[n] = {check_id(s) for s in ids}
        require(len(expected[n]) == len(ids), f"duplicate reference signature at {n}")
        n = parent
    require(not by_slot and child_link not in hashes, "disconnected reference")
    return expected


def audit(doc, rows):
    expected = reference(doc)
    after, through = doc["after"], doc["through"]
    observed = defaultdict(Counter)
    for row in rows:
        n = slot(row["slot"])
        require(after < n <= through, f"row outside window at {n}")
        observed[n][check_id(row["signature"])] += 1

    issues = []
    totals = Counter(missing=0, unexpected=0, duplicate_rows=0)
    for n in sorted(expected.keys() | observed.keys()):
        want, got = expected.get(n, set()), observed.get(n, Counter())
        missing = sorted(want - got.keys())
        unexpected = sorted(got.keys() - want)
        duplicates = {s: got[s] - 1 for s in sorted(k for k in got if got[k] > 1)}
        if missing or unexpected or duplicates:
            issues.append(dict(slot=n, skipped=n not in expected, missing=missing,
                               unexpected=unexpected, duplicate_rows=duplicates))
            totals.update(missing=len(missing), unexpected=len(unexpected),
                          duplicate_rows=sum(duplicates.values()))

    stop = issues[0]["slot"] - 1 if issues else through
    return dict(status="mismatch" if issues else "match", scope=doc["scope"],
                after=after, through=through, highest_stored_slot=max(observed, default=None),
                reconciled_through=stop, backlog_slots=through - stop,
                produced_blocks=len(expected), skipped_slots=through - after - len(expected),
                expected_ids=sum(map(len, expected.values())),
                stored_rows=sum(c.total() for c in observed.values()),
                **totals, issues=issues)


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def rpc(method, params):
    url = os.environ.get("SOLANA_RPC_URL", "")
    try:
        endpoint = urlsplit(url)
        valid = endpoint.hostname and endpoint.scheme == "https" and not endpoint.username
    except ValueError:
        valid = False
    require(valid, "set SOLANA_RPC_URL to an HTTPS endpoint")
    body = json.dumps(dict(jsonrpc="2.0", id=1, method=method, params=params)).encode()
    try:
        req = Request(url, body, {"Content-Type": "application/json"})
        with build_opener(NoRedirect).open(req, timeout=20) as response:
            raw = response.read(32 * 1024 * 1024 + 1)
    except HTTPError as e:
        raise ValueError(f"{method} HTTP {e.code}") from None
    except Exception:
        raise ValueError(f"{method} transport failure") from None
    require(len(raw) <= 32 * 1024 * 1024, "RPC result too large")
    msg = decode(raw)
    require(isinstance(msg, dict) and msg.get("jsonrpc") == "2.0"
            and type(msg.get("id")) is int and msg["id"] == 1
            and "error" not in msg and msg.get("result") is not None,
            f"{method} failed or returned no evidence")
    return msg["result"]


def account_ids(block, account):
    txs = block["transactions"]
    require(isinstance(txs, list), "missing transaction array")
    for item in txs:
        tx = item["transaction"]
        keys, sigs = tx["accountKeys"], tx["signatures"]
        require(isinstance(keys, list) and keys and isinstance(sigs, list) and sigs,
                "incomplete accounts result")
        addresses = {check_id(k["pubkey"], HASH) for k in keys}
        txid = check_id(sigs[0])
        if account in addresses:
            yield txid


def capture(after, through, account=None, call=rpc):
    window(after, through)
    config = dict(commitment="finalized", transactionDetails="signatures", rewards=False)
    if account is not None:
        check_id(account, HASH)
        config.update(transactionDetails="accounts", maxSupportedTransactionVersion=1)
    blocks = []
    n = through
    while n > after:
        b = call("getBlock", [n, config])
        require(isinstance(b, dict), f"no finalized block at {n}")
        ids = list(account_ids(b, account)) if account else b["signatures"]
        parent = slot(b["parentSlot"])
        require(parent < n, f"invalid parent at {n}")
        blocks.append(dict(slot=n, parentSlot=parent, blockhash=b["blockhash"],
                           previousBlockhash=b["previousBlockhash"], signatures=ids))
        n = parent
    doc = dict(commitment="finalized", after=after, through=through,
               scope=f"account:{account}" if account else "all", blocks=blocks)
    reference(doc)
    return doc


def unique_fields(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs), "duplicate JSON field")
    return result


def decode(data):
    return json.loads(data, object_pairs_hook=unique_fields)


def read_rows(stream):
    for i, line in enumerate(stream, 1):
        if line.strip():
            try:
                row = decode(line)
                require(isinstance(row, dict) and {"slot", "signature"} <= row.keys(),
                        "missing row fields")
            except ValueError:
                raise ValueError(f"invalid stored row at line {i}") from None
            yield row


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="cmd", required=True)
    fetch = commands.add_parser("capture", help="read finalized blocks from SOLANA_RPC_URL")
    fetch.add_argument("--after", type=int, required=True)
    fetch.add_argument("--through", type=int, required=True)
    fetch.add_argument("--account", help="only transactions listing this account")
    check = commands.add_parser("check", help="compare a capture and committed JSONL rows")
    check.add_argument("reference")
    check.add_argument("rows", help="JSONL file or - for stdin")
    check.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.cmd == "capture":
            print(json.dumps(capture(args.after, args.through, args.account)))
            return 0
        with open(args.reference, encoding="utf-8") as f:
            doc = decode(f.read())
        if args.rows == "-":
            result = audit(doc, read_rows(sys.stdin))
        else:
            with open(args.rows, encoding="utf-8") as f:
                result = audit(doc, read_rows(f))
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as e:
        reason = str(e) if isinstance(e, ValueError) and not isinstance(e, UnicodeError) else "invalid or unavailable input"
        print(f"UNRESOLVED  {reason}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print("{status}  |  {expected_ids} expected  |  {stored_rows} stored".format(**result))
        print("reconciled through {reconciled_through} of {through}  |  "
              "{backlog_slots} slots pending  |  {skipped_slots} skipped".format(**result))
        print("{missing} missing  |  {unexpected} unexpected  |  "
              "{duplicate_rows} duplicate rows".format(**result))
        if result["issues"]:
            print("first mismatch at", result["issues"][0]["slot"], "| use --json for IDs")
    return int(bool(result["issues"]))


if __name__ == "__main__":
    sys.exit(main())
