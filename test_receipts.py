"""Offline receipt reconciliation tests."""
import base64
import io
import itertools
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from benchmark import fixture, token
from filter_bench import capture_blocks, fixture as filtered_fixture
from receipts import CATEGORIES, compare, main, transaction_id, yellowstone_row


class Receipts(unittest.TestCase):
    def test_presence_and_multiplicity(self):
        doc, rows = fixture(1, 1)
        sig = rows[0]["signature"]
        groups = {(True, False, False): "missing_both",
                  (True, True, False): "received_only",
                  (True, False, True): "stored_only",
                  (False, True, False): "unexpected_receipt",
                  (False, False, True): "unexpected_storage",
                  (False, True, True): "unexpected_both"}
        for expected, seen, stored in itertools.product(range(2), range(4), range(4)):
            with self.subTest(expected=expected, seen=seen, stored=stored):
                doc["blocks"][0]["signatures"] = [sig] * expected
                result = compare(doc, rows * seen, rows * stored)
                group = groups.get((bool(expected), bool(seen), bool(stored)))
                self.assertEqual([k for k in CATEGORIES if result[k]], [group] if group else [])
                if group:
                    self.assertEqual(result["issues"][0][group], [sig])
                self.assertEqual(result["receipt_repeats"], max(seen - 1, 0))
                self.assertEqual(result["storage_duplicates"], max(stored - 1, 0))
                self.assertEqual(result["status"] == "match", group is None and stored <= 1)
                self.assertEqual(result["storage_reconciled_through"], 901 if stored == expected else 900)

    def test_repeat_before_mismatch_and_skip(self):
        doc, rows = fixture(3, 2)
        received = rows + rows[:1] + [dict(rows[2], slot=902)]
        result = compare(doc, reversed(received), rows)
        self.assertEqual(result["first_mismatch"], 902)
        self.assertTrue(result["issues"][1]["skipped"])
        self.assertEqual(result["unexpected_receipt"], 1)
        self.assertEqual(result["storage_reconciled_through"], 904)
        self.assertEqual(compare(doc, received, reversed(rows)), result)

    def test_same_count_different_path(self):
        doc, rows = fixture(1, 3)
        result = compare(doc, [rows[0], rows[1], rows[1]], [rows[1], rows[1], rows[2]])
        self.assertEqual(result["issues"][0]["received_only"], [rows[0]["signature"]])
        self.assertEqual(result["issues"][0]["stored_only"], [rows[2]["signature"]])
        self.assertEqual(result["storage_duplicates"], 1)

    def test_filtered_window(self):
        blocks, clean, dirty = filtered_fixture(5, 8)
        doc = capture_blocks(blocks)
        result = compare(doc, clean, dirty)
        self.assertEqual(result["scope"], doc["scope"])
        self.assertEqual((result["received_only"], result["unexpected_storage"],
                          result["storage_duplicates"]), (3, 1, 2))
        self.assertEqual(compare(doc, clean * 2, clean)["status"], "match")

    def test_protojson(self):
        encode = lambda raw: base64.b64encode(raw).decode()
        self.assertEqual(transaction_id(encode(bytes(64))), "1" * 64)
        self.assertEqual(transaction_id(encode(bytes(63) + b"\x3a")), "1" * 63 + "21")
        sig = encode(bytes(64))
        for invalid in (sig[:-1], sig[:-3] + "B==", sig.replace("A", "!"),
                        encode(bytes(63)), encode(bytes(65)), None):
            with self.assertRaises(ValueError):
                transaction_id(invalid)
        for bad in (True, 1.5, "01", "-1", "18446744073709551616"):
            with self.assertRaises(ValueError):
                yellowstone_row({"transaction": {"slot": bad, "transaction": {"signature": sig}}})


class Command(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.ref = Path(folder.name) / "ref.json"
        self.db = Path(folder.name) / "db.jsonl"
        self.doc, rows = fixture(1, 1)
        self.row = json.dumps(rows[0])
        self.ref.write_text(json.dumps(self.doc))
        self.db.write_text(self.row)

    def run_cli(self, data, *flags, stored=None):
        out, err = io.StringIO(), io.StringIO()
        with patch("sys.stdin", io.StringIO(data)), redirect_stdout(out), redirect_stderr(err):
            status = main([str(self.ref), "-", stored or str(self.db), "--json", *flags])
        return status, out.getvalue(), err.getvalue()

    def test_update_to_committed_id(self):
        signature = "AOCjQ2VMhBl6Om2mRzPhutCMqEgoMtB5HIgPTjyqbk/doAEcJDDw/KQOztfk+amUDHM1g3qR9wR9wR1lLN5XAQ=="
        update = dict(filters=["one", "two"], transaction=dict(
            slot="901", transaction=dict(signature=signature)))
        # The bundled example uses synthetic IDs. Use an independent Base58 vector here.
        txid = "1" + "2" * 79 + "11111112"
        self.doc["blocks"][0]["signatures"] = [txid]
        self.ref.write_text(json.dumps(self.doc))
        self.db.write_text(json.dumps(dict(slot=901, signature=txid)))
        code, out, err = self.run_cli(json.dumps(update), "--yellowstone")
        self.assertEqual((code, err), (0, ""))
        self.assertEqual(json.loads(out)["receipt_rows"], 1)

    def test_invalid_input_has_no_report(self):
        for data in ("{", '{"slot":901,"slot":901,"signature":"' + token(1) + '"}',
                     self.row.replace("901", "902"), "null", "[]"):
            code, out, err = self.run_cli(self.row + "\n" + data)
            self.assertEqual((code, out), (2, ""))
            self.assertIn("UNRESOLVED", err)
        self.assertEqual(self.run_cli('{"ping":{}}', "--yellowstone")[:2], (2, ""))
        self.assertEqual(self.run_cli("", stored="-")[:2], (2, ""))
        self.db.write_text("bad row")
        self.assertIn("stored row at line 1", self.run_cli(self.row)[2])

    def test_missing_log_vs_empty_export(self):
        code, out, _ = self.run_cli("")
        self.assertEqual(code, 1)
        self.assertEqual(json.loads(out)["stored_only"], 1)
        self.db.unlink()
        self.assertEqual(self.run_cli("")[:2], (2, ""))

    def test_incomplete_reference(self):
        self.doc["blocks"] = []
        self.ref.write_text(json.dumps(self.doc))
        self.assertEqual(self.run_cli(self.row)[:2], (2, ""))


if __name__ == "__main__":
    unittest.main()
