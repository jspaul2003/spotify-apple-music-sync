'use strict';
const $ = id => document.getElementById(id);
const names = {apple: 'Apple Music', spotify: 'Spotify'};
const token = new URLSearchParams(location.hash.slice(1)).get('session');
history.replaceState(null, '', '/sync');
if (token) sessionStorage.setItem('ma', token);
let session = sessionStorage.getItem('ma');
let state = null, report = null, flow = null, refreshing = false, accountError = '';
const date = at => new Date(at * 1000).toLocaleString(undefined, {dateStyle:'medium',timeStyle:'short'});
const number = n => n.toLocaleString();
const notice = (id, message) => { $(id).textContent = message || ''; $(id).hidden = !message; };
const show = id => { for (const x of ['gate','app','waiting']) $(x).hidden = x !== id; };
function lock() {
  sessionStorage.removeItem('ma');
  session = null;
  $('logout').hidden = true;
  $('flow').close();
  show('gate');
}
async function api(command, args={}) {
  const response = await fetch('/api', {method:'POST',redirect:'error',cache:'no-store',
    headers:{'Content-Type':'application/json',Authorization:'Bearer '+session},
    body: JSON.stringify({command,args})});
  if (response.status === 401 || response.status === 403) {
    lock(); throw Error('Reopen the private Music Sync shortcut.');
  }
  if (!response.ok) throw Error('Music Assistant could not finish this request. Try again.');
  const data = await response.json();
  if (data?.message && command === 'music_sync/control') throw Error(data.message);
  return data;
}
const sync = args => api('music_sync/control', args);
$('logout').onclick = async () => {
  try { await fetch('/auth/logout', {method:'POST',headers:{Authorization:'Bearer '+session}}); }
  finally { lock(); location.reload(); }
};
function row(title, detail) {
  const r = document.createElement('div'), content = document.createElement('div');
  r.className='item';
  const head = document.createElement('strong'), text = document.createElement('span');
  head.textContent = title; text.textContent=detail;
  content.append(head,text); r.append(content); return r;
}
function renderDetails(key, title, entries) {
  const el = $(key), body = el.querySelector('div');
  el.hidden = !entries.length; el.open = false; body.replaceChildren();
  el.querySelector('summary').textContent = title + ' (' + number(entries.length) + ')';
  let offset=0;
  const page = () => {
    for (const e of entries.slice(offset,offset + 100)) {
      body.append(row([e.title,e.artist].filter(Boolean).join(' — ') || 'Unavailable item',
        e.playlist + ' · ' + (e.reason ? e.source + ' · ' + e.reason : 'To ' + e.destination + ' · From ' + e.original)));
    }
    offset += 100;
    if (offset < entries.length) {
      const more = document.createElement('button'); more.textContent = 'Show more';
      more.onclick = () => { more.remove(); page(); }; body.append(more);
    }
  };
  el.ontoggle = () => { if (el.open && !offset) page(); };
}
function renderTracks(keys) {
  renderDetails('proposed','Recording matches',report.proposed.filter(item=>keys.has(item.key)));
  renderDetails('skipped','Skipped or awaiting confirmation',report.skipped.filter(item=>keys.has(item.key)));
}
function renderReport() {
  $('summary').hidden = !report?.lists;
  if (!report?.lists) return;
  const editable = !!state.preview && !state.enabled && !state.busy;
  $('activate').hidden = !editable;
  $('recheck').hidden = !editable || !report.lists.some(group=>group.held);
  $('listTitle').textContent = editable ? 'Review changes' : 'Last scan';
  const lists = $('lists'), included = new Set(), excluded = new Set(state.excluded_ids || []);
  lists.replaceChildren();
  for (const group of report.lists) {
    const active = !state.excluded.includes(group.key) && !group.ids?.some(id=>excluded.has(id)) &&
      (!group.public.length || JSON.stringify(group.public)===JSON.stringify(state.public_ok[group.key]));
    if (active) included.add(group.key);
    const flags = [];
    if (group.create && (editable || active)) flags.push('Create privately on '+names[group.create]);
    if (group.public.length) flags.push('Public or unknown visibility on '+group.public.map(x=>names[x]).join(' and '));
    if (group.held) flags.push('Awaiting confirmation');
    const description = !active && !editable ? ['Excluded', ...flags] :
      ['+'+number(group.add.spotify)+' to Spotify', '+'+number(group.add.apple)+' to Apple Music', ...flags];
    const item = row(group.name,description.join(' · '));
    if (editable) {
      const check = document.createElement('input');
      check.type='checkbox'; check.checked=active; check.value=group.key;
      check.setAttribute('aria-label','Include '+group.name);
      check.onchange = countSelected; item.prepend(check);
    }
    lists.append(item);
  }
  if (editable) countSelected();
  else {
    $('summaryText').textContent = 'Additions identified during the scan on '+date(report.at)+'.';
    renderTracks(included);
  }
  $('warnings').replaceChildren();
  for (const message of report.warnings) {
    const p = document.createElement('div'); p.textContent=message; $('warnings').append(p);
  }
  $('warnings').hidden = !report.warnings.length;
}
const selection = () => Array.from(document.querySelectorAll('#lists input:checked'),el=>el.value);
function countSelected() {
  const ids = new Set(selection());
  let additions=0, creations=0;
  for (const g of report.lists) if (ids.has(g.key)) {
    additions += g.add.spotify + g.add.apple;
    if (g.create) creations++;
  }
  $('summaryText').textContent = number(ids.size)+' collections selected · '+number(additions)+' song additions · '+number(creations)+' new private playlists';
  $('enable').disabled = !ids.size;
  renderTracks(ids);
}
function render(s) {
  const redraw = !state || state.preview!==s.preview || state.at!==s.at || state.busy!==s.busy || !!s.report;
  state = s;
  if (s.report) report=s.report;
  $('logout').hidden = false;
  show('app');
  const connected = Object.values(s.services).every(item=>item.state==='ready');
  const ready = connected && !s.busy;
  const interrupted = s.enabled && s.error && !s.busy && connected;
  $('state').className = 'badge'+(s.busy||interrupted?' busy':s.enabled&&connected?' live':'');
  $('state').textContent = s.busy?'Working':!connected?'Setup needed':interrupted?'Needs attention':
    s.enabled?'Sync on':s.preview?'Ready to review':'Sync off';
  for (const [side,svc] of Object.entries(s.services)) {
    const card = $(side), label = card.querySelector('.label'), button = card.querySelector('button');
    label.textContent = {new:'Not connected',ready:'Connected',offline:'Reconnect needed',multiple:'Multiple accounts'}[svc.state];
    label.classList.toggle('live',svc.state==='ready');
    button.textContent = svc.state==='new'?'Connect':'Reconnect';
    button.disabled = s.busy || s.enabled || svc.state==='multiple';
    button.onclick = () => begin(side, svc);
  }
  if (connected) accountError = '';
  notice('error',accountError || s.error);
  $('pick').hidden = !s.choices.length;
  if (s.choices.length && redraw) {
    const previous=$('favorite').value;
    $('favorite').replaceChildren(new Option('Select Favorite Songs',''), ...s.choices.map(c=>new Option(c.name,c.id)));
    $('favorite').value=previous;
  }
  $('moving').hidden = !s.busy;
  $('nextTitle').textContent = s.busy?s.progress:!connected?'Connect both accounts':
    interrupted?'The last sync stopped early':s.enabled?'Two-way sync is on':
    s.preview?'Review the additions below':'Preview your first changes';
  $('nextText').textContent = s.busy?'You can close this tab. The sync service will keep working.':
    s.enabled?(connected?'Next check '+(s.next?date(s.next):'soon')+'. Pause to change the selection.':'Pause to reconnect an account.'):
    s.preview?'Only the collections you select will be updated.':
    'Your libraries stay unchanged until you enable sync.';
  $('run').textContent = s.enabled?'Sync now':s.preview?'Refresh preview':'Preview sync';
  $('run').disabled = !ready || (s.choices.length>0 && !$('favorite').value);
  $('favorite').onchange = () => { $('run').disabled = !ready || !$('favorite').value; };
  $('pause').hidden = !(s.enabled || s.busy);
  $('pause').textContent = s.enabled?'Pause':'Stop';
  // The journal counts in-flight requests too. Only show holds once the readback finishes.
  const held = !s.busy && s.pending;
  $('last').hidden = !s.last && !held;
  $('last').textContent = (s.last?'Last completed sync '+date(s.last.at)+' · '+number(s.last.confirmed)+' additions verified · '+s.last.created+' playlists created. ':'')+
    (held?number(held)+(held===1?' request awaits':' requests await')+' confirmation. The next scan will check again.':'');
  if (redraw) renderReport();
}
async function refresh() {
  if (!session || refreshing) return;
  refreshing = true;
  try {
    let s = await sync({details:!state});
    if (!s.report && s.at && (s.at!==report?.at || (state?.busy && !s.busy))) s=await sync({details:true});
    render(s);
  } catch (e) {
    if (session) { show('app'); notice('error',e.message); }
  } finally {refreshing=false;}
}
async function action(args) {
  try {
    accountError = '';
    $('run').disabled=true; $('enable').disabled=true;
    render(await sync(args));
  } catch (e) {
    await refresh();
    if (state?.preview && !state.busy) countSelected();
    notice('error',e.message);
  }
}
$('run').onclick = () => action({action:state.enabled?'sync':'preview',favorite_id:$('pick').hidden?'':$('favorite').value});
$('pause').onclick = () => action({action:'pause'});
$('recover').onclick = () => {
  if (confirm('Have you checked both music apps for the pending updates? This clears the visible holds and builds a new preview. No songs will be added yet.')) {
    action({action:'recover',preview:state.preview});
  }
};
$('enable').onclick = () => action({action:'enable',preview:state.preview,selected:selection()});
function showStep(step) {
  const f = flow;
  if (!f || (step.flow_id && f.id && step.flow_id!==f.id)) return;
  f.id = step.flow_id || f.id;
  f.step = step;
  clearTimeout(f.timer);
  const button=$('proceed');
  button.hidden=false; button.disabled=false; button.textContent='Continue';
  $('field').hidden = true;
  $('reopen').hidden = true;
  $('reopen').onclick = null;
  $('flowTitle').textContent=step.title || 'Connecting';
  $('flowText').textContent='';
  notice('flowError',Object.keys(step.errors || {}).length?'That sign-in was unsuccessful. Check the account and try again.':'');
  const message = (title,text,label) => {
    $('flowTitle').textContent=title; $('flowText').textContent=text;
    if (label) button.textContent=label;
  };
  const submit = async values => {
    button.disabled=true;
    try {
      const next=await api('config/flows/submit',{flow_id:f.id,values});
      if (flow===f) showStep(next);
    } catch (e) { button.disabled=false; notice('flowError',e.message); }
  };
  if (step.type==='finish') {
    flow=null; $('flow').close(); refresh(); return;
  }
  if (step.type==='abort') {
    flow=null; $('flow').close();
    const reason={premium_required:'Music Assistant requires Spotify Premium.', timed_out:'Sign-in expired. Please reconnect.',auth_cancelled:'Apple Music sign-in was cancelled.'};
    accountError = reason[step.reason] || 'Sign-in stopped. Try connecting again.';
    refresh();
    return;
  }
  if (step.type==='external' || step.type==='progress') {
    if (step.type==='progress') {
      button.hidden=true;
      message('Finishing sign-in','Music Assistant is checking the connection.');
    } else {
      const url = new URL(step.url, location.origin);
      const apple = f.side==='apple' && url.origin===location.origin && url.pathname.startsWith('/apple_music_auth/');
      const spotify = f.side==='spotify' && url.origin==='https://accounts.spotify.com' && url.pathname==='/authorize';
      if (!apple && !spotify) {
        button.hidden=true;
        message('Unknown sign-in address','Cancel and try connecting again.'); return;
      }
      if (apple) message('Sign in to Apple Music','Use your Apple Account in the window that opens. Allow Music Assistant to manage your music library, then return here.', 'Open Apple Music');
      else if (step.step_id==='playback_browser_open') message('Approve Spotify playback','Music Assistant requires this separate approval. Sign in with the same account in the next window. Return here when done.','Open Spotify');
      else message('Sign in to Spotify','Use your Spotify Premium account in the window that opens. Approve Music Assistant, then return here for its playback step.','Open Spotify');
      button.onclick = () => window.open(url.href, '_blank', 'noopener,noreferrer');
    }
    const check = async () => {
      try {
        const current = await sync({action:'flow',flow_id:f.id});
        if (flow!==f) return;
        if (current.type!==step.type || current.step_id!==step.step_id) showStep(current);
        else f.timer = setTimeout(check,1400);
      } catch (e) { if (flow===f) { notice('flowError',e.message); f.timer=setTimeout(check,4000); } }
    };
    f.timer=setTimeout(check,1400);
    return;
  }
  if (f.side==='apple' && step.step_id==='user') {
    message('Connect Apple Music','Music Assistant uses MusicKit for your Apple Music library. Its playback integration is unofficial. Sync only uses your library and playlist metadata.','Continue');
    button.onclick=()=>submit({});
  } else if (step.step_id==='playback_backend') {
    message('Spotify playback setup','Music Assistant requires playback approval. For older Premium accounts you can use librespot in your browser. For newer accounts, open the Music Sync shortcut again and choose Music Assistant → Settings → Music sources to set up Spotify Soloist.','Use librespot');
    button.onclick=()=>submit({playback_backend:'librespot'});
  } else if (step.step_id==='playback_auth') {
    message('Authorize in your browser','Open the next Spotify link promptly. If authorization takes longer than 30 seconds, you can paste the local callback address here.','Continue');
    button.onclick=()=>submit({playback_auth_method:'browser'});
  } else if (step.step_id==='playback_browser') {
    message('Complete playback approval','Paste the address of the local Spotify callback page in this form. It contains a one-time code. Keep it out of chat.','Finish approval');
    $('field').hidden=false;
    $('address').oninput=()=>notice('flowError','');
    const link = step.translation_params?.[0];
    if (f.side==='spotify' && URL.canParse(link)) {
      const url = new URL(link);
      if (url.origin==='https://accounts.spotify.com' && url.pathname==='/authorize' &&
          url.searchParams.get('redirect_uri')==='http://127.0.0.1:5588/login') {
        $('reopen').hidden=false;
        $('reopen').onclick=()=>window.open(url.href, '_blank', 'noopener,noreferrer');
      }
    }
    button.onclick=()=>{
      const value=$('address').value.trim();
      try {
        const url=new URL(value);
        if (url.origin!=='http://127.0.0.1:5588' || url.pathname!=='/login' || !url.searchParams.get('code')) throw Error();
      } catch { notice('flowError','Use the full local address from the Spotify window.'); return; }
      $('address').value=''; submit({playback_callback_url:value});
    };
  } else if (step.step_id==='developer_optin') {
    message('Finish connecting Spotify','Use the Music Assistant integration. No separate Spotify developer key is needed for this step.','Finish');
    button.onclick=()=>submit({use_developer_key:false});
  } else {
    message('Music Assistant needs attention','Run ./music-sync open again. Choose Music Assistant → Settings → Music sources to finish this account setup.','Close');
    button.onclick=cancel;
  }
}
async function begin(side, svc) {
  if (flow || state.busy || state.enabled) return;
  accountError = '';
  const f=flow={side};
  $('flowService').textContent=names[side].toUpperCase();
  $('flowTitle').textContent='Starting sign-in…'; $('flowText').textContent='';
  $('proceed').hidden=true; $('field').hidden=true;
  notice('flowError',''); $('flow').showModal();
  try {
    const step=svc.id ? await api('config/providers/reconfigure',{instance_id:svc.id})
      :await api('config/providers/setup',{provider_domain:side==='apple'?'apple_music':'spotify'});
    if (flow===f) showStep(step);
    else if (step.flow_id) await api('config/flows/abort',{flow_id:step.flow_id});
  } catch (e) { notice('flowError',e.message); }
}
async function cancel() {
  const f=flow; flow=null; $('address').value='';
  clearTimeout(f?.timer);
  $('flow').close();
  if (f?.id) {
    try { await api('config/flows/abort',{flow_id:f.id}); }
    catch { /* The provider may have finished as the dialog closed. */ }
  }
  await refresh();
}
$('cancel').onclick=cancel;
$('flow').oncancel=e=>{ e.preventDefault(); cancel(); };
if (!session) lock();
else {
  refresh();
  setInterval(()=>{ if (!document.hidden && !flow) refresh(); },4000);
  document.addEventListener('visibilitychange',()=>{ if(!document.hidden && !flow) refresh(); });
}
