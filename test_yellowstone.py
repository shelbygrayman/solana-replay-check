"""Offline correctness and integration tests for filtered references."""
import contextlib
import io
import itertools
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from benchmark import token
from filter_bench import DEX, FILTERS, OTHER, PAYER, VAULT, capture_blocks, example, fixture, item
from replay_check import audit, decode, read_rows
from yellowstone import VOTE, filtered_capture, identifier, main, parse_filters, parse_rule, transaction


class FilterTests(unittest.TestCase):
    def test_membership_truth_table(self):
        # Exhaust all presence, include, exclude and required masks over three keys.
        groups = [list(c) for i in range(4) for c in itertools.combinations([PAYER, DEX, OTHER], i)]
        for inc, exc, req in itertools.product(groups, repeat=3):
            rule = parse_rule(dict(account_include=inc, account_exclude=exc, account_required=req))
            for keys in groups:
                expected = ((not inc or any(x in keys for x in inc))
                            and not any(x in keys for x in exc) and all(x in keys for x in req))
                self.assertEqual(rule.matches("id", set(keys), False, False), expected)

    def test_failed_and_signature(self):
        args = transaction(item(3))
        self.assertTrue(parse_rule({"failed": True, "signature": args[0]}).matches(*args))
        self.assertFalse(parse_rule({"failed": False}).matches(*args))
        self.assertFalse(parse_rule({"signature": token(1, 88)}).matches(*args))
        self.assertTrue(parse_rule({}).matches(*args))

    def test_loaded_addresses(self):
        tx = item(1)
        self.assertIn(VAULT, transaction(tx)[1])
        table = tx["transaction"]["message"]["addressTableLookups"][0]
        table["readonlyIndexes"] = [4]
        tx["meta"]["loadedAddresses"]["readonly"].append(DEX)
        self.assertTrue(parse_rule({"accountRequired": [DEX, VAULT]}).matches(*transaction(tx)))
        self.assertFalse(parse_rule({"accountExclude": [DEX]}).matches(*transaction(tx)))

    def test_simple_vote_is_not_account_membership(self):
        tx = item(6)
        self.assertTrue(transaction(tx)[2])
        tx["transaction"]["message"]["instructions"] *= 2
        self.assertFalse(transaction(tx)[2])
        tx = item(6)
        tx["transaction"]["message"]["instructions"][0]["programIdIndex"] = 0
        self.assertFalse(transaction(tx)[2])
        tx = item(6)
        tx["version"] = 1
        self.assertFalse(transaction(tx)[2])

    def test_documented_legacy_vote(self):
        # Project the first transaction in the abbreviated getBlock devnet example.
        tx = item(6)
        msg = tx["transaction"]["message"]
        msg["accountKeys"] = ["Cw6X5R68muAyGRCb7W8ZSP2YbaRjwMs1t5sBEPkhdwbM",
                              "7AETLyAGJWjp6AWzZqZcP362yv5LQ3nLEdwnXNjdNwwF", VOTE]
        msg["instructions"] = [{"programIdIndex": 2}]
        tx["transaction"]["signatures"] = [
            "3PmdczxEJbq2gR1zRhbTXcU92cTo9EYT9FpExT5vrf9TVLkKhakKbKBg9BX4WxRqVwWUTNBgpPWt4ybPAw71BS6K"]
        self.assertTrue(parse_rule(dict(vote=True, failed=False)).matches(*transaction(tx)))

    def test_key_size_and_leading_zeros(self):
        self.assertEqual(identifier("1" * 32, 32), "1" * 32)
        for value in ("1" * 33, "0" * 32, "z" * 44, token(1, 43)):
            with self.assertRaises(ValueError):
                identifier(value, 32)

    def test_bad_filters_before_network(self):
        call = Mock()
        for rule in ({"vote": 0}, {"failed": None}, {"accountInclude": DEX},
                     {"accountInclude": [], "account_include": []},
                     {"accountExclude": ["invalid"]}, {"signature": DEX}, {"extra": True}):
            with self.assertRaises(ValueError):
                filtered_capture(900, 901, {"transactions": {"t": rule}}, call)
        call.assert_not_called()
        for config in ({}, {"transactions": {}}, {"transactions": {"": {}}},
                       {"transactions": {"all": {}}, "accounts": {}}):
            with self.assertRaises(ValueError):
                parse_filters(config)
        with self.assertRaises(ValueError):
            decode('{"transactions":{"a":{},"a":{}}}')


class CaptureTests(unittest.TestCase):
    def test_request_and_union(self):
        blocks, clean, _ = fixture(1, 8)
        call = Mock(return_value=blocks[901])
        doc = filtered_capture(900, 901, FILTERS, call)
        call.assert_called_once_with("getBlock", [901, dict(commitment="finalized", rewards=False,
                                    encoding="json", transactionDetails="full", maxSupportedTransactionVersion=1)])
        self.assertEqual(doc["selection"], dict(scanned=8, selected=3, overlapping=1,
                                               matches=dict(swaps=2, vault=2)))
        self.assertEqual(audit(doc, clean)["status"], "match")
        self.assertNotIn(json.dumps(DEX), json.dumps(doc))

    def test_zero_matches_and_proven_skip(self):
        blocks, _, _ = fixture(3, 8)
        del blocks[902]
        blocks[903].update(parentSlot=901, previousBlockhash=blocks[901]["blockhash"])
        doc = capture_blocks(blocks, {"transactions": {"none": {"signature": token(123, 88)}}})
        r = audit(doc, [])
        self.assertEqual((r["produced_blocks"], r["skipped_slots"], r["reconciled_through"]), (2, 1, 903))
        self.assertEqual(doc["selection"]["matches"], {"none": 0})

    def test_missing_and_disconnected_blocks(self):
        blocks, _, _ = fixture(2, 8)
        blocks[902]["previousBlockhash"] = token(999, 44)
        with self.assertRaises(ValueError):
            capture_blocks(blocks)
        with self.assertRaises(ValueError):
            filtered_capture(900, 902, FILTERS, lambda *_: None)

    def test_corrupt_excluded_transaction_stops_capture(self):
        for bad in (dict(meta=None), dict(version=False), dict(meta={"err": False}),
                    dict(version=2), dict(transaction=None)):
            blocks, _, _ = fixture(1, 8)
            blocks[901]["transactions"][-1].update(bad)
            with self.assertRaisesRegex(ValueError, "slot 901, transaction 7"):
                capture_blocks(blocks)

    def test_partial_lookup_fails_closed(self):
        blocks, _, _ = fixture(1, 8)
        blocks[901]["transactions"][1]["meta"]["loadedAddresses"]["writable"].clear()
        with self.assertRaisesRegex(ValueError, "loaded address count"):
            capture_blocks(blocks)

    def test_repeated_nonmatching_id(self):
        blocks, _, _ = fixture(1, 8)
        txs = blocks[901]["transactions"]
        txs.append(txs[-1])
        with self.assertRaisesRegex(ValueError, "repeated transaction"):
            capture_blocks(blocks)

    def test_offline_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "demo"
            example(root)
            args = [str(root / "filters.json"), "--after", "900", "--through", "905",
                    "--blocks", str(root / "blocks.json")]
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(args), 0)
            doc = decode(out.getvalue())
            with (root / "dirty.jsonl").open() as f:
                result = audit(doc, read_rows(f))
            self.assertEqual([r["slot"] for r in result["issues"]], [901, 902, 903, 904])
            self.assertEqual(result["expected_ids"], result["stored_rows"])
            args[4] = "904"
            with contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(main(args), 2)
                self.assertEqual(stdout.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
