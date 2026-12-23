import { $, escape as e, riskScore, toast } from './dom.js';
import { short, amount, stamp, facts, assetTitle } from './offline.js';

const stored=new Map();
const role=n=>JSON.stringify(n.label||{}).toLowerCase();
const hasRiskLabel=n=>n.label?.category?.includes('risk')||n.label?.address_role?.some(r=>['address_poisoning','sanctioned_address','phishing_address'].includes(r));
const color=n=>{
  const s=role(n);
  return /exchange|cex|交易所/.test(s)?'#F4BD68':/bridge|跨链/.test(s)?'#52CBE1':/mixer|混币/.test(s)?'#E79AC9':
    /defi|dex|router|pool/.test(s)?'#AE9CFF':n.label?'#70CDB7':'#9BAFCB';
};
const addr=n=>n.address;
const edgeKey=r=>(r.asset||'')+':'+r.src+'>'+r.dst;
const coinColor={USDT:'#40D7A0',USDC:'#55AEFF',ETH:'#B498FF'};
const eventIds=r=>r.event_ids||[];
function positions(nodes,edges,root){
  // Signed layers come from the ledger. A receipt sits to the left of its recipient.
  const levels=new Map(),result=new Map(),layer=new Map(nodes.map(n=>[n.address,n.layer]));
  const links=new Map(nodes.map(n=>[n.address,[]]));
  for(const edge of edges){
    links.get(edge.src)?.push([edge.dst,1]);
    links.get(edge.dst)?.push([edge.src,-1]);
  }
  const queue=[root],seen=new Set(queue);
  layer.set(root,0);
  for(let i=0;i<queue.length;i++){
    const addr=queue[i];
    for(const [next,step] of links.get(addr)||[]){
      if(seen.has(next))continue;
      if(layer.get(next)==null)layer.set(next,layer.get(addr)+step);
      queue.push(next);seen.add(next);
    }
  }
  for(const n of nodes){
    const level=layer.get(n.address)??n.hop??1;
    if(!levels.has(level))levels.set(level,[]);
    levels.get(level).push(n.address);
  }
  // Sweep outward and order each layer by the positions of its nearer neighbours.
  // Stagger wide layers to avoid fitting a tall single column into a wide canvas.
  result.set(root,{x:0,y:0});
  for(const level of [...levels.keys()].sort((a,b)=>Math.abs(a)-Math.abs(b))){
    const others=levels.get(level).filter(a=>a!==root);
    const centers=new Map(others.map(a=>{
      const nearby=links.get(a).map(([b])=>result.get(b)?.y).filter(Number.isFinite);
      return [a,nearby.length?nearby.reduce((sum,y)=>sum+y,0)/nearby.length:0];
    }));
    others.sort((a,b)=>centers.get(a)-centers.get(b));
    const stagger=others.length>10;
    const gap=others.length<=4?170:stagger?88:128;
    others.forEach((a,i)=>{
      const y=level===0?(i%2?1:-1)*(Math.floor(i/2)+1):i-(others.length-1)/2;
      result.set(a,{x:level*320+(stagger?(i%2?80:-80):0),y:y*gap});
    });
  }
  return result;
}
const style=[
  {selector:'node',style:{'background-color':'data(fill)',width:50,height:50,label:'data(title)',color:'#ecf4ff','font-family':'PingFang SC, sans-serif','font-size':15,'line-height':1.25,'text-wrap':'wrap','text-valign':'bottom','text-margin-y':9,'text-outline-width':3,'text-outline-color':'#0b1427','border-width':2,'border-color':'#d2e1ff'}},
  {selector:'node.root',style:{shape:'diamond',width:68,height:68,'font-size':18,'font-weight':'bold'}},
  {selector:'node.subject',style:{width:78,height:78,'border-color':'#5ce6ff','border-width':9,'border-style':'double','font-size':20,'font-weight':'bold',color:'#a4f2ff','z-index':10}},
  {selector:'node.risky',style:{'border-color':'#ff6f87','border-width':5}},
  {selector:'node.cluster',style:{shape:'round-rectangle',width:85,height:55,'border-color':'#b098ff','border-width':4}},
  {selector:'edge',style:{width:2.6,'curve-style':'bezier','control-point-step-size':88,'line-color':'data(stroke)','target-arrow-color':'data(stroke)','target-arrow-shape':'triangle','arrow-scale':1.4,label:'data(title)','text-wrap':'wrap','font-size':13,color:'#deebff','text-rotation':'autorotate','text-background-color':'#0b1427','text-background-opacity':.96,'text-background-padding':3,'text-margin-y':-5}},
  {selector:'edge.primary-flow',style:{width:3.6,'font-size':15,'font-weight':'bold'}},
  {selector:'edge.link',style:{'line-style':'dashed','line-color':'#ae9cff','target-arrow-color':'#ae9cff'}},
  {selector:'.dim',style:{opacity:.21}},
  {selector:'.lit',style:{'overlay-color':'#64dfff','overlay-opacity':.15,'overlay-padding':7,'z-index':20}},
  {selector:'edge.lit',style:{width:3.6,color:'#fff'}}
];
export function createGraph(el,graph,{compact=false,onSelect,threshold=0}={}){
  const {nodes=[],edges=[],events=[],groups=[],asset,address}=graph;
  const multi=asset==='ALL'||graph.scope==='all';
  const assets=multi?(graph.assets||[...new Set(edges.map(r=>r.asset))]):[asset];
  const muted=new Set();
  const nodeMap=new Map(nodes.map(n=>[addr(n),n]));
  const eventMap=new Map(events.map(r=>[r.event_id,{...r,fee_eth:graph.transaction_fees?.[r.tx_hash]?.fee_eth??r.fee_eth}]));
  const first=events.find(r=>r.hops===1||r.hop===1||r.depth===1)||events[0];
  const root=graph.start_address || first?.src || edges[0]?.src || address;
  const key=[compact,graph.trace_id,asset,address].join('/');
  if(!stored.has(key))stored.set(key,new Map());
  if(stored.size>40)stored.delete(stored.keys().next().value);
  const history=stored.get(key);
  const defaults=positions(nodes,edges,address||root);
  const hidden=new Set(),collapsed=new Map();
  let group,selected,activeThreshold=threshold;
  const q=s=>$(s,el);
  if(!nodes.length){
    el.innerHTML=`<p class="empty-state">${e(graph.message||'当前范围没有可展示的资金路径。')}</p>`;
    return {destroy(){},highlight(){},setThreshold(){}};
  }
  el.innerHTML=`<div class="graph-tools">
    <label class="sr-only" for="${compact?'key':'network'}-node-select">定位地址</label>
    <select id="${compact?'key':'network'}-node-select" class="node-choice"></select>
    <button data-fit>适应画布</button>${compact?'':`<button id="network-reset">重置布局</button>${multi?'':'<button id="network-discover-groups" aria-expanded="false">发现关联群组</button>'}`}
    <button data-full>全屏</button><button data-view>列表</button>${compact?'':`<button data-more aria-expanded="false">更多</button>`}</div>
    <div class="extra-tools flow-row" hidden><label class="check"><input type="checkbox" data-actual>实际金额</label><label class="check"><input type="checkbox" data-time>时间（UTC）</label><label class="check"><input type="checkbox" data-fee>交易手续费</label><button data-restore>恢复隐藏</button><button data-png>导出 PNG</button><a download href="/api/traces/${encodeURIComponent(graph.trace_id)}/export">导出 JSON</a></div>
    <div class="coin-legend flow-row"><strong>${multi?'全部币种':'单币种'}</strong>
      ${assets.map(a=>`<button data-legend-asset="${e(a)}" aria-pressed="true" style="--coin:${coinColor[a]}">${e(a)}</button>`).join('')}
      <button data-all-assets>恢复全部</button><span class="view-note" role="status"></span></div>
    <div class="graph-area"><div class="funds-canvas" id="${compact?'key-chart':'trace-chart'}" role="img" aria-label="${assetTitle(asset)} 有向资金图，可通过地址选择或列表核对节点和连线"></div>
    <div class="zoom-stack">${nodeMap.has(address)?'<button data-focus-subject title="聚焦当前对象" aria-label="聚焦当前对象">◎</button>':''}<button data-in aria-label="放大">＋</button><button data-out aria-label="缩小">−</button></div>
    <aside class="graph-aside" hidden><div class="flow-row split"><strong>证据详情</strong><button data-close>关闭</button></div><div class="graph-detail"></div></aside></div>
    <div class="graph-list" hidden></div>
    <details class="legend"><summary>图例 · ${nodes.length} 个地址 / ${edges.length} 组有向连线</summary>
    <div class="flow-row">${[['#F4BD68','交易所'],['#AE9CFF','DeFi'],['#52CBE1','桥'],['#E79AC9','混币器'],['#70CDB7','其他'],['#9BAFCB','未知']].map(([c,l])=>`<span><i style="background:${c}"></i>${l}</span>`).join('')}</div>
    菱形为资金起点，青环标识当前对象，红边表示风险标签，◆ 表示综合分达到锚点门槛。虚线仅表示关联关系。无上游的独立片段可能源于展示门槛过滤。拖动节点调整位置，滚轮缩放。</details>
    ${compact||multi?'':'<div class="group-results" id="group-list" hidden></div>'}`;
  const cy=window.cytoscape({container:q('.funds-canvas'),style,elements:[],layout:{name:'preset'},minZoom:.03,maxZoom:3,wheelSensitivity:.25,boxSelectionEnabled:false,autounselectify:true});
  const fit=()=>{cy.resize();if(cy.elements().length)cy.fit(cy.elements(),30);};
  let priorSize=0;
  const observer=new ResizeObserver(()=>{
    if(!el.clientWidth)return;
    cy.resize();
    if(!priorSize || Math.abs(el.clientWidth/priorSize-1)>.25)fit();
    priorSize=el.clientWidth;
  });
  observer.observe(el);
  function title(n){
    const a=n.address;
    const badges=[n.is_seed||a===root?'起点':'',a===address?'当前对象':'',hasRiskLabel(n)?'风险标签':'',activeThreshold>0&&n.score!=null && n.score>=activeThreshold?'◆ '+riskScore(n.score):''].filter(Boolean);
    return [n.label?.entity_name?.slice(0,18),short(a),badges.join(' · ')].filter(Boolean).join('\n');
  }
  const edgeTitle=r=>{
    const ev=eventIds(r).map(id=>eventMap.get(id)).filter(Boolean);
    const rows=[amount(r.attributed_amount??r.amount)+' '+(r.asset||asset)];
    if(q('[data-actual]').checked)rows.push('实际 '+amount(r.amount));
    if(q('[data-time]').checked&&ev.length)rows.push(stamp(ev[0].time)+(ev.length>1?' 等 '+ev.length+' 笔':''));
    if(q('[data-fee]').checked)rows.push(ev.length===1?'手续费 '+amount(ev[0].fee_eth??ev[0].fee?.fee_eth)+(ev[0].fee_eth?' ETH':''):'逐笔查看手续费');
    return rows.join('\n');
  };
  function draw(refit=false){
    const projected=new Map(),items=[],rawEdges=new Map();
    for(const [id,g] of collapsed)for(const a of g.member_addresses)projected.set(a,id);
    const visibleEdges=edges.filter(r=>!muted.has(r.asset||asset));
    const visibleNodes=new Set(visibleEdges.flatMap(r=>[r.src,r.dst]));
    const hiddenInfo=[muted.size?'已隐藏 '+[...muted].join('、'):'',hidden.size?hidden.size+' 个地址已隐藏':''].filter(Boolean);
    q('.view-note').textContent=hiddenInfo.length?hiddenInfo.join(' · ')+'，报告范围不变':nodes.length>250?'关系较多，可聚焦当前对象或切换列表':'图例只调整画布显示';
    q('[data-all-assets]').disabled=!hiddenInfo.length;
    for(const button of el.querySelectorAll('[data-legend-asset]'))button.setAttribute('aria-pressed',String(!muted.has(button.dataset.legendAsset)));
    const extras=group?.member_addresses.filter(a=>!nodeMap.has(a))||[];
    for(const n of [...nodes,...extras.map(address=>({address}))]){
      const a=n.address;
      if(hidden.has(a)||projected.has(a)||muted.size&&a!==address&&!visibleNodes.has(a))continue;
      items.push({data:{id:a,fill:color(n),title:title(n)},position:history.get(a)||defaults.get(a)||{x:-270,y:extras.indexOf(a)*120},classes:[n.is_seed||a===root?'root':'',a===address?'subject':'',hasRiskLabel(n)?'risky':''].join(' ')});
    }
    for(const [id,g] of collapsed){
      const base=g.member_addresses.find(a=>defaults.has(a));
      items.push({data:{id,fill:'#AE9CFF',title:'已聚合 · '+g.member_addresses.length+' 个成员\n点击展开'},position:history.get(id)||history.get(base)||defaults.get(base),classes:'cluster'});
    }
    const shown=new Set(items.map(i=>i.data.id));
    const addEdge=(r,extra=false)=>{
      const a=projected.get(r.src)||r.src,b=projected.get(r.dst)||r.dst;
      if(!shown.has(a)||!shown.has(b)||a===b&&a!==r.src)return;
      const id=(extra?'link:':'edge:')+(r.asset||asset)+':'+a+'>'+b;
      if(!rawEdges.has(id))rawEdges.set(id,{source:a,target:b,extra,rows:[]});
      rawEdges.get(id).rows.push(r);
    };
    visibleEdges.forEach(r=>addEdge(r));
    if(group)for(const [src,dst] of group.internal_edges||[])if(!edges.some(r=>r.src===src&&r.dst===dst))addEdge({...group.edge_evidence?.find(r=>r.src===src&&r.dst===dst),src,dst},true);
    for(const [id,{source,target,extra,rows}] of rawEdges){
      const virtual=collapsed.has(source)||collapsed.has(target);
      items.push({data:{id,source,target,rows,stroke:coinColor[rows[0].asset||asset]||'#829AB9',title:extra?'关联关系':virtual?asset+' · '+rows.length+' 组真实连线':edgeTitle(rows[0])},classes:extra?'link':source===address||target===address?'primary-flow':''});
    }
    cy.batch(()=>{cy.elements().remove();cy.add(items);});
    q('.node-choice').innerHTML='<option value="">定位地址</option>'+cy.nodes().map(n=>`<option value="${e(n.id())}">${e(collapsed.has(n.id())?'展开群组 '+n.id():n.id())}</option>`).join('');
    if(refit)fit();
    if(group)markGroup();
    if(selected)highlight(selected);
    if(!q('.graph-list').hidden)list();
  }
  function light(els){
    cy.elements().removeClass('dim lit');
    if(els.length){ cy.elements().difference(els).addClass('dim');els.addClass('lit'); }
  }
  function highlight(data,move=false){
    selected=data;
    if(move&&(hidden.size||collapsed.size||muted.size)){
      muted.clear();
      hidden.clear();collapsed.clear();group=null;selected=null;draw(true);renderGroups();selected=data;
    }
    const addrs=new Set(data?.addresses||[]),ids=new Set(data?.event_ids||[]);
    const matched=cy.edges().filter(edge=>edge.data('rows').some(r=>eventIds(r).some(id=>ids.has(id))||data?.edge===edgeKey(r)));
    let focus=matched.union(matched.connectedNodes()).union(cy.nodes().filter(n=>addrs.has(n.id())));
    if(!matched.length&&focus.length===1)focus=focus.union(focus.neighborhood());
    light(focus);
    if(move&&focus.length){cy.fit(focus,55);if(cy.zoom()>1.2){cy.zoom(1.2);cy.center(focus);}}
    return !!focus.length;
  }
  function inspect(element,move=false){
    const id=element.id();
    if(collapsed.has(id)){expand(id);return;}
    const isNode=element.isNode(), rows=element.data('rows')||[];
    const ev=isNode?events.filter(r=>r.src===id||r.dst===id):rows.flatMap(r=>eventIds(r).map(x=>eventMap.get(x))).filter(Boolean);
    const payload={addresses:isNode?[id]:[...new Set(rows.flatMap(r=>[r.src,r.dst]))],event_ids:isNode?[]:ev.map(r=>r.event_id),edge:isNode?null:edgeKey(rows[0])};
    highlight(payload,move);
    if(compact){onSelect?.(payload);return;}
    const target=q('.graph-detail');
    const eventRows=ev.map(r=>`<details><summary>${isNode?(r.src===r.dst?'自转':r.src===id?'转出':'转入'):'事件'} · ${e(amount(r.attributed_amount))} ${e(r.asset||asset)}</summary>${facts(r)}</details>`).join('');
    target.innerHTML=isNode?`<code>${e(id)}</code><button data-hide>隐藏节点</button>${facts(nodeMap.get(id)||{address:id})}`:
      (element.hasClass('link')?'<p>批次关联关系 · 以下原始交易仅用于核实群组关系，不计入本次资金归因。</p>':'')+rows.map(r=>`<div>${facts(r)}</div>`).join('');
    target.insertAdjacentHTML('beforeend',`<h4>相关事件 · ${ev.length}</h4>${eventRows}`);
    if(isNode)q('[data-hide]').onclick=()=>{hidden.add(id);close();draw();};
    q('.graph-aside').hidden=false;
  }
  function close(){
    q('.graph-aside').hidden=true;selected=null;light(cy.collection());if(group)markGroup();
  }
  function list(){
    const target=q('.graph-list');
    target.innerHTML=cy.elements().map(x=>`<button data-item="${e(x.id())}">${x.isNode()?'地址 · ':e(short(x.source().id()))+' → '+e(short(x.target().id()))+' · '}${e(x.data('title'))}</button>`).join('');
    target.onclick=ev=>{const b=ev.target.closest('[data-item]');if(b){toggleList(false);inspect(cy.getElementById(b.dataset.item),true);}};
  }
  function toggleList(enabled){
    q('.graph-list').hidden=!enabled;q('.graph-area').hidden=enabled;q('[data-view]').textContent=enabled?'画布':'列表';
    if(enabled)list();else cy.resize();
  }
  function markGroup(){
    const members=new Set(group.member_addresses);
    const elems=cy.nodes().filter(n=>members.has(n.id())||collapsed.get(n.id())===group);
    light(elems.union(elems.edgesWith(elems)));
  }
  function expand(id){group=collapsed.get(id);collapsed.delete(id);selected=null;draw(true);renderGroups();}
  function renderGroups(){
    const panel=q('#group-list');
    if(!panel)return;
    panel.innerHTML=`<div class="flow-row split"><h3>关联群组 · ${groups.length}</h3><button data-clear>清除高亮</button></div>
      <p>${groups.length?'结构分只反映关联紧密程度。聚合仅改变画布，虚线关系不计入资金归因。':'当前范围没有匹配的关联群组，已保留资金图。'}</p>`+
      groups.map((g,i)=>`<article class="network-group ${group===g?'chosen':''}"><div><b>群组 ${e(g.group_id)}</b> · ${g.member_count??g.member_addresses.length} 个成员 · ${g.edge_count??g.internal_edges?.length} 条内部关系
        <div>结构分 ${Number(g.group_score).toFixed(2)} · 密度 ${Number(g.topology_density).toFixed(3)} · ${e(g.scope||'当前追踪范围')}</div>
        <details><summary>核对成员与内部关系</summary>${facts({member_addresses:g.member_addresses,internal_edges:g.internal_edges,图外成员:g.external_addresses})}</details></div>
        <div class="flow-row"><button data-show="${i}">高亮成员</button><button data-group="${i}">${collapsed.has('group-'+i)?'展开群组':'手动聚合'}</button></div></article>`).join('');
    panel.onclick=event=>{
      const b=event.target.closest('button');if(!b)return;
      close();selected=null;
      if(b.hasAttribute('data-clear'))group=null;
      else if(b.dataset.show!=null){group=groups[+b.dataset.show];for(const [id,g] of collapsed)if(g.member_addresses.some(a=>group.member_addresses.includes(a)))collapsed.delete(id);}
      else if(b.dataset.group!=null){
        const id='group-'+b.dataset.group;
        if(collapsed.has(id)){expand(id);return;}
        group=groups[+b.dataset.group];
        for(const [key,g] of collapsed)if(g.member_addresses.some(a=>group.member_addresses.includes(a)))collapsed.delete(key);
        collapsed.set(id,group);
      }
      draw(true);renderGroups();
    };
  }
  cy.on('tap','node,edge',evt=>inspect(evt.target));cy.on('tap',evt=>{if(evt.target===cy)close();});
  cy.on('dragfree','node',evt=>history.set(evt.target.id(),{...evt.target.position()}));
  for(const button of el.querySelectorAll('[data-legend-asset]'))button.onclick=()=>{
    const a=button.dataset.legendAsset;
    if(muted.has(a))muted.delete(a);
    else if(assets.length-muted.size>1)muted.add(a);
    else {toast('至少保留一种币种。');return;}
    close();draw(true);
  };
  q('[data-all-assets]').onclick=()=>{muted.clear();hidden.clear();close();draw(true);};
  q('[data-close]').onclick=close;
  q('[data-view]').onclick=()=>toggleList(q('.graph-list').hidden);
  q('.node-choice').onchange=ev=>{if(ev.target.value){toggleList(false);inspect(cy.getElementById(ev.target.value),true);}};
  q('[data-fit]').onclick=()=>{toggleList(false);close();fit();};
  if(q('[data-focus-subject]'))q('[data-focus-subject]').onclick=()=>{
    toggleList(false);close();
    if(!cy.getElementById(address).length){hidden.delete(address);collapsed.clear();group=null;draw();renderGroups();}
    const subject=cy.getElementById(address);
    cy.zoom(Math.min(1.15,Math.max(.68,cy.width()/1080)));cy.center(subject);
    light(subject.closedNeighborhood());
  };
  q('[data-full]').onclick=async()=>{try{if(document.fullscreenElement)await document.exitFullscreen();else if(el.requestFullscreen)await el.requestFullscreen();else el.classList.toggle('expanded');}catch{el.classList.toggle('expanded');}requestAnimationFrame(fit);};
  for(const [selector,ratio] of [['[data-in]',1.35],['[data-out]',1/1.35]])q(selector).onclick=()=>cy.zoom({level:cy.zoom()*ratio,renderedPosition:{x:cy.width()/2,y:cy.height()/2}});
  if(!compact){
    q('#network-reset').onclick=()=>{history.clear();muted.clear();hidden.clear();collapsed.clear();group=null;close();draw(true);renderGroups();};
    if(!multi)q('#network-discover-groups').onclick=ev=>{
      const panel=q('#group-list');panel.hidden=!panel.hidden;ev.currentTarget.setAttribute('aria-expanded',String(!panel.hidden));
      renderGroups();if(!panel.hidden)panel.scrollIntoView({block:'nearest'});
    };
    q('[data-more]').onclick=ev=>{const box=q('.extra-tools');box.hidden=!box.hidden;ev.currentTarget.setAttribute('aria-expanded',String(!box.hidden));};
    q('.extra-tools').onchange=()=>draw();
    q('[data-restore]').onclick=()=>{hidden.clear();draw(true);};
    q('[data-png]').onclick=()=>{const a=document.createElement('a');a.download=asset+'-资金链路.png';a.href=cy.png({bg:'#0b1427',full:true,maxWidth:5000,maxHeight:5000});a.click();};
  }
  draw(true);
  return {highlight,resize(){cy.resize();if(cy.zoom()===1&&cy.pan().x===0)fit();},setThreshold(value){activeThreshold=value;draw();},destroy(){observer.disconnect();cy.destroy();}};
}
