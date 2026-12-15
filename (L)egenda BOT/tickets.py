"""Private, persistent, numbered tickets for Legendy."""
import asyncio
import json
import re
import time
import discord
from discord import app_commands

DEFAULTS = dict(panel_title='nějakej problem?', panel_text='pro vytvoření, klikni na tlačítko',
 button_text='Vytvořit ticket', color='#c4f86a', panel_channel='', category='', support_roles=[], log_channel='',
 welcome='{user} Vítej!', ticket_title='Podpora', ticket_text='Podpora se ti brzy ozve.\nPro zavření ticketu klikni na tlačítko níže.', close_text='Zavřít ticket')

def validate_settings(value):
 if not isinstance(value,dict) or set(value)-set(DEFAULTS): raise ValueError('Neplatné nastavení ticketů.')
 data={**DEFAULTS,**value}
 for key,limit in [('panel_title',256),('panel_text',2000),('button_text',80),('welcome',300),('ticket_title',256),('ticket_text',2000),('close_text',80)]:
  if not isinstance(data[key],str) or not 1<=len(data[key].strip())<=limit: raise ValueError('Vyplň platný text: '+key)
  data[key]=data[key].strip()
 if not isinstance(data['color'],str) or not re.fullmatch(r'#[0-9a-fA-F]{6}',data['color']): raise ValueError('Neplatná barva.')
 for key in ['panel_channel','category','log_channel']:
  if not isinstance(data[key],str) or (data[key] and not data[key].isdigit()): raise ValueError('Neplatný kanál: '+key)
 roles=data['support_roles']
 if not isinstance(roles,list) or not 1<=len(roles)<=20 or any(not isinstance(r,str) or not r.isdigit() for r in roles): raise ValueError('Vyber 1 až 20 rolí podpory.')
 data['support_roles']=list(dict.fromkeys(roles))
 if not data['category'] or not data['panel_channel']: raise ValueError('Vyber kategorii ticketů a kanál panelu.')
 return data

async def reply_error(i,exc):
 text=str(exc) if isinstance(exc,ValueError) else 'Akci se nepodařilo dokončit. Ověř oprávnění bota nebo kontaktuj vedení.'
 if i.response.is_done(): await i.followup.send(text,ephemeral=True)
 else: await i.response.send_message(text,ephemeral=True)

class CreateView(discord.ui.View):
 def __init__(self,service,label):
  super().__init__(timeout=None)
  button=discord.ui.Button(label=label,emoji='🎫',custom_id='legenda:ticket:create')
  async def callback(i):
   await i.response.defer(ephemeral=True,thinking=True)
   try:
    channel=await service.create(i)
    await i.followup.send('Tvůj ticket: '+channel.mention,ephemeral=True)
   except (ValueError,discord.HTTPException) as exc: await reply_error(i,exc)
  button.callback=callback
  self.add_item(button)

class TicketView(discord.ui.View):
 def __init__(self,service,number,close_label='Zavřít ticket',claimed=False):
  super().__init__(timeout=None)
  close=discord.ui.Button(label=close_label,emoji='🔒',custom_id=f'legenda:ticket:close:{number}')
  async def close_callback(i):
   try:
    service.authorize(i,number)
    await i.response.send_message('Opravdu chceš zavřít ticket? Konverzace zůstane v kanálu pro čtení.',view=ConfirmClose(service,number,i.user.id),ephemeral=True)
   except ValueError as exc: await reply_error(i,exc)
  close.callback=close_callback
  self.add_item(close)

class ConfirmClose(discord.ui.View):
 def __init__(self,service,number,user_id):
  super().__init__(timeout=60)
  yes=discord.ui.Button(label='Ano, zavřít',style=discord.ButtonStyle.danger)
  no=discord.ui.Button(label='Zrušit',style=discord.ButtonStyle.secondary)
  async def owned(i):
   if i.user.id!=user_id:
    await i.response.send_message('Potvrzení patří jinému uživateli.',ephemeral=True)
    return False
   return True
  async def confirm(i):
   if not await owned(i): return
   if self.is_finished(): return await i.response.send_message('Potvrzení už není platné.',ephemeral=True)
   await i.response.defer(ephemeral=True,thinking=True)
   try:
    await service.close(i,number)
    await i.followup.send('Ticket zavřen. Konverzace zůstává pro čtení.',ephemeral=True)
    self.stop()
   except (ValueError,discord.HTTPException) as exc: await reply_error(i,exc)
  async def cancel(i):
   if await owned(i):
    self.stop()
    await i.response.edit_message(content='Zavření zrušeno.',view=None)
  yes.callback,no.callback=confirm,cancel
  self.add_item(yes)
  self.add_item(no)

class Tickets:
 def __init__(self,bot):
  self.bot,self.db=bot,bot.store.db
  self.lock=asyncio.Lock()
  self.views={}
  self.panel_view=None
  self.db.executescript('''
  CREATE TABLE IF NOT EXISTS ticket_config(id INTEGER PRIMARY KEY CHECK(id=1),settings TEXT NOT NULL,panel_channel INTEGER,panel_message INTEGER);
  CREATE TABLE IF NOT EXISTS tickets(id INTEGER PRIMARY KEY AUTOINCREMENT,owner INTEGER NOT NULL,channel INTEGER,message INTEGER,status TEXT NOT NULL,roles TEXT NOT NULL,claimed_by INTEGER,created INTEGER NOT NULL,closed INTEGER);
  CREATE UNIQUE INDEX IF NOT EXISTS tickets_one_open ON tickets(owner) WHERE status IN ('creating','open');
  ''')
  self.db.execute('INSERT OR IGNORE INTO ticket_config(id,settings) VALUES(1,?)',(json.dumps(DEFAULTS,ensure_ascii=False),))
  self.db.commit()
 def settings(self): return {**DEFAULTS,**json.loads(self.db.execute('SELECT settings FROM ticket_config WHERE id=1').fetchone()[0])}
 def row(self,number): return self.db.execute('SELECT * FROM tickets WHERE id=?',(number,)).fetchone()
 def guild(self):
  guild=self.bot.get_guild(self.bot.guild_id)
  if not self.bot.is_ready() or not guild or not guild.me: raise ValueError('Bot není připojený na Legendy.')
  return guild
 def resources(self,data):
  guild=self.guild()
  category=guild.get_channel(int(data['category']))
  target=guild.get_channel(int(data['panel_channel']))
  if not isinstance(category,discord.CategoryChannel) or not isinstance(target,discord.TextChannel): raise ValueError('Kategorie nebo kanál panelu nejsou na Legendách dostupné.')
  p=category.permissions_for(guild.me)
  if not p.manage_channels or not p.manage_roles: raise ValueError('V kategorii bot potřebuje Spravovat kanály a Spravovat oprávnění (role).')
  roles=[guild.get_role(int(r)) for r in data['support_roles']]
  if any(r is None or r.is_default() or r.managed for r in roles): raise ValueError('Vyber běžné role podpory, ne @everyone ani role integrací.')
  for key in ['panel_channel','log_channel']:
   if not data[key]: continue
   ch=guild.get_channel(int(data[key]))
   if not isinstance(ch,discord.TextChannel): raise ValueError('Textový kanál není dostupný.')
   p=ch.permissions_for(guild.me)
   if not all(getattr(p,k) for k in ['view_channel','send_messages','embed_links','read_message_history']): raise ValueError('Ve vybraném kanálu chybí zobrazování, psaní, embedy nebo čtení historie.')
  return guild,category,target,roles
 async def save_settings(self,data,actor):
  data=validate_settings(data)
  self.resources(data)
  async with self.lock:
   before=self.settings()
   self.db.execute('UPDATE ticket_config SET settings=? WHERE id=1',(json.dumps(data,ensure_ascii=False),))
   self.bot.store.audit(actor,'ticket.settings',json.dumps(dict(before=before,after=data),ensure_ascii=False))
   self.db.commit()
  return data
 async def publish(self,actor):
  async with self.lock:
   data=validate_settings(self.settings())
   guild,_,target,_=self.resources(data)
   row=self.db.execute('SELECT * FROM ticket_config WHERE id=1').fetchone()
   embed=discord.Embed(title=data['panel_title'],description=data['panel_text'],color=int(data['color'][1:],16))
   view=self.panel_view if self.panel_view and not self.panel_view.is_finished() else CreateView(self,data['button_text'])
   view.children[0].label=data['button_text']
   message=None
   if row['panel_message'] and row['panel_channel']==target.id:
    try:
     message=await target.fetch_message(row['panel_message'])
     await message.edit(embed=embed,view=view)
    except discord.NotFound: message=None
   if message is None:
    old=None
    if row['panel_message'] and row['panel_channel']!=target.id:
     old_channel=guild.get_channel(row['panel_channel']) or await self.bot.fetch_channel(row['panel_channel'])
     try: old=await old_channel.fetch_message(row['panel_message'])
     except discord.NotFound: pass
    view=CreateView(self,data['button_text'])
    message=await target.send(embed=embed,view=view,allowed_mentions=discord.AllowedMentions.none())
    if old:
     try: await old.delete()
     except discord.NotFound: pass
     except discord.HTTPException:
      view.stop()
      await message.delete()
      raise ValueError('Starý panel nelze odstranit. Původní panel byl ponechán.')
    if self.panel_view and self.panel_view is not view: self.panel_view.stop()
   self.panel_view=view
   self.db.execute('UPDATE ticket_config SET panel_channel=?,panel_message=? WHERE id=1',(target.id,message.id))
   self.bot.store.audit(actor,'ticket.panel',json.dumps(dict(channel=str(target.id),message=str(message.id))))
   self.db.commit()
   return message
 async def restore(self):
  data=self.settings()
  config=self.db.execute('SELECT * FROM ticket_config WHERE id=1').fetchone()
  if config['panel_message']:
   self.panel_view=CreateView(self,data['button_text'])
   self.bot.add_view(self.panel_view,message_id=config['panel_message'])
  for row in self.db.execute("SELECT * FROM tickets WHERE status='open'").fetchall():
   if row['message']:
    view=TicketView(self,row['id'],data['close_text'],bool(row['claimed_by']))
    self.views[row['id']]=view
    self.bot.add_view(view,message_id=row['message'])
 async def welcome(self,channel,row,member):
  data=self.settings()
  view=TicketView(self,row['id'],data['close_text'],bool(row['claimed_by']))
  content=data['welcome'].replace('{user}',member.mention)
  embed=discord.Embed(title=data['ticket_title'],description=data['ticket_text'],color=int(data['color'][1:],16))
  embed.set_footer(text=f"Ticket #{row['id']:03d}")
  message=await channel.send(content,embed=embed,view=view,allowed_mentions=discord.AllowedMentions(users=[member],roles=False,everyone=False))
  self.views[row['id']]=view
  self.db.execute('UPDATE tickets SET message=? WHERE id=?',(message.id,row['id']))
  self.db.commit()
 async def create(self,i):
  if i.guild_id!=self.bot.guild_id or i.user.bot: raise ValueError('Tickety jsou pouze pro členy Legend.')
  async with self.lock:
   existing=self.db.execute("SELECT * FROM tickets WHERE owner=? AND status IN ('creating','open')",(i.user.id,)).fetchone()
   if existing:
    if not existing['channel']: raise ValueError('Ticket se ještě vytváří. Chvilku počkej.')
    try: return await self.bot.fetch_channel(existing['channel'])
    except discord.NotFound:
     self.db.execute("UPDATE tickets SET status='missing' WHERE id=?",(existing['id'],))
     self.db.commit()
   data=validate_settings(self.settings())
   guild,category,_,roles=self.resources(data)
   member=i.user
   allow=dict(view_channel=True,send_messages=True,read_message_history=True,attach_files=True,embed_links=True,use_application_commands=True)
   overwrites={guild.default_role:discord.PermissionOverwrite(view_channel=False),member:discord.PermissionOverwrite(**allow),guild.me:discord.PermissionOverwrite(**allow,manage_channels=True,manage_roles=True)}
   for role in roles: overwrites[role]=discord.PermissionOverwrite(**allow)
   cur=self.db.execute("INSERT INTO tickets(owner,status,roles,created) VALUES(?,'creating',?,?)",(member.id,json.dumps(data['support_roles']),int(time.time())))
   number=cur.lastrowid
   self.db.commit()
   try: channel=await guild.create_text_channel(f'ticket-{number:03d}',category=category,overwrites=overwrites,topic=f'legenda-ticket:{number};owner:{member.id}',reason=f'Ticket #{number:03d} · {member.id}')
   except discord.HTTPException:
    self.db.execute("UPDATE tickets SET status='failed' WHERE id=?",(number,))
    self.db.commit()
    raise
   self.db.execute("UPDATE tickets SET channel=?,status='open' WHERE id=?",(channel.id,number))
   self.bot.store.audit(member,'ticket.create',json.dumps(dict(number=number,channel=str(channel.id))))
   self.db.commit()
   try: await self.welcome(channel,self.row(number),member)
   except discord.HTTPException:
    self.bot.store.audit(None,'ticket.welcome_failed',str(number))
    self.db.commit()
   await self.log('Vytvořen ticket',number,member)
   return channel
 def authorize(self,i,number,staff_only=False):
  row=self.row(number)
  if i.guild_id!=self.bot.guild_id or not row or i.channel_id!=row['channel'] or row['status']!='open': raise ValueError('Ticket není aktivní nebo akce není v jeho kanálu.')
  p=i.user.guild_permissions
  staff=p.administrator or p.manage_guild or any(str(r.id) in json.loads(row['roles']) for r in i.user.roles)
  if not staff and (staff_only or i.user.id!=row['owner']): raise ValueError('Akce je jen pro autora ticketu nebo tým podpory.')
  return row
 async def close(self,i,number):
  async with self.lock:
   row=self.authorize(i,number)
   guild=self.guild()
   overwrites=i.channel.overwrites
   for target,overwrite in overwrites.items():
    if target.id!=guild.me.id:
     overwrite.send_messages=False
     overwrite.send_messages_in_threads=False
     overwrite.create_public_threads=False
     overwrite.create_private_threads=False
     overwrite.add_reactions=False
   await i.channel.edit(name=f'closed-ticket-{number:03d}',overwrites=overwrites,reason=f'Ticket zavřel {i.user.id}')
   self.db.execute("UPDATE tickets SET status='closed',closed=? WHERE id=?",(int(time.time()),number))
   self.bot.store.audit(i.user,'ticket.close',json.dumps(dict(number=number,channel=str(i.channel.id))))
   self.db.commit()
   if self.views.get(number): self.views[number].stop()
   try:
    if row['message']:
     message=await i.channel.fetch_message(row['message'])
     await message.edit(view=None)
    await i.channel.send('🔒 Ticket je zavřený. Konverzace zůstává pro čtení.',allowed_mentions=discord.AllowedMentions.none())
   except discord.HTTPException: pass
   await self.log('Zavřen ticket',number,i.user)
 async def log(self,title,number,actor):
  channel_id=self.settings()['log_channel']
  if not channel_id: return
  try:
   channel=await self.bot.fetch_channel(int(channel_id))
   await channel.send(f'🎫 {title} #{number:03d} · {actor} · ID {actor.id}',allowed_mentions=discord.AllowedMentions.none())
  except discord.HTTPException: pass
 async def reconcile(self):
  async with self.lock:
   guild=self.guild()
   for row in self.db.execute("SELECT * FROM tickets WHERE status IN ('creating','open')").fetchall():
    if row['status']=='creating':
     channel=next((ch for ch in guild.text_channels if ch.topic==f"legenda-ticket:{row['id']};owner:{row['owner']}"),None)
     self.db.execute('UPDATE tickets SET status=?,channel=? WHERE id=?',('open' if channel else 'failed',channel.id if channel else None,row['id']))
     self.db.commit()
     row=self.row(row['id'])
    if row['status']=='open' and row['message']:
     try:
      channel=await self.bot.fetch_channel(row['channel'])
      message=await channel.fetch_message(row['message'])
      view=self.views.get(row['id'])
      if view is None:
       view=TicketView(self,row['id'],self.settings()['close_text'])
       self.views[row['id']]=view
      await message.edit(view=view)
     except discord.HTTPException: pass
    if row['status']=='open' and not row['message']:
     try:
      channel=await self.bot.fetch_channel(row['channel'])
      member=guild.get_member(row['owner']) or await guild.fetch_member(row['owner'])
      await self.welcome(channel,row,member)
     except discord.NotFound:
      self.db.execute("UPDATE tickets SET status='missing' WHERE id=?",(row['id'],))
      self.db.commit()
     except discord.HTTPException: pass

def configure_tickets(bot):
 service=bot.tickets=Tickets(bot)
 @bot.tree.command(name='ticket',description='Vytvoří tvůj soukromý ticket na Legendách.')
 @app_commands.guild_only()
 @app_commands.checks.cooldown(2,30,key=lambda i:i.user.id)
 async def ticket(i:discord.Interaction):
  await i.response.defer(ephemeral=True,thinking=True)
  channel=await service.create(i)
  await i.followup.send('Tvůj ticket: '+channel.mention,ephemeral=True)
