import asyncio
import tempfile
import unittest
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer
from bot import Legenda, Store, configure_commands


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent)
        self.path = Path(self.tmp.name) / 'test.sqlite3'
        self.store = Store(self.path)
        self.bot = Legenda(12345, self.store)
        self.bot.announce = AsyncMock()
        configure_commands(self.bot)

    async def asyncTearDown(self):
        await self.bot.close()
        self.store.db.close()
        self.tmp.cleanup()

    async def test_restart_preserves_entries_and_audit(self):
        self.store.db.execute('INSERT INTO giveaways(id,channel,message,prize,ends,count) VALUES(1,2,3,?,0,2)', ('Nitro',))
        for user in [10, 20, 30]:
            self.store.db.execute('INSERT OR IGNORE INTO entries VALUES(1,?)', (user,))
        self.store.db.execute('INSERT OR IGNORE INTO entries VALUES(1,10)')
        self.store.db.commit()
        self.store.db.close()
        self.store = Store(self.path)
        self.bot.store = self.store
        await self.bot.finish(1, SimpleNamespace(id=99))
        import json
        result = json.loads(self.store.get(1)['winners'])
        self.assertEqual(len(set(result)), 2)
        self.assertTrue(set(result) <= {10, 20, 30})
        event = self.store.db.execute('SELECT * FROM audit').fetchone()
        self.assertEqual(event['actor_id'], '99')
        self.assertEqual(event['action'], 'giveaway.end')
        with self.assertRaises(ValueError):
            await self.bot.finish(1)
        await self.bot.finish(1, reroll=True)
        self.assertEqual(self.bot.announce.await_count, 2)

    async def test_only_configured_guild(self):
        self.assertTrue(await self.bot.tree.interaction_check(SimpleNamespace(guild_id=12345)))
        self.assertFalse(await self.bot.tree.interaction_check(SimpleNamespace(guild_id=67890)))
        commands = {command.name: command for command in self.bot.tree.get_commands()}
        self.assertEqual(set(commands), {'stav', 'giveaway', 'ukoncit', 'losovat', 'historie'})
        for name in ['giveaway', 'ukoncit', 'losovat', 'historie']:
            self.assertTrue(commands[name].checks)
            self.assertTrue(commands[name].default_permissions.manage_guild)

    async def test_api_requires_secret(self):
        secret = 'test-secret-' * 4
        with patch.dict(os.environ, {'STATUS_SECRET': secret, 'PORT': '0', 'PUBLIC_URL': ''}):
            await self.bot.start_api()
        async with TestClient(TestServer(self.bot.runner.app)) as client:
            response = await client.get('/api/history')
            self.assertEqual(response.status, 401)
            response = await client.get('/api/history', headers={'Authorization': 'Bearer wrong'})
            self.assertEqual(response.status, 401)
            response = await client.get('/api/history', headers={'Authorization': 'Bearer ' + secret})
            self.assertEqual(response.status, 200)
            self.assertEqual(await response.json(), [])
            self.assertEqual(response.headers['Cache-Control'], 'no-store')


if __name__ == '__main__':
    unittest.main()
