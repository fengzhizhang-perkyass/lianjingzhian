import { $, $$, escape as e, toast } from './dom.js';
import { state, sessionKey, localRead, localSave } from './state.js';
import { goWorkspace } from './router.js';
import { ctx, api, scope, stamp, showTransfer, showError, isZero, assetTitle, setupAmounts } from './offline.js';
import { setupQueue, enterQueue } from './views/queue.js';
import { renderRisk } from './views/risk.js';
import { enterTrace, resetTrace } from './views/tracing.js';
import { renderReport, resetReport, setupReport } from './views/evidence.js';
import { setupImports } from './views/imports.js';

const key=sessionKey;
let initialized=false,riskRequest,returnBatch;
function snapshot(){
  return {...scope(ctx.asset),address:ctx.address,mode:ctx.mode,event_id:ctx.event_id,
    trace_id:ctx.trace?.trace_id||ctx.archivedTrace?.trace_id,report_id:ctx.report?.report_id,last:state.module};
}
function save(){
  localSave(key,{...snapshot(),returnBatch});
}
function context(){
  const batch=ctx.batches.find(b=>b.batch_id===ctx.batch_id);
  $('#batch-select').innerHTML=ctx.batches.map(b=>`<option value="${e(b.batch_id)}">${e(b.name||b.batch_id)}</option>`).join('');
  $('#batch-select').value=ctx.batch_id;
  $('#service-state').textContent=batch?`数据就绪 · ${stamp(batch.start)} 至 ${stamp(batch.end)} UTC`:'当前没有可用批次，请打开数据管理导入本地数据。';
  $('#return-batch').hidden=!returnBatch||ctx.batch_id!=='builtin';
  $('#dataset-active-address').textContent=$('.active-address').textContent=ctx.address||'尚未选择地址';
  $('#dataset-active-address').title=ctx.address;
  $('#ordinary-trace').hidden=ctx.mode==='address';
  $('#address-trace').textContent=ctx.mode==='case'?'查看案件资金图 →':'查看多币种资金图 →';
  $$('.copy-address').forEach(button=>button.hidden=!ctx.address);
  $('#address-input').value=$('#report-address-input').value=ctx.address;
  const intent=ctx.mode==='case'?'币安案复盘':ctx.mode==='event'?'单笔追踪':'地址调查';
  $('#report-help').textContent=ctx.address?`${intent} · ${assetTitle(ctx.asset)} · ${ctx.trace?'复用当前追踪结果':'自动补齐追踪'}。更换地址将按全部已导入币种调查。`:'输入当前批次内的地址，默认核对全部已导入币种。';
  save();
}
function clear({keepReport=false}={}){
  riskRequest?.abort();ctx.epoch++;
  if(!keepReport)resetReport();
  resetTrace();ctx.risk=null;ctx.trace=null;ctx.archivedTrace=null;ctx.report=null;
  $('#risk-results').hidden=true;$('#risk-empty').hidden=false;
  $('#address-error').textContent='';$('#analyze-button').disabled=false;
}
function select(address='',mode='address',event_id=null,asset='ALL') {
  clear();Object.assign(ctx,{address,mode,event_id,asset});context();
}
async function analyze(address,mode='address',event_id=null,show=true) {
  if(!address)return;
  if(isZero(address))return showError($('#address-error'),Error('零地址为协议占位，请输入实际交易地址。'));
  riskRequest?.abort();riskRequest=new AbortController();const signal=riskRequest.signal;
  $('#address-error').textContent='';$('#analyze-button').disabled=true;
  try{
    const result=await api('risk',{...scope(),address},undefined,signal);
    if(signal.aborted)return;
    if(ctx.address!==address||ctx.mode!==mode||ctx.event_id!==event_id)select(address,mode,event_id);
    ctx.risk=result;
    if(show)renderRisk(result);
    $('#address-input').value=address;
  }catch(error){if(!signal.aborted)showError($('#address-error'),error);}
  finally{if(!signal.aborted)$('#analyze-button').disabled=false;}
}
function chooseTraceScope(asset,reset=false){
  ctx.asset=asset;ctx.trace=null;ctx.archivedTrace=null;ctx.report=null;
  if(!reset||ctx.mode!=='event'){
    ctx.event_id=null;
    if(ctx.mode==='event')ctx.mode='address';
  }
  resetReport();context();
}
function doneTrace(result,params){
  const changed=ctx.address!==result.address;
  if(changed){riskRequest?.abort();$('#analyze-button').disabled=false;ctx.risk=null;$('#risk-results').hidden=true;$('#risk-empty').hidden=false;}
  if(ctx.report&&ctx.report.trace_id!==result.trace_id){ctx.report=null;ctx.archivedTrace=null;resetReport();}
  Object.assign(ctx,{address:result.address,asset:result.asset,mode:params.mode,event_id:params.event_id||null,trace:result});
  context();
}
function enter(){
  if(state.page!=='workspace')return;
  save();
  if(state.module==='queue')return enterQueue();
  if(state.module==='risk'&&ctx.address){
    if(!ctx.risk)return analyze(ctx.address,ctx.mode,ctx.event_id);
    if($('#risk-results').hidden)renderRisk(ctx.risk);
  }
  if(state.module==='trace')return enterTrace(doneTrace,true,chooseTraceScope);
  if(state.module==='report'&&ctx.report)renderReport(ctx.report);
}
async function loadCase(){
  ctx.case||=await api('cases/binance');
  return ctx.case;
}
async function demo(){
  const c=await loadCase();
  if(ctx.batch_id!=='builtin')returnBatch=snapshot();
  ctx.batch_id='builtin';
  select(c.address,'case');
  toast('币安案复盘 · 从 10 笔入账开始，按币种核对来源与去向。');
  await analyze(ctx.address,ctx.mode,ctx.event_id);
}
function activate(batchId){
  if(!ctx.batches.some(b=>b.batch_id===batchId)||batchId===ctx.batch_id)return;
  ctx.batch_id=batchId;returnBatch=null;select();
  enter();
}
async function refreshCatalog(){
  const meta=await api('meta');
  ctx.batches=meta.batches||[];
  return meta;
}
async function restore(prev=localRead(key)||{}){
  const epoch=ctx.epoch;
  const meta=await refreshCatalog();
  if(epoch!==ctx.epoch)return;
  returnBatch=prev.returnBatch;
  const batch=ctx.batches.find(b=>b.batch_id===prev.batch_id)||meta;
  ctx.batch_id=batch.batch_id||'builtin';
  ctx.asset=batch.assets.includes(prev.asset)?prev.asset:'ALL';
  if(prev.batch_id===ctx.batch_id&&prev.asset===ctx.asset&&prev.address&&!isZero(prev.address)){
    try{
      if(prev.mode==='case'){
        const c=await loadCase();
        if(ctx.batch_id!=='builtin'||prev.address!==c.address||prev.event_id&&!(c.assets[ctx.asset]||[]).some(r=>r.event_id===prev.event_id))throw Error('案件起点已更新');
      }
      const result=await api('risk',{...scope(),address:prev.address});
      if(epoch!==ctx.epoch)return;
      Object.assign(ctx,{address:prev.address,mode:prev.mode||'address',event_id:prev.event_id||null,risk:result});
      if(prev.trace_id){
        const trace=await api('traces/'+encodeURIComponent(prev.trace_id));
        if(epoch!==ctx.epoch)return;
        if(trace.address===ctx.address&&trace.asset===ctx.asset&&trace.batch_id===ctx.batch_id){
          ctx.mode=trace.params.mode;ctx.event_id=trace.params.event_id||null;
          if(trace.current===false){
            toast('上次追踪使用了历史数据。重新追踪后可生成当前报告。');
          }else ctx.trace=trace;
          if(prev.report_id){
            const report=await api('reports/'+encodeURIComponent(prev.report_id));
            if(epoch!==ctx.epoch)return;
            if(report.trace_id===trace.trace_id&&report.batch_id===ctx.batch_id&&report.address===ctx.address&&report.asset===ctx.asset){
              if(trace.current===false||report.current===false){ctx.archivedTrace=trace;ctx.trace=null;}
              ctx.report=report;
            }
          }
        }
      }
    }catch{toast('上次部分结果已不可用，请重新分析。');}
  }
  context();
}
export async function initWorkspace(){
  if(initialized)return;
  // Only an explicitly reopened historical report carries the old asset context.
  const prior=localRead('chain-investigation-ethereum');
  const previousButton=document.createElement('button');
  if(prior?.report_id && prior?.trace_id && prior?.address){
    previousButton.type='button';previousButton.className='text-button';previousButton.id='reopen-last-report';
    previousButton.textContent='查看上次单币种报告';
    $('#report-address-form').append(previousButton);
    previousButton.onclick=async()=>{
      if(ctx.traceBusy||$('#direct-report-button').disabled)return;
      previousButton.disabled=true;
      try{
        const old=await api('reports/'+encodeURIComponent(prior.report_id));
        if(old.trace_id!==prior.trace_id||old.batch_id!==prior.batch_id||old.address!==prior.address)
          throw Error('上次报告与本地调查记录不匹配。');
        clear();Object.assign(ctx,{address:'',mode:'address',event_id:null});
        await restore(prior);
        if(!ctx.report)throw Error('历史报告不可用，请检查对应批次。');
        renderReport(ctx.report);
        $('#report-results').scrollIntoView({block:'start'});
      }catch(err){showError($('#report-address-error'),err);}
      finally{previousButton.disabled=false;}
    };
  }
  await restore();
  setupAmounts();setupQueue();
  setupImports(async (batch,asset)=>{await refreshCatalog();activate(batch,asset);});
  $('#batch-select').onchange=event=>activate(event.target.value,ctx.asset);
  $('#return-batch').onclick=async()=>{
    const previous=returnBatch;
    if(!previous)return;
    clear();Object.assign(ctx,{address:'',mode:'address',event_id:null});
    await restore(previous);enter();
  };
  $('#case-demo').onclick=()=>demo().catch(error=>showError($('#address-error'),error));
  $('#address-form').onsubmit=event=>{event.preventDefault();analyze($('#address-input').value.trim().toLowerCase());};
  $$('.copy-address').forEach(b=>b.onclick=async()=>{try{await navigator.clipboard.writeText(ctx.address);toast('地址已复制');}catch{toast('请选中完整地址复制。');}});
  $('#ordinary-trace').onclick=()=>{select(ctx.address);analyze(ctx.address);};
  function openTrace(asset){
    const mode=ctx.mode==='case'?'case':'address';
    if(ctx.asset!==asset||ctx.mode!==mode||ctx.event_id){
      const risk=ctx.risk;
      select(ctx.address,mode,null,asset);ctx.risk=risk;
    }
    goWorkspace('trace');
  }
  $('#address-trace').onclick=()=>openTrace('ALL');
  $('#risk-report').onclick=()=>goWorkspace('report');
  $('#workspace-main').addEventListener('click',async event=>{
    const b=event.target.closest('button');if(!b)return;
    if(b.dataset.traceCoin)return openTrace(b.dataset.traceCoin);
    if(b.dataset.address){
      select(b.dataset.address);await goWorkspace('risk');
    }else if(b.dataset.event){
      select(b.dataset.sender,'event',b.dataset.event,b.dataset.asset);await goWorkspace('trace');
    }else if(b.dataset.detail)showTransfer(b.dataset.hash,b.dataset.detail,b.dataset.asset);
  });
  setupReport(async address=>{
    if(isZero(address))throw Error('零地址是协议占位，不能生成地址报告。请选择真实交易方。');
    if(address!==ctx.address)return;
    if(ctx.archivedTrace&&!ctx.trace)throw Error('当前报告来自历史快照。请先在多跳关联追踪中重新核对调查范围。');
    if(ctx.traceFailed&&!ctx.traceBusy)throw Error('追踪未完成，请返回多跳关联追踪后重试。');
    if(ctx.traceBusy||!ctx.trace&&(ctx.mode!=='address'||ctx.asset!=='ALL')){
      await enterTrace(doneTrace,true,chooseTraceScope);
      if(!ctx.trace||ctx.traceBusy||ctx.traceFailed)throw Error('当前追踪尚未完成，请在多跳关联追踪中核对起点后重试。');
    }
    return ctx.trace;
  },async(data,signal)=>{
    const trace=ctx.trace?.trace_id===data.trace_id?ctx.trace:await api('traces/'+encodeURIComponent(data.trace_id),{},undefined,signal);
    if(signal.aborted)return;
    if(trace.current===false)throw Error('追踪快照已经过期，请重新追踪。');
    if(ctx.address!==data.address||ctx.trace?.trace_id!==data.trace_id)clear({keepReport:true});
    Object.assign(ctx,{address:data.address,asset:trace.asset,mode:trace.params?.mode||'address',event_id:trace.params?.event_id||null,trace,report:data});context();
  });
  addEventListener('routechange',enter);
  initialized=true;
}
