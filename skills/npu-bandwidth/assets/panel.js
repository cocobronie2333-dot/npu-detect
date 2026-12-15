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
  const sel=add(controls,'select','');
  sel.setAttribute('aria-label','单卡端口展示对象');
  data.cards.forEach(c=>sel.add(new Option('单卡 · NPU '+c.id,c.id)));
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
  const head=add(grid,'div','','b-row b-head');
  ['测试场景','理论 GB/s','实测 GB/s','利用率','告警线','判定'].forEach(x=>add(head,'span',x));
  const details=add(root,'details','','b-detail');
  add(details,'summary','逐卡数据与测量口径');
  const cards=add(details,'div','','b-cards');
  const meta=add(details,'div','','b-meta');
  [0,1,2,3,5].forEach(i=>{
    const r=rows[i],rounds=data.bench?.[({2:'H2D',3:'D2H',5:'all64'})[i]]?.totals;
    add(meta,'p',r.name+'　'+when(r.at)+(rounds?'　各轮 '+rounds.map(rate).join(' / ')+' GB/s':''));
  });
  add(meta,'p','单卡取 0/0 端口的 200 ms 峰值读数，H2D 为 RX，D2H 为 TX。每卡均参与告警判断。');
  add(meta,'p','8 卡并发使用共同计时区间，取三轮整机吞吐均值。最慢卡取每卡三轮均值中的最小值。');
  add(meta,'p','AlltoAll 每个对端 64 MiB，取三轮最佳跨卡有效吞吐，仅计发送，排除本卡。理论带宽按 56 个单向端口求和。');
  const moments=rows.map(r=>r.at).filter(Boolean).sort();
  if(moments.length)add(root,'div','带宽记录更新至 '+when(moments.at(-1))+'（北京） · 各场景测试时间见上方详情。','b-note');
  add(root,'div','低于自定义巡检线时标红，按未舍入的数值比较。拓扑中的红色 ! 标示告警卡。未测项不判通过。','b-note');
  if(data.notice)add(root,'div',data.notice,'b-note');
  let thresholds=[...data.limits];
  function draw(){
    const id=Number(sel.value);
    grid.replaceChildren(head);warning.replaceChildren();cards.replaceChildren();
    const hits=new Set(),alerts=[],unset=[];
    rows.forEach((r,i)=>{
      const v=i<2?r.per[id]:r.value, cap=i<2?r.caps[id]:r.cap, lim=thresholds[i];
      const pct=valid(v)&&cap>0?v*100/cap:null;
      const vs=r.per||[v],cs=r.caps||[cap];
      const bad=[],miss=[];
      vs.forEach((n,j)=>{
        if(!valid(n)||!(cs[j]>0))miss.push(j);
        else if(n*100<cs[j]*lim)bad.push(j);
      });
      if(bad.length){
        const reason=bad.map(j=>{
          if(r.per)hits.add(j);
          return (r.per?'NPU '+j+'  ':'')+rate(vs[j])+' < '+rate(cs[j]*lim/100)+' GB/s';
        });
        alerts.push(r.name+'　'+reason.join('，'));
      }
      if(miss.length)unset.push(r.name+(r.per&&miss.length<8?'（NPU '+miss.join('、')+'）':''));
      const status=bad.length?'warn':miss.length?'none':'ok';
      const row=add(grid,'div','','b-row b-'+status);
      const name=add(row,'div',r.name,'b-label');
      const hint=i<2?'NPU '+id+' · 0/0 '+(i?'TX':'RX'):i===4?(r.slow==null?'每卡均值取最小':'NPU '+r.slow):i===5?'64 MiB · 最佳轮':'三轮均值';
      add(name,'small',hint);
      add(row,'span',cap>0?String(+cap.toFixed(2)):'—','b-cap');
      add(row,'b',rate(v),'b-num');
      const bar=add(row,'div','','b-util');
      const track=add(bar,'div','','b-track');
      add(track,'i','').style.width=Math.min(100,pct??0)+'%';
      add(track,'em','').style.left=lim+'%';
      add(bar,'b',pct===null?'—':pct.toFixed(1)+'%');
      const threshold=add(row,'span',lim+'%','b-cut');
      threshold.title=cap>0?'低于 '+rate(cap*lim/100)+' GB/s 告警':'未取得端口能力';
      const result=add(row,'div','','b-result');
      add(result,'b',bad.length?(i<2&&bad.length?bad.length+' 卡告警':'! 告警'):miss.length?(miss.length<vs.length?'缺测':'未测'):'✓ 通过');
      row.title=r.name+' · '+when(r.at);
    });
    badge.textContent=alerts.length+' 项告警  /  6 项'+(unset.length?' · '+unset.length+' 项缺测':'');
    root.dataset.state=alerts.length?'alert':unset.length?'pending':'pass';
    for(const msg of alerts)add(warning,'p',msg);
    if(unset.length)add(warning,'small','缺少数据　'+unset.join('、'));
    if(!alerts.length&&!unset.length)add(warning,'p','六项带宽均达到巡检线。');
    data.cards.forEach(c=>{
      const j=c.id, btn=add(cards,'button','NPU '+j,hits.has(j)?'b-hit':'');
      add(btn,'span','H2D  '+rate(rows[2].cards[j]));
      add(btn,'span','D2H  '+rate(rows[3].cards[j]));
      btn.title='并发均值 GB/s，点击查看该卡的端口和拓扑';
      btn.onclick=()=>{
        sel.value=String(j);draw();showChip(c,0);
        document.querySelector('.topology').scrollIntoView({block:'start'});
      };
    });
    root.dataset.warnCards=[...hits].join(',');
    root.dataset.alerts=alerts.length;
    if(current&&byId(selectedId))drawMap(byId(selectedId),inspected);
  }
  sel.onchange=draw;
  toggle.onclick=()=>{form.hidden=!form.hidden;toggle.textContent=form.hidden?'设置阈值':'收起设置'};
  form.onsubmit=e=>{e.preventDefault();thresholds=inputs.map(n=>n.valueAsNumber);draw();toggle.click()};
  reset.onclick=()=>{thresholds=[...data.limits];inputs.forEach((n,i)=>n.value=thresholds[i]);draw()};
  draw();
}
