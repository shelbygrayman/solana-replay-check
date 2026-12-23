"""Audit finalized Solana blocks against receipts and a temporary SQLite store."""
import json
import os
import sqlite3
import subprocess
import time
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

from receipts import compare
from replay_check import capture, require, rpc, slot

# Optional Node 22+ WebSocket client for the public mainnet endpoint.
STREAM = r"""
// Read a bounded sample. Ignore the first and last slot at the capture edges.
const ws = new WebSocket("wss://api.mainnet.solana.com");
const seen = new Map();
let sub, windowSlots, early;
const fail = () => process.exit(1);
setTimeout(fail, 16000);
ws.onerror = ws.onclose = fail;
ws.onopen = () => ws.send(JSON.stringify({
  jsonrpc: "2.0", id: 1, method: "logsSubscribe",
  params: ["all", {commitment: "finalized"}]
}));
ws.onmessage = event => {
  const msg = JSON.parse(event.data);
  if (msg.error) fail();
  if (msg.id === 1) {
    sub = msg.result;
    return;
  }
  if (msg.method !== "logsNotification" || msg.params.subscription !== sub) fail();
  const {context: {slot}, value: {signature}} = msg.params.result;
  if (!Number.isSafeInteger(slot) || typeof signature !== "string") fail();
  if (windowSlots && !windowSlots.includes(slot)) return;
  if (!seen.has(slot)) seen.set(slot, []);
  const txs = seen.get(slot);
  if (txs.length >= 10000) fail();
  txs.push({slot, signature});
  if (!windowSlots && seen.size === 7) {
    windowSlots = Array.from(seen.keys()).sort((a, b) => a - b).slice(1, 4);
    const sample = () => windowSlots.flatMap(n => seen.get(n));
    early = sample();
    setTimeout(() => {
      const payload = JSON.stringify({early, final: sample()});
      ws.onclose = ws.onmessage = null;
      ws.close();
      process.stdout.write(payload, () => process.exit(0));
    }, 6000);
  }
};
"""
ENDPOINTS = {
    "api.mainnet.solana.com": "Mainnet",
    "api.devnet.solana.com": "Devnet",
}


def fetch(method, params):
    for delay in (0, 5, 12):
        time.sleep(delay)
        try:
            return rpc(method, params)
        except ValueError as exc:
            if "HTTP 429" not in str(exc) or delay == 12:
                raise


def stream():
    if os.environ.get("SOLANA_RPC_URL") != "https://api.mainnet.solana.com":
        return None
    try:
        result = subprocess.run(["node", "-e", STREAM], capture_output=True,
                                check=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return json.loads(result.stdout)


def collect(call, received):
    finalized = {"commitment": "finalized"}
    if received:
        slots = sorted({slot(row["slot"]) for row in received})
        require(len(slots) == 3 and slots[-1] - slots[0] < 16, "invalid capture span")
        # Give the public HTTP pool time to catch up to the WebSocket node.
        time.sleep(5)
    else:
        end = call("getSlot", [finalized]) - 32
        slots = call("getBlocks", [end - 15, end, finalized])[-3:]
        require(len(slots) == 3, "need three recent finalized blocks")

    doc = capture(slots[0] - 1, slots[-1], call=call)
    blocks = {b["slot"]: b for b in doc["blocks"]}
    require(sorted(blocks) == slots, "slot list disagrees with finalized ancestry")
    # Build a separate HTTP control even when WebSocket data is available.
    votes = set()
    versions = {}
    rows = []
    for n in slots:
        config = dict(finalized, transactionDetails="accounts",
                      maxSupportedTransactionVersion=1, rewards=False)
        block = call("getBlock", [n, config])
        require(block["blockhash"] == blocks[n]["blockhash"], "block identity changed")
        for item in block["transactions"]:
            tx = item["transaction"]
            sig = tx["signatures"][0]
            rows.append(dict(slot=n, signature=sig))
            versions[n, sig] = str(item.get("version", "unknown"))
            if any(k["pubkey"] == "Vote111111111111111111111111111111111111111"
                   for k in tx["accountKeys"]):
                votes.add((n, sig))
    if received:
        from collections import Counter
        expected = set(versions)
        observed = {(r["slot"], r["signature"]) for r in received}
        print("Expected by version:", Counter(versions.values()))
        print("Absent from stream by version:", Counter(versions[k] for k in expected - observed))
        print("Missing IDs mentioning the vote program:", len((expected - observed) & votes))
        for n in slots:
            print(n, "RPC", sum(k[0] == n for k in expected),
                  "distinct receipts", sum(k[0] == n for k in observed))
    return doc, rows, slots


def baseline(doc, received):
    # Keep every delivery in the log. Persist each identity just once.
    with closing(sqlite3.connect(":memory:")) as db:
        db.execute("CREATE TABLE tx (slot INTEGER, signature TEXT, PRIMARY KEY(slot,signature))")
        with db:
            db.executemany("INSERT INTO tx VALUES (:slot,:signature) ON CONFLICT DO NOTHING",
                           received)
        stored = [dict(slot=n, signature=s) for n, s in db.execute(
            "SELECT slot, signature FROM tx ORDER BY slot, signature")]
    clean = compare(doc, received, stored)
    return clean, stored


def verify(doc, received, slots):
    target = slots[1]
    clean, stored = baseline(doc, received)
    require(clean["status"] == "match", "control differs from finalized reference")
    require(clean["storage_reconciled_through"] == slots[-1], "wrong clean checkpoint")
    ids = [i for i, row in enumerate(stored) if row["slot"] == target]
    require(len(ids) >= 2, "need two distinct IDs in middle block")
    i, j = ids[:2]
    lost, repeated = stored[i], stored[j]
    # Faults affect copies only. Removing every delivery also covers repeated arrivals.
    bad_log = [repeated if r == lost else r for r in received]
    bad_store = stored.copy()
    bad_store[i] = repeated
    log = compare(doc, bad_log, stored)
    store = compare(doc, received, bad_store)
    both = compare(doc, bad_log, bad_store)
    for result, kind, checkpoint in [(log, "stored_only", slots[-1]),
                                     (store, "received_only", target - 1),
                                     (both, "missing_both", target - 1)]:
        issue = next(x for x in result["issues"] if x["slot"] == target)
        require(result["status"] == "mismatch" and result["first_mismatch"] == target
                and result[kind] == 1 and issue[kind] == [lost["signature"]]
                and result["storage_reconciled_through"] == checkpoint
                and result["receipt_rows"] == len(received)
                and result["stored_rows"] == len(stored), "incorrect diagnosis")
        expected = {} if result is log else {repeated["signature"]: 1}
        require(issue["storage_duplicates"] == expected, "incorrect duplicate ID")
    return clean, log, store, both


def main():
    cluster = ENDPOINTS.get(urlsplit(os.environ.get("SOLANA_RPC_URL", "")).hostname,
                            "Custom endpoint")
    sample = stream()
    received = sample["final"] if sample else None
    doc, control, slots = collect(fetch, received)
    # Keep actual discrepancies visible. Inject faults only into a verified control.
    results = verify(doc, control, slots)
    observed = baseline(doc, received)[0] if received else None
    source = "RPC replay"
    if observed:
        print("WebSocket audit:", {k: v for k, v in observed.items() if k != "issues"})
        if observed["status"] == "match":
            source = "WebSocket logs"
            results = verify(doc, received, slots)
    clean = results[0]
    lines = [
        "## Solana Replay Check   ·   Receipt audit",
        "",
        f"**{cluster}** · {clean['expected_ids']:,} transaction IDs · 3 finalized blocks",
        "",
        f"Slots {slots[0]} to {slots[-1]} · {source} → SQLite",
        "",
        "| Test | Receipts | Stored | Missing from | DB checkpoint |",
        "| :--- | ---: | ---: | :--- | ---: |",
    ]
    for name, r in zip(["Original", "Receipt fault", "Storage fault", "Both faults"], results):
        missing = ("Both" if r["missing_both"] else "Storage" if r["received_only"]
                   else "Receipts" if r["stored_only"] else "None")
        lines.append(f"| {name} | {r['receipt_rows']:,} | {r['stored_rows']:,} | "
                     f"{missing} | {r['storage_reconciled_through']} |")
    lines.extend(["", f"**Control passed** · All three injected faults located at slot {slots[1]}.",
                  "", "One public RPC provider. Each fault replaces an ID with a duplicate in a local copy."])
    if observed:
        extra = observed["unexpected_both"]
        missing = observed["missing_both"]
        early = baseline(doc, sample["early"])[0]
        lines[6:6] = [
            f"**WebSocket {observed['status']}** · {observed['receipt_rows']:,} receipts · "
            f"{missing:,} missing · {extra:,} unexpected · {observed['receipt_repeats']:,} repeats",
            "",
            f"**Six seconds later** · Missing IDs fell from {early['missing_both']:,} to {missing:,}."
            if early["missing_both"] != missing else
            f"**Six seconds later** · Missing ID count unchanged at {missing:,}.",
            "",
        ]
        if observed["status"] != "match":
            lines.extend(["", "The live log differs from the finalized blocks. "
                          "The table tests a separate HTTP replay. The cause is undetermined."])
    else:
        lines.extend(["", "No WebSocket sample was available. HTTP replay only."])
    output = "\n".join(lines)
    print(output)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as f:
            print(output, file=f)
    if observed and observed["status"] != "match":
        raise SystemExit("Live receipt mismatch. See the summary for the separate control.")


if __name__ == "__main__":
    main()
