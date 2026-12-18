import sys
import unittest
from pathlib import Path

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import check_qa_reports as qa


class QAReports(unittest.TestCase):
    def setUp(self):
        self.archives={"old.zip":"1"*64,"candidate.zip":"2"*64}
        self.rows=[dict(mode=m,utc=f"2026-01-01T00:00:0{i}+00:00",stage="finished",
                        archives=self.archives,case_hash="a"*64,status="passed",windows_build=19045,
                        passed=["integrity",*qa.STEPS[m]],private="SECRET")
                   for i,m in enumerate(("base",*qa.PHASES))]

    def test_summary(self):
        result=qa.summarize(self.archives,self.rows)
        self.assertEqual(result["missing_reports"],["browser"])
        self.assertNotIn("SECRET",str(result))

    def test_reject_unrelated(self):
        for patch in (dict(case_hash="b"*64),dict(archives={}),dict(status="failed"),
                      dict(utc=self.rows[1]["utc"]),dict(windows_build=1),dict(passed=[])):
            with self.subTest(patch=patch),self.assertRaises(ValueError):
                qa.summarize(self.archives,self.rows[:2]+[dict(self.rows[2],**patch),self.rows[3]])

    def test_reject_missing_or_duplicate(self):
        for rows in (self.rows[:-1],self.rows[1:],self.rows*2):
            with self.assertRaises(ValueError):
                qa.summarize(self.archives,rows)
        with self.assertRaises(ValueError):
            qa.unique([("mode","base"),("mode","owner")])
