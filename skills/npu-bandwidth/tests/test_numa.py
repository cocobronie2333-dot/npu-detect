"""Offline verification of the 950PR D2H controls. No accelerator access."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"scripts"))
import numa_work as work
import numa_d2h as job


def make_records(suite="full"):
    items=[dict(type="setup",page=4096,size=256*1024**2)]
    for case,ranks,cpu,layout in work.plans(suite):
        ids=list(map(int,ranks))
        trials=[dict(duration=1,transfers=[[i,44*1024**3,0,1] for i in sorted(ids)],pmu=None)
                for k in range(3)]
        items.append(dict(type="result",case=case,group=ids,cpu=cpu,layout=layout,
            limits={str(i):v for i,v in work.limits_for(case).items()},
            mean={str(i):round(44*1024**3/1e9,3) for i in ids},trials=trials,
            masks=[sorted(work.cpu_mask(i,cpu)) for i in ids] if cpu!="auto" else None,
            before=None if layout=="acl" else [{layout[i]:65536} for i in ids],
            after=None if layout=="acl" else [{layout[i]:65536} for i in ids]))
    return items+[dict(type="done")]


class NumaTests(unittest.TestCase):
    def test_plan(self):
        records=job.summarize(make_records(),"full")
        cases={r["case"]:r for r in records}
        self.assertEqual(len(records), len(cases))
        self.assertEqual(cases["cards04"]["mean"][1],None)
        self.assertEqual(cases["near"]["cpu"],cases["split"]["cpu"])
        self.assertEqual(cases["split"]["layout"],cases["split_cpu"]["layout"])
        self.assertEqual(cases["baseline"]["mean"],cases["reverse"]["mean"])
        self.assertAlmostEqual(cases["baseline"]["total"],8*44*1024**3/1e9)
    def test_pages(self):
        for phase in ["before","after"]:
            rows=make_records()
            next(x for x in rows if x.get("case")=="near")[phase][0]={"2":1,"3":65535}
            with self.assertRaises(ValueError):
                job.summarize(rows,"full")
    def test_missing(self):
        rows=make_records()
        for variant in [rows[:-1],rows[:2]+rows[3:]]:
            with self.assertRaises(ValueError):
                job.summarize(variant,"full")
        rows[1]["trials"][0]["transfers"][1][0]=0
        with self.assertRaises(ValueError):
            job.summarize(rows,"full")
    def test_wrong_values(self):
        for k in ["mean","masks","trials"]:
            rows=make_records()
            row=next(x for x in rows if x.get("case")=="split")
            if k=="mean":row[k]["0"]=1.0
            else:row[k].pop()
            with self.assertRaises(ValueError):
                job.summarize(rows,"full")

    def test_intervention(self):
        rows=make_records("intervention")
        self.assertEqual(len(job.summarize(rows,"intervention")),14)
        controls={r["case"]:r for r in rows if r["type"]=="result"}
        self.assertEqual(controls["cap37"]["limits"],{"3":16,"7":16})
        self.assertEqual(controls["pace"]["limits"],{str(k):40 for k in range(8)})
        self.assertEqual(controls["ctrl_post"]["limits"],{})
        for n in "13":
            self.assertEqual(controls["local"+n]["layout"],controls["other"+n]["layout"])
        controls["cap7"]["limits"]={}
        with self.assertRaises(ValueError):
            job.summarize(rows,"intervention")
