"""Offline evidence for D2H path runs. Do not publish raw host snapshots."""
import argparse
import csv
import json
from pathlib import Path
from statistics import mean

from numa_d2h import summarize
from path_pmu import BA_KEYS, FLOW, FAIL, RING


def check_setup(s):
    bank=s["bank"]
    events={"path":FLOW,"request":FLOW,"fail":FAIL,"ring":RING}[bank]
    labels=s["labels"]
    if len(set(labels))!=len(labels) or s["channel"]!=(2 if bank=="request" else 7):
        raise ValueError("duplicate PMU or incorrect channel")
    if s["keys"]!=BA_KEYS or len(set(map(tuple,s["ba"])))!=len(s["ba"]):
        raise ValueError("BA layout")
    if any(k.split("/")[1] not in events for k in labels if "_noc" in k):
        raise ValueError("event bank")


def ba_metrics(samples,j):
    if len(samples)<3:
        return None
    t0,t1=samples[0][0],samples[-1][0]
    rows=[ports[j] for _,ports in samples]
    if any(len(r)!=len(BA_KEYS) or any(type(x)!=int or x<0 for x in r) for r in rows):
        raise ValueError("invalid BA readings")
    if any(b[0]<=a[0] for a,b in zip(samples,samples[1:])):
        raise ValueError("BA clock")
    # One counter wraps in a short window. Reject reset-like jumps.
    delta=sum((b[0]-a[0])%2**32 for a,b in zip(rows,rows[1:]))
    if delta/(t1-t0)>1e9:
        raise ValueError("ambiguous BA wrap")
    if any(r[i]>1 for i in (5,9) for r in rows):
        raise ValueError("unexpected wdata_bkpr encoding")
    return dict(rx=delta/(t1-t0)/1e6,lat=mean((r[3]+r[7])/2 for r in rows),
                bp=100*mean((r[5]+r[9])/2 for r in rows),n=len(rows))


def decode(s,t):
    x=t["path"]
    if x["bank"]!=s["bank"] or len(x["events"])!=len(s["labels"]):
        raise ValueError("PMU length or bank mismatch")
    if any(v is not None and (type(v)!=int or v<0) for v in x["events"]):
        raise ValueError("invalid event delta")
    if any(not 0<off<=t["duration"] or len(rows)!=len(s["ba"]) for off,rows in x["ba"]):
        raise ValueError("BA interval")
    duration=t["duration"]
    return dict(sec=duration, rates={str(i):n/duration/1e9 for i,n,_,_ in t["transfers"]},
        counts=dict(zip(s["labels"],x["events"])),
        ba={f"C{c}P{p}":ba_metrics(x["ba"],j) if not x["issue"] else None
            for j,(c,p) in enumerate(s["ba"])},issue=x["issue"])


def identify(trials):
    """Require the same dominant BA in every single-card trial."""
    result={}
    for i in range(8):
        ids=set()
        for r in trials["one"+str(i)]:
            rates=sorted(((m["rx"],key) for key,m in r["ba"].items() if m),reverse=True)
            if len(rates)!=8 or rates[0][0]<10 or rates[1][0]>rates[0][0]*0.10:
                raise ValueError("uncertain single-card BA mapping")
            ids.add(rates[0][1])
        if len(ids)!=1:
            raise ValueError("inconsistent BA mapping")
        result[str(i)]=ids.pop()
    if len(set(result.values()))!=8:
        raise ValueError("non-unique BA mapping")
    return result


def review(raw):
    if raw["suite"]!="path":
        raise ValueError("need a complete path run including single-card calibration")
    records=raw["records"]
    summarize(records,"path")
    trials={}
    setup={}
    idle={}
    for r in records:
        if r["type"]=="path_setup":
            check_setup(r)
            setup[r["bank"]]=r
        elif r["type"]=="path_idle":
            idle[r["bank"]]=r["events"]
        elif r["type"]=="result":
            k=r["case"]
            bank=k.split("_")[0] if "_" in k else "path"
            trials[k]=[decode(setup[bank],t) for t in r["trials"]]
    for bank,s in setup.items():
        if len(idle[bank])!=len(s["labels"]):
            raise ValueError("no idle baseline")
    def rates(k):
        ts=trials[k]
        return {i:mean(t["rates"][i] for t in ts) for i in ts[0]["rates"]}
    warnings=[]
    for base,polled in [("quiet0","one0"),("quiet","src01234567")]:
        ratio=sum(rates(polled).values())/sum(rates(base).values())
        if not 0.95<=ratio<=1.05:
            warnings.append(f"polling control {base}: {ratio:.3f}")
    if any(s["issues"] for s in setup.values()) or any(
            t["issue"] or None in t["counts"].values() for ts in trials.values() for t in ts):
        warnings.append("incomplete counters")
    return dict(mapping=identify(trials),warnings=warnings,trials=trials,
                degraded=raw["degraded"],idle=idle)


def export(data,out):
    with out.open("x",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(["mode","case","trial","rank","GB/s","% of 56","BA","RXDMA M/s",
                    "AMB latency raw","WData backpressure sample %","samples"])
        for name,ts in data["trials"].items():
            for j,t in enumerate(ts,1):
                for i,v in t["rates"].items():
                    key=data["mapping"][i]
                    m=t["ba"][key] or {}
                    w.writerow(["degraded" if data["degraded"] else "normal",name,j,i,v,
                                v*100/56,key,*[m.get(k) for k in ("rx","lat","bp","n")]])


def export_events(data,out):
    with out.open("x",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(["mode","case","trial","seconds","PMU/event","delta","events/s"])
        for name,ts in data["trials"].items():
            for j,t in enumerate(ts,1):
                for k,v in t["counts"].items():
                    w.writerow(["degraded" if data["degraded"] else "normal",name,j,t["sec"],
                                k,v,None if v is None else v/t["sec"]])


if __name__=="__main__":
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("run",type=Path)
    args=p.parse_args()
    data=review(json.loads((args.run/"result.json").read_text(encoding="utf-8")))
    export(data,args.run/"path.csv")
    export_events(data,args.run/"path-events.csv")
    print(data["mapping"],data["warnings"])
