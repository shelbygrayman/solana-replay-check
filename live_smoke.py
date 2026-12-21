"""Read finalized blocks twice, then test a controlled loss in memory."""
import os
import time
from pathlib import Path
from urllib.parse import urlsplit

from replay_check import audit, capture, require, rpc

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


def verify(call=fetch):
    finalized = {"commitment": "finalized"}
    end = call("getSlot", [finalized]) - 32
    slots = call("getBlocks", [end - 15, end, finalized])[-3:]
    require(len(slots) == 3, "need three recent finalized blocks")
    after, through = slots[0] - 1, slots[-1]
    doc = capture(after, through, call=call)
    blocks = {b["slot"]: b for b in doc["blocks"]}
    require(sorted(blocks) == slots, "block list disagrees with ancestry")

    rows = []
    # A second RPC representation supplies the rows, independent of the
    # signatures array. This still trusts a single provider.
    for n in slots:
        config = dict(finalized, transactionDetails="accounts",
                      maxSupportedTransactionVersion=1, rewards=False)
        block = call("getBlock", [n, config])
        require(block["blockhash"] == blocks[n]["blockhash"], "block identity changed")
        for item in block["transactions"]:
            rows.append(dict(slot=n, signature=item["transaction"]["signatures"][0]))
    clean = audit(doc, rows)
    require(clean["status"] == "match" and clean["reconciled_through"] == through,
            "RPC representations do not match")

    target = slots[1]
    indices = [i for i, row in enumerate(rows) if row["slot"] == target]
    require(len(indices) >= 2, "need two transactions in the middle block")
    i, j = indices[:2]
    lost, repeated = rows[i]["signature"], rows[j]["signature"]
    rows[i] = rows[j].copy()
    fault = audit(doc, rows)
    expected = dict(slot=target, skipped=False, missing=[lost],
                    unexpected=[], duplicate_rows={repeated: 1})
    require(fault["issues"] == [expected] and fault["reconciled_through"] == target - 1,
            "incorrect fault detection or checkpoint")
    require(clean["stored_rows"] == fault["stored_rows"], "row count changed")
    return slots, clean, fault


def main():
    cluster = ENDPOINTS.get(urlsplit(os.environ.get("SOLANA_RPC_URL", "")).hostname,
                            "Custom endpoint")
    slots, clean, fault = verify()
    report = [
        "## Solana Replay Check",
        "",
        f"**{cluster}** · 3 finalized blocks · {clean['expected_ids']:,} transaction IDs",
        "",
        "Slots " + " · ".join(str(n) for n in slots),
        "",
        "| Input | Rows | Missing | Duplicates | Reconciled through |",
        "| :--- | ---: | ---: | ---: | ---: |",
    ]
    for name, result in [("Live RPC", clean), ("Injected fault", fault)]:
        report.append(f"| {name} | {result['stored_rows']:,} | {result['missing']} | "
                      f"{result['duplicate_rows']} | {result['reconciled_through']} |")
    report += ["", f"**PASS** · One ID was replaced with a duplicate in a copy of slot {slots[1]}.",
               "", "Same provider, two RPC formats. No chain writes.", ""]
    output = "\n".join(report)
    print(output)
    if "GITHUB_STEP_SUMMARY" in os.environ:
        with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as f:
            print(output, file=f)


if __name__ == "__main__":
    main()
