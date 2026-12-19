// Only per-rank host metrics can be shown on an individual CPU branch.
let hostWarnings={};
function addPortReferences(root,data){
  const cards=data.cards;
  const hosts=cards.map(c=>c.links?.['0/0']);
  const mesh=cards.flatMap(c=>Array.from({length:7},(_,i)=>c.links?.['1/'+(i+1)]));
  const maxRate=values=>{
    const measured=values.filter(Number.isFinite);
    return measured.length?(Math.max(...measured)/1000).toFixed(2):'未测';
  };
  const ports=[...hosts,...mesh].filter(p=>p?.capacity>0);
  const rates=[...new Set(ports.map(p=>p.capacity/8))].sort((a,b)=>a-b);
  const nominal=rates.length?rates.join(' / '):'未知';
  const peakMesh=maxRate(mesh.flatMap(p=>[p?.peakTX,p?.peakRX]));
  const peakH2D=maxRate(hosts.map(p=>p?.peakRX));
  const physical=112*4/8;
  const estimate=(physical*120/128*6656/6696).toFixed(2);
  const section=add(root,'section','','port-refs');
  section.setAttribute('aria-label','单口带宽口径');
  add(section,'h3','单口带宽参考 · 单向 GB/s');
  const list=add(section,'dl','','ref-list');
  for(const [title,value,usage] of [
    ['SerDes 物理峰值',physical,'芯片规格 · x4'],
    ['数据链路层理论峰值*',estimate,'协议效率估算'],
    ['设备上报速率',nominal,'标称值 · 降宽对照'],
    ['Mesh 实测峰值',peakMesh,'机内单口 TX / RX'],
    ['H2D 实测峰值',peakH2D,'主机口 0/0 RX']
  ]){
    const item=add(list,'div','');
    add(item,'dt',title);
    add(item,'dd',value);
    add(item,'dd',usage,'ref-use');
  }
  add(section,'p','* 数据链路层按 112 Gbps × 4、RS(128,120) 和 AMCTL 示例周期估算。实测取本机已采样单口的最大值。');
  add(section,'p','利用率与告警按物理峰值计算。单卡 56、八卡并发 448、Mesh AlltoAll 3136 GB/s。单卡汇总取 8 卡最低峰值。');
}

function buildBench(data){
  const root=$('bw6'),rows=data.results;
  root.replaceChildren();
  const valid=x=>Number.isFinite(x);
  const rate=x=>valid(x)?x.toFixed(2):'—';
  const when=x=>x?new Date(x).toLocaleString('zh-CN',{hour12:false,timeZone:'Asia/Shanghai'}):'未测';
  const top=add(root,'div','','b-top');
  const title=add(top,'div','','b-title');
  add(title,'h2','带宽巡检');
  const badge=add(title,'b','','b-badge');
  const controls=add(top,'div','','b-tools');
  add(title,'small','GB/s · 物理峰值基准');
  const moments=rows.map(r=>r.at).filter(Boolean).sort();
  if(moments.length)add(controls,'small',when(moments.at(-1))+' 北京时间');
  const toggle=add(controls,'button','设置阈值');
  const form=add(root,'form','','b-settings');
  form.hidden=true;
  add(form,'strong','利用率告警线 (%)');
  const inputs=rows.map((r,i)=>{
    const label=add(form,'label',r.name);
    const n=add(label,'input','');
    Object.assign(n,{type:'number',min:0,max:100,step:'any',required:true,value:data.limits[i]});
    return n;
  });
  const tools=add(form,'div','','b-tools');
  add(tools,'button','应用到本页','b-save').type='submit';
  const reset=add(tools,'button','恢复默认值');
  reset.type='button';
  add(form,'small','仅影响当前页面。重新打开文件会恢复生成时的阈值。');
  const warning=add(root,'div','','b-summary');
  warning.setAttribute('aria-live','polite');
  const grid=add(root,'div','','b-grid');
  addPortReferences(root,data);
  const foot=add(root,'div','','b-foot');
  const details=add(foot,'details','','b-detail');
  add(details,'summary','测量口径与各轮数据');
  const meta=add(details,'div','','b-meta');
  add(meta,'p','单口物理峰值为 112 × 4 ÷ 8 = 56 GB/s。数据链路层按 56 × 120/128 × 6656/6696 ≈ 52.19 GB/s 估算，实际物理层速率、纠错配置和对齐周期未核验。400 Gbps 折算为 50 GB/s，仅供设备速率和降宽检查。');
  add(meta,'p','本次测试 Rank 0–7 对应同编号的逻辑 NPU。单卡汇总取各卡最低峰值，并发汇总取整机吞吐。阈值为自定义利用率，使用未舍入的数值判定。红色 ! 标示低于阈值的卡。');
  [0,1,2,3,5].forEach(i=>{
    const r=rows[i],rounds=data.bench?.[({2:'H2D',3:'D2H',5:'all64'})[i]]?.totals;
    add(meta,'p',r.name+'　'+when(r.at)+(rounds?'　各轮 '+rounds.map(rate).join(' / ')+' GB/s':''));
  });
  add(meta,'p','单卡取 0/0 端口的 200 ms 峰值读数，H2D 为 RX，D2H 为 TX。每卡均参与告警判断。');
  add(meta,'p','8 卡并发使用共同计时区间，取三轮整机吞吐均值。最慢卡取每卡三轮均值中的最小值。');
  add(meta,'p','AlltoAll 每个对端 64 MiB，取三轮最佳跨卡有效吞吐，仅计发送，排除本卡。物理峰值按 56 个单向端口 × 56 GB/s 计算。');
  add(foot,'small','单卡汇总取最低值 · 并发汇总为整机值 · 点击 Rank 查看拓扑');
  if(data.notice)add(root,'div',data.notice,'b-note');
  if(data.diagnostic)add(root,'div',data.diagnostic,'b-note');
  if(data.observation){
    const {ports,finished}=data.observation;
    const box=add(root,'details','','b-detail');
    box.open=true;
    add(box,'summary','业务流量快照 · '+when(finished)+' 北京时间 · 200 ms 窗口峰值，单位 MB/s');
    const list=add(box,'div','','b-meta');
    const describe=v=>v?'TX '+rate(v.TX)+' / RX '+rate(v.RX):'未取得';
    add(list,'p','每卡单独展示主机端口与机内 Mesh 最忙端口。按端口 TX、RX 中的较大值选取，不参与带宽告警判定。');
    for(const c of data.cards){
      const sample=p=>ports[c.id+':'+p];
      const mesh=Array.from({length:7},(_,i)=>'1/'+(i+1)).filter(p=>sample(p));
      const peak=p=>Math.max(sample(p).TX,sample(p).RX);
      mesh.sort((a,b)=>peak(b)-peak(a));
      const row=add(list,'details','');
      add(row,'summary','NPU '+c.id+'　0/0 '+describe(sample('0/0'))+'　1/0 '+describe(sample('1/0'))+
          (mesh.length?'　Mesh '+mesh[0]+' '+describe(sample(mesh[0])):'　Mesh 未取得'));
      for(const p of mesh)add(row,'p',p+'　'+describe(sample(p)));
    }
  }
  const issues=[];
  for(const c of data.cards){
    const affected=[];
    for(const [p,v] of Object.entries(c.links)){
      if(v.status==='DOWN')affected.push(v.kind+' '+p+' DOWN');
      else if(v.speed && v.speed<v.capacity)
        affected.push(p+' '+v.capacity+' → '+v.speed+' Gbps'+(v.maxWidth?' ('+v.maxWidth+' → '+v.width+')':''));
    }
    if(c.health!=='OK'||affected.length)
      issues.push('NPU '+c.id+' · '+[c.health!=='OK'?[c.health,...new Set(c.errors||[])].join(' '):'',...affected].filter(Boolean).join('，'));
  }
  if(issues.length)add(root,'div','端口与健康告警　'+issues.join('　｜　'),'b-note');
  add(root,'div','主机侧按每卡 0/0 单口计算。低于物理峰值巡检线不代表端口降宽或硬件故障。','b-note');
  let thresholds=[...data.limits];
  const titles=['单卡 H2D','单卡 D2H','并发 H2D','并发 D2H','最慢 D2H','Mesh AlltoAll'];
  const perCard=i=>rows[i].per||rows[i].cards||[];
  const pct=(v,cap)=>valid(v)&&cap>0?(v*100/cap).toFixed(1)+'%':'—';
  function rankLabel(parent,c,hot){
    const btn=add(parent,'button','Rank '+c.id,hot?'b-rank b-hit':'b-rank');
    btn.title='查看 NPU '+c.id+' 的拓扑与端口'+(hot?' · 带宽告警':'');
    btn.onclick=()=>{
      showChip(c,0);
      document.querySelector('.topology').scrollIntoView({block:'start'});
    };
  }
  function draw(){
    grid.replaceChildren();warning.replaceChildren();
    const hits=new Set(),alerts=[],unset=[];
    const info=rows.map((r,i)=>{
      const lim=thresholds[i];
      const vs=r.per||[r.value],cs=r.caps||[r.cap];
      const bad=[],miss=[];
      vs.forEach((n,j)=>{
        if(!valid(n)||!(cs[j]>0))miss.push(j);
        else if(n*100<cs[j]*lim)bad.push(j);
      });
      if(bad.length){
        const reasons=bad.map(j=>{
          if(r.per)hits.add(j);
          return (r.per?'Rank '+j+'  ':'')+rate(vs[j])+' < '+rate(cs[j]*lim/100);
        });
        const repeated=r.per && bad.length===vs.length && cs.every(c=>c===cs[0]);
        const reason=repeated?'全部 '+bad.length+' 卡低于 '+rate(cs[0]*lim/100):reasons.join('，');
        alerts.push(r.name+'　'+reason+' GB/s');
      }
      if(miss.length)unset.push(r.name+(r.per&&miss.length<8?'（Rank '+miss.join('、')+'）':''));
      const status=bad.length?'warn':miss.length?'none':'ok';
      const low=i<2?vs.reduce((k,v,j)=>valid(v)&&(k<0||v<vs[k])?j:k,-1):-1;
      const v=i<2?(low<0?null:vs[low]):r.value;
      const cap=low<0?r.cap:cs[low];
      return {v,cap,lim,bad,status,verdict:bad.length?'! 告警':miss.length?(miss.length<vs.length?'缺测':'未测'):'✓ 通过'};
    });
    function cell(parent,i,j){
      const v=perCard(i)[j],threshold=info[i===3?4:i];
      const alarm=i!==2&&threshold.bad.includes(j);
      const item=add(parent,'span',rate(v),'b-cell'+(alarm?' b-hit':'')+(valid(v)?'':' b-missing'));
      item.title='Rank '+j+' · '+titles[i]+' · '+(valid(v)?rate(v)+' GB/s · '+pct(v,rows[i%2].caps[j]):'未测');
      if(alarm)item.setAttribute('aria-label',item.title+'，带宽告警');
    }
    const desktop=add(grid,'div','','b-wide');
    const head=add(desktop,'div','','b-row b-head');
    add(head,'span','场景 · GB/s');
    data.cards.forEach(c=>rankLabel(head,c,hits.has(c.id)));
    ['汇总','物理峰值','利用率','告警线','判定'].forEach(x=>add(head,'span',x));
    const mobile=add(grid,'div','','b-small');
    const mh=add(mobile,'div','','b-mrow b-head');
    ['GB/s',...titles.slice(0,4)].forEach(x=>add(mh,'span',x));
    data.cards.forEach(c=>{
      const mr=add(mobile,'div','','b-mrow');
      rankLabel(mr,c,hits.has(c.id));
      for(let i=0;i<4;i++)cell(mr,i,c.id);
    });
    const mini=add(mobile,'div','','b-compact b-head');
    ['场景','汇总','物理峰值','利用率','阈值','判定'].forEach(x=>add(mini,'span',x));
    info.forEach(({v,cap,lim,status,verdict},i)=>{
      const full=add(desktop,'div','','b-row b-'+status);
      const small=add(mobile,'div','','b-compact b-'+status);
      for(const line of [full,small]){
        line.title=rows[i].name+' · '+when(rows[i].at);
        add(line,'b',titles[i],'b-label');
        if(line===full){
          if(i<4)data.cards.forEach(c=>cell(line,i,c.id));
          else{
            const sub=add(line,'div','','b-span');
            if(i===4&&valid(v)&&valid(rows[i].slow)){
              rankLabel(sub,data.cards[rows[i].slow],false);
              add(sub,'span','并发均值最低'+(cap>0?' · 每卡告警线 '+rate(cap*lim/100)+' GB/s':''));
            }else if(i===5&&valid(v)){
              add(sub,'span','64 MiB / 对端 · 最佳轮 · 每 Rank 均摊 '+rate(v/data.cards.length)+' GB/s');
            }else sub.textContent='未测';
          }
        }
        add(line,'b',rate(v),'b-num');
        add(line,'span',cap>0?String(+cap.toFixed(2)):'—','b-cap');
        add(line,'span',pct(v,cap),'b-pct');
        const threshold=add(line,'span',lim+'%','b-cut');
        threshold.title=cap>0?'低于 '+rate(cap*lim/100)+' GB/s 告警':'未取得端口能力';
        add(line,'b',verdict,'b-result');
      }
    });
    badge.textContent=alerts.length+' 项告警  /  6 项'+(unset.length?' · '+unset.length+' 项缺测':'');
    root.dataset.state=alerts.length?'alert':unset.length?'pending':'pass';
    for(const msg of alerts)add(warning,'p',msg);
    if(unset.length)add(warning,'small','缺少数据　'+unset.join('、'));
    if(!alerts.length&&!unset.length)add(warning,'p','六项带宽均达到巡检线。');
    hostWarnings={};
    for(const idx of [4,1,0]){
      const row=rows[idx];
      for(const rank of info[idx].bad){
        const value=rate(row.per[rank]),limit=rate(row.caps[rank]*thresholds[idx]/100);
        const name=idx===4?'并发 D2H':titles[idx],toHost=idx!==0;
        const tip='Rank '+rank+' · '+name+' · '+(toHost?'NPU → 主机':'主机 → NPU')+' · '+value+' < '+limit+' GB/s';
        (hostWarnings[rank]??=[]).push({value,limit,name,toHost,tip});
      }
    }
    root.dataset.warnCards=[...hits].join(',');
    root.dataset.alerts=alerts.length;
    if(current&&byId(selectedId))drawMap(byId(selectedId),inspected);
  }
  toggle.onclick=()=>{form.hidden=!form.hidden;toggle.textContent=form.hidden?'设置阈值':'收起设置'};
  form.onsubmit=e=>{e.preventDefault();thresholds=inputs.map(n=>n.valueAsNumber);draw();toggle.click()};
  reset.onclick=()=>{thresholds=[...data.limits];inputs.forEach((n,i)=>n.value=thresholds[i]);draw()};
  draw();
}
