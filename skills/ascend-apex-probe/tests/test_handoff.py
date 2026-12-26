import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import handoff  # noqa: E402


class Delivery(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name) / "pack"
        self.folder.mkdir()
        for path in (ROOT / "references/example").iterdir():
            if path.is_file():
                shutil.copyfile(path, self.folder / path.name)

    def test_synthetic(self):
        data = handoff.prepare(self.folder)
        self.assertTrue(data["dry_run"])
        self.assertEqual(data["tables"]["conclusions"][1]["value"], "UNTESTED")

    def test_aliases(self):
        p = self.folder / "conclusions.csv"
        for bad in [
            "c1,sample-a,rank,2,bad,s1,C,已确认,pending,other",
            "c2,sample-a,dtype,UNTESTED,,,UNKNOWN,未知,pending,dtype",
        ]:
            with self.subTest(bad=bad):
                p.write_text(
                    "conclusion_id,scope,claim,value,observation_ids,source_ids,grade,verdict,acceptance,unknown\n"
                    + bad
                    + "\n"
                    + bad
                    + "\n",
                    encoding="utf8",
                )
                with self.assertRaises(ValueError):
                    handoff.prepare(self.folder)

    def test_invalid_reference(self):
        (self.folder / "observations.csv").unlink()
        with self.assertRaises(ValueError):
            handoff.prepare(self.folder)

    def test_restricted_cost_time(self):
        path = self.folder / "summary.json"
        data = json.loads(path.read_text(encoding="utf8"))
        for change in [
            dict(attempts=1),
            dict(restricted=True),
            dict(available_at="2024-01-01T00:00:00Z"),
        ]:
            path.write_text(json.dumps(dict(data, **change)), encoding="utf8")
            with self.assertRaises(ValueError):
                handoff.prepare(self.folder)
