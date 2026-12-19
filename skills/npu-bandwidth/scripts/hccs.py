"""Validate thread, page, integrity and counter evidence before reporting HCCS."""
from datetime import datetime
import json
import math
import html
from pathlib import Path
from statistics import mean
from targets import connection

HERE = Path(__file__).resolve().parent
MODES = ("idle","local","0to1","1to0","duplex","N1to3","N3to1","N13both")
LEVELS = (24,12)


def parse(entry):
    """Retain raw counts. Unknown flit widths must not become GB/s."""
    lines = entry["raw"].splitlines()
    if (entry["level"] not in LEVELS or len(lines) != 26 or lines[0] != "PAGES BEFORE"
            or lines[-1] != "PAGES AFTER" or not datetime.fromisoformat(entry["at"]).tzinfo):
        raise ValueError("页位置或轮次验证失败")
    samples = {}
    pa = True
    for line in lines[1:-1]:
        marker,trial,mode,elapsed,wall,left,right,*counts = line.split()
        key = (mode,int(trial))
        dt,window = float(elapsed),float(wall)
        left,right = int(left),int(right)
        if (marker!="S" or mode not in MODES or key in samples or key[1] not in range(3)
                or not .419 <= dt <= window+.000001 or not math.isfinite(window)
                or window > 1.5 or len(counts) not in (0,16)):
            raise ValueError("HCCS 窗口或样本不完整")
        want_left = mode in ("local","1to0","duplex","N3to1","N13both")
        want_right = mode in ("local","0to1","duplex","N1to3","N13both")
        if (min(left,right)<0 or (left>0)!=want_left or (right>0)!=want_right
                or left%(2<<20) or right%(2<<20)):
            raise ValueError("方向或有效字节错误")
        events = list(map(int,counts))
        if not all(v>=0 for v in events):
            raise ValueError("PA 计数错误")
        pa = pa and bool(events)
        samples[key] = (right/dt/1e9,left/dt/1e9,(left+right)/dt/1e9,
                        sum(events[:4])/window/1e9,sum(events[8:12])/window/1e9)
    averages = {m:[mean(samples[m,j][i] for j in range(3)) for i in range(5)] for m in MODES}
    a,b = averages["0to1"],averages["1to0"]
    confirmed = (pa and a[3]>max(b[3],averages["idle"][3])*2
                 and b[4]>max(a[4],averages["idle"][4])*2)
    return dict(forward=a[2],reverse=b[2],duplex=averages["duplex"][2],
                simultaneous=averages["duplex"][:2],node13=averages["N1to3"][2],
                node31=averages["N3to1"][2],nodeBoth=averages["N13both"][2],
                pa={m:v[3:] for m,v in averages.items()} if pa else None,
                confirmed=confirmed,at=entry["at"],threadsPerNode=entry["level"])


def summaries(entries):
    result = {}
    for entry in entries:
        record = parse(entry)
        if str(entry["level"]) in result:
            raise ValueError("HCCS 并发档位重复")
        result[str(entry["level"])] = record
    return result


def status_ok(entry):
    def index(items):
        return {(p["chip"],p["die"],p["port"]):p for p in items}
    a,b = index(entry.get("before",[])), index(entry.get("after",[]))
    return bool(a and a.keys()==b.keys() and {k[0] for k in a}=={"0","1"} and
                all(p.get("enabled")=="1" and p.get("link_fsm")=="link-up"
                    and p.get("lane_mode")=="x"+p.get("cur_lane_num","?")
                    and all(p.get(key)=="0" for key in ("crc_err_cnt","retry_cnt","phy_reinit_cnt"))
                    for p in [*a.values(),*b.values()]))


def measure(monitor, host, levels, save):
    if not levels or not set(levels)<=set(LEVELS):
        raise ValueError("无效并发档位")
    source = (HERE/"hccs_read.c").read_text(encoding="utf8")
    driver = (HERE/"hccs_remote.py").read_text(encoding="utf8")
    with connection(monitor,host) as client:
        stdin,out,_ = client.exec_command("ulimit -c 0; LC_ALL=C timeout 240s python3 -B -u - 2>&1", timeout=255)
        stdin.write((driver+"\nmain("+repr(source)+","+repr(levels)+")\n").encode())
        stdin.flush()
        stdin.channel.shutdown_write()
        got,reason = [],""
        for line in out:
            if line.startswith("{"):
                record=json.loads(line)
                parse(record)
                level=record["level"]
                if level not in levels or level in got:
                    raise ValueError("档位与请求不一致")
                got.append(level)
                save(record)
            else:
                reason=line.strip()[:160]
        if out.channel.recv_exit_status() or sorted(got)!=sorted(levels):
            raise RuntimeError("跨插槽测试未完成 "+reason)


def render(state, path):
    rows = []
    for label,item in state["nodes"].items():
        for level in LEVELS:
            entry = item.get("hc",{}).get(str(level))
            cells = [label, str(2*level)]
            if entry:
                r = parse(entry)
                cells += [r["at"]] + [f"{v:.3f}" for v in
                    (r["forward"],r["reverse"],*r["simultaneous"],r["duplex"],
                     r["node13"],r["node31"],r["nodeBoth"])]
                cells += ["已核对" if r["confirmed"] else "未确认",
                          "已核对" if status_ok(entry) else "异常或缺证据"]
            else:
                cells += [item.get("hcError","未测")] + ["未测"]*10
            rows.append("<tr>"+"".join("<td>"+html.escape(v)+"</td>" for v in cells)+"</tr>")
    labels = ["主机","线程/插槽","开始时间 UTC","0→1","1→0","并发 0→1","并发 1→0","同时双向",
              "N1→3","N3→1","N1⇄3","PA 方向","端口状态"]
    header = "".join("<th>"+h+"</th>" for h in labels)
    path.write_text("""<!doctype html><html lang="zh-CN"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>HCCS 跨插槽带宽</title><style>body{font:14px system-ui;color:#16324e;margin:3%}
div{overflow:auto}table{border-collapse:collapse;width:100%;white-space:nowrap}
td,th{padding:10px;border-bottom:1px solid #d0deea;font-variant-numeric:tabular-nums}
th{background:#edf5ff}td:nth-child(8){background:#e1f6ef;font-weight:bold}</style>
<h1>HCCS 跨插槽有效读带宽</h1><p>GB/s · 三轮均值 · 从内存所在插槽指向读线程。
同时双向使用公共计时窗口。PA 仅作方向对照，未折算物理线速。</p>
<div><table><thead><tr>"""+header+"</tr></thead><tbody>"+"".join(rows)+
        '</tbody></table></div><p><a href="hccs.csv">均值 CSV</a> · <a href="TODO.md">查看缺测项</a></p></html>',
        encoding="utf8")
