"""Run a full Atlas 850E inspection for one or two targets, or read explicit offline snapshots."""

import argparse
import copy
import tempfile
import csv
import json
import math
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path

from ub_links import OEM_MODEL, SUPPORTED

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
# Ascend 950 full-width UB port, one direction in decimal GB/s.
UB_PORT_PEAK_GBPS = 112 * 4 / 8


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
        [data["board"], [c.get("boardId") for c in data["cards"]]],
        [
            [
                c["id"],
                c.get("hostLink"),
                c.get("peers", {}),
                {
                    p: [v.get(k) for k in ("status", "capacity", "speed", "width")]
                    for p, v in c["links"].items()
                },
            ]
            for c in data["cards"]
        ],
    ]


def check(data, host):
    if key(data["host"]) != key(host) or [c["id"] for c in data["cards"]] != IDS:
        raise ValueError("快照主机不匹配或未取得 8 张卡。")
    oem = host.get("verify_oem") and data["model"] == OEM_MODEL and len(endpoints(data)) == 28
    if (not (data["model"] == "Atlas 850E" or oem)
            or data["chip"] not in SUPPORTED or data["board"] != "0x27"):
        raise ValueError("只支持 Atlas 850E / Ascend950DT 或 Ascend950PR / 0x27。")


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
                        group = "hostPeakTime" if isinstance(d, str) else "meshPeakTime"
                        data[group] = max(data.get(group, ""), stamp(r["t"]))
                        data["peakTime"] = max(data.get("peakTime", ""), data[group])


def port_group(p):
    if p in ("0/0", "1/0"):
        return "hostPeakTime"
    if re.fullmatch(r"1/[1-7]", p):
        return "meshPeakTime"


def peak_times(data):
    # A legacy snapshot may have a single timestamp, even when it only includes host reads.
    groups = {port_group(p) for c in data["cards"] for p, link in c["links"].items()
              if "peakTX" in link or "peakRX" in link}
    return {g: data.get(g) or data.get("peakTime", "") for g in groups if g}


def clear_ports(data, only=None):
    times = peak_times(data)
    for k in ("peakTime", "hostPeakTime", "meshPeakTime"):
        data.pop(k, None)
    for c in data["cards"]:
        for p, v in c["links"].items():
            if only is None or port_group(p) == only:
                v.pop("peakRX", None)
                v.pop("peakTX", None)
    if only:
        times.pop(only, None)
        data.update(times)
        if any(times.values()):
            data["peakTime"] = max(times.values())


def restore(data, cached, only=None):
    if fingerprint(data) != fingerprint(cached):
        data["notice"] = "拓扑或协商速率已变化，未沿用历史结果。"
        return
    if only != "meshPeakTime":
        data["bench"] = cached.get("bench", {})
        for k in ("diagnostic", "notice"):
            if cached.get(k):
                data[k] = cached[k]
    current = peak_times(data)
    for group, at in peak_times(cached).items():
        if (only and group != only) or not at or at < current.get(group, ""):
            continue
        clear_ports(data, group)
        for c, old in zip(data["cards"], cached["cards"]):
            for p, v in c["links"].items():
                if port_group(p) == group and v.get("status") == "UP":
                    source = old["links"].get(p, {})
                    for k in ("peakRX", "peakTX"):
                        if k in source:
                            v[k] = source[k]
        data[group] = at
        data["peakTime"] = max(data.get("peakTime", ""), at)


def mesh_records(data, runs):
    """Check both 200 ms samples at each endpoint for every directed transfer."""
    records = []
    seen = set()
    expected = {(a, b) for a in IDS for b in IDS if a != b}
    for r in runs:
        if "flows" not in r or isinstance(r["flows"][0][1], str):
            continue
        a, b = r["flows"][0]
        if (a, b) not in expected or (a, b) in seen or len(r["readings"]) != 2:
            raise ValueError("Mesh 测量方向重复或窗口不完整。")
        seen.add((a, b))
        ports = []
        peaks = []
        for src, dst, direction in ((a, b, "TX"), (b, a, "RX")):
            port, = [p for p, peer in data["cards"][src]["peers"].items() if peer[0] == dst]
            samples = [w.get(f"{src}:{port}", {}).get(direction) for w in r["readings"]]
            if not all(type(x) in (int, float) and math.isfinite(x) and x >= 0 for x in samples):
                raise MissingSample(f"NPU {src} {port} 缺少 {direction} 采样，未覆盖历史数据。")
            ports.append(port)
            peaks.append(round(max(samples) / 1000, 5))
        records.append([a, ports[0], b, ports[1], *peaks, stamp(r["t"])])
    if seen != expected:
        raise MissingSample(f"Mesh 只取得 {len(seen)}/56 个方向，未覆盖历史数据。")
    return records


def write_mesh_csv(path, records):
    with path.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f)
        w.writerow(["源NPU", "源端口", "目标NPU", "目标端口", "源端TX峰值_GB/s", "目标端RX峰值_GB/s", "采样结束_UTC"])
        w.writerows(records)
    print(path.resolve())


def voltage_warnings(data):
    """Restricted, explicit single-host 950PR diagnosis. No other warning class."""
    valid = {f"{n:08X}" for n in range(0x8F19A017, 0x8F19A022)}
    if (data.get("chip") != "Ascend950PR" or data.get("board") != "0x27"
            or [c["id"] for c in data["cards"]] != IDS):
        raise ValueError("电压诊断仅支持已核验的八卡 950PR。")
    require_idle_for_pairs(data)
    warnings = {}
    for c in data["cards"]:
        i = c["id"]
        if c.get("hostLink") != "UB" or c.get("boardId") not in ("0x0a","0x0d"):
            raise ValueError(f"NPU {i} 主机口或板号未确认。")
        for port in ["0/0"] + [f"1/{n}" for n in range(8)] + [f"0/{n}" for n in range(1,9)]:
            v = c["links"].get(port, {})
            if not (v.get("status") == "UP" and v.get("kind") == "UB"
                    and v.get("speed") == v.get("capacity") == 400
                    and v.get("width") == v.get("maxWidth") == "X4"):
                raise ValueError(f"NPU {i} 的 {port} 非全宽，停止电压诊断。")
        codes = c.get("errors", [])
        if c["health"] == "OK" and not codes and c["state"] == "idle":
            continue
        if (c["health"] != "Warning" or c["state"] == "busy"
                or len(codes) != len(valid) or set(codes) != valid):
            raise ValueError(f"NPU {i} 告警不符合电压数据转换诊断条件。")
        warnings[i] = sorted(codes)
    if not warnings:
        raise ValueError("未发现指定告警，请使用正常巡检。")
    return warnings


def diagnostic_warnings(data, allow_external):
    """Never combine the two diagnostic exceptions."""
    if allow_external == "voltage":
        return voltage_warnings(data)
    warnings = {}
    for c in data["cards"]:
        if c.get("hostLink") != "UB" or c.get("occupied") or c["state"] == "busy":
            raise ValueError("设备有进程或主机 UB 未确认，未启动压测。")
        if data["chip"] == "Ascend950PR":
            for p in ["0/0"] + [f"1/{i}" for i in range(8)]:
                v = c["links"].get(p, {})
                if not (v.get("kind") == "UB" and v.get("status") == "UP"
                        and v.get("speed") == v.get("capacity") == 400
                        and v.get("width") == v.get("maxWidth") == "X4"):
                    raise ValueError(f"NPU {c['id']} 主机或 Mesh 端口 {p} 未确认全速，已停止。")
        if c["health"] == "OK" and c["state"] == "idle":
            continue
        codes = c.get("errors", [])
        down = [p for p, v in c["links"].items() if v.get("kind") == "UB"
                and v.get("speed", 0) < v.get("capacity", 0)]
        if not (allow_external and data["chip"] == "Ascend950PR"
                and c["health"] == "Warning" and set(codes) == {"81B18605"}
                and c.get("occupied") is False and c["util"] == 0 and (c["free"] or 0) >= 90
                and len(down) == len(codes) and all(re.fullmatch("0/[1-8]", p) for p in down)
                and all(c["links"][p].get("status") == "UP"
                        and c["links"][p].get("width") == "X2"
                        and c["links"][p].get("maxWidth") == "X4"
                        and c["links"][p].get("capacity") == 400
                        and c["links"][p].get("speed") == 200 for p in down)):
            raise ValueError(f"NPU {c['id']} 非空闲或存在未隔离的健康告警，已停止。")
        warnings[c["id"]] = down
    return warnings


def require_idle_for_pairs(data):
    if any(c.get("occupied") is not False or c.get("util") != 0
           or (c.get("free") or 0) < 90 for c in data["cards"]):
        raise ValueError("逐对测试要求八卡均无占用、利用率为零且空闲显存至少 90%。")


class MissingSample(ValueError):
    """Completed probe with incomplete samples, safe to repeat after rechecking devices."""


def measure(data, host, monitor, with_ports=True, allow_external=False, *, mesh_only=False):
    from targets import connection

    check(data, host)
    if allow_external and data["chip"] != "Ascend950PR":
        raise ValueError("出框降宽诊断仅适用于 950PR。")
    warnings = diagnostic_warnings(data, allow_external)
    if mesh_only or with_ports:
        require_idle_for_pairs(data)
    voltage = allow_external == "voltage"
    if voltage and (with_ports or mesh_only):
        raise ValueError("电压诊断仅允许单机六项。")
    if voltage:
        data["diagnostic"] = ("降级状态下的诊断数据 · NPU " + "、".join(map(str, warnings))
                              + " 存在 L4.2 电压数据转换告警 8F19A017–8F19A021。不可作为健康基线。")
    elif warnings:
        data["diagnostic"] = "诊断时存在出框 UB 降宽告警 81B18605，" + "，".join(
            f"NPU {i} 端口 " + "、".join(ports) for i, ports in warnings.items()
        ) + "。仅测试主机与机内 Mesh。"
    checks = []
    for c in data["cards"]:
        i = c["id"]
        health = "Warning" if i in warnings else "OK"
        checks.append(f"""grep -Eq '^[|] +{i} +[|] +{data["chip"]} +[|] +{health} +[|]' <<<"$status" || exit 42""")
        if i in warnings:
            codes = " ".join(c["errors"])
            checks.append(f"""test "$(npu-smi info -t health -i {i} | awk -F: '/Error Code/ {{print $2}}' | xargs)" = "{codes}" || exit 42""")
    if voltage:
        spec = [warnings.get(i, []) for i in IDS]
        checks.append("export NPU_BW_VOLTAGE_CHECK=" + shlex.quote(json.dumps(spec)))
        checks.append("export HCCL_CONNECT_TIMEOUT=120")
    verify = "\n".join(checks)
    edges = endpoints(data)
    if ({(i, j) for i, p, j, q in edges} != {(i, j) for i in IDS for j in IDS if i < j}
            or {(i, p) for a, x, b, y in edges for i, p in ((a, x), (b, y))}
            != {(i, p) for i in IDS for p in range(1, 8)}):
        raise ValueError("Mesh 端口映射不完整，已停止。")
    if len(edges) != 28 or any(
        any(s != "UP" for s in c["ports"][10:17]) or c["ports"][0] != "UP"
        for c in data["cards"]
    ):
        raise ValueError("未确认主机 0/0 端口和 28 对 Mesh 均已连通，未启动压测。")
    # On 950PR, sequential first-use device initialization alone can take ~160 s.
    stage_timeout = 480 if data["chip"] == "Ascend950PR" or data["model"] == OEM_MODEL else 200
    code = (HERE / "probe.py").read_bytes()
    runs = []
    stages = ["ports"] if mesh_only else ["host", "mesh"] + (["ports"] if with_ports else [])
    if mesh_only:
        clear_ports(data, "meshPeakTime")
    elif with_ports:
        clear_ports(data)
    else:
        clear_ports(data, "hostPeakTime")
    with connection(monitor, host) as client:
        for mode in stages:
            if mode == "ports" and not mesh_only:
                # Recheck after collective load before starting the separate pairwise stage.
                from targets import scan_host, label
                latest = scan_host(monitor, host)
                if not latest.get("cards"):
                    raise ValueError("逐对测试前拓扑复查失败。")
                latest["host"] = label(host)
                check(latest, host)
                if (fingerprint(latest) != fingerprint(data)
                        or diagnostic_warnings(latest, allow_external) != warnings):
                    raise ValueError("逐对测试前拓扑或告警发生变化，已停止。")
                require_idle_for_pairs(latest)
            args = shlex.join([mode, json.dumps(edges, separators=(",", ":"))])
            body = f"""set -eo pipefail
source /usr/local/Ascend/cann/set_env.sh >/dev/null
export ASCEND_SLOG_PRINT_TO_STDOUT=1 ASCEND_GLOBAL_LOG_LEVEL=3
ulimit -c 0
for i in {{0..7}}; do
    lock="/tmp/ascend-npu-$i.lock"
    [[ ! -L "$lock" && ( ! -e "$lock" || -f "$lock" ) ]] || exit 44
    exec {{fd}}<>"$lock"
    flock -n "$fd" || exit 44
done
status=$(npu-smi info)
[ "$(grep -c 'No running processes found in NPU' <<<"$status")" = 8 ] || exit 42
{verify}
timeout -k 6s {stage_timeout}s python3 -B -u - {args} 2>&1 | grep --line-buffered -E '^(BENCH |VERIFIED |COMM READY|RuntimeError: |AssertionError: |OSError: |ValueError: |AttributeError: |BrokenBarrierError|.*ERROR.*(HCCL|HCOMM|Hccl))' || {{
    rc=${{PIPESTATUS[0]}}
    if [ "$rc" = 124 ]; then exit 124; fi
    exit 43
}}
sleep 4
npu-smi info | grep -c 'No running processes found in NPU' || true"""
            print("测量", mode, flush=True)
            stdin, stdout, _ = client.exec_command(
                "bash -c " + shlex.quote(body) + " 2>&1", timeout=stage_timeout + 40
            )
            stdin.write(code)
            stdin.flush()
            stdin.channel.shutdown_write()
            lines = []
            for raw in stdout:
                line = (raw.decode("utf-8", "replace") if isinstance(raw, bytes) else raw).rstrip()
                lines.append(line)
                if line.startswith("BENCH "):
                    trial = json.loads(line[6:])
                    if "iteration" in trial:
                        print(trial["mode"], trial["iteration"], "/ 3", flush=True)
                    elif "flows" in trial:
                        print("峰值", trial["flows"][0], flush=True)
                elif line.startswith(("VERIFIED ", "COMM READY")):
                    print(line, flush=True)
            rc = stdout.channel.recv_exit_status()
            if rc or not lines or (mode == "mesh" and "VERIFIED 67108864" not in lines):
                detail = next((line[:240] for line in reversed(lines)
                               if re.match(r"^(RuntimeError|AssertionError|OSError|ValueError|AttributeError):", line)), "")
                if any("tls consistency verify failed" in x.lower() for x in lines):
                    detail = "HCCL 通信域 TLS 配置不一致，未测 AlltoAll。"
                reason = {42: "设备有占用或健康状态变化", 43: "探针失败或超时",
                          44: "设备锁冲突或锁文件异常", 124: f"超过 {stage_timeout} 秒"}.get(rc, "未完成测量或校验")
                raise RuntimeError(f"{mode} 阶段已停止，退出码 {rc}，{reason}。{detail}")
            runs.extend(json.loads(l[6:]) for l in lines if l.startswith("BENCH "))
            if lines[-1] != "8":
                raise RuntimeError("未确认所有设备已释放，已停止后续测试。")
            if voltage and mode == "host":
                # A later communicator failure must not discard valid host transfers.
                atomic_json(CACHE / (key(host) + "-voltage-host-runs.json"), runs)
                saved = copy.deepcopy(data)
                saved["bench"] = summarize(runs)
                merge_ports(saved, runs)
                saved["notice"] = "降级诊断主机阶段已释放，集合通信与最终复核另查。"
                data["_host_checkpoint"] = saved
                atomic_json(CACHE / (key(host) + "-voltage-host-pending.json"), saved)
    if not mesh_only:
        data.pop("_host_checkpoint", None)
        data["bench"] = summarize(runs)
        if set(data["bench"]) != set(MODES):
            raise MissingSample("并发试次不完整。")
    if mesh_only or with_ports:
        mesh_records(data, runs)
    merge_ports(data, runs)
    return runs


def observe(data, host, monitor):
    """Passive, unsynchronized samples. Keep completely separate from benchmark peaks."""
    from targets import connection
    from ub_links import read as remote_read

    command = r"""for i in {0..7}; do (
    for path in 0/0 1/{0..7}; do
        timeout 5s hccn_tool -g -peak_bw -i "$i" -u "${path%/*}" -p "${path#*/}" -time 200 2>/dev/null |
        awk -v i="$i" -v p="$path" '/Peak Bandwidth (TX|RX):/ && $5=="MB/sec" {print i,p,$3,$4}'
    done
) & done; wait"""
    with connection(monitor, host) as client:
        raw = remote_read(client, "bash -c " + shlex.quote(command), 55)
    samples = {}
    for line in raw.splitlines():
        m = re.fullmatch(r"([0-7]) (0/0|1/[0-7]) (TX|RX): (\d+(?:\.\d+)?)", line.strip())
        if m:
            samples.setdefault(m[1] + ":" + m[2], {})[m[3]] = float(m[4])
    samples = {k: v for k, v in samples.items() if len(v) == 2}
    if not samples:
        raise RuntimeError("端口未返回有效的双向带宽读数。")
    data["observation"] = {"ports": samples, "finished": datetime.now(timezone.utc).isoformat(timespec="seconds")}
    data["notice"] = "只读采样了 %d/72 个端口。下方读数来自当前业务流量，各口采样时间不同，不能相加。六项主动压测未运行。" % len(samples)
    print("只读带宽采样", len(samples), "/ 72")


def report_rows(data):
    def port(c, d):
        link = c["links"].get("0/0", {})
        peak = link.get("peak" + d)
        return peak / 1000 if link.get("status") == "UP" and peak and peak > 0 else None

    cards = data["cards"]
    def lowest(direction):
        values = [port(c, direction) for c in cards]
        return None if None in values else min(values)

    capacities = [UB_PORT_PEAK_GBPS] * len(cards)
    # Each of eight ranks has seven outgoing Mesh ports, excluding self.
    mesh = len(cards) * (len(cards) - 1) * UB_PORT_PEAK_GBPS
    bench = data.get("bench", {})

    def ave(mode):
        return bench[mode]["averages"] if mode in bench else [None] * 8

    def group(mode):
        return sum(ave(mode)) if mode in bench else None

    lo = min(IDS, key=lambda i: ave("D2H")[i]) if "D2H" in bench else 0
    host = sum(capacities)
    rows = [
        {
            "name": SCENES[i],
            "cap": capacities[0],
            "value": lowest(d),
            "per": [port(c, d) for c in cards],
            "caps": capacities,
            "at": peak_times(data).get("hostPeakTime"),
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
    if not (data.get("hostPeakTime") or data.get("meshPeakTime")) and data.get("peakTime"):
        legacy = peak_times(data)
        if len(legacy) == 1:
            data.update(legacy)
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


def atomic_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(value, ensure_ascii=False, allow_nan=False)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False, encoding="utf8") as f:
        f.write(payload)
    Path(f.name).replace(path)


def complete(data, group):
    if not peak_times(data).get("hostPeakTime" if group == "host" else "meshPeakTime"):
        return False
    if group == "host":
        if set(data.get("bench", {})) != set(MODES):
            return False
        for mode in MODES:
            trial = data["bench"][mode]
            if not trial.get("at") or len(trial.get("averages", [])) != 8 or len(trial.get("totals", [])) != 3:
                return False
            if not all(positive(v) for v in trial["averages"] + trial["totals"]):
                return False
        names = ["0/0"]
    else:
        names = [f"1/{j}" for j in range(1, 8)]
        if len(endpoints(data)) != 28:
            return False
    return all(
        positive(c["links"].get(p, {}).get(field))
        for c in data["cards"] for p in names for field in ("peakTX", "peakRX")
    )


def positive(v):
    return type(v) in (float, int) and math.isfinite(v) and v > 0


def scan(host, monitor):
    from targets import label, scan_host

    data = scan_host(monitor, host)
    if not data.get("cards"):
        raise ValueError(data.get("error") or "拓扑采集失败，请检查 SSH、权限、机型和工具。")
    data["host"] = label(host)
    check(data, host)
    clear_ports(data)
    return data


def check_idle(data, allow_external=False):
    busy = [str(c["id"]) for c in data["cards"] if c.get("occupied")]
    if busy:
        raise ValueError(f"{key(data['host'])} 的 NPU {', '.join(busy)} 有进程，已停止。")
    diagnostic_warnings(data, allow_external)
    require_idle_for_pairs(data)


def local_tests(data, host, monitor, args, path, cache):
    """Do not retry device errors. Retry missing numeric samples once after a fresh idle scan."""
    allow = "voltage" if getattr(args, "diagnose_voltage", False) else args.diagnose_external_drop
    wanted = ["ports"] if args.mesh_only else ["host"] if args.skip_port_peaks else ["host", "ports"]
    if allow != "voltage" and (args.resume or len(wanted) == 1) and cache.exists():
        prev = read(cache)
        check(prev, host)
        if fingerprint(data) == fingerprint(prev):
            restore(data, prev, None if args.resume else "hostPeakTime" if args.mesh_only else "meshPeakTime")
    pending = [g for g in wanted if not args.resume or not complete(data, g)]
    for attempt in range(2):
        if not pending:
            break
        check_idle(data, allow)
        live = copy.deepcopy(data)
        try:
            runs = measure(live, host, monitor, "ports" in pending, allow, mesh_only=pending == ["ports"])
        except MissingSample:
            if attempt:
                raise
            latest = scan(host, monitor)
            check_idle(latest, allow)
            if fingerprint(latest) != fingerprint(data):
                raise ValueError("重测前拓扑发生变化。") from None
            restore(latest, data)
            data = latest
            continue
        except (RuntimeError, ValueError, OSError) as exc:
            saved = live.get("_host_checkpoint")
            if allow == "voltage" and saved:
                after = scan(host, monitor)
                check_idle(after, allow)
                if fingerprint(after) != fingerprint(data) or voltage_warnings(after) != voltage_warnings(data):
                    raise ValueError("诊断结束后硬件或告警变化，已保留原始记录。") from exc
                restore(after,saved)
                after["notice"] = "已保存主机传输，AlltoAll 未完成。" + str(exc)[:160]
                atomic_json(CACHE / (key(host)+"-voltage-host.json"), after)
                data.update(after)
            raise
        latest = scan(host, monitor)
        check_idle(latest, allow)
        if fingerprint(latest) != fingerprint(data) or diagnostic_warnings(latest, allow) != diagnostic_warnings(data, allow):
            raise ValueError("测量期间拓扑或告警发生变化，已停止。")
        restore(latest, live)
        data = latest
        if "ports" in pending and complete(data, "ports"):
            path.parent.mkdir(parents=True, exist_ok=True)
            write_mesh_csv(path.with_suffix(".csv"), mesh_records(data, runs))
        suffix = "-mesh-runs.json" if pending == ["ports"] else "-runs.json"
        if allow == "voltage":
            suffix = "-voltage-runs.json"
        pending = [g for g in wanted if not complete(data, g)]
        if not pending:
            atomic_json(CACHE / (key(host) + suffix), runs)
        else:
            atomic_json(path.with_suffix(".partial.json"), runs)
    if pending:
        raise ValueError("复测后仍缺少有效读数：" + ", ".join(pending))
    data["notice"] = ("断点续测，保留匹配的已完成项，时间见各项。 " if args.resume else
                      "本次测量六项带宽与 28 对机内 Mesh 单口峰值。" if len(wanted)==2 else
                      "本次仅补测机内 Mesh，主机结果按采样时间显示。" if args.mesh_only else
                      "本次仅测六项带宽，Mesh 单口按采样时间显示。")
    atomic_json(cache, data)
    return data


def cli():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "--target",
        required=True, action="append",
        help="Saved IP, IP:port, unique name or unique IPv4 suffix. Repeat for a second host.",
    )
    repo = HERE.parents[2]
    ap.add_argument(
        "--project",
        type=Path,
        default=repo
        if (repo / "npu_card_monitor.py").is_file()
        else next((p for p in (Path(r"D:\workspace\npu-detect"), Path(r"D:\workspace\NPUDetect"))
                   if (p / "npu_card_monitor.py").is_file()), Path(r"D:\workspace\npu-detect")),
    )
    ap.add_argument("--verify-oem", action="store_true",
                    help="Single host only: verify all eight board IDs and UB topology for an OEM placeholder")
    ap.add_argument("--out", type=Path)
    ap.add_argument(
        "--limits", help="Six utilization thresholds in percent, comma separated"
    )
    ap.add_argument("--data-ips", nargs=2, metavar=("IP_A","IP_B"), help="Explicit host data interfaces by IPv4 address")
    group = ap.add_mutually_exclusive_group()
    group.add_argument("--resume", action="store_true", help="Reuse complete, topology-matched stages and measure missing stages")
    group.add_argument("--observe", action="store_true",
                       help="Read current traffic without synthetic load or cache writes")
    group.add_argument("--topology-only", action="store_true",
                       help="Live port inspection without historical peaks or cache writes")
    group.add_argument(
        "--offline", action="store_true", help="Use saved report data without SSH"
    )
    group.add_argument(
        "--measure", action="store_true", help="Run all six metrics and 28 bidirectional Mesh pairs on idle cards"
    )
    group.add_argument("--mesh-only", action="store_true",
                       help="Only measure 28 bidirectional Mesh pairs, retaining matching host results")
    pair_mode = ap.add_mutually_exclusive_group()
    pair_mode.add_argument("--port-peaks", action="store_true",
                           help="Include all 28 direct pairs (already the default with --measure)")
    pair_mode.add_argument("--skip-port-peaks", action="store_true",
                           help="Only run the six main metrics with --measure, skipping pairwise copies")
    ap.add_argument("--diagnose-voltage", action="store_true",
                    help="Explicit six-metric 950PR L4.2 voltage conversion diagnosis")
    ap.add_argument("--diagnose-external-drop", action="store_true",
                    help="950PR only: permit isolated external UB lane warnings for on-node diagnostics")
    args = ap.parse_args()
    if len(args.target) > 2:
        ap.error("最多指定两台机器。")
    dual = len(args.target) == 2
    if args.diagnose_voltage and (dual or not args.measure or not args.verify_oem
            or not args.skip_port_peaks or args.diagnose_external_drop or args.resume
            or args.mesh_only or args.offline or args.observe or args.topology_only):
        ap.error("--diagnose-voltage requires one target with --verify-oem --measure --skip-port-peaks")
    read_default = (not dual and (ASSETS/"read-default").is_file()
                    and not any((args.measure,args.observe,args.topology_only,args.offline,
                                 args.mesh_only,args.resume,args.port_peaks,args.skip_port_peaks)))
    if not (read_default or args.observe or args.topology_only or args.offline or args.mesh_only or args.resume):
        args.measure = True
    if args.data_ips and (not dual or args.offline):
        ap.error("--data-ips 仅供双机在线使用")
    if dual and (args.observe or args.mesh_only or args.skip_port_peaks or args.diagnose_external_drop):
        ap.error("该选项仅供单机使用。双机支持全量、--resume、--topology-only 或 --offline。")
    if args.diagnose_external_drop and not (args.measure or args.mesh_only):
        ap.error("--diagnose-external-drop requires --measure or --mesh-only")
    if (args.port_peaks or args.skip_port_peaks) and not args.measure:
        ap.error("--port-peaks and --skip-port-peaks require --measure")
    limits = (
        list(map(float, args.limits.split(",")))
        if args.limits
        else read(ASSETS / "thresholds.json")
    )
    if len(limits) != 6 or not all(
        type(x) in (int, float) and 0 <= x <= 100 for x in limits
    ):
        ap.error("需要六个 0–100 之间的百分比。")
    from targets import configured_hosts

    sys.path.append(str(args.project.resolve()))
    import npu_card_monitor as monitor

    pool = configured_hosts(monitor, offline=args.offline)
    hosts = [select(pool, t) for t in args.target]
    if args.verify_oem:
        if dual:
            ap.error("--verify-oem 仅供单机使用。")
        hosts[0]["verify_oem"] = True
    if len({h['ip'] for h in hosts}) != len(hosts):
        ap.error("双机必须是不同主机。")
    ids = [key(h) for h in hosts]
    if not all(re.fullmatch(r"[0-9.]+_[0-9]+", k) for k in ids):
        raise ValueError("需使用 IPv4 机器。")
    name = "-".join(ids)
    path = args.out or CACHE / (name + "-" + datetime.now().strftime("%Y%m%d-%H%M%S") + ".html")
    if path.suffix.lower() != ".html":
        ap.error("--out must end in .html")
    caches = [CACHE / (k + ("-voltage.json" if args.diagnose_voltage else ".json")) for k in ids]
    if dual:
        import pair
        state_file = CACHE / (name + "-pair.json")
        if args.offline and state_file.exists():
            saved = read(state_file)
            for data, host in zip(saved["reports"], hosts, strict=True):
                check(data, host)
            pair.render(saved, limits, path, offline=True)
            return
    if args.offline:
        reports = [read(file) for file in caches]
        for data, host in zip(reports, hosts):
            check(data, host)
            data["notice"] = "离线历史快照，未连接远端。"
    else:
        reports = [scan(h, monitor) for h in hosts]
    state = {"reports": reports, "stages": {}, "issue": ""}
    try:
        if args.topology_only or args.observe:
            for data in reports:
                data["notice"] = "仅采集实时链路，未启动主动压测。"
            if args.observe:
                observe(reports[0], hosts[0], monitor)
        elif read_default:
            data = reports[0]
            if caches[0].exists():
                cached = read(caches[0])
                check(cached, hosts[0])
                restore(data,cached)
            data["notice"] = "实时拓扑，未启动压测。带宽仅使用匹配的历史记录。"
        elif not args.offline:
            if dual and reports[0]["chip"] != reports[1]["chip"]:
                raise ValueError("双机型号不同，已停止。")
            for data in reports:
                check_idle(data, "voltage" if args.diagnose_voltage else args.diagnose_external_drop)
            for i, host in enumerate(hosts):
                if i:
                    latest = scan(host, monitor)
                    check_idle(latest)
                    if fingerprint(latest) != fingerprint(reports[i]):
                        raise ValueError("第二台设备拓扑已改变，已停止。")
                    reports[i] = latest
                target_path = path.with_stem(path.stem + ("-A","-B")[i]) if dual else path
                reports[i] = local_tests(reports[i], host, monitor, args, target_path, caches[i])
            if dual:
                pair.run(state, hosts, monitor, args, state_file)
    except (RuntimeError, ValueError, TimeoutError, OSError) as exc:
        state["issue"] = str(exc)[:155] if isinstance(exc,(RuntimeError, ValueError)) else "连接或采样超时，请检查设备。"
        if not dual:
            reports[0]["notice"] = state["issue"]
        raise
    finally:
        if dual:
            pair.render(state, limits, path, offline=args.offline)
        else:
            output_html(reports[0], path, limits)


if __name__ == "__main__":
    sys.modules["report"] = sys.modules[__name__]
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
