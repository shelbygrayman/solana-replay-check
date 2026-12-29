"""Offline tests for missing payload retrieval and publication."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from backfill import main, plan, recover, stage
from filter_bench import capture_blocks, fixture
from live_smoke import verify
from replay_check import audit


class Backfill(unittest.TestCase):
    def setUp(self):
        self.blocks, self.clean, self.dirty = fixture(5, 8)
        self.ref = capture_blocks(self.blocks)
        self.calls = []

    def fetch(self, method, params):
        n, cfg = params
        self.assertEqual(method, "getBlock")
        self.assertEqual(cfg, dict(commitment="finalized", encoding="json",
                                   transactionDetails="full", rewards=False,
                                   maxSupportedTransactionVersion=1))
        self.calls.append(n)
        return self.blocks[n]

    def get(self, rows, limit=25):
        work = plan(self.ref, rows)
        return list(recover(self.ref, work["gaps"], self.fetch, limit))

    def test_multiple_missing_ids_share_one_fetch(self):
        data = self.get(self.clean[3:])
        self.assertEqual(self.calls, [901])
        self.assertEqual([r["index"] for r in data], [0, 1, 2])
        self.assertEqual([r["signature"] for r in data], [r["signature"] for r in self.clean[:3]])
        self.assertEqual(audit(self.ref, self.clean[3:] + data)["status"], "match")
        self.assertEqual(data[1]["payload"], self.blocks[901]["transactions"][1])

    def test_clean_and_repeated_only(self):
        self.assertEqual(self.get(self.clean, 0), [])
        self.assertEqual(self.get(self.clean * 2), [])
        self.assertFalse(self.calls)

    def test_only_missing_even_when_counts_agree(self):
        staged = self.get(self.dirty)
        self.assertEqual(self.calls, [901, 903, 904])
        result = audit(self.ref, self.dirty + staged)
        self.assertEqual((result["missing"], result["duplicate_rows"], result["unexpected"]),
                         (0, 2, 1))
        self.assertEqual(result["reconciled_through"], 901)

    def test_cap_prevents_all_reads(self):
        with self.assertRaises(ValueError):
            self.get(self.dirty, 2)
        self.assertFalse(self.calls)

    def test_wrong_block_or_parent(self):
        for k, value in dict(slot=902, parentSlot=True, previousBlockhash="bad",
                             blockhash="bad").items():
            with self.subTest(k=k), patch.dict(self.blocks[901], {k: value}):
                with self.assertRaises(ValueError):
                    self.get(self.dirty)

    def test_incomplete_or_duplicate_block(self):
        block = self.blocks[901]
        txs = block["transactions"]
        for changed in (txs[1:], txs[:-6], txs + txs[:1]):
            with patch.dict(block, transactions=changed), self.assertRaises(ValueError):
                self.get(self.dirty)

    def test_unfiltered_extra_id(self):
        self.ref["scope"] = "all"
        with self.assertRaises(ValueError):
            self.get(self.dirty)

    def test_incomplete_payload(self):
        tx = self.blocks[901]["transactions"][2]
        for k, value in (("meta", None), ("version", 2), ("version", True)):
            with patch.dict(tx, {k: value}), self.assertRaises(ValueError):
                self.get(self.dirty)

    def test_no_partial_file(self):
        del self.blocks[904]["transactions"][:]
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "staged.jsonl"
            gaps = plan(self.ref, self.dirty)["gaps"]
            with self.assertRaises(ValueError):
                stage(path, recover(self.ref, gaps, self.fetch))
            self.assertEqual(self.calls, [901, 903, 904])
            self.assertEqual(list(path.parent.iterdir()), [])

    def test_output_created_by_another_writer(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "other"

            def interrupted():
                path.write_text("original")
                yield {"test": 1}

            with self.assertRaises(FileExistsError):
                stage(path, interrupted())
            self.assertEqual(path.read_text(), "original")

    def test_command(self):
        with tempfile.TemporaryDirectory() as folder:
            ref, blocks, out = [Path(folder) / n for n in ("ref", "blocks", "out")]
            ref.write_text(json.dumps(self.ref))
            blocks.write_text(json.dumps(list(self.blocks.values())))

            def run(data, *args):
                stdin = io.StringIO("".join(json.dumps(r) + "\n" for r in data))
                stdout = io.StringIO()
                with patch("sys.stdin", stdin), redirect_stdout(stdout), redirect_stderr(io.StringIO()):
                    code = main([str(ref), "-", "--json", *map(str, args)])
                return code, json.loads(stdout.getvalue()) if stdout.getvalue() else None

            self.assertEqual(run(self.clean)[0], 0)
            self.assertEqual(run(self.dirty)[1]["staged"], 0)
            options = ("--blocks", blocks, "--output", out)
            code, result = run(self.dirty, *options)
            self.assertEqual((code, result["staged"]), (1, 3))
            self.assertEqual(len(out.read_text().splitlines()), 3)
            self.assertEqual(run(self.dirty, *options), (2, None))
            self.assertEqual(run([{"slot": True}]), (2, None))

    def test_live_path_with_mock_rpc(self):
        methods = []

        def call(method, params):
            if method == "getSlot":
                return 937
            if method == "getBlocks":
                return list(self.blocks)
            methods.append(params[1]["transactionDetails"])
            block = self.blocks[params[0]]
            ids = [t["transaction"]["signatures"][0] for t in block["transactions"]]
            return dict(block, signatures=ids)

        slots, clean, fault, added, repaired = verify(call)
        self.assertEqual(methods.count("full"), 1)
        self.assertEqual(slots, [903, 904, 905])
        self.assertEqual([r["reconciled_through"] for r in (clean, fault, added, repaired)],
                         [905, 903, 903, 905])


if __name__ == "__main__":
    unittest.main()
