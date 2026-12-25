import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import attribute_review as review  # noqa: E402


class Review(unittest.TestCase):
    def setUp(self):
        self.base = dict(
            id="a",
            op="demo",
            environment="fixture",
            scope="all",
            window="warm",
            source="receipt-a",
            rule="inverse",
            rule_source="example",
            snapshot="tb",
            version="v1",
            total_cases=3,
            stage="measured",
            binding="matched",
            status="Pass",
            score=60,
            best={"p": 1},
            times={"p": 2},
        )
        self.alt = dict(
            self.base,
            id="b",
            source="receipt-b",
            version="v2",
            score=65,
            times={"p": 1.5},
        )

    def test_contribution_and_noise(self):
        r = review.compare(
            [
                self.base,
                self.alt,
                dict(self.base, id="c", source="receipt-c", score=61),
            ],
            None,
        )
        self.assertEqual(r["control_range"], 1)
        self.assertEqual(r["delta_points"]["score"], 5)
        self.assertIsNone(r["absolute_group_points"])
        self.assertIsNone(r["potential_gain"])

    def test_incomparable(self):
        for key in (
            "window",
            "environment",
            "op",
            "rule",
            "snapshot",
            "binding",
            "status",
            "scope",
        ):
            with self.subTest(key=key):
                result = review.compare(
                    [self.base, dict(self.alt, **{key: "other"})], None
                )
                self.assertIsNone(result["delta_points"])
                self.assertTrue(result["issues"])

    def test_duplicate_not_control(self):
        with self.assertRaises(ValueError):
            review.compare([self.base, self.alt, self.base], None)
        with self.assertRaises(ValueError):
            review.compare([self.base, self.alt, dict(self.base, id="copy")], None)

    def test_feasibility_requires_hit_and_comparable_control(self):
        pair = [
            dict(r, hit="confirmed", hit_source="trace-" + r["id"])
            for r in (self.base, self.alt)
        ]
        repeat = dict(self.base, id="c", source="receipt-c", score=61)
        result = review.compare([*pair, repeat], None)
        self.assertFalse(result["issues"])
        self.assertEqual(result["delta_vs_control_median"], 4.5)
        self.assertIsNone(result["potential_gain"])
        self.assertTrue(review.compare([pair[0], self.alt, repeat], None)["issues"])

    def test_sensitivity_preserves_opposite_effects(self):
        rows = []
        for scope, score in (("short", 65), ("long", 57)):
            group = [
                dict(
                    r,
                    scope=scope,
                    source=scope + r["id"],
                    hit="confirmed",
                    hit_source="trace-" + scope,
                )
                for r in (
                    self.base,
                    dict(self.alt, score=score),
                    dict(self.base, id="c", source="receipt-c", score=61),
                )
            ]
            rows.append(group)
        self.assertEqual(
            [review.compare(group, None)["delta_vs_control_median"] for group in rows],
            [4.5, -3.5],
        )
        self.assertIsNone(
            review.compare([rows[0][0], rows[1][1], rows[0][2]], None)["delta_points"]
        )
