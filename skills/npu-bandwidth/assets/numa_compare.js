// A single 4-lane host port per rank. Device line rate is used only for link checks.
const hostPeak=56;
const caps=[hostPeak,hostPeak,8*hostPeak,8*hostPeak,hostPeak,8*7*hostPeak];

function ratePercent(value,cap){
 return Number.isFinite(value)&&cap>0?(100*value/cap).toFixed(1)+'%':'未测';
}

function hostComparison(record){
 const values=record.rows?.[3]?.[0];
 const measured=Array.isArray(values)&&values.length===8&&values.every(v=>Number.isFinite(v)&&v>=0);
 const ranks=[0,4].map(i=>{
  const affinity=record.numa?.cards?.find(c=>c.id===i);
  const group=affinity?.nodes?.length?affinity.nodes.join('/'):'未知';
  const value=measured?values[i]:null;
  return {id:i,group,value,util:ratePercent(value,hostPeak)};
 });
 const total=measured?values.reduce((a,b)=>a+b,0):null;
 return {ranks,total,util:ratePercent(total,caps[3]),at:measured?record.rows[3][3]:null};
}
