import contextlib
import io
import json
import random
import unittest
from unittest.mock import patch

from benchmark import fixture, count_only, token
from replay_check import audit, capture, main, read_rows, reference, rpc


class ReplayTest(unittest.TestCase):
    def setUp(self):
        self.doc, self.rows = fixture(3, 2)
        self.blocks = self.doc["blocks"]

    def test_out_of_order(self):
        self.blocks.reverse()
        r = audit(self.doc, reversed(self.rows))
        self.assertEqual((r["status"], r["reconciled_through"], r["skipped_slots"]),
                         ("match", 904, 1))

    def test_duplicate_masks_loss(self):
        missing = self.rows[2]["signature"]
        self.rows[2] = self.rows[3]
        self.assertFalse(count_only(self.doc, self.rows))
        r = audit(self.doc, self.rows)
        self.assertEqual(r["issues"][0]["missing"], [missing])
        self.assertEqual((r["duplicate_rows"], r["reconciled_through"],
                          r["highest_stored_slot"]), (1, 902, 904))

    def test_wrong_slot(self):
        self.rows[0]["slot"] = 902
        r = audit(self.doc, self.rows)
        self.assertTrue(r["issues"][1]["skipped"])
        self.assertEqual((r["unexpected"], r["missing"]), (1, 1))

    def test_extra_copies(self):
        r = audit(self.doc, self.rows + self.rows[:1] * 3)
        self.assertEqual(r["duplicate_rows"], 3)
        self.assertEqual(r["reconciled_through"], 900)

    def test_no_rows(self):
        r = audit(self.doc, [])
        self.assertEqual(r["missing"], 6)
        self.assertIsNone(r["highest_stored_slot"])

    def test_filtered_empty(self):
        for block in self.blocks:
            block["signatures"] = []
        self.doc["scope"] = "custom:empty"
        self.assertEqual(audit(self.doc, [])["reconciled_through"], 904)

    def test_missing_block_is_not_skip(self):
        self.blocks.pop(1)
        with self.assertRaisesRegex(ValueError, "missing reference block at 903"):
            reference(self.doc)

    def test_unknown_tail(self):
        self.doc["through"] = 905
        with self.assertRaises(ValueError):
            reference(self.doc)

    def test_hash_mismatch(self):
        self.blocks[-1]["previousBlockhash"] = token(44, 43)
        with self.assertRaisesRegex(ValueError, "broken blockhash"):
            reference(self.doc)

    def test_invalid_parent(self):
        self.blocks[-1]["parentSlot"] = 904
        with self.assertRaises(ValueError):
            reference(self.doc)

    def test_duplicate_reference(self):
        self.blocks[0]["signatures"] *= 2
        with self.assertRaises(ValueError):
            reference(self.doc)

    def test_disconnected_block(self):
        self.blocks.append(dict(self.blocks[0], slot=902, blockhash=token(902, 43)))
        with self.assertRaises(ValueError):
            reference(self.doc)

    def test_unfinalized(self):
        self.doc["commitment"] = "processed"
        with self.assertRaises(ValueError):
            reference(self.doc)

    def test_malformed_rows(self):
        for row in (dict(slot=True, signature=token(1)), dict(slot=901, signature=""),
                    dict(slot=900, signature=token(1)), dict(slot=905, signature=token(1))):
            with self.subTest(row=row), self.assertRaises(ValueError):
                audit(self.doc, [row])

    def test_duplicate_json_key(self):
        with self.assertRaises(ValueError):
            list(read_rows(['{"slot":901,"slot":902,"signature":"x"}']))

    def test_capture_chain(self):
        queries = []

        def call(method, args):
            self.assertEqual(method, "getBlock")
            self.assertEqual(args[1]["commitment"], "finalized")
            self.assertEqual(args[1]["transactionDetails"], "signatures")
            queries.append(args[0])
            return next(b for b in self.blocks if b["slot"] == args[0])

        doc = capture(900, 904, call=call)
        self.assertEqual(queries, [904, 903, 901])
        self.assertEqual(audit(doc, self.rows)["status"], "match")

    def test_account_including_lookup(self):
        key = token(3, 43)
        tx = dict(accountKeys=[dict(pubkey=key, source="lookupTable")],
                  signatures=[token(8), token(9)])
        block = dict(self.blocks[0], transactions=[dict(transaction=tx)])
        for account, expected in [(key, [token(8)]), (token(5, 43), [])]:
            doc = capture(900, 901, account, lambda *_: block)
            self.assertEqual(doc["blocks"][0]["signatures"], expected)

    def test_no_data(self):
        with self.assertRaises(ValueError):
            capture(900, 904, call=lambda *_: None)

    def test_bad_window(self):
        for end in (900, 899, 10901):
            with self.assertRaises(ValueError):
                capture(900, end, call=lambda *_: self.fail("unexpected call"))

    @patch.dict("os.environ", SOLANA_RPC_URL="https://example.invalid/key")
    @patch("replay_check.build_opener")
    def test_rpc_envelope(self, opener):
        read = opener.return_value.open.return_value.__enter__.return_value.read
        for result in ('{"id":1,"jsonrpc":"2.0","error":{}}',
                       '{"id":1,"jsonrpc":"2.0","result":null}',
                       '{"id":2,"jsonrpc":"2.0","result":{}}'):
            read.return_value = result.encode()
            with self.assertRaises(ValueError):
                rpc("getBlock", [])
        read.return_value = b'{"id":1,"jsonrpc":"2.0","result":{"slot":3}}'
        self.assertEqual(rpc("getBlock", []), {"slot": 3})

    def test_cli(self):
        with patch("builtins.open", side_effect=lambda *_a, **_k: io.StringIO(json.dumps(self.doc))):
            for data, status in [("", 1), ("{", 2), ("\n".join(map(json.dumps, self.rows)), 0)]:
                out = io.StringIO()
                with patch("sys.stdin", io.StringIO(data)), contextlib.redirect_stdout(out), \
                        contextlib.redirect_stderr(out):
                    self.assertEqual(main(["check", "ref", "-", "--json"]), status)
                if status == 2:
                    self.assertIn("UNRESOLVED", out.getvalue())
                    self.assertNotIn("reconciled_through", out.getvalue())
                else:
                    self.assertIn("reconciled_through", json.loads(out.getvalue()))

    def test_documented_devnet_sample(self):
        # Project just the two example IDs from the Solana getBlock docs.
        # The published response is abbreviated, so never call this a full block.
        ids = ["3PmdczxEJbq2gR1zRhbTXcU92cTo9EYT9FpExT5vrf9TVLkKhakKbKBg9BX4WxRqVwWUTNBgpPWt4ybPAw71BS6K",
               "MXEwUkk9d9NdEQkVoDd4vvnr1Jki9Xf1yVsbsW4jT7GRhGpf48uySGMSgyrrUMP3zjeGtm4cC776X4ASFu3C1S6"]
        block = dict(blockhash="CFPsud8DsrxUJGs5WjnB1jbqBCajYXJtuEmBfPUNXBh3",
                     previousBlockhash="2SS9WkNqMdHkY8iki5CvzjeBkbiXSsDE2zY4oZHv7fDM",
                     parentSlot=378967387, signatures=ids)
        doc = capture(378967387, 378967388, call=lambda *_: block)
        doc["scope"] = "docs:two-sample-ids"
        rows = [dict(slot=378967388, signature=s) for s in ids]
        self.assertEqual(audit(doc, rows)["status"], "match")
        result = audit(doc, [rows[0], rows[0]])
        self.assertEqual(result["issues"][0]["missing"], [ids[1]])

    def test_random_replays(self):
        rng = random.Random(901)
        for _ in range(100):
            rows = rng.choices(self.rows, k=rng.randrange(12))
            bad = sorted({r["slot"] for r in self.rows if rows.count(r) != 1})
            result = audit(self.doc, rows)
            self.assertEqual([i["slot"] for i in result["issues"]], bad)
            self.assertEqual(result["reconciled_through"], bad[0] - 1 if bad else 904)


if __name__ == "__main__":
    unittest.main()
