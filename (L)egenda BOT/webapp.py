"""Same-origin dashboard, Discord OAuth, server-side sessions and giveaway API."""
import asyncio
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import time
from types import SimpleNamespace
from urllib.parse import urlencode, urlsplit

import aiohttp
from aiohttp import web
import discord
from kick import KickAlerts

COOKIE = '__Host-legenda'
STATE_COOKIE = '__Host-legenda-oauth'
API = 'https://discord.com/api/v10'


def validate_embed(data):
    if not isinstance(data, dict):
        raise ValueError('Neplatný embed.')
    result = {}
    for name, limit in [('title', 256), ('description', 2000), ('author', 100),
                        ('footer', 200), ('buttonLabel', 60), ('image', 1024), ('thumbnail', 1024)]:
        value = data.get(name, 'Zúčastnit se' if name == 'buttonLabel' else '')
        if not isinstance(value, str) or len(value) > limit:
            raise ValueError('Neplatné pole embedu: ' + name)
        result[name] = value.strip()
    if not result['buttonLabel']:
        raise ValueError('Vyplň text tlačítka.')
    for name in ['image', 'thumbnail']:
        value = result[name]
        if value and (urlsplit(value).scheme != 'https' or not urlsplit(value).hostname):
            raise ValueError('Obrázky musí mít platnou HTTPS adresu.')
    color = data.get('color', '#c4f86a')
    if not isinstance(color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
        raise ValueError('Neplatná barva.')
    result['color'] = color
    if not isinstance(data.get('showCount', True), bool):
        raise ValueError('Neplatné zobrazení počtu účastníků.')
    result['showCount'] = data.get('showCount', True)
    return result


def integer(value, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError('Číslo je mimo povolený rozsah.')
    return value


class Dashboard:
    def __init__(self, bot):
        self.bot = bot
        self.origin = os.getenv('PUBLIC_URL', '').rstrip('/')
        parsed = urlsplit(self.origin)
        if parsed.scheme != 'https' or not parsed.netloc or parsed.path or parsed.query or parsed.fragment or parsed.username:
            raise ValueError('PUBLIC_URL musí být HTTPS adresa bez cesty, například https://xxx.trycloudflare.com')
        self.client_id = os.getenv('DISCORD_APPLICATION_ID', '')
        self.secret = os.getenv('DISCORD_CLIENT_SECRET', '')
        if not self.client_id.isdigit() or not self.secret:
            raise ValueError('Vyplň DISCORD_APPLICATION_ID a DISCORD_CLIENT_SECRET v .env.')
        self.callback = self.origin + '/auth/callback'
        self.sessions, self.states, self.locks = {}, {}, {}
        self.http = None
        self.webroot = Path(__file__).resolve().parent / 'web'
        self.kick = KickAlerts(bot)

    def prune(self):
        now = time.time()
        for mapping in [self.sessions, self.states]:
            for key, value in list(mapping.items()):
                if value['expires'] <= now:
                    mapping.pop(key, None)
        self.locks = {key: lock for key, lock in self.locks.items() if key in self.sessions}

    async def discord_request(self, method, path, **kwargs):
        try:
            async with self.http.request(method, API + path, **kwargs) as response:
                if response.status in (401, 403):
                    raise web.HTTPUnauthorized(text='Přihlášení vypršelo. Přihlas se znovu.')
                if response.status == 429:
                    raise web.HTTPServiceUnavailable(text='Discord omezuje počet požadavků. Zkus to za chvíli.')
                if response.status >= 400:
                    raise web.HTTPBadGateway(text='Discord požadavek odmítl. Ověř nastavení aplikace.')
                return await response.json()
        except (aiohttp.ClientError, asyncio.TimeoutError):
            raise web.HTTPBadGateway(text='Discord je momentálně nedostupný.')

    async def manager(self, token):
        # Fresh permissions for every protected request, including every mutation.
        guilds = await self.discord_request('GET', '/users/@me/guilds',
                    headers={'Authorization': 'Bearer ' + token}, params={'limit': '200'})
        for guild in guilds:
            if guild['id'] == str(self.bot.guild_id):
                permissions = int(guild.get('permissions', 0))
                if guild.get('owner') or permissions & (0x8 | 0x20):
                    return
        raise web.HTTPForbidden(text='Pro dashboard potřebuješ oprávnění Spravovat server na Legendách.')

    @web.middleware
    async def security(self, request, handler):
        self.prune()
        try:
            if request.path == '/kick/webhook':
                return await self.kick.webhook(request)
            protected = request.path.startswith('/api/') or request.path == '/dashboard.html'
            if protected:
                raw = request.cookies.get(COOKIE, '')
                key = hashlib.sha256(raw.encode()).hexdigest()
                session = self.sessions.get(key)
                if not session:
                    if request.path == '/dashboard.html':
                        raise web.HTTPFound('/login.html')
                    raise web.HTTPUnauthorized(text='Přihlas se přes Discord.')
                request['session'] = session
                request['session_key'] = key
                if request.method not in ('GET', 'HEAD'):
                    if request.headers.get('Origin') != self.origin or not hmac.compare_digest(
                            request.headers.get('X-CSRF-Token', '').encode(), session['csrf'].encode()):
                        raise web.HTTPForbidden(text='Neplatné ověření požadavku. Obnov stránku.')
                # Brief read cache avoids sending four identical Discord checks when
                # loading the dashboard. Every write still checks current permissions.
                # Logout remains possible even after permissions are removed.
                if request.path != '/api/logout':
                    try:
                        async with self.locks.setdefault(key, asyncio.Lock()):
                            if request.method not in ('GET', 'HEAD') or session.get('checked_at', 0) < time.time() - 15:
                                await self.manager(session['token'])
                                session['checked_at'] = time.time()
                    except (web.HTTPForbidden, web.HTTPUnauthorized):
                        self.sessions.pop(key, None)
                        raise
            response = await handler(request)
        except (web.HTTPException, ValueError, discord.HTTPException) as exc:
            if isinstance(exc, web.HTTPException) and 300 <= exc.status < 400:
                response = exc
            else:
                status = exc.status if isinstance(exc, web.HTTPException) else 400 if isinstance(exc, ValueError) else 502
                message = exc.text if isinstance(exc, web.HTTPException) else str(exc) if isinstance(exc, ValueError) else 'Akce na Discordu selhala. Ověř oprávnění bota.'
                response = web.json_response({'error': message}, status=status) if request.path.startswith('/api/') else web.Response(text=message, status=status, content_type='text/plain')
        response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff',
            'Referrer-Policy': 'no-referrer', 'X-Frame-Options': 'DENY',
            'Content-Security-Policy': "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src 'self' https://fonts.gstatic.com; img-src 'self' https: data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"})
        return response

    async def login(self, request):
        if len(self.states) >= 1000:
            raise web.HTTPServiceUnavailable(text='Příliš mnoho přihlášení. Zkus to později.')
        state = secrets.token_urlsafe(32)
        binding = secrets.token_urlsafe(32)
        self.states[state] = {'binding': binding, 'expires': time.time() + 300}
        response = web.HTTPFound('https://discord.com/oauth2/authorize?' + urlencode({
            'client_id': self.client_id, 'response_type': 'code', 'redirect_uri': self.callback,
            'scope': 'identify guilds', 'state': state}))
        response.set_cookie(STATE_COOKIE, binding, max_age=300, secure=True, httponly=True, samesite='Lax', path='/')
        return response

    async def callback_handler(self, request):
        state = self.states.pop(request.query.get('state', ''), None)
        if not state or not hmac.compare_digest(state['binding'].encode(), request.cookies.get(STATE_COOKIE, '').encode()):
            raise web.HTTPBadRequest(text='Přihlášení vypršelo nebo není platné. Začni znovu přes Login.')
        if request.query.get('error') or not request.query.get('code'):
            raise web.HTTPBadRequest(text='Přihlášení bylo zrušeno. Vrať se na web a zkus Login znovu.')
        token = await self.discord_request('POST', '/oauth2/token', data={
            'client_id': self.client_id, 'client_secret': self.secret,
            'grant_type': 'authorization_code', 'code': request.query['code'], 'redirect_uri': self.callback})
        access = token['access_token']
        await self.manager(access)
        user = await self.discord_request('GET', '/users/@me', headers={'Authorization': 'Bearer ' + access})
        if len(self.sessions) >= 1000:
            raise web.HTTPServiceUnavailable(text='Příliš mnoho relací.')
        raw = secrets.token_urlsafe(48)
        ttl = min(int(token.get('expires_in', 3600)), 8 * 3600)
        self.sessions[hashlib.sha256(raw.encode()).hexdigest()] = {
            'token': access, 'user': {'id': user['id'], 'name': user.get('global_name') or user['username']},
            'csrf': secrets.token_urlsafe(32), 'expires': time.time() + ttl, 'checked_at': time.time()}
        response = web.HTTPFound('/dashboard.html')
        response.del_cookie(STATE_COOKIE, path='/')
        response.set_cookie(COOKIE, raw, max_age=ttl, secure=True, httponly=True, samesite='Lax', path='/')
        return response

    async def me(self, request):
        session = request['session']
        return web.json_response({'user': session['user'], 'csrf': session['csrf'], 'guild_id': str(self.bot.guild_id)})

    async def logout(self, request):
        self.sessions.pop(request['session_key'], None)
        response = web.json_response({'ok': True})
        response.del_cookie(COOKIE, path='/')
        return response

    def actor(self, request):
        user = request['session']['user']
        class Actor:
            id = int(user['id'])
            def __str__(self):
                return user['name']
        return Actor()

    def channels(self):
        guild = self.bot.get_guild(self.bot.guild_id)
        if not self.bot.is_ready() or not guild or not guild.me:
            return []
        return [ch for ch in guild.text_channels if all(getattr(ch.permissions_for(guild.me), p) for p in
                ['view_channel', 'send_messages', 'embed_links', 'read_message_history'])]

    async def channel_list(self, request):
        return web.json_response([{'id': str(ch.id), 'name': '# ' + ch.name} for ch in self.channels()])

    async def status(self, request):
        data = self.bot.status()
        guild = self.bot.get_guild(self.bot.guild_id)
        permissions = guild.me.guild_permissions if guild and guild.me else None
        data['permissions'] = {p: bool(getattr(permissions, p, False)) for p in
                              ['view_channel', 'send_messages', 'embed_links', 'read_message_history']}
        data['modules'] = {'giveaway': True, 'welcome': False, 'roles': False, 'moderation': False}
        return web.json_response(data)

    async def history(self, request):
        rows = self.bot.store.db.execute('SELECT * FROM audit ORDER BY id DESC LIMIT 300').fetchall()
        return web.json_response([{**dict(row), 'id': str(row['id'])} for row in rows])

    async def giveaway_list(self, request):
        db = self.bot.store.db
        rows = db.execute('SELECT g.*, (SELECT count(*) FROM entries e WHERE e.giveaway=g.id) people FROM giveaways g WHERE message IS NOT NULL ORDER BY id DESC').fetchall()
        return web.json_response([{'id': row['id'], 'prize': row['prize'], 'channel': str(row['channel']),
            'end': row['ends'] * 1000, 'winners': row['count'], 'status': row['state'],
            'people': row['people'], 'winner_ids': [str(uid) for uid in json.loads(row['winners'])],
            'embed': json.loads(row['embed'])} for row in rows])

    async def create(self, request):
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError('Neplatné zadání.')
        prize = data.get('prize', '')
        if not isinstance(prize, str) or not 1 <= len(prize.strip()) <= 70:
            raise ValueError('Odměna musí mít 1–70 znaků.')
        hours, count = integer(data.get('hours'), 1, 720), integer(data.get('winners'), 1, 20)
        channel = next((ch for ch in self.channels() if str(ch.id) == data.get('channel')), None)
        if not channel:
            raise ValueError('Vyber dostupný kanál na Legendách. Bot potřebuje číst a odesílat zprávy a embedy.')
        embed = validate_embed(data.get('embed', {}))
        # Serialise mutations in a browser session to avoid accidental double submits.
        lock = self.locks.setdefault(request['session_key'], asyncio.Lock())
        async with lock:
            db = self.bot.store.db
            cur = db.execute('INSERT INTO giveaways(channel,prize,ends,count,embed) VALUES(?,?,?,?,?)',
                (channel.id, prize.strip(), int(time.time()) + hours * 3600, count, json.dumps(embed, ensure_ascii=False)))
            gid = cur.lastrowid
            db.commit()
            from bot import EntryView
            try:
                message = await channel.send(embed=self.bot.embed(self.bot.store.get(gid)), view=EntryView(self.bot, gid))
            except Exception:
                db.execute('DELETE FROM giveaways WHERE id=?', (gid,))
                db.commit()
                raise
            db.execute('UPDATE giveaways SET message=? WHERE id=?', (message.id, gid))
            self.bot.store.audit(self.actor(request), 'giveaway.create', json.dumps({'id': gid, 'prize': prize.strip(), 'winners': count, 'embed': embed}, ensure_ascii=False))
            db.commit()
        return web.json_response({'id': gid}, status=201)

    async def mutate(self, request):
        gid = int(request.match_info['gid'])
        action = request.match_info['action']
        if action in ('end', 'reroll'):
            if not self.bot.is_ready():
                raise web.HTTPServiceUnavailable(text='Bot není připojený k Discordu.')
            await self.bot.finish(gid, self.actor(request), reroll=action == 'reroll')
        elif action == 'embed':
            data = validate_embed(await request.json())
            async with self.bot.draw_lock:
                row = self.bot.store.get(gid)
                if not row or not row['message']:
                    raise web.HTTPNotFound(text='Giveaway nenalezena.')
                if row['state'] != 'active':
                    raise ValueError('Embed lze upravovat pouze u aktivní giveaway.')
                before = json.loads(row['embed'])
                channel = await self.bot.fetch_channel(row['channel'])
                if not getattr(channel, 'guild', None) or channel.guild.id != self.bot.guild_id:
                    raise web.HTTPForbidden(text='Kanál není na Legendách.')
                message = await channel.fetch_message(row['message'])
                updated = {**dict(row), 'embed': json.dumps(data, ensure_ascii=False)}
                from bot import EntryView
                # Publish first; persist only if Discord accepts the edit.
                view = EntryView(self.bot, gid, settings=data)
                await message.edit(embed=self.bot.embed(updated), view=view)
                db = self.bot.store.db
                db.execute('UPDATE giveaways SET embed=? WHERE id=?', (updated['embed'], gid))
                self.bot.store.audit(self.actor(request), 'giveaway.embed', json.dumps({'id': gid, 'before': before, 'after': data}, ensure_ascii=False))
                db.commit()
        else:
            raise web.HTTPNotFound()
        return web.json_response({'ok': True})

    def ticket_service(self):
        service = getattr(self.bot, 'tickets', None)
        if service is None:
            raise web.HTTPServiceUnavailable(text='Modul ticketů není spuštěný.')
        return service

    async def ticket_data(self, request):
        service = self.ticket_service()
        guild = service.guild()
        rows = service.db.execute('SELECT * FROM tickets ORDER BY id DESC LIMIT 100').fetchall()
        return web.json_response({'settings': service.settings(),
            'channels': [{'id': str(ch.id), 'name': '# ' + ch.name} for ch in guild.text_channels],
            'categories': [{'id': str(ch.id), 'name': ch.name} for ch in guild.categories],
            'roles': [{'id': str(role.id), 'name': role.name} for role in guild.roles if not role.is_default() and not role.managed],
            'tickets': [{'id': row['id'], 'owner': str(row['owner']), 'channel': str(row['channel']) if row['channel'] else '',
                         'status': row['status'], 'claimed_by': str(row['claimed_by']) if row['claimed_by'] else '',
                         'created': row['created']} for row in rows],
            'counts': {row[0]: row[1] for row in service.db.execute('SELECT status,count(*) FROM tickets GROUP BY status')}})

    async def ticket_save(self, request):
        settings = await self.ticket_service().save_settings(await request.json(), self.actor(request))
        return web.json_response({'settings': settings})

    async def ticket_publish(self, request):
        message = await self.ticket_service().publish(self.actor(request))
        return web.json_response({'url': message.jump_url})

    async def kick_data(self, request):
        guild = self.bot.get_guild(self.bot.guild_id)
        config = self.kick.settings()
        return web.json_response({
            'settings': config,
            'channels': [{'id': str(ch.id), 'name': '# ' + ch.name} for ch in guild.text_channels] if guild else [],
            'roles': [{'id': str(role.id), 'name': role.name} for role in guild.roles
                      if not role.is_default() and not role.managed] if guild else [],
            'webhook_url': self.origin + '/kick/webhook',
        })

    async def kick_save(self, request):
        settings = self.kick.save(await request.json(), self.actor(request))
        return web.json_response({'settings': settings})

    async def kick_subscribe(self, request):
        return web.json_response(await self.kick.subscribe())

    async def kick_manual(self, request):
        result = await self.kick.manual_send(self.actor(request))
        return web.json_response(result)
    async def static(self, request):
        name = request.match_info.get('name', '') or 'index.html'
        allowed = {'index.html', 'login.html', 'dashboard.html', 'style.css', 'dashboard.css',
                   'legendy-logo.webp', 'live.js', 'landing.js', 'giveaway-editor.js', 'tickets.js', 'kick.js'}
        if name not in allowed:
            raise web.HTTPNotFound()
        # Read before response preparation so security/cache headers apply to files too.
        import mimetypes
        path = self.webroot / name
        if not path.is_file():
            raise web.HTTPNotFound()
        return web.Response(body=path.read_bytes(), content_type=mimetypes.guess_type(name)[0] or 'application/octet-stream')

    def app(self):
        app = web.Application(middlewares=[self.security], client_max_size=32 * 1024)
        async def startup(app):
            self.http = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15))
        async def cleanup(app):
            if self.http:
                await self.http.close()
            self.sessions.clear()
        app.on_startup.append(startup)
        app.on_cleanup.append(cleanup)
        app.router.add_get('/auth/login', self.login)
        app.router.add_get('/auth/callback', self.callback_handler)
        app.router.add_get('/api/kick', self.kick_data)
        app.router.add_post('/api/kick/settings', self.kick_save)
        app.router.add_post('/api/kick/subscribe', self.kick_subscribe)
        app.router.add_post('/api/kick/manual', self.kick_manual)
        app.router.add_post('/kick/webhook', self.kick.webhook)
        app.router.add_get('/api/tickets', self.ticket_data)
        app.router.add_post('/api/tickets/settings', self.ticket_save)
        app.router.add_post('/api/tickets/publish', self.ticket_publish)
        app.router.add_get('/api/me', self.me)
        app.router.add_post('/api/logout', self.logout)
        app.router.add_get('/api/channels', self.channel_list)
        app.router.add_get('/api/status', self.status)
        app.router.add_get('/api/history', self.history)
        app.router.add_get('/api/giveaways', self.giveaway_list)
        app.router.add_post('/api/giveaways', self.create)
        app.router.add_post('/api/giveaways/{gid:\\d+}/{action}', self.mutate)
        app.router.add_get('/', self.static)
        app.router.add_get('/{name}', self.static)
        return app
