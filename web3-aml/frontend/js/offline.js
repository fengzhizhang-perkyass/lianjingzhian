import { $, escape as e, riskScoreHTML, table, toast } from './dom.js';

export const ctx = {batch_id:'builtin', asset:'ALL', batches:[], address:'', mode:'address', event_id:null, epoch:0};
export const ASSETS=['USDT','USDC','ETH'];
export const available=()=>ASSETS.filter(a=>ctx.batches.find(b=>b.batch_id===ctx.batch_id)?.assets.includes(a));
export const scope = asset => ({batch_id:ctx.batch_id,...(asset?{asset}:{})});
export const assetTitle=asset=>asset==='ALL'?'全部币种':asset;
export const short = v => v?.length > 19 ? v.slice(0,8)+'…'+v.slice(-7) : v || '—';
export function sourceSummary(trace){
  const receipts=trace.upstream?.roots||[],seeds=trace.seeds||[];
  const incoming=!seeds.length&&receipts.length>0;
  const rows=incoming?receipts:seeds;
  const labelByAccount=new Map((trace.nodes||[]).map(n=>[n.address,n.label?.entity_name]));
  const senders=[...new Set(rows.map(r=>r.src).filter(Boolean))];
  if(!senders.length)return '当前范围内没有符合筛选条件的资金起点';
  return (incoming?'上游付款方':'资金起点')+' · '+senders.slice(0,5).map(a=>labelByAccount.get(a)||short(a)).join('、')+(senders.length>5?' 等 '+senders.length+' 个地址':'');
}
export const stamp = (v,offset=0) => v == null || v === '' || !Number.isFinite(+v) ? '—' :
  new Date((+v+offset*3600)*1000).toISOString().slice(0,19).replace('T',' ');
// Keep decimal amounts as strings. Even a small transfer may carry 50 significant digits.
function plain(v) {
  const m=String(v??'').match(/^([+-]?)(\d+)(?:\.(\d*))?(?:e([+-]?\d+))?$/i);
  if(!m||Math.abs(+m[4]||0)>500)return null;
  const d=m[2]+(m[3]||''), p=m[2].length+(+m[4]||0);
  return [m[1],p<=0?'0':d.slice(0,p).padEnd(p,'0').replace(/^0+(?=\d)/,''),p<0?'0'.repeat(-p)+d:d.slice(p)];
}
export function amount(v){
  const parsed=plain(v);
  if(!parsed)return '—';
  const [sign,n,d]=parsed;
  if(n==='0'&&!/[1-9]/.test(d))return '0';
  if(n==='0'&&!/[1-9]/.test(d.slice(0,6)))return sign==='-'?'>-0.000001':'<0.000001';
  const places=n==='0'?6:2;
  const rounded=(BigInt(n+d.slice(0,places).padEnd(places,'0'))+(d[places]>='5'?1n:0n)).toString().padStart(places+1,'0');
  const integer=rounded.slice(0,-places).replace(/\B(?=(\d{3})+(?!\d))/g,',');
  const fraction=places===2?rounded.slice(-places):rounded.slice(-places).replace(/0+$/,'');
  return sign+integer+(fraction?'.'+fraction:'');
}
export function amountHTML(v,actual){
  if(!plain(v))return '—';
  const normalized=x=>plain(x)?.join('.').replace(/0+$/,'');
  const approx=actual!=null&&amount(actual)===amount(v)&&normalized(actual)!==normalized(v);
  return `<button type="button" class="amount-value" data-precise="${e(v)}" aria-label="查看并复制精确值 ${e(v)}" title="${e(v)} · 点击复制">${approx?'约 ':''}${e(amount(v))}</button>`;
}
export function setupAmounts(){
  document.addEventListener('click',async ev=>{
    const button=ev.target.closest('[data-precise]');
    if(!button)return;
    const value=button.dataset.precise;
    try{await navigator.clipboard.writeText(value);toast('已复制精确值 '+value);}
    catch{window.prompt('复制精确值',value);}
  });
}
export function href(path,params={}) {
  const q=new URLSearchParams();
  for(const [k,v] of Object.entries(params)) if(v != null && v !== '') q.set(k,v);
  return '/api/'+path+(q.size?'?'+q:'');
}
export async function api(path, params={}, data, signal) {
  const file = data instanceof File;
  const res=await fetch(href(path,params),{signal,method:data ? 'POST':'GET',
    headers:data && !file ? {'Content-Type':'application/json'} : {},
    body:file ? data : JSON.stringify(data)});
  const out=await res.json().catch(()=>null);
  if(!res.ok || out == null){
    const msg=out?.detail||out?.message;
    throw Error(typeof msg==='string'?msg:msg?.[0]?.msg||'请求失败，请检查数据和服务状态（'+res.status+'）');
  }
  return out;
}
export async function job(path,data,box,signal) {
  let jobId, stopped=false;
  box.hidden=false;
  box.innerHTML='<span role="status">正在提交…</span> <button type="button" class="text-button">取消</button>';
  const stop=async()=> {
    if(!jobId || stopped)return;
    stopped=true;
    try { await api('jobs/'+jobId+'/cancel',{},{}); } catch(err) { toast(err.message); }
  };
  $('button',box).disabled=true;
  try {
    const reply=await api(path,{},data,signal);
    if(!reply.job_id)return reply;
    jobId=encodeURIComponent(reply.job_id);
    $('button',box).disabled=false;
    $('button',box).onclick=stop;
    signal?.addEventListener('abort',stop,{once:true});
    while(!signal?.aborted) {
      const r=await api('jobs/'+jobId,{},undefined,signal);
      if(r.status==='completed')return r.result;
      if(['failed','cancelled'].includes(r.status))throw Error(r.message || '任务已取消');
      $('span',box).textContent= r.message || '处理中…';
      await new Promise(resolve=>setTimeout(resolve,550));
    }
    throw new DOMException('任务已取消','AbortError');
  } finally {
    signal?.removeEventListener('abort',stop);
    if(!signal?.aborted)box.hidden=true;
  }
}
const names={
  first_detected_time:'首次大额事件（UTC）',first_amount:'首次大额金额',first_direction:'首次大额方向',first_event_id:'首次大额事件键',signal:'行为信号',transfers:'相关转移',split_events:'拆分事件',merge_events:'汇合事件',peers:'共同交易对手',seeds:'起点清单',event:'原始转移',labels:'来源标签',edges:'有向关系',endpoints:'终点记录',target_amount:'核对目标金额',root_event_id:'来源起点',parent_event_id:'父事件',child_event_id:'子事件',
  action_count:'交易动作数',tx_count:'独立交易数',peer_count:'交易对手数',span_seconds:'活动跨度（秒）',feature_coverage:'可用特征占比',reference_support:'参照样本支持度',window_coverage:'时间窗口覆盖率',baseline:'修正基准分',
  window_in:'窗口转入',window_out:'窗口转出',ratio:'流转比例',out_peers:'收款方数',seconds:'时间窗口（秒）',counterparties:'交易对手',actor:'分析对象',event_details:'事件明细',scope:'分析范围',n:'样本数',percentile:'经验分位',p995:'99.5% 分位金额',maximum:'单笔最大金额',threshold:'参照线',
  confidence_detail:'置信度依据',risk_label:'风险标签',overall_rank:'全批次排名',rank:'排名',analysis:'地址风险分析',params:'追踪参数',asset_params:'分币种参数',observed_start:'观察期起点',observed_end:'观察期截止',
  layer:'层级',layers:'分币种层级',reasons:'停止原因',is_seed:'起点标记',source_amount:'来源金额',unknown_amount:'未确定金额',known_amount:'已核对金额',event_order:'事件位置',address_count:'地址数',summary:'汇总',reconciled:'对账完成',
  upstream:'上游',downstream:'下游',roots:'直接来源',allocations:'来源分配',ledger:'账本',stops:'停止记录',balance:'可核对余额',display_min:'最低展示金额',min_tracked_amount:'最低归因金额',min_amount:'最低金额',max_amount:'最高金额',min_inclusive:'含下限',max_inclusive:'含上限',mode:'调查方式',strict_services:'服务商严格停止',risk_threshold:'风险锚点门槛',
  max_outgoing_per_node:'单地址最大展开数',supernode_tx_threshold:'高频停止阈值',max_hops:'原任务最大跳数',
  model_score:'模型风险分',adjusted_score:'置信度修正分',confidence:'评分置信度',behavior_score:'行为异常分',statistics:'统计异常检测',anomalies:'重大异常行为',
  direction:'方向',upstream_amount:'上游归因',downstream_amount:'下游归因',upstream_known:'已核对来源',upstream_unknown:'未确定来源',in_amount:'转入总额',out_amount:'转出总额',
  observation_start:'数据观察起点',seed_end:'起点筛选截止',downstream_hops:'下游跳数',upstream_hops:'上游跳数',by_asset:'分币种核算',assets:'币种范围',
  address:'地址',category:'类别',entity_name:'实体',address_role:'角色',address_type:'地址类型',source:'来源',chain_id:'网络',label:'标签',
  score:'风险分',level:'等级',name:'名称',value:'值',contribution:'贡献值',factors:'主要因素',features:'特征',groups:'分组',activity:'活动',
  tx_hash:'交易哈希',src:'付款地址',dst:'收款地址',time:'时间（UTC）',amount:'实际金额',asset:'币种',attributed_amount:'归因金额',event_id:'事件键',
  raw_amount:'最小单位金额',source_row:'来源行',action:'动作',block:'区块',block_number:'区块',trace_address:'调用路径',log_index:'日志位置',
  src_score:'付款方风险分',dst_score:'收款方风险分',points:'分值',detail:'依据',rules:'命中规则',parent_ids:'上游来源',
  hops:'跳数',parents:'父事件',contributions:'起点贡献',visible:'满足展示门槛',added:'新增金额',covered:'上游已覆盖',trigger_event_id:'触发事件',hop:'跳数',depth:'深度',reason:'停止原因',fee:'所属交易手续费',fee_eth:'所属交易手续费（ETH）',seed_id:'起点',event_ids:'事件键',start:'起始时间',end:'结束时间',
  base_value:'基准值',raw_margin:'原始输出',source_rows:'来源行',in_count:'转入笔数',out_count:'转出笔数',zero_count:'零金额笔数',member_count:'成员数',edge_count:'关系数',
  group_id:'群组编号',group_score:'结构分',topology_density:'密度',member_addresses:'成员地址',internal_edges:'内部关系',trace_id:'追踪标识',batch_id:'批次',
};
export function facts(data,depth=0,parent='') {
  if(data == null || data === '')return '—';
  if(typeof data==='boolean')return data?'是':'否';
  if(typeof data !== 'object')return e(data);
  if(Array.isArray(data) && data.every(v=>typeof v !== 'object'))return data.map(e).join('、')||'—';
  const entries=Object.entries(data).filter(([k,v])=>!/version|fingerprint|model_id|snapshot_id|rule_id|sha256|revision/i.test(k)&&v!=null);
  return entries.length ? '<dl class="fact-list">'+entries.map(([k,v])=>{
    const key=Array.isArray(data)?'记录 '+(+k+1):names[k] || k;
    const isAmount=k!=='raw_amount'&&(/(^amount$|_amount$|^added$|^covered$|^upstream_known$|^upstream_unknown$|^unknown$|^known$|^balance$|^fee_eth$|^window_in$|^window_out$|^p995$|^maximum$|^display_min$|^endpoint$)/.test(k)||parent==='contributions');
    const content=isAmount&&plain(v)
      ? amountHTML(v,k==='attributed_amount'?data.amount:null)
      : /^(confidence|percentile|feature_coverage|reference_support|window_coverage|ratio)$/.test(k)&&plain(v)?(Number(v)*100).toFixed(2)+'%'
      : /^(model_score|behavior_score|adjusted_score|score|points|baseline)$/.test(k)&&plain(v)?riskScoreHTML(v)
      : /^(scope|asset|mode)$/.test(k)&&typeof v==='string'?e(({ALL:'全部币种',all:'全部币种',single:'单币种',address:'普通地址',case:'案件复盘',event:'指定事件'})[v]||v)
      : (k==='direction'||k==='first_direction')?e(({in:'转入',out:'转出',upstream:'上游',downstream:'下游',both:'双向'})[v]||v)
      : typeof v==='object' && (depth>0 || Array.isArray(v) && v.length>4)
      ? `<details><summary>展开（${Object.keys(v).length}）</summary>${facts(v,depth+1,k)}</details>`
      : /^(time|start|end|seed_end|observation_start|observed_start|observed_end|trigger_time|first_detected_time)$/.test(k) && Number.isFinite(+v)?stamp(v):facts(v,depth+1,k);
    return `<div><dt>${e(key)}</dt><dd>${content}</dd></div>`;
  }).join('')+'</dl>':'—';
}
export const isZero=a=>/^0x0{40}$/i.test(a);
export const eventSubject=row=>isZero(row.src)?row.dst:row.src;
export const addressLink=a=>isZero(a)?'<span title="协议占位地址">零地址</span>':`<button class="text-button mono" title="${e(a)}" data-address="${e(a)}">${e(short(a))}</button>`;
export function tracePosition(value){
  if(!value || value==='[]'|| !value.length)return 'root';
  return (typeof value==='string'?value:JSON.stringify(value)).replaceAll(' ','');
}
export const locationText=r=>r.log_index!=null?'日志 '+r.log_index:'调用 '+tracePosition(r.trace_address);
export function transferTable(target,rows,asset) {
  const cols=[
    {label:'时间（UTC）',render:r=>e(stamp(r.time))},{label:'转出方',render:r=>addressLink(r.src)},{label:'接收方',render:r=>addressLink(r.dst)},
    {label:'金额 · '+asset,render:r=>amountHTML(r.amount)},
    {label:'规则分',render:r=>riskScoreHTML(r.score)},
    {label:'操作',render:r=>`<div class="flow-row nowrap"><button type="button" class="text-button" data-asset="${e(asset)}" data-detail="${e(r.event_id)}" data-hash="${e(r.tx_hash)}">明细</button>
      <button type="button" class="text-button" data-asset="${e(asset)}" data-event="${e(r.event_id)}" data-sender="${e(eventSubject(r))}" title="${isZero(r.src)?'铸造事件，以收款方作为当前对象':'追踪本笔转移'}" ${Number(r.amount)>0&&!isZero(eventSubject(r))?'':'disabled'}>追踪</button></div>`}
  ];
  table(target,cols,rows);
}
export function showError(el,err) {
  if(err.name==='AbortError')return;
  el.hidden=false; el.textContent=err.message;
}
export async function showTransfer(hash,id,asset) {
  const dialog=$('#event-dialog');
  dialog.innerHTML='<div class="flow-row split"><h2 id="event-title">转移明细</h2><button class="text-button">关闭</button></div><div class="detail-main">查询中…</div>';
  $('button',dialog).onclick=()=>dialog.close();
  dialog.showModal();
  const target=$('.detail-main',dialog);
  const batch=ctx.batches.find(b=>b.batch_id===ctx.batch_id);
  const object = scope(asset);
  try {
    const selected=await api('transfers',{...object,event_id:id,limit:1});
    target.innerHTML=`<h3>所选事件 · ${e(asset)}</h3>${facts(selected.items[0])}
      <h3>同一哈希下的其他动作</h3><p class="muted">按币种单独核对，不计入所选事件金额。</p>
      <div class="switch-set">${(batch?.assets||[asset]).map(a=>`<button data-other="${e(a)}">${e(a)}</button>`).join('')}</div>
      <div class="other-actions"></div>`;
    hash||=selected.items[0]?.tx_hash;
    if(!hash)throw Error('未在当前批次找到指定事件。');
    const other=$('.other-actions',target);
    let seq=0;
    const load=async(symbol=asset,offset=0)=>{
      const n=++seq;
      target.querySelectorAll('[data-other]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.other===symbol)));
      other.textContent='正在核对其他动作…';
      const data=await api('transfers',{...object,asset:symbol,tx_hash:hash,positive_only:false,limit:50,offset});
      if(n!==seq)return;
      other.innerHTML=`<p>${e(symbol)} · 此哈希共 ${data.total} 个动作</p>`+
        data.items.filter(row=>row.event_id!==id||symbol!==asset).map(row=>`<details class="detail-panel"><summary>${e(locationText(row))} · ${e(amount(row.amount))} ${e(symbol)}</summary>${facts(row)}</details>`).join('')+
        `<div class="flow-row"><button class="secondary" data-prev ${offset?'':'disabled'}>上一页</button><button class="secondary" data-next ${offset+50<data.total?'':'disabled'}>下一页</button></div>`;
      $('[data-prev]',other).onclick=()=>load(symbol,offset-50).catch(err=>showError(other,err));
      $('[data-next]',other).onclick=()=>load(symbol,offset+50).catch(err=>showError(other,err));
    };
    target.querySelectorAll('[data-other]').forEach(b=>b.onclick=()=>load(b.dataset.other).catch(err=>showError(other,err)));
    await load();
  }catch(err){showError(target,err);}
}
