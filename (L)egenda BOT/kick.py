"""Kick stream alerts and manual live-stream checks for (L)egenda."""
import asyncio
import base64
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

import aiohttp
import discord
from aiohttp import web
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding

DEFAULT = {'slug':'natalkaqqaa','channel':'1579898201169993828','mention':'','message':'🔴 {user} je právě LIVE na Kicku!\n{title}\n{url}'}
log = logging.getLogger('legenda.kick')


class KickAlerts:
    def __init__(self, bot):
        self.bot = bot
        self.db = bot.store.db
        self.key = None
        self.seen = set()
        self.announce_lock = asyncio.Lock()
        self.db.execute('CREATE TABLE IF NOT EXISTS kick_announced(stream_key TEXT PRIMARY KEY, announced_at INTEGER NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS kick_active_announcement(id INTEGER PRIMARY KEY CHECK(id=1), stream_key TEXT, channel_id TEXT NOT NULL, message_id TEXT NOT NULL, announced_at INTEGER NOT NULL)')
        self.db.execute('CREATE TABLE IF NOT EXISTS kick_config(id INTEGER PRIMARY KEY CHECK(id=1), settings TEXT NOT NULL)')
        self.db.execute('INSERT OR IGNORE INTO kick_config(id,settings) VALUES(1,?)', (json.dumps(DEFAULT, ensure_ascii=False),))
        self.db.commit()

    def settings(self):
        row = self.db.execute('SELECT settings FROM kick_config WHERE id=1').fetchone()
        return {**DEFAULT, **json.loads(row[0])}

    def save(self, data, actor):
        if not isinstance(data, dict) or set(data) - set(DEFAULT):
            raise ValueError('Neplatné nastavení Kicku.')
        config = {**DEFAULT, **data}
        config['slug'] = str(config['slug']).strip().lower()
        config['channel'] = str(config['channel']).strip()
        config['mention'] = str(config['mention']).strip()
        if not re.fullmatch(r'[a-z0-9_-]{1,25}', config['slug']) or not config['channel'].isdigit():
            raise ValueError('Zadej platný Kick kanál a Discord kanál.')
        if not isinstance(config['message'], str) or not 1 <= len(config['message'].strip()) <= 1800:
            raise ValueError('Text musí mít 1 až 1800 znaků.')
        if config['mention'] not in ('', 'here', 'everyone') and not re.fullmatch(r'(role|user):[0-9]{17,20}', config['mention']):
            raise ValueError('Ping zvol jako @here, @everyone nebo platnou roli.')
        config['message'] = config['message'].strip()
        old = self.settings()
        self.db.execute('UPDATE kick_config SET settings=? WHERE id=1', (json.dumps(config, ensure_ascii=False),))
        self.db.commit()
        self.bot.store.audit(actor, 'kick.settings', json.dumps({'before': old, 'after': config}, ensure_ascii=False))
        self.db.commit()
        return config

    async def app_token(self, session):
        client_id = os.getenv('KICK_CLIENT_ID', '').strip()
        client_secret = os.getenv('KICK_CLIENT_SECRET', '').strip()
        if not client_id or not client_secret:
            raise ValueError('Doplň do .env KICK_CLIENT_ID a KICK_CLIENT_SECRET.')
        async with session.post('https://id.kick.com/oauth/token', data={
            'client_id': client_id, 'client_secret': client_secret, 'grant_type': 'client_credentials'
        }) as response:
            result = await response.json()
            if response.status >= 400 or not result.get('access_token'):
                raise ValueError('Kick odmítl Client ID nebo Client Secret.')
            return {'Authorization': 'Bearer ' + result['access_token']}

    async def subscribe(self):
        config = self.settings()
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
            headers = await self.app_token(session)
            async with session.get('https://api.kick.com/public/v1/channels', params={'slug': config['slug']}, headers=headers) as response:
                result = await response.json()
                if response.status >= 400 or not result.get('data'):
                    raise ValueError('Kick kanál nebyl nalezen.')
            broadcaster_id = result['data'][0].get('broadcaster_user_id') or result['data'][0].get('user_id')
            if not broadcaster_id:
                raise ValueError('Kick u kanálu nevrátil ID vysílatele.')
            async with session.post('https://api.kick.com/public/v1/events/subscriptions', json={
                'broadcaster_user_id': int(broadcaster_id), 'method': 'webhook',
                'events': [{'name': 'livestream.status.updated', 'version': 1}]
            }, headers=headers) as response:
                answer = await response.json()
                if response.status >= 400:
                    raise ValueError('Kick odmítl odběr. Ověř v Kick Developeru Webhooks a adresu webhooku.')
                failure = next((item.get('error') for item in answer.get('data', []) if item.get('error')), None)
                if failure:
                    raise ValueError('Kick odmítl odběr: ' + failure)
        log.info('Kick event subscription requested for %s', config['slug'])
        return {'ok': True}

    async def send_announcement(self, config, username, title):
        channel = self.bot.get_channel(int(config['channel']))
        if channel is None:
            try:
                channel = await self.bot.fetch_channel(int(config['channel']))
            except discord.HTTPException as exc:
                raise ValueError('Discord kanál pro oznámení není dostupný.') from exc
        text = config['message'].replace('{user}', username or config['slug'])
        text = text.replace('{title}', title or 'Stream právě začal.')
        text = text.replace('{url}', 'https://kick.com/' + config['slug'])[:1900]
        text = text.replace('@everyone', '@\u200beveryone').replace('@here', '@\u200bhere')
        allowed = discord.AllowedMentions.none()
        if config['mention'] == 'here':
            text = '||@here||\n' + text
            allowed = discord.AllowedMentions(everyone=True, users=False, roles=False, replied_user=False)
        elif config['mention'] == 'everyone':
            text = '||@everyone||\n' + text
            allowed = discord.AllowedMentions(everyone=True, users=False, roles=False, replied_user=False)
        elif config['mention'].startswith('role:'):
            role = channel.guild.get_role(int(config['mention'][5:]))
            if role:
                text = '||' + role.mention + '||\n' + text
                allowed = discord.AllowedMentions(everyone=False, users=False, roles=[role], replied_user=False)
        elif config['mention'].startswith('user:'):
            member = channel.guild.get_member(int(config['mention'][5:]))
            if member:
                text = '||' + member.mention + '||\n' + text
                allowed = discord.AllowedMentions(everyone=False, users=[member], roles=False, replied_user=False)
        return await channel.send(text, allowed_mentions=allowed)

    def stream_key(self, slug, started_at):
        if not started_at:
            return None
        try:
            started = datetime.fromisoformat(str(started_at).replace('Z', '+00:00'))
            if started.tzinfo is None:
                started = started.replace(tzinfo=timezone.utc)
            started_at = started.astimezone(timezone.utc).isoformat()
        except (TypeError, ValueError):
            started_at = str(started_at)
        return slug.lower() + ':' + started_at

    async def announce_once(self, config, username, title, started_at, actor=None):
        key = self.stream_key(config['slug'], started_at)
        async with self.announce_lock:
            if key and self.db.execute('SELECT 1 FROM kick_announced WHERE stream_key=?', (key,)).fetchone():
                return False
            message = await self.send_announcement(config, username, title)
            if message:
                self.db.execute('INSERT OR REPLACE INTO kick_active_announcement(id,stream_key,channel_id,message_id,announced_at) VALUES(1,?,?,?,?)',
                                (key, str(message.channel.id), str(message.id), int(time.time())))
            if key:
                self.db.execute('INSERT OR IGNORE INTO kick_announced(stream_key,announced_at) VALUES(?,?)',
                                (key, int(time.time())))
            if actor:
                self.bot.store.audit(actor, 'kick.manual', json.dumps({'slug': config['slug'], 'title': title}, ensure_ascii=False))
            self.db.commit()
            return True

    async def delete_announcement(self, config, started_at):
        event_key = self.stream_key(config['slug'], started_at)
        async with self.announce_lock:
            row = self.db.execute('SELECT stream_key,channel_id,message_id FROM kick_active_announcement WHERE id=1').fetchone()
            if not row:
                log.info('Kick stream ended for %s; no tracked announcement to delete', config['slug'])
                return False
            active_key, channel_id, message_id = row
            if event_key and active_key and event_key != active_key:
                log.info('Ignored stale Kick end event for %s', config['slug'])
                return False
            try:
                channel = self.bot.get_channel(int(channel_id))
                if channel is None:
                    channel = await self.bot.fetch_channel(int(channel_id))
                message = await channel.fetch_message(int(message_id))
                await message.delete()
            except discord.NotFound:
                log.info('Kick announcement for %s was already absent', config['slug'])
            except discord.HTTPException as exc:
                raise ValueError('Stream skončil, ale oznámení se na Discordu nepodařilo smazat.') from exc
            self.db.execute('DELETE FROM kick_active_announcement WHERE id=1 AND message_id=?', (message_id,))
            self.bot.store.audit(None, 'kick.announcement_deleted', json.dumps({
                'slug': config['slug'], 'stream_key': active_key, 'message_id': message_id
            }, ensure_ascii=False))
            self.db.commit()
            log.info('Deleted Kick announcement for %s', config['slug'])
            return True

    async def manual_send(self, actor):
        config = self.settings()
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as session:
                headers = await self.app_token(session)
                async with session.get('https://api.kick.com/public/v1/channels', params={'slug': config['slug']}, headers=headers) as response:
                    channel_result = await response.json()
                    if response.status >= 400 or not channel_result.get('data'):
                        raise ValueError('Kick kanál nebyl nalezen.')
        except aiohttp.ClientError as exc:
            raise ValueError('Kick API teď není dostupné. Zkus to znovu za chvíli.') from exc
        channel = channel_result['data'][0]
        stream = channel.get('stream') or {}
        if stream.get('is_live') is not True:
            log.info('Manual Kick check: %s is offline', config['slug'])
            return {'live': False, 'sent': False}
        title = channel.get('stream_title') or 'Stream právě začal.'
        try:
            sent = await self.announce_once(config, channel.get('slug') or config['slug'], title,
                                             stream.get('start_time') or stream.get('started_at'), actor)
        except (discord.HTTPException, ValueError) as exc:
            log.exception('Could not send manual Kick announcement for %s', config['slug'])
            raise ValueError('Stream běží, ale oznámení na Discord se nepodařilo odeslat.') from exc
        if not sent:
            log.info('Manual Kick check skipped: %s was already announced', config['slug'])
            return {'live': True, 'sent': False, 'already_sent': True}
        log.info('Manually sent Kick live announcement for %s', config['slug'])
        return {'live': True, 'sent': True, 'title': title}

    async def fetch_public_key(self, session):
        if self.key is not None:
            return self.key
        async with session.get('https://api.kick.com/public/v1/public-key') as response:
            if response.status >= 400:
                raise aiohttp.ClientError('Kick public key request failed')
            result = await response.json()
        pem = result.get('data', {}).get('public_key')
        if not pem:
            raise ValueError('Kick nevrátil veřejný klíč.')
        self.key = serialization.load_pem_public_key(pem.encode())
        return self.key

    async def webhook(self, request):
        body = await request.read()
        message_id = request.headers.get('Kick-Event-Message-Id', '')
        stamp = request.headers.get('Kick-Event-Message-Timestamp', '')
        signature = request.headers.get('Kick-Event-Signature', '')
        if not message_id or not stamp or not signature:
            log.warning('Rejected Kick webhook without signature headers')
            return web.Response(status=400)
        try:
            if abs(time.time() - datetime.fromisoformat(stamp.replace('Z', '+00:00')).timestamp()) > 300:
                log.warning('Rejected stale Kick webhook')
                return web.Response(status=401)
            signed = f'{message_id}.{stamp}.'.encode() + body
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as session:
                key = await self.fetch_public_key(session)
                key.verify(base64.b64decode(signature, validate=True), signed, padding.PKCS1v15(), hashes.SHA256())
            event = json.loads(body)
        except aiohttp.ClientError:
            log.exception('Could not retrieve Kick webhook verification key')
            return web.Response(status=503)
        except Exception as exc:
            log.warning('Rejected Kick webhook: %s', type(exc).__name__)
            return web.Response(status=401)
        if message_id in self.seen:
            return web.Response(status=204)
        event_type = request.headers.get('Kick-Event-Type', '')
        broadcaster = event.get('broadcaster') or {}
        config = self.settings()
        slug = str(broadcaster.get('channel_slug', '')).lower()
        if event_type != 'livestream.status.updated' or slug != config['slug']:
            log.info('Ignored Kick webhook type=%s slug=%s is_live=%s', event_type, slug, event.get('is_live'))
            self.seen.add(message_id)
            return web.Response(status=204)
        if event.get('is_live') is True:
            try:
                sent = await self.announce_once(config, broadcaster.get('username') or config['slug'],
                                                 event.get('title'), event.get('started_at'))
            except (discord.HTTPException, ValueError):
                log.exception('Discord rejected Kick announcement for %s', config['slug'])
                return web.Response(status=503)
            if not sent:
                log.info('Skipped duplicate Kick announcement for %s', config['slug'])
            else:
                log.info('Sent Kick live announcement for %s', config['slug'])
            self.seen.add(message_id)
            return web.Response(status=204)
        if event.get('is_live') is False:
            try:
                deleted = await self.delete_announcement(config, event.get('started_at'))
            except (discord.HTTPException, ValueError):
                log.exception('Could not delete Kick announcement for %s', config['slug'])
                return web.Response(status=503)
            if not deleted:
                log.info('No matching Kick announcement to delete for %s', config['slug'])
            self.seen.add(message_id)
            return web.Response(status=204)
        log.info('Ignored Kick status event with missing is_live value for %s', config['slug'])
        self.seen.add(message_id)
        return web.Response(status=204)
