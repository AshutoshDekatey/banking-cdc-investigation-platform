"""Regression tests for the exact-state milestone gate (no external services)."""
import unittest
from copy import deepcopy

from banking.m1_acceptance import acceptance, fingerprint, validate_snapshot


def valid():
    return {
        "source_active": 148, "target_active": 148, "target_deleted": 12,
        "source_matches_target": True, "poison_records": 1,
        "receipt_counts": {"accepted": 285, "tombstone": 12, "quarantined": 1},
        "fingerprint": fingerprint(["example", 123]),
    }


class TestM1Acceptance(unittest.TestCase):
    def test_equal_snapshots_pass(self):
        report = acceptance(valid(), valid(), valid())
        self.assertEqual(report["status"], "PASS")
        self.assertTrue(report["checks"]["replay_unchanged"])

    def test_counts_and_row_equality_not_optional(self):
        for key, value in [("target_active", 147), ("target_deleted", 0),
                           ("poison_records", 0), ("source_matches_target", False)]:
            data = valid() | {key: value}
            with self.subTest(key=key), self.assertRaises(ValueError):
                validate_snapshot(data)

    def test_digest_detects_changed_state_with_same_counts(self):
        original = valid()
        altered = original | {"fingerprint": fingerprint(["changed", 123])}
        with self.assertRaisesRegex(ValueError, "Replay changed"):
            acceptance(original, altered, original)
        with self.assertRaisesRegex(ValueError, "Backfill failed"):
            acceptance(original, original, altered)

    def test_replay_duplicate_receipt_rejected(self):
        original = valid()
        altered = deepcopy(original)
        altered["receipt_counts"]["accepted"] += 1
        with self.assertRaisesRegex(ValueError, "Replay changed"):
            acceptance(original, altered, original)

    def test_invalid_receipt_outcomes_rejected(self):
        data = valid()
        data["receipt_counts"]["quarantined"] = 0
        with self.assertRaises(ValueError):
            validate_snapshot(data)

    def test_hash_changes_on_subtle_amount_change(self):
        self.assertNotEqual(fingerprint([("id", 12000)]), fingerprint([("id", 12001)]))
        self.assertEqual(fingerprint({"a": 1, "b": 2}), fingerprint({"b": 2, "a": 1}))


if __name__ == "__main__":
    unittest.main()
