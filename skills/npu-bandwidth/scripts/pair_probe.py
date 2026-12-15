"""Ephemeral Atlas 850E probe. Launched by pair.py over an authenticated SSH channel."""

import base64
import concurrent.futures as cf
import ctypes as ct
import json
import os
import re
import stat
import struct
import subprocess as sp
import sys
import threading
import time
from ipaddress import IPv4Address

WIDTH = 8
WORLD = 2 * WIDTH
MIB = 1 << 20
ROOT_SIZE = 4108  # HCCL_ROOT_INFO_BYTES in the supported CANN headers
INT32 = 2
SUM = 0
REPEAT = 12
BYTES = 64 * MIB


def signal(tag, payload):
    print("PAIR_" + tag, json.dumps(payload), flush=True)


def run(*args, timeout=18):
    return sp.check_output(args, stderr=sp.STDOUT, text=True, timeout=timeout)


def parallel(fn):
    with cf.ThreadPoolExecutor(WIDTH) as pool:
        return list(pool.map(fn, range(WIDTH)))


def inventory(i):
    info = run("hccn_tool", "-g", "-dev_info", "-i", str(i))
    bonds = re.findall(r"\|\s*(bond\d+)\s*\|\s*([\d.]+)\s*\|([^\n]*)", info)
    valid = [(ip, rest) for _, ip, rest in bonds if ip != "0.0.0.0"]
    if len(valid) != 1:
        raise ValueError("NPU IPv4 不唯一或缺失")
    ip, rest = valid[0]
    active = [
        int(port)
        for port in re.findall(r"\|\s*1\s*\|\s*([89])\s*\|\s*\d+\s*\|\s*ETH\s*\|\s*UP\s*\|", info)
    ]
    members = re.findall(r"\beth(c\d+d\d+e\d+)\b", rest)
    device = "udma" + members[0] if len(members) == 1 else None
    return dict(
        addr=str(IPv4Address(ip)),
        port=f"1/{active[0]}" if len(active) == 1 else None,
        active=sorted(active),
        device=device,
    )


def verify(chip):
    info = run("npu-smi", "info")
    if sorted(re.findall(r"No running processes found in NPU (\d+)", info)) != list("01234567"):
        raise RuntimeError("NPU 有占用")
    if len(re.findall(r"\|\s*" + re.escape(chip) + r"\s*\|\s*OK\s*\|", info)) != WIDTH:
        raise RuntimeError("设备型号或健康状态变化")
    usage = re.findall(r"\|\s*NA\s*\|\s*(\d+)\s+\d+\s*/\s*\d+\s+(\d+)\s*/\s*(\d+)\s*\|", info)
    if len(usage) != WIDTH or any(int(u) or int(b) * 10 > int(t) for u, b, t in usage):
        raise RuntimeError("设备负载或显存不满足要求")


def lock_devices():
    import fcntl  # This part runs on the Linux NPU host.

    locks = []
    for i in range(WIDTH):
        fd = os.open(f"/tmp/ascend-npu-{i}.lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError("设备锁异常")
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        locks.append(fd)
    return locks


def connectivity(cfg):
    def ping(i):
        result = run(
            "hccn_tool",
            "-t",
            "-ping",
            "-i",
            str(i),
            "-src_address",
            cfg["cards"][i]["addr"],
            "-dst_address",
            cfg["other"][i]["addr"],
            "-pkt",
            "64",
        )
        return bool(re.search(r"3 packets transmitted,\s*3 received", result))

    host = sp.run(
        ["ping", "-I", cfg["source"], "-c", "3", "-W", "2", cfg["dest"]],
        stdout=sp.DEVNULL,
        stderr=sp.DEVNULL,
        timeout=12,
        check=False,
    )
    return dict(host=host.returncode == 0, cards=parallel(ping))


def urma(cfg):
    def transfer(i):
        own = cfg["cards"][i]
        remote = cfg["other"][i]["addr"]
        if not own["device"]:
            raise ValueError("未识别 URMA 设备")
        args = [
            "hccn_tool",
            "-t",
            "-urma_perftest",
            "-i",
            str(i),
            "-d",
            own["device"],
            "-type",
            "write_bw",
            "-B",
            "--tp_aware",
            "--tp_reuse",
            "-D",
            "6",
            "-s",
            "65536",
            "-P",
            str(21700 + i),
            "--eid_idx",
            "0",
            "--sip",
            own["addr"],
            "--dip",
            remote,
        ]
        if cfg["node"]:
            args.extend(["-S", remote])
        raw = run(*args, timeout=65)
        # Only accept the tool's MiB/s format. Both endpoints report the same duplex sum.
        if not re.search(r"MiB/s|MiB/sec", raw, re.I):
            raise ValueError("URMA 吞吐单位无法确认")
        rows = re.findall(r"(?m)^\s*65536\s+\d+\s+[\d.]+\s+([\d.]+)\s+[\d.]+\s*$", raw)
        if len(rows) != 1:
            raise ValueError("URMA 结果不完整")
        return float(rows[0]) * MIB / 1e9

    if cfg["node"]:
        time.sleep(2)
    return parallel(transfer)


def call(fn, *args):
    rc = fn(*args)
    if rc:
        raise RuntimeError(f"{fn.__name__} rc={rc}")


def hccl(cfg):
    node = cfg["node"]
    acl = ct.CDLL("libascendcl.so", mode=ct.RTLD_GLOBAL)
    comm_lib = ct.CDLL("libhcomm.so", mode=ct.RTLD_GLOBAL)
    lib = ct.CDLL("libhccl.so")
    call(acl.aclInit, None)
    call(acl.aclrtSetDevice, 0)
    root = ct.create_string_buffer(ROOT_SIZE)
    if node == 0:
        call(comm_lib.HcclGetRootInfo, root)
        signal("ROOT", base64.b64encode(root.raw).decode("ascii"))
    else:
        signal("READY", node)
        info = base64.b64decode(input().strip(), validate=True)
        if len(info) != ROOT_SIZE:
            raise ValueError("HCCL root info 长度不符")
        root.raw = info
    if input().strip() != "BEGIN":
        raise RuntimeError("取消")
    gate = threading.Barrier(WIDTH, timeout=cfg["timeout"])
    reducing = cfg["mode"] == "reduce"
    size = MIB if reducing else BYTES
    count = ct.c_uint64(size // 4)

    def rank_test(i):
        rank = node * WIDTH + i
        peer = (1 - node) * WIDTH + i
        call(acl.aclrtSetDevice, i)
        comm, stream, send, recv = [ct.c_void_p() for _ in range(4)]
        call(acl.aclrtCreateStream, ct.byref(stream))
        for buf in (send, recv):
            call(acl.aclrtMalloc, ct.byref(buf), ct.c_size_t(size), 0)
        payload = struct.pack("i", rank + 1) * (size // 4)
        call(acl.aclrtMemcpy, send, size, ct.c_char_p(payload), size, 1)
        call(acl.aclrtMemset, recv, size, 0, size)
        gate.wait()
        call(comm_lib.HcclCommInitRootInfo, WORLD, root, rank, ct.byref(comm))
        gate.wait()
        if i == 0:
            signal("INIT", node)
        if reducing:
            call(lib.HcclAllReduce, send, recv, count, INT32, SUM, comm, stream)
            call(acl.aclrtSynchronizeStream, stream)
            expected = WORLD * (WORLD + 1) // 2
            elapsed = []
        else:
            expected = peer + 1
            elapsed = []
            for sender in (0, 1):
                op, buf = (lib.HcclSend, send) if node == sender else (lib.HcclRecv, recv)
                call(op, buf, count, INT32, peer, comm, stream)
                call(acl.aclrtSynchronizeStream, stream)
                gate.wait()
                start = time.perf_counter()
                for _ in range(REPEAT):
                    call(op, buf, count, INT32, peer, comm, stream)
                call(acl.aclrtSynchronizeStream, stream)
                elapsed.append(time.perf_counter() - start)
                gate.wait()
        out = ct.create_string_buffer(size)
        call(acl.aclrtMemcpy, out, size, recv, size, 2)
        ok = out.raw == struct.pack("i", expected) * (size // 4)
        gate.wait()
        call(comm_lib.HcclCommDestroy, comm)
        for buf in (send, recv):
            call(acl.aclrtFree, buf)
        call(acl.aclrtDestroyStream, stream)
        return dict(
            rank=rank,
            ok=ok,
            first=struct.unpack_from("i", out)[0],
            elements=size // 4,
            seconds=elapsed,
            bytes=size,
            iterations=1 if reducing else REPEAT,
        )

    def safe(i):
        try:
            return rank_test(i)
        except Exception:
            gate.abort()
            raise

    results = parallel(safe)
    call(acl.aclFinalize)
    return results


def main(cfg):
    if cfg["mode"] == "inventory":
        addresses = json.loads(run("ip", "-j", "-4", "address", "show", "up"))
        ips = [
            (n["ifname"], a["local"], a["prefixlen"])
            for n in addresses
            for a in n["addr_info"]
            if a["scope"] == "global"
        ]
        signal("DONE", dict(ips=ips, cards=parallel(inventory)))
        return
    if cfg["mode"] == "ping":
        signal("DONE", connectivity(cfg))
        return
    locks = lock_devices()
    verify(cfg["chip"])
    if parallel(inventory) != cfg["cards"]:
        raise RuntimeError("NPU 地址或以太网状态已改变")
    signal("LOCKED", cfg["node"])
    if input().strip() != "GO":
        raise RuntimeError("取消")
    verify(cfg["chip"])
    result = urma(cfg) if cfg["mode"] == "urma" else hccl(cfg)
    signal("DONE", result)
    for fd in locks:
        os.close(fd)


if __name__ == "__main__":
    try:
        main(json.loads(sys.argv[1]))
    except Exception as exc:
        signal(
            "ERROR", str(exc)[:130] if type(exc) in (RuntimeError, ValueError) else type(exc).__name__
        )
        sys.exit(1)
