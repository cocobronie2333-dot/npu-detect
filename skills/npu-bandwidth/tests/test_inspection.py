"""No hardware or network operations."""
import argparse
import csv
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import hccs
import inspection as ins
from test_workflow import snapshot,host


def sample(level=24, pa=True):
    lines=["PAGES BEFORE"]
    for trial in range(3):
        for mode in hccs.MODES:
            l=int(mode in ("1to0","duplex","local","N3to1","N13both"))
            r=int(mode in ("0to1","duplex","local","N1to3","N13both"))
            counts=([r*200]+[0]*7+[l*200]+[0]*7) if pa else []
            lines.append(" ".join(map(str,["S",trial,mode,.42,.421,l*2**33,r*2**34,*counts])))
    lines.append("PAGES AFTER")
    ports=[dict(chip=str(i),die="2",port=str(p),enabled="1",link_fsm="link-up",
                lane_mode="x8",cur_lane_num="8",crc_err_cnt="0",retry_cnt="0",phy_reinit_cnt="0")
           for i in (0,1) for p in (0,1)]
    return dict(at="2026-01-01T00:00:00+00:00",raw="\n".join(lines),level=level,before=ports,after=ports)


class TestInspection(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.out=Path(tmp.name)
        self.args=["inspect","--target","1","--target","2","--out",str(self.out)]

    def cli(self,*args):
        with patch.object(sys,"argv",self.args+list(args)):
            return ins.main()

    def test_counter_and_bytes(self):
        r=hccs.parse(sample())
        self.assertTrue(r["confirmed"])
        self.assertAlmostEqual(r["duplex"],3*2**33/.42/1e9)
        self.assertAlmostEqual(r["forward"],2**34/.42/1e9)
        self.assertFalse(hccs.parse(sample(pa=False))["confirmed"])
        self.assertFalse(hccs.status_ok(dict(before=[],after=[])))
        self.assertTrue(hccs.status_ok(sample()))

    def test_bad_evidence(self):
        s=sample()
        for raw in (s["raw"].replace("PAGES AFTER",""),s["raw"].replace("1 0to1","0 0to1"),
                    s["raw"].replace("0.42 ","nan "),s["raw"].replace(" 17179869184 "," 0 ")):
            with self.assertRaises(ValueError):
                hccs.parse(dict(s,raw=raw))

    def test_four_host_plan_offline(self):
        self.args+=["--target","3","--target","4"]
        with patch.object(ins.targets,"connection",side_effect=AssertionError("SSH")):
            self.assertEqual(self.cli(),0)
            self.assertEqual(self.cli("--check"),2)
        tasks=json.loads((self.out/"todo.json").read_bytes())
        self.assertEqual(len(tasks),206)
        self.assertEqual(sum("parallel8" in i["task"] for i in tasks),12)
        self.assertTrue(all(i["status"]=="pending" for i in tasks))
        with self.assertRaises(SystemExit):
            self.cli("--scope","hccs","--resume")

    def test_one_failed_host_and_resume(self):
        self.cli("--scope","hccs")
        args=argparse.Namespace(scope="hccs",repeat_hccs=False)
        state=ins.report.read(self.out/"state.json")
        def run(monitor,h,levels,save):
            save(sample(levels[0]))
            if h==host(0):
                raise RuntimeError("host busy")
            save(sample(levels[1]))
        hosts={"A":host(0),"B":host(1)}
        with patch.object(hccs,"measure",side_effect=run):
            ins.execute(args,state,self.out,None,hosts)
        self.assertEqual(self.cli("--scope","hccs","--check"),2)
        self.assertIn("host busy",(self.out/"hccs.html").read_text(encoding="utf8"))
        with patch.object(hccs,"measure",side_effect=lambda m,h,l,s:s(sample(12))) as probe:
            ins.execute(args,state,self.out,None,hosts)
            self.assertEqual(probe.call_count,1)
            self.assertEqual(probe.call_args.args[2],[12])
        self.assertEqual(self.cli("--scope","hccs","--check"),0)

    def test_missing_peer_rx(self):
        d=snapshot(0,True)
        self.assertFalse(ins.missing_mesh(d))
        del d["cards"][1]["links"]["1/1"]["peakRX"]
        self.assertEqual(ins.missing_mesh(d),[(0,1)])
        self.assertEqual(ins.rows_ok(d),[True]*6)
        d["bench"]["D2H"]["totals"].pop()
        self.assertEqual(ins.rows_ok(d),[True,True,True,False,False,True])

    def test_no_inferred_fabric(self):
        self.cli()
        f=self.out/"fabric.csv"
        with f.open(encoding="utf-8-sig") as stream:
            rows=list(csv.reader(stream))
        rows[9][6:10]=["10","10","19","0 1 2 3 4 5 6"]
        rows[1][4:9]=["pass","pass","1","2","nan"]
        with f.open("w",encoding="utf8",newline="") as stream:
            csv.writer(stream).writerows(rows)
        issues=ins.matrix_issues(f,["A","B"])
        self.assertEqual(issues["A","B","UB","parallel8"][0],["participants"])
        self.assertEqual(issues["A","B","UB","0"][0],["duplex_GBs"])
