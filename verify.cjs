/* End-to-end replay for the bundled sample set. All API traffic is blocked. */
const {chromium}=require('playwright'), f=require('node:fs'), path=require('node:path');
const {execFileSync}=require('node:child_process');
const {pathToFileURL}=require('node:url');
const assert=require('node:assert/strict');
process.chdir(__dirname);
const folder='artifacts';
f.mkdirSync(folder,{recursive:true});
const gpu=process.argv.includes('--gpu');
const model=process.env.REVIEW_MODEL;
const python=process.env.PYTHON || (process.platform==='win32'?'python':'python3');
const mode=gpu||model?['--engine','local','--device',gpu?'gpu':'cpu',...(model?['--model',model]:[])]:['--engine','simulate'];
const started=Date.now();
function progress(phase){
 console.error(`[verify +${((Date.now()-started)/1000).toFixed(1)}s] ${phase}`);
}
const offlineLimits={timeout:120_000,killSignal:'SIGKILL'};
const load=()=>execFileSync(python,['-B','main.py',...mode,'--database',
 path.join(folder,'browser-'+(model||'default')+(gpu?'-gpu':'')+'.db'),'--report','artifacts/browser.html'],
 {encoding:'utf8',stdio:['ignore','pipe','pipe'],maxBuffer:8*1024*1024,...(gpu||model?{}:offlineLimits)});
progress('Generating the report and checking a second run');
const data=load();
assert.equal(load(),data);
const rows=data.trim().split(/\r?\n/).map(s=>JSON.parse(s));
assert.equal(rows.length,16);
const file=pathToFileURL(path.resolve('artifacts/browser.html')).href;
const run={engine:rows[0].approval.engine,results:[],errors:[],external:[],voice:[]};
(async()=>{
 progress('Starting Chromium');
 const browser=await chromium.launch({channel:process.env.BROWSER_CHANNEL||undefined,headless:true});
 try{
  const page=await browser.newPage();
  page.setDefaultTimeout(20_000);
  page.setDefaultNavigationTimeout(30_000);
  page.on('crash',()=>run.errors.push('Browser page crashed'));
  page.on('pageerror',e=>run.errors.push(String(e)));
  await page.route(/^https?:/,route=>{run.external.push(route.request().url());return route.abort();});
  const $=s=>page.locator(s);
  async function download(selector,filename){
   const [doc]=await Promise.all([page.waitForEvent('download'),$(selector).click()]);
   const output=path.join(folder,filename);
   await doc.saveAs(output);
   return JSON.parse(f.readFileSync(output,'utf8'));
  }
  for(const width of [1344,390,320]){
   await page.setViewportSize({width,height:930});
   progress(`Checking the register and invoices at ${width}px`);
   await page.goto(file);
   await page.screenshot({path:`${folder}/review-${width}.png`,fullPage:true});
   assert.match(await $('.tags').innerText(),/INV-1011/);
   assert.equal(await $('.receipt').count(),1);
   assert.deepEqual(await download('#save','sample-receipt.json'),rows.find(r=>r.id==='INV-1011').payment);
   await $('#payments').click();
   assert.match(await $('.bookTotal').innerText(),/\$24,435\.00/);
   assert.equal(await $('.ledger tr .jump').count(),5);
   assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   const receipts=await download('#saveAll','mock-payments.json');
   assert.deepEqual(receipts,rows.filter(r=>r.payment).map(r=>r.payment));
   await page.screenshot({path:`${folder}/payments-${width}.png`,fullPage:true});
   await $('.jump').filter({hasText:'INV-1006'}).click();
   assert.match(await $('.receipt').innerText(),/INV-1006/);
   await $('#voice').click();
   assert.equal(await $('#start').isVisible(),false);
   await $('#voice').click();
   if(width<900)await $('#show').press('Enter');
   await $('#query').fill('no record found');
   assert.equal(await $('article').isVisible(),false);
   await $('#reset').click();
   for(const [status,n] of [['blocked',8],['review',3],['clear',5],['',16]]){
    await $('#filter').selectOption(status);
    assert.equal(await $('.record').count(),n);
   }
   if(width<900)await $('#show').click();
   const visited=new Set();
   let docs=0,lines=0;
   for(const r of rows){
    progress(`${width}px ${r.id}`);
    if(width<900)await $('#show').click();
    await $('.record').filter({hasText:r.id}).click();
    assert.match(await $('.tags').innerText(),new RegExp(r.id));
    assert.equal(await $('.state.'+r.status).count(),1);
    assert.equal(await $('.trace li').count(),3);
    await $('.agentLog summary').click();
    assert.equal(await $('.agentLog li').count(),r.approval.handoffs.length);
    assert.match(await $('.agentLog').innerText(),/Critic/);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
    if(r.id==='INV-1011' && r.approval.engine.includes('LFM3-VL')){
     assert.match(await $('.agentLog').innerText(),/invoice_1011\.pdf/);
     assert.match(await $('.agentLog').innerText(),/Page 1/);
     await page.screenshot({path:folder+'/vision-'+width+'.png',fullPage:true});
    }
    if(r.id==='INV-1014')await page.screenshot({path:folder+'/agents-'+width+'.png',fullPage:true});
    await $('.agentLog summary').click();
    assert.equal(await $('#save').count(),r.payment?1:0);
    assert.equal(await $('.holdBox').count(),r.payment?0:1);
    if(r.payment)assert.ok((await $('.receipt').innerText()).includes(r.payment.reference));
    if(r.approval.outcome==='held')assert.match(await $('.trace').innerText(),/changed the decision/);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,`decision overflow ${r.id} at ${width}`);
    if(r.id==='INV-1013'){
     assert.match(await $('.money').innerText(),/\+\$50\.00/);
     await $('.recordLog summary').click();
     const saved=await download('#audit','rejected-decision.json');
     assert.equal(saved.receipt,null);
     assert.equal(saved.approval.outcome,'rejected');
    }
    await $('[data-tab=checks]').click();
    assert.equal(await $('.stockline').count(),r.stock.length);
    if(r.id==='INV-1007')assert.match(await $('.money').innerText(),/-\$110\.00/);
    await $('[data-tab=lines]').click();
    lines+=await $('#detail tbody tr').count();
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,`lines overflow ${r.id} at ${width}`);
    await $('[data-tab=sources]').click();
    for(const [k,name] of r.sources.entries()){
     await $(`[data-doc="${k}"]`).click();
     assert.ok((await $('#detail').innerText()).includes(name));
     assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true,`source overflow ${r.id} at ${width}`);
     docs++;
    }
    await $('[data-tab=checks]').click();
    visited.add(r.id);
   }
   assert.equal(docs,20);assert.equal(visited.size,16);assert.equal(lines,44);
   await $('[data-step="1"]').press("Enter");
   assert.match(await $('.tags').innerText(),/INV-1001/);
   run.results.push({width,cases:visited.size,documents:docs,activeLines:lines,verifiedReceipts:receipts.length,refusedPayments:rows.length-receipts.length});
  }
  // A later review must keep the receipt attached to the original approval.
  const scenario=f.mkdtempSync(path.join(folder,'history-'));
  const incoming=path.join(scenario,'invoices');
  f.mkdirSync(incoming);
  const review=name=>{
   progress(`Checking payment history (${name})`);
   const report=path.join(scenario,name+'.html');
   const row=JSON.parse(execFileSync(python,['-B','main.py','--offline','--folder',incoming,
    '--database',path.join(scenario,'ledger.db'),'--report',report],{encoding:'utf8',...offlineLimits}));
   return {row,url:pathToFileURL(path.resolve(report)).href};
  };
  const text=f.readFileSync('data/invoices/invoice_1011.txt','utf8');
  f.writeFileSync(path.join(incoming,'original.txt'),text);
  const receipt=review('first').row.payment;
  f.copyFileSync('data/invoices/invoice_1011.pdf',path.join(incoming,'match.pdf'));
  const later=review('later');
  assert.deepEqual(later.row.payment,receipt);
  assert.notEqual(later.row.approval.reference,receipt.decision);
  await page.goto(later.url);
  assert.match(await $('.receipt').innerText(),/Earlier approval/);
  f.writeFileSync(path.join(incoming,'different.txt'),text.replace('WidgetA              6','WidgetA             16')
    .replace('$1,500.00','$4,000.00').replaceAll('$3,000.00','$5,500.00'));
  const conflict=review('conflict');
  assert.equal(conflict.row.payment,null);
  for(const width of [1344,390,320]){
   await page.setViewportSize({width,height:930});
   progress(`Checking disputed receipts at ${width}px`);
   await page.goto(conflict.url);
   assert.match(await $('#title').innerText(),/\$3,000\.00/);
   assert.match(await $('#title').innerText(),/\$5,500\.00/);
   assert.match(await $('.receipt').innerText(),/Earlier approval/);
   assert.doesNotMatch(await $('#detail').innerText(),/No mock payment|previous version/);
   const context=await page.evaluate(()=>JSON.parse(facts(current)));
   assert.ok(context.payment.includes(receipt.reference));
   assert.match(context.billed,/Disputed/);
   assert.deepEqual(await download('#save','historical-receipt.json'),receipt);
   await $('.recordLog summary').click();
   const saved=await download('#audit','contested-decision.json');
   assert.equal(saved.receipt,null);
   assert.deepEqual(saved.prior_payments,[receipt]);
   assert.equal(saved.disputed.length,3);
   for(const name of ['decision','checks','lines']){
    await $(`[data-tab="${name}"]`).click();
    if(name==='checks')assert.match(await $('#detail').innerText(),/1 short/);
    assert.equal(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth),true);
   }
   await $('#payments').click();
   assert.deepEqual(await download('#saveAll','historical-register.json'),[receipt]);
   assert.match(await $('.ledger').innerText(),/Rejected/);
  }
  run.paymentHistory={originalReceipt:receipt.reference,laterReview:true,disputedCopies:3,receipts:1};
  // Enable the voice controls on a local copy in memory. No key, audio device or remote requests.
  progress('Checking simulated voice controls');
  await page.addInitScript(()=>{
   window.record={calls:0,stopped:0,events:[]};
   const mic={enabled:true,stop(){record.stopped++;}};
   window.testMic=mic;
   Object.defineProperty(navigator,'mediaDevices',{value:{getUserMedia:async()=>{
    record.calls++;
    if(window.deny)throw new DOMException('Denied','NotAllowedError');
    return {getTracks:()=>[mic],getAudioTracks:()=>[mic]};
   }}});
   window.RTCPeerConnection=class{
    iceGatheringState='complete';addTrack(){} close(){}
    createOffer(){return {sdp:'v=0\r\nm=audio 9'};}
    setLocalDescription(v){this.localDescription=v;}
    createDataChannel(){return window.testChannel=this.channel={readyState:'open',send(s){record.events.push(JSON.parse(s));},close(){}};}
    setRemoteDescription(){
     for(const evt of [{type:'session.started'},{type:'session.delegation.created',delegation:{id:'sample'}}]){
      this.channel.onmessage({data:JSON.stringify(evt)});
     }
    }
   };
   window.fetch=async(url,opts)=>{
    if(url!=='/session'||Object.keys(JSON.parse(opts.body)).join()!=='sdp')throw Error('Unexpected request');
    return {ok:true,json:async()=>({sdp:'v=0\r\nm=audio 9'})};
   };
  });
  const html=f.readFileSync('artifacts/browser.html','utf8').replace('const voiceEnabled = false','const voiceEnabled = true');
  await page.route('https://mock.local/',route=>route.fulfill({contentType:'text/html',body:html}));
  await page.goto('https://mock.local/');
  await $('#voice').click();
  assert.equal(await page.evaluate(()=>record.calls),0);
  await $('#start').click();
  await page.waitForFunction(()=>record.events.length>0);
  await $('[data-step="1"]').click();
  assert.equal(await page.evaluate(()=>testMic.enabled),false);
  assert.equal(await $('#start').isVisible(),false);
  assert.match(await $('#callState').innerText(),/Waiting for the session/);
  await page.evaluate(async()=>{
   await new Promise(resolve=>setTimeout(resolve,3000));
   testChannel.onmessage({data:JSON.stringify({type:'session.closed',usage:{active_seconds:15}})});
  });
  assert.match(await $('#callState').innerText(),/Voice ended/);
  const r=await page.evaluate(()=>record);
  assert.equal(r.stopped,1);
  assert.equal(r.events[0].delegation_id,'sample');
  assert.equal(JSON.parse(r.events[0].content).invoice,'INV-1011');
  assert.equal(JSON.parse(r.events[0].content).vendor,'Summit Manufacturing Co.');
  assert.match(JSON.parse(r.events[0].content).payment,/Mock receipt/);
  assert.ok(!r.events[0].content.includes('raw'));
  assert.equal(r.events.at(-1).type,'session.close');
  await $('#start').click();
  await page.waitForFunction(()=>record.events.length===3);
  await $('#stop').click();
  await page.evaluate(()=>testChannel.onclose());
  assert.match(await $('#callState').innerText(),/Final usage is unconfirmed/);
  assert.equal(await page.evaluate(()=>record.stopped),2);
  await page.evaluate(()=>window.deny=true);
  await $('#start').click();
  assert.match(await $('#callState').innerText(),/denied/);
  run.voice=['Offline disabled','Explicit start','Simulated delegation','Mute on navigation','Delayed closure','Unconfirmed disconnect','Permission denied'];
  assert.deepEqual(run.errors,[]);assert.deepEqual(run.external,[]);
  console.log(JSON.stringify(run));
 }finally{
  f.writeFileSync(folder+'/replay.json',JSON.stringify(run,null,2));
  progress('Closing Chromium');
  await browser.close();
 }
})().catch(e=>{console.error(e);process.exitCode=1;});
