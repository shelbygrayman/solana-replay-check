# Solana Replay Check

Your stream came back. Did the missing transactions come back with it?

Compare rows committed by a Solana indexer with transaction IDs from finalized blocks. Find the first unresolved slot, export the exact missing IDs, and catch a duplicate that hides a dropped transaction. Python 3.10+ with no dependencies.

Using more than one transaction filter? [Try the offline Yellowstone example](#audit-a-filtered-yellowstone-stream).

Already logging incoming transactions? [Compare receipts with committed rows](#did-the-app-see-the-missing-transaction).

Found a gap? [Recover just the missing transactions](#recover-missing-transactions).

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

Each run reads three recent finalized blocks and fetches the affected block again for a [controlled repair](#recover-missing-transactions). Slots and totals change. No wallet is needed. Public endpoints may rate limit requests.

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

## Audit a filtered Yellowstone stream

A swap can match two subscriptions and still produce one database row. A failed transaction can mention the right program and produce no row at all. Build the expected set from the filters your indexer actually used.

Try this offline in a fresh directory containing the scripts. The example command creates a new folder and refuses to overwrite one.

```sh
python3 filter_bench.py --example sample
python3 yellowstone.py sample/filters.json --blocks sample/blocks.json \
  --after 900 --through 905 > sample/window.json &&
python3 replay_check.py check sample/window.json sample/clean.jsonl &&
python3 replay_check.py check sample/window.json sample/dirty.jsonl
```

Both exports have 15 rows. The clean one passes. The second exits 1 with three missing IDs, one unexpected ID and two duplicate rows. The checkpoint stays at 900. Add `--json` to the last command to inspect the exact IDs.

### Use your own filters

Copy just the `transactions` section of your [Yellowstone request](https://github.com/rpcpool/yellowstone-grpc#transactions) into a local file. For example, this rule selects successful transactions mentioning the Token Program and excludes simple votes.

```json
{
  "transactions": {
    "token": {
      "accountInclude": ["TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"],
      "vote": false,
      "failed": false
    }
  }
}
```

Set `SOLANA_RPC_URL` as described above. Replace the example bounds with your own trusted checkpoint and finalized end block. Keep captures outside the repository.

```sh
python3 yellowstone.py filters.json --after 378967387 --through 378967388 > window.json &&
python3 replay_check.py check window.json committed.jsonl --json
```

| Field | Selection rule |
| --- | --- |
| `accountInclude` | At least one listed key appears |
| `accountRequired` | All listed keys appear |
| `accountExclude` | None of the listed keys appear |
| `signature` | First signature matches exactly |
| `failed` | True selects failures, false selects successes |
| `vote` | True selects simple votes, false excludes them |

Snake case also works. Conditions within one rule must all hold. Empty lists impose no condition. Omit a boolean to allow both states. A named empty object selects everything. A transaction matching several names appears once. Use this mode for a database with one row per transaction. For separate destinations, audit one rule and its corresponding export at a time.

The reference file includes `selection.matches` per rule, `scanned`, `selected` and `overlapping` totals. The scope identifies the sorted JSON config by SHA-256. Treat the file as private. It contains rule names and transaction IDs. The checker cannot tell whether you exported the correct database rows or used the same filters throughout the window.

### Evidence and limits

- Live capture requests full finalized JSON blocks with transaction versions through 1. Only the block request goes to the provider. Filters run locally. For offline use, pass `--blocks` with a JSON array of full `getBlock` result objects, each augmented with its numeric `slot`. Supply exactly the produced blocks in the window. The caller must verify finality for saved data.
- Account matching uses static keys and resolved lookup addresses. Membership alone cannot establish that a particular instruction ran. Votes use the [Solana simple vote definition](https://docs.rs/solana-client/4.1.0/solana_client/rpc_response/transaction/simple_vote_transaction_checker/fn.is_simple_vote_transaction_impl.html). Check provider semantics before relying on this reconstruction.
- This mode covers the six fields above. It rejects other filter fields, incomplete lookup counts, missing metadata and broken ancestry. Exit 2 gives no usable reference. It cannot prove that an RPC returned every transaction or reproduce provider-specific stream behaviour. Full blocks can exceed the existing 32 MiB response limit.

### Reproduce the filtered benchmark

Run `python3 filter_bench.py` for seven timed runs after warmup. [Raw timings](filter_results.json) were recorded on Linux x86_64 with Python 3.12.16. The synthetic fixture uses 500 blocks with 80 transactions each and repeated account keys. Each rule matches 10,000 transactions. They share 5,000, leaving 15,000 distinct IDs. The clean export comes from fixed case numbers independent of the matcher.

Using only the example exchange key as a deliberately broader subscription reports 15,000 missing and 5,000 unexpected IDs on that clean export. Both intended rules together report zero. Building their reference took a median 505.618 ms. The audit timings below start with that reference already built.

| Audit | Affected blocks found | Clean blocks flagged | Median |
| --- | ---: | ---: | ---: |
| Row counts | 200 / 400 | 0 / 500 | 0.962 ms |
| Transaction IDs | 400 / 400 | 0 / 500 | 28.623 ms |

Every five blocks contain a deletion, a duplicate, a replacement with a duplicate, a replacement with a failed transaction and a clean control. The two replacements preserve block counts. The timings exclude fixture generation, JSON parsing, network and output. These are offline measurements. No live Yellowstone connection is used.

## Did the app see the missing transaction?

Compare a finalized reference with two independent exports. Log the first transaction signature at the point your application receives it, before deduplication. Export the database after the writer has caught up. Keep all repeats in both files.

Try it with the [offline Yellowstone example](#audit-a-filtered-yellowstone-stream) above. Use its clean export as a simulated receipt log.

```sh
python3 receipts.py sample/window.json sample/clean.jsonl sample/dirty.jsonl
```

```text
mismatch  |  15 expected  |  15 receipts  |  15 stored
0 missing from both  |  3 received only  |  0 stored only
unexpected IDs  |  0 receipts only  |  1 storage only  |  0 both
0 repeated receipts  |  2 duplicate stored rows
storage mismatch  |  reconciled through 900 of 905
first mismatch at 901 | use --json for IDs
```

All three counts agree. Three expected IDs reached the application and never appeared in the database export. Start with the queue, writer and export query. The first affected slot is 901, so the storage checkpoint stays at 900.

### Use real logs

Both exports use the same JSONL format as [stored.jsonl](stored.jsonl). Supply a numeric slot and a Base58 first signature. Replace either export path with `-` to read stdin. Use the same cluster, filters and window on both sides, excluding `after` and including `through`.

```sh
python3 receipts.py window.json received.jsonl committed.jsonl --json > comparison.json
```

For [Yellowstone transaction updates](https://github.com/rpcpool/yellowstone-grpc/blob/master/yellowstone-grpc-proto/proto/geyser.proto), add `--yellowstone`. Supply one transaction update per line in [ProtoJSON](https://protobuf.dev/programming-guides/json/) as the **receipt** file. The reader extracts `transaction.slot` (decimal string or integer) and `transaction.transaction.signature` (64 bytes in standard padded Base64). It converts the signature to Base58. Filter out heartbeats and other update types first. Raw protobuf, SDK buffer dumps and mixed streams are unsupported. The database file still uses the simple JSONL format.

| JSON field | What the evidence shows |
| --- | --- |
| `missing_both` | Expected ID absent from both exports. Check capture coverage and replay history. |
| `received_only` | Expected ID present only in receipts. Check processing and persistence. |
| `stored_only` | Expected ID present only in storage. Check other writers, backfills and gaps in logging. |
| `unexpected_receipt`, `unexpected_storage`, `unexpected_both` | ID outside the reference set in one or both exports. Check filters, commitment and forks. |
| `receipt_repeats`, `storage_duplicates` | Copies beyond the first for a given slot and signature. |

The first six counts refer to distinct slot and signature pairs. Repeats are counted separately. The `issues` array includes exact IDs and repeat counts, even on a repeat-only match. Keep reports and logs private.

Exit 0 means both sets match with one stored row per ID. Repeat deliveries alone are fine. Exit 1 means a set difference or duplicate stored row. `first_mismatch` covers both exports. `storage_reconciled_through` is the existing database checkpoint and ignores receipt gaps. Exit 2 means invalid input or unavailable evidence and produces no report.

Verify both exports succeeded. Empty files count as zero rows. A missing log entry cannot prove a provider dropped an update. Processed updates can belong to forks. The comparison checks transaction identities, not payloads, timestamps or execution order. It makes no network calls or database changes.

### Reproduce the receipt benchmark

Run `python3 receipt_bench.py` for seven runs after warmup. Each synthetic input has 100,000 entries across 1,000 produced blocks. Every block retains its row count. In each group of ten blocks, replace one ID with a duplicate in both exports, storage alone or receipts alone in three separate blocks. Two more blocks substitute either the same unexpected ID or different unexpected IDs across exports. Five blocks stay clean.

| Check | Affected blocks found | Median |
| --- | ---: | ---: |
| Stored row counts | 0 / 500 | 9.711 ms |
| Stored IDs | 400 / 500 | 171.585 ms |
| Receipts and stored IDs | 500 / 500 | 386.060 ms |
| Receipts and stored IDs including text parsing | 500 / 500 | 1341.569 ms |

The extra 100 blocks have receipt gaps and correct storage. Both ID checks found all 400 storage discrepancies. The receipt check also passed two controls with correct storage, one with clean receipts and one with every receipt delivered twice.

<details>
<summary>All seven timings in milliseconds on Linux x86_64 with Python 3.12.16</summary>

```text
Counts     10.089     9.711     9.673     9.296     9.290     9.852     9.803
Storage   190.449   162.700   164.844   195.961   171.585   160.247   183.183
Both      367.311   378.067   442.046   386.060   508.521   443.238   369.935
Text     1460.726  1531.771  1313.100  1217.229  1340.396  1341.569  1493.515
```

The first three checks use parsed inputs. The last includes reading in-memory JSON and simple JSONL strings. All exclude fixture generation, disk, network, ProtoJSON conversion and report serialization.

</details>

## Recover missing transactions

Start with a trusted finalized window and a consistent export of committed rows. The default command produces an offline plan. It sends nothing to an RPC.

```sh
python3 backfill.py reference.json stored.jsonl --json
```

The bundled example needs one ID from slot 903. A duplicate also needs review. The tool never removes rows or advances a checkpoint. The plan comes from the two original inputs each time.

### Try a full recovery offline

Run the [Yellowstone example](#audit-a-filtered-yellowstone-stream) above first. Its last command returns 1 intentionally. Start in a fresh example directory if you already have a staged file.

```sh
python3 backfill.py sample/window.json sample/dirty.jsonl \
  --blocks sample/blocks.json --output sample/staged.jsonl
```

The output contains exactly three missing transactions from three blocks. Check the effect of adding them to a copy of the export.

```sh
cat sample/dirty.jsonl sample/staged.jsonl | python3 replay_check.py check sample/window.json -
```

All missing IDs are now present. The two duplicate rows and one unexpected ID still need investigation. The checkpoint moves only to 901. The original export is untouched.

### Fetch from a provider

Set `SOLANA_RPC_URL` for the same cluster and use a new private path outside the repository. Check the plan and make sure the database export succeeded first. An empty export requests every selected transaction.

```sh
python3 backfill.py window.json committed.jsonl --max-blocks 10 --output ../staged.jsonl
```

The tool requests one full [getBlock](https://solana.com/developers/docs/rpc/http/getblock) response per affected block with finalized commitment, JSON encoding and versions through 1. Only slot numbers and the fixed RPC options go to the provider. The default cap is 25 blocks. Exceeding it stops the entire job before any requests. Offline mode accepts the same saved block format as the Yellowstone example and allows additional blocks.

For each requested slot, the blockhash, parent slot and parent hash must match. All expected IDs for that slot must be present. Unfiltered references also reject extra IDs. Repeated RPC IDs, unsupported selected transactions or incomplete required metadata abort the export. Filtered references define the trusted subset. The tool checks identities and structure, without authenticating the provider or verifying execution.

Each JSONL row contains `slot`, `signature`, `blockhash`, zero based block `index` and the full returned transaction entry under `payload`. Rows follow slot and block order. The file is published only after all checks succeed, using a hard link on the destination filesystem. Existing paths are never replaced. A clean window produces an empty file. Use the payloads with your normal idempotent ingestion path, then export again and run the original audit. Keep logs, exports and staged files private.

| Exit | Meaning |
| --- | --- |
| 0 | Original export matched. No work needed. |
| 1 | Original export differed. Review the plan or staged count, duplicates and unexpected IDs. |
| 2 | Input, cap, RPC, evidence or file error. No usable new export. |

### Mainnet check and benchmark

[29 December 2026 run](https://github.com/shelbygrayman/solana-replay-check/actions/runs/52464110264) compared 1,004 IDs from three finalized blocks. A local copy replaced one ID at 487294675 with a duplicate. One full block request recovered the missing payload. The checkpoint held at 487294674 until the known duplicate was removed from the copy, then reached 487294676. This was a controlled test on one provider. No production database was changed.

Run `python3 backfill_bench.py` to print all seven runs after warmup. Both paths audit the same 15,000 selected rows from 500 synthetic blocks of 80 transactions each, parse the requested JSON and check the exact recovered set. The baseline rereads every block. The targeted path uses the affected slots from the plan.

| Scenario | Missing IDs | Full reads | Targeted reads | Full median | Targeted median |
| --- | ---: | ---: | ---: | ---: | ---: |
| Clean | 0 | 500 | 0 | 208.730 ms | 34.544 ms |
| Five missing in each of 20 blocks | 100 | 500 | 20 | 182.804 ms | 43.007 ms |
| One missing per block | 500 | 500 | 500 | 279.853 ms | 257.055 ms |

The sparse case parsed 748,072 bytes instead of 18,701,801. Dense loss saves no reads. Timings are offline measurements on Linux x86_64 with Python 3.12.16, cyclic GC disabled. They exclude initial capture, fixture generation, network, disk and output serialization. A full block may be more expensive than a single transaction lookup for isolated losses.

## What the checker trusts

- Capture walks backward with one finalized [getBlock](https://solana.com/docs/rpc/http/getblock) call per produced block. Linked parent slots establish skipped intervals. A null response, mismatched hash link or missing required parent makes the window unresolved. The prior checkpoint is trusted. The checker does not authenticate the RPC provider or verify completeness inside a returned block.
- Default scope includes votes and failed transactions. Account mode checks membership in the returned account keys, including lookup keys, and requests transaction versions through 1. Some providers may reject that option. It does not check for a particular instruction, program invocation or success status.
- For subscriptions outside the supported filters, supply your own independently filtered reference in the format of `reference.json`. Retain every produced block and both hash fields, including blocks with zero matching IDs. Give the scope a descriptive name. Filter equivalence and cluster selection remain your responsibility.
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
