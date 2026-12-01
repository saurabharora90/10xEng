const $ = id => document.getElementById(id);
let state = {sessions: [], jobs: [], events: [], workers: []};
const authMode = document.body.dataset.uiAuth;
const adminPage = document.body.dataset.page === 'admin';
const workerUpdates = new Set();
const pairingNames = new Map();
const pairingApprovals = new Set();
const requesterNames = new Map();
const requesterRequests = new Map();

async function refreshRequesterNames(session, jobs) {
  if (!session || !jobs.some(job=>/^(slack|linear|github):/.test(job.requester || ''))) return;
  const key=session+':'+jobs.map(job=>job.id).join(',');
  if ((requesterRequests.get(key) || 0)>Date.now()) return;
  requesterRequests.set(key,Infinity);
  try {
    const names=await api(`/api/sessions/${session}/requesters?history_limit=${historyLimit}`);
    for (const [job,name] of Object.entries(names)) requesterNames.set(job,name);
    requesterRequests.set(key,Date.now()+60000);
    if (selected===session) updateDetail(state.jobs.filter(job=>job.session===session));
  } catch {
    requesterRequests.set(key,Date.now()+60000);
  }
}
function linkedSession() {
  return /^#session=([a-f0-9]{32})(?:&view=simulator)?$/.exec(location.hash)?.[1] || null;
}
function linkedSource() {
  if (!location.hash.startsWith('#source=')) return null;
  try { const value=decodeURIComponent(location.hash.slice(8));return value && value.length<=300 ? value : null; }
  catch { return null; }
}
let selected = linkedSession();
let pendingSource = linkedSource();
window.addEventListener('hashchange',()=>{selected=linkedSession();pendingSource=linkedSource();renderDetail();return refresh();});
let preview = null;
let renderedSession;
let renderedJobs = '';
let renderedWorkers = '';
let logsOpen = true;
const icons = {
  agent:'<rect x="4" y="7" width="16" height="13" rx="4"/><path d="M12 3v4M8 12h.01M16 12h.01M9 16h6M1 11v5M23 11v5"/>',
  requester:'<circle cx="12" cy="8" r="4"/><path d="M4 21v-2a8 8 0 0 1 16 0v2"/>',
  worker:'<rect x="3" y="3" width="18" height="13" rx="2"/><path d="M8 21h8M12 16v5"/>',
  sessions:'<path d="M21 11a7 7 0 0 1-7 7H7l-5 4V9a7 7 0 0 1 7-7h5a7 7 0 0 1 7 7z"/>',
  linear:'<circle cx="12" cy="12" r="9"/><path d="m6 6 12 12M4 10l10 10M10 4l10 10"/>',
  slack:'<path d="M9 3 7 21M17 3l-2 18M3 9h18M3 15h18"/>',
  source:'<path d="M14 3h7v7M21 3 10 14M11 3H5a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2v-6"/>',
  preview:'<rect x="6" y="2" width="12" height="20" rx="3"/><path d="M11 18h2"/>',
  activity:'<path d="m4 6 6 6-6 6M13 18h7"/>',
  pr:'<circle cx="6" cy="5" r="3"/><circle cx="6" cy="19" r="3"/><circle cx="18" cy="19" r="3"/><path d="M6 8v8M18 16V8a3 3 0 0 0-3-3h-1m2-2-2 2 2 2"/>',
  back:'<path d="m12 5-7 7 7 7M5 12h15"/>',
  fullscreen:'<path d="M8 3H3v5M16 3h5v5M3 16v5h5M21 16v5h-5"/>',
  restart:'<path d="M3 11a9 9 0 1 1 2 7M3 4v7h7"/>',
  recording:'<rect x="2" y="5" width="14" height="14" rx="2"/><path d="m16 10 6-4v12l-6-4"/>',
};
const icon = name => `<span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24">${icons[name] || ''}</svg></span>`;
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[ch]));
function renderResponse(text) {
  // Model output is untrusted. Only Markdown presentation elements may reach the DOM.
  return DOMPurify.sanitize(marked.parse(text, {async:false}), {
    ALLOWED_TAGS:['p','br','h1','h2','h3','h4','h5','h6','blockquote','hr','ul','ol','li','pre','code','em','strong','del','table','thead','tbody','tr','th','td','a'],
    ALLOWED_ATTR:['href','title','start','align'],
    ALLOW_DATA_ATTR:false,
    ALLOW_ARIA_ATTR:false,
  });
}
const localDateTime = new Intl.DateTimeFormat(undefined, {year:'numeric',month:'short',day:'numeric',hour:'numeric',minute:'2-digit',second:'2-digit',timeZoneName:'short'});
const formatTime = at => Number.isFinite(at) ? localDateTime.format(new Date(at*1000)) : '';
function timeTag(at, label) {
  const text=formatTime(at);
  return text ? `<time datetime="${new Date(at*1000).toISOString()}">${esc(label+text)}</time>` : '';
}
function sessionMeta(session) {
  const created=formatTime(session.created);
  return `${session.worker || 'Awaiting worker'}${created ? ` · Created ${created}` : ''}`;
}
function requestPreview(job, session) {
  const prompt=job.prompt || 'No prompt', marker='\n\nUser follow-up:\n';
  const start=sourceName(session)==='Linear' ? prompt.lastIndexOf(marker) : -1;
  return (start<0?prompt:prompt.slice(start+marker.length)).replace(/\s+/g,' ').slice(0,180);
}
function sourceName(session) {
  const provider=session?.provider || session?.source?.split(':')[0];
  return provider==='linear' ? 'Linear' : provider==='slack' ? 'Slack' : '';
}
function sessionTitle(session) {
  const title=String(session.title ?? '');
  return sourceName(session)==='Slack' ? title.replace(/<https?:\/\/[^<>\s|]+\|([^<>]+)(?:>|$)/g,'$1') : title;
}
function sourceLink(session) {
  const name=sourceName(session);
  return name ? `<a class="source-link" href="/api/sessions/${encodeURIComponent(session.id)}/source" target="_blank" rel="noopener">${icon('source')}View ${name==='Linear'?'Linear issue':'Slack thread'}</a>` : '';
}
function sessionLinks(session) {
  const links=[];
  if (/^https:\/\/github\.com\/[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+\/pull\/[0-9]+$/.test(session?.pr_url || ''))
    links.push(`<a class="button secondary" href="${esc(session.pr_url)}" target="_blank" rel="noopener">${icon('pr')}View PR</a>`);
  if (/^\/recordings\/(?:session\/)?[a-f0-9]+$/.test(session?.recording_url || ''))
    links.push(`<a class="button secondary" href="${esc(session.recording_url)}" target="_blank" rel="noopener">${icon('recording')}Latest recording</a>`);
  return links.join('')+sourceLink(session);
}
function updateLogsPanel() {
  if (!$('session-logs')) return;
  $('session-logs').hidden=!logsOpen;
  $('session-layout').classList.toggle('logs-open',logsOpen);
  $('toggle-logs').setAttribute('aria-expanded',String(logsOpen));
}
function taskStatus(job) {
  const labels={queued:'Queued',running:'Working',cancelling:'Stopping',cancelled:'Stopped',interrupted:'Interrupted',failed:'Failed'};
  if (job?.state==='succeeded') return {completed:'Completed',needs_input:'Needs your input',incomplete:'Work incomplete'}[job.summary_outcome] || 'Status unavailable';
  return labels[job?.state] || 'No tasks yet';
}
function statusClass(job) {
  return job?.state==='succeeded' && job.summary_outcome==='completed' ? 'success' :
    job?.state==='succeeded' ? 'attention' :
    ['needs_input','incomplete'].includes(job?.summary_outcome) || job?.state==='interrupted' ? 'attention' :
    job?.state==='failed' ? 'failure' : ['running','queued','cancelling'].includes(job?.state) ? 'working' : 'neutral';
}
function statusBadge(job) { return `<span class="pill ${statusClass(job)}">${esc(taskStatus(job))}</span>`; }
function error(e) { $('error').textContent = e.message; $('error').style.display = 'block'; }
async function api(path, body) {
  const response = await fetch(path, body === undefined ? {signal:AbortSignal.timeout(10000)} : {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)}).catch(() => {
    throw Object.assign(new Error('Connection unavailable. Please try again.'), {transient:true});
  });
  if (!response.ok) {
    if (response.status === 401) {
      preview?.stop(); preview=null;
      $('login').hidden = authMode !== 'token'; document.querySelector('main').hidden = true;
      if (authMode === 'google') location.replace('/login?next='+encodeURIComponent(location.pathname+location.hash));
      if (authMode === 'google') throw Object.assign(new Error('Sign in with your work Google account.'), {status:401});
    }
    let detail; try { detail = (await response.json()).detail; } catch { detail = response.statusText; }
    throw Object.assign(new Error(typeof detail === 'string' ? detail : JSON.stringify(detail)), {status:response.status});
  }
  try { return await response.json(); }
  catch { throw Object.assign(new Error('Status response unavailable. Please try again.'), {transient:true}); }
}
$('logout').onclick = async () => { try { await api('/logout',{}); preview?.stop(); location.reload(); } catch(e) { error(e); } };
$('login-form').onsubmit = async event => {
  event.preventDefault();
  try { await api('/login', {token:$('token').value}); $('token').value=''; await refresh(); } catch(e) { error(e); }
};
function renderDetail() {
  renderedSession = selected;
  preview?.stop(); preview=null;
  document.body.classList.toggle('simulator-view', false);
  const session = state.sessions.find(s => s.id === selected);
  if (!session) {
    $('detail').innerHTML='<p class="muted">Session unavailable.</p>'; return;
  }
  if (location.hash.endsWith('&view=simulator')) { renderSimulator(session); return; }
  const admin = adminPage;
  const writable = session.writable !== false;
  if (session.state === 'expired') { $('detail').textContent='This session has expired.'; return; }
  const jobs = state.jobs.filter(j => j.session === selected);
  renderedJobs='';
  $('detail').innerHTML = `<div class="detail-heading"><div class="section-title"><span id="task-status"></span>${admin ? `<button id="toggle" class="quiet">${session.state === 'closed' ? 'Reopen session' : 'Close session'}</button>` : ''}</div><h2>${esc(sessionTitle(session))}</h2><div class="session-actions"><button id="connect-preview">${icon('preview')}Open simulator</button><span id="session-links" class="toolbar"></span><button id="toggle-logs" class="secondary" aria-expanded="true" aria-controls="session-logs">${icon('activity')}Session logs</button></div><div class="detail-meta"><span id="session-meta" class="muted">${esc(sessionMeta(session))}</span></div><p id="preview-note" class="muted preview-note"></p></div>
  <div id="session-layout" class="session-layout"><section class="session-conversation" aria-label="Task conversation"><div class="conversation-heading"><h3>Conversation</h3><span id="request-count" class="muted"></span></div><div id="jobs"></div></section><aside id="session-logs" class="session-logs" aria-label="Session logs"><div class="section-title"><h3>${icon('activity')}Session logs</h3><button id="close-logs" class="quiet" aria-label="Close session logs">Close</button></div><p id="activity-status" class="muted"></p><pre id="activity-log" role="log" aria-live="polite">Waiting for worker activity…</pre></aside></div>`;
  $('toggle-logs').onclick=()=>{logsOpen=!logsOpen;updateLogsPanel();};
  $('close-logs').onclick=()=>{logsOpen=false;updateLogsPanel();$('toggle-logs').focus();};
  updateLogsPanel();
  if (admin) {
  $('toggle').onclick = async () => { try { await api(`/api/sessions/${selected}`, {state:session.state==='closed'?'open':'closed'}); await refresh(true); } catch(e) { error(e); } };
  $('toggle').disabled=!writable;
  }
  $('connect-preview').onclick = () => {
    if (previewAvailable(state.sessions.find(s=>s.id===selected)))
      location.hash=`session=${selected}&view=simulator`;
  };
  updateDetail(jobs);
}
function previewAvailable(session) {
  return session?.state==='open' && session.preview_available === true &&
    !session.preview_busy;
}
function renderSimulator(session) {
  document.body.classList.toggle('simulator-view', true);
  $('detail').innerHTML=`<section id="simulator-viewer" aria-label="Live simulator">
    <h2 class="sr-only">${esc(sessionTitle(session))} — simulator</h2>
    <div class="simulator-stage"><canvas id="frame" aria-label="Live simulator preview" tabindex="0" hidden></canvas><span class="preview-touch-dot" aria-hidden="true"></span><div class="preview-status" role="status" aria-live="polite" aria-atomic="true" hidden><span class="preview-spinner" aria-hidden="true"></span><strong></strong><p></p></div></div>
    <div class="simulator-toolbar"><p id="preview-note" class="preview-note" role="status">Connecting…</p>
    <div class="toolbar"><button id="reconnect-preview" class="secondary" hidden>Reconnect</button><button id="audio" class="secondary" title="Enable audio" aria-pressed="false"><span aria-hidden="true">🔇</span><span id="audio-note">Audio off</span></button>
    <button id="restart-app" class="secondary" title="Restart the installed app without rebuilding">${icon('restart')}<span>Restart<span class="wide-label"> app</span></span></button>
    <button id="fullscreen" class="secondary" title="Toggle full screen" aria-pressed="false" hidden>${icon('fullscreen')}<span>Full screen</span></button>
    <a id="back-session" class="button secondary" href="#session=${session.id}">${icon('back')}<span><span class="wide-label">Back to </span>Session</span></a></div></div></section>`;
  $('reconnect-preview').onclick=()=>{
    if (previewAvailable(state.sessions.find(s=>s.id===selected))) renderDetail();
  };
  $('restart-app').onclick=()=>{
    if (preview?.send({kind:'restart'})) $('preview-note').textContent='App restart requested…';
  };
  const viewer=$('simulator-viewer');
  $('fullscreen').hidden=!document.fullscreenEnabled;
  $('fullscreen').onclick=async()=>{
    try {
      if (document.fullscreenElement) await document.exitFullscreen();
      else await viewer.requestFullscreen();
    } catch { $('preview-note').textContent='Full screen unavailable. You can still use the simulator here.'; }
  };
  updatePreviewControls();
  if (previewAvailable(session)) {
    preview=new SimulatorPreview(selected, $('frame'), $('preview-note'), $('audio'), $('audio-note'), updatePreviewControls);
    updatePreviewControls();
  }
}
document.addEventListener('fullscreenchange',()=>{
  const button=$('fullscreen');
  if (!button) return;
  button.setAttribute('aria-pressed',String(Boolean(document.fullscreenElement)));
  button.lastElementChild.textContent=document.fullscreenElement?'Exit full screen':'Full screen';
});
function updatePreviewControls() {
  const session=state.sessions.find(s=>s.id===selected);
  const available=previewAvailable(session);
  if (!available && preview) { const previous=preview; preview=null; previous.stop(); }
  const open=$('connect-preview');
  if (open) {
    const label=session?.preview_busy ? 'Available after testing' : 'Open simulator';
    const content=icon('preview')+label;
    if (open.innerHTML!==content) open.innerHTML=content;
    open.disabled=!available;
  }
  if ($('reconnect-preview')) $('reconnect-preview').hidden=Boolean(preview && !preview.stopped) || !available;
  if ($('restart-app')) $('restart-app').disabled=!preview?.connected || !preview?.controller;
  if ($('audio')) $('audio').disabled=!preview || !(window.AudioContext || window.webkitAudioContext);
  if (!preview && $('preview-note')) {
    $('preview-note').textContent=session?.state!=='open' ? 'Session closed · preview stopped' :
      session?.preview_busy ? 'Available after testing.' : available ? 'Open the simulator to try the installed changes.' : 'No saved simulator preview is available.';
    if ($('frame')) $('frame').hidden=true;
    if ($('audio')) {
      $('audio').setAttribute('aria-pressed','false');
      $('audio').firstElementChild.textContent='🔇';
      $('audio-note').textContent='Audio off';
    }
  }
}
function updateDetail(jobs) {
  updatePreviewControls();
  if (!$('jobs')) return;
  const session = state.sessions.find(s=>s.id===selected);
  const headerLinks=sessionLinks(session);
  if ($('session-links') && $('session-links').innerHTML!==headerLinks) $('session-links').innerHTML=headerLinks;
  if (session && $('session-meta')) $('session-meta').textContent=sessionMeta(session);
  $('request-count').textContent=`${jobs.length} ${jobs.length===1?'request':'requests'}`;
  const latest=jobs.toSorted((a,b)=>b.created-a.created)[0];
  if ($('task-status')) $('task-status').innerHTML=statusBadge(latest);
  const ordered=jobs.toSorted((a,b)=>a.created-b.created);
  const renderJob = j => {
    const requested=timeTag(j.created,'Requested ');
    const resultEvent=state.events.find(e=>e.job===j.id && (e.message.startsWith(`Job ${j.state}: `) || (j.state==='cancelled' && e.message==='Worker recovered; worktree preserved')));
    const resultTime=timeTag(resultEvent?.at,'Result ');
    const provider=({slack:'Slack',linear:'Linear',github:'GitHub'})[(j.requester || '').split(':')[0]] || sourceName(session);
    const collapsed=provider==='Linear' || (j.prompt || '').length>600;
    const request=collapsed ? `<p class="request-title">${esc(provider==='Linear' ? session.title : 'Task request')}</p><details id="request-${j.id}"><summary>View full request${provider==='Linear'?' &amp; issue context':''}</summary><pre>${esc(j.prompt)}</pre></details>` : `<div class="message-text">${esc(j.prompt)}</div>`;
    const recording=(j.links || []).find(link=>link.label==='View recording' && /^\/recordings\/[a-f0-9]+$/.test(link.url || ''));
    const response=j.result ? `<div class="response-content">${renderResponse(j.result)}</div>` : `<p class="muted">${esc(taskStatus(j))}</p>`;
    return `<div class="job"><article class="message requester"><div class="avatar">${icon('requester')}</div><div class="message-main"><div class="message-heading">${esc(requesterNames.get(j.id) || 'Requester')}${provider?`<span class="muted">via ${provider}</span>`:''}${requested?`<span class="muted">${requested}</span>`:''}</div><div class="message-body">${request}</div></div></article><article class="message agent"><div class="avatar">${icon('agent')}</div><div class="message-main"><div class="message-heading">Agent ${statusBadge(j)}${resultTime?`<span class="muted">${resultTime}</span>`:''}</div><div class="message-body">${response}${recording?`<div class="toolbar result-links"><a class="button secondary" href="${esc(recording.url)}" target="_blank" rel="noopener">${icon('recording')}View recording</a><span class="muted">From this request</span></div>`:''}${adminPage && session?.writable!==false && ['queued','running','cancelling','interrupted'].includes(j.state)?`<button class="secondary cancel" data-id="${j.id}">Cancel</button>`:''}</div></div></article></div>`;
  };
  const earlier=ordered.slice(0,-2);
  const history=earlier.length?`<details id="earlier-requests" class="earlier-requests"><summary>${earlier.length} earlier ${earlier.length===1?'request':'requests'}</summary>${earlier.map(j=>`<details id="history-${j.id}" class="history-request"><summary><span class="history-row"><span>${esc(requestPreview(j,session))}</span>${timeTag(j.created,'')}</span></summary>${renderJob(j)}</details>`).join('')}</details>`:'';
  const contentHtml=history+ordered.slice(-2).map(renderJob).join('');
  if (contentHtml!==renderedJobs) {
    const expanded=[...document.querySelectorAll('#jobs details[open]')].map(node=>node.id);
    $('jobs').innerHTML=contentHtml;
    renderedJobs=contentHtml;
    expanded.forEach(id=>{if ($(id)) $(id).open=true;});
  }
  const events=state.events.filter(e=>e.session===selected && !e.message.startsWith('Job ')).toSorted((a,b)=>a.id-b.id);
  const log=$('activity-log');
  const content=events.map(e=>`${formatTime(e.at)}  ${e.message.replace(/^\[activity\] /,'')}`).join('\n') || 'Waiting for worker activity…';
  if (log && log.textContent!==content) {
    const follow=log.scrollHeight-log.scrollTop-log.clientHeight<40;
    log.textContent=content;
    if (follow) log.scrollTop=log.scrollHeight;
  }
  const assigned=jobs.find(j=>j.worker)?.worker;
  const worker=state.workers.find(w=>w.id===assigned);
  if ($('activity-status')) $('activity-status').textContent=[latest?.state, assigned,
    worker ? (Date.now()/1000-worker.seen<20 ? 'Worker online' : 'Worker heartbeat delayed') : null].filter(Boolean).join(' · ');
  document.querySelectorAll('.cancel').forEach(b => b.onclick=async()=>{try{await api(`/api/jobs/${b.dataset.id}/cancel`,{});await refresh();}catch(e){error(e);}});
}
function buildLabel(info) {
  if (!info?.version || info.version==='unknown') return 'version unknown';
  return String(info.version)+(info.commit?' · '+String(info.commit).slice(0,8):'');
}
function renderWorkers() {
  if (!adminPage) { $('workers').innerHTML=''; return; }
  // Polling must not remove focus or discard a name while an administrator types.
  if (document.activeElement?.closest?.('.pairing-form') && !pairingApprovals.size) return;
  const pending=(state.pairings || []).map(pair=>`<form class="worker pairing-form" data-code="${esc(pair.code)}"><strong>Approve new Mac: ${esc(pair.hostname)}</strong>${pair.platform?`<span class="muted">${esc(pair.platform)}</span>`:''}<p>Confirm this code matches the installer: <code>${esc(pair.code)}</code></p><label>Worker name <input name="worker" value="${esc(pairingNames.get(pair.code) || '')}" required pattern="[A-Za-z0-9_-]{1,64}" maxlength="64" placeholder="mac-1" ${pairingApprovals.has(pair.code)?'disabled':''}></label><button type="submit" ${pairingApprovals.has(pair.code)?'disabled':''}>${pairingApprovals.has(pair.code)?'Approving…':'Approve'}</button><span class="muted">Approval expires ${esc(new Date(pair.expires*1000).toLocaleTimeString())}</span></form>`).join('');
  const workerHtml=pending+(state.workers.length?state.workers.map(w=>{
    const online=Date.now()/1000-w.seen<15;
    const jobs=state.jobs.filter(job=>job.worker===w.id);
    const active=jobs.filter(job=>['running','cancelling'].includes(job.state)).length;
    const unavailable=w.revoked || !w.registered || (w.setup && w.setup.status!=='ready');
    const admission=unavailable ? 'Unavailable' : w.draining ? 'Paused' : online ? 'Accepting new tasks' : 'Waiting for heartbeat';
    const setup=w.setup?`<details id="setup-${esc(w.id)}" class="worker-setup"><summary class="${w.setup.status==='ready'?'setup-ready':''}">${w.setup.status==='ready'?'Setup verified':w.setup.status==='failed'?'Setup failed':'Setting up'}</summary><p class="muted">${esc(w.setup.stage)}${w.setup.detail?`<br>${esc(w.setup.detail)}`:''}</p></details>`:'<p class="muted worker-setup">Setup not reported</p>';
    return `<div class="worker"><strong>${esc(w.id)}</strong><span class="muted worker-build">Worker ${esc(buildLabel(w))}</span><span class="worker-status-row"><span class="muted"><span class="worker-status-dot ${online?'online':'offline'}" aria-hidden="true"></span>${online?'Online':'Offline'}</span><button class="secondary worker-toggle" data-worker="${esc(w.id)}" ${unavailable || workerUpdates.has(w.id)?'disabled':''}>${workerUpdates.has(w.id)?'Updating…':w.draining?'Enable worker':'Pause worker'}</button></span><span class="muted">${w.revoked?'Credential revoked':!w.registered?'Not registered':admission}${w.draining && active?' · current tasks continue':''}</span>${setup}<span class="muted worker-jobs">Jobs: ${jobs.length} total · ${active} active</span></div>`;
  }).join(''):pending?'':'<p class="muted">No worker registered yet</p>');
  if (workerHtml===renderedWorkers) return;
  const expanded=[...document.querySelectorAll('#workers details[open]')].map(node=>node.id);
  $('workers').innerHTML=workerHtml;
  renderedWorkers=workerHtml;
  expanded.forEach(id=>{if ($(id)) $(id).open=true;});
  document.querySelectorAll('.worker-toggle').forEach(button=>{
    button.onclick=()=>toggleWorker(button.dataset.worker);
  });
  document.querySelectorAll('.pairing-form').forEach(form=>{
    form.elements.worker.oninput=()=>pairingNames.set(form.dataset.code,form.elements.worker.value);
    form.onsubmit=async event=>{
      event.preventDefault();
      await approvePairing(form.dataset.code,form.elements.worker.value.trim());
    };
  });
}
async function approvePairing(code,worker) {
  if (!adminPage || pairingApprovals.has(code)) return;
  pairingApprovals.add(code);
  renderWorkers();
  try {
    await api('/api/workers/pair',{code,worker});
    pairingNames.delete(code);
    $('error').style.display='none';
    await refresh();
  } catch(e) { error(e); }
  finally { pairingApprovals.delete(code); renderWorkers(); }
}
async function toggleWorker(id) {
  const worker=state.workers.find(w=>w.id===id);
  if (!adminPage || !worker?.registered || worker.revoked || (worker.setup && worker.setup.status!=='ready') || workerUpdates.has(id)) return;
  workerUpdates.add(id);
  renderWorkers();
  try {
    await api(`/api/workers/${encodeURIComponent(id)}/drain`, {draining:!worker.draining});
    $('error').style.display='none';
    await refresh();
  } catch(e) { error(e); }
  finally { workerUpdates.delete(id); renderWorkers(); }
}
let refreshTask = null, refreshSelection = null;
let statusUnavailable = false;
let sessionLimit = 20, historyLimit = 20;
function refresh(force=false) {
  const selection=JSON.stringify([selected,pendingSource,sessionLimit,historyLimit]);
  if (refreshTask) return force || selection!==refreshSelection ? refreshTask.then(()=>refresh(force)) : refreshTask;
  refreshSelection=selection;
  refreshTask = refreshState(force).finally(() => { refreshTask=null; });
  return refreshTask;
}
async function refreshState(force=false) {
  try {
    const previous = state.sessions.find(s=>s.id===selected)?.state;
    const previousWrite = state.sessions.find(s=>s.id===selected)?.writable;
    const requestedSession=selected, requestedSource=pendingSource;
    const params = new URLSearchParams({session_limit:String(sessionLimit),history_limit:String(historyLimit)});
    if(pendingSource) params.set('source',pendingSource); else if(selected) params.set('session',selected);
    const selector='?'+params;
    const nextState = await api(adminPage ? '/api/state'+selector : '/api/preview-state'+selector);
    if (requestedSession!==selected || requestedSource!==pendingSource) return;
    statusUnavailable=false;
    state=nextState; $('login').hidden=true; if ($('google-login')) $('google-login').hidden=true; $('logout').hidden=authMode!=='google'; document.querySelector('main').hidden=false; $('connection').textContent=state.viewer?.mode==='google'?`Connected as ${state.viewer.email}`:'Local service connected';
    if (pendingSource) {
      const match=!adminPage ? state.sessions[0] : state.sessions.find(s=>s.source===pendingSource);
      if (match) {selected=match.id;pendingSource=null;force=true;}
    }
    const admin = adminPage;
    document.querySelector('main').classList.toggle('preview-only', !admin);
    document.querySelector('aside').hidden = !admin;
    document.querySelector('.sessions').hidden = !admin;
    document.querySelector('h1').textContent = admin ? 'Sessions and simulator previews' : 'Task session';
    $('intro').textContent = admin ? 'Follow task status, read results, and interact with your app.' : 'Follow task progress and interact with your app.';
    $('coordinator-version').hidden=!admin;
    $('coordinator-version').textContent='Coordinator '+buildLabel(state.coordinator);
    if (!admin && !selected && !pendingSource) {
      preview?.stop(); preview=null;
      $('detail').textContent='Open the session link from your task conversation to follow its progress.';
      return;
    }
    if ($('older-sessions')) $('older-sessions').hidden=state.sessions.length<sessionLimit || sessionLimit>=10000;
    $('queue-count').textContent=`${state.queued_count ?? state.jobs.filter(j=>j.state==='queued').length} queued`;
    renderWorkers();
    const latestBySession = new Map();
    for(const job of state.jobs) { const previous=latestBySession.get(job.session); if(!previous || job.created>=previous.created) latestBySession.set(job.session,job); }
    $('sessions').innerHTML=state.sessions.toSorted((a,b)=>b.created-a.created).map(s=>{const latest=latestBySession.get(s.id);return `<button class="session ${selected===s.id?'active':''}" data-id="${s.id}" aria-pressed="${selected===s.id}"><strong>${esc(sessionTitle(s))}</strong><span class="session-status"><span class="provider-label">${icon(sourceName(s)==='Linear'?'linear':sourceName(s)==='Slack'?'slack':'sessions')}${esc(sourceName(s) || 'Task')}</span>${statusBadge(latest)}</span><span>${esc(s.state==='open'?'Open for follow-ups':s.state)}</span>${timeTag(s.created,'Created ')?`<span>${timeTag(s.created,'Created ')}</span>`:''}</button>`;}).join('')||'<p class="muted">No sessions yet.</p>';
    document.querySelectorAll('.session').forEach(b=>b.onclick=async()=>{
      const session=b.dataset.id;pendingSource=null;selected=session;historyLimit=20;renderDetail();
      if(refreshTask) await refreshTask;
      if(selected===session) await refresh(true);
    });
    if((selected || pendingSource) && (force || previous!==state.sessions.find(s=>s.id===selected)?.state || previousWrite!==state.sessions.find(s=>s.id===selected)?.writable || renderedSession!==selected)) renderDetail();
    else updateDetail(state.jobs.filter(j=>j.session===selected));
    void refreshRequesterNames(selected,state.jobs.filter(job=>job.session===selected));
    if(selected && historyLimit<10000 && state.jobs.filter(j=>j.session===selected).length>=historyLimit && !$('older-requests')) {
      const button=document.createElement('button');button.id='older-requests';button.textContent='Load older requests';
      button.onclick=()=>{historyLimit=Math.min(10000,historyLimit+20);button.remove();refresh(true);};
      $('detail').appendChild(button);
    }
  } catch(e) {
    statusUnavailable=Boolean(e.transient || e.status>=500 || e.status===408 || e.status===429);
    if (preview && (e.transient || e.status >= 500 || e.status === 408 || e.status === 429)) {
      $('connection').textContent='Status updates unavailable · retrying…';
      return;
    }
    preview?.stop(); preview=null; renderedSession=undefined;
    document.body.classList.toggle('simulator-view',false);
    document.querySelector('main').hidden=true;
    $('connection').textContent=e.message;
  }
}
document.addEventListener('visibilitychange',()=>{if(!document.hidden)refresh();});
if($('refresh-state')) $('refresh-state').onclick=()=>refresh(true);
if($('older-sessions')) $('older-sessions').onclick=()=>{sessionLimit=Math.min(10000,sessionLimit+20);refresh(true);};
function needsRefresh() {
  return statusUnavailable || state.active_work || state.pairings?.length;
}
setInterval(()=>{if(!document.hidden && needsRefresh())refresh();},2000);refresh();
