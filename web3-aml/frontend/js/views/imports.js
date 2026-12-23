import { $, $$, escape as e, toast } from '../dom.js';
import { ctx, api, job, facts, stamp, showError } from '../offline.js';

const kinds={
  tokens:['代币转移 · CSV','event_time, block_number, tx_hash, log_index, token_address, from_address, to_address, amount_raw'],
  transactions:['ETH 外层交易 · CSV','event_time, block_number, transaction_index, tx_hash, from_address, to_address, amount_raw, input, gas_price'],
  receipts:['ETH 收据 · CSV','tx_hash, tx_status, contract_address, gas_used'],
  traces:['ETH 调用轨迹 · CSV','tx_hash, trace_address, subtraces, from_address, to_address, amount_raw, trace_type, call_type, trace_status, error, input'],
  labels:['地址标签 · JSON（可选）','chain_id, address, address_type, entity_name, category, address_role, source, label_version, label']
};
function summary(b){
  return `<h3>${e(b.name)}</h3><p>${e(b.assets.join(' · '))} ｜ ${e(b.label_source==='custom'?'自定义标签':'内置标签库')}</p>
    <p>${stamp(b.start)} 至 ${stamp(b.end)} UTC</p>
    ${(b.warnings||[]).map(w=>`<p class="notice">${e(w)}</p>`).join('')}
    <p>异常记录 ${e(b.rejected_rows??0)} 条 ${b.rejected_rows?`<a class="text-button" download href="/api/batches/${encodeURIComponent(b.batch_id)}/rejected.csv">下载行级原因</a>`:''}</p>
    <details class="detail-panel"><summary>币种覆盖与识别合约</summary>${facts({覆盖:b.asset_ranges,合约:b.contracts})}</details>
    <details class="detail-panel"><summary>字段映射与行数</summary>${facts({字段:b.field_map,数据:b.counts})}</details>`;
}
export function setupImports(activate) {
  const dialog=$('#data-dialog');
  let current;
  $('#manage-data').onclick=async()=>{
    if(!dialog.childNodes.length){
      dialog.innerHTML=`<div class="flow-row split"><h2 id="manage-title">数据管理</h2><button class="text-button" id="close-data">关闭</button></div>
        <div class="switch-set"><button id="local-batches" aria-pressed="true">真实集群数据与批次</button><button id="new-import" aria-pressed="false">导入本地数据</button></div>
        <div id="local-view"><label for="browse-batch">可用批次</label><select id="browse-batch"></select><div id="batch-info"></div>
        <button id="activate-batch" class="primary">使用此批次</button></div>
        <form id="import-form" hidden>
          <p>提供代币转移表或完整的 ETH 三表。可同时导入，未上传标签时沿用内置标签。</p>
          <label>批次名称<input required name="name" maxlength="100" value="本地调查"></label>
          <p class="muted">可选择文件上传，或填写项目目录或 AML_INPUT_DIR 下文件的绝对路径。大文件建议选择本地只读路径。</p>
          ${Object.entries(kinds).map(([k,[label,cols]])=>`<fieldset><legend>${label}</legend>
            <input type="file" aria-label="上传${label}" name="${k}" accept="${k==='labels'?'.json':'.csv'}">
            <input type="text" name="path_${k}" aria-label="${label}本地路径" placeholder="或输入本地只读文件路径" autocomplete="off">
            <details><summary>核对字段</summary><small>${cols}</small><small data-headers="${k}"></small></details>
          </fieldset>`).join('')}
          <p class="notice" id="missing-files" hidden></p><p id="import-error" class="error" role="alert"></p>
          <div id="import-job" class="task-state" hidden></div><button id="import-submit" class="primary">校验并导入</button>
          <div id="import-summary"></div>
        </form>`;
      $('#close-data').onclick=()=>dialog.close();
      const form=$('#import-form'), select=$('#browse-batch'), summaryEl=$('#import-summary'), err=$('#import-error');
      function tabs(upload){
        form.hidden=!upload;$('#local-view').hidden=upload;
        $('#new-import').setAttribute('aria-pressed',String(upload));$('#local-batches').setAttribute('aria-pressed',String(!upload));
      }
      $('#new-import').onclick=()=>tabs(true);$('#local-batches').onclick=()=>tabs(false);
      select.onchange=async()=>{
        const id=select.value;
        $('#batch-info').textContent='读取中…';
        if(!id){$('#batch-info').textContent='暂无可用批次，请导入本地数据。';return;}
        try{const data=await api('meta',{batch_id:id});if(id===select.value)$('#batch-info').innerHTML=summary(data);}
        catch(error){showError($('#batch-info'),error);}
      };
      $('#activate-batch').onclick=async()=>{if(!select.value)return;await activate(select.value,ctx.asset);dialog.close();};
      const input=(k)=>form.elements.namedItem(k);
      const has=k=>input(k).files[0]||input('path_'+k).value.trim();
      form.onchange=async event=>{
        const field=event.target;
        if(field.type==='file'&&field.files[0]&&field.name!=='labels'){
          const line=(await field.files[0].slice(0,8192).text()).split(/\r?\n/)[0];
          $('[data-headers="'+field.name+'"]').textContent='文件表头 · '+line;
        }
        const missing=['transactions','receipts','traces'].filter(k=>!has(k));
        const warn=$('#missing-files');warn.hidden=!missing.length||missing.length===3;
        warn.textContent='ETH 缺少 '+missing.map(k=>kinds[k][0]).join('、')+'，如提供代币表，仅导入可用代币。';
      };
      form.onsubmit=async event=>{
        event.preventDefault();err.textContent='';summaryEl.replaceChildren();
        const box=$('#import-job'),submit=$('#import-submit');
        current=new AbortController();const signal=current.signal;
        submit.disabled=true;
        try{
          if(!has('tokens')&&!['transactions','receipts','traces'].every(has))throw Error('请提供代币转移表或完整的 ETH 三表。');
          const sources={};
          box.hidden=false;box.innerHTML='<span></span> <button type="button" class="text-button">取消上传</button>';
          $('button',box).onclick=()=>current.abort();
          for(const [k,[label]] of Object.entries(kinds)){
            const f=input(k).files[0],path=input('path_'+k).value.trim();
            if(f&&path)throw Error(label+' 请选择文件或本地路径其中一种。');
            if(path)sources[k]=path;
            if(f){
              $('span',box).textContent='正在上传 '+f.name;
              const upload=await api('uploads',{kind:k},f,signal);sources[k]=upload.upload_id;
            }
          }
          const b=await job('imports',{name:input('name').value.trim(),sources},box,signal);
          summaryEl.innerHTML=summary(b)+'<button type="button" class="primary" id="accept-import">切换到新批次 →</button>';
          $('#accept-import').onclick=async()=>{await activate(b.batch_id,b.assets[0]);dialog.close();toast('已切换到 '+b.name);};
          summaryEl.scrollIntoView({block:'nearest'});
          const meta=await api('meta');ctx.batches=meta.batches;
          select.add(new Option(b.name,b.batch_id));
        }catch(error){if(signal.aborted)err.textContent='上传已取消。';else showError(err,error);}
        finally{submit.disabled=false;box.hidden=true;submit.textContent=err.textContent?'重新校验并导入':'校验并导入';}
      };
    }
    const select=$('#browse-batch');
    select.replaceChildren(...ctx.batches.map(b=>new Option(b.name,b.batch_id)));
    select.value=ctx.batch_id;select.onchange();
    dialog.showModal();
  };
}
