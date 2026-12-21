# Solana Replay Check

Your stream came back. Did the missing transactions come back with it?

Compare rows committed by a Solana indexer with transaction IDs from finalized blocks. Find the first unresolved slot, export the exact missing IDs, and catch a duplicate that hides a dropped transaction. Python 3.10+ with no dependencies.

## Try the six row example

```sh
python3 replay_check.py check reference.json stored.jsonl
```

```text
mismatch  |  6 expected  |  6 stored
reconciled through 902 of 904  |  2 slots pending  |  1 skipped
1 missing  |  0 unexpected  |  1 duplicate rows
first mismatch at 903 | use --json for IDs
```

Exit 1 is intentional here. Slot 903 points to 901 as its parent, so 902 was skipped. At 903 the database stored the same transaction twice and lost a different one. Slot 904 matches, but the contiguous checkpoint stays at 902.

## Live mainnet check

[View the 21 December 2026 run](https://github.com/shelbygrayman/solana-replay-check/actions/runs/50782454927). The signatures and accounts responses from one public RPC agreed on 941 transaction IDs across finalized slots 484170788 to 484170790.

| Input | Rows | Missing | Duplicate rows | Reconciled through |
| --- | ---: | ---: | ---: | ---: |
| Unmodified RPC data | 941 | 0 | 0 | 484170790 |
| One ID replaced in a copy of slot 484170789 | 941 | 1 | 1 | 484170788 |

The fault was injected in memory. This checks two response formats from the same provider. It does not measure a real stream outage or establish agreement across independent nodes.

Run [Live RPC check](https://github.com/shelbygrayman/solana-replay-check/actions/workflows/live.yml) manually in your fork, or run the following locally.

```sh
SOLANA_RPC_URL=https://api.mainnet.solana.com python3 live_smoke.py
```

Each run reads three recent finalized blocks. Slots and totals change. No wallet is needed. Public endpoints may rate limit requests.

## Audit your own reconnect

1. Start with the last checkpoint you trust. Select an end slot containing a known finalized block. Use the same cluster and transaction selection on both sides.
2. Set `SOLANA_RPC_URL` in your environment to an HTTPS endpoint with the required history. Capture the window using the command below, replacing the illustrative slot numbers. For a single account, add `--account PUBKEY`.
3. Export one JSON object per committed transaction to a JSONL file. Keep duplicates. Use a consistent database snapshot and the same exclusive start and inclusive end. Compare the files offline.

```sh
python3 replay_check.py capture --after 378967387 --through 378967388 > window.json &&
python3 replay_check.py check window.json committed.jsonl --json > audit.json
```

For PostgreSQL with a table named `transactions` and Base58 text IDs, this example pipes the rows directly into the checker.

```sh
set -o pipefail
psql -XAt -v ON_ERROR_STOP=1 -c "
  SELECT json_build_object('slot', slot, 'signature', signature)
  FROM transactions WHERE slot > 378967387 AND slot <= 378967388
" | python3 replay_check.py check window.json - --json
```

Use Bash for this pipeline and check that the export succeeded. An empty export can look like a real loss. Adjust the query to your schema and filters. Use the first transaction signature, with a numeric slot. Row order does not matter.

| Exit | Meaning | Next step |
| --- | --- | --- |
| 0 | Exact match for the supplied scope | Review the window and scope before advancing your checkpoint |
| 1 | Missing, unexpected or duplicate persisted rows | Inspect `issues`, reconcile the first affected slot, then run again |
| 2 | Bad input, RPC failure or incomplete reference | Restore the source evidence and retry. No checkpoint is issued |

`issues[].duplicate_rows` maps IDs to copies beyond the first. A repeated unexpected ID counts once as unexpected plus each additional copy as a duplicate. `highest_stored_slot` measures the export, not the live wire. `reconciled_through` includes proven skips and stops immediately before the first discrepancy. `backlog_slots` is the remaining slot span, including any later matches. The tool never writes to your database.

## What the checker trusts

- Capture walks backward with one finalized [getBlock](https://solana.com/docs/rpc/http/getblock) call per produced block. Linked parent slots establish skipped intervals. A null response, mismatched hash link or missing required parent makes the window unresolved. The prior checkpoint is trusted. The checker does not authenticate the RPC provider or verify completeness inside a returned block.
- Default scope includes votes and failed transactions. Account mode checks membership in the returned account keys, including lookup keys, and requests transaction versions through 1. Some providers may reject that option. It does not check for a particular instruction, program invocation or success status.
- For complex subscriptions, supply your own independently filtered reference in the format of `reference.json`. Retain every produced block and both hash fields, including blocks with zero matching IDs. Give the scope a descriptive name. Filter equivalence and cluster selection remain your responsibility.
- IDs are compared as strings after Base58 alphabet and length checks. A match says nothing about decoded payloads or intermediate account writes. Use finalized rows only. Capture is sequential, limited to 10,000 slots and 32 MiB per response. The audit holds the window in memory. Start small. Avoid publishing raw captures from private subscriptions.

## Reproduce the benchmark

```sh
python3 -m unittest -v
python3 benchmark.py
```

The synthetic benchmark covers 1,000 produced blocks with 100 IDs each. Every ten blocks contain four separate faults. One block loses a row, one gains a duplicate, one replaces an ID with a duplicate, and one substitutes an unrelated ID. That leaves 100,000 rows in total. The clean control uses the original 1,000 blocks. The timing includes validation and reconciliation of already parsed inputs, excluding generation, network requests, JSON decoding and output. Each implementation warms up once before seven timed runs.

| Method | Affected blocks found | False alarms on clean blocks | Median on affected window |
| --- | ---: | ---: | ---: |
| Per block row counts | 200 / 400 | 0 / 1,000 | 10.359 ms |
| Signature comparison | 400 / 400 | 0 / 1,000 | 225.115 ms |

The count baseline is a local implementation of a simpler check. The timings measure different amounts of work. See `results.json` for each run on Linux x86_64, Python 3.12.16. The benchmark makes no claim about live throughput. Run `python3 benchmark.py --example` in an empty working directory using the script's absolute path to regenerate the example.

## Why this exists

[A reconnect scenario on X](https://x.com/0xlucyai/status/2134929600803201479) raised a practical question about the gap between a live stream and committed data. [Yellowstone](https://github.com/rpcpool/yellowstone-grpc/blob/master/CHANGELOG.md) covers replay and reconnect behaviour. [Shyft's integrity checker](https://github.com/Shyft-to/solana-grpc-integrity-checker) compares transaction counts from gRPC and RPC. This tool checks the database export after recovery, even when counts agree. Tests also use the two example IDs from the abbreviated Solana devnet documentation response for slot 378967388.
