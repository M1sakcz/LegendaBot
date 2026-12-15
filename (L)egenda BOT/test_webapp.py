import hashlib
import json
import os
from pathlib import Path
import secrets
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp import CookieJar, web
from aiohttp.test_utils import TestClient, TestServer
import discord

from bot import Legenda, Store
from webapp import Dashboard, COOKIE, STATE_COOKIE, validate_embed


class WebTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.store = Store(Path(self.tmp.name) / 'test.db')
        self.bot = Legenda(1400887313541763243, self.store)
        with patch.dict(os.environ, {'PUBLIC_URL': 'https://legenda.example',
                                    'DISCORD_APPLICATION_ID': '1561733669230616576',
                                    'DISCORD_CLIENT_SECRET': 'test-only'}):
            self.dashboard = Dashboard(self.bot)
        self.dashboard.discord_request = AsyncMock(side_effect=self.discord_request)
        self.allowed = True
        self.client = TestClient(TestServer(self.dashboard.app()), cookie_jar=CookieJar(unsafe=True))
        await self.client.start_server()

    async def asyncTearDown(self):
        await self.client.close()
        await self.bot.close()
        self.store.db.close()
        self.tmp.cleanup()

    async def discord_request(self, method, path, **kwargs):
        if path == '/users/@me/guilds':
            return [{'id': str(self.bot.guild_id), 'permissions': '32' if self.allowed else '0'}]
        if path == '/oauth2/token':
            return {'access_token': 'test-access', 'expires_in': 3600}
        if path == '/users/@me':
            return {'id': '100000000000000001', 'username': 'TestSpravce'}
        raise AssertionError(path)

    def session(self):
        raw = secrets.token_urlsafe(32)
        key = hashlib.sha256(raw.encode()).hexdigest()
        self.dashboard.sessions[key] = {'token': 'test-access', 'user': {'id': '100000000000000001', 'name': 'Misa'},
                                        'csrf': 'test-csrf', 'expires': time.time() + 3600}
        return {'Cookie': f'{COOKIE}={raw}', 'Origin': 'https://legenda.example', 'X-CSRF-Token': 'test-csrf'}

    async def test_unauthenticated_cannot_read_or_mutate(self):
        for method, path in [('GET', '/api/status'), ('GET', '/api/history'), ('POST', '/api/giveaways')]:
            response = await self.client.request(method, path, json={})
            self.assertEqual(response.status, 401)
        response = await self.client.get('/dashboard.html', allow_redirects=False)
        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers['Location'], '/login.html')
        response = await self.client.get('/.env')
        self.assertEqual(response.status, 404)

    async def test_real_permissions_checked_after_cache_and_before_writes(self):
        headers = self.session()
        response = await self.client.get('/api/me', headers=headers)
        self.assertEqual(response.status, 200)
        self.allowed = False
        for session in self.dashboard.sessions.values():
            session['checked_at'] = 0
        response = await self.client.get('/api/history', headers=headers)
        self.assertEqual(response.status, 403)
        self.allowed = True
        response = await self.client.get('/api/me', headers=headers)
        self.assertEqual(response.status, 401)
        headers = self.session()
        self.allowed = False
        response = await self.client.post('/api/giveaways', headers=headers, json={})
        self.assertEqual(response.status, 403)

    async def test_csrf_and_logout(self):
        headers = self.session()
        response = await self.client.post('/api/logout', headers={'Cookie': headers['Cookie']})
        self.assertEqual(response.status, 403)
        response = await self.client.post('/api/logout', headers={**headers, 'Origin': 'https://other.example'})
        self.assertEqual(response.status, 403)
        response = await self.client.post('/api/logout', headers=headers)
        self.assertEqual(response.status, 200)
        response = await self.client.get('/api/me', headers=headers)
        self.assertEqual(response.status, 401)

    async def test_oauth_state_bound_single_use_and_cookie(self):
        response = await self.client.get('/auth/login', allow_redirects=False)
        self.assertEqual(response.status, 302)
        cookie = response.cookies[STATE_COOKIE]
        self.assertTrue(cookie['secure'])
        self.assertTrue(cookie['httponly'])
        from urllib.parse import parse_qs, urlsplit
        params = parse_qs(urlsplit(response.headers['Location']).query)
        self.assertEqual(params['scope'], ['identify guilds'])
        state = params['state'][0]
        headers = {'Cookie': f'{STATE_COOKIE}={cookie.value}'}
        response = await self.client.get('/auth/callback', params={'code': 'mock-code', 'state': state}, headers=headers, allow_redirects=False)
        self.assertEqual(response.status, 302)
        self.assertEqual(response.headers['Location'], '/dashboard.html')
        self.assertTrue(response.cookies[COOKIE]['secure'])
        self.assertTrue(response.cookies[COOKIE]['httponly'])
        response = await self.client.get('/auth/callback', params={'code': 'mock-code', 'state': state}, headers=headers)
        self.assertEqual(response.status, 400)
        self.dashboard.states['wrong-browser'] = {'binding': 'expected', 'expires': time.time() + 300}
        response = await self.client.get('/auth/callback', params={'code': 'mock-code', 'state': 'wrong-browser'})
        self.assertEqual(response.status, 400)

    async def test_live_create_edit_and_actor_history(self):
        permissions = SimpleNamespace(view_channel=True, send_messages=True, embed_links=True, read_message_history=True)
        message = SimpleNamespace(id=900, edit=AsyncMock())
        channel = SimpleNamespace(id=800, name='giveaway', send=AsyncMock(return_value=message),
                                  fetch_message=AsyncMock(return_value=message), permissions_for=lambda me: permissions)
        guild = SimpleNamespace(id=self.bot.guild_id, me=SimpleNamespace(guild_permissions=permissions), text_channels=[channel])
        channel.guild = guild
        self.bot.get_guild = lambda gid: guild
        self.bot.is_ready = lambda: True
        self.bot.fetch_channel = AsyncMock(return_value=channel)
        headers = self.session()
        response = await self.client.post('/api/giveaways', headers=headers, json={
            'prize': 'Nitro', 'hours': 24, 'winners': 2, 'channel': '800',
            'embed': {'title': 'Prvni embed', 'buttonLabel': 'Jdu do toho', 'color': '#ffcc00'}})
        self.assertEqual(response.status, 201, await response.text())
        gid = (await response.json())['id']
        self.assertEqual(channel.send.await_count, 1)
        response = await self.client.post(f'/api/giveaways/{gid}/embed', headers=headers,
                                         json={'title': 'Novy embed', 'color': '#112233'})
        self.assertEqual(response.status, 200, await response.text())
        self.assertEqual(message.edit.await_count, 1)
        response = await self.client.get('/api/giveaways', headers=headers)
        self.assertEqual((await response.json())[0]['embed']['title'], 'Novy embed')
        response = await self.client.get('/api/history', headers=headers)
        events = await response.json()
        self.assertEqual(events[0]['actor'], 'Misa')
        self.assertEqual(events[0]['actor_id'], '100000000000000001')
        details = json.loads(events[0]['details'])
        self.assertEqual(details['before']['title'], 'Prvni embed')
        self.assertEqual(details['after']['title'], 'Novy embed')
        message.edit.side_effect = discord.Forbidden(SimpleNamespace(status=403, reason='Forbidden'), 'blocked')
        response = await self.client.post(f'/api/giveaways/{gid}/embed', headers=headers, json={'title': 'Denied'})
        self.assertEqual(response.status, 502)
        self.assertEqual(json.loads(self.store.get(gid)['embed'])['title'], 'Novy embed')

    async def test_invalid_payload_does_not_send(self):
        headers = self.session()
        response = await self.client.post('/api/giveaways', headers=headers, json={'prize': 'Nitro', 'hours': -1, 'winners': 1})
        self.assertEqual(response.status, 400)
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM giveaways').fetchone()[0], 0)
        with self.assertRaises(ValueError):
            validate_embed({'image': 'http://127.0.0.1/private'})
        with self.assertRaises(ValueError):
            validate_embed({'color': '<script>'})

    async def test_legacy_database_migration_preserves_scheduled_giveaway(self):
        import sqlite3
        path = Path(self.tmp.name) / 'legacy.db'
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE giveaways(id INTEGER PRIMARY KEY,channel INTEGER,message INTEGER,prize TEXT,ends INTEGER,count INTEGER,state TEXT DEFAULT 'active',winners TEXT DEFAULT '[]',announced INTEGER DEFAULT 0)")
        db.execute("INSERT INTO giveaways(id,channel,message,prize,ends,count) VALUES(1,2,3,'Old prize',9999999999,1)")
        db.commit()
        db.close()
        migrated = Store(path)
        self.assertEqual(migrated.get(1)['prize'], 'Old prize')
        self.assertEqual(migrated.get(1)['message'], 3)
        self.assertEqual(json.loads(migrated.get(1)['embed']), {})
        migrated.db.close()


if __name__ == '__main__':
    unittest.main()
