import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
import check_score  # noqa: E402
import probe_math as pm  # noqa: E402


class SyntheticModels(unittest.TestCase):
    def test_partial(self):
        result = pm.joint_decode(20, {"a": 20, "b": 20, "c": 60}, 0, 0)
        self.assertEqual(result["decided"], {"c": False})
        self.assertEqual(result["undecided"], ["a", "b"])

    def test_inconsistent(self):
        result = pm.joint_decode(7, {"a": 10}, 0, 0)
        self.assertEqual(result["verdict"], "none")
        self.assertEqual(result["decided"], {})

    def test_wider_error(self):
        self.assertEqual(
            pm.joint_decode(10, {"a": 10, "b": 11}, 0, 0)["verdict"], "unique"
        )
        self.assertEqual(pm.joint_decode(10, {"a": 10, "b": 11}, 0, 1)["decided"], {})

    def test_joint_cost(self):
        r = pm.joint_plan([2, 2], [10, 30], 0, 0)
        self.assertEqual((r["separate"], r["joint_worst"]), (4, 2))

    def test_reference_mismatch(self):
        one = dict(delay_us=10, best=[1], time=[10], score=10, total_cases=3)
        self.assertIsNone(pm.verify_scoring([one, one])["chosen"])
        self.assertIsNone(
            pm.verify_scoring([one, dict(one, delay_us=11, best=[2])])["chosen"]
        )

    def test_assumptions(self):
        row = {"score": 60, "result": [{"time": 4}]}
        metrics = check_score._compute_row_metrics
        self.assertIsNone(metrics(row, [2], 2)["est_hid"])
        self.assertEqual(metrics(row, [2], 2, "inverse")["est_hid"], 70)
        for change in [
            {"score": False},
            {"status": "fail"},
            {"result": []},
            {"score": float("nan")},
        ]:
            self.assertIsNone(metrics(dict(row, **change), [2], 2, "log")["est_hid"])
        self.assertAlmostEqual(pm.point_score("log", 2, 3), 50)
        self.assertEqual(pm.point_score("log", 2, 1), 100)
