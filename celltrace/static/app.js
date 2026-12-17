"use strict";
const $ = id => document.getElementById(id);
const paths = {
  grid:"M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z",
  scan:"M3 8V3h5m8 0h5v5m0 8v5h-5m-8 0H3v-5m4-8v8m4-8v8m3-8v8m3-8v8",
  db:"M3 6a9 3.5 0 1 0 18 0A9 3.5 0 1 0 3 6m0 0v12c0 5 18 5 18 0V6M3 12c0 5 18 5 18 0",
  box:"m12 2 9 5v10l-9 5-9-5V7zM3 7l9 5 9-5M12 12v10M7.5 4.5l9 5",
  check:"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M7 12l3 3 7-7",
  gauge:"M3 18a10 10 0 1 1 18 0H3zm9-4 5-6M6 12h1m4-5h1",
  clock:"M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2",
  warn:"M12 2 1 21h22L12 2zm0 7v5m0 3v.3",
  right:"m9 5 7 7-7 7",left:"m15 5-7 7 7 7",end:"M5 5l10 7-10 7zM19 5v14",
  play:"M6 4l13 8-13 8z",pause:"M8 5v14m8-14v14",
  search:"M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0m-2 6 6 6",
  download:"M12 2v13M7 10l5 5 5-5M4 15v6h16v-6",
  copy:"M8 8h12v13H8zM4 17V4h12"
};
const icon = name => `<svg class="icon" viewBox="0 0 24 24" aria-hidden="true"><path d="${paths[name]}"/></svg>`;
document.querySelectorAll("[data-icon]").forEach(n=>n.innerHTML=icon(n.dataset.icon));
const esc = s => String(s).replace(/[&<>"']/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const iso = ts=>new Date((ts+28800)*1000).toISOString();
const time = (ts,full=false)=>iso(ts).slice(11,full?19:16);
const pct = n=>n==null?"—":(100*n).toFixed(1)+"%";
const station = s=>s==="GLUE"?"涂胶":"装配";
const unit = s=>s==="GLUE"?"g":"mm";
const duration = s=>`${Math.floor(s/60)} 分 ${s%60} 秒`;
const names={PASS:"通过",REWORK_GLUE:"涂胶待返工",REWORK_FIT:"装配待返工",WAIT_FIT:"待装配",GAP:"缺前序"};
const status = (v,first) => `<span class="pill ${v==="PASS"?"ok":v==="WAIT_FIT"?"wait":"bad"}">${v==="PASS" && first!=null?(first?"一次通过":"返工通过"):names[v]}</span>`;
async function api(url) {
  try {
    const r=await fetch("/api/"+url);
    if (!r.ok) throw new Error(r.status);
    const data=await r.json();
    $("error").hidden=true;
    return data;
  } catch(e) {
    $("error").hidden=false;
    pause();
    throw e;
  }
}
const card=(title,value,suffix,hint,symbol,color="")=>`<article class="kpi ${color}"><div class="row">${title}<i>${icon(symbol)}</i></div><strong>${value}</strong><small>${suffix}</small><p>${hint}</p></article>`;
const blank=msg=>`<p class="blank">${msg}</p>`;
let selected="GLUE", snapshot, timer, generation=0;
function pause(){
  clearInterval(timer);
  timer=null;
  $("play").innerHTML=icon("play")+"回放";
  $("play").setAttribute("aria-label","回放班次");
}
function seek(seconds){
  $("range").value=seconds;
  refresh();
}
$("play").onclick=()=>{
  if(timer) return pause();
  if(+$("range").value===7200) seek(60);
  $("play").innerHTML=icon("pause")+"暂停";
  $("play").setAttribute("aria-label","暂停回放");
  timer=setInterval(()=>{
    const next=Math.min(7200,+$("range").value+120);
    seek(next);
    if(next===7200) pause();
  },650);
};
$("range").oninput=()=>{pause(); refresh();};
$("reset").onclick=()=>{pause();seek(7200);};
document.querySelectorAll("[data-station]").forEach(button=>button.onclick=()=>{
  selected=button.dataset.station;
  document.querySelectorAll("[data-station]").forEach(b=>b.setAttribute("aria-pressed",b===button));
  if(snapshot) drawChart(snapshot);
});
async function refresh(){
  const stamp=++generation;
  const d=await api("overview?seconds="+$("range").value);
  if(stamp!==generation) return;
  snapshot=d;
  $("date").textContent=iso(d.start).slice(0,10).replaceAll("-",".");
  $("clock").textContent=time(d.end);
  const ng=d.points.filter(p=>!p.good);
  const [a,b]=d.stations;
  $("kpis").innerHTML=
    card("追溯工件",d.parts,"件",`累计 ${d.points.length} 次加工记录`,"box")+
    card("合格成品",d.passed,"件",`其中 ${d.passed-d.first_pass} 件返工后通过`,"check","teal")+
    card("一次通过",d.first_pass,"件",`占已通过工件 ${pct(d.passed?d.first_pass/d.passed:null)}`,"gauge","blue")+
    card("工位停机合计",+((a.downtime_s+b.downtime_s)/60).toFixed(1),"分钟",
       `涂胶 ${+(a.downtime_s/60).toFixed(1)} · 装配 ${+(b.downtime_s/60).toFixed(1)} 分钟`,"clock","orange");
  $("oee").innerHTML=d.stations.map(s=>{
    const color=s.station==="GLUE"?"var(--brand)":"#5288d6";
    return `<div class="station">
      <div class="row"><b>${station(s.station)}工位</b><small>节拍 P95　${s.p95_s==null?"—":s.p95_s+" s"}</small></div>
      <div class="eff"><div class="ring" style="--arc:${Math.min(s.oee||0,1)*360}deg;--ring:${color}"><strong>${pct(s.oee)}</strong></div>
      <div class="ratios">${["可用率","性能率","质量率"].map((label,i)=>{
        const n=[s.availability,s.performance,s.quality][i];
        return `<div>${label}<span><i style="width:${Math.min(n||0,1)*100}%;background:${color}"></i></span><b>${pct(n)}${n>1?"*":""}</b></div>`;
      }).join("")}</div></div>${s.performance>1?'<small>* 超出理想产能，需复核</small>':""}</div>`;
  }).join("");
  $("exceptions").innerHTML=ng.reverse().slice(0,4).map(p=>`<a class="exception" href="#trace/${p.serial}"><strong>${p.serial}</strong>${station(p.station)}<b>${p.reading.toFixed(2)} ${unit(p.station)}</b><time>${time(p.ts)}</time>${icon("right")}</a>`).join("")||blank("当前时段暂无超限读数");
  drawChart(d);
  drawStops(d);
}
function drawChart(d){
  $("tip").hidden=true;
  const points=d.points.filter(p=>p.station===selected);
  const [low,high,u]=d.limits[selected];
  const out=points.filter(p=>!p.good);
  $("chart-legend").innerHTML=`<span>${selected==="GLUE"?"涂胶量":"装配偏差"} / ${u}</span><span>合格区间 ${low}–${high} ${u}</span><span>超限 ${out.length} 次</span>`;
  $("chart-count").textContent=`${points.length} 次加工`;
  const W=Math.max(280,$("plot").clientWidth), H=188, left=33, right=W-18;
  const bottom=158, top=9;
  const values=points.map(p=>p.reading);
  const step=selected==="GLUE"?1:0.5;
  const min=Math.floor(Math.min(low-step*(low>0),...values)/step)*step;
  const max=Math.ceil(Math.max(high+step,...values)/step)*step;
  const x=t=>left+(t-d.start)/d.span*(right-left);
  const y=v=>bottom-(v-min)/(max-min)*(bottom-top);
  const height=y(low)-y(high);
  let graphic=`<rect x="${left}" width="${right-left}" y="${y(high)}" height="${height}" fill="#e7f7f2"/>`;
  for(let i=0;i<=4;i++){
    const v=min+(max-min)*i/4,ty=y(v);
    graphic+=`<path d="M${left} ${ty}H${right}" stroke="#dae4e6" stroke-dasharray="3,4"/><text x="${left-8}" y="${ty+4}" text-anchor="end">${+v.toFixed(2)}</text>`;
  }
  for(let i=0;i<=6;i+=W<440?2:1){
    const t=d.start+i*d.span/6;
    graphic+=`<text x="${x(t)}" text-anchor="middle" y="181">${time(t)}</text>`;
  }
  graphic+= [high,low].map(v=>`<path d="M${left} ${y(v)}H${right}" stroke="#84cdbc" stroke-dasharray="4,4"/>`).join("");
  const line=points.map((p,i)=>(i && p.ts-points[i-1].ts<130?"L":"M")+x(p.ts)+" "+y(p.reading)).join(" ");
  if(line) graphic+=`<path d="${line}" fill="none" stroke="#009981" stroke-width="1.8" stroke-linejoin="round"/>`;
  if(d.end<d.start+d.span) graphic+=`<path d="M${x(d.end)} ${top}V${bottom}" stroke="#405d65" stroke-dasharray="3,3"/>`;
  graphic+=points.map((p,i)=>`<circle cx="${x(p.ts)}" cy="${y(p.reading)}" r="${p.good?2.2:4.5}" fill="${p.good?"#009981":"#ea6449"}" stroke="white" stroke-width="${p.good?0.7:1.4}"/>`).join("");
  graphic+=points.map((p,i)=>`<a href="#trace/${p.serial}" data-index="${i}" aria-label="${p.serial} ${p.reading} ${u}" tabindex="${p.good?-1:0}"><circle cx="${x(p.ts)}" cy="${y(p.reading)}" r="7" fill="transparent"/></a>`).join("");
  $("plot").innerHTML=`<svg width="100%" height="${H}" viewBox="0 0 ${W} ${H}" aria-label="按完成时间排列的工艺读数">${graphic}</svg>`;
  $("plot").querySelectorAll("a").forEach(link=>{
    const p=points[+link.dataset.index];
    link.onfocus=link.onmouseenter=()=>{
      const tip=$("tip");
      tip.hidden=false;
      tip.textContent=`${time(p.ts,true)} · ${p.serial}　${p.reading.toFixed(2)} ${u}`;
      tip.style.left=Math.max(5,Math.min(W-177,x(p.ts)-60))+"px";
      tip.style.top=($("plot").offsetTop+y(p.reading)-39)+"px";
    };
    link.onblur=link.onmouseleave=()=>$("tip").hidden=true;
  });
}
function drawStops(d){
  const width=s=>(100*s/d.span)+"%";
  $("stops").innerHTML=d.stations.map(s=>`<div class="track"><strong>${station(s.station)}</strong><div><span style="width:${width(d.end-d.start)}"></span>${s.alarms.map(a=>`<i title="${a.code} ${time(a.start,true)}–${time(a.end,true)}" style="left:${width(a.start-d.start)};width:${width(a.end-a.start)}"></i>`).join("")}</div><b>${duration(s.downtime_s)}</b></div>`).join("")+
    `<div class="ticks"><span>08:00</span><span>08:30</span><span>09:00</span><span>09:30</span><span>10:00</span></div>`+
    `<details><summary>查看 ${d.stations.reduce((n,s)=>n+s.alarms.length,0)} 段报警明细</summary>${d.stations.map(s=>s.alarms.map(a=>`<div class="row alarm">${station(s.station)} · ${a.code}<span>${time(a.start,true)} – ${a.open?"未解除":time(a.end,true)}</span>${duration(a.end-a.start)}</div>`).join("")).join("")}</details>`;
}
window.addEventListener("resize",()=>{if(snapshot&&!$("overview").hidden) drawChart(snapshot);});

let parts=[], page=1, current, detailNumber=0;
const pageSize=10;
function filtered(){
  const word=$("query").value.trim().toUpperCase();
  return parts.filter(p=>{
    if(!p.serial.includes(word)&&!p.work_order.includes(word)) return false;
    return {all:true, first:p.first_pass, fixed:p.status==="PASS"&&!p.first_pass,
      gap:p.status==="GAP", repair:p.status.startsWith("REWORK"),wait:p.status==="WAIT_FIT"}[$("filter").value];
  });
}
function renderList(){
  const rows=filtered(), pages=Math.max(1,Math.ceil(rows.length/pageSize));
  page=Math.min(Math.max(page,1),pages);
  const list=rows.slice((page-1)*pageSize,page*pageSize);
  $("results").innerHTML=`<div class="part head"><span>序列号</span><span>生产工单</span><span>加工次数</span><span>当前结果</span></div>`+
    (list.map(p=>`<a href="#trace/${p.serial}" class="part ${p.serial===current?"selected":""}"><strong>${p.serial}</strong><span>${p.work_order}</span><span>${p.attempts}</span><div>${status(p.status,p.first_pass)}</div></a>`).join("")||blank("没有匹配的工件"));
  $("total").textContent="共 "+rows.length+" 件";
  $("page").textContent=page+" / "+pages;
  $("prev").disabled=page===1;
  $("next").disabled=page===pages;
}
async function detail(serial){
  const n=++detailNumber;
  if(!serial) {
    $("details").innerHTML=blank("请选择工件查看履历");
    return;
  }
  const d=await api("products/"+serial);
  if(n!==detailNumber) return;
  const p=d.part;
  $("details").innerHTML=`<div class="row"><h2 class="serial">${p.serial}</h2>${status(p.status,p.first_pass)}</div>
  <div class="meta">${p.work_order}　·　${p.attempts} 次加工　·　最新版本 v${p.revision}</div>
  <h3>加工履历</h3>${d.cycles.map((e,i)=>{
    const [lo,hi,u]=d.limits[e.station];
    const again=d.cycles.slice(0,i).some(c=>c.station===e.station);
    return `<div class="event ${e.good?"":"fail"}"><div class="row"><b>${station(e.station)}${again?" · 复检":""}</b><time>${time(e.ts,true)}</time></div>
      <div class="reading"><strong>${e.reading.toFixed(2)} ${u}</strong>${e.good?"合格":"超限"}</div>
      <small>范围 ${lo}–${hi} ${u}　·　耗时 ${e.duration_s} s　·　${e.event_id}</small></div>`;
  }).join("")}<h3>MES 投递履历</h3>${d.history.map(h=>`<div class="row receipt"><b>v${h.revision}　${names[h.status]}</b><span>${h.attempts} 次发送　${h.sent?"已确认":"待确认"}</span></div>`).join("")}`;
}
function selectFirst(){
  const p=filtered()[(page-1)*pageSize];
  current=p?.serial;
  history.replaceState(null,"",current?"#trace/"+current:"#trace");
  renderList();
  detail(current);
}
$("query").oninput=$("filter").onchange=()=>{page=1; selectFirst();};
$("prev").onclick=()=>{page--;selectFirst();};
$("next").onclick=()=>{page++;selectFirst();};
async function showParts(serial,reset){
  if(reset){$("query").value="";$("filter").value="all";}
  parts=(await api("products")).items;
  const rows=filtered();
  current=serial||(rows.some(p=>p.serial==="GL-0042")?"GL-0042":rows[0]?.serial);
  let idx=rows.findIndex(p=>p.serial===current);
  if(idx<0 && parts.some(p=>p.serial===current)){
    $("query").value="";$("filter").value="all";
    idx=parts.findIndex(p=>p.serial===current);
  }
  page=Math.max(1,Math.floor(idx/pageSize)+1);
  renderList();
  if(idx<0){
    ++detailNumber;
    $("details").innerHTML=blank("没有找到该序列号");
    return;
  }
  await detail(current);
}
async function showQuality(){
  const {delivery:b,batches,rejects}=await api("quality");
  const sum=key=>batches.reduce((n,s)=>n+s[key],0);
  const a=sum("accepted"),du=sum("duplicate"),r=sum("rejected");
  $("q-kpis").innerHTML=card("接收总量",a+du+r,"条",batches.length+" 个导入批次","db")+
    card("有效入库",a,"条","含加工与报警事件","check","teal")+
    card("重复消息",du,"条","相同 ID 且内容一致","copy","blue")+
    card("异常隔离",r,"条","未进入生产指标","warn","orange");
  const source={"late":"迟到补录","validation":"异常注入"};
  $("batches").innerHTML=`<table><thead><tr><th>批次</th><th>来源</th><th>入库</th><th>重复</th><th>隔离</th></tr></thead><tbody>${batches.map(q=>`<tr><td>#${q.id}</td><td>${esc(source[q.source]||q.source)}</td><td>${q.accepted}</td><td>${q.duplicate}</td><td>${q.rejected}</td></tr>`).join("")}</tbody></table>`;
  $("delivery").innerHTML=`<div class="counts">${["已确认","待确认","曾重试"].map((n,i)=>`<div>${n}<strong>${[b.sent,b.pending,b.retried][i]}</strong></div>`).join("")}</div>
    <div class="meta">同一序列号可产生多个版本。重试按原版本发送。</div>`;
  const reasons={station:"工位未知",duration:"加工时长无效",order_conflict:"工单冲突",event_conflict:"事件 ID 冲突",schema:"字段不匹配",timestamp:"时间戳无效",reading:"读数无效",alarm:"报警字段无效",identity:"标识无效",event_id:"事件标识无效"};
  $("rejects").innerHTML=rejects.map(q=>`<details><summary>${esc(reasons[q.reason]||q.reason)} <span>${esc(q.reason)}　× ${q.occurrences}</span></summary><pre>${esc(JSON.stringify(JSON.parse(q.raw),null,2))}</pre></details>`).join("")||blank("暂无隔离记录");
}
function navigate(){
  pause();
  const [hash,serial]=location.hash.slice(1).split("/");
  const target=["trace","quality"].includes(hash)?hash:"overview";
  const reset=$("trace").hidden||!serial;
  document.querySelectorAll("main section").forEach(n=>n.hidden=n.id!==target);
  document.querySelectorAll("nav a").forEach(n=>n.classList.toggle("active",n.hash==="#"+target));
  if(target==="overview") refresh();
  if(target==="trace") showParts(serial,reset);
  if(target==="quality") showQuality();
  if(reset) window.scrollTo(0,0);
}
window.onhashchange=navigate;
navigate();
