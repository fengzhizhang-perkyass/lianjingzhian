import { riskScoreHTML, riskLevelsHTML, $, escape, number, levelName, table, json, metric } from '../dom.js';
import { plot, basicFigure, clearPlots } from '../charts.js';
import { sessionKey, localRead, localSave } from '../state.js';
import { api, ctx, scope, transferTable, facts, showError, ASSETS, available, stamp, amountHTML } from '../offline.js';
const publicText=String;

const responsibilities={behavior:'描述地址自身的交易规模、频率和活跃习惯。',context:'描述地址与关联地址之间的行为差异。',structure:'描述资金收支方向、汇聚分散情况及关联交易属性。'};
const labels={behavior:'交易行为画像',context:'邻域行为偏离',structure:'资金流转特征'};
const signed=x=>(x>=0?'+':'')+number(x,4);
function contributionFigure(groups,title='模型原始输出贡献') {
  const f=basicFigure([{type:'bar',orientation:'h',x:groups.map(x=>x.contribution),y:groups.map(x=>publicText(x.label)),marker:{color:groups.map(x=>x.contribution>=0?'#C45263':'#3979B7')}}]);
  f.layout.height=270;f.layout.xaxis={title:{text:title}};f.layout.yaxis={autorange:'reversed',automargin:true};return f;
}
function featurePanels(target, groups, evidence, prefix, branchLabel='当前模型') {
  $(target).innerHTML=groups.map((g,i)=>`<details class="detail-panel"><summary>${escape(publicText(g.label))}证据 <span>${escape(branchLabel)}的真实特征值与贡献</span></summary><div id="${prefix}-chart-${i}" class="plot"></div><div id="${prefix}-table-${i}" class="table-scroll"></div></details>`).join('');
  groups.forEach((g,i)=>{
    const items=evidence?.[g.key]||[];
    table(`#${prefix}-table-${i}`,[{label:'特征',render:r=>escape(publicText(r.feature))},{label:'原始值',render:r=>number(r.feature_value,5)},{label:'模型输入值',render:r=>number(r.model_input_value,5)},{label:'原始输出贡献',render:r=>number(r.contribution,5)}],items);
    const f=basicFigure([{x:items.map(x=>x.contribution),y:items.map(x=>publicText(x.feature)),orientation:'h',type:'bar',marker:{color:items.map(x=>x.contribution>=0?'#C45263':'#3979B7')}}]);
    f.layout.yaxis={autorange:'reversed',automargin:true};f.layout.xaxis={title:{text:branchLabel+'原始输出贡献（logit）'}};f.layout.height=Math.max(260,items.length*45+90);
    plot(`#${prefix}-chart-${i}`,f);
  });
}
function waterfall(scoring,groups) {
  const f=basicFigure([{type:'waterfall',x:['模型基准',...groups.map(g=>publicText(g.label)),'模型原始输出'],y:[scoring.base_value,...groups.map(g=>g.contribution),0],measure:['absolute',...groups.map(()=> 'relative'),'total'],increasing:{marker:{color:'#C45263'}},decreasing:{marker:{color:'#3979B7'}}}]);
  f.layout.xaxis={automargin:true};f.layout.yaxis={title:{text:'原始输出（logit）'}};return f;
}
export function renderRisk(r){
  const groups=(r.groups||[]).map((g,i)=>({...g,key:Object.keys(labels)[i],label:g.label||Object.values(labels)[i]}));
  clearPlots('#risk-results');
  $('#risk-empty').hidden=true;$('#risk-results').hidden=false;
  $('#overall-score').innerHTML=riskScoreHTML(r.score);
  $('#risk-level-guide').innerHTML=riskLevelsHTML();
  $('#risk-level').textContent=levelName(r.level);$('#risk-level').className='risk-badge '+(r.score>=80?'CRITICAL':r.score>=60?'HIGH':r.score>=30?'MEDIUM':'LOW');
  $('#risk-marker').style.left=Math.max(0,Math.min(100,r.score))+'%';
  $('#risk-model').textContent='SA-DCF · '+(r.rank?'全批次排名第 '+number(r.rank,0)+' 位':'地址综合风险识别');
  $('#contribution-target').textContent='TreeSHAP · 原始输出贡献';
  plot('#contribution-chart',contributionFigure(groups));
  plot('#waterfall-chart',waterfall(r,groups));
  const residual=groups.reduce((sum,g)=>sum+g.contribution,r.base_value)-r.raw_margin;
  $('#calibration-note').textContent=`模型基准 ${number(r.base_value,5)} + 各组贡献 → 原始输出 ${number(r.raw_margin,5)}。加性核对误差 ${number(Math.abs(residual),10)}。`;
  $('#route-scores').innerHTML=groups.map(g=>`<article class="route-item"><header><h3>${escape(g.label)}</h3><strong>${signed(g.contribution)}</strong></header><span class="contribution">对模型原始输出的贡献</span><p>${escape(responsibilities[g.key])}</p></article>`).join('');
  const data=Object.fromEntries(groups.map(g=>[g.key,(g.features||[]).map(f=>({feature:f.name,feature_value:f.value,model_input_value:f.model_input_value??f.value,contribution:f.contribution}))]));
  featurePanels('#feature-groups',groups,data,'address-feature','SA-DCF');
  const batch=ctx.batches.find(b=>b.batch_id===ctx.batch_id);
  const anomalies=r.anomalies||[], stats=r.statistics||[];
  const evidence=(list,empty)=>list.length?list.map(row=>`<details class="score-proof">
    <summary><b>${escape(row.name?.startsWith(row.asset)?row.name:[row.asset,row.name].filter(Boolean).join(' · '))}</b> ${row.time?'触发于 '+stamp(row.time)+' UTC · ':''}${escape(row.detail||'')}</summary>
    ${facts(row)}
    ${row.first_event_id?'<button class="text-button" data-detail="'+escape(row.first_event_id)+'" data-asset="'+escape(row.asset)+'">首次大额事件 · '+stamp(row.first_detected_time)+' UTC →</button>':''}
    ${(row.event_ids||[]).map((id,i)=>`<button class="text-button" data-detail="${escape(id)}" data-asset="${escape(row.asset)}">核对事件 ${i+1} →</button>`).join('')}
    </details>`).join(''):`<p class="muted">${empty}</p>`;
  $('#score-breakdown').innerHTML=`<div class="panel score-evidence">
    <div class="flow-row split"><h3>综合风险依据</h3><small>评分观察期 · ${stamp(r.observed_start??batch?.start)} 至 ${stamp(r.observed_end??batch?.end)} UTC</small></div>
    ${r.risk_label?'<p class="label-warning"><strong>命中风险标签</strong> · 请核对下方标签来源和地址角色，即使综合分较低也应保留此线索。</p>':''}
    <div class="metric-row">${metric('模型风险分析',number(r.model_score))}${metric('评分置信度',r.confidence==null?'—':number(r.confidence*100,1)+'%')}${metric('修正后模型分',number(r.adjusted_score))}${metric('资金行为异常',number(r.behavior_score))}</div>
    <p class="muted">评分置信度反映交易证据的充分程度。综合分取修正后模型分和资金行为异常分中的较高值，用于确定核查优先级。</p>
    ${r.confidence_detail?`<details class="score-proof"><summary>评分置信度依据 · ${r.confidence_detail.tx_count} 笔独立交易，${r.confidence_detail.peer_count} 个交易对手</summary>${facts(r.confidence_detail)}</details>`:''}
    <h3>重大异常行为发现</h3>${evidence(anomalies,'当前观察期内未发现符合条件的重大异常行为。')}
    <h3>统计异常检测</h3>${evidence(stats,'当前未发现显著统计异常。')}
    <details class="score-proof"><summary>标签详情 · ${escape(r.label?.entity_name||r.label?.label||'暂无实体名称')}</summary>${r.label?facts(r.label):'标签库未收录，不能据此推断风险等级。'}</details>
  </div>`;
  $('#trace-hint').textContent=ctx.mode==='case'?'币安案复盘 · 追踪指定入账及后续去向。':'默认核对上游一跳及全部可追溯的下游转移。';
  const panel=$('#address-activity');
  panel.replaceChildren();
  for(const asset of ASSETS)activityCard(panel,r,asset);
}
function activityCard(panel,r,asset){
  const supported=available().includes(asset),a=r.activity?.[asset]||{};
  const key=`${sessionKey}:activity:${ctx.batch_id}:${r.address}:${asset}`;
  const saved=localRead(key)||{};
  const card=document.createElement('article');
  card.id='activity-'+asset;card.className='panel activity-card';
  card.innerHTML=`<header class="flow-row split"><h3><button aria-expanded="true" type="button" aria-controls="activity-body-${asset}">${asset} 地址活动</button></h3>
    <button class="secondary" data-trace-coin="${asset}" ${supported?'':'disabled'}>追踪 ${asset} →</button></header>
    <div id="activity-body-${asset}">${!supported?'<p class="muted">当前批次未导入该币种。</p>':`<div class="metric-row">${metric('转入笔数',a.in_count??0)}${metric('转出笔数',a.out_count??0)}
      <div class="mini-metric"><strong>${amountHTML(a.in_amount??'0')}</strong><span>转入总额 · ${asset}</span></div>
      <div class="mini-metric"><strong>${amountHTML(a.out_amount??'0')}</strong><span>转出总额 · ${asset}</span></div></div>
    <div class="switch-set"><button data-direction="in">转入</button><button data-direction="out">转出</button><button data-direction="all">异常交易</button></div>
    <div class="table-scroll"></div><div class="flow-row split"><small role="status"></small><div class="flow-row"><button class="secondary" data-prev>上一页</button><button class="secondary" data-next>下一页</button></div></div>`}</div>`;
  panel.append(card);
  const toggle=$('h3 button',card),body=$('#activity-body-'+asset,card);
  body.hidden=!!saved.hidden;toggle.setAttribute('aria-expanded',String(!body.hidden));
  toggle.onclick=()=>{saved.hidden=body.hidden=!body.hidden;toggle.setAttribute('aria-expanded',String(!body.hidden));localSave(key,saved);};
  if(!supported)return;
  let serial=0;
  const target=$('.table-scroll',card),prev=$('[data-prev]',card),next=$('[data-next]',card),info=$('small',card);
  async function load(direction,offset=0){
    const n=++serial;
    card.querySelectorAll('[data-direction]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.direction===direction)));
    target.textContent='正在读取交易…';prev.disabled=next.disabled=true;info.textContent='';
    try{
      const out=await api('transfers',{...scope(asset),address:r.address,direction,offset,limit:5,min_score:direction==='all'?30:undefined});
      if(n!==serial||!card.isConnected)return;
      if(offset&&offset>=out.total)return load(direction);
      Object.assign(saved,{direction,offset});localSave(key,saved);
      transferTable(target,out.items,asset);
      info.textContent=(direction==='all'?'规则分 ≥ 30 · ':'')+'共 '+out.total+' 笔'+(out.total?' · 第 '+(offset/5+1)+' 页':'');
      prev.disabled=offset===0;next.disabled=offset+5>=out.total;
      prev.onclick=()=>load(direction,offset-5);next.onclick=()=>load(direction,offset+5);
    }catch(err){if(n===serial)showError(target,err);}
  }
  card.querySelectorAll('[data-direction]').forEach(b=>b.onclick=()=>load(b.dataset.direction));
  load(['out','all'].includes(saved.direction)?saved.direction:'in',Number.isSafeInteger(saved.offset)&&saved.offset>0?saved.offset:0);
}
