"""Agent-run D2H controls. Local, single server, no network collective."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import shlex
import sys
import time

import report
import targets

HERE = Path(__file__).resolve().parent


def validate(data, degraded):
    if data["chip"] != "Ascend950PR" or len(report.endpoints(data)) != 28:
        raise ValueError("需要八卡 950PR 与可核实的 28 对 Mesh。")
    report.check_idle(data, "voltage" if degraded else False)
    if [(r["id"],r["cpus"],r["sockets"]) for r in data["numa"]["nodes"]] != [
        (i,f"{96*i}-{96*i+95}",[i//2]) for i in range(4)]:
        raise ValueError("NUMA 布局不适用。")
    if [c.get("numaNodes") for c in data["cards"]] != [[3]]*4+[[1]]*4:
        raise ValueError("仅支持已验证的 NUMA 3 / 1 亲和布局。")
    return [sorted(c.get("errors",[])) for c in data["cards"]]


def execute(client, spec, suite, log):
    script=(HERE/"numa_work.py").read_bytes()+b"\n"+(HERE/"probe.py").read_bytes()
    if suite in ("path","ring","fail","request"):
        script=(HERE/"path_pmu.py").read_bytes()+b"\n"+script
    if b"numa_work(sys.argv[2])" not in (HERE/"probe.py").read_bytes():
        raise ValueError("探针版本不匹配。")
    body = r"""set -eo pipefail
source /usr/local/Ascend/cann/set_env.sh >/dev/null
export ASCEND_SLOG_PRINT_TO_STDOUT=1 ASCEND_GLOBAL_LOG_LEVEL=3
ulimit -c 0
for i in {0..7}; do
    lock="/tmp/ascend-npu-$i.lock"
    [[ ! -L "$lock" && ( ! -e "$lock" || -f "$lock" ) ]] || exit 44
    exec {fd}<>"$lock"
    flock -n "$fd" || exit 44
done
[ "$(npu-smi info | grep -c 'No running processes found in NPU')" = 8 ] || exit 42
export NPU_BW_VOLTAGE_CHECK="""+shlex.quote(json.dumps(spec))+"""
timeout -k 6s 600s python3 -B -u - numa """+shlex.quote(suite)+""" 2>&1 |
 grep --line-buffered -E '^(LAB |RuntimeError:|AssertionError:|OSError:|ValueError:|AttributeError:|TypeError:|NameError:|KeyError:|Traceback)'
"""
    stdin,out,_=client.exec_command("bash -c "+shlex.quote(body)+" 2>&1",timeout=640)
    stdin.write(script)
    stdin.flush()
    stdin.channel.shutdown_write()
    items=[]
    with log.open("x",encoding="utf8") as f:
        for raw in out:
            row=raw.strip()
            if row.startswith("LAB "):
                rec=json.loads(row[4:])
                items.append(rec)
                f.write(row[4:]+"\n")
                f.flush()
                print(rec.get("case",rec.get("type")),rec.get("mean",""),flush=True)
            else:
                print(row[:180],flush=True)
    rc=out.channel.recv_exit_status()
    if rc or not items or items[-1].get("type")!="done":
        raise RuntimeError(f"探针停止，退出码 {rc}。仅保留已落盘的阶段。")
    return items


def summarize(records,suite):
    """Validate all trials before publishing an incomplete or mislabelled comparison."""
    import math
    from numa_work import plans, cpu_mask, limits_for
    results=[r for r in records if r.get("type")=="result"]
    setup,=[r for r in records if r.get("type")=="setup"]
    expected=list(plans(suite))
    if len(results)!=len(expected) or records[-1].get("type")!="done":
        raise ValueError("实验对照组缺失或未结束。")
    if setup["size"]!=256*1024**2 or setup["size"]%setup["page"]:
        raise ValueError("缓冲区大小异常。")
    page_count=setup["size"]//setup["page"]
    out=[]
    for row,(name,group,cpu,layout) in zip(results,expected):
        ids=list(map(int,group))
        if (row["case"],row["group"],row["cpu"],row["layout"])!=(name,ids,cpu,layout):
            raise ValueError("实验顺序或绑核设置不符。")
        if row.get("limits",{})!={str(k):v for k,v in limits_for(name).items()}:
            raise ValueError("软件限速记录不符。")
        if cpu!="auto" and row["masks"]!=[sorted(cpu_mask(i,cpu)) for i in ids]:
            raise ValueError("绑核不符。")
        if layout!="acl":
            wanted=[{layout[i]:page_count} for i in ids]
            if row["before"]!=wanted or row["after"]!=wanted:
                raise ValueError("内存实际落页不符。")
        if len(row["trials"])!=3:
            raise ValueError("需要三轮实测。")
        trials=[]
        for t in row["trials"]:
            tr=t["transfers"]
            if (sorted(ids)!=[a[0] for a in tr] or max(a[3] for a in tr)!=t["duration"]
                    or any(a[1]<=0 or a[1]%(1024**3) or not 0<=a[2]<=50
                           or not math.isfinite(a[3]) or a[3]<=0 for a in tr)):
                raise ValueError("字节数、起跑偏差或窗口异常。")
            trials.append({i:b/t["duration"]/1e9 for i,b,_,_ in tr})
        means=[sum(t[i] for t in trials)/3 if i in ids else None for i in range(8)]
        if any(not math.isfinite(row["mean"][str(i)]) or abs(means[i]-row["mean"][str(i)])>0.00051 for i in ids):
            raise ValueError("逐卡均值复算失败。")
        pmu=None
        if all(t["pmu"] and len(t["pmu"])==6 for t in row["trials"]):
            pmu=[sum(t["pmu"][k]/t["duration"] for t in row["trials"])/3 for k in range(6)]
        out.append(dict(case=name,group=group,cpu=cpu,layout=layout,mean=means,
                        total=sum(v for v in means if v is not None),pmu=pmu))
    return out


def export_csv(path,records,degraded):
    import csv
    with path.open("x",encoding="utf-8-sig",newline="") as f:
        w=csv.writer(f)
        w.writerow(["状态","对照组","CPU","内存","轮次","共同窗口秒","Rank","字节","起跑毫秒","结束秒","GB/s","组结束时间 UTC"])
        for r in records:
            if r["type"]!="result":continue
            for k,t in enumerate(r["trials"],1):
                for i,count,skew,stop in t["transfers"]:
                    w.writerow(["降级诊断" if degraded else "普通",r["case"],r["cpu"],r["layout"],k,
                                t["duration"],i,count,skew,stop,count/t["duration"]/1e9,
                                datetime.fromtimestamp(r["at"],timezone.utc).isoformat()])


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--target",required=True)
    p.add_argument("--out",type=Path,required=True)
    p.add_argument("--project",type=Path,default=Path(r"D:\workspace\NPUDetect"))
    p.add_argument("--diagnose-voltage",action="store_true")
    p.add_argument("--suite",choices=["full","groups","placement","intervention","path","ring","fail","request"],default="full")
    p.add_argument("--execute",action="store_true",required=True)
    args=p.parse_args()
    sys.path.insert(0,str(args.project.resolve()))
    import npu_card_monitor as monitor
    h=report.select(targets.configured_hosts(monitor),args.target)
    h["verify_oem"]=True
    dest=args.out.resolve()
    dest.mkdir(exist_ok=False,parents=True)
    data=report.scan(h,monitor)
    spec=validate(data,args.diagnose_voltage)
    report.atomic_json(dest/"before.json",data)
    print("Preflight OK",flush=True)
    try:
        with targets.connection(monitor,h) as client:
            rows=execute(client,spec,args.suite,dest/"windows.jsonl")
    finally:
        time.sleep(4)
        after=report.scan(h,monitor)
        report.atomic_json(dest/"after.json",after)
        if validate(after,args.diagnose_voltage)!=spec or report.fingerprint(data)!=report.fingerprint(after):
            raise RuntimeError("测后设备、告警、板号或链路已变化。")
        print("Released and verified",flush=True)
    summary=summarize(rows,args.suite)
    export_csv(dest/"windows.csv",rows,args.diagnose_voltage)
    report.atomic_json(dest/"result.json",dict(summary=summary,suite=args.suite,degraded=args.diagnose_voltage,
            at=datetime.now(timezone.utc).isoformat(),records=rows))


if __name__=="__main__":
    main()
