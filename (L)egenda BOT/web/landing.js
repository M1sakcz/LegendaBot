const invite='https://discord.com/oauth2/authorize?client_id=1561733669230616576&scope=bot%20applications.commands&permissions=84992&guild_id=1400887313541763243&disable_guild_select=true';
document.querySelectorAll('.invite').forEach(b=>b.onclick=()=>{
  if(b.closest('.final-cta')){alert('Smůla bot je private.');return;}
  location.assign(invite);
});
fetch('/api/me',{credentials:'same-origin'}).then(async r=>{if(!r.ok)return;await r.json();document.querySelectorAll('.auth-entry').forEach(a=>{a.href='/dashboard.html';a.innerHTML='Dashboard <span>↗</span>'})}).catch(()=>{});
