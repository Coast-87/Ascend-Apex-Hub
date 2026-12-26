"""Offline tests for D18, including optional read-only regression on project archives."""

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import attribute_review as review  # noqa: E402


class ReviewCLI(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)

    def file(self, obj, name="input.json"):
        path = self.folder / name
        path.write_text(
            obj if isinstance(obj, str) else json.dumps(obj), encoding="utf-8"
        )
        return path

    def call(self, command, data, *options, code=0, markdown=False):
        path = data if isinstance(data, Path) else self.file(data)
        before = path.read_bytes()
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = review.main(
                [command, str(path), *options, "--format", "md" if markdown else "json"]
            )
        self.assertEqual(rc, code, err.getvalue() + out.getvalue())
        self.assertEqual(path.read_bytes(), before)
        text = err.getvalue() if code == 2 else out.getvalue()
        return text if markdown else json.loads(text)

    def claim(self, attr="rank", **kw):
        row = dict(
            attribute=attr,
            scope="sample",
            grade="C",
            kind="local",
            source="data",
            conclusion="2",
            unknown="online",
            decision="review",
        )
        row.update(kw)
        return row

    def test_undeclared_and_missing(self):
        result = self.call("coverage", [self.claim()], code=1)
        self.assertEqual(result["coverage"][0]["grade"], "UNKNOWN")
        result = self.call(
            "coverage", [self.claim()], "--allow", "rank", "--allow", "width", code=1
        )
        self.assertEqual(result["missing"], ["width"])
        self.assertEqual(result["overall_restoration"], "UNKNOWN")

    def test_single_scope_and_unmeasured(self):
        other = self.claim("width", grade="UNKNOWN", kind="unknown", conclusion="")
        result = self.call(
            "coverage", [self.claim(), other], "--allow", "rank", "--deny", "width"
        )
        self.assertEqual(result["coverage"][0]["conclusion"], "2")
        self.assertEqual(result["coverage"][1]["authorization"], "禁止")
        self.assertEqual(result["overall_restoration"], "UNKNOWN")

    def test_marginal_authorization_is_not_joint(self):
        items = [self.claim("a"), self.claim("b"), self.claim("b×a")]
        scope = ["--allow", "a", "--allow", "b"]
        result = self.call("coverage", items, *scope, code=1)
        self.assertIsNone(result["coverage"][2]["conclusion"])
        result = self.call("coverage", items, *scope, "--allow", "a×b", code=1)
        self.assertIsNone(result["coverage"][2]["conclusion"])
        items[2].update(joint_basis="same_input", joint_source="cases.csv#case1")
        result = self.call("coverage", items, *scope, "--allow", "a×b")
        self.assertFalse(result["issues"])
        self.call("coverage", items, "--deny", "a", "--allow", "a×b", code=2)
        self.call("coverage", items, "--allow", "a×b", "--deny", "b×a", code=2)

    def test_grade_mismatch_and_unbound(self):
        for kind, binding in (
            ("derived", "matched"),
            ("local", "matched"),
            ("direct", "unbound"),
        ):
            record = self.claim(grade="A", kind=kind, binding=binding)
            res = self.call("coverage", [record], "--allow", "rank", code=1)
            self.assertEqual(res["coverage"][0]["grade"], "UNKNOWN")
            self.assertIsNone(res["coverage"][0]["conclusion"])
        good = self.claim(grade="A", kind="direct", binding="matched")
        self.call("coverage", [good], "--allow", "rank")
        assumed = self.claim(grade="D", kind="hypothesis")
        record = self.call("coverage", [assumed], "--allow", "rank")["coverage"][0]
        self.assertIsNone(record["conclusion"])
        self.assertEqual(record["hypothesis"], "2")

    def test_deny_relation_includes_supersets_and_review_blocks_conclusion(self):
        self.call("coverage", [self.claim("a")], "--allow", "a", "--deny", "a×b")
        triple = [self.claim("b×a×c")]
        self.call("coverage", triple, "--allow", "a×b×c", "--deny", "a×b", code=2)
        r = self.call("coverage", triple, "--allow", "a", "--deny", "a×b", code=1)
        self.assertEqual(r["coverage"][0]["authorization"], "禁止")
        bad = self.call(
            "coverage", [self.claim(binding="review")], "--allow", "rank", code=1
        )
        self.assertIsNone(bad["coverage"][0]["conclusion"])

    def test_derived_needs_assumptions_and_error(self):
        row = self.claim(grade="B", kind="derived")
        self.call("coverage", [row], "--allow", "rank", code=2)
        row.update(assumptions="equal scope", error="unknown")
        self.call("coverage", [row], "--allow", "rank")
        self.call("coverage", [row, row], "--allow", "rank", code=2)

    def test_same_margins_different_joint(self):
        def tab(ns):
            rows = [
                {"case": str((i, j)), "a": i // 2, "b": i % 2}
                for i, n in enumerate(ns)
                for j in range(n)
            ]
            return self.call("cross-tab", rows, "--by", "a", "b")

        a, b = tab([7, 11, 4, 9]), tab([8, 10, 3, 10])
        self.assertEqual(a["marginals"], b["marginals"])
        self.assertNotEqual(a["cells"], b["cells"])
        self.assertAlmostEqual(a["entropy_bits"], 1.9143719, places=6)
        self.assertEqual(a["max_bits_observed_domains"], 2)

    def test_csv_filters_ids_and_markdown(self):
        f = self.file("\ufeffname,batch,label\nc,f,x|y\nc,r,a\n", "x.csv")
        self.call("cross-tab", f, "--by", "label", "--id", "name", code=2)
        text = self.call(
            "cross-tab",
            f,
            "--id",
            "name",
            "--where",
            "batch=f",
            "--by",
            "label",
            markdown=True,
        )
        self.assertIn(r"x\|y", text)
        self.call("cross-tab", f, "--where", "batch=z", "--by", "label", code=2)
        rows = [{"case": "a", "keep": True, "flag": False}]
        res = self.call("cross-tab", rows, "--where", "keep=true", "--by", "flag")
        self.assertEqual(res["marginals"]["flag"], {"false": 1})

    def test_invalid_records(self):
        for data in (
            '{"case":"x","case":"y"}',
            '[{"case":"x","q":NaN}]',
            [],
            [{"case": "a", "q": ""}],
            [{"case": "a"}],
        ):
            self.call("cross-tab", data, "--by", "q", code=2)
        for text in ("case,a,a\n1,2,3\n", "case,a\n1,2,3\n", "case,a\n1\n"):
            self.call("cross-tab", self.file(text, "bad.csv"), "--by", "a", code=2)
        for path in ("https://example.invalid/a", r"\\host\file"):
            with self.assertRaises(ValueError):
                review.local_path(path)

    def test_skip_axis_masks(self):
        data = [{"case": "x", "step": "-2,1,-1,2", "masks": "0/0/1/4/8"}]
        res = self.call(
            "cross-tab", data, "--by", "negative_step", "nonunit_step", "--slice-steps"
        )
        self.assertEqual(res["cells"][0]["negative_step"], "0")
        self.assertEqual(res["cells"][0]["nonunit_step"], "0")
        data[0]["step"] = "1,0,1,1"
        self.call("cross-tab", data, "--by", "negative_step", "--slice-steps", code=2)

    def test_marginal_consistency(self):
        result = self.call("constraints", {"rows": [6, 4], "columns": [1, 2, 3, 4]})
        self.assertEqual((result["rank"], result["dof"]), (5, 3))
        result = self.call("constraints", {"rows": [0.1, 0.2], "columns": [0.3]})
        self.assertEqual(result["difference"], 0)
        self.call(
            "constraints", '{"rows":[0.3],"columns":[0.30000000000000001]}', code=1
        )
        csv_text = "axis,name,total,unit\nrow,x,2,net\ncolumn,y,2,delta\n"
        self.call("constraints", self.file(csv_text, "x.csv"), code=2)
        self.call("constraints", self.file(csv_text.replace("delta", "net"), "x.csv"))

    def test_dependent_rows_and_contradictions(self):
        system = {"matrix": [[1, 1], [2, 2], ["1/2", "1/2"]], "rhs": [2, 4, 1]}
        result = self.call("constraints", system)
        self.assertEqual((result["rank"], result["dof"]), (1, 1))
        system["rhs"][2] = 3
        result = self.call("constraints", system, code=1)
        self.assertEqual(result["augmented_rank"], 2)
        self.assertIsNone(result["dof"])
        self.call("constraints", {"matrix": [[1], [1, 2]], "rhs": [2, 4]}, code=2)

    def test_cost_scenario_and_actual(self):
        sample = dict(
            unit="batch",
            baseline=2,
            initial=1,
            fixed=0,
            basis="assumed",
            scenarios=[{"p": 0.2, "extra": 2}],
            actual=3,
            correct=8,
            ambiguous=1,
            wrong=1,
            entropy=2,
            conditional_entropy=0.5,
        )
        r = self.call("cost", sample)
        self.assertEqual((r["saving_upper"], r["worst"], r["expected"]), (0.5, 3, 1.4))
        self.assertAlmostEqual(r["expected_saving"], 0.3)
        self.assertEqual((r["actual_saving"], r["deviation"]), (-0.5, 1.6))
        self.assertEqual(r["bits_per_cost"], 0.5)
        self.assertEqual(r["rates"], {"correct": 0.8, "ambiguous": 0.1, "wrong": 0.1})

    def test_cost_missing_evidence(self):
        sample = dict(unit="s", baseline=6, initial=2, fixed=1)
        r = self.call("cost", sample)
        for k in ("expected_saving", "worst", "actual_saving"):
            self.assertIsNone(r[k])
        sample.update(scenarios=[{"p": 0.8, "extra": 1}], basis="historical")
        self.call("cost", sample, code=2)
        sample.update(source="known history")
        self.assertEqual(self.call("cost", sample)["expected"], 3.8)
        sample["scenarios"] *= 2
        self.call("cost", sample, code=2)

    def test_audit_normalized(self):
        entry = dict(
            key="item", submission_id=1, object_id="v1", score=15, sha256="a" * 64
        )
        ref = self.file([dict(entry, ranking_object_id="v1")], "ref.json")
        self.call("audit", [entry], "--reference", str(ref))
        self.call("audit", ref, "--reference", str(ref), code=2)
        for key, value in (
            ("submission_id", 2),
            ("object_id", "v2"),
            ("sha256", "b" * 64),
            ("score", 14),
        ):
            res = self.call(
                "audit", [{**entry, key: value}], "--reference", str(ref), code=1
            )
            self.assertIn(key, res["audit"][0]["problems"])
        self.call("audit", [entry, entry], "--reference", str(ref), code=2)
        self.call("audit", [dict(entry, key="other")], "--reference", str(ref), code=1)

    def test_conflicting_polls_and_tampered_source(self):
        raw = self.folder / "demo-submit" / "raw"
        raw.mkdir(parents=True)
        files = [{"path": "entry", "sha256": hashlib.sha256(b"old").hexdigest()}]
        self.file({"files": files}, raw / "l1.json")
        self.file(
            dict(
                files=files,
                submission_id=1,
                object_id="o",
                all_matched=True,
                user_id=2,
                problem_id=3,
                status="Pass",
            ),
            raw / "l4.json",
        )
        row = dict(submission_id="o", submission={"ID": 1, "_id": "o"}, score=9)
        for i in (1, 2):
            sub = dict(
                ID=1,
                _id="o",
                user_id=2,
                problem_id=3,
                status="Pass",
                result=[{"testcase_id": "c", "time": i}],
                files=[{"path": "entry", "editable": True, "content": "changed"}],
            )
            self.file(dict(sub=sub, rankingRows=[row]), raw / f"poll-{i}.json")
        summary = {"demo": {"sub": 1, "obj": "o", "score": 9, "times": [2]}}
        result = self.call("audit", summary, "--archive", str(self.folder), code=1)
        self.assertEqual(
            result["audit"][0]["problems"], ["conflicting_times", "files_sha256"]
        )


if __name__ == "__main__":
    unittest.main()
