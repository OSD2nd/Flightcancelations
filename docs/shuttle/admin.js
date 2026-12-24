// Admin screen: edit stops and schedule times, then publish them (signed) to every phone.
(function(){
const NAMES={AM:'Morning (daily)',PM:'Afternoon (daily)',SW:'Evening Sun–Wed',TS:'Evening Thu–Sat',LATE:'Late runs (Thu–Sat from Dec 31)'};
const copy=o=>JSON.parse(JSON.stringify(o));
let draft={stops:{},times:{}},sched='AM';
for(const k in S)if(k!=='Ed')draft.stops[k]=S[k].slice(0,4);
for(const n in NAMES)draft.times[n]=copy(D[n]);
const esc=s=>String(s).replace(/[&<>"]/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c]));
const pad=t=>t.padStart(5,'0'), mm=t=>{const [h,m]=t.split(':').map(Number);return h*60+m};
const fromMin=v=>(Math.floor(v/60)%24)+':'+String(v%60).padStart(2,'0');
const box=document.createElement('div');box.id='admin';
const style=document.createElement('style');
style.textContent='#admin{position:fixed;inset:0;z-index:6000;background:#121212;overflow:auto;padding:12px 12px 90px}#admin input,#admin select{font-size:16px;padding:10px;border-radius:8px;border:1px solid #555;background:#222;color:#fff;box-sizing:border-box;width:100%}#admin button{font-size:16px;font-weight:700;padding:12px;border:0;border-radius:10px;background:#333;color:#fff}#admin .row{display:flex;gap:6px;margin-top:6px}#admin .box{background:#1d1d1d;border-radius:12px;padding:10px;margin-top:10px}#admin summary{font-size:18px;font-weight:700;padding:12px 0}#abar{position:fixed;left:0;right:0;bottom:0;background:#121212;padding:10px 12px;display:flex;gap:8px}#abar button{flex:1}#amsg{margin:8px 0;font-weight:700;color:#ffd166}';
document.head.appendChild(style);document.body.appendChild(box);
// rider and time stats recorded on this phone
const statsBtn=statsButton();$('stats').style.zIndex=7000;
const riderCsv=document.createElement('button');riderCsv.className='plain';riderCsv.style.cssText='width:100%;margin-top:8px';riderCsv.textContent='SAVE RIDER COUNTS (CSV)';
riderCsv.onclick=()=>$('csv').click();$('stats').appendChild(riderCsv);
let openStops=false,openTimes=true;
function stopOptions(sel){return Object.keys(draft.stops).map(k=>'<option value="'+k+'"'+((sel===k||(sel==='Ed'&&k==='E'))?' selected':'')+'>'+esc(draft.stops[k][0]+' · '+draft.stops[k][1])+'</option>').join('')}
function paint(){const y=box.scrollTop;
  const stopsHtml=Object.keys(draft.stops).map(k=>{const s=draft.stops[k];return '<div class="box" data-k="'+k+'"><div class="row"><input data-f="0" style="width:70px" value="'+esc(s[0])+'" aria-label="Letter"><input data-f="1" value="'+esc(s[1])+'" aria-label="Stop name"></div><div class="row"><input data-f="2" inputmode="decimal" value="'+s[2]+'" aria-label="Latitude"><input data-f="3" value="'+s[3]+'" aria-label="Longitude"></div><div class="row"><button data-a="here">&#128205; PIN WHERE I AM</button><button data-a="delstop">REMOVE</button></div></div>'}).join('');
  const runs=draft.times[sched].map((run,r)=>'<div class="box" data-r="'+r+'"><b>Run '+(r+1)+'</b>'+run.map(([k,t],i)=>'<div class="row" data-i="'+i+'"><select data-f="stop">'+stopOptions(k)+'</select><input data-f="time" type="time" style="width:150px" value="'+pad(t)+'"><button data-a="delrow" aria-label="Remove">&#10005;</button></div>').join('')+'<div class="row"><button data-a="addrow">+ STOP</button><button data-a="minus">−1 MIN ALL</button><button data-a="plus">+1 MIN ALL</button><button data-a="delrun">REMOVE RUN</button></div></div>').join('');
  box.innerHTML='<div class="row"><b style="flex:1;font-size:22px">Admin</b><button data-a="out">LOG OUT</button></div><div class="row"><button data-a="stats" style="flex:1">&#128202; RIDER AND TIME STATS</button></div><div id="amsg"></div>'
    +'<details id="dt"'+(openTimes?' open':'')+'><summary>Schedule times</summary><select id="asched">'+Object.keys(NAMES).map(n=>'<option value="'+n+'"'+(n===sched?' selected':'')+'>'+NAMES[n]+'</option>').join('')+'</select>'+runs+'<div class="row"><button data-a="addrun">+ ADD RUN</button></div></details>'
    +'<details id="ds"'+(openStops?' open':'')+'><summary>Bus stops</summary>'+stopsHtml+'<div class="row"><button data-a="addstop">+ ADD STOP</button></div></details>'
    +'<div class="row" style="margin-top:20px"><button data-a="backup">SAVE BACKUP FILE</button><button data-a="original">RESTORE ORIGINAL</button></div>'
    +'<div id="abar"><button data-a="publish" style="background:#1f7a43">SAVE &amp; PUBLISH</button></div>';
  $('dt').ontoggle=()=>openTimes=$('dt').open;$('ds').ontoggle=()=>openStops=$('ds').open;
  $('asched').onchange=e=>{sched=e.target.value;paint()};box.scrollTop=y}
const say=t=>{$('amsg').textContent=t;box.scrollTop=0};
box.addEventListener('change',e=>{const el=e.target,f=el.dataset.f;if(f===undefined)return;
  const b=el.closest('[data-k]');
  if(b){draft.stops[b.dataset.k][+f]=+f>1?parseFloat(el.value):el.value.trim();return}
  const r=el.closest('[data-r]').dataset.r,row=draft.times[sched][r][el.closest('[data-i]').dataset.i];
  if(f==='stop')row[0]=el.value;else if(el.value)row[1]=el.value.replace(/^0/,'')});
box.addEventListener('click',e=>{const el=e.target.closest('[data-a]');if(!el)return;const a=el.dataset.a;
  const k=el.closest('[data-k]')?.dataset.k, r=el.closest('[data-r]')?.dataset.r, i=el.closest('[data-i]')?.dataset.i, runs=draft.times[sched], keys=Object.keys(draft.stops);
  if(a==='out'){sessionStorage.removeItem('admin');location.reload();return}
  if(a==='publish')return publishCfg();
  if(a==='stats')return statsBtn.onclick();
  if(a==='backup')return file('shuttle-setup.json',JSON.stringify(draft,null,1));
  if(a==='original'){if(!confirm('Put back the original stops and times? Then press SAVE & PUBLISH.'))return;draft=copy(ORIGINAL)}
  if(a==='here'){say('Finding you...');navigator.geolocation.getCurrentPosition(g=>{draft.stops[k][2]=+g.coords.latitude.toFixed(5);draft.stops[k][3]=+g.coords.longitude.toFixed(5);paint();say('Pin moved (within '+Math.round(g.coords.accuracy)+' m). Publish to keep it.')},()=>say('Could not get your location. Allow it for this site.'),{enableHighAccuracy:true,timeout:15000});return}
  if(a==='delstop'){if(!confirm('Remove '+draft.stops[k][1]+' from the stops and every run?'))return;delete draft.stops[k];
    for(const n in NAMES)draft.times[n]=draft.times[n].map(run=>run.filter(x=>x[0]!==k&&!(k==='E'&&x[0]==='Ed'))).filter(run=>run.length)}
  if(a==='addstop'){let n=1;while(draft.stops['X'+n])n++;draft.stops['X'+n]=['?','New stop',49.0785,-117.802];openStops=true}
  if(a==='delrow')runs[r].splice(i,1),runs[r].length||runs.splice(r,1);
  if(a==='addrow'){const last=runs[r][runs[r].length-1];runs[r].push([keys[0],fromMin(mm(last[1])+1)])}
  if(a==='plus'||a==='minus')runs[r]=runs[r].map(([s,t])=>[s,fromMin((mm(t)+(a==='plus'?1:1439))%1440)]);
  if(a==='delrun'){if(!confirm('Remove run '+(+r+1)+'?'))return;runs.splice(r,1)}
  if(a==='addrun'){const last=runs[runs.length-1];runs.push(last?last.map(([s,t])=>[s,fromMin(mm(t)+30)]):[[keys[0],'8:00']])}
  paint()});
function problem(){
  for(const k in draft.stops){const s=draft.stops[k];if(!s[0]||!s[1])return 'Every stop needs a letter and a name.';
    if(!(s[2]>48&&s[2]<50&&s[3]>-119&&s[3]<-116))return 'The pin for '+s[1]+' is not near Rossland.'}
  for(const n in NAMES){const runs=draft.times[n];if(!runs.length&&n!=='LATE')return NAMES[n]+' has no runs.';
    let before=-1;for(let r=0;r<runs.length;r++)for(const [k,t] of runs[r]){if(!draft.stops[k==='Ed'?'E':k])return 'Missing stop in '+NAMES[n]+'.';
      if(mm(t)<before)return NAMES[n]+', run '+(r+1)+': '+t+' is earlier than the time before it.';before=mm(t)}}}
function publishCfg(){const bad=problem();if(bad)return say(bad);
  if(!linked)return say('Not connected. Check your signal and try again.');
  const d=JSON.stringify({v:Date.now(),stops:draft.stops,times:draft.times});
  const raw=JSON.stringify({d,s:b64(nacl.sign.detached(new TextEncoder().encode(d),adminKey.secretKey))});
  say('Publishing...');
  net.publish(CFG_TOPIC,raw,{retain:true,qos:1},err=>{if(err)return say('That did not send. Try again.');
    localStorage.setItem('cfg',raw);localStorage.removeItem('lag');say('Published. Phones pick it up the next time they are online.')})}
paint();
})();
