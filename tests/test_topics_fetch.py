"""Тест получения тем форума: проверяет, что offset_date передаётся числом."""

import asyncio
import unittest
from types import SimpleNamespace

from pyrogram import enums, raw

from tg_export import fetch_topics


class FakeClient:
    def __init__(self):
        self.calls = []

    async def resolve_peer(self, chat_id):
        return raw.types.InputPeerChannel(channel_id=1, access_hash=2)

    async def invoke(self, query):
        self.calls.append(query)
        if len(self.calls) == 1:
            return SimpleNamespace(
                topics=[
                    SimpleNamespace(id=5, title="Новости", top_message=5, date=1700000000),
                    SimpleNamespace(id=6, title="Обсуждения", top_message=6, date=1700000100),
                ]
            )
        return SimpleNamespace(topics=[])


class FetchTopicsTests(unittest.TestCase):
    def test_topics_and_integer_offset_date(self):
        client = FakeClient()
        entity = SimpleNamespace(id=-1001, type=enums.ChatType.SUPERGROUP)
        topics = asyncio.run(fetch_topics(client, entity))
        self.assertEqual(topics, {5: "Новости", 6: "Обсуждения"})
        self.assertGreaterEqual(len(client.calls), 1)
        first = client.calls[0]
        self.assertEqual(first.offset_date, 0)
        self.assertIsInstance(first.offset_date, int)

    def test_non_channel_returns_empty(self):
        class Plain:
            async def resolve_peer(self, chat_id):
                return raw.types.InputPeerChat(chat_id=1)

        topics = asyncio.run(fetch_topics(Plain(), SimpleNamespace(id=1, type=enums.ChatType.GROUP)))
        self.assertEqual(topics, {})


if __name__ == "__main__":
    unittest.main()
