'use strict';
const el = id => document.getElementById(id);
const cases = JSON.parse(el("batch").textContent);
if (!getComputedStyle(document.documentElement).getPropertyValue('--foreground')) document.body.classList.add('standalone');
const names = {blocked:'Rejected',review:'On hold',clear:'Approved'};
const stateOf = c=>({approved:'clear',held:'review',rejected:'blocked'})[c.approval.outcome];
const esc = value => String(value??'').replace(/[&<>"']/g, c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const amount = (cents,currency='USD') => new Intl.NumberFormat('en-US',{style:'currency',currency}).format(cents/100);
const date = d => d ? new Date(`${d}T12:00:00`).toLocaleDateString('en-US',{month:'short',day:'numeric',year:'numeric'}): 'Missing';
const issue = (c,key) => c.issues.some(i=>i.code===key);
const files = cases.flatMap(c=>c.docs);
const active = c=>c.docs[0];
const vendor = c=>c.vendor || 'Missing vendor';
const icon = (status) => `<svg width="15" height="15" viewBox="0 0 18 18" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="9" cy="9" r="7.6"/><path d="${{blocked:'M5.6 9h6.8',review:'M9 5v4.7M9 12.5v.2',clear:'m5.6 9 2.4 2.4 4.7-5'}[status]}"/></svg>`;
const arrow = dir=>`<svg width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="${dir<0?'M10 3 5 8l5 5':'m6 3 5 5-5 5'}"/></svg>`;
const receiptsFor=c=>c.payment?[c.payment]:(c.prior_payments||[]);
const ledger=new Map();
for(const c of cases){
 for(const receipt of receiptsFor(c)){
  if(!ledger.has(receipt.decision))ledger.set(receipt.decision,{c,receipt});
 }
}
const register=[...ledger.values()];
let current = cases.find(c=>c.payment&&c.docs.length>1)||cases.find(c=>c.payment)||cases[0];
let visible = cases, tab='decision', selectedDoc=0;
const toggles = [...document.querySelectorAll('[data-tab]')];
el('size').textContent=`${files.length} source ${files.length===1?'file':'files'} across ${cases.length} ${cases.length===1?'invoice':'invoices'}`;
el('filter').innerHTML = '<option value="">All decisions</option>'+ Object.entries(names).map(([key,text])=>`<option value="${key}">${text} (${cases.filter(c=>stateOf(c)===key).length})</option>`).join('');
function menu(open) {
 el('queue').classList.toggle('open',open);
 el('show').setAttribute('aria-expanded',String(open));
 if(open){el('query').focus();revealSelection();}
}
function choose(c,close=true){
 if(!c)return;
 if(c!==current)endVoice();
 current=c; selectedDoc=0; tab='decision';
 if(close)menu(false);
 paint();
}
function filter(){
 const q=el('query').value.trim().toLowerCase();
 visible=cases.filter(c=>(!el('filter').value || stateOf(c)===el('filter').value) &&
  [vendor(c),c.id,...c.docs.map(d=>d.file)].some(x=>x.toLowerCase().includes(q)));
 if(!visible.length)endVoice();
 if(visible.length&&!visible.includes(current))choose(visible[0],false);
 else paint();
}
function comparison(c){
 return `<div class="claims"><h2>Conflicting copies</h2>
 <p>Confirm the correct invoice with the vendor. No amount was selected for payment.</p>
 ${c.disputed.map(d=>`<div><strong>${esc(d.file)}</strong>
 <span>Invoiced <b>${amount(d.stated,d.currency)}</b></span>
 <span>Recalculated <b>${amount(d.computed,d.currency)}</b></span></div>`).join('')}</div>`;
}
function paint(){
 el('count').textContent=`${visible.length} of ${cases.length}`;
 document.querySelector('article').hidden=!visible.length;
 el('voice').disabled=!visible.length;
 if(!visible.length){el('voicePanel').hidden=true;el('voice').setAttribute('aria-expanded','false');}
 el('show').innerHTML=`<span>Browse invoices (${visible.length})</span><span class="small">${visible.length?esc(current.id):'Clear filters'} ⌄</span>`;
 el('list').innerHTML=visible.map(c=>`<button class="record" aria-current="${current===c}" data-index="${cases.indexOf(c)}">
   <strong>${esc(vendor(c))}</strong><span class="row"><span class="id"><span class="${stateOf(c)}" aria-label="${names[stateOf(c)]}">${icon(stateOf(c))}</span>${esc(c.id)}</span><span>${c.disputed?'Disputed':amount(active(c).total,active(c).currency)}</span></span></button>`).join('') ||
  '<p role="status">No matching invoices.</p><button class="link" id="reset">Clear filters</button>';
 revealSelection();
 const c=current,d=active(c), money=x=>amount(x,d.currency);
 el('title').innerHTML=`<div class="info"><div class="tags">${esc(c.id)}${d.revision?' / '+esc(d.revision):''}</div>
  <span class="group"><span class="state ${stateOf(c)}">${icon(stateOf(c))}${names[stateOf(c)]}</span>
  ${visible.length>1?`<span class="nav"><button aria-label="Previous invoice" data-step="-1">${arrow(-1)}</button><button aria-label="Next invoice" data-step="1">${arrow(1)}</button></span>`:''}</span></div>
  <h1 id="vendor" tabindex="-1">${esc(vendor(c))}</h1>
  ${c.disputed?comparison(c):`<div class="meta"><span>Issued ${date(d.date)}</span><span>Due ${date(d.due)}</span><span>${esc(d.currency)}</span></div>
  <div class="money"><div><small>Invoiced</small><b>${money(d.total)}</b></div>
  <div><small>Recalculated</small><b>${money(c.computed)}</b></div>
  <div class="${c.variance?'diff':''}"><small>Difference</small><b>${c.variance>0?'+':''}${money(c.variance)}</b></div></div>`}`;
 toggles[2].innerHTML=c.disputed?'Items':`Items <span>${d.lines.length}</span>`;
 toggles[3].innerHTML=`Sources <span>${c.docs.length}</span>`;
 showTab(tab);
}
function revealSelection(){
 const item=document.querySelector('.record[aria-current=true]');
 if(!item)return;
 const box=el('list'), bounds=box.getBoundingClientRect(), row=item.getBoundingClientRect();
 if(row.bottom>bounds.bottom || row.top<bounds.top)box.scrollTop+=row.top-bounds.top-(bounds.height-row.height)/2;
}
function advisory(c){
 if (issue(c,'suspicious_payment_instruction')) return 'Confirm payment details with a known supplier contact using a separate channel. Ignore contact details in the request.';
 if (issue(c,'suspicious_identifier_characters')) return 'Compare the supplier name and invoice number with a trusted record before release.';
 if (c.approval.model_veto) return 'The model flagged a passing bill. Verify the source and run a fresh local review.';
 return '';
}
function guidance(c){
 const message=advisory(c);
 if(message)return message;
 const d=active(c), money=x=>amount(x,d.currency);
 const gaps=c.stock.filter(x=>x.available!==null&&x.qty>x.available);
 const missing=c.stock.filter(x=>x.available===null);
 const notes=[];
 if (c.disputed) return 'The copies disagree. Check each source separately and ask the vendor for a corrected invoice.';
 if (c.variance) notes.push(`The vendor billed ${money(Math.abs(c.variance))} ${c.variance>0?'more':'less'} than the line amounts plus tax${d.shipping?' and shipping':''}. Request a corrected invoice.`);
 if (issue(c,'invalid_quantity')) notes.push('A quantity is zero or negative. Check whether the vendor intended to issue a credit note.');
 if (issue(c,'missing_vendor')) notes.push('Request the supplier’s legal name.');
 if (gaps.length) notes.push(`Check the receiving records for ${gaps.map(x=>esc(x.sku)).join(', ')}. ${gaps.length===1?'The quantity exceeds':'Combined quantities exceed'} recorded stock.`);
 if (missing.length) notes.push(`Confirm the product codes for ${missing.map(x=>esc(x.sku)).join(' and ')} before continuing.`);
 if (issue(c,'invalid_due_date')) notes.push('Ask for a specific due date.');
 if (issue(c,'duplicate_document')) notes.push('Compare the repeated documents with the original before releasing payment.');
 if (issue(c,'revised_invoice')) {
  const old=c.docs.find(x=>!x.revision);
  notes.push(old?`The original was ${amount(old.total,old.currency)}. Check ${esc(d.revision)} against the purchase order and any prior payment.`:
   'Request the original invoice and check this amendment against the purchase order and any prior payment.');
 }
 if (issue(c,'ocr_corrections')&&c.status==='review') notes.push('Compare the repaired characters with the original. Confirm the date, product names and amounts before proceeding.');
 if (issue(c,'non_usd_currency')) notes.push(`Verify the ${esc(d.currency)} exchange rate and the applicable approval threshold.`);
 if (issue(c,'high_value')) notes.push('This invoice also exceeds the $10,000 review threshold.');
 if (c.status==='clear') notes.push('The amounts reconcile and all requested quantities fit the inventory snapshot.');
 if (issue(c,'cross_format_match')) notes.push('Both sources agree. Treat them as one invoice.');
 if (!notes.length) notes.push(esc(c.issues[0]?.message || 'Check the source before proceeding.'));
 return notes.join(' ');
}
function stockRows(stock){
 return stock.map(({sku,qty,available})=>{
  const unknown=available===null, invalid=qty<=0;
  const total=Math.max(1,available??0,qty);
  const fill=unknown||invalid?0:100*Math.min(available,qty)/total;
  const gap=unknown||invalid?0:100*Math.max(0,qty-available)/total;
  const label=unknown?'Unknown':invalid?'Invalid':gap?`${qty-available} short`:'Covered';
  return `<div class="stockline"><strong>${esc(sku)}</strong>
  <div class="track" aria-hidden="true"><i class="solid" style="width:${fill}%"></i><i class="short" style="width:${gap}%"></i></div>
  <span class="right" aria-label="${qty} requested, ${unknown?'unknown':available} in stock">${qty} <span class="small">/ ${unknown?'?':available}</span></span>
  <span class="right ${unknown||invalid||gap?'bad':'clear'}">${label}</span></div>`;
 }).join('');
}
function checks(c){
 const legend=`<div class="legend"><span><i class="solid key"></i>In stock</span><span><i class="short key"></i>Shortfall</span></div>`;
 const rows=c.disputed?c.disputed.map(d=>`<h3 class="copyName">${esc(d.file)}</h3>${stockRows(d.stock)}`).join(''):stockRows(c.stock);
 return `<div class="labels"><h2>Inventory check</h2>${legend}</div>
 <p class="small">Units requested / available, grouped by product</p>${rows}
 <div class="reason"><strong>${{blocked:'What blocks payment',review:'What to verify',clear:'Checks passed'}[c.status]}</strong>
 <p>${guidance(c)}</p><button id="inspect">${issue(c,'revised_invoice')||issue(c,'ocr_corrections')?'Inspect sources':'Check the arithmetic'}</button></div>
 ${c.issues.length?`<details><summary>Review log (${c.issues.length})</summary><ul>${c.issues.map(i=>`<li>${esc(i.message)}</li>`).join('')}</ul></details>`:''}`;
}
function lines(c){
 if(c.disputed){
  const docs=new Map(c.docs.map(d=>[d.file,d]));
  return c.disputed.map(d=>`<h3 class="copyName">${esc(d.file)}</h3>${lines({...d,docs:[docs.get(d.file)]})}`).join('');
 }
 const d=active(c),money=x=>amount(x,d.currency);
 const sum=d.lines.reduce((s,l)=>s+l.qty*l.unit,0);
 const line=(name,total,cls='')=>`<tr class="${cls}"><td colspan="3">${name}</td><td>${money(total)}</td></tr>`;
 return `<table aria-label="Invoice calculation"><thead><tr><th>Product</th><th>Units</th><th>Unit price</th><th>Amount</th></tr></thead><tbody>${d.lines.map(l=>`<tr><td>${esc(l.sku)}<span class="small">${esc(l.note)}</span></td><td>${l.qty}</td><td>${money(l.unit)}</td><td>${money(l.qty*l.unit)}</td></tr>`).join('')}</tbody>
 <tfoot>${line('Line subtotal',sum)}${d.subtotal!=null&&d.subtotal!==sum?line('Stated subtotal',d.subtotal,'bad'):''}${line('Tax',d.tax)}${d.shipping?line('Shipping',d.shipping):''}${line('Recalculated total',c.computed)}</tfoot></table>`;
}
function sources(c){
 const d=c.docs[selectedDoc];
 const labels=c.docs.map(s=>s.revision||(issue(c,'revised_invoice')?'Original':s.format.toUpperCase()));
 const tabs=labels.map((v,i)=>{
  const suffix=labels.indexOf(v)===labels.lastIndexOf(v)?'':' '+labels.slice(0,i+1).filter(x=>x===v).length;
  return `<button data-doc="${i}" aria-pressed="${selectedDoc===i}">${esc(v+suffix)}</button>`;
 });
 return `<div class="sourcehead"><h2>Source documents</h2><div>${tabs.join('')}</div></div>
 <p>${esc(d.file)} &nbsp; ${amount(d.total,d.currency)}</p>
 ${d.corrections.length?`<details open><summary>Extraction notes</summary><ul>${d.corrections.map(s=>`<li>${esc(s)}</li>`).join('')}</ul></details>`:''}
 <pre tabindex="0" aria-label="Source text">${esc(d.raw)}</pre>`;
}
const timeLabel=s=>new Date(s).toLocaleString('en-US',{month:'short',day:'numeric',year:'numeric',hour:'numeric',minute:'2-digit',timeZone:'UTC'})+' UTC';
const reviewIcon=path=>`<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${path}"/></svg>`;
const downloadIcon=reviewIcon('M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5');
const paperIcon=reviewIcon('M5 3h10l4 4v14H5z M14 3v5h5M9 12h6M9 16h4');
const glassIcon=reviewIcon('M16 16l5 5M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 0 1 15 0');
function agentTrail(c){
 const a=c.approval, events=a.handoffs;
 const steps=events.map(e=>`<li><strong>${esc(e.agent)}</strong><div>${esc(e.result)}
 <small>${e.tool==='read_page'?
    'Page '+esc(e.facts.page)+' of '+esc(e.facts.file)+'. Read '+esc(e.facts.digits):
    esc(e.tool.replaceAll('_',' '))}</small></div></li>`).join('');
 return `<details class="agentLog"><summary>Review steps <span>${esc(a.engine)}</span></summary>
 <ol>${steps}</ol></details>`;
}
function decision(c){
 const a=c.approval, receipts=receiptsFor(c), status=stateOf(c), held=status==='review';
 const earlier=receipts.some(r=>r.decision!==a.reference);
 const d=active(c), n=c.docs.length, products=c.stock.length;
 const lead=a.proposal==='approved'?'Proposed approval':'Proposed rejection';
 const proposal=a.proposal==='approved'
  ? `The initial checks passed for ${products===1?'one product':products+' products'}.`
  : a.reasons[0];
 const matched=issue(c,'cross_format_match')?`${n===2?'Both sources':n+' sources'} match one invoice. `:'';
 const text=earlier?'An earlier approval already has a receipt. No additional payment was issued.':
  held?'Payment is paused until the exception is resolved.':
  c.payment?`One mock payment was recorded for ${amount(c.payment.cents)}.`:'The invoice failed validation. The payment step was skipped.';
 const explanation=c.disputed?'Each active copy was checked separately. No single amount can be verified.':
  held?holdReason(c):a.critique;
 const side=receipts.length?`<section>${receipts.map((receipt,index)=>`<section class="receipt" aria-label="Mock payment receipt">
    <div class="receiptTitle">${paperIcon}${earlier?'Earlier approval receipt':'Mock payment receipt'}</div>
    <strong>${amount(receipt.cents,receipt.currency)}</strong>
    <div class="payee">${esc(receipt.vendor)}</div>
    <dl><dt>Invoice</dt><dd>${esc(receipt.invoice)}</dd>
    <dt>Reference</dt><dd>${esc(receipt.reference)}</dd>
    <dt>Recorded</dt><dd>${timeLabel(receipt.recorded)}</dd>
    ${earlier?`<dt>Paid under</dt><dd>Decision ${esc(receipt.decision.slice(0,12))}</dd>`:''}</dl>
    <button ${index===0?'id="save"':''} data-receipt="${index}" class="outline">${downloadIcon}Save receipt</button></section>`).join('')}
    ${!c.payment?`<p>${esc(held?holdAction(c):guidanceText(c))}</p>`:''}</section>`:
   `<section class="holdBox ${status}"><div class="receiptTitle">${icon(status)}No mock payment</div>
   <p>${esc(held?holdAction(c):guidanceText(c))}</p>
   <button class="link" data-view="${held?'sources':'checks'}">${held?(c.docs.length>1?'Compare sources':'Inspect source'):'Inspect checks'}</button></section>`;
 const step=(icon,title,s,tone='')=>`<li class="${tone}"><i>${icon}</i><div><strong>${esc(title)}</strong><p>${esc(s)}</p></div></li>`;
 return `<div class="decision">
 <section><h2>Approval history</h2>
 <ol class="trace">${step(paperIcon,lead,matched+proposal)}
 ${step(glassIcon,a.overridden?'Review changed the decision':a.rounds>1?'Second review':'Independent check',explanation)}
 ${step(icon(status),({clear:'VP approved',blocked:'VP rejected',review:'VP placed on hold'})[status],text,status)}</ol>
 </section>${side}</div>
 ${!c.payment && a.reasons.length>1?`<details class="exceptions"><summary>All reasons for this decision (${a.reasons.length})</summary><ul>${a.reasons.map(r=>`<li>${esc(r)}</li>`).join('')}</ul></details>`:''}
 ${c.skipped?.length?`<p class="small">Separate files skipped. ${esc(c.skipped.join(' '))}</p>`:''}
 ${agentTrail(c)}
 <details class="recordLog"><summary>Decision record</summary><p class="small">${timeLabel(a.recorded)}. ${a.rounds===1?'One review pass.':'Two review passes.'}</p>
 <ul>${a.reasons.map(reason=>`<li>${esc(reason)}</li>`).join('')}</ul>
 <button class="link" id="audit">Save decision record</button></details>`;
}
function holdReason(c){
 const d=active(c),old=c.docs.find(x=>!x.revision);
 if(issue(c,'revised_invoice')&&!old)return 'This source is an amendment. Confirm it against the original before release.'
 if(issue(c,'revised_invoice'))return `The original lists ${amount(old.total,old.currency)}. Revision ${d.revision} lists ${amount(d.total,d.currency)} under the same invoice number.`;
 if(issue(c,'ocr_corrections'))return 'The reader corrected characters in the source. Someone must confirm the extracted values.';
 if(issue(c,'non_usd_currency'))return `The invoice uses ${d.currency}. The approval limit and payment ledger use USD.`;
 return c.approval.critique;
}
function holdAction(c){
 if(advisory(c))return advisory(c);
 if(issue(c,'duplicate_document'))return 'Confirm which copy to keep and check the ledger for an earlier receipt.';
 if(issue(c,'revised_invoice'))return 'Check the purchase order amendment and any previous payment before accepting the revision.';
 if(issue(c,'ocr_corrections'))return 'Confirm the date, product names and charges against the original document.';
 if(issue(c,'non_usd_currency'))return 'Request a verified exchange rate and confirm the approval limit in dollars.';
 if(issue(c,'high_value'))return 'Obtain a second authorization for the amount above the review threshold.';
 if(issue(c,'ambiguous_vendor_alias')||issue(c,'possible_revision_alias'))return 'Verify the supplier identifier and check the previous invoice before releasing funds.';
 return c.approval.reasons[0]||'Resolve the outstanding exception with the approver before proceeding.';
}
function guidanceText(c){
 if(advisory(c))return advisory(c);
 if(issue(c,'line_mismatch'))return 'Ask for a corrected line amount. The quantity multiplied by the unit price does not match the source.';
 if(c.variance)return `Request a corrected invoice. The billed amount is ${amount(Math.abs(c.variance),active(c).currency)} ${c.variance>0?'above':'below'} the calculated total.`;
 if(issue(c,'unknown_item'))return 'Verify the unknown product codes against the inventory catalog before resubmission.';
 if(issue(c,'invalid_quantity'))return 'Request a corrected invoice or a separate credit note.';
 if(issue(c,'document_conflict'))return 'Resolve the differences between the copies with the vendor.';
 if(c.stock.some(s=>s.qty>s.available))return 'Check delivery records and available inventory with the receiving team.';
 return 'Resolve the failed checks before resubmitting this invoice.';
}
function saveRecord(data,name){
 const url=URL.createObjectURL(new Blob([JSON.stringify(data,null,2)],{type:'application/json'}));
 const link=document.createElement('a');link.href=url;link.download=name;
 link.click();setTimeout(()=>URL.revokeObjectURL(url),1500);
}
function openRegister(show){
 endVoice();
 el('voicePanel').hidden=true;el('voice').setAttribute('aria-expanded','false');
 el('register').hidden=!show; el('invoices').hidden=show;el('voice').hidden=show;
 el('review').setAttribute('aria-pressed',String(!show));
 el('payments').setAttribute('aria-pressed',String(show));
 if(!show){revealSelection();return;}
 const cents=register.reduce((sum,row)=>sum+row.receipt.cents,0);
 const held=cases.filter(c=>stateOf(c)==='review').length;
 const count=register.length;
 const approved=cases.filter(c=>stateOf(c)==='clear').length;
 el('register').innerHTML=`<div class="bookHead"><div><h1>Mock payments</h1>
 <p>${cases.length===1?'Only receipts for this invoice are shown.':'Only receipts for the invoices in this report are shown.'} Earlier approvals are included.</p>
 <p>Current review · ${approved} approved, ${held} on hold and ${cases.length-approved-held} rejected.</p></div>
 <div class="bookTotal"><span>Simulated total in USD</span><strong>${amount(cents)}</strong></div></div>
 ${count?`<table class="ledger"><thead><tr><th>Vendor and invoice</th><th>Receipt</th><th>Amount</th></tr></thead><tbody>
 ${register.map(({c,receipt:r})=>`<tr><td><button class="jump" data-invoice="${cases.indexOf(c)}">${esc(r.vendor)}<span class="small">${esc(r.invoice)} · ${names[stateOf(c)]}${r.decision!==c.approval.reference?' · Earlier receipt':''}</span></button></td><td>${esc(r.reference)}</td><td>${amount(r.cents,r.currency)}</td></tr>`).join('')}
 </tbody></table><button class="outline" id="saveAll">${downloadIcon}Save payment register</button>`:
 '<p>No invoices in this report have a mock receipt. Open Invoices to inspect the review decisions.</p>'}`;
}
el('paidCount').textContent=register.length;
el('payments').onclick=()=>openRegister(true);
el('review').onclick=()=>openRegister(false);
el('register').onclick=e=>{
 if(e.target.closest('#saveAll'))saveRecord(register.map(row=>row.receipt),'mock-payments.json');
 const b=e.target.closest('[data-invoice]');
 if(b){
  el('query').value=el('filter').value='';visible=cases;
  openRegister(false);choose(cases[Number(b.dataset.invoice)]);el('vendor').focus();
 }
};
el('detail').addEventListener('click',e=>{
 const save=e.target.closest('[data-receipt]');
 if(save){
  const receipt=receiptsFor(current)[Number(save.dataset.receipt)];
  saveRecord(receipt,receipt.reference+'.json');
 }
 if(e.target.closest('#audit'))saveRecord({invoice:current.id,vendor:current.vendor,approval:current.approval,
  checks:current.issues,receipt:current.payment,prior_payments:current.prior_payments,disputed:current.disputed,
  sources:current.docs.map(d=>d.file)},'review-'+current.approval.reference.slice(0,10)+'.json');
 if(e.target.dataset.view){showTab(e.target.dataset.view);toggles.find(b=>b.dataset.tab===tab).focus();}
});
function showTab(name){
 tab=name;
 for(const b of toggles)b.setAttribute('aria-pressed',String(b.dataset.tab===tab));
 el('detail').innerHTML=({decision,checks,lines,sources})[tab](current);
}
el('show').onclick=()=>menu(!el('queue').classList.contains('open'));
el('query').oninput=filter;el('filter').onchange=filter;
el('list').onclick=e=>{
 const b=e.target.closest('[data-index]');
 if(b) {
  const narrow=el('queue').classList.contains('open');
  choose(cases[Number(b.dataset.index)]);
  (narrow?el('vendor'):document.querySelector('.record[aria-current=true]')).focus({preventScroll:!narrow});
 }
 if(e.target.id==='reset'){el('query').value=el('filter').value='';filter();el('query').focus();}
};
el('title').onclick=e=>{
 const b=e.target.closest('[data-step]');
 if(b){const dir=Number(b.dataset.step);choose(visible[(visible.indexOf(current)+dir+visible.length)%visible.length]);
 document.querySelector(`[data-step="${dir}"]`).focus({preventScroll:true});}
};
toggles.forEach(b=>b.onclick=()=>showTab(b.dataset.tab));
el('detail').onclick=e=>{
 if(e.target.id==='inspect'){showTab(e.target.textContent==='Inspect sources'?'sources':'lines');toggles.find(b=>b.dataset.tab===tab).focus();}
 if(e.target.dataset.doc!=null){selectedDoc=Number(e.target.dataset.doc);showTab('sources');document.querySelector(`[data-doc="${selectedDoc}"]`).focus();}
};
document.addEventListener('keydown',e=>{if(e.key==='Escape'&&el('queue').classList.contains('open')){menu(false);el('show').focus();}});
paint();
let call=null,closing=false;
el('voiceHelp').textContent=voiceEnabled?
  'AI voice uses your microphone and this invoice’s review facts. Starting a call uses your OpenAI API balance. Check credits first. Calls end after 60 seconds or when you change invoices.':
  'This is an offline report. Open the local voice version after key setup to ask about an invoice. Your microphone stays off here.';
el('start').hidden=!voiceEnabled;
el('voice').onclick=()=>{
 const open=el('voicePanel').hidden;
 if(!open)endVoice();
 el('voicePanel').hidden=!open;
 el('voice').setAttribute('aria-expanded',String(open));
};
function endVoice(text='Voice ended.',finalized=false){
 if(!call)return;
 const old=call;
 call=null;
 clearTimeout(old.timer);
 old.abort.abort();
 // Mute immediately. Keep transport alive until the terminal usage event arrives.
 old.stream?.getTracks().forEach(t=>{t.enabled=false;});
 el('playback').srcObject=null;el('playback').hidden=true;
 el('stop').hidden=true;
 const unconfirmed='Voice disconnected. Final usage is unconfirmed. Check API usage before reconnecting.';
 const clean=message=>{
  if(old.cleaned)return;
  old.cleaned=true;
  clearTimeout(old.closeTimer);
  old.stream?.getTracks().forEach(t=>t.stop());
  old.channel?.close();old.peer?.close();
  closing=false;
  el('start').hidden=!voiceEnabled;
  el('callState').textContent=message;
 };
 if(finalized)return clean(text);
 if(old.channel?.readyState!=='open')return clean(old.started?unconfirmed:text);
 closing=true;
 el('callState').textContent='Microphone muted. Waiting for the session to close…';
 old.channel.onmessage=e=>{
  let evt;try{evt=JSON.parse(e.data);}catch{return;}
  if(evt.type==='session.closed')clean(text);
 };
 old.channel.onclose=()=>clean(unconfirmed);
 old.closeTimer=setTimeout(()=>clean(unconfirmed),15000);
 try{old.channel.send(JSON.stringify({type:'session.close'}));}catch{clean(unconfirmed);}
}
function facts(c){
 const d=active(c),fmt=v=>amount(v,d.currency);
 const receipts=receiptsFor(c);
 const payment=receipts.some(r=>r.decision!==c.approval.reference)?
  `Earlier mock ${receipts.length===1?'receipt '+receipts[0].reference:receipts.length+' receipts'} on file. No additional payment was issued.`:
  c.payment?'Mock receipt '+c.payment.reference+'. No real money moved.':'No payment. This is a read-only simulation.';
 const summary={
  invoice:c.id, vendor:vendor(c), status:names[stateOf(c)], payment,
  ...(c.disputed?{billed:'Disputed. No authoritative amount.'}:{
   issued:d.date, due:d.due, billed:fmt(d.total), currency:d.currency,
   from_lines_tax_shipping:fmt(c.computed), stated_minus_calculated:fmt(c.variance),tax:fmt(d.tax), shipping:fmt(d.shipping)}),
  model_veto:Boolean(c.approval.model_veto), review_rounds:c.approval.rounds,
  ...(c.approval.model_veto ? {hold_reason:'Model flagged a passing bill for manual review.'}:{}),
  requested_vs_stock:c.disputed?undefined:c.stock.slice(0,6), checks:[...new Set(c.issues.map(i=>i.code))],
  versions:c.docs.map(x=>[x.revision||'original',amount(x.total,x.currency)]).slice(0,4),
 };
 // Drop optional fields whole, never part of an encoded value.
 for(const field of ['versions','requested_vs_stock','checks']){
  if(JSON.stringify(summary).length<=1100) break;
  delete summary[field];
  summary.details_omitted=true;
 }
 if(JSON.stringify(summary).length>1100) return JSON.stringify({status:summary.status,details_omitted:true,payment:summary.payment});
 return JSON.stringify(summary);
}
async function startVoice(){
 if(call||closing||!voiceEnabled)return;
 const ctx={abort:new AbortController(), invoice:current};
 call=ctx;
 const finish=msg=>{if(call===ctx)endVoice(msg);};
 const status=msg=>{if(call===ctx)el('callState').textContent=msg;};
 el('start').hidden=true;el('stop').hidden=false;
 status('Waiting for microphone permission…');
 try{
  const stream=await navigator.mediaDevices.getUserMedia({audio:true});
  if(ctx!==call){stream.getTracks().forEach(t=>t.stop());return;}
  ctx.stream=stream;status('Connecting to GPT Live 1.2…');
  const peer=ctx.peer=new RTCPeerConnection();
  ctx.timer=setTimeout(()=>finish('Connection timed out. Check your API usage before reconnecting.'),30000);
  peer.onconnectionstatechange=()=>{if(['failed','disconnected','closed'].includes(peer.connectionState))finish('Voice disconnected.');};
  stream.getAudioTracks().forEach(t=>{peer.addTrack(t,stream);t.onended=()=>finish('Microphone disconnected.');});
  peer.ontrack=e=>{
   if(call!==ctx)return;
   const a=el('playback'); a.srcObject=new MediaStream([e.track]);
   a.play().catch(()=>{if(call===ctx){a.hidden=false;a.controls=true;status('Press play to hear the voice.');}});
  };
  const ch=ctx.channel=peer.createDataChannel('oai-events');
  ch.onclose=()=>finish('Voice disconnected.');
  ch.onmessage=e=>{
   if(call!==ctx)return;
   let evt;try{evt=JSON.parse(e.data);}catch{return;}
   if(evt.type==='session.started'){
    ctx.started=true;
    status(`Listening for questions about ${ctx.invoice.id}.`);
   }
   if(evt.type==='session.delegation.created'&&evt.delegation?.id&&ch.readyState==='open'){
    ch.send(JSON.stringify({type:'session.commentary.append',event_id:crypto.randomUUID(),
     delegation_id:evt.delegation.id,content:facts(ctx.invoice)}));
   }
   if(evt.type==='session.closed')endVoice('Voice ended.',true);
   if(evt.type==='error')finish('The voice service reported an error. Check API usage before reconnecting.');
  };
  await peer.setLocalDescription(await peer.createOffer());
  if(peer.iceGatheringState!=='complete'){
   await new Promise((resolve,reject)=>{
    const timeout=setTimeout(()=>reject(new Error('ICE timeout')),9000);
    peer.onicegatheringstatechange=()=>{if(peer.iceGatheringState==='complete'){clearTimeout(timeout);resolve();}};
   });
  }
  if(call!==ctx)return;
  clearTimeout(ctx.timer); ctx.timer=setTimeout(()=>finish('Voice ended at the one-minute limit.'),60000);
  const res=await fetch('/session',{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({sdp:peer.localDescription.sdp}),signal:ctx.abort.signal});
  const data=await res.json();
  if(!res.ok)return finish(data.error||'Could not connect. Check your local voice setup.');
  if(call===ctx)await peer.setRemoteDescription({type:'answer',sdp:data.sdp});
 }catch(err){
  finish(err.name==='NotAllowedError'?'Microphone access was denied. Check browser permissions.':
    'Could not start voice. Check your microphone, connection and API access.');
 }
}
el('start').onclick=startVoice;el('stop').onclick=()=>endVoice();
window.addEventListener('pagehide',()=>endVoice());
document.addEventListener('visibilitychange',()=>{if(document.hidden)endVoice('Voice stopped when the page was hidden.');});
