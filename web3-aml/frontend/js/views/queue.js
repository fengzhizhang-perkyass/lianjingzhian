import { $, $$, escape as e, table, riskScoreHTML, riskLevelsHTML } from '../dom.js';
import { ctx, scope, api, ASSETS, available, href, addressLink, transferTable, showError, stamp } from '../offline.js';

import { sessionKey, localRead, localSave } from '../state.js';
let asset,kind='address', sequence=0, pending;
const queueKey=()=>sessionKey+':queue:'+ctx.batch_id;
const pageKey=()=>queueKey()+'/'+kind+(kind==='transfer'?'/'+asset:'');
const pages = new Map();
const page=()=> {
  const k=pageKey();
  if(!pages.has(k)){
    const saved=localRead(k);
    const number=Number.isSafeInteger(saved?.number)&&saved.number>0?saved.number:1;
    const limit=[10,100,500].includes(saved?.limit)?saved.limit:100;
    const params={};
    for(const name of ['q','start','end','min_score','max_score','min_amount','max_amount']){
      if(saved?.params?.[name]!=null)params[name]=saved.params[name];
    }
    pages.set(k,{number,limit,params});
  }
  return pages.get(k);
};
const toTime=v=>v?Date.parse(v+'Z')/1000:undefined;
function renderForm(){
  const supported=available(), selector=$('#queue-asset');
  const saved=localRead(queueKey()+'/asset');
  asset=supported.includes(saved)?saved:supported[0];
  selector.closest('label').hidden=kind!=='transfer';
  selector.innerHTML=ASSETS.map(a=>`<option ${supported.includes(a)?'':'disabled'} value="${a}">${a}${supported.includes(a)?'':' · 未导入'}</option>`).join('');
  selector.value=asset;
  selector.onchange=()=>{localSave(queueKey()+'/asset',selector.value);enterQueue();};
  const transfer=kind==='transfer', p=page(), form=$('#queue-filters');
  $$('[data-kind]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.kind===kind)));
  $('#queue-level-guide').innerHTML=transfer?'':riskLevelsHTML();
  $('#queue-limit').value=p.limit;
  form.innerHTML=`<label class="grow">${transfer?'地址或交易哈希':'完整地址'}<input name="q" type="search" placeholder="0x…" autocomplete="off"></label>
    <label>最低分<input type="number" name="min_score" min="0" max="100" step="any" placeholder="0"></label>
    <label>最高分<input type="number" name="max_score" min="0" max="100" step="any" placeholder="100"></label>
    ${transfer?`<label>起始（UTC）<input type="datetime-local" step="1" name="start"></label><label>截止（UTC）<input type="datetime-local" step="1" name="end"></label>
      <label>最低金额<input type="number" name="min_amount" min="0" step="any"></label><label>最高金额<input type="number" name="max_amount" min="0" step="any"></label>`:
      ''}
    <button class="primary">筛选</button><button class="text-button" type="reset">重置</button>`;
  for(const [k,v] of Object.entries(p.params)){
    if(form.elements[k])form.elements[k].value=['start','end'].includes(k)?stamp(v).replace(' ','T'):v;
  }
}
export async function reloadQueue(number=page().number) {
  const n=++sequence, p=page(), storageKey=pageKey(), offset=(number-1)*p.limit;
  pending?.abort();pending=new AbortController();
  const params={...scope(kind==='transfer'?asset:null),kind,...p.params,limit:p.limit,offset};
  const el=$('#queue-table'), input=$('#queue-page-input'), err=$('#queue-page-error');
  err.hidden=true;
  for(const id of ['#queue-prev','#queue-next','#queue-page-input'])$(id).disabled=true;
  $('#queue-info').textContent='正在读取调查队列…';
  $('#queue-download').removeAttribute('href');
  el.setAttribute('aria-busy','true');el.replaceChildren();
  try{
    const data=await api('queue',params,undefined,pending.signal);
    if(n!==sequence||storageKey!==pageKey())return;
    const pages=Math.ceil(data.total/p.limit);
    if(number>Math.max(1,pages))return reloadQueue(1);
    p.number=number;localSave(storageKey,p);
    const address=kind==='address';
    $('#queue-info').textContent=`共 ${data.total.toLocaleString('zh-CN')} ${address?'个地址 · 综合分跨币种保持一致':'笔 '+asset+' 转移 · 按单笔规则分排序'}`;
    if(address)table(el,[
      {label:'全批次排名',render:(r,i)=>r.overall_rank??(offset+i+1)},{label:'地址',render:r=>addressLink(r.address)},
      {label:'综合分',render:r=>riskScoreHTML(r.score)},
      {label:'等级',render:r=>`<span class="risk-badge ${r.score>=80?'CRITICAL':r.score>=60?'HIGH':r.score>=30?'MEDIUM':'LOW'}">${e(r.level)}</span>`},
      ...ASSETS.map(symbol=>({label:symbol+' 转入 / 转出',render:r=>{
        const a=r.activity?.[symbol];
        return available().includes(symbol)?e(a?.in_count??0)+' / '+e(a?.out_count??0):'未导入';
      }})),
      {label:'标签',render:r=>(r.risk_label?'<span class="risk-badge HIGH">风险标签</span> ':'')+e(r.label?.entity_name||r.label?.label||(r.risk_label?'':'—'))},
      {label:'操作',render:r=>`<button class="text-button" data-address="${e(r.address)}">查看风险 →</button>`}
    ],data.items);
    else transferTable(el,data.items,asset);
    input.value=pages?number:0; input.max=pages;input.disabled=pages<=1;
    $('#queue-total-pages').textContent='共'+pages+'页';
    $('#queue-page').textContent='第'+input.value+'页，共'+pages+'页';
    $('#queue-prev').disabled=number<=1;
    $('#queue-next').disabled=number>=pages;
    $('#queue-download').href=href('queue/export',params);
    el.scrollLeft=0;el.scrollTop=0;
  }catch(error){
    if(n!==sequence||storageKey!==pageKey())return;
    $('#queue-info').textContent='暂时无法获取队列，请检查筛选条件后重试。';showError(err,error);
  }finally{if(n===sequence)el.removeAttribute('aria-busy');}
}
export function enterQueue(){
  kind=localRead(queueKey())==='transfer'?'transfer':'address';
  renderForm();
  return reloadQueue();
}
export function setupQueue(){
  $$('[data-kind]').forEach(b=>b.onclick=()=>{kind=b.dataset.kind;localSave(queueKey(),kind);enterQueue();});
  const form=$('#queue-filters');
  form.onsubmit=event=>{
    event.preventDefault();
    const params=Object.fromEntries(new FormData(form));
    if(kind==='transfer') {params.start=toTime(params.start);params.end=toTime(params.end);}
    for(const [a,b] of [['min_score','max_score'],['min_amount','max_amount'],['start','end']]){
      if(params[a]!==''&&params[b]!==''&&+params[a]>+params[b])return showError($('#queue-page-error'),Error('下限不能大于上限。'));
    }
    params.q=params.q.trim();
    page().params=params;reloadQueue(1);
  };
  form.onreset=event=>{event.preventDefault();page().params={};renderForm();reloadQueue(1);};
  $('#queue-limit').onchange=event=>{page().limit=+event.target.value;reloadQueue(1);};
  $('#queue-prev').onclick=()=>reloadQueue(page().number-1);
  $('#queue-next').onclick=()=>reloadQueue(page().number+1);
  const input=$('#queue-page-input');
  function jump(event){
    event.preventDefault();
    const value=input.valueAsNumber;
    if(!Number.isSafeInteger(value)||value<1||value>+input.max){
      showError($('#queue-page-error'),Error('请输入 1 至 '+input.max+' 之间的整数页码。'));input.value=page().number;
    }else if(value!==page().number)reloadQueue(value);
  }
  $('#queue-page-form').onsubmit=jump;
  input.onchange=jump;
}
