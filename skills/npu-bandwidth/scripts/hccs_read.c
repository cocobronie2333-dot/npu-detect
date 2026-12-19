/* CPU-only STREAM read, dispatched after the topology checks in hccs_remote.py.
 * Socket 0 owns nodes 0,1. The other socket owns nodes 2,3.
 * Worker numbering is by reader. Arrows describe payload (memory to reader).
 */
#define _GNU_SOURCE
#include <arm_neon.h>
#include <linux/mempolicy.h>
#include <linux/perf_event.h>
#include <pthread.h>
#include <sched.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/syscall.h>
#include <time.h>
#include <unistd.h>
#define CHECK(x) do { if (!(x)) { perror(#x); exit(4); } } while (0)
#define CHUNK (2UL<<20)
static const char *names[]={"idle","local","0to1","1to0","duplex","N1to3","N3to1","N13both"};
static int per, workers, mode;
static size_t length;
static pthread_barrier_t gate;
static char *area[96];
static uint64_t bytes[96];
static double ends[96], deadline;

static double now(void) {
    struct timespec t;
    CHECK(!clock_gettime(CLOCK_MONOTONIC,&t));
    return t.tv_sec+t.tv_nsec*1e-9;
}
static void pin(int cpu) {
    cpu_set_t a;
    CPU_ZERO(&a);
    CPU_SET(cpu,&a);
    CHECK(!sched_setaffinity(0,sizeof(a),&a));
    CHECK(sched_getcpu()==cpu);
}
static void verify_pages(char *p,int n) {
    void *pages[512];
    int state[512];
    long page=sysconf(_SC_PAGESIZE);
    CHECK(page>0 && length%(512*page)==0);
    for(size_t k=0;k<length;k+=512*page) {
        for(int i=0;i<512;i++) pages[i]=p+k+i*page;
        CHECK(syscall(SYS_move_pages,0,512,pages,NULL,state,0)==0);
        for(int i=0;i<512;i++) CHECK(state[i]==n);
    }
}
typedef struct { uint64_t count,enabled,running; } Reading;
static int fd[16];
static int field(const char *base,const char *suffix,const char *fmt) {
    char path[240];
    snprintf(path,sizeof(path),"%s/%s",base,suffix);
    FILE *f=fopen(path,"r");
    if(!f) return -1;
    int value;
    int ok=fscanf(f,fmt,&value);
    fclose(f);
    return ok==1 ? value : -1;
}
/* Counters are optional. No raw event numbers or bytes-per-event assumptions. */
static int init_events(void) {
    for(int i=0;i<16;i++) {
        char base[128],name[80];
        snprintf(base,sizeof(base),"/sys/bus/event_source/devices/hisi_sicl%s",i<8?"2_pa1":"10_pa0");
        snprintf(name,sizeof(name),"events/pa_%s_data_link%d",i%8<4?"rx":"tx",i%4);
        int type=field(base,"type","%d"),cpu=field(base,"cpumask","%d");
        int config=field(base,name,"config=%i");
        if(type<0 || config<0 || cpu!=192*(i/8)) return 0;
        struct perf_event_attr attr={.size=sizeof(attr),.type=type,.config=config,
            .read_format=PERF_FORMAT_TOTAL_TIME_ENABLED|PERF_FORMAT_TOTAL_TIME_RUNNING};
        fd[i]=syscall(SYS_perf_event_open,&attr,-1,cpu,-1,PERF_FLAG_FD_CLOEXEC);
        if(fd[i]<0) return 0;
    }
    return 1;
}
static int counters(Reading *r) {
    for(int i=0;i<16;i++) if(read(fd[i],r+i,sizeof(*r))!=sizeof(*r)) return 0;
    return 1;
}
__attribute__((noinline)) static uint64_t scan(const char *p) {
    uint64x2_t a={0},b={0},c={0},d={0};
    for(size_t j=0;j<CHUNK;j+=64) {
        const uint64_t *v=(const uint64_t*)(p+j);
        a=vaddq_u64(a,vld1q_u64(v));
        b=vaddq_u64(b,vld1q_u64(v+2));
        c=vaddq_u64(c,vld1q_u64(v+4));
        d=vaddq_u64(d,vld1q_u64(v+6));
    }
    return vaddvq_u64(vaddq_u64(vaddq_u64(a,b),vaddq_u64(c,d)));
}
static void sync_all(void) { pthread_barrier_wait(&gate); }
static void *worker(void *arg) {
    int id=(intptr_t)arg,node=id/per;
    pin(96*node+(id%per)*(96/per)+2);
    unsigned long mask=1UL<<node;
    char *p=mmap(NULL,length,PROT_READ|PROT_WRITE,MAP_PRIVATE|MAP_ANONYMOUS,-1,0);
    CHECK(p!=MAP_FAILED);
    CHECK(!syscall(SYS_mbind,p,length,MPOL_BIND,&mask,8*sizeof(mask),0));
    memset(p,1+id,length);
    area[id]=p;
    verify_pages(p,node);
    sync_all();
    for(;;) {
        sync_all();
        int m=mode;
        if(m<0) break;
        int source=m==1?id:(id+2*per)%workers;
        int active=m==1 || m==4 || (m==2&&node>=2) || (m==3&&node<2)
                  || (m==5&&node==3) || (m==6&&node==1) || (m==7&&(node==3||node==1));
        uint64_t done=0,sum=0;
        sync_all();
        sync_all();
        if(active) {
            while(now()<deadline) {
                __asm__ __volatile__("":::"memory");
                sum+=scan(area[source]+(done%length));
                done+=CHUNK;
            }
            ends[id]=now();
            CHECK(done && sum==0x0101010101010101ULL*(source+1)*(done/8));
        } else ends[id]=0;
        bytes[id]=done;
        sync_all();
    }
    verify_pages(p,node);
    return NULL;
}
int main(int argc,char **argv) {
    CHECK(argc==2);
    per=atoi(argv[1]);
    CHECK(per==12 || per==24);
    workers=4*per;
    length=(1536UL<<20)/per;
    pin(0);
    int pmu=init_events();
    CHECK(!pthread_barrier_init(&gate,NULL,workers+1));
    pthread_t threads[96];
    for(long i=0;i<workers;i++) CHECK(!pthread_create(&threads[i],NULL,worker,(void*)i));
    sync_all();
    puts("PAGES BEFORE");
    for(int trial=0;trial<3;trial++) {
        int sequence[]={0,1,2,3,4,5,6,7};
        if(trial%2) { sequence[2]=3;sequence[3]=2;sequence[5]=6;sequence[6]=5; }
        for(int j=0;j<8;j++) {
            mode=sequence[j];
            Reading a[16],b[16];
            sync_all();
            sync_all();
            int valid=pmu && counters(a);
            double start=now();
            deadline=start+0.42;
            sync_all();
            if(!mode) usleep(420000);
            sync_all();
            double stop=now();
            valid=valid && counters(b);
            uint64_t total[]={0,0};
            double end=start;
            for(int i=0;i<workers;i++) {
                total[i/(per*2)]+=bytes[i];
                if(ends[i]>end) end=ends[i];
            }
            if(!mode) end=stop;
            printf("S %d %s %.9f %.9f %lu %lu",trial,names[mode],end-start,stop-start,total[0],total[1]);
            for(int i=0;valid && i<16;i++)
                valid=b[i].running>a[i].running && b[i].running-a[i].running>=(b[i].enabled-a[i].enabled)*0.999;
            if(valid) for(int i=0;i<16;i++) printf(" %lu",b[i].count-a[i].count);
            puts("");
        }
    }
    mode=-1;
    sync_all();
    for(int i=0;i<workers;i++) CHECK(!pthread_join(threads[i],NULL));
    puts("PAGES AFTER");
    return 0;
}
