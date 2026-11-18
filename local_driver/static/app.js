'use strict';
const $=id=>document.getElementById(id);
let storageKey;let history=[];let config;const busy=new Set();
function error(message){$('error').textContent=message;$('error').hidden=false;}
function save(){try{localStorage.setItem(storageKey,JSON.stringify(history.slice(0,50)));return true;}catch{error('Local history could not be saved. Clear browser storage before sending.');return false;}}
function sessions(){const values=new Map();for(const row of history){if(row.receipt?.session&&row.receipt.session.provider===$('provider').value)values.set(row.receipt.session.id,row.receipt.session);}return [...values.values()];}
function conversations(){const selected=$('conversation').value;$('conversation').replaceChildren(new Option('New session',''));for(const item of sessions())$('conversation').add(new Option(item.title,item.id));if(sessions().some(item=>item.id===selected))$('conversation').value=selected;}
function render(){
  conversations();$('empty').hidden=history.length>0;$('deliveries').replaceChildren();
  for(const row of history){
    const card=document.createElement('article');card.className='delivery';
    const title=document.createElement('h3');title.textContent=row.request.prompt.trim().replace(/\s+/g,' ').slice(0,120);card.append(title);
    const meta=document.createElement('p');meta.textContent=`${row.request.provider} · ${row.request.session?'Follow-up':'New session'} · ${new Date(row.request.created_at).toLocaleString()}`;card.append(meta);
    const status=document.createElement('p');status.className=row.receipt&&!row.error?'status':'uncertain';status.textContent=busy.has(row.request.request_id)?'Sending…':row.error|| (row.receipt?'Webhook acknowledged':'Delivery not confirmed');card.append(status);
    const nav=document.createElement('nav');const retry=document.createElement('button');retry.className='secondary';retry.textContent=row.receipt&&!row.error?'Redeliver same event':'Retry same delivery';retry.disabled=busy.has(row.request.request_id);retry.onclick=()=>deliver(row);nav.append(retry);
    if(row.receipt){const link=document.createElement('a');link.href=row.receipt.dashboard_url;link.target='_blank';link.rel='noopener noreferrer';link.textContent='Open session ↗';nav.append(link);}card.append(nav);$('deliveries').append(card);
  }
}
async function deliver(row){
  if(busy.has(row.request.request_id)||!save())return;$('error').hidden=true;busy.add(row.request.request_id);render();
  try{
    const response=await fetch('/api/deliver',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(row.request)});
    let body;
    try{body=await response.json();}catch{throw new Error(`Delivery not confirmed: sidecar returned HTTP ${response.status} without valid JSON. Retry the same delivery.`);}
    if(!response.ok)throw new Error(typeof body.detail==='string'?body.detail:`Delivery rejected (HTTP ${response.status})`);
    row.receipt=body;delete row.error;
  }catch(e){row.error=e.message;error(e.message);}
  finally{busy.delete(row.request.request_id);save();render();}
}
async function start(){
  const response=await fetch('/api/config');if(!response.ok)throw new Error('Local driver configuration unavailable');config=await response.json();
  storageKey=`mobile-dev-webhook-deliveries-v1:${config.target_id}`;
  if(!navigator.locks)throw new Error('Use a browser with Web Locks support on localhost to preserve delivery history.');
  await navigator.locks.request(storageKey,{ifAvailable:true},async lock=>{
    if(!lock){error('This target is already open in another tab. Use that tab, or close it and reload this page.');return;}
    initialize();
    // The browser releases this lock when the page closes or reloads. Keep it
    // through every in-flight delivery so another tab cannot overwrite history.
    await new Promise(()=>{});
  });
}
function initialize(){
  try{const saved=JSON.parse(localStorage.getItem(storageKey)||'[]');if(Array.isArray(saved))history=saved.filter(row=>row?.request&&typeof row.request.prompt==='string'&&typeof row.request.request_id==='string'&&config.providers.includes(row.request.provider)&&(!row.receipt||String(row.receipt.dashboard_url).startsWith(config.dashboard_url+'/#source='))).slice(0,50);}catch{}
  $('dashboard').href=config.dashboard_url;for(const name of config.providers)$('provider').add(new Option(name==='slack'?'Slack':'Linear',name));$('provider').onchange=conversations;
  $('compose').onsubmit=async event=>{
    event.preventDefault();
    const prompt=$('prompt').value;
    if(!prompt.trim())return;
    // Capture the selection before evicting the receipt that makes it discoverable.
    const selected=sessions().find(item=>item.id===$('conversation').value)||null;
    if(history.length>=50){
      const removable=history.findLastIndex(row=>row.receipt&&!busy.has(row.request.request_id));
      if(removable<0){
        error('Local history is full of unconfirmed deliveries. Resolve them or clear history before sending more.');
        return;
      }
      history.splice(removable,1);
    }
    const row={request:{provider:$('provider').value,request_id:crypto.randomUUID(),created_at:new Date().toISOString(),prompt,session:selected}};
    history.unshift(row);
    if(!save()){render();return;}
    $('prompt').value='';render();await deliver(row);
  };
  $('clear').onclick=()=>{if(busy.size){error('Wait for current deliveries before clearing history');return;}history=[];save();render();};
  $('send').disabled=false;$('clear').disabled=false;render();
}
start().catch(e=>error(e.message));
