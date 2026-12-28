"""Remote D2H controls, prepended to probe.py by numa_d2h.py."""
import collections
import mmap
import platform
import struct
from pathlib import Path


def plans(suite):
    # cpu set: driver affinity, one dedicated core/card, sibling die, other socket.
    full="01234567"
    if suite in ("path","ring","fail","request"):
        from_path = globals().get("path_plan")
        if from_path is None:
            from path_pmu import path_plan as from_path
        yield from from_path(suite)
        return
    if suite=="intervention":
        yield "rev_init",full,"auto","acl"
        for name in ("ctrl_pre","cap3","cap7","cap2","cap6","cap37","pace","ctrl_post"):
            yield name,full,"fixed","33331111"
        # Keep destination and the three local writers fixed. Swap only the fourth source.
        for name,group,target in [("local3","0123","3"),("other3","0124","3"),
                                  ("local1","4567","1"),("other1","4560","1")]:
            yield name,group,"fixed",target*8
        yield "ctrl_end",full,"fixed","33331111"
        return
    yield "baseline",full,"auto","acl"
    if suite in ("groups","full"):
        for group in ("0","4","2","6","04","26","01","45","02","46","03","47",
                      "012","456","023","467","0123","4567","0145","2367","0246","1357"):
            yield "cards"+group,group,"auto","acl"
        yield "reverse",full[::-1],"auto","acl"
        for cpu in ("fixed","sibling","remote"):
            yield "cpu_"+cpu,full,cpu,"acl"
    if suite in ("placement","full"):
        for name, nodes in [("near","33331111"),("sibling","22220000"),
                            ("first","23330111"),("split","22330011"),
                            ("inverse","33221100"),("stripe","23230101"),
                            ("remote","11113333"),("near_again","33331111")]:
            yield name,full,"fixed",nodes
        yield "split_again",full,"fixed","22330011"
        yield "split_cpu",full,"sibling","22330011"
    yield "baseline_end",full,"auto","acl"


def emit(**item):
    print("LAB "+json.dumps(dict(item,at=time.time()),separators=(",",":")),flush=True)


class Counters:
    """System-wide deltas. No conversion from device events to physical bytes."""
    def __init__(self):
        self.fds=[]
        try:
            if platform.machine()!="aarch64":
                return
            libc=C.CDLL(None,use_errno=True)
            base=Path("/sys/bus/event_source/devices")
            for dev in sorted(base.glob("hisi_sccl*_ddrc*_*")):
                root=int((dev/"cpumask").read_text().strip())
                self.add(libc,dev,root,"flux_wr",root//96)
            if collections.Counter(k for k,f in self.fds)!={i:12 for i in range(4)}:
                raise ValueError("DDRC topology")
            for k,name in enumerate(("hisi_sicl2_pa1","hisi_sicl10_pa0")):
                for j in range(4):
                    self.add(libc,base/name,192*k,"pa_rx_data_link"+str(j),k+4)
        except (ValueError,OSError) as err:
            emit(type="counter_issue",reason=str(err)[:100])
            self.close()

    def add(self,libc,dev,cpu,event,group):
        t=int((dev/"type").read_text())
        val=int((dev/"events"/event).read_text().split("=")[1],0)
        attr=C.create_string_buffer(120)
        struct.pack_into("IIQQQQ",attr,0,t,120,val,0,0,3)
        fd=libc.syscall(241,C.byref(attr),-1,cpu,-1,8)
        if fd<0:
            raise OSError(C.get_errno(),"counter")
        self.fds.append((group,fd))

    def read(self):
        return [struct.unpack("QQQ",os.read(fd,24)) for _,fd in self.fds]

    def diff(self,start):
        if not start:return None
        sums=[0]*6
        for (k,_),(v,e,r),(old,a,b) in zip(self.fds,self.read(),start):
            if r-b<=0 or r-b<0.99*(e-a) or v<old:
                return None
            sums[k]+=v-old
        return sums

    def close(self):
        for k,fd in self.fds:os.close(fd)
        self.fds=[]


def page_counts(ptr):
    page=os.sysconf("SC_PAGESIZE")
    lib=C.CDLL("libnuma.so.1",use_errno=True)
    counts=collections.Counter()
    for off in range(0,H,page*4096):
        length=min(4096,(H-off)//page)
        pages=(P*length)(*(ptr.value+off+k*page for k in range(length)))
        state=(C.c_int*length)()
        if lib.move_pages(0,length,pages,None,state,0):
            raise OSError(C.get_errno(),"move_pages query")
        counts.update(state)
    return dict(counts)


def register(i,node):
    npu(i)
    mm=mmap.mmap(-1,H,flags=mmap.MAP_PRIVATE|mmap.MAP_ANONYMOUS)
    p=P(C.addressof(C.c_char.from_buffer(mm)))
    mask=C.c_ulong(1<<node)
    lib=C.CDLL("libnuma.so.1",use_errno=True)
    if lib.mbind(p,C.c_ulong(H),2,C.byref(mask),64,0):
        raise OSError(C.get_errno(),"mbind")
    C.memset(p,0,H)
    run("rtHostRegisterV2",p,C.c_uint64(H),0x10000000)
    return p,mm


def cpu_mask(i,cpu):
    if cpu=="auto":return affinity[i]
    node=3 if i<4 else 1
    node^={"fixed":0,"sibling":1,"remote":2}[cpu]
    return {node*96+8+4*(i%4)}


def limits_for(name):
    # Software pacing only for the issuing threads. No device settings are changed.
    if name=="pace":return {i:40 for i in range(8)}
    if name.startswith("cap"):return {int(i):16 for i in name[3:]}
    return {}


def run_window(group,cpu,pointers,seconds,pmu,limits,path=None):
    window=[]
    def begin():
        if path:
            start=path.read()
        window.extend([pmu.read(),now()])
        if path:
            window.append(start)
            path.start(seconds)
    gate=threading.Barrier(len(group),action=begin,timeout=20)
    def worker(i):
        npu(i)
        mask=cpu_mask(i,cpu)
        os.sched_setaffinity(0,mask)
        if os.sched_getaffinity(0)!=mask:
            raise RuntimeError("affinity mismatch")
        args=[(P(pointers[i].value+sz*k),sz,P(buf[i].value+sz*k),sz,2,streams[i][k]) for k in range(n)]
        def batch():
            for _ in range(4):
                for a in args:run("rtMemcpyAsync",*a)
            for a in args:run("rtSynchronizeStream",a[-1])
        for _ in range(3):batch()
        # Invalidate both sampled ends after warmup, outside the timing window.
        for k in range(n):
            for spot in (0,sz-64):
                C.memset(pointers[i].value+sz*k+spot,0,64)
        gate.wait()
        t=now()
        loops=0
        while now()<window[1]+seconds:
            batch()
            loops+=1
            if i in limits:
                end=min(window[1]+seconds,window[1]+loops*4*n*sz/(limits[i]*1e9))
                delay=end-now()
                if delay>0:time.sleep(delay)
        return [i,loops*4*n*sz,(t-window[1])*1000,now()-window[1]]
    with ThreadPoolExecutor(max_workers=len(group)) as pool:
        done=sorted(pool.map(worker,group))
        counters=pmu.diff(window[0])
        extra={"path":path.finish(window[2])} if path else {}
    wall=max(x[3] for x in done)
    if min(x[1] for x in done)<=0 or max(x[2] for x in done)>50:
        raise RuntimeError("incomplete concurrent window")
    for i in group:
        for k in range(4):
            for spot in (0,sz-64):
                if C.string_at(pointers[i].value+sz*k+spot,64)!=bytes([17+i])*64:
                    raise RuntimeError("D2H mismatch")
    return dict(duration=wall,transfers=done,pmu=counters,**extra)


def numa_work(suite):
    bound={}
    pmu=Counters()
    path=PathPMU(suite) if suite in ("path","ring","fail","request") else None
    try:
        page=os.sysconf("SC_PAGESIZE")
        default=[page_counts(host[i]) for i in ids]
        start=pmu.read()
        if path:
            idle=path.read()
            path.start(0.6)
        time.sleep(0.6)
        if path:
            emit(type="path_idle",**path.finish(idle))
        emit(type="setup",default=default,page=page,background=pmu.diff(start),size=H)
        for name,s,cpu,layout in plans(suite):
            group=list(map(int,s))
            pointers={}
            for i in group:
                if layout=="acl":
                    pointers[i]=host[i]
                else:
                    node=int(layout[i])
                    if (i,node) not in bound:
                        bound[i,node]=register(i,node)
                    pointers[i]=bound[i,node][0]
            def verify():
                if layout=="acl":return None
                result=[page_counts(pointers[i]) for i in group]
                if any(v!={int(layout[i]):H//page} for i,v in zip(group,result)):
                    raise RuntimeError("NUMA placement mismatch")
                return result
            if path:
                bank=name.split("_")[0] if "_" in name else suite
                if bank!=path.bank:
                    path.close()
                    path=PathPMU(bank)
                    idle=path.read()
                    path.start(0.6)
                    time.sleep(0.6)
                    emit(type="path_idle",**path.finish(idle))
                path.sample=not name.startswith("quiet")
            before=verify()
            trials=[]
            for k in range(3):
                guard()
                trials.append(run_window(group,cpu,pointers,1.5 if len(group)==8 else 0.8,pmu,limits_for(name),path))
            after=verify()
            avg={i:round(sum(t["transfers"][j][1]/t["duration"]/1e9 for t in trials)/3,3)
                 for j,i in enumerate(sorted(group))}
            emit(type="result",case=name,limits=limits_for(name),group=group,layout=layout,cpu=cpu,
                 masks=[sorted(cpu_mask(i,cpu)) for i in group] if cpu!="auto" else None,
                 before=before,after=after,trials=trials,mean=avg)
        guard(True)
    finally:
        for (i,node),(p,mm) in bound.items():
            npu(i)
            run("rtHostUnregister",p)
            mm.close()
        pmu.close()
        if path:path.close()
    emit(type="done")
