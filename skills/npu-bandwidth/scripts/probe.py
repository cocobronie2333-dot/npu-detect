import ctypes as C
import json
import os
import re
import subprocess as sp
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter as now

acl = C.CDLL("/usr/local/Ascend/cann/lib64/libascendcl.so")
P = C.c_void_p


def guard(full=False):
    # Sample outside timing windows. Never override a new fault or a changed warning.
    spec = os.environ.get("NPU_BW_VOLTAGE_CHECK")
    if not spec:
        return
    expected = json.loads(spec)
    def query(*args):
        return sp.check_output(["npu-smi", "info", *args], text=True, timeout=12)
    status = query()
    seen = set()
    for line in status.splitlines():
        parts = [s.strip() for s in line.split("|")]
        if len(parts) < 6 or not parts[1].isdigit() or parts[2] != "Ascend950PR":
            continue
        i = int(parts[1])
        if i not in range(8) or parts[3] != ("Warning" if expected[i] else "OK"):
            raise RuntimeError("NPU health changed during diagnosis")
        fields = " ".join(parts[4:]).split()
        if len(fields) < 2 or not 0 < float(fields[1]) < 70:
            raise RuntimeError("diagnostic temperature stop on NPU %d" % i)
        seen.add(i)
    if len(seen) != 8:
        raise RuntimeError("missing diagnostic telemetry")
    if full:
        for i, codes in enumerate(expected):
            raw = query("-t","health","-i",str(i))
            match = re.search(r"Error Code\s*:\s*([^\r\n]+)", raw)
            if (not match or sorted(match[1].upper().split()) != (sorted(codes) or ["NA"])
                    or raw.count("VOLTAGE data conversion failure") != len(codes)):
                raise RuntimeError("diagnostic fault codes changed on NPU %d" % i)
            events = query("-t","current-fault-event","-i",str(i))
            if not re.search(r"(?m)^\s*Fault Event Count\s*:\s*0\s*$", events):
                raise RuntimeError("active or unknown fault events on NPU %d" % i)


def run(name, *args):
    rc = getattr(acl, "acl" + name)(*args)
    if rc:
        raise RuntimeError((name, rc))


def npu(i):
    os.sched_setaffinity(0, affinity[i])
    run("rtSetDevice", i)


mode = sys.argv[1]
sz = 64 * 1024 * 1024
n = 4
N = 1024**3 if mode == "mesh" else n * sz
H = 4096 if mode == "mesh" else n * sz
ids = list(range(8))
# Query affinity on this host. The logical core numbering varies between machines.
affinity = {}
for line in sp.check_output(["npu-smi", "info", "-t", "topo"], text=True).splitlines():
    fields = line.split()
    if (
        len(fields) == 10
        and re.fullmatch(r"NPU[0-7]", fields[0])
        and re.fullmatch("[0-9,-]+", fields[-1])
    ):
        cpus = set()
        for part in fields[-1].split(","):
            ends = list(map(int, part.split("-")))
            cpus.update(range(ends[0], ends[-1] + 1))
        affinity[int(fields[0][3:])] = cpus & os.sched_getaffinity(0)
if len(affinity) != 8 or not all(affinity.values()):
    raise RuntimeError("missing affinity")
buf = {}
streams = {}
host = {}
peers = set()


def setup(ids):
    run("Init", None)
    for i in ids:
        npu(i)
        buf[i] = P()
        host[i] = P()
        run("rtMalloc", C.byref(buf[i]), N, 0)
        run("rtMallocHost", C.byref(host[i]), H)
        C.memset(host[i], 17 + i, H)
        run("rtMemset", buf[i], N, 17 + i, N)
        streams[i] = [P() for _ in range(n)]
        for s in streams[i]:
            run("rtCreateStream", C.byref(s))


def enable(a, b):
    for i, j in [(a, b), (b, a)]:
        if (i, j) in peers:
            continue
        npu(i)
        r = C.c_int()
        run("rtDeviceCanAccessPeer", C.byref(r), i, j)
        if not r.value:
            raise RuntimeError(("NoPeer", i, j))
        run("rtDeviceEnablePeerAccess", j, 0)
        peers.add((i, j))


def clear():
    for i, j in peers:
        npu(i)
        run("rtDeviceDisablePeerAccess", j)
    for i in streams:
        npu(i)
        for s in streams[i]:
            run("rtDestroyStream", s)
        run("rtFreeHost", host[i])
        run("rtFree", buf[i])
    run("Finalize")


def rate(port):
    i, d, p = port
    r = sp.run(
        [
            "hccn_tool",
            "-g",
            "-peak_bw",
            "-i",
            str(i),
            "-u",
            str(d),
            "-p",
            str(p),
            "-time",
            "200",
        ],
        capture_output=True,
        text=True,
        timeout=5,
    )
    vals = re.findall(r"Bandwidth (TX|RX):\s*([\d.]+) MB/sec", r.stdout)
    return ["%d:%d/%d" % port, {k: float(v) for k, v in vals}]


def pump(i, d, stop):
    npu(i)
    src, dst, kind = (
        (host[i], buf[i], 1)
        if d == "H2D"
        else (buf[i], host[i], 2)
        if d == "D2H"
        else (buf[i], buf[d], 3)
    )
    args = [
        (P(dst.value + k * sz), sz, P(src.value + k * sz), sz, kind, s)
        for k, s in enumerate(streams[i])
    ]
    while not stop.is_set():
        for _ in range(4):
            for a in args:
                run("rtMemcpyAsync", *a)
        for s in streams[i]:
            run("rtSynchronizeStream", s)


def peak(i, d, ports):
    stop = threading.Event()
    with ThreadPoolExecutor(max_workers=3) as pool:
        f = pool.submit(pump, i, d, stop)
        try:
            time.sleep(0.20)
            readings = [dict(pool.map(rate, ports)) for _ in range(2)]
            if f.done():
                f.result()
                raise RuntimeError("transfer stopped")
        finally:
            stop.set()
        f.result()
    print(
        "BENCH",
        json.dumps(dict(t=time.time(), flows=[[i, d]], readings=readings)),
        flush=True,
    )


def trial(mode, trial_id):
    jobs = [(i, mode) for i in ids]
    timing = []
    gate = threading.Barrier(len(jobs), action=lambda: timing.append(now()), timeout=15)

    def job(i, d):
        npu(i)
        ss = streams[i]
        args = []
        for k in range(4):
            h = host[i].value + sz * k
            p = buf[i].value + sz * k
            src, dst, kind = (h, p, 1) if d == "H2D" else (p, h, 2)
            args.append((P(dst), sz, P(src), sz, kind, ss[k]))

        def batch():
            for _ in range(4):
                for a in args:
                    run("rtMemcpyAsync", *a)
            for a in args:
                run("rtSynchronizeStream", a[-1])

        for x in range(3):
            batch()
        gate.wait()
        start = now()
        loops = 0
        while now() < timing[0] + 1.5:
            batch()
            loops += 1
        end = now()
        return [
            i,
            d,
            loops * len(args) * 4 * sz,
            round((start - timing[0]) * 1e3, 4),
            round(end - timing[0], 7),
        ]

    with ThreadPoolExecutor(max_workers=len(jobs)) as pool:
        tasks = [pool.submit(job, *j) for j in jobs]
        out = [f.result() for f in tasks]
    print(
        "BENCH",
        json.dumps(
            dict(
                t=time.time(),
                mode=mode,
                iteration=trial_id,
                seconds=max(x[-1] for x in out),
                transfers=out,
            ),
            separators=(",", ":"),
        ),
        flush=True,
    )


if mode == "mesh":
    hc = C.CDLL("/usr/local/Ascend/cann/lib64/libhcomm.so", mode=C.RTLD_GLOBAL)
    h = C.CDLL("/usr/local/Ascend/cann/lib64/libhccl.so")
comms = (P * 8)()
devs = (C.c_int * 8)(*ids)


def ck(r):
    if r:
        raise RuntimeError("HCCL %s" % r)


def alltoall():
    npu(0)
    if os.environ.get("NPU_BW_VOLTAGE_CHECK"):
        # Use the rank-based API for degraded PR runs. Preserve logical NPU = rank.
        root = C.create_string_buffer(4108)
        ck(hc.HcclGetRootInfo(root))
        def init_rank(rank):
            npu(rank)
            comm = P()
            ck(hc.HcclCommInitRootInfo(8, root, rank, C.byref(comm)))
            comms[rank] = comm.value
        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(init_rank, ids))
    else:
        ck(hc.HcclCommInitAll(8, devs, comms))
    print("COMM READY", flush=True)
    try:
        for i in ids:
            npu(i)
            run("rtMemset", buf[i], N, 17 + i, N // 2)
            run("rtMemset", P(buf[i].value + N // 2), N // 2, 0, N // 2)
        for size in [64 * 1024 * 1024]:

            def trial2(num, count):
                timing = []
                gate = threading.Barrier(
                    8, action=lambda: timing.append(now()), timeout=25
                )

                def worker(i):
                    npu(i)
                    s = streams[i][0]
                    a = (
                        buf[i],
                        C.c_uint64(size),
                        0,
                        P(buf[i].value + N // 2),
                        C.c_uint64(size),
                        0,
                        P(comms[i]),
                        s,
                    )
                    gate.wait()
                    t = now()
                    for k in range(count):
                        ck(h.HcclAlltoAll(*a))
                        if k % 32 == 31:
                            run("rtSynchronizeStream", s)
                    run("rtSynchronizeStream", s)
                    end = now()
                    return [
                        i,
                        "alltoall",
                        count * size * 7,
                        round((t - timing[0]) * 1000, 4),
                        round(end - timing[0], 7),
                    ]

                with ThreadPoolExecutor(max_workers=8) as pool:
                    out = list(pool.map(worker, ids))
                if num:
                    print(
                        "BENCH",
                        json.dumps(
                            dict(
                                t=time.time(),
                                mode="all" + str(size // 1048576),
                                iteration=num,
                                seconds=max(x[-1] for x in out),
                                transfers=out,
                            ),
                            separators=(",", ":"),
                        ),
                        flush=True,
                    )

            trial2(0, 6)
            for num in range(1, 4):
                guard()
                trial2(num, 384)
            for j in ids:
                npu(j)
                for i in ids:
                    val = C.create_string_buffer(64)
                    run("rtMemcpy", val, 64, P(buf[j].value + N // 2 + i * size), 64, 2)
                    assert val.raw == bytes([17 + i]) * 64, (j, i)
            print("VERIFIED", size, flush=True)
    finally:

        def destroy(i):
            npu(i)
            ck(hc.HcclCommDestroy(P(comms[i])))

        with ThreadPoolExecutor(max_workers=8) as pool:
            list(pool.map(destroy, ids))


guard(True)
try:
    setup(ids[::-1] if mode=="numa" and sys.argv[2]=="intervention" else ids)
    guard()
    if mode == "numa":
        numa_work(sys.argv[2])
    elif mode == "mesh":
        alltoall()
    elif mode == "host":
        for d in ["H2D", "D2H"]:
            for i in ids:
                guard()
                peak(i, d, [(i, 0, 0), (i, 1, 0)])
            for k in range(1, 4):
                guard()
                trial(d, k)
    elif mode == "ports":
        for i, p, j, q in json.loads(sys.argv[2]):
            enable(i, j)
            for x, y in ((i, j), (j, i)):
                peak(x, y, [(i, 1, p), (j, 1, q)])
    else:
        raise ValueError(mode)
finally:
    clear()
guard(True)
