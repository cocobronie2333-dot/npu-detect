"""Orchestrate one pair of Atlas 850E nodes. Never persist SSH details or root info."""

import contextlib
import json
import math
import re
import shlex
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv4Interface
from pathlib import Path

import report
import targets

STAGES = ("ping", "reduce", "hccl", "urma")
NAMES = {"ping": "双向连通性", "hccl": "HCCL 收发", "urma": "URMA 双向", "reduce": "16 卡 AllReduce"}


def select_network(nodes, hosts, explicit):
    """Only infer an unambiguous, directly connected data subnet, never silently fall back to SSH."""
    choices = []
    for i, node in enumerate(nodes):
        matches = []
        for name, address, prefix in node["ips"]:
            iface = IPv4Interface(f"{address}/{prefix}")
            if not re.fullmatch(r"[\w.-]+", name) or iface.ip.is_loopback or iface.ip.is_link_local:
                continue
            if explicit:
                if str(iface.ip) != explicit[i]:
                    continue
            elif str(iface.ip) == hosts[i]["ip"] or name.startswith(
                ("docker", "veth", "br-", "virbr", "cni")
            ):
                continue
            matches.append((name, iface))
        choices.append(matches)
    pairs = [
        (a, b)
        for a in choices[0]
        for b in choices[1]
        if a[1].ip != b[1].ip and (explicit or (a[1].ip in b[1].network and b[1].ip in a[1].network))
    ]
    if not explicit and len(pairs) > 1:
        named = [p for p in pairs if all(name.startswith("data") for name, _ in p)]
        if len(named) == 1:
            pairs = named
    if len(pairs) != 1:
        raise ValueError("主机数据网不唯一或未找到，请用 --data-ips 明确两端地址。")
    for node, (name, iface) in zip(nodes, pairs[0]):
        node["interface"] = name
        node["source"] = str(iface.ip)
        node.pop("ips")
    ips = [IPv4Address(card["addr"]) for node in nodes for card in node["cards"]]
    if (
        len(ips) != 16
        or len(set(ips)) != 16
        or any(a.is_unspecified or a.is_multicast or a.is_loopback for a in ips)
    ):
        raise ValueError("16 个 NPU 地址缺失或重复。")


def execute(mode, hosts, monitor, chip, nodes=None):
    timeout = 480 if chip == "Ascend950PR" else 200
    if mode in ("ping", "inventory"):
        timeout = 55
    code = Path(__file__).with_name("pair_probe.py").read_text(encoding="utf8")
    active = mode not in ("ping", "inventory")
    with contextlib.ExitStack() as stack, ThreadPoolExecutor(2) as pool:
        clients = [stack.enter_context(targets.connection(monitor, h)) for h in hosts]

        def start(i):
            cfg = dict(mode=mode, node=i, chip=chip, timeout=timeout)
            setup = "ulimit -c 0\n"
            if nodes:
                cfg.update(nodes[i], other=nodes[1 - i]["cards"], dest=nodes[1 - i]["source"])
            if active:
                setup += (
                    "source /usr/local/Ascend/cann/set_env.sh >/dev/null || exit 41\n"
                    "export ASCEND_SLOG_PRINT_TO_STDOUT=1 ASCEND_GLOBAL_LOG_LEVEL=3 HCCL_CONNECT_TIMEOUT=60\n"
                    "export HCCL_SOCKET_IFNAME=" + shlex.quote(cfg["interface"]) + "\n"
                )
            cmd = (
                setup
                + "exec "
                + shlex.join(
                    [
                        "timeout",
                        "-k",
                        "6s",
                        str(timeout) + "s",
                        "python3",
                        "-B",
                        "-u",
                        "-c",
                        code,
                        json.dumps(cfg),
                    ]
                )
            )
            return clients[i].exec_command(
                "bash -c " + shlex.quote(cmd) + " 2>&1", timeout=timeout + 12
            )

        streams = list(pool.map(start, range(2)))

        def read(i, key):
            for line in streams[i][1]:
                tag, _, payload = line.strip().partition(" ")
                if tag == "PAIR_ERROR":
                    raise RuntimeError(f"{'AB'[i]} 端探针停止，{json.loads(payload)}")
                if tag == "PAIR_" + key:
                    return json.loads(payload)
            raise RuntimeError(f"{'AB'[i]} 端未返回 {key}，请检查 CANN、设备占用及链路。")

        def send(i, value):
            streams[i][0].write(value + "\n")
            streams[i][0].flush()

        try:
            if active:
                list(pool.map(lambda i: read(i, "LOCKED"), range(2)))
                for i in range(2):
                    send(i, "GO")
                if mode != "urma":
                    root = read(0, "ROOT")
                    read(1, "READY")
                    send(1, root)
                    del root
                    for i in (1, 0):
                        send(i, "BEGIN")
            result = list(pool.map(lambda i: read(i, "DONE"), range(2)))
            for _, stdout, _ in streams:
                stdout.read()
                if stdout.channel.recv_exit_status() != 0:
                    raise RuntimeError("探针退出状态异常。")
            return result
        finally:
            for stdin, _, _ in streams:
                stdin.close()


def validate(mode, raw):
    """Validate both peers. A link test cannot establish collective correctness."""
    if not isinstance(raw, list) or len(raw) != 2:
        raise ValueError("缺少一侧的结果。")
    if mode == "ping":
        if not all(row.get("host") is True and row.get("cards") == [True] * 8 for row in raw):
            raise ValueError("主机或同编号 NPU 双向 Ping 未全部通过。")
        return True
    if not all(len(row) == 8 for row in raw):
        raise ValueError("未收齐两端 8 张卡的结果。")
    if mode == "urma":
        if not all(
            report.positive(x) and report.positive(y) and math.isclose(x, y, rel_tol=0.01)
            for x, y in zip(*raw)
        ):
            raise ValueError("URMA 双向数据不完整或两端读数不一致。")
        return raw[0]
    reduce = mode == "reduce"
    size = (1 if reduce else 64) * 1024**2
    for rank, r in enumerate(raw[0] + raw[1]):
        if (
            r["rank"] != rank
            or r["ok"] is not True
            or r["first"] != (136 if reduce else (rank + 8) % 16 + 1)
            or r["elements"] != size // 4
            or r["bytes"] != size
            or r["iterations"] != (1 if reduce else 12)
        ):
            raise ValueError(f"Rank {rank} 数据或完整性校验失败。")
        if not reduce and (len(r["seconds"]) != 2 or not all(map(report.positive, r["seconds"]))):
            raise ValueError("HCCL 计时不完整。")
    if reduce:
        return True
    results = []
    for d in range(2):
        elapsed = [max(a["seconds"][d], b["seconds"][d]) for a, b in zip(*raw)]
        volume = size * 12 / 1e9
        results.append(dict(rates=[volume / dt for dt in elapsed], total=8 * volume / max(elapsed)))
    return results


def verified(stages, mode):
    try:
        entry = stages[mode]
        if datetime.fromisoformat(entry["at"]).tzinfo is None:
            return None
        return validate(mode, entry["raw"])
    except (KeyError, ValueError, TypeError, IndexError, AttributeError):
        return None


def run(state, hosts, monitor, args, path):
    reports = state["reports"]
    chip = reports[0]["chip"]

    def recheck():
        for host, previous in zip(hosts, reports):
            current = report.scan(host, monitor)
            report.check_idle(current)
            if report.fingerprint(previous) != report.fingerprint(current):
                raise RuntimeError("跨机阶段检测到拓扑变化，已停止。")

    recheck()
    nodes = execute("inventory", hosts, monitor, chip)
    select_network(nodes, hosts, args.data_ips)
    state["nodes"] = nodes
    for node, data in zip(nodes, reports):
        for addr, card in zip(node["cards"], data["cards"], strict=True):
            up = [p for p in (8, 9) if card["links"].get(f"1/{p}", {}).get("status") == "UP"]
            if not up or up != addr["active"]:
                raise RuntimeError("NPU 以太网未连通或端口状态发生变化。")
    stages = state["stages"]
    if args.resume and path.exists():
        previous = report.read(path)
        if previous.get("nodes") == nodes and list(
            map(report.fingerprint, previous["reports"])
        ) == list(map(report.fingerprint, reports)):
            stages.update(
                {
                    k: v
                    for k, v in previous["stages"].items()
                    if k in STAGES and verified(previous["stages"], k)
                }
            )
    stages.pop("ping", None)
    state["resumed"] = bool(stages)
    # Fresh reachability even when resuming a matching bandwidth checkpoint.
    for mode in STAGES:
        if mode != "ping" and verified(stages, mode):
            continue
        print("双机", NAMES[mode], flush=True)
        state["pending"] = mode
        try:
            for attempt in range(2):
                if mode != "ping":
                    recheck()
                try:
                    raw = execute(mode, hosts, monitor, chip, nodes)
                finally:
                    if mode != "ping":
                        time.sleep(4)
                        recheck()
                try:
                    validate(mode, raw)
                    break
                except ValueError:
                    # Never repeat a collective or ignore a failed payload comparison.
                    if (
                        attempt
                        or mode == "reduce"
                        or (
                            mode == "hccl"
                            and any(r.get("ok") is not True for side in raw for r in side)
                        )
                    ):
                        raise
                    print("读数不完整，复查后重测一次", NAMES[mode], flush=True)
            stages[mode] = {"raw": raw, "at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
            state.pop("pending", None)
            report.atomic_json(path, state)
        except (RuntimeError, ValueError, TimeoutError, OSError) as error:
            if mode == "reduce" and isinstance(error, ValueError) and "校验失败" in str(error):
                state["incorrect"] = True
            state["issue"] = (
                str(error)[:155] if isinstance(error, (ValueError, RuntimeError)) else "连接或采样超时"
            )
            state["failed"] = mode
            report.atomic_json(path, state)
            raise
    if not all(verified(stages, k) for k in STAGES):
        raise RuntimeError("双机结果不完整。")


def render(state, limits, path, offline=False):
    reports = [dict(d, results=report.report_rows(d), limits=limits) for d in state["reports"]]
    nodes = state.get("nodes") or [
        dict(cards=[dict(addr="未采集", port=None) for _ in range(8)]) for _ in reports
    ]
    stages = state["stages"]
    rates = verified(stages, "hccl")
    duplex = verified(stages, "urma")
    passed = verified(stages, "reduce")
    if passed:
        verdict = "通过（16/16 卡校验正确）"
    elif state.get("incorrect"):
        verdict = "失败（计算结果错误）"
    elif state.get("failed") == "reduce":
        verdict = "未完成"
    else:
        verdict = "未测试"
    summary = ("历史快照 · " if offline else "") + "双机 16 卡 AllReduce " + verdict
    if state.get("resumed") and not offline:
        summary = "含历史阶段 · " + summary
    if rates:
        summary += "。8 对同编号 NPU 跨机收发通过"
    if state.get("issue"):
        summary += "。" + NAMES.get(state.get("failed"), "检查") + "停止，" + state["issue"]
    times = [NAMES[k] + " " + stages[k]["at"][:19].replace("T", " ") for k in STAGES if k in stages]
    traffic = [
        dict(
            ha=f"{rates[0]['rates'][i]:.2f}" if rates else "—",
            hb=f"{rates[1]['rates'][i]:.2f}" if rates else "—",
            du=f"{duplex[i]:.2f}" if duplex else "—",
        )
        for i in range(8)
    ]
    payload = dict(
        nodes=nodes,
        reports=reports,
        summary=summary,
        times=times,
        traffic=traffic,
        totalA=f"{rates[0]['total']:.2f}" if rates else "—",
        totalB=f"{rates[1]['total']:.2f}" if rates else "—",
    )
    text = (report.ASSETS / "dual.html").read_text(encoding="utf8")
    marker = "/*PAIR_DATA*/null"
    if text.count(marker) != 1:
        raise RuntimeError("双机模板不完整。")
    encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False).replace("<", "\\u003c")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text.replace(marker, encoded), encoding="utf8")
    print(summary)
    print(path.resolve())
