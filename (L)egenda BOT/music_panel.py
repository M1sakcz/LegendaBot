"""Discord-native panel: one embed, three controls, ten-second updates."""
import asyncio
import json
from pathlib import Path
from urllib.parse import urlsplit

import discord


def timestamp(seconds):
    if seconds is None:
        return '—'
    total = max(0, int(seconds))
    return f'{total // 3600}:{total // 60 % 60:02}:{total % 60:02}' if total >= 3600 else f'{total // 60}:{total % 60:02}'


class CountedAudio(discord.AudioSource):
    """Discord sends 20ms audio frames; pausing stops reads and freezes time."""
    def __init__(self, source):
        self.source = source
        self.frames = 0

    def read(self):
        data = self.source.read()
        if data:
            self.frames += 1
        return data

    def is_opus(self):
        return self.source.is_opus()

    def cleanup(self):
        self.source.cleanup()

    @property
    def elapsed(self):
        return self.frames * .02


async def file_metadata(path, ffmpeg):
    probe = Path(ffmpeg).with_name('ffprobe.exe' if str(ffmpeg).lower().endswith('.exe') else 'ffprobe')
    if not probe.is_file():
        return {}
    formats = {'.mp3': 'mp3', '.wav': 'wav', '.flac': 'flac', '.ogg': 'ogg', '.m4a': 'mov', '.aac': 'aac', '.opus': 'ogg'}
    process = await asyncio.create_subprocess_exec(str(probe), '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-f', formats[path.suffix.lower()],
        '-show_entries', 'format=duration:format_tags=artist,title', '-of', 'json', str(path),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        output, _ = await asyncio.wait_for(process.communicate(), 8)
        if process.returncode or len(output) > 256 * 1024:
            return {}
        data = json.loads(output).get('format', {})
        tags = {key.lower(): value for key, value in data.get('tags', {}).items()}
        duration = float(data.get('duration', 0))
        return {'duration': duration if 0 < duration <= 7200 else None,
                'title': str(tags.get('title', ''))[:200], 'artist': str(tags.get('artist', ''))[:200]}
    except (ValueError, asyncio.TimeoutError):
        return {}
    finally:
        if process.returncode is None:
            process.kill()
        await process.wait()


class PanelView(discord.ui.View):
    def __init__(self, panel, paused=False, active=True):
        super().__init__(timeout=None)
        self.panel = panel
        for action, label, emoji, style in [('previous', 'Předchozí', '⏮', discord.ButtonStyle.secondary),
                ('toggle', 'Pokračovat' if paused else 'Pauza', '▶' if paused else '⏸', discord.ButtonStyle.success),
                ('skip', 'Další', '⏭', discord.ButtonStyle.secondary)]:
            button = discord.ui.Button(label=label, emoji=emoji, style=style,
                custom_id='legenda:music:' + action, disabled=not active or (action == 'previous' and not panel.music.history))
            async def callback(interaction, chosen=action):
                try:
                    # Acknowledge a component update silently; only errors need
                    # a separate ephemeral message.
                    await interaction.response.defer(thinking=False)
                    panel.music.voice_channel(interaction)
                    # Old panels must never control an unrelated new playback panel.
                    if not panel.message or interaction.message.id != panel.message.id:
                        raise ValueError('Tento panel už není aktivní. Použij /music.')
                    await panel.music.action(interaction, chosen)
                except (ValueError, discord.HTTPException) as exc:
                    text = str(exc) if isinstance(exc, ValueError) else 'Akci se nepodařilo provést. Zkus /music.'
                    if interaction.response.is_done():
                        await interaction.followup.send(text, ephemeral=True)
                    else:
                        await interaction.response.send_message(text, ephemeral=True)
            button.callback = callback
            self.add_item(button)

    def refresh_controls(self, paused, active):
        for button in self.children:
            action = button.custom_id.rsplit(':', 1)[-1]
            button.disabled = not active or (action == 'previous' and not self.panel.music.history)
            if action == 'toggle':
                button.label = 'Pokračovat' if paused else 'Pauza'
                button.emoji = '▶' if paused else '⏸'


class MusicPanel:
    def __init__(self, music):
        self.music = music
        self.message = None
        self.channel = None
        self.view = None
        self.lock = asyncio.Lock()
        self.task = None
        self.notice = ''
        store = getattr(music.bot, 'store', None)
        self.db = store.db if store else None
        if self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS music_panel(id INTEGER PRIMARY KEY CHECK(id=1), channel INTEGER, message INTEGER)')
            self.db.commit()

    def embed(self):
        music, track = self.music, self.music.current
        guild = music.bot.get_guild(music.bot.guild_id) if hasattr(music.bot, 'get_guild') else None
        voice = guild.voice_client if guild else None
        playing = music.audio is not None and track is not None
        paused = bool(voice and voice.is_paused())
        embed = discord.Embed(color=0xc4f86a)
        embed.set_author(name='(L)egenda · HUDEBNÍ PANEL')
        if not track:
            embed.title = 'Momentálně nic nehraje'
            embed.description = 'Přidej skladbu přes `/play` nebo `/playfile`.'
        else:
            embed.title = track.title[:200]
            artist = discord.utils.escape_markdown(track.artist or ('Hudební soubor' if track.local else 'Interpret není uveden'))
            state = 'POZASTAVENO' if paused else 'PRÁVĚ HRAJE' if playing else 'NAČÍTÁM SKLADBU'
            embed.description = f'**{state}**\n{artist}'
            if track.thumbnail and urlsplit(track.thumbnail).scheme == 'https':
                embed.set_thumbnail(url=track.thumbnail)
            duration = track.duration
            elapsed = music.audio.elapsed if music.audio else 0
            if duration:
                elapsed = min(elapsed, duration)
            embed.add_field(name='Délka', value=timestamp(duration))
            embed.add_field(name='Zdroj zvuku', value='Hudební soubor' if track.local else 'SoundCloud' if track.kind == 'soundcloud' else 'YouTube')
            embed.add_field(name='Přidal', value=f'<@{track.user}>')
            if playing:
                if duration:
                    position = min(15, int(elapsed / duration * 15))
                    bar = '━' * position + '●' + '━' * (15 - position)
                else:
                    bar = '━━━ ● ━━━'
                embed.add_field(name='Průběh', value=f'`{timestamp(elapsed)}  {bar}  {timestamp(duration)}`', inline=False)
            if track.kind == 'spotify':
                embed.add_field(name='Spotify odkaz', value='Přehrává se vyhledaná verze z YouTube.', inline=False)
        if self.notice:
            embed.add_field(name='Informace', value=self.notice[:300], inline=False)
        channel_name = getattr(getattr(voice, 'channel', None), 'name', 'Odpojeno')
        embed.set_footer(text=f'Ve frontě: {music.queue.qsize()} skladeb · Hlasový kanál: {channel_name} · obnova 10 s')
        return embed, paused, playing

    async def update(self, channel=None, create=False):
        async with self.lock:
            if self.message is None and self.db:
                row = self.db.execute('SELECT channel,message FROM music_panel WHERE id=1').fetchone()
                if row:
                    try:
                        cached = self.music.bot.get_channel(row[0]) or await self.music.bot.fetch_channel(row[0])
                        self.message = await cached.fetch_message(row[1])
                    except discord.HTTPException:
                        pass
            embed, paused, playing = self.embed()
            # Keep the same registered View across edits. Stopping an old View
            # after registering a replacement removes the replacement's handlers
            # too, because Discord dispatch keys use the same message/custom IDs.
            view = self.view if self.view and not self.view.is_finished() else PanelView(self, paused, playing)
            view.refresh_controls(paused, playing)
            try:
                if self.message:
                    try:
                        await self.message.edit(content=None, embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
                    except discord.NotFound:
                        self.message = None
                        view.stop()
                        view = PanelView(self, paused, playing)
                if self.message is None:
                    if not create:
                        view.stop()
                        return None
                    target = channel or self.channel
                    if target is None:
                        view.stop()
                        return None
                    self.message = await target.send(embed=embed, view=view, allowed_mentions=discord.AllowedMentions.none())
                    self.channel = target
                    if self.db:
                        self.db.execute('INSERT OR REPLACE INTO music_panel VALUES(1,?,?)', (target.id, self.message.id))
                        self.db.commit()
                if self.view and self.view is not view:
                    self.view.stop()
                self.view = view
                return self.message
            except discord.HTTPException:
                if view is not self.view:
                    view.stop()
                return None

    async def start(self, channel):
        self.channel = channel
        self.notice = ''
        await self.update(channel, create=True)
        if not self.task or self.task.done():
            self.task = asyncio.create_task(self.ticker(), name='legenda-music-panel')

    async def relocate(self, channel):
        """Publish the requested panel, then retire the old one under the edit lock."""
        async with self.lock:
            old = self.message
            if old is None and self.db:
                row = self.db.execute('SELECT channel,message FROM music_panel WHERE id=1').fetchone()
                if row:
                    try:
                        previous_channel = self.music.bot.get_channel(row[0]) or await self.music.bot.fetch_channel(row[0])
                        old = await previous_channel.fetch_message(row[1])
                    except discord.NotFound:
                        old = None
                    except discord.HTTPException:
                        raise ValueError('Původní panel není dostupný. Ověř přístup bota do původního kanálu; nový panel zatím nevytvářím.')
            embed, paused, playing = self.embed()
            new_view = PanelView(self, paused, playing)
            try:
                new = await channel.send(embed=embed, view=new_view, allowed_mentions=discord.AllowedMentions.none())
            except discord.HTTPException:
                new_view.stop()
                raise ValueError('Panel nelze poslat. Bot potřebuje v tomto kanálu odesílat zprávy a vkládat embedy.')
            try:
                if old is not None:
                    try:
                        await old.delete()
                    except discord.NotFound:
                        pass
            except discord.HTTPException:
                new_view.stop()
                try:
                    await new.delete()
                except discord.HTTPException:
                    try:
                        await new.edit(view=None)
                    except discord.HTTPException:
                        pass
                raise ValueError('Původní panel se nepodařilo smazat. Zůstává původní ovládání; ověř oprávnění v jeho kanálu.')
            if self.view:
                self.view.stop()
            self.message, self.channel, self.view = new, channel, new_view
            if self.db:
                self.db.execute('INSERT OR REPLACE INTO music_panel VALUES(1,?,?)', (channel.id, new.id))
                self.db.commit()
            return new

    async def ticker(self):
        while True:
            await asyncio.sleep(10)
            if not self.music.current:
                continue
            await self.update()

    async def close(self):
        if self.task and not self.task.done():
            self.task.cancel()
            try:
                await self.task
            except asyncio.CancelledError:
                pass
        if self.view:
            self.view.stop()
