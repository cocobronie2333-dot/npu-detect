"""Uncore path probe, prepended to numa_work.py on the verified A5 layout."""
import ctypes as C
import os
import re
import struct
import subprocess as sp
import json
import sys
import time
from pathlib import Path

FLOW = ("ingress_flow_sum", "egress_flow_sum", "ingress_buf_full", "egress_buf_full")
FAIL = ("cw_ingress_fail", "cc_ingress_fail", "cw_egress_fail", "cc_egress_fail")
RING = ("cw_main_flow_sum", "cc_main_flow_sum", "cw_ingress_fail", "cc_ingress_fail")
BA_KEYS = ["dfx_rxdma_wr_req_cnt", "dfx_amb0_wr_cnt", "dfx_amb1_wr_cnt"]
for _i in range(2):
    BA_KEYS.extend([f"dfx_amb{_i}_curr_ava_wr_latency", f"amb{_i}_aw_bkpr",
                    f"amb{_i}_wdata_bkpr", f"amb{_i}_awack_bkpr"])


def path_plan(suite):
    full = "01234567"
    yield "quiet", full, "fixed", "33331111"
    if suite == "path":
        yield "quiet0","0","fixed","33331111"
        for i in full:
            yield "one"+i, i, "fixed", "33331111"
    for group in ("012", "0123", "456", "4567", "0145", full):
        yield "src"+group, group, "fixed", "33331111"
    for name in ("cap3", "cap7", "cap37", "cap15", "cap04", "recover"):
        yield name, full, "fixed", "33331111"
    for group, dest in [("0124","3"), ("4560","1")]:
        yield "swap"+dest, group, "fixed", dest*8
    yield "split", full, "fixed", "22330011"
    yield "end", full, "fixed", "33331111"
    if suite=="path":
        for bank in ("ring","fail","request"):
            for group in ("012456",full):
                yield bank+"_"+group, group, "fixed", "33331111"


def check_allocations():
    """Compare only exposed allocation fields. No configuration or register writes."""
    def compare(commands, drop, keep):
        groups=[]
        counts=[]
        for command in commands:
            try:
                text=sp.check_output(command,text=True,stderr=sp.DEVNULL,timeout=4)
            except (OSError,sp.SubprocessError):
                return {"same":None,"reason":"query failed"}
            fields=sorted(line.strip() for line in text.splitlines() if ":" in line
                          and not line.startswith(drop) and keep in line)
            if not fields or "ERROR" in text:
                return {"same":None,"reason":"no fields"}
            counts.append(len(fields))
            groups.append(fields)
        return {"same":all(g==groups[0] for g in groups),"counts":counts}
    qos=compare([["/usr/bin/ubctl","-c",str(c),"-d","1","-p",str(p),"-m","qos"]
                 for c in (1,0) for p in range(8)],"port_id","")
    credit=compare([["hccn_tool","-g","-credit","-i",str(i),"-u","0","-p","0"]
                    for i in range(8)],"ERROR","alloc")
    return {"qos":qos,"credit":credit}


class PathPMU:
    def __init__(self, suite):
        if suite=="path":
            emit(type="allocations",**check_allocations())
        self.bank=suite
        self.fds, self.labels = [], []
        self.libc = C.CDLL(None, use_errno=True)
        base = Path("/sys/bus/event_source/devices")
        self.ba = [(c,p) for c in (1,0) for p in range(0,8,2)]
        self.err = []
        self.samples = []
        events = dict(path=FLOW, ring=RING, fail=FAIL, request=FLOW)[suite]
        for pattern, names, channel in [
                ("hisi_scl*_noc*_*", events, 2 if suite=="request" else 7),
                ("hisi_sccl*_hha*", ("rx_ops_num","hha_retry"), 0),
                ("hisi_sicl*_cpa*", ("cpa_p0_wr_dat","cpa_p1_wr_dat"), 0)]:
            for dev in sorted(base.glob(pattern)):
                try:
                    cpu = int((dev/"cpumask").read_text().strip())
                    if channel and (dev/"format/ch").read_text().strip() != "config1:0-2":
                        raise ValueError("NoC channel")
                    for event in names:
                        self.add(dev, cpu, event, channel)
                except (OSError,ValueError) as exc:
                    self.err.append([dev.name,str(exc)[:80]])
        if not any("_noc" in k for k in self.labels):
            self.close()
            raise RuntimeError("NoC PMU unavailable")
        if not os.access("/usr/bin/ubctl",os.X_OK):
            self.ba = []
            self.err.append(["BA","missing ubctl"])
        self.helper=None
        if self.ba:
            # Never spawn a command inside an ACL submit thread or its CPU mask.
            self.helper=sp.Popen([sys.executable,"-B","-u","-c",BA_HELPER],
                                 text=True,stdin=sp.PIPE,stdout=sp.PIPE)
            self.helper.stdin.write(json.dumps([self.ba,BA_KEYS])+"\n")
            self.helper.stdin.flush()
            if self.helper.stdout.readline().strip()!="ready":
                raise RuntimeError("BA helper unavailable")
        self.sample=True
        emit(type="path_setup",bank=suite, labels=self.labels, channel=2 if suite=="request" else 7,
             ba=self.ba, keys=BA_KEYS, issues=self.err)

    def add(self,dev,cpu,event,channel):
        t=int((dev/"type").read_text())
        code=int((dev/"events"/event).read_text().split("=")[1],0)
        attr=C.create_string_buffer(120)
        struct.pack_into("IIQQQQ",attr,0,t,120,code,0,0,3)
        struct.pack_into("Q",attr,56,channel)
        fd=self.libc.syscall(241,C.byref(attr),-1,cpu,-1,8)
        if fd<0:
            raise OSError(C.get_errno(),"perf_event_open")
        self.fds.append(fd)
        self.labels.append(dev.name+"/"+event)

    def read(self):
        return [struct.unpack("QQQ",os.read(fd,24)) for fd in self.fds]

    def start(self,seconds):
        self.samples=[]
        self.issue=None
        if self.helper and self.sample:
            self.helper.stdin.write(json.dumps([time.perf_counter(),seconds])+"\n")
            self.helper.stdin.flush()

    def finish(self,initial):
        after=self.read()
        delta=[v-x if r>z and r-z>=0.99*(e-y) and v>=x else None
               for (v,e,r),(x,y,z) in zip(after,initial)]
        if self.helper and self.sample:
            self.samples,self.issue=json.loads(self.helper.stdout.readline())
        return dict(bank=self.bank,events=delta,ba=self.samples,issue=self.issue)

    def close(self):
        if getattr(self,"helper",None):
            self.helper.stdin.close()
            self.helper.wait(timeout=5)
        for fd in self.fds:
            os.close(fd)
        self.fds=[]

BA_HELPER = r'''def read_ba(ports):
    rows=[]
    for chip,port in ports:
        raw=sp.check_output(["/usr/bin/ubctl","-c",str(chip),"-d","1","-m","ba",
                             "-f","pkt_stats","-p",str(port)],timeout=2,text=True,
                            stderr=sp.DEVNULL)
        fields=dict(re.findall(r"(?m)^(\w+):\s*(0x[0-9a-fA-F]+)\s*$",raw))
        if int(fields["port_id"],16)!=port:
            raise ValueError("port mismatch")
        rows.append([int(fields[k],16) for k in BA_KEYS])
    return rows


import os,time,json,re,sys,subprocess as sp
ports,BA_KEYS=json.loads(sys.stdin.readline())
os.sched_setaffinity(0,{100})
print("ready")
for request in sys.stdin:
    start,seconds=json.loads(request)
    samples=[]
    issue=None
    try:
        while time.perf_counter()-start<seconds-0.06:
            time.sleep(0.02)
            values=read_ba(ports)
            offset=time.perf_counter()-start
            if offset<seconds:
                samples.append([offset,values])
    except (OSError,ValueError,sp.SubprocessError,KeyError) as exc:
        issue=type(exc).__name__
    print(json.dumps([samples,issue]))
'''
