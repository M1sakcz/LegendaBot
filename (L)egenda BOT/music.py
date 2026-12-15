"""Single-server voice queue. Spotify links resolve metadata, never Spotify audio."""
import asyncio
from dataclasses import dataclass, replace
import json
import logging
import os
from pathlib import Path
import re
import secrets
import shutil
import sys
from urllib.parse import parse_qs, urlencode, urlsplit

import aiohttp
import discord
from discord import app_commands
from music_panel import MusicPanel, CountedAudio, file_metadata

log = logging.getLogger('legenda.music')
MAX_FILE = 25 * 1024 * 1024
EXTENSIONS = {'.mp3', '.wav', '.flac', '.ogg', '.m4a', '.aac', '.opus'}


def normalise_link(value):
    try:
        parts = urlsplit(value.strip())
        if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
            raise ValueError()
    except ValueError:
        raise ValueError('Použij platný HTTPS odkaz na skladbu.')
    host = (parts.hostname or '').lower()
    if host in ('youtube.com', 'www.youtube.com', 'music.youtube.com', 'm.youtube.com', 'youtu.be'):
        video = parts.path.strip('/') if host == 'youtu.be' else parse_qs(parts.query).get('v', [''])[0]
        if not video and parts.path.startswith('/shorts/'):
            video = parts.path.split('/')[2]
        if not re.fullmatch(r'[A-Za-z0-9_-]{11}', video):
            raise ValueError('Zadej odkaz na konkrétní video nebo skladbu, ne na playlist.')
        return 'youtube', 'https://www.youtube.com/watch?' + urlencode({'v': video})
    if host in ('soundcloud.com', 'www.soundcloud.com'):
        segments = parts.path.strip('/').split('/')
        if len(segments) != 2 or segments[1] in ('sets', 'tracks', 'likes', 'albums'):
            raise ValueError('Zadej SoundCloud odkaz na jednu skladbu.')
        return 'soundcloud', 'https://soundcloud.com/' + '/'.join(segments)
    if host == 'open.spotify.com':
        segments = parts.path.strip('/').split('/')
        if segments and segments[0].startswith('intl-'):
            segments = segments[1:]
        if len(segments) != 2 or segments[0] != 'track' or not re.fullmatch(r'[A-Za-z0-9]{22}', segments[1]):
            raise ValueError('Zatím podporuji Spotify odkazy na jednotlivé skladby, ne alba a playlisty.')
        return 'spotify', 'https://open.spotify.com/track/' + segments[1]
    raise ValueError('Podporuji YouTube, YouTube Music, SoundCloud a Spotify skladby. Soubor přilož přes /playfile.')


def media_url(value):
    parts = urlsplit(value)
    host = (parts.hostname or '').lower()
    if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
        raise ValueError('Zdroj neposkytl podporovaný zvukový odkaz.')
    if not any(host == suffix or host.endswith('.' + suffix) for suffix in ('googlevideo.com', 'sndcdn.com', 'soundcloud.com')):
        raise ValueError('Zdroj poskytl nepodporovaný zvukový server.')
    return value


async def extract(query):
    """Bounded child process, killable on stop/timeout; no shell or user options."""
    process = await asyncio.create_subprocess_exec(
        sys.executable, '-m', 'yt_dlp', '--ignore-config', '--no-playlist', '--no-warnings',
        '--skip-download', '--dump-json', '--format', 'bestaudio/best',
        '--socket-timeout', '15', '--retries', '1', '--', query,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
        limit=1024 * 1024)
    try:
        line = await asyncio.wait_for(process.stdout.readline(), timeout=75)
        if len(line) > 1024 * 1024:
            raise ValueError('Příliš velká odpověď zdroje.')
        await asyncio.wait_for(process.wait(), timeout=10)
        if process.returncode or not line:
            raise ValueError('Skladbu se nepodařilo načíst. Může být nedostupná, omezená nebo zdroj změnil přístup.')
        data = json.loads(line)
        if data.get('entries'):
            data = next((entry for entry in data['entries'] if entry), None)
        if not data or data.get('is_live'):
            raise ValueError('Živé přenosy zatím nepodporuji.')
        if (data.get('duration') or 0) > 7200:
            raise ValueError('Jedna skladba může mít nejvýše dvě hodiny.')
        data['url'] = media_url(data.get('url', ''))
        return data
    except (asyncio.TimeoutError, json.JSONDecodeError, asyncio.LimitOverrunError):
        raise ValueError('Načtení skladby se nepodařilo dokončit. Zkus jiný odkaz.')
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


@dataclass
class Track:
    source: str
    title: str
    user: int
    channel: object
    kind: str = 'youtube'
    local: Path | None = None
    cancelled: bool = False
    duration: float | None = None
    artist: str = ''
    thumbnail: str = ''
    requeued: bool = False


class Music:
    def __init__(self, bot):
        self.bot = bot
        self.queue = asyncio.Queue(maxsize=50)
        self.task = None
        self.current = None
        self.control = asyncio.Lock()
        self.ffmpeg = os.getenv('FFMPEG_PATH') or shutil.which('ffmpeg')
        self.root = Path(__file__).resolve().parent / 'data' / 'music-cache'
        self.root.mkdir(parents=True, exist_ok=True)
        self.temporary = set()
        self.idle_seconds = 180
        self.history = []
        self.audio = None
        self.stopping = False
        self.panel = MusicPanel(self)

    async def say(self, channel, text):
        try:
            await channel.send(text, allowed_mentions=discord.AllowedMentions.none())
        except discord.HTTPException:
            pass

    def voice_channel(self, interaction):
        if interaction.guild_id != self.bot.guild_id:
            raise ValueError('Hudba je dostupná jen na Legendách.')
        voice = getattr(interaction.user, 'voice', None)
        channel = voice.channel if voice else None
        if not isinstance(channel, discord.VoiceChannel):
            raise ValueError('Nejprve se připoj do běžného hlasového kanálu.')
        client = interaction.guild.voice_client
        if client and client.channel.id != channel.id:
            raise ValueError('Připoj se do stejného hlasového kanálu jako (L)egenda.')
        permissions = channel.permissions_for(interaction.guild.me)
        if not permissions.connect or not permissions.speak:
            raise ValueError('V tomto hlasovém kanálu potřebuji oprávnění Připojit a Mluvit.')
        return channel

    async def connect(self, interaction):
        channel = self.voice_channel(interaction)
        if not self.ffmpeg:
            raise ValueError('Na PC bota chybí FFmpeg. Správce musí postupovat podle NAVOD-HUDBA.md.')
        if not interaction.guild.voice_client:
            try:
                await channel.connect(timeout=25, reconnect=True)
            except (discord.ClientException, RuntimeError, asyncio.TimeoutError):
                raise ValueError('Hlasové připojení selhalo. Ověř instalaci discord.py[voice] a oprávnění bota.')
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.worker(interaction.guild), name='legenda-music')

    async def enqueue(self, interaction, track):
        async with self.control:
            if self.queue.full():
                raise ValueError('Fronta je plná (nejvýše 50 čekajících skladeb).')
            await self.connect(interaction)
            self.queue.put_nowait(track)
            position = self.queue.qsize()
        if self.panel.message:
            await self.panel.update()
        return position

    def release_unused(self, path):
        references = self.history + list(self.queue._queue)
        if self.current:
            references.append(self.current)
        if path and not any(track.local == path for track in references):
            self.remove_file(path)

    def prepend(self, track):
        self.queue.put_nowait(track)
        self.queue._queue.rotate(1)

    async def action(self, interaction, action):
        self.voice_channel(interaction)
        async with self.control:
            voice = interaction.guild.voice_client
            if not voice or not self.current:
                raise ValueError('Momentálně nic nehraje. Přidej skladbu přes /play nebo /playfile.')
            if self.current.cancelled:
                raise ValueError('Už přecházím na další skladbu. Chvilku počkej.')
            if action in ('pause', 'resume', 'toggle'):
                resume = action == 'resume' or (action == 'toggle' and voice.is_paused())
                if resume:
                    if not voice.is_paused():
                        raise ValueError('Přehrávání není pozastavené.')
                    voice.resume()
                else:
                    if not voice.is_playing():
                        raise ValueError('Skladba se ještě načítá nebo už je pozastavená.')
                    voice.pause()
            elif action == 'skip':
                self.current.cancelled = True
                voice.stop()
            elif action == 'previous':
                if not self.history:
                    raise ValueError('Zatím není žádná předchozí skladba.')
                if self.queue.qsize() > self.queue.maxsize - 2:
                    raise ValueError('Ve frontě nejsou dvě volná místa pro návrat na předchozí skladbu.')
                previous = self.history.pop()
                self.prepend(replace(self.current, cancelled=False, requeued=False))
                self.prepend(replace(previous, cancelled=False, requeued=False))
                self.current.requeued = True
                self.current.cancelled = True
                voice.stop()
        await self.panel.update()

    def remove_file(self, path):
        if path is not None and path in self.temporary and path.parent.resolve() == self.root.resolve():
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            self.temporary.discard(path)

    async def worker(self, guild):
        try:
            while guild.voice_client and guild.voice_client.is_connected():
                try:
                    track = await asyncio.wait_for(self.queue.get(), self.idle_seconds)
                except asyncio.TimeoutError:
                    async with self.control:
                        if not self.queue.empty():
                            continue
                        if guild.voice_client:
                            await guild.voice_client.disconnect(force=True)
                        break
                self.current = track
                source = None
                started = False
                try:
                    if track.local:
                        metadata = await file_metadata(track.local, self.ffmpeg)
                        track.duration = metadata.get('duration')
                        track.artist = metadata.get('artist', '')
                        track.title = metadata.get('title') or track.title
                        stream = str(track.local)
                        formats = {'.mp3': 'mp3', '.wav': 'wav', '.flac': 'flac', '.ogg': 'ogg',
                                   '.m4a': 'mov', '.aac': 'aac', '.opus': 'ogg'}
                        # Force an audio demuxer: an uploaded playlist disguised as
                        # an MP3 must never make FFmpeg open other local resources.
                        before = '-nostdin -protocol_whitelist file,pipe -f ' + formats[track.local.suffix.lower()]
                    else:
                        data = await extract(track.source)
                        stream = data['url']
                        track.title = data.get('title', track.title)[:200]
                        duration = data.get('duration')
                        track.duration = float(duration) if isinstance(duration, (int, float)) and duration > 0 else None
                        track.artist = str(data.get('artist') or data.get('creator') or data.get('uploader') or '')[:200]
                        track.thumbnail = str(data.get('thumbnail') or '')
                        before = '-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5 -rw_timeout 15000000 -protocol_whitelist https,http,tls,tcp,crypto'
                    if track.cancelled:
                        continue
                    voice = guild.voice_client
                    if not voice or not voice.is_connected():
                        break
                    source = discord.FFmpegOpusAudio(stream, executable=self.ffmpeg, codec='libopus',
                        before_options=before, options='-vn -sn -dn -t 7200 -b:a 128k -loglevel error', stderr=None)
                    done = asyncio.Event()
                    loop = asyncio.get_running_loop()
                    errors = []
                    def after(error, finished=done, failures=errors):
                        if error:
                            failures.append(error)
                        loop.call_soon_threadsafe(finished.set)
                    self.audio = CountedAudio(source)
                    voice.play(self.audio, after=after)
                    started = True
                    await self.panel.start(track.channel)
                    while not done.is_set():
                        try:
                            await asyncio.wait_for(done.wait(), 5)
                        except asyncio.TimeoutError:
                            if not guild.voice_client or not guild.voice_client.is_connected():
                                break
                    if errors:
                        self.panel.notice = 'Přehrávání se přerušilo. Pokračuji další skladbou.'
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log.warning('Music track failed (%s).', type(exc).__name__)
                    self.panel.notice = 'Tuto skladbu nelze přehrát. Zkus jiný odkaz nebo soubor; pokračuji další skladbou.'
                    if not self.panel.message:
                        await self.say(track.channel, self.panel.notice)
                finally:
                    if guild.voice_client:
                        guild.voice_client.stop()
                    if source:
                        source.cleanup()
                    self.audio = None
                    if started and not track.requeued and not self.stopping:
                        self.history.append(replace(track, cancelled=False, requeued=False))
                        if len(self.history) > 10:
                            evicted = self.history.pop(0)
                            self.release_unused(evicted.local)
                    self.current = None
                    self.release_unused(track.local)
                    self.queue.task_done()
                    await self.panel.update()
        finally:
            while not self.queue.empty():
                track = self.queue.get_nowait()
                self.remove_file(track.local)
                self.queue.task_done()
            old_history, self.history = self.history, []
            for track in old_history:
                self.release_unused(track.local)
            if guild.voice_client:
                await guild.voice_client.disconnect(force=True)
            await self.panel.update()
            await self.panel.close()

    async def stop(self):
        async with self.control:
            self.stopping = True
            if self.task and not self.task.done():
                self.task.cancel()
                try:
                    await self.task
                except asyncio.CancelledError:
                    pass
            while not self.queue.empty():
                track = self.queue.get_nowait()
                self.remove_file(track.local)
                self.queue.task_done()
            for voice in list(self.bot.voice_clients):
                await voice.disconnect(force=True)
            old_history, self.history = self.history, []
            for track in old_history:
                self.release_unused(track.local)
            self.stopping = False
        await self.panel.update()
        await self.panel.close()

    async def attachment(self, attachment):
        suffix = Path(attachment.filename).suffix.lower()
        if suffix not in EXTENSIONS or attachment.size > MAX_FILE or attachment.size <= 0:
            raise ValueError('Přilož MP3, WAV, FLAC, OGG, M4A, AAC nebo OPUS do 25 MiB.')
        parts = urlsplit(attachment.url)
        if parts.scheme != 'https' or parts.hostname not in ('cdn.discordapp.com', 'media.discordapp.net'):
            raise ValueError('Použij přílohu nahranou přímo na Discord.')
        path = self.root / (secrets.token_hex(16) + suffix)
        self.temporary.add(path)
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
                async with http.get(attachment.url, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError('Příloha už není dostupná. Nahraj ji znovu.')
                    size = 0
                    with path.open('xb') as file:
                        async for chunk in response.content.iter_chunked(64 * 1024):
                            size += len(chunk)
                            if size > MAX_FILE:
                                raise ValueError('Soubor překročil limit 25 MiB.')
                            file.write(chunk)
                    if not size:
                        raise ValueError('Soubor je prázdný.')
            return path
        except BaseException:
            self.remove_file(path)
            raise


def configure_music(bot):
    music = bot.music = Music(bot)

    @bot.tree.command(name='play', description='Přehraje odkaz z YouTube, YT Music, SoundCloudu nebo Spotify.')
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 15, key=lambda i: i.user.id)
    async def play(interaction: discord.Interaction, odkaz: str):
        music.voice_channel(interaction)
        kind, link = normalise_link(odkaz)
        await interaction.response.defer(ephemeral=True)
        query = link
        title = link
        if kind == 'spotify':
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as http:
                async with http.get('https://open.spotify.com/oembed', params={'url': link}, allow_redirects=False) as response:
                    if response.status != 200:
                        raise ValueError('Spotify skladbu se nepodařilo identifikovat. Použij přímo YouTube odkaz.')
                    data = await response.json()
                    title = data.get('title', '')
                    if not isinstance(title, str) or not title.strip():
                        raise ValueError('Spotify neposkytlo název skladby.')
                    query = 'ytsearch1:' + title[:200] + ' audio'
        position = await music.enqueue(interaction, Track(query, title, interaction.user.id, interaction.channel, kind))
        await interaction.followup.send(f'Přidáno do fronty (pozice {position}).' +
            (' Spotify zvuk nepřehrávám; hledám odpovídající verzi na YouTube, která se může lišit.' if kind == 'spotify' else ''), ephemeral=True)

    @bot.tree.command(name='playfile', description='Přehraje hudební soubor přiložený na Discord (do 25 MiB).')
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 20, key=lambda i: i.user.id)
    async def playfile(interaction: discord.Interaction, soubor: discord.Attachment):
        music.voice_channel(interaction)
        await interaction.response.defer(ephemeral=True)
        path = await music.attachment(soubor)
        try:
            position = await music.enqueue(interaction, Track('', soubor.filename[:200], interaction.user.id, interaction.channel, 'file', path))
        except BaseException:
            music.remove_file(path)
            raise
        await interaction.followup.send(f'Soubor přidán do fronty (pozice {position}).', ephemeral=True)

    async def control(interaction, action):
        music.voice_channel(interaction)
        voice = interaction.guild.voice_client
        if not voice:
            raise ValueError('Teď nejsem připojený k hlasovému kanálu.')
        await interaction.response.defer(ephemeral=True)
        if action == 'stop':
            await music.stop()
        else:
            await music.action(interaction, action)
        await interaction.followup.send({'pause':'Pozastaveno.', 'resume':'Pokračuji.', 'skip':'Přeskakuji skladbu.', 'stop':'Přehrávání ukončeno, fronta vyprázdněna.'}[action], ephemeral=True)

    @bot.tree.command(name='pause', description='Pozastaví hudbu.')
    @app_commands.guild_only()
    async def pause(i: discord.Interaction):
        await control(i, 'pause')

    @bot.tree.command(name='resume', description='Pokračuje v přehrávání.')
    @app_commands.guild_only()
    async def resume(i: discord.Interaction):
        await control(i, 'resume')

    @bot.tree.command(name='skip', description='Přeskočí aktuální skladbu.')
    @app_commands.guild_only()
    async def skip(i: discord.Interaction):
        await control(i, 'skip')

    @bot.tree.command(name='stop', description='Zastaví hudbu, vyčistí frontu a odpojí bota.')
    @app_commands.guild_only()
    async def stop(i: discord.Interaction):
        await control(i, 'stop')

    @bot.tree.command(name='queue', description='Zobrazí aktuální skladbu a hudební frontu.')
    @app_commands.guild_only()
    async def queue(i: discord.Interaction):
        music.voice_channel(i)
        title = discord.utils.escape_markdown(music.current.title[:150]) if music.current else 'Nic nehraje'
        waiting = list(music.queue._queue)
        lines = [f'{index}. {discord.utils.escape_markdown(track.title[:100])}' for index, track in enumerate(waiting[:10], 1)]
        await i.response.send_message('**Teď:** ' + title + '\n' + ('\n'.join(lines) or 'Fronta je prázdná.') +
                                      (f'\n… a dalších {len(waiting)-10} skladeb.' if len(waiting)>10 else ''), ephemeral=True)

    @bot.tree.command(name='music', description='Zobrazí nový hudební panel a smaže původní.')
    @app_commands.guild_only()
    @app_commands.checks.cooldown(2, 10, key=lambda i: i.user.id)
    async def music_command(i: discord.Interaction):
        if i.guild_id != bot.guild_id:
            raise ValueError('Hudební panel je pouze pro Legendy.')
        await i.response.defer(ephemeral=True, thinking=True)
        await music.panel.relocate(i.channel)
        try:
            await i.delete_original_response()
        except discord.NotFound:
            pass

    async def on_voice_state_update(member, before, after):
        if member.guild.id != bot.guild_id:
            return
        voice = member.guild.voice_client
        if voice and not any(not user.bot for user in voice.channel.members):
            await music.stop()
    bot.on_voice_state_update = on_voice_state_update
