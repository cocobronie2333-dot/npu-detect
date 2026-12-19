"""Sent via SSH stdin. No packages, kernel settings or persistent remote files."""
import datetime
import socket
import json
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import tempfile
import time


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def stamp():
    return datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")


def ports():
    tool = shutil.which("hikptool")
    if not tool:
        return []
    def query(what, *args):
        return subprocess.run([tool, "hccs", "-g", what, *args], check=True,
                              capture_output=True, text=True, timeout=5).stdout
    try:
        result = []
        chip = die = None
        for kind, value in re.findall(r"--(chip|die|hccs)([0-9]+)", query("topo")):
            if kind == "chip":
                chip, die = value, None
            elif kind == "die":
                die = value
            elif chip is not None and die is not None:
                args = ["-c", chip, "-d", die, "-p", value]
                values = query("fixed_attr", *args) + "\n" + query("dfx_info", *args)
                fields = re.findall(r"(?m)^(hccs_type|lane_mode|speed|enabled|link_fsm|cur_lane_num|"
                                    r"crc_err_cnt|retry_cnt|phy_reinit_cnt)\s+([\w.-]+)", values)
                result.append(dict(fields, chip=chip, die=die, port=value))
        return result
    except (OSError, subprocess.SubprocessError):
        return []


def verify():
    require(platform.machine() == "aarch64" and shutil.which("gcc"), "requires aarch64 and gcc")
    require(os.sched_getaffinity(0) == set(range(384)), "unsupported CPU affinity")
    system = Path("/sys/devices/system")
    require("kunpeng" in subprocess.check_output(["lscpu"], text=True).lower(), "unsupported CPU")
    for i in range(4):
        node = system / "node" / ("node%d" % i)
        require((node / "cpulist").read_text().strip() == "%d-%d" % (96*i,96*i+95), "NUMA layout changed")
        free = int(next(l.split()[3] for l in (node / "meminfo").read_text().splitlines() if "MemFree:" in l))
        require(free > 3600000, "insufficient free memory per node")
        cores = set()
        for cpu in range(96*i+2,96*i+96,4):
            path = system / "cpu" / ("cpu%d" % cpu) / "topology"
            require(int((path / "physical_package_id").read_text()) == i//2, "socket mapping mismatch")
            cores.add((path / "thread_siblings_list").read_text().strip())
        require(len(cores) == 24, "SMT siblings overlap")
    def usage():
        v = list(map(int, Path("/proc/stat").read_text().splitlines()[0].split()[1:9]))
        return sum(v), sum(v[3:5])
    a,b = usage()
    time.sleep(.6)
    c,d = usage()
    require(c>a and (d-b)/(c-a) > .75, "host busy")


def main(source, levels):
    # A local abstract socket excludes other instances and leaves no file.
    lock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    lock.bind("\0npu-bandwidth-hccs")
    verify()
    before = ports()
    with tempfile.TemporaryDirectory(prefix="cpu-interop-") as tmp:
        binary = tmp + "/read"
        subprocess.run(["gcc","-O3","-march=armv8-a","-pthread","-x","c","-","-o",binary],
                       input=source, text=True, timeout=20, check=True)
        for level in levels:
            verify()
            start = stamp()
            result = subprocess.run([binary,str(level)], text=True, timeout=55, check=True,
                                    stdout=subprocess.PIPE)
            print(json.dumps(dict(level=level, at=start, raw=result.stdout,
                                  before=before, after=ports(), end=stamp())), flush=True)
    lock.close()
