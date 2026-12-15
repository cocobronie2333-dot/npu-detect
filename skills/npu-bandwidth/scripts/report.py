"""Generate the offline NPU Detect report for one machine. No probe on normal reads."""

import argparse
import json
import math
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
ASSETS = HERE.parent / "assets"
CACHE = Path.home() / ".npu-detect" / "bandwidth"
SCENES = [
    "单卡 H2D 端口",
    "单卡 D2H 端口",
    "8 卡并发 H2D",
    "8 卡并发 D2H",
    "8 卡并发 D2H 最慢卡",
    "8 卡 Mesh AlltoAll",
]
MODES = ("H2D", "D2H", "all64")
IDS = list(range(8))


def read(path):
    return json.loads(path.read_text(encoding="utf-8-sig"))


def stamp(t):
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="seconds")


def key(host):
    return f"{host['ip']}_{host.get('port') or 22}"


def select(hosts, target):
    hits = [
        h
        for h in hosts
        if target in (h["ip"], h.get("name"), f"{h['ip']}:{h.get('port') or 22}")
    ]
    if not hits and target.isdigit():
        hits = [h for h in hosts if h["ip"].split(".")[-1] == target]
    if len(hits) != 1:
        raise ValueError(
            "机器不存在或匹配不唯一，请指定 npu-detect 中的 IP:端口或唯一名称。"
        )
    return hits[0]


def fingerprint(data):
    return [
        key(data["host"]),
        data["model"],
        data["chip"],
        data["board"],
        [
            [
                c["id"],
                c.get("hostLink"),
                c.get("peers", {}),
                {
                    p: [v.get("capacity"), v.get("speed")]
                    for p, v in c["links"].items()
                    if p in ("0/0", "1/0") or re.fullmatch("1/[1-7]", p)
                },
            ]
            for c in data["cards"]
        ],
    ]


def check(data, host):
    if key(data["host"]) != key(host) or [c["id"] for c in data["cards"]] != IDS:
        raise ValueError("快照主机不匹配或未取得 8 张卡。")
    if [data[k] for k in ("model", "chip", "board")] != [
        "Atlas 850E",
        "Ascend950DT",
        "0x27",
    ]:
        raise ValueError("只支持 Atlas 850E / Ascend950DT / 0x27。")


def endpoints(data):
    edges = []
    for c in data["cards"]:
        for p, (j, q) in c.get("peers", {}).items():
            if c["id"] < j and data["cards"][j].get("peers", {}).get(q) == [c["id"], p]:
                edges.append([c["id"], int(p.split("/")[1]), j, int(q.split("/")[1])])
    return edges


def summarize(runs):
    out = {}
    for mode in MODES:
        trials = [r for r in runs if r.get("mode") == mode]
        if sorted(r["iteration"] for r in trials) != [1, 2, 3]:
            continue
        values = []
        for r in trials:
            ts = sorted(r["transfers"])
            if (
                [v[0] for v in ts] != IDS
                or not math.isfinite(r["seconds"])
                or r["seconds"] <= 0
                or any(
                    v[1] != ("alltoall" if mode == "all64" else mode) or v[2] <= 0
                    for v in ts
                )
            ):
                raise ValueError("无效的并发记录。")
            values.append([v[2] / r["seconds"] / 1e9 for v in ts])
        out[mode] = {
            "at": stamp(max(r["t"] for r in trials)),
            "totals": list(map(sum, values)),
            "averages": [sum(col) / 3 for col in zip(*values)],
        }
    return out


def merge_ports(data, runs):
    # Update the report snapshot only, never overwrite the monitor's own peak files.
    for r in runs:
        if "readings" not in r:
            continue
        i, d = r["flows"][0][:2]
        for window in r["readings"]:
            for address, result in window.items():
                idx, p = address.split(":")
                idx = int(idx)
                link = data["cards"][idx]["links"][p]
                directions = (
                    ("RX" if d == "H2D" else "TX",)
                    if isinstance(d, str)
                    else ("TX" if idx == i else "RX",)
                )
                for field in directions:
                    val = result.get(field)
                    if type(val) in (int, float) and math.isfinite(val) and val >= 0:
                        k = "peak" + field
                        link[k] = max(link.get(k, 0), val)
                        data["peakTime"] = stamp(r["t"])


def clear_ports(data):
    data.pop("peakTime", None)
    for c in data["cards"]:
        for v in c["links"].values():
            v.pop("peakRX", None)
            v.pop("peakTX", None)


def restore(data, cached):
    if fingerprint(data) != fingerprint(cached):
        data["notice"] = "拓扑或协商速率已变化，并发结果未沿用。"
        return
    data["bench"] = cached.get("bench", {})
    if cached.get("notice"):
        data["notice"] = cached["notice"]
    if cached.get("peakTime", "") >= data.get("peakTime", ""):
        clear_ports(data)
        if cached.get("peakTime"):
            data["peakTime"] = cached["peakTime"]
        for c, s in zip(data["cards"], cached["cards"]):
            for p, v in c["links"].items():
                if v.get("status") == "UP":
                    v.update(
                        {
                            k: a
                            for k, a in s["links"].get(p, {}).items()
                            if k in ("peakRX", "peakTX")
                        }
                    )


def measure(data, host, monitor, with_ports):
    from targets import connection

    if any(
        c["state"] != "idle" or c["health"] != "OK" or c.get("hostLink") != "UB"
        for c in data["cards"]
    ):
        raise ValueError("8 卡未全部空闲、健康或未确认主机 UB，未启动压测。")
    edges = endpoints(data)
    if len(edges) != 28 or any(
        any(s != "UP" for s in c["ports"][10:17]) or c["ports"][0] != "UP"
        for c in data["cards"]
    ):
        raise ValueError("未确认主机 0/0 端口和 28 对 Mesh 均已连通，未启动压测。")
    code = (HERE / "probe.py").read_bytes()
    runs = []
    clear_ports(data)
    with connection(monitor, host) as client:
        for mode in ["host", "mesh", "ports"] if with_ports else ["host", "mesh"]:
            args = shlex.join([mode, json.dumps(edges, separators=(",", ":"))])
            body = f"""set -eo pipefail
source /usr/local/Ascend/cann/set_env.sh >/dev/null
export ASCEND_SLOG_PRINT_TO_STDOUT=1 ASCEND_GLOBAL_LOG_LEVEL=3
ulimit -c 0
status=$(npu-smi info)
[ "$(grep -c 'No running processes found in NPU' <<<"$status")" = 8 ] && [ "$(grep -c '950DT.*OK' <<<"$status")" = 8 ] || exit 42
timeout -k 6s 200s python3 -B -u - {args} 2>&1 | grep -E '^(BENCH |VERIFIED )' || exit 43
sleep 4
npu-smi info | grep -c 'No running processes found in NPU' || true"""
            print("测量", mode, flush=True)
            stdin, stdout, _ = client.exec_command(
                "bash -c " + shlex.quote(body) + " 2>&1", timeout=230
            )
            stdin.write(code)
            stdin.flush()
            stdin.channel.shutdown_write()
            lines = stdout.read().decode("utf-8", "replace").splitlines()
            rc = stdout.channel.recv_exit_status()
            if rc or not lines or (mode == "mesh" and "VERIFIED 67108864" not in lines):
                raise RuntimeError(
                    f"{mode} 阶段未完成，退出码 {rc}。42 表示机器有占用或健康检查失败。"
                )
            runs.extend(json.loads(l[6:]) for l in lines if l.startswith("BENCH "))
            if lines[-1] != "8":
                raise RuntimeError("未确认所有设备已释放，已停止后续测试。")
    data["bench"] = summarize(runs)
    if set(data["bench"]) != set(MODES):
        raise RuntimeError("并发试次不完整。")
    merge_ports(data, runs)
    return runs


def report_rows(data):
    def port(c, d):
        link = c["links"].get("0/0", {})
        peak = link.get("peak" + d)
        return peak / 1000 if link.get("status") == "UP" and peak and peak > 0 else None

    def cap(c, p):
        return c["links"].get(p, {}).get("capacity", 0) / 8

    def total(values):
        return sum(values) if all(values) else None

    cards = data["cards"]
    capacities = [cap(c, "0/0") for c in cards]
    mesh = total([cap(c, "1/" + str(p)) for c in cards for p in range(1, 8)])
    bench = data.get("bench", {})

    def ave(mode):
        return bench[mode]["averages"] if mode in bench else [None] * 8

    def group(mode):
        return sum(ave(mode)) if mode in bench else None

    lo = min(IDS, key=lambda i: ave("D2H")[i]) if "D2H" in bench else 0
    host = total(capacities)
    rows = [
        {
            "name": SCENES[i],
            "cap": capacities[0],
            "value": port(cards[0], d),
            "per": [port(c, d) for c in cards],
            "caps": capacities,
            "at": data.get("peakTime"),
        }
        for i, d in enumerate(("RX", "TX"))
    ]
    for i, mode in enumerate(("H2D", "D2H", "D2H", "all64"), 2):
        row = dict(name=SCENES[i], cap=host, at=bench.get(mode, {}).get("at"))
        if i == 4:
            row.update(
                cap=capacities[lo],
                value=ave(mode)[lo],
                per=ave(mode),
                caps=capacities,
                slow=lo if mode in bench else None,
            )
        elif i == 5:
            row.update(
                cap=mesh, value=max(bench[mode]["totals"]) if mode in bench else None
            )
        else:
            row.update(value=group(mode), cards=ave(mode))
        rows.append(row)
    return rows


def output_html(data, path, thresholds):
    rows = report_rows(data)
    data = dict(data, results=rows, limits=thresholds)
    text = (ASSETS / "ub_view.html").read_text(encoding="utf-8-sig")

    def inject(old, new):
        nonlocal text
        if text.count(old) != 1:
            raise ValueError("npu-detect 模板版本不匹配，请检查 ub_view.html。")
        text = text.replace(old, new)

    inject(
        "<title>UB 端口 · NPU Detect</title>",
        f"<title>UB 带宽巡检 · {data['host']['ip']}</title>",
    )
    inject("<h1>UB 端口与卡占用</h1>", "<h1>UB 带宽与端口巡检</h1>")
    marker = "    if(flag?.tip){"
    inject(
        marker,
        """    if(title.startsWith('NPU ') && $('bw6').dataset.warnCards?.split(',').includes(title.slice(4))){
      g.setAttribute('data-band-alert','1');
      shape('circle',{cx:x-w/2+9,cy:y-h/2,r:9,fill:'#ba2535',stroke:'white'},g);
      shape('text',{x:x-w/2+9,y:y-h/2+4,'text-anchor':'middle',fill:'white','font-weight':800,'font-size':12},g,'!');
      shape('title',{},g,'该卡有带宽指标低于巡检线');
    }
"""
        + marker,
    )
    inject(
        "</style>", (ASSETS / "panel.css").read_text(encoding="utf-8") + "\n</style>"
    )
    mark = '<div class="stats" id="stats"></div>'
    inject(mark, '<section id="bw6" aria-label="六项带宽巡检"></section>\n' + mark)
    inject(
        "function render(data){",
        (ASSETS / "panel.js").read_text(encoding="utf-8")
        + "\nfunction render(data){\n  buildBench(data);",
    )
    inject(
        'id="snapshot">null<',
        'id="snapshot">'
        + json.dumps(data, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
        + "<",
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    print(path.resolve())
    for r, t in zip(rows, thresholds):
        vals = r.get("per", [r["value"]])
        caps = r.get("caps", [r["cap"]])
        bad = [
            i
            for i, (v, c) in enumerate(zip(vals, caps))
            if c and v is not None and v * 100 < c * t
        ]
        missing = [i for i, (v, c) in enumerate(zip(vals, caps)) if not c or v is None]
        print(
            r["name"],
            " ".join(f"NPU {i} " if len(vals) > 1 else "" for i in bad)
            + ("告警" if bad else "未测" if missing else "通过"),
            " / ".join(f"{vals[i]:.2f} < {caps[i] * t / 100:.2f} GB/s" for i in bad),
            ("未测卡 " + str(missing)) if missing and len(vals) > 1 else "",
        )


def cli():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--target",
        required=True,
        help="Saved IP, IP:port, unique name or unique IPv4 suffix",
    )
    repo = HERE.parents[2]
    ap.add_argument(
        "--project",
        type=Path,
        default=repo
        if (repo / "npu_card_monitor.py").is_file()
        else Path(r"D:\workspace\npu-detect"),
    )
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--limits", help="Six utilization thresholds in percent, comma separated"
    )
    group = ap.add_mutually_exclusive_group()
    group.add_argument(
        "--offline", action="store_true", help="Use saved report data without SSH"
    )
    group.add_argument(
        "--measure", action="store_true", help="Run active tests on idle cards"
    )
    ap.add_argument(
        "--port-peaks",
        action="store_true",
        help="Also benchmark all 28 direct pairs when measuring",
    )
    args = ap.parse_args()
    if args.port_peaks and not args.measure:
        ap.error("--port-peaks requires --measure")
    limits = (
        list(map(float, args.limits.split(",")))
        if args.limits
        else read(ASSETS / "thresholds.json")
    )
    if len(limits) != 6 or not all(
        type(x) in (int, float) and 0 <= x <= 100 for x in limits
    ):
        ap.error("需要六个 0–100 之间的百分比。")
    from targets import configured_hosts, label, scan_host

    sys.path.append(str(args.project.resolve()))
    import npu_card_monitor as monitor

    host = select(configured_hosts(monitor, offline=args.offline), args.target)
    id_ = key(host)
    if not re.fullmatch(r"[0-9.]+_[0-9]+", id_):
        raise ValueError("需使用 IPv4 机器。")
    cache = CACHE / (id_ + ".json")
    path = args.out or CACHE / (
        id_ + "-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".html"
    )
    if path.suffix.lower() != ".html":
        ap.error("--out must end in .html")
    if args.offline:
        if not cache.exists():
            raise ValueError("没有此机器的离线数据。")
        data = read(cache)
        check(data, host)
    else:

        def scan():
            d = scan_host(monitor, host)
            if not d.get("cards"):
                raise ValueError("拓扑采集失败，请检查 SSH、权限、机型和工具。")
            d["host"] = label(host)
            check(d, host)
            return d

        data = scan()
        cached = None
        if args.measure:
            runs = measure(data, host, monitor, args.port_peaks)
            latest = scan()
            if fingerprint(latest) != fingerprint(data):
                raise ValueError("测量期间拓扑发生变化，未写入。")
            clear_ports(latest)
            restore(latest, data)
            data = latest
            if not args.port_peaks:
                data["notice"] = "本次测量覆盖六个场景，未单独测量各 Mesh 端口。"
            CACHE.mkdir(parents=True, exist_ok=True)
            (CACHE / (id_ + "-runs.json")).write_text(
                json.dumps(runs, allow_nan=False), encoding="utf-8"
            )
        elif cache.exists():
            cached = read(cache)
            check(cached, host)
            restore(data, cached)
        if cached is None or fingerprint(cached) == fingerprint(data):
            CACHE.mkdir(parents=True, exist_ok=True)
            tmp = cache.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(data, ensure_ascii=False, allow_nan=False), encoding="utf-8"
            )
            tmp.replace(cache)
    output_html(data, path, limits)


if __name__ == "__main__":
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    try:
        cli()
    except FileNotFoundError:
        sys.exit("请检查 npu-detect 项目路径及机器配置文件。")
    except Exception as exc:
        import paramiko

        if isinstance(exc, (paramiko.SSHException, paramiko.BadHostKeyException)):
            sys.exit("SSH 连接失败，请核对凭据与本机 known_hosts 中的目标主机指纹。")
        sys.exit(
            str(exc)
            if isinstance(exc, (ValueError, RuntimeError))
            else type(exc).__name__ + "，请检查配置、SSH 连接与数据。"
        )
