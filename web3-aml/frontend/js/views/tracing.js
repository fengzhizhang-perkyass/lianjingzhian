import { $, $$, escape as e, metric } from '../dom.js';
import { api, amount, amountHTML, sourceSummary, ctx, scope, job, available, ASSETS, assetTitle, facts, stamp, short, showError, locationText, tracePosition, eventSubject, isZero } from '../offline.js';
import { createGraph } from '../funds-graph.js';
import { goWorkspace } from '../router.js';

let graph, controller, form, callback, ready, request, previous, timezone=0;
let chooseScope;
const selectedCoins=()=>ctx.asset==='ALL'?available():[ctx.asset];
const assetField=(asset,k)=>asset+'_'+k;
function rangesDisabled(value){
  for(const node of $$('.seed-range',form))node.disabled=value;
}
const field=k=>form.elements.namedItem(k);
const dates=['observation_start','start','seed_end','end'];
const timeInput=t=>stamp(t,timezone).replace(' ','T');
const timestamp=v=>Date.parse(v+'Z')/1000-timezone*3600;
const dt=(name,label,t)=>`<label>${label}<input type="datetime-local" step="1" name="${name}" required value="${timeInput(t)}"></label>`;
const num=(name,label,value='',attr='step="any" min="0"')=>`<label>${label}<input type="number" name="${name}" ${attr} value="${e(value)}"></label>`;
const choice=r=>`<option data-asset="${e(r.asset||ctx.asset)}" value="${e(r.event_id)}">${e(r.seed_id||locationText(r))} · ${e(amount(r.amount))} ${e(r.asset||ctx.asset)} · ${e(short(r.src))} → ${e(short(r.dst))} · ${e(stamp(r.time))} UTC</option>`;
const aggregate='<option value="">汇总全部匹配起点</option>';
export function resetTrace(){
  controller?.abort();controller=undefined;
  graph?.destroy();graph=null; ready=null;request=null;previous=null;form=null;ctx.traceBusy=false;
  $('#trace-tabs').replaceChildren();$('#trace-stage').replaceChildren();ctx.traceFailed=false;$('#back-report').hidden=true;
}
export function locateEvidence(data){
  if(!graph)return;
  const found=graph.highlight(data,true);
  const events=(ctx.trace?.events||[]).filter(r=>data.event_ids?.includes(r.event_id)&&!r.visible);
  const panel=$('#located-events');panel.hidden=!events.length;
  panel.innerHTML=events.length?`<p>以下证据低于当前展示门槛，暂时展开原始事件。</p>${facts(events)}`:'';
  (events.length&&!found?panel:$('#trace-graph')).scrollIntoView({block:'nearest'});
}
export function showTrace(result) {
  if(!form)return;
  const s=result.summary;
  $('#trace-results').hidden=false;
  if(matchMedia('(max-width:1080px)').matches)$('.trace-controls').open=false;
  $('#trace-blank').hidden=true;
  $('#trace-message').textContent=result.message || '';
  const receipts=result.upstream?.roots||[],seeds=result.seeds||[];
  const preset=result.params?.mode==='case';
  const intent=preset?(result.original_case?'币安案复盘':'自定义追踪 · 案件起点'):'资金追踪';
  const origin=!seeds.length?receipts.length+' 笔直接入账':seeds.length===1?(seeds[0].seed_id||'')+' 单笔视图':seeds.length+' 笔起点';
  $('#trace-context').textContent=`${intent} · ${assetTitle(result.asset)} · ${origin} · 已追踪上游 ${s.upstream_hops} 跳 / 下游 ${s.downstream_hops} 跳`;
  $('#trace-statistics').innerHTML=[['正归因事件',s.event_count],['展示事件',s.visible_count],['地址',result.nodes.length],['有向连线',result.edges.length],['追踪深度',Math.max(s.max_hops??0,s.upstream_hops??0)+' 跳'],['终点记录',s.endpoint_count??result.endpoints.length]].map(x=>metric(...x)).join('');
  $('#trace-seed').textContent=sourceSummary(result);
  graph?.destroy();
  graph=createGraph($('#trace-graph'),result,{threshold:+field('risk_threshold').value});
  const updateCount=()=>$('#anchor-count').textContent=+field('risk_threshold').value===0?'风险锚点 · 已关闭':'达到风险锚点门槛 · '+result.nodes.filter(n=>n.score!=null&&n.score>=+field('risk_threshold').value).length+' 个地址';
  updateCount();
  field('risk_threshold').oninput=()=>{if(field('risk_threshold').validity.valid){graph.setThreshold(+field('risk_threshold').value);updateCount();}};
  const ledgers=s.by_asset||{[result.asset]:s};
  $('#trace-ledger').innerHTML=`<section class="panel reconciliation"><h3>分币种资金对账</h3>
    <div class="table-scroll"><table><thead><tr><th>币种</th><th>上游已核对</th><th>未确定来源</th><th>下游新增归因</th><th>下游终点</th><th>对账结果</th></tr></thead>
    <tbody>${Object.entries(ledgers).map(([asset,row])=>`<tr><th>${e(asset)}</th>${[row.upstream_known,row.upstream_unknown,row.added,row.endpoint].map(v=>`<td>${amountHTML(v)}</td>`).join('')}<td>${row.reconciled?'已核对':'待核对'}</td></tr>`).join('')}</tbody></table></div>
    <p class="muted">上下游分别核算，金额不相加。去重手续费 ${amountHTML(s.fee_eth)} ETH</p></section>`;
  for(const [label,rows] of [[seeds.length?'资金起点':'直接入账',seeds.length?seeds:receipts],['上游来源核对',result.upstream?.ledger],['上游分配记录',result.upstream?.allocations],['上游停止原因',result.upstream?.stops],['下游归因账本',result.ledger],['终点与停止原因',result.endpoints]]){
    if(!rows?.length)continue;
    const block=document.createElement('details');block.className='detail-panel';
    block.innerHTML=`<summary>${label} · ${rows.length}</summary><div></div>`;
    let offset=0;
    const render=()=>{
      const el=$('div',block);
      el.innerHTML=facts(rows.slice(offset,offset+30))+(rows.length>30?`<div class="flow-row"><button class="secondary" data-prev ${offset?'':'disabled'}>上一页</button><span>${offset/30+1} / ${Math.ceil(rows.length/30)}</span><button class="secondary" data-next ${offset+30>=rows.length?'disabled':''}>下一页</button></div>`:'');
      if(rows.length>30)for(const [key,delta] of [['prev',-30],['next',30]])$('[data-'+key+']',el).onclick=()=>{offset+=delta;render();block.scrollIntoView({block:'start'});};
    };
    block.ontoggle=()=>{if(block.open&&!$('div',block).hasChildNodes())render();};
    $('#trace-ledger').append(block);
  }
  $('#open-report').onclick=()=>goWorkspace('report');
}
function filters(asset,p,preset){
  const params=p.asset_params?.[asset]||(p.asset===asset?p:{});
  const min=asset==='ETH'?(preset?'1':'0.001'):'100';
  const key=k=>assetField(asset,k);
  return `<details class="asset-filters" open><summary>${asset} 金额参数</summary>
    <fieldset class="seed-range"><legend>起始交易金额 · ${asset}</legend><div class="pair">
    ${num(key('min_amount'),'最低',params.min_amount??'')}${num(key('max_amount'),'最高',params.max_amount??'')}
    <label class="check"><input type="checkbox" name="${key('min_inclusive')}" ${params.min_inclusive===false?'':'checked'}>含下限</label>
    <label class="check"><input type="checkbox" name="${key('max_inclusive')}" ${params.max_inclusive===false?'':'checked'}>含上限</label></div></fieldset>
    <div class="pair">${num(key('min_tracked_amount'),'最低归因',params.min_tracked_amount??min)}
    ${num(key('display_min'),'最低展示',params.display_min??min)}</div></details>`;
}
function build(initial){
  const preset=ctx.mode==='case',batch=ctx.batches.find(b=>b.batch_id===ctx.batch_id)||{},c=preset?ctx.case:batch;
  const p=initial||ctx.trace?.params||{},coins=selectedCoins();
  $('#trace-tabs').innerHTML=['ALL',...ASSETS].map(asset=>`<button type="button" data-trace-asset="${asset}" aria-pressed="${asset===ctx.asset}" ${asset!=='ALL'&&!available().includes(asset)?'disabled title="当前批次未导入"':''}>${assetTitle(asset)}</button>`).join('');
  $('#trace-context').textContent=preset?'币安案复盘 · 核对指定入账的上游来源及后续去向':'按币种独立核算，向上追溯来源，向下查看去向。';
  $('#trace-stage').innerHTML=`<details class="trace-controls" open><summary>资金追踪 · ${assetTitle(ctx.asset)}</summary>
    <form id="trace-form">
    <label>起始地址或交易哈希<input id="trace-origin" name="origin" required placeholder="0x…" value="${e(ctx.address)}" autocomplete="off"></label>
    <div class="flow-row split"><button type="button" class="text-button" id="preview-seeds">预览匹配起点</button><button type="button" class="text-button" id="reset-trace">还原预设</button></div>
    <label>追踪视图<select name="event_id" id="seed-select">${preset?aggregate+(ctx.case.assets[ctx.asset]||[]).map(choice).join(''):ctx.event_id?`<option value="${e(ctx.event_id)}">已选择单笔</option>`:aggregate}</select></label>
    <p id="seed-info" class="muted" role="status"></p><details id="seed-records" hidden><summary>核对匹配事件</summary><div></div></details>
    <label>时间基准<select name="timezone"><option value="0">UTC</option><option value="8">北京时间</option></select></label>
    ${dt('observation_start','数据观察起点',p.observation_start??batch.start)}${dt('start','起点筛选开始',p.start??c.start)}${dt('seed_end','起点筛选截止（不含）',p.seed_end??c.seed_end??c.end)}${dt('end','向后追踪截止（不含）',p.end??c.end)}
    <div class="pair">${num('upstream_hops','上游跳数','upstream_hops' in p?p.upstream_hops??'':1,'min="1" step="1" placeholder="不限"')}
    ${num('downstream_hops','下游跳数',p.downstream_hops??'','min="1" step="1" placeholder="不限"')}</div>
    <small>留空表示不限跳数，追踪受观察时间与停止条件约束。</small>
    ${num('risk_threshold','风险锚点门槛',p.risk_threshold??0,'id="risk-threshold" min="0" max="100" step="any" required')}
    <small>0 分关闭高亮。仅标记综合分达到门槛的地址。</small>
    <details class="advanced"><summary>高级设置 <span id="changed-count"></span></summary>
      ${coins.map(a=>filters(a,p,preset)).join('')}
      ${num('max_outgoing_per_node','单地址最大展开数',p.max_outgoing_per_node??200,'min="1" required')}
      ${num('supernode_tx_threshold','高频地址停止阈值',p.supernode_tx_threshold??3000,'min="1" required')}
      <label>服务商停止规则<select name="strict_services"><option value="false">允许已核实路由器同笔中继</option><option value="true">严格停止</option></select></label>
      <label>事件位置（哈希检索）<input name="location" placeholder="${ctx.asset==='ETH'?'root 或 [0,1]':'日志索引或 ETH 调用路径'}"></label>
    </details>
    <p id="trace-error" class="error" role="alert"></p><div class="task-state" id="trace-job" hidden></div>
    <button id="trace-button" class="primary">开始追踪 →</button></form></details>
    <div class="graph-workspace"><div class="empty-state" id="trace-blank"><h3>从一笔资金开始追踪</h3><p>输入地址或交易哈希，预览单笔与汇总视图。</p></div>
      <div id="trace-results" hidden><div class="metric-row" id="trace-statistics"></div>
        <div class="flow-row split"><b id="trace-seed"></b><span id="anchor-count"></span></div><p id="trace-message"></p>
        <div class="funds-graph" id="trace-graph"></div><div class="notice" id="located-events" hidden></div><div id="trace-ledger"></div>
        <div class="section-action"><p>引用当前资金链路与地址证据。</p><button class="primary" id="open-report">生成可信研判 →</button></div>
      </div></div>`;
  form=$('#trace-form');timezone=0;
  field('strict_services').value=String(p.strict_services??false);
  field('event_id').value=ctx.event_id||'';
  rangesDisabled(preset||!!ctx.event_id);
}
function inputParams(){
  const v=k=>field(k).value, origin=v('origin').trim().toLowerCase();
  const mode=origin===ctx.address&&!form.dataset.manual?ctx.mode:'address';
  const out={...scope(),mode,address:origin,scope:ctx.asset==='ALL'?'all':'single',assets:selectedCoins(),asset_params:{}};
  if(ctx.asset!=='ALL')out.asset=ctx.asset;
  if(v('event_id'))out.event_id=v('event_id');
  for(const k of dates)out[k]=timestamp(v(k));
  for(const k of ['upstream_hops','downstream_hops'])out[k]=v(k)?+v(k):null;
  for(const k of ['max_outgoing_per_node','supernode_tx_threshold','risk_threshold'])out[k]=+v(k);
  for(const asset of selectedCoins()){
    const params=out.asset_params[asset]={},key=k=>assetField(asset,k);
    for(const k of ['display_min','min_tracked_amount'])if(v(key(k))!=='')params[k]=v(key(k));
    if(!$('.seed-range',form).disabled&&!out.event_id){
      for(const k of ['min_amount','max_amount'])if(v(key(k))!=='')params[k]=v(key(k));
      for(const k of ['min_inclusive','max_inclusive'])params[k]=field(key(k)).checked;
    }
  }
  out.strict_services=v('strict_services')==='true';
  return out;
}
async function getSeeds(signal) {
  const params=inputParams(),hash=/^0x[0-9a-f]{64}$/.test(params.address);
  const s=field('event_id'),preset=params.mode==='case';
  let data;
  if(hash){
    const rows=[];
    for(const asset of params.assets){
      let offset=0,page;
      do{
        page=await api('transfers',{...scope(asset),tx_hash:params.address,positive_only:true,offset,limit:500},undefined,signal);
        rows.push(...page.items.map(item=>({...item,asset})));offset+=page.items.length;
      }while(page.items.length&&offset<page.total);
    }
    const location=field('location').value.trim().replaceAll(' ','');
    const items=rows.filter(r=>!location||location===String(r.log_index??(tracePosition(r.trace_address))).replaceAll(' ',''));
    if(!items.length)throw Error('当前币种和事件位置下没有匹配的正金额转移。');
    const selected=items.length===1?items[0]:items.find(r=>r.event_id===params.event_id);
    s.innerHTML='<option value="">请选择具体事件</option>'+items.map(choice).join('');
    s.value=selected?.event_id||'';
    if(!selected){$('#seed-records').hidden=false;$('#seed-records div').innerHTML=facts(items);throw Error('同一哈希匹配多笔转移，请选择具体事件。');}
    Object.assign(params,{mode:'event',address:eventSubject(selected),event_id:selected.event_id,scope:'single',asset:selected.asset,assets:[selected.asset],asset_params:{[selected.asset]:params.asset_params[selected.asset]}});
  }else if(params.scope==='all'&&params.event_id){
    const asset=s.selectedOptions[0].dataset.asset;
    if(!asset)throw Error('请先选择该事件所在币种。');
    Object.assign(params,{scope:'single',asset,assets:[asset],asset_params:{[asset]:params.asset_params[asset]}});
  }
  if(isZero(params.address))throw Error('零地址为协议占位。可输入铸造交易哈希，以实际收款方为对象追踪。');
  data=await api('traces/preview',{},params,signal);
  if(signal.aborted)return;
  if(!hash&&!preset&&!params.event_id)s.innerHTML=aggregate+data.items.map(choice).join('');
  else if(!hash&&!preset&&params.mode==='address'&&s.options.length===1) {
    const all={...params};delete all.event_id;
    const matches=await api('traces/preview',{},all,signal);
    s.innerHTML=aggregate+matches.items.map(choice).join('');s.value=params.event_id;
  }
  if(!hash&&params.mode==='event')s.innerHTML=data.items.map(choice).join('');
  const summary=Object.entries(data.by_asset||{}).map(([asset,row])=>`${asset} · ${row.total} 笔起点 / ${row.upstream_total??0} 笔上游核对`);
  $('#seed-info').textContent=[...summary,data.message].filter(Boolean).join('；');
  const records=$('#seed-records');
  records.hidden=!data.total&&!data.upstream_total;
  const render=()=>{$('div',records).innerHTML=facts({起点:data.items,上游核对:data.upstream_items});};
  $('div',records).replaceChildren();
  records.ontoggle=()=>{if(records.open)render();};
  if(records.open)render();
  return params;
}
export async function runTrace(previewOnly=false){
  if(!form||!form.reportValidity())return;
  controller?.abort();controller=new AbortController();
  const signal=controller.signal;
  $('#trace-error').textContent='';$('#trace-button').disabled=true;$('#trace-job').hidden=true;
  ctx.traceBusy=true;
  if(!previewOnly)ctx.traceFailed=true;
  try{
    const params=await getSeeds(signal);
    if(signal.aborted||previewOnly)return;
    const key=JSON.stringify(params);
    if(previous===key&&ctx.trace){ctx.traceFailed=false;showTrace(ctx.trace);return ctx.trace;}
    const data=await job('traces',params,$('#trace-job'),signal);
    if(signal.aborted)return;
    const rebuild=data.asset!==ctx.asset||ctx.address!==data.address||ctx.mode!==params.mode;
    ctx.traceFailed=false;
    previous=key;
    callback(data,params);
    if(rebuild){resetTrace();enterTrace(callback,false,chooseScope);}
    else showTrace(data);
    return data;
  }catch(err){if(!signal.aborted)showError($('#trace-error'),err);}
  finally{if(!signal.aborted){$('#trace-button').disabled=false;ctx.traceBusy=false;}}
}
export function enterTrace(done,auto=true,change=chooseScope,initial){
  chooseScope=change;
  if(ready){if(graph)requestAnimationFrame(()=>graph?.resize?.());return request;}
  ready=true;callback=done;build(initial);
  $('#trace-tabs').onclick=event=>{
    const asset=event.target.closest('[data-trace-asset]')?.dataset.traceAsset;
    if(!asset||asset===ctx.asset)return;
    const p=form.checkValidity()?inputParams():null;
    const origin=field('origin').value.trim();
    const changedOrigin=!!form.dataset.manual;
    const autoRun=!!ctx.address&&!changedOrigin;
    resetTrace();chooseScope(asset);
    enterTrace(done,autoRun,change,p);
    if(changedOrigin){field('origin').value=origin;field('origin').dispatchEvent(new Event('input',{bubbles:true}));}
  };
  form.onsubmit=ev=>{ev.preventDefault();request=runTrace();};
  $('#preview-seeds').onclick=()=>{request=runTrace(true);};
  $('#reset-trace').onclick=()=>{resetTrace();chooseScope(ctx.asset,true);enterTrace(done,true,change);};
  field('timezone').onchange=event=>{
    const values=dates.map(k=>timestamp(field(k).value));
    timezone=+event.target.value;dates.forEach((k,i)=>field(k).value=timeInput(values[i]));
  };
  form.oninput=event=>{
    const k=event.target.name;
    if(['timezone','risk_threshold'].includes(k))return;
    if(k==='origin'){
      if(ctx.mode==='case'&&!form.dataset.manual){
        const batch=ctx.batches.find(b=>b.batch_id===ctx.batch_id);
        for(const key of dates)field(key).value=timeInput(['observation_start','start'].includes(key)?batch.start:batch.end);
        for(const key of ['min_tracked_amount','display_min']){
          const control=field(assetField('ETH',key));
          if(control&&control.value==='1')control.value='0.001';
        }
      }
      form.dataset.manual='true';
      field('event_id').innerHTML=aggregate;
      $('#trace-context').textContent='自定义追踪 · 已修改起点，提交后更新资金图';
      rangesDisabled(false);
    }
    if(k!=='event_id')form.dataset.modified='yes';
    if(controller&&ctx.traceBusy){
      controller.abort();ctx.traceBusy=false;$('#trace-button').disabled=false;$('#trace-job').hidden=true;
    }
    $('#changed-count').textContent=$$('input,select',$('.advanced',form)).filter(x=>x.value!==(x.defaultValue??'false')).length+' 项已修改';
  };
  field('event_id').onchange=()=>{
    rangesDisabled(ctx.mode==='case'&&!form.dataset.manual||!!field('event_id').value);
    request=runTrace();
  };
  if(ctx.trace){showTrace(ctx.trace);if(!ctx.traceBusy&&ctx.mode==='address')request=runTrace(true);}
  else if(auto&&ctx.address)request=runTrace();
  return request;
}
