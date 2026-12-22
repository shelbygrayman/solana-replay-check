"""Build a replay_check reference from named Yellowstone transaction filters."""
import argparse
import hashlib
import json
import sys
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from replay_check import capture, decode, require, rpc, slot

VOTE = "Vote111111111111111111111111111111111111111"
DIGIT = {c: i for i, c in enumerate("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")}
LISTS = ("account_include", "account_exclude", "account_required")
FIELDS = {*LISTS, "signature", "vote", "failed"}
ALIASES = {"accountInclude": LISTS[0], "accountExclude": LISTS[1], "accountRequired": LISTS[2]}


def identifier(value, width):
    """Check decoded byte length, including zero bytes encoded by leading ones."""
    require(isinstance(value, str) and width <= len(value) <= (44 if width == 32 else 88),
            "invalid identifier length")
    n = 0
    for c in value:
        if c not in DIGIT:
            raise ValueError("invalid Base58 character")
        n = n * 58 + DIGIT[c]
    zeros = len(value) - len(value.lstrip("1"))
    require(zeros + (n.bit_length() + 7) // 8 == width, "wrong decoded identifier size")
    return value


@lru_cache(maxsize=16384)
def key(value):
    return identifier(value, 32)


@dataclass(frozen=True)
class Rule:
    include: frozenset
    exclude: frozenset
    required: frozenset
    signature: str | None
    vote: bool | None
    failed: bool | None

    def matches(self, signature, accounts, vote, failed):
        return ((self.signature is None or self.signature == signature)
                and (self.vote is None or self.vote == vote)
                and (self.failed is None or self.failed == failed)
                and (not self.include or not self.include.isdisjoint(accounts))
                and self.exclude.isdisjoint(accounts)
                and self.required <= accounts)


def parse_rule(raw):
    require(isinstance(raw, dict), "expected transaction filter object")
    fields = {ALIASES.get(k, k): v for k, v in raw.items()}
    require(len(fields) == len(raw) and fields.keys() <= FIELDS,
            "unknown or repeated transaction filter field")
    groups = []
    for name in LISTS:
        items = fields.get(name, [])
        require(isinstance(items, list), f"{name} must be an array")
        groups.append(frozenset(key(a) for a in items))
    for name in ("vote", "failed"):
        if name in fields:
            require(type(fields[name]) is bool, f"{name} must be boolean")
    sig = identifier(fields["signature"], 64) if "signature" in fields else None
    return Rule(*groups, sig, fields.get("vote"), fields.get("failed"))


def parse_filters(config):
    require(isinstance(config, dict) and config.keys() == {"transactions"},
            "supply just the transactions map inside a transactions field")
    rules = config["transactions"]
    require(isinstance(rules, dict) and rules and all(n.strip() for n in rules),
            "expected at least one named filter")
    return {name: parse_rule(rule) for name, rule in rules.items()}


def array(value):
    require(isinstance(value, list), "expected RPC array")
    return value


def transaction(item):
    """Extract only evidence available in getBlock full JSON responses."""
    tx, meta, version = item["transaction"], item["meta"], item["version"]
    require(version == "legacy" or (type(version) is int and version in (0, 1)),
            "unsupported transaction version")
    require(isinstance(meta, dict), "missing transaction metadata")
    err = meta["err"]
    require(err is None or (isinstance(err, (dict, str)) and err), "invalid transaction error")
    message = tx["message"]
    signatures = array(tx["signatures"])
    count = message["header"]["numRequiredSignatures"]
    static = array(message["accountKeys"])
    require(type(count) is int and 0 < count == len(signatures) <= len(static),
            "inconsistent signature count")
    signature = identifier(signatures[0], 64)
    keys = {key(a) for a in static}
    loaded = meta["loadedAddresses"]
    lookups = array(message["addressTableLookups"] if version == 0
                    else message.get("addressTableLookups", []))
    require(version == 0 or not lookups, "unexpected address table")
    for kind in ("writable", "readonly"):
        addresses = array(loaded[kind])
        expected = sum(len(array(t[kind + "Indexes"])) for t in lookups)
        require(len(addresses) == expected, "inconsistent loaded address count")
        keys.update(key(a) for a in addresses)
    instructions = array(message["instructions"])
    simple_vote = False
    for ix in instructions:
        program = ix["programIdIndex"]
        require(type(program) is int and 0 <= program < len(static), "invalid program index")
        if version == "legacy" and count <= 2 and len(instructions) == 1:
            simple_vote = static[program] == VOTE
    return signature, keys, simple_vote, err is not None


def filtered_capture(after, through, config, call=rpc):
    rules = parse_filters(config)
    hits = Counter(dict.fromkeys(rules, 0))
    scanned = selected = overlaps = 0

    def filtered_block(method, params):
        nonlocal scanned, selected, overlaps
        n, options = params
        block = call(method, [n, dict(options, transactionDetails="full", encoding="json",
                                      maxSupportedTransactionVersion=1)])
        require(isinstance(block, dict), f"no finalized block at {n}")
        seen, ids = set(), []
        for index, item in enumerate(array(block["transactions"])):
            try:
                evidence = transaction(item)
            except (ValueError, TypeError, KeyError) as e:
                msg = str(e) if isinstance(e, ValueError) else "incomplete RPC evidence"
                raise ValueError(f"slot {n}, transaction {index}: {msg}") from None
            sig = evidence[0]
            require(sig not in seen, f"repeated transaction at {n}")
            seen.add(sig)
            matched = [name for name, rule in rules.items() if rule.matches(*evidence)]
            if matched:
                hits.update(matched)
                ids.append(sig)
                overlaps += int(len(matched) > 1)
        scanned += len(seen)
        selected += len(ids)
        return dict(block, signatures=ids)

    doc = capture(after, through, call=filtered_block)
    encoded = json.dumps(config, sort_keys=True, separators=(",", ":")).encode()
    doc["scope"] = "yellowstone:" + hashlib.sha256(encoded).hexdigest()
    doc["selection"] = dict(scanned=scanned, selected=selected, overlapping=overlaps,
                            matches=dict(hits))
    return doc


def offline(path):
    """Index a saved array of full blocks with an explicit slot per object."""
    blocks = {}
    for block in array(decode(path.read_text(encoding="utf-8"))):
        n = slot(block["slot"])
        require(n not in blocks, "duplicate saved slot")
        blocks[n] = block

    def lookup(method, params):
        return blocks.pop(params[0], None)

    return lookup, blocks


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("filters", type=Path)
    parser.add_argument("--after", type=int, required=True)
    parser.add_argument("--through", type=int, required=True)
    parser.add_argument("--blocks", type=Path, help="offline array of full finalized blocks with slot")
    args = parser.parse_args(argv)
    try:
        config = decode(args.filters.read_text(encoding="utf-8"))
        call, unused = offline(args.blocks) if args.blocks else (rpc, {})
        doc = filtered_capture(args.after, args.through, config, call)
        require(not unused, "unused blocks outside the requested chain")
    except (ValueError, KeyError, TypeError, OSError, RecursionError) as e:
        msg = str(e) if isinstance(e, ValueError) and not isinstance(e, UnicodeError) else "invalid or missing input"
        print("UNRESOLVED", msg, file=sys.stderr)
        return 2
    print(json.dumps(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main())
