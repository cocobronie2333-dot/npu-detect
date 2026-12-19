"""Agent checklist. Planning and checking existing evidence never open SSH."""
import argparse
import csv
import itertools
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import fabric_matrix as fabric
import hccs
import pair
import report
import targets

SCRIPTS = Path(__file__).resolve().parent
LEVELS = hccs.LEVELS


def rows_ok(data):
    """Keep the six outcomes separate even when a later stage fails."""
    if not data:
        return [False]*6
    per = report.report_rows(data)
    single = [bool(r.get("at")) and len(r["per"])==8 and all(map(report.positive,r["per"]))
              for r in per[:2]]
    def good(mode):
        v=data.get("bench",{}).get(mode,{})
        a,t=v.get("averages",[]),v.get("totals",[])
        return bool(v.get("at")) and len(a)==8 and len(t)==3 and all(map(report.positive,a+t))
    return single+[good("H2D"),good("D2H"),good("D2H"),good("all64")]


def missing_mesh(data):
    missing = set(itertools.permutations(range(8),2))
    if data and report.peak_times(data).get("meshPeakTime"):
        for a,p,b,q in report.endpoints(data):
            for i,u,j,v in ((a,p,b,q),(b,q,a,p)):
                tx=data["cards"][i]["links"].get(f"1/{u}",{}).get("peakTX")
                rx=data["cards"][j]["links"].get(f"1/{v}",{}).get("peakRX")
                if report.positive(tx) and report.positive(rx):
                    missing.discard((i,j))
    return sorted(missing)


def matrix_issues(path, labels):
    """Map verified fabric evidence to individual directions and endpoints."""
    issues={}
    records={}
    if path.exists():
        with path.open(encoding="utf-8-sig",newline="") as f:
            reader=csv.DictReader(f)
            if tuple(reader.fieldnames or ())!=fabric.FIELDS:
                raise ValueError("fabric.csv 列名不匹配")
            for row in reader:
                if None in row or None in row.values():
                    raise ValueError("fabric.csv 列数错误")
                key=tuple(row[k].strip() for k in fabric.KEY)
                if key in records:
                    raise ValueError("fabric.csv 存在重复行")
                records[key]=row
    for key in fabric.plan(labels):
        r=records.pop(key,{})
        missing=[]
        if key[-1]!="parallel8":
            missing.extend(k for k in fabric.PING if r.get(k)!="pass")
        elif sorted(r.get("participants","").split())!=list(fabric.CARDS):
            missing.append("participants")
        for k in fabric.BW:
            try:
                if not report.positive(float(r.get(k,""))):
                    missing.append(k)
            except ValueError:
                missing.append(k)
        issues[key]=(missing,r.get("reason",""))
    if records:
        raise ValueError("fabric.csv 包含范围外的目标、路径或卡号")
    if not any(fields for fields,_ in issues.values()):
        fabric.check(path,labels)
    return issues


def checklist(state,folder):
    scope=state["scope"]
    labels=state["labels"]
    items=[]
    def add(target,task,ok,reason="",todo="",evidence=""):
        status="done" if ok else "blocked" if reason else "pending"
        items.append(dict(target=target,task=task,status=status,reason="" if ok else reason,
                          action="" if ok else todo,evidence=evidence))
    for label in labels:
        item=state["nodes"].get(label,{})
        d=item.get("snapshot")
        cards=d["cards"] if d else []
        error=item.get("error","")
        if scope!="hccs":
            add(label,"身份、卡号、主板、健康及占用",len(cards)==8 and all(
                c.get("health") and c.get("occupied") is not None for c in cards),error,"重查设备与映射")
            add(label,"CPU 插槽、亲和核、NUMA、距离",bool(d and d.get("numa",{}).get("nodes"))
                and all(c.get("sockets") and c.get("numaNodes") for c in cards)
                and all(n.get("distance") for n in d["numa"]["nodes"]),error,"核对 sysfs、lscpu 与 npu-smi")
            ports=["0/"+str(i) for i in range(9)]+["1/"+str(i) for i in range(10)]
            gaps=[f"{c['id']}:{p}" for c in cards for p in ports
                  if c["links"].get(p,{}).get("status") not in ("UP","DOWN") or
                  (c["links"][p]["status"]=="UP" and not c["links"][p].get("speed"))]
            add(label,"每卡 18 个物理口、P8 双 ETH、协商速率与降宽",len(cards)==8 and not gaps,error,
                "重查 "+(" ".join(gaps) or "逐卡状态"))
        if scope in ("full","local"):
            for name,ok in zip(report.SCENES,rows_ok(d)):
                add(label,name,ok,error,"补测六项并检查轮次、有效字节和结果正确性")
            missing=missing_mesh(d)
            add(label,f"机内 Mesh {56-len(missing)}/56 方向",not missing,error,
                "补测缺失的 TX/RX 方向"," ".join(f"{a}→{b}" for a,b in missing) if d and len(missing)<56 else "")
            add(label,"测后释放、健康和拓扑复核",item.get("released"),error,"检查空闲与拓扑并续测")
        if scope in ("full","hccs"):
            for level in LEVELS:
                entry=item.get("hc",{}).get(str(level))
                valid=hccs.parse(entry) if entry else None
                hcerror=item.get("hcError","")
                prefix=f"HCCS 每节点 {level} 线程 · "
                add(label,prefix+"本地、两单向、同时双向、N1↔N3、页校验",bool(valid),hcerror,"运行 CPU 探针")
                add(label,prefix+"PA 计数与方向",valid and valid["confirmed"],
                    "计数器不可用或方向未核实" if valid else hcerror,"检查 PA 事件和采集权限")
                add(label,prefix+"端口状态、CRC、重试、重初始化",entry and hccs.status_ok(entry),
                    "端口异常或缺少 hikptool 证据" if entry else hcerror,"复核 fixed_attr、dfx_info")
    if scope in ("full","fabric") and len(labels)>1:
        for a,b in itertools.combinations(labels,2):
            key=f"{a}-{b}"
            rec=state["pairs"].get(key,{})
            for stage in pair.STAGES:
                add(key,pair.NAMES[stage],bool(pair.verified(rec.get("stages",{}),stage)),
                    rec.get("error",""),"核查同型号、进程和网络，再恢复缺失阶段")
            add(key,"测后释放与双机拓扑复核",rec.get("released"),rec.get("error",""),"复查两机")
        for (a,b,network,card),(missing,reason) in matrix_issues(folder/"fabric.csv",labels).items():
            add(f"{a}-{b}",network+" · "+card,not missing,reason,"按 fabric.md 核验路径并补测",
                " ".join(missing))
        if state["ep32"]:
            ep=report.read(folder/"ep32.json") if (folder/"ep32.json").exists() else {}
            ranks=ep.get("ranks",[])
            passed=(bool(ep.get("at") and ep.get("route") and ep.get("domain"))
                    and ep.get("targets")==state["targets"] and len(ranks)==32
                    and sorted(r.get("id",-1) for r in ranks)==list(range(32))
                    and all(r.get("verified") is True and report.positive(r.get("seconds"))
                            and sorted(r.get("destinations",[]))==list(range(32)) for r in ranks))
            add("EP32","32 Rank AlltoAll、逐目的校验、路由及耗时",passed,"",
                "单独执行 EP32 验收并附通信域与校验记录")
    return items


def write_progress(state,folder):
    report.atomic_json(folder/"state.json",state)
    items=checklist(state,folder)
    report.atomic_json(folder/"todo.json",items)
    counts={key:sum(i["status"]==key for i in items) for key in ("done","blocked","pending")}
    mapping="　".join(f"{l} = {v}" for l,v in zip(state["labels"],state["targets"]))
    lines=["# Agent 巡检清单",mapping,f"已核验 {counts['done']}　待测 {counts['pending']}　受阻 {counts['blocked']}",
           "","勾选表示已取得对应证据。带宽是否达标以巡检表为准。",""]
    current=None
    for row in items:
        if row["target"]!=current:
            current=row["target"]
            lines.extend(["","## "+current,""])
        done=row["status"]=="done"
        mark="x" if done else " "
        details=" · ".join(str(row[k]) for k in ("reason","action","evidence") if row[k])
        state_label={"done":"已核验","blocked":"受阻","pending":"待测"}[row["status"]]
        lines.append(f"- [{mark}] {state_label} · {row['task']}"+(" · "+details if details else ""))
    (folder/"TODO.md").write_text("\n".join(lines)+"\n",encoding="utf8")
    print(lines[2],flush=True)
    return counts


def export_cpu(state,folder):
    with (folder/"hccs.csv").open("w",encoding="utf-8-sig",newline="") as stream:
        out=csv.writer(stream)
        out.writerow(["host","threadsPerNode","at","0to1","1to0","duplex01","duplex10",
                      "duplex","N1to3","N3to1","N13both","paConfirmed","portsVerified"])
        for label,item in state["nodes"].items():
            for entry in item.get("hc",{}).values():
                r=hccs.parse(entry)
                out.writerow([label,r["threadsPerNode"],r["at"],r["forward"],r["reverse"],
                              *r["simultaneous"],r["duplex"],r["node13"],r["node31"],r["nodeBoth"],
                              r["confirmed"],hccs.status_ok(entry)])

def reason(exc):
    # Keep SSH exception details and raw commands out of the checklist.
    return str(exc)[:200] if isinstance(exc,(ValueError,RuntimeError)) else type(exc).__name__


def execute(args, state, folder, monitor, hosts):
    """Continue independent machines. Do not retry load after hardware faults."""
    limits=report.read(report.ASSETS/"thresholds.json")
    report.CACHE=folder/"raw"
    report.CACHE.mkdir(exist_ok=True)
    ready={}
    for label,host in hosts.items():
        item=state["nodes"].setdefault(label,{})
        identity=report.key(host)
        if item.get("identity",identity)!=identity:
            raise ValueError("目标映射已变化，另建任务目录")
        item["identity"]=identity
        if args.scope in ("full","hccs"):
            entries=item.setdefault("hc",{})
            if args.repeat_hccs and entries:
                item.setdefault("priorHccs",[]).append(dict(entries))
                entries.clear()
            item.pop("hcError",None)
            def save(record):
                entries[str(record["level"])]=record
                write_progress(state,folder)
            try:
                pending=[n for n in LEVELS if str(n) not in entries or args.repeat_hccs]
                if pending:
                    hccs.measure(monitor,host,pending,save)
            except Exception as exc:
                item["hcError"]=reason(exc)
            export_cpu(state,folder)
            hccs.render(state,folder/"hccs.html")
            write_progress(state,folder)
        if args.scope=="hccs":
            continue
        item.pop("error",None)
        item.pop("released",None)
        item.pop("snapshot",None)
        try:
            data=report.scan(host,monitor)
            item["snapshot"]=data
            if args.scope=="fabric":
                report.check_idle(data)
            if args.scope in ("full","local"):
                report.check_idle(data,args.diagnose_external_drop and data["chip"]=="Ascend950PR")
                options=argparse.Namespace(**vars(args))
                options.diagnose_external_drop=args.diagnose_external_drop and data["chip"]=="Ascend950PR"
                options.mesh_only=options.skip_port_peaks=False
                dst=folder/(label+".html")
                data=report.local_tests(data,host,monitor,options,dst,folder/(label+".json"))
                latest=report.scan(host,monitor)
                report.check_idle(latest,options.diagnose_external_drop)
                if report.fingerprint(latest)!=report.fingerprint(data):
                    raise ValueError("测后拓扑已变，保留原始数据待复核")
                item.update(snapshot=data,released=True)
            ready[label]=data
        except Exception as exc:
            item["error"]=reason(exc)
        if item.get("snapshot"):
            data=item["snapshot"]
            data["hccs"]=hccs.summaries(item.get("hc",{}).values())
            if item.get("error"):
                data["notice"]=item["error"]
            write_progress(state,folder)
            report.output_html(data,folder/(label+".html"),limits)
        write_progress(state,folder)
    if args.scope not in ("full","fabric"):
        return
    for a,b in itertools.combinations(hosts,2):
        key=f"{a}-{b}"
        checkpoint=folder/(key+".json")
        item=state["pairs"][key]={}
        run={"reports":[],"stages":{},"issue":""}
        try:
            if a not in ready or b not in ready:
                raise ValueError("有机器预检或机内阶段受阻")
            if ready[a]["chip"]!=ready[b]["chip"]:
                raise ValueError("双机探针不混用芯片，另查逐卡路径")
            run["reports"]=[ready[a],ready[b]]
            pair.run(run,[hosts[a],hosts[b]],monitor,args,checkpoint)
            for label in (a,b):
                after=report.scan(hosts[label],monitor)
                report.check_idle(after)
                if report.fingerprint(after)!=report.fingerprint(ready[label]):
                    raise ValueError("测后拓扑变化")
            item["released"]=True
        except Exception as exc:
            item["error"]=run["issue"]=reason(exc)
        item["stages"]=run["stages"]
        write_progress(state,folder)
        if run["reports"]:
            pair.render(run,limits,folder/(key+".html"),offline=False)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--target",action="append",required=True)
    parser.add_argument("--out",type=Path,required=True,help="Dedicated run directory")
    parser.add_argument("--project",type=Path)
    parser.add_argument("--scope",choices=("full","local","fabric","hccs"),default="full")
    parser.add_argument("--repeat-hccs",action="store_true",help="Repeat CPU measurements after counters or port telemetry recover")
    parser.add_argument("--ep32",action="store_true")
    parser.add_argument("--verify-oem",action="store_true")
    parser.add_argument("--diagnose-external-drop",action="store_true")
    parser.add_argument("--data-ips",nargs=2)
    mode=parser.add_mutually_exclusive_group()
    mode.add_argument("--execute",action="store_true",help="Run authorized active measurements")
    mode.add_argument("--resume",action="store_true",help="Resume authorized active measurements")
    mode.add_argument("--check",action="store_true",help="Check existing evidence without SSH")
    args=parser.parse_args()
    n=len(args.target)
    if n not in (1,2,4) or len(set(args.target))!=n or (args.data_ips and n!=2):
        parser.error("指定 1、2 或 4 个不同目标，数据地址仅支持双机")
    if args.scope=="fabric" and n==1 or args.ep32 and (n!=4 or args.scope not in ("full","fabric")):
        parser.error("跨机至少两台，EP32 要求四机跨机范围")
    folder=args.out.resolve()
    labels=[chr(65+i) for i in range(n)]
    header=dict(targets=args.target,labels=labels,scope=args.scope,ep32=args.ep32)
    path=folder/"state.json"
    if path.exists():
        state=report.read(path)
        if any(state.get(k)!=v for k,v in header.items()):
            parser.error("目标、顺序或测试范围变化，请另建任务目录")
        if args.execute and state.get("started"):
            parser.error("已有测量记录，使用 --resume 或新目录")
    elif args.check or args.resume:
        parser.error("没有已有任务")
    else:
        if folder.exists() and any(folder.iterdir()):
            parser.error("请使用新的任务目录")
        folder.mkdir(parents=True,exist_ok=True)
        state=dict(**header,nodes={},pairs={})
    matrix=folder/"fabric.csv"
    if args.scope in ("full","fabric") and n>1 and not matrix.exists():
        with matrix.open("x",encoding="utf-8-sig",newline="") as f:
            w=csv.writer(f)
            w.writerow(fabric.FIELDS)
            for key in fabric.plan(labels):
                w.writerow([*key,*([""]*7)])
    counts=write_progress(state,folder)
    if args.check and args.scope in ("hccs","full"):
        export_cpu(state,folder)
        hccs.render(state,folder/"hccs.html")
    if args.execute or args.resume:
        roots=[args.project,SCRIPTS.parents[2],Path(r"D:\workspace\NPUDetect"),Path(r"D:\workspace\npu-detect")]
        root=next((d for d in roots if d and (d/"npu_card_monitor.py").is_file()),None)
        if not root:
            parser.error("请指定 --project")
        sys.path.insert(0,str(root.resolve()))
        import npu_card_monitor as monitor
        pool=targets.configured_hosts(monitor)
        hosts={k:report.select(pool,t) for k,t in zip(labels,args.target)}
        if len({v["ip"] for v in hosts.values()})!=n:
            parser.error("不同代号选中了同一台主机")
        for k,h in hosts.items():
            if args.verify_oem:
                h["verify_oem"]=True
            if state["nodes"].get(k,{}).get("identity",report.key(h))!=report.key(h):
                parser.error("目标映射已变，不复用历史")
        for k,h in hosts.items():
            state["nodes"].setdefault(k,{})["identity"]=report.key(h)
        state["started"]=datetime.now(timezone.utc).isoformat()
        report.atomic_json(path,state)
        execute(args,state,folder,monitor,hosts)
        counts=write_progress(state,folder)
    if args.check or args.execute or args.resume:
        return 2 if counts["pending"] or counts["blocked"] else 0
    return 0


if __name__=="__main__":
    sys.exit(main())
