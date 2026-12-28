"""Offline checks for the D2H hardware counter evidence."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import path_pmu as path
import path_review as audit
from test_numa import make_records
from numa_d2h import summarize


class PathTests(unittest.TestCase):
    def test_plan(self):
        records=make_records("path")
        rows=summarize(records,"path")
        self.assertEqual(len(rows),32)
        cases={r["case"]:r for r in rows}
        self.assertEqual(cases["quiet"]["layout"],cases["src01234567"]["layout"])
        for k in ("path","ring","fail","request"):
            suffix="src" if k=="path" else k+"_"
            self.assertIn(suffix+"01234567",cases)
        compile(path.BA_HELPER,"ba-reader","exec")

    def test_events(self):
        s=dict(bank="path",channel=7,keys=path.BA_KEYS,ba=[],labels=["a_noc/ingress_flow_sum"])
        audit.check_setup(s)
        with self.assertRaises(ValueError):
            audit.check_setup(dict(s,channel=2))
        with self.assertRaises(ValueError):
            audit.check_setup(dict(s,labels=s["labels"]*2))
        with self.assertRaises(ValueError):
            audit.decode(s,dict(path=dict(bank="path",events=[])))

    def test_wrap_and_flags(self):
        def row(x):
            return [[x,0,0,120,0,1,0,180,0,0,0]]
        points=[(0.1,row(2**32-500)),(0.2,row(0)),(0.3,row(500))]
        m=audit.ba_metrics(points,0)
        self.assertAlmostEqual(m["rx"],0.005)
        self.assertEqual(m["lat"],150)
        self.assertEqual(m["bp"],50)
        self.assertIsNone(audit.ba_metrics([],0))
        with self.assertRaises(ValueError):
            audit.ba_metrics(points[::-1],0)
        points[-1][1][0][5]=2
        with self.assertRaises(ValueError):
            audit.ba_metrics(points,0)

    def test_mapping(self):
        def make(j):
            return {"ba":{str(i):{"rx":100 if i==j else 0.01} for i in range(8)}}
        runs={"one"+str(i):[make(7-i) for _ in range(3)] for i in range(8)}
        self.assertEqual(audit.identify(runs)["0"],"7")
        runs["one0"][1]=make(6)
        with self.assertRaises(ValueError):
            audit.identify(runs)
        runs["one0"]=[make(6) for _ in range(3)]
        with self.assertRaises(ValueError):
            audit.identify(runs)
