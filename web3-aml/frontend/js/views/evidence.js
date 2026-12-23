import { $, $$, escape as e } from '../dom.js';
import { ctx, scope, job, href, facts, assetTitle, stamp, showError, sourceSummary } from '../offline.js';
import { createGraph } from '../funds-graph.js';
import { goWorkspace } from '../router.js';
import { locateEvidence } from './tracing.js';

let graph,controller,opened;
export function resetReport(){
  graph?.destroy();graph=null;controller?.abort();controller=null;opened=null;
  $('#report-results').hidden=true;$('#report-empty').hidden=false;$('#report-job-stages').hidden=true;
  $('#report-address-error').textContent='';$('#direct-report-button').disabled=false;
  $('.evidence-panel').classList.remove('evidence-open');
}
export function renderReport(r){
  if(opened===r.report_id){graph?.resize?.();return;}
  opened=r.report_id;
  const archived=!!ctx.archivedTrace,trace=ctx.archivedTrace||ctx.trace||{},data=archived?trace:(r.graph||trace),ev=r.evidence;
  const keys=Object.keys(ev),panel=$('.evidence-panel');
  $('#report-empty').hidden=true;$('#report-results').hidden=false;
  $('#report-source').textContent=(archived?'历史快照 · 只读 · ':'')+(r.source==='llm'?'模型生成 · 证据已核验':'结构化证据模板')+' · '+assetTitle(r.asset);
  $('#report-id').textContent=r.report_id;
  $('#report-fallback').hidden=!r.fallback_reason;
  $('#report-fallback').textContent=r.fallback_reason?'已使用结构化证据模板。'+r.fallback_reason:'';
  const batch=ctx.batches.find(b=>b.batch_id===ctx.batch_id)||{};
  const p=trace.params||{},hops=v=>v==null?'不限':v+' 跳';
  const assets=(r.assets||trace.assets||[r.asset]).join('、');
  const start=p.mode==='case'?'币安案复盘'+(trace.original_case?'':' · 自定义追踪')+(p.event_id&&trace.seeds?.[0]?.seed_id?' · '+trace.seeds[0].seed_id:''):p.event_id?'单笔交易':'地址调查';
  const coverage=archived&&r.subtitle?r.subtitle:`${r.address} · SA-DCF\n${batch.name||ctx.batch_id} · ${assets} · ${start}\n观察时间 ${stamp(p.observation_start??batch.start)} 至 ${stamp(p.end??batch.end)} UTC · 上游 ${hops(p.upstream_hops)} · 下游 ${hops(p.downstream_hops)}`;
  $('#report-scope').textContent=coverage+'\n'+sourceSummary(trace);
  const holder=$('#report-graph');
  holder.innerHTML=`<div class="flow-row split"><h3>关键资金链路</h3><button class="text-button" id="open-full">查看完整图 →</button></div><div class="funds-graph compact"></div>
    <small>图中展示 ${(data.edges||[]).reduce((sum,row)=>sum+(row.event_ids?.length||0),0)} 笔事件，追踪账本共 ${trace.summary?.event_count??data.events?.length??0} 笔。</small>`;
  const text=$('#report-statements');
  text.innerHTML=r.paragraphs.map((p,i)=>`<section class="report-paragraph ${p.focus?'focus-paragraph':''}"><h3>${e(p.title||'研判 '+(i+1))}</h3><p>${e(p.text)}</p><div class="flow-row"><span>核对证据</span>
    ${[...new Set(p.evidence_ids)].map(id=>`<button class="citation" data-evidence="${e(id)}" title="${e(ev[id]?.title)}">${e(id)}</button>`).join('')}</div></section>`).join('');
  const picker=$('#evidence-select'),target=$('#evidence-content');
  picker.innerHTML=keys.map(id=>`<option value="${e(id)}">${e(id)} · ${e(ev[id].title)}</option>`).join('');
  let last;
  function select(id,open=true){
    const item=ev[id];if(!item)return;
    picker.value=id;if(open)graph?.highlight(item);
    if(open)panel.classList.add('evidence-open');
    $$('[data-evidence]',text).forEach(b=>b.setAttribute('aria-pressed',String(open&&b.dataset.evidence===id)));
    target.innerHTML=`<h3>${e(id)} · ${e(item.title)}</h3>${item.event_ids?.length||item.addresses?.length?'<button class="secondary" id="locate-in-trace">在追踪图中定位 →</button>':''}${facts(item.data)}`;
    if($('#locate-in-trace')){
      if(archived)$('#locate-in-trace').textContent='在历史快照中定位 →';
      $('#locate-in-trace').onclick=()=>toTrace(item);
    }
    panel.scrollTop=0;
  }
  async function toTrace(item){
    const y=window.scrollY;panel.classList.remove('evidence-open');
    if(archived){
      graph?.highlight(item,true);
      holder.scrollIntoView({block:'center'});
      return;
    }
    await goWorkspace('trace');$('#back-report').hidden=false;
    $('#back-report').onclick=async()=>{await goWorkspace('report');window.scrollTo({top:y,behavior:'instant'});};
    if(item)locateEvidence(item);
  }
  if(archived){
    $('h3',holder).textContent='历史资金图 · 仅展示原始快照';
    $('#open-full').hidden=!data.nodes?.length;
    $('#open-full').textContent='全屏查看快照';
    $('#open-full').onclick=()=>$('[data-full]',holder)?.click();
  }else $('#open-full').onclick=()=>toTrace();
  text.onclick=event=>{const b=event.target.closest('[data-evidence]');if(b){last=b;select(b.dataset.evidence);}};
  picker.onchange=()=>select(picker.value);
  $('#return-statement').onclick=()=>{panel.classList.remove('evidence-open');last?.focus({preventScroll:true});};
  graph?.destroy();
  graph=createGraph($('.funds-graph',holder),{...data,address:r.address,asset:r.asset,assets:r.assets||trace.assets,trace_id:r.trace_id},{compact:true,onSelect:payload=>{
    const match=keys.find(k=>ev[k].event_ids?.some(id=>payload.event_ids.includes(id)))||keys.find(k=>ev[k].addresses?.some(a=>payload.addresses.includes(a)));
    if(match)select(match);
    else{panel.classList.add('evidence-open');target.innerHTML='<h3>链路快照</h3>'+facts({地址:payload.addresses,事件:(data.events||[]).filter(x=>payload.event_ids.includes(x.event_id))});}
  }});
  select(keys[0],false);
  const base='reports/'+encodeURIComponent(r.report_id);
  $('#report-downloads').innerHTML=[['md','Markdown 报告'],['txt','文本报告'],['evidence','证据 JSON'],['bundle','审计包 ZIP']].map(([format,label])=>`<a class="secondary" download href="${href(base+(format==='bundle'?'/bundle':'/export?format='+format))}">${label}</a>`).join('');
}
export function setupReport(prepare,done){
  $('#report-address-form').onsubmit=async event=>{
    event.preventDefault();
    const address=$('#report-address-input').value.trim().toLowerCase();
    const button=$('#direct-report-button'),err=$('#report-address-error');
    err.textContent='';button.disabled=true;
    controller?.abort();controller=new AbortController();const signal=controller.signal;
    try{
      const pending=$('#report-job-stages');
      pending.hidden=false;pending.textContent='正在核对所选地址与资金追踪范围…';
      const trace=await prepare(address);
      if(signal.aborted)return;
      const data=await job('reports/from-address',{...scope(),address,mode:$('#report-mode').value,trace_id:trace?.trace_id},$('#report-job-stages'),signal);
      if(signal.aborted)return;
      await done(data,signal);
      if(!signal.aborted){renderReport(data);$('#report-results').scrollIntoView({block:'start'});}
    }catch(error){if(!signal.aborted)showError(err,error);}
    finally{if(!signal.aborted){button.disabled=false;$('#report-job-stages').hidden=true;}}
  };
  document.addEventListener('keydown',ev=>{if(ev.key==='Escape')$('.evidence-panel').classList.remove('evidence-open');});
}
