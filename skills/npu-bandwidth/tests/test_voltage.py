"""Offline checks for mixed board identification and diagnostic boundaries."""
from pathlib import Path
from unittest.mock import patch
import unittest
import ast
import os
import re
import subprocess
import json
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"scripts"))
import report
import ub_links
from test_workflow import snapshot


class VoltageTests(unittest.TestCase):
    def candidate(self):
        d = snapshot(0)
        d.update(model=ub_links.OEM_MODEL,chip="Ascend950PR")
        for c in d["cards"]:
            c.update(boardId="0x0a" if c["id"]<4 else "0x0d")
            for link in c["links"].values():
                if link["kind"]=="UB":
                    link.update(status="UP",speed=400,width="X4",maxWidth="X4")
            if c["id"]>=4:
                c.update(health="Warning",state="other",
                         errors=[f"{v:08X}" for v in range(0x8F19A017,0x8F19A022)])
        return d

    def test_board_ids(self):
        group = ["0x0a"]*4+["0x0d"]*4
        def rows(ids):
            return [f"Chip Name : Ascend950PR\nBoard ID : {i}\nMain Board ID : 0x27\n" for i in ids]
        with patch.object(ub_links,"read",side_effect=rows(group)):
            self.assertEqual(ub_links.verified_boards(None,"Ascend950PR"),group)
        for change in ["0x31","0x0b",""]:
            with patch.object(ub_links,"read",side_effect=rows(group[:-1]+[change])):
                self.assertFalse(ub_links.verified_boards(None,"Ascend950PR"))

    def test_identity(self):
        d=self.candidate()
        for i in [0,7]:
            alt=self.candidate()
            alt["cards"][i].pop("boardId")
            self.assertNotEqual(report.fingerprint(d),report.fingerprint(alt))

    def test_explicit_only(self):
        d=self.candidate()
        for allow in [False,True]:
            with self.assertRaises(ValueError):
                report.check_idle(d,allow)
        self.assertEqual(list(report.voltage_warnings(d)),[4,5,6,7])

    def test_reject_conflicts(self):
        for update in [dict(occupied=True),dict(util=1),dict(free=89),dict(health="Critical"),
                       dict(errors=[]),dict(errors=["81B18605"]),dict(boardId="0x31")]:
            d=self.candidate()
            d["cards"][4].update(**update)
            with self.assertRaises(ValueError):
                report.check_idle(d,"voltage")
        for p in ["0/0","1/0","1/7","0/8"]:
            d=self.candidate()
            d["cards"][3]["links"][p]["width"]="X2"
            with self.assertRaises(ValueError):
                report.check_idle(d,"voltage")

    def test_locked_guard(self):
        path=Path(report.HERE)/"probe.py"
        guard=next(f for f in ast.parse(path.read_text("utf8")).body if getattr(f,"name","")=="guard")
        ns=dict(re=re,sp=subprocess,os=os,json=json)
        exec(compile(ast.Module(body=[guard],type_ignores=[]),str(path),"exec"),ns)
        expected=[c["errors"] for c in self.candidate()["cards"]]
        status="\n".join(f'| {i} | Ascend950PR | {"Warning" if codes else "OK"} | 275.2    43    0 / 0 |' for i,codes in enumerate(expected))
        def readings(temp=43,events=0):
            result=[status.replace("    43 ",f"    {temp} ")]
            for codes in expected:
                result.extend(["Error Code : "+(" ".join(codes) or "NA")+"\n"+"VOLTAGE data conversion failure\n"*len(codes),
                               f"Fault Event Count : {events}\n"])
            return result
        with patch.dict(os.environ,NPU_BW_VOLTAGE_CHECK=json.dumps(expected)):
            with patch.object(subprocess,"check_output",side_effect=readings()):
                ns["guard"](True)
            for seq in [readings(70),readings(events=1),[""],[status.replace("Warning","Critical")]]:
                with patch.object(subprocess,"check_output",side_effect=seq), self.assertRaises(RuntimeError):
                    ns["guard"](True)

    def test_keep_host_checkpoint_on_collective_failure(self):
        import tempfile
        import copy
        from types import SimpleNamespace
        d=self.candidate()
        h=d["host"]
        opts=SimpleNamespace(diagnose_voltage=True,mesh_only=False,skip_port_peaks=True,resume=False)
        after=copy.deepcopy(d)
        def failure(live,*a,**kw):
            saved=copy.deepcopy(live)
            saved["diagnostic"]="降级状态下的诊断数据"
            saved["bench"]={"D2H":{"averages":[42.5]*8}}
            live["_host_checkpoint"]=saved
            raise RuntimeError("communication init failed")
        with tempfile.TemporaryDirectory() as tmp:
            base=Path(tmp)
            with patch.object(report,"CACHE",base),patch.object(report,"scan",return_value=after),patch.object(report,"measure",side_effect=failure):
                with self.assertRaisesRegex(RuntimeError,"communication init failed"):
                    report.local_tests(d,h,None,opts,base/"report.html",base/"cache.json")
            saved=report.read(base/(report.key(h)+"-voltage-host.json"))
            self.assertIn("降级",saved["diagnostic"])
            self.assertEqual(d["bench"]["D2H"]["averages"][0],42.5)
            self.assertNotIn("all64",d["bench"])
            self.assertFalse((base/"cache.json").exists())
