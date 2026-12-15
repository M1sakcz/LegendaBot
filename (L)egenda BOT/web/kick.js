// Kick live notification configuration.
(() => {
  let generation = 0, changed = false;
  const previousShowModule = showModule;
  const panel = () => document.querySelector('#module-panel');
  const escKick = value => String(value ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  showModule = function(next) {
    previousShowModule(next); generation++;
    if (next !== 'kick') return;
    const run = generation; panel().innerHTML = heading('Kick upozornění', 'Načítám nastavení streamových oznámení…');
    api('kick').then(data => { if (section === 'kick' && run === generation) build(data); })
      .catch(error => { if (section === 'kick' && run === generation) panel().innerHTML = heading('Kick upozornění', error.message); });
  };
  function build(data) {
    changed = false; const c = data.settings;
    const channels = data.channels.map(x => '<option value="'+escKick(x.id)+'" '+(x.id===c.channel?'selected':'')+'>'+escKick(x.name)+'</option>').join('');
    const roles = ['<option value="">Bez pingu</option>','<option value="here" '+(c.mention==='here'?'selected':'')+'>@here (online)</option>','<option value="everyone" '+(c.mention==='everyone'?'selected':'')+'>@everyone (všichni)</option>'].concat(data.roles.map(x => { const val='role:'+x.id; return '<option value="'+escKick(val)+'" '+(val===c.mention?'selected':'')+'>'+escKick(x.name)+'</option>'; })).join('');
    panel().innerHTML = heading('Kick upozornění', 'Zpráva se pošle při spuštění streamu a po jeho skončení se automaticky smaže.')+
      '<div class="message-preview kick-webhook-box"><b>Veřejná adresa pro Kick</b><p>V Kick Developer Settings zapni Webhooks a vlož tam tuto adresu:</p><div class="kick-url-row"><input id="kick-webhook-url" readonly value="'+escKick(data.webhook_url)+'"><button type="button" class="row-action" id="copy-kick-url">Kopírovat</button></div><small>Musí odpovídat právě spuštěnému Cloudflare tunelu. Když se tunnel URL změní, uprav ji v Kicku znovu.</small></div>'+
      '<form id="kick-settings" class="module-form kick-form"><label>Kick kanál<input name="slug" required maxlength="25" value="'+escKick(c.slug)+'" placeholder="natalkaqqaa"><small>Jen název za kick.com/.</small></label><label>Discord kanál<select name="channel" required>'+channels+'</select></label><label>Ping při spuštění (volitelné)<select name="mention">'+roles+'</select><small>Bot musí mít povolené pingnutí vybrané role.</small></label><label>Text oznámení<textarea name="message" rows="5" maxlength="1800" required>'+escKick(c.message)+'</textarea><small>Proměnné: {user} = jméno kanálu, {title} = název streamu, {url} = odkaz na Kick.</small></label><div class="message-preview"><b>Náhled oznámení</b><small class="kick-preview-hint">Ping je skrytý jako spoiler. Najeď na něj a zobrazí se.</small><p id="kick-message-preview"></p></div><div class="kick-actions"><button type="submit" class="primary" id="kick-save">Uložit nastavení</button><button type="button" class="row-action" id="kick-subscribe">Připojit Kick událost</button><button type="button" class="row-action" id="kick-manual">Oznámit běžící stream</button></div><p id="kick-save-state" class="muted" role="status">Nastavení je uložené v botovi.</p></form>';
    const form=document.querySelector('#kick-settings'), preview=document.querySelector('#kick-message-preview'), state=document.querySelector('#kick-save-state');
    function previewText(){
      const f=new FormData(form), mention=String(f.get('mention')||''), selected=form.elements.namedItem('mention').selectedOptions[0];
      let ping='';
      if(mention==='here')ping='@here';
      else if(mention==='everyone')ping='@everyone';
      else if(mention.startsWith('role:')&&selected)ping='@'+selected.textContent.trim();
      preview.replaceChildren();
      if(ping){
        const spoiler=document.createElement('span');
        spoiler.className='kick-preview-spoiler';spoiler.textContent=ping;spoiler.title='Ping ve spoileru — najeď myší nebo přejdi klávesou Tab pro zobrazení.';spoiler.setAttribute('aria-label','Ping '+ping+' skrytý ve spoileru');spoiler.tabIndex=0;
        preview.append(spoiler,document.createElement('br'));
      }
      const message=String(f.get('message')||'').replaceAll('{user}','natalkaqqaa').replaceAll('{title}','Ukázkový stream').replaceAll('{url}','https://kick.com/natalkaqqaa');
      preview.appendChild(document.createTextNode(message));
    }
    function payload(){const f=new FormData(form);return {slug:f.get('slug'),channel:f.get('channel'),mention:f.get('mention'),message:f.get('message')};}
    form.addEventListener('input',()=>{changed=true;state.textContent='Neuložené změny.';previewText();});form.addEventListener('change',()=>{changed=true;state.textContent='Neuložené změny.';previewText();});previewText();
    document.querySelector('#copy-kick-url').onclick=async()=>{try{await navigator.clipboard.writeText(data.webhook_url);notify('Webhook adresa zkopírována.');}catch{document.querySelector('#kick-webhook-url').select();notify('Adresa je označená — zkopíruj ji klávesami Ctrl+C.');}};
    form.onsubmit=async e=>{e.preventDefault();if(!form.reportValidity())return;const b=document.querySelector('#kick-save');b.disabled=true;try{const result=await api('kick/settings',{method:'POST',body:JSON.stringify(payload())});data.settings=result.settings;changed=false;state.textContent='Nastavení uloženo.';notify('Nastavení Kicku uloženo.');}catch(error){notify(error.message);}finally{b.disabled=false;}};
    document.querySelector('#kick-subscribe').onclick=async e=>{if(changed){notify('Nejdřív ulož nastavení Kicku.');return;}const b=e.currentTarget;b.disabled=true;try{const result=await api('kick/subscribe',{method:'POST',body:'{}'});notify(result.already_subscribed?'Kick událost už je připojená.':'Kick událost byla připojena.');}catch(error){notify(error.message);}finally{b.disabled=false;}};
    document.querySelector('#kick-manual').onclick=async e=>{if(changed){notify('Nejdřív ulož nastavení Kicku.');return;}const b=e.currentTarget;b.disabled=true;b.textContent='Kontroluji Kick…';try{const result=await api('kick/manual',{method:'POST',body:'{}'});notify(result.already_sent?'Oznámení pro tento stream už bylo odesláno.':result.live?'Oznámení o běžícím streamu bylo posláno.':'Kick kanál je offline — nic jsem neposlal.');}catch(error){notify(error.message);}finally{b.disabled=false;b.textContent='Oznámit běžící stream';}};
  }
})();
