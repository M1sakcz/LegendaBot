import asyncio
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from music import Music, Track, normalise_link, media_url, configure_music
from bot import Legenda, Store, configure_commands


class Links(unittest.TestCase):
    def test_supported_sources(self):
        for link in ['https://music.youtube.com/watch?v=dQw4w9WgXcQ&list=anything',
                     'https://youtu.be/dQw4w9WgXcQ', 'https://www.youtube.com/shorts/dQw4w9WgXcQ']:
            kind, value = normalise_link(link)
            self.assertEqual(kind, 'youtube')
            self.assertEqual(value, 'https://www.youtube.com/watch?v=dQw4w9WgXcQ')
        self.assertEqual(normalise_link('https://soundcloud.com/artist/song')[0], 'soundcloud')
        self.assertEqual(normalise_link('https://open.spotify.com/intl-cs/track/1234567890123456789012?si=x')[0], 'spotify')

    def test_reject_local_and_unapproved_inputs(self):
        for link in ['file:///C:/Windows/a.mp3', 'https://127.0.0.1/a', 'https://youtube.com.evil.test/watch?v=dQw4w9WgXcQ',
                     'https://user:pass@youtube.com/watch?v=dQw4w9WgXcQ', 'https://youtube.com:1234/watch?v=dQw4w9WgXcQ',
                     'https://open.spotify.com/playlist/1234567890123456789012', 'https://youtube.com/playlist?list=a']:
            with self.subTest(link=link), self.assertRaises(ValueError):
                normalise_link(link)
        self.assertEqual(media_url('https://rr1.googlevideo.com/a?test=1'), 'https://rr1.googlevideo.com/a?test=1')
        for link in ['http://rr1.googlevideo.com/a', 'https://127.0.0.1/x', 'https://googlevideo.com.evil.test/x']:
            with self.assertRaises(ValueError):
                media_url(link)


class PlayerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.player = Music(SimpleNamespace(voice_clients=[]))
        self.player.root = Path(self.tmp.name)
        self.player.ffmpeg = 'ffmpeg-test'
        self.player.idle_seconds = .02

    async def asyncTearDown(self):
        await self.player.stop()
        self.tmp.cleanup()

    async def test_fifo_and_continue_after_failed_track(self):
        channel = SimpleNamespace(send=AsyncMock())
        voice = SimpleNamespace(is_connected=lambda: True, stop=MagicMock(), disconnect=AsyncMock())
        def play(source, after):
            asyncio.get_running_loop().call_soon(after, None)
        voice.play = MagicMock(side_effect=play)
        guild = SimpleNamespace(voice_client=voice)
        async def disconnect(**kwargs):
            guild.voice_client = None
        voice.disconnect.side_effect = disconnect
        for name in ['one', 'bad', 'two']:
            self.player.queue.put_nowait(Track('https://youtube.com/'+name, name, 1, channel))
        results = [{'title':'one', 'url':'https://rr1.googlevideo.com/one'}, ValueError('broken'),
                   {'title':'two', 'url':'https://rr1.googlevideo.com/two'}]
        source = MagicMock()
        with patch('music.extract', AsyncMock(side_effect=results)), patch('music.discord.FFmpegOpusAudio', return_value=source):
            await self.player.worker(guild)
        self.assertEqual(voice.play.call_count, 2)
        texts = [call.args[0] for call in channel.send.call_args_list]
        self.assertIn('one', texts[0])
        self.assertIn('nelze přehrát', texts[1])
        self.assertIn('two', texts[2])
        self.assertEqual(self.player.queue.qsize(), 0)
        self.assertIsNone(self.player.current)
        voice.disconnect.assert_awaited_once()

    async def test_cancel_stops_resolver_and_cleans_queued_files(self):
        file = self.player.root / 'owned.mp3'
        file.write_bytes(b'test')
        self.player.temporary.add(file)
        channel = SimpleNamespace(send=AsyncMock())
        self.player.queue.put_nowait(Track('', 'pending', 1, channel, 'file', file))
        self.player.queue.put_nowait(Track('url', 'other', 1, channel))
        voice = SimpleNamespace(is_connected=lambda: True, stop=MagicMock(), disconnect=AsyncMock())
        guild = SimpleNamespace(voice_client=voice)
        voice.play = MagicMock()
        with patch('music.discord.FFmpegOpusAudio', return_value=MagicMock()):
            self.player.task = asyncio.create_task(self.player.worker(guild))
            await asyncio.sleep(.01)
            await self.player.stop()
        self.assertFalse(file.exists())
        self.assertTrue(self.player.queue.empty())
        self.assertIsNone(self.player.current)

    async def test_same_voice_channel_required(self):
        import discord
        current = MagicMock(spec=discord.VoiceChannel)
        current.id = 123
        interaction = SimpleNamespace(guild_id=1, user=SimpleNamespace(voice=SimpleNamespace(channel=current)),
            guild=SimpleNamespace(voice_client=SimpleNamespace(channel=SimpleNamespace(id=456))))
        self.player.bot.guild_id = 1
        with self.assertRaisesRegex(ValueError, 'stejného'):
            self.player.voice_channel(interaction)

    async def test_registration_and_voice_intent(self):
        store = Store(Path(self.tmp.name) / 'test.db')
        bot = Legenda(1, store)
        try:
            configure_commands(bot)
            configure_music(bot)
            names = {command.name for command in bot.tree.get_commands()}
            self.assertTrue({'play','playfile','pause','resume','skip','stop','queue'} <= names)
            self.assertTrue(bot.intents.voice_states)
            self.assertTrue(callable(bot.on_voice_state_update))
        finally:
            await bot.close()
            store.db.close()


if __name__ == '__main__':
    unittest.main()
