"""(L)egenda: single-server bot. SQLite persists giveaways and audit records."""
import asyncio
import hmac
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
import time

import discord
from discord import app_commands
from discord.ext import tasks
from aiohttp import web
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent
load_dotenv(ROOT / '.env')
logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger('legenda')


class Store:
    def __init__(self, path):
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS giveaways (
            id INTEGER PRIMARY KEY, channel INTEGER NOT NULL, message INTEGER,
            prize TEXT NOT NULL, ends INTEGER NOT NULL, count INTEGER NOT NULL,
            state TEXT NOT NULL DEFAULT 'active', winners TEXT NOT NULL DEFAULT '[]',
            announced INTEGER NOT NULL DEFAULT 0);
        CREATE TABLE IF NOT EXISTS entries (
            giveaway INTEGER NOT NULL, user INTEGER NOT NULL,
            PRIMARY KEY(giveaway,user));
        CREATE TABLE IF NOT EXISTS audit (
            id INTEGER PRIMARY KEY, time INTEGER NOT NULL, actor TEXT NOT NULL,
            actor_id TEXT, action TEXT NOT NULL, details TEXT NOT NULL);
        ''')
        columns = {row[1] for row in self.db.execute('PRAGMA table_info(giveaways)')}
        if 'embed' not in columns:
            self.db.execute("ALTER TABLE giveaways ADD COLUMN embed TEXT NOT NULL DEFAULT '{}'")
        self.db.commit()

    def audit(self, actor, action, details):
        self.db.execute('INSERT INTO audit(time,actor,actor_id,action,details) VALUES(?,?,?,?,?)',
                        (int(time.time()), str(actor) if actor else '(L)egenda',
                         str(actor.id) if actor else None, action, details))

    def get(self, gid):
        return self.db.execute('SELECT * FROM giveaways WHERE id=?', (gid,)).fetchone()


class EntryView(discord.ui.View):
    def __init__(self, bot, gid, settings=None):
        super().__init__(timeout=None)
        self.bot, self.gid = bot, gid
        row = bot.store.get(gid)
        settings = settings if settings is not None else json.loads(row['embed']) if row else {}
        label = settings.get('buttonLabel') or 'Zúčastnit se'
        if settings.get('showCount', False):
            count = bot.store.db.execute('SELECT count(*) FROM entries WHERE giveaway=?', (gid,)).fetchone()[0]
            label += f' · {count}'
        button = discord.ui.Button(label=label[:80], style=discord.ButtonStyle.success,
                                   custom_id=f'legenda:giveaway:{gid}')
        button.callback = self.join
        self.add_item(button)

    async def join(self, interaction):
        if interaction.guild_id != self.bot.guild_id or interaction.user.bot:
            return await interaction.response.send_message('Tato soutěž je pouze pro Legendy.', ephemeral=True)
        row = self.bot.store.get(self.gid)
        if not row or row['state'] != 'active' or row['ends'] <= time.time():
            return await interaction.response.send_message('Tahle giveaway už skončila.', ephemeral=True)
        db = self.bot.store.db
        result = db.execute('INSERT OR IGNORE INTO entries VALUES(?,?)', (self.gid, interaction.user.id))
        db.commit()
        await interaction.response.send_message('Jsi ve hře. Hodně štěstí!' if result.rowcount else
                                                 'V této giveaway už jsi přihlášený.', ephemeral=True)
        # Keep the counter current without rewriting the message for every participant.
        if result.rowcount:
            self.bot.dirty_entries.add(self.gid)


class Legenda(discord.Client):
    def __init__(self, guild_id, store):
        super().__init__(intents=discord.Intents(guilds=True, voice_states=True), allowed_mentions=discord.AllowedMentions.none())
        self.guild_id, self.store = guild_id, store
        self.tree = app_commands.CommandTree(self)
        self.started = time.monotonic()
        self.draw_lock = asyncio.Lock()
        self.runner = None
        self.dirty_entries = set()

    async def setup_hook(self):
        for row in self.store.db.execute("SELECT * FROM giveaways WHERE state='active'"):
            if row['message']:
                self.add_view(EntryView(self, row['id']), message_id=row['message'])
        # Commands are registered only on the configured Legendy server.
        guild = discord.Object(id=self.guild_id)
        self.tree.copy_global_to(guild=guild)
        if getattr(self, "tickets", None):
            await self.tickets.restore()
        await self.tree.sync(guild=guild)
        await self.start_api()
        self.scheduler.start()

    async def on_ready(self):
        await self.change_presence(activity=discord.Game(name='pro (L)egendy | /stav'))
        log.info('(L)egenda is connected.')
        if getattr(self, 'tickets', None):
            await self.tickets.reconcile()

    async def on_guild_join(self, guild):
        if guild.id != self.guild_id:
            await guild.leave()

    def embed(self, row):
        ended = row['state'] == 'ended'
        settings = json.loads(row['embed'])
        embed = discord.Embed(title=settings.get('title') or row['prize'],
                              color=int(settings.get('color', '#c4f86a').lstrip('#'), 16),
                              description=settings.get('description') or ('Giveaway skončila.' if ended else 'Zapoj se a zkus své štěstí!'))
        if settings.get('author'):
            embed.set_author(name=settings['author'])
        if settings.get('image'):
            embed.set_image(url=settings['image'])
        if settings.get('thumbnail'):
            embed.set_thumbnail(url=settings['thumbnail'])
        embed.add_field(name='Výherci', value=str(row['count']))
        embed.add_field(name='Konec', value=f"<t:{row['ends']}:R>")
        embed.set_footer(text=settings.get('footer') or f"(L)egenda · Giveaway #{row['id']}")
        return embed

    async def finish(self, gid, actor=None, reroll=False):
        async with self.draw_lock:
            row = self.store.get(gid)
            if not row or not row['message']:
                raise ValueError('Giveaway nebyla nalezena nebo ještě není zveřejněná.')
            if row['state'] == 'ended' and not reroll:
                raise ValueError('Giveaway už skončila.')
            if reroll and row['state'] != 'ended':
                raise ValueError('Nové losování je dostupné až po ukončení.')
            users = [r[0] for r in self.store.db.execute('SELECT user FROM entries WHERE giveaway=?', (gid,))]
            winners = secrets.SystemRandom().sample(users, min(len(users), row['count']))
            self.store.db.execute("UPDATE giveaways SET state='ended',winners=?,announced=0 WHERE id=?",
                                  (json.dumps(winners), gid))
            self.store.audit(actor, 'giveaway.reroll' if reroll else 'giveaway.end',
                             json.dumps({'id': gid, 'prize': row['prize'], 'winners': winners}, ensure_ascii=False))
            self.store.db.commit()
            await self.announce(self.store.get(gid))

    async def announce(self, row):
        channel = await self.fetch_channel(row['channel'])
        message = await channel.fetch_message(row['message'])
        embed = self.embed(row)
        winners = json.loads(row['winners'])
        embed.add_field(name='Výsledek', value=', '.join(f'<@{uid}>' for uid in winners) or 'Bez účastníků.', inline=False)
        # Edit the original message: retrying after a restart cannot post duplicate announcements.
        await message.edit(embed=embed, view=None)
        self.store.db.execute('UPDATE giveaways SET announced=1 WHERE id=?', (row['id'],))
        self.store.db.commit()

    @tasks.loop(seconds=15)
    async def scheduler(self):
        for gid in list(self.dirty_entries):
            async with self.draw_lock:
                row = self.store.get(gid)
                self.dirty_entries.discard(gid)
                if row and row['state'] == 'active' and row['ends'] > time.time():
                    try:
                        channel = await self.fetch_channel(row['channel'])
                        message = await channel.fetch_message(row['message'])
                        await message.edit(view=EntryView(self, gid))
                    except discord.HTTPException:
                        self.dirty_entries.add(gid)
        rows = self.store.db.execute("SELECT * FROM giveaways WHERE (state='active' AND ends<=?) OR (state='ended' AND announced=0)",
                                     (int(time.time()),)).fetchall()
        for row in rows:
            if not row['message']:
                continue
            try:
                if row['state'] == 'active':
                    await self.finish(row['id'])
                else:
                    await self.announce(row)
            except (discord.HTTPException, ValueError):
                log.warning('Unable to update giveaway %s; will retry.', row['id'])

    @scheduler.before_loop
    async def wait_ready(self):
        await self.wait_until_ready()

    def status(self):
        latency = self.latency
        return {'name': '(L)egenda', 'connected': self.is_ready(),
                'latency_ms': round(latency * 1000) if latency == latency else None,
                'uptime_seconds': int(time.monotonic() - self.started),
                'guild_connected': self.get_guild(self.guild_id) is not None}

    async def start_api(self):
        if os.getenv('PUBLIC_URL'):
            from webapp import Dashboard
            dashboard = Dashboard(self)
            self.runner = web.AppRunner(dashboard.app(), access_log=None)
            await self.runner.setup()
            await web.TCPSite(self.runner, '127.0.0.1', int(os.getenv('PORT', '8787'))).start()
            log.info('Web dashboard started on loopback. Public URL configured.')
            return
        secret = os.environ.get('STATUS_SECRET', '')
        @web.middleware
        async def auth(request, handler):
            if not secret or len(secret) < 32 or not hmac.compare_digest(request.headers.get('Authorization', ''), 'Bearer ' + secret):
                raise web.HTTPUnauthorized()
            response = await handler(request)
            response.headers['Cache-Control'] = 'no-store'
            return response
        app = web.Application(middlewares=[auth])
        async def status(request):
            return web.json_response(self.status())
        async def history(request):
            rows = self.store.db.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 100').fetchall()
            return web.json_response([dict(row) for row in rows])
        app.router.add_get('/api/status', status)
        app.router.add_get('/api/history', history)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        await web.TCPSite(self.runner, '127.0.0.1', int(os.getenv('PORT', '8787'))).start()

    async def close(self):
        self.scheduler.cancel()
        if getattr(self, 'music', None):
            await self.music.stop()
        if self.runner:
            await self.runner.cleanup()
        await super().close()


def configure_commands(bot):
    async def check(interaction):
        return interaction.guild_id == bot.guild_id

    bot.tree.interaction_check = check

    @bot.tree.command(name='stav', description='Zobrazí skutečný stav bota (L)egenda.')
    @app_commands.guild_only()
    async def status(interaction: discord.Interaction):
        data = bot.status()
        await interaction.response.send_message(f"**(L)egenda** je online.\nOdezva: {data['latency_ms']} ms\nBěží: {data['uptime_seconds'] // 60} minut.", ephemeral=True)

    @bot.tree.command(name='giveaway', description='Vytvoří giveaway na Legendách.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def giveaway(interaction: discord.Interaction, odmena: app_commands.Range[str, 1, 200],
                       hodiny: app_commands.Range[int, 1, 720], vyherci: app_commands.Range[int, 1, 20] = 1):
        await interaction.response.defer(ephemeral=True)
        db = bot.store.db
        cur = db.execute('INSERT INTO giveaways(channel,prize,ends,count) VALUES(?,?,?,?)',
                         (interaction.channel_id, odmena, int(time.time()) + hodiny * 3600, vyherci))
        gid = cur.lastrowid
        db.commit()
        try:
            message = await interaction.channel.send(embed=bot.embed(bot.store.get(gid)), view=EntryView(bot, gid))
        except discord.HTTPException:
            db.execute('DELETE FROM giveaways WHERE id=?', (gid,))
            db.commit()
            raise
        db.execute('UPDATE giveaways SET message=? WHERE id=?', (message.id, gid))
        bot.store.audit(interaction.user, 'giveaway.create', json.dumps({'id': gid, 'prize': odmena, 'winners': vyherci}, ensure_ascii=False))
        db.commit()
        await interaction.followup.send(f'Giveaway #{gid} je připravená: {message.jump_url}', ephemeral=True)

    @bot.tree.command(name='ukoncit', description='Ukončí giveaway a vylosuje výherce.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def end(interaction: discord.Interaction, cislo: int):
        await interaction.response.defer(ephemeral=True)
        await bot.finish(cislo, interaction.user)
        await interaction.followup.send('Giveaway ukončena.', ephemeral=True)

    @bot.tree.command(name='losovat', description='Znovu vylosuje ukončenou giveaway.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def reroll(interaction: discord.Interaction, cislo: int):
        await interaction.response.defer(ephemeral=True)
        await bot.finish(cislo, interaction.user, reroll=True)
        await interaction.followup.send('Nové losování dokončeno.', ephemeral=True)

    @bot.tree.command(name='historie', description='Posledních deset akcí správců bota.')
    @app_commands.guild_only()
    @app_commands.default_permissions(manage_guild=True)
    @app_commands.checks.has_permissions(manage_guild=True)
    async def history(interaction: discord.Interaction):
        rows = bot.store.db.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 10').fetchall()
        lines = [f"<t:{row['time']}:f> · {discord.utils.escape_markdown(row['actor'])} · `{row['action']}`" for row in rows]
        await interaction.response.send_message('\n'.join(lines) or 'Zatím žádné akce.', ephemeral=True)

    @bot.tree.error
    async def error(interaction, exc):
        original = getattr(exc, 'original', exc)
        if isinstance(original, app_commands.CheckFailure):
            text = 'Tento příkaz vyžaduje oprávnění Spravovat server na Legendách.'
        elif isinstance(original, ValueError):
            text = str(original)
        else:
            log.error('Command failed (%s).', type(original).__name__)
            text = 'Akci se nepodařilo dokončit. Zkontroluj oprávnění bota a jeho log.'
        if interaction.response.is_done():
            await interaction.followup.send(text, ephemeral=True)
        else:
            await interaction.response.send_message(text, ephemeral=True)


def main():
    token, guild = os.getenv('DISCORD_TOKEN', ''), os.getenv('GUILD_ID', '')
    if not token or not guild.isdigit():
        raise SystemExit('Vyplň DISCORD_TOKEN a GUILD_ID v souboru .env.')
    (ROOT / 'data').mkdir(exist_ok=True)
    store = Store(ROOT / 'data' / 'legenda.sqlite3')
    bot = Legenda(int(guild), store)
    configure_commands(bot)
    from music import configure_music
    configure_music(bot)
    from tickets import configure_tickets
    configure_tickets(bot)
    try:
        bot.run(token, log_handler=None)
    finally:
        store.db.close()


if __name__ == '__main__':
    main()
