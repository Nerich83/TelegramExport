"""Тест формирования записи экспорта (без сетевых вызовов)."""

import datetime as dt
import unittest
from types import SimpleNamespace

from pyrogram import enums

from tg_export import build_record


class BuildRecordTests(unittest.TestCase):
    def make_message(self, **overrides):
        base = dict(
            id=10,
            text="Привет",
            caption=None,
            media=None,
            service=None,
            from_user=None,
            sender_chat=None,
            author_signature=None,
            forward_from_chat=None,
            forward_from=None,
            forward_sender_name=None,
            document=None,
            photo=None,
            audio=None,
            video=None,
            voice=None,
            animation=None,
            video_note=None,
            sticker=None,
            views=7,
            date=dt.datetime(2025, 6, 1, 10, 0, tzinfo=dt.timezone.utc),
            edit_date=None,
            reply_to_message_id=None,
            empty=False,
        )
        base.update(overrides)
        return SimpleNamespace(**base)

    def setUp(self):
        self.chat = SimpleNamespace(
            id=-1001, username="chan", title="Канал", type=enums.ChatType.CHANNEL
        )

    def test_basic_record(self):
        record = build_record(
            self.make_message(),
            self.chat,
            chat_title="Канал",
            chat_username="chan",
            topic_id=5,
            topics={5: "Новости"},
            include_service=False,
        )
        self.assertEqual(record["text"], "Привет")
        self.assertEqual(record["topic_id"], 5)
        self.assertEqual(record["topic_title"], "Новости")
        self.assertEqual(record["link"], "https://t.me/chan/10")
        self.assertEqual(record["date"], "2025-06-01T10:00:00+00:00")
        self.assertEqual(record["views"], 7)
        self.assertIsNone(record["media"])

    def test_caption_and_document(self):
        document = SimpleNamespace(file_name="doc.pdf", file_size=42, mime_type="application/pdf")
        message = self.make_message(
            text=None,
            caption="Подпись",
            document=document,
            media=SimpleNamespace(value="document"),
        )
        record = build_record(
            message,
            self.chat,
            chat_title="Канал",
            chat_username="chan",
            topic_id=None,
            topics={},
            include_service=False,
        )
        self.assertEqual(record["text"], "Подпись")
        self.assertEqual(record["file_name"], "doc.pdf")
        self.assertEqual(record["file_size"], 42)
        self.assertEqual(record["file_mime"], "application/pdf")
        self.assertEqual(record["media"], "document")

    def test_forward_metadata(self):
        message = self.make_message(
            forward_from_chat=SimpleNamespace(title="Источник", username="source")
        )
        record = build_record(
            message,
            self.chat,
            chat_title="Канал",
            chat_username="chan",
            topic_id=None,
            topics={},
            include_service=False,
        )
        self.assertEqual(record["forward_from"], "Источник")
        self.assertEqual(record["forward_username"], "source")

    def test_sender_is_user(self):
        message = self.make_message(
            from_user=SimpleNamespace(
                id=77, first_name="Иван", last_name="Петров", username="ivan"
            )
        )
        record = build_record(
            message,
            self.chat,
            chat_title="Канал",
            chat_username="chan",
            topic_id=None,
            topics={},
            include_service=False,
        )
        self.assertEqual(record["sender_id"], 77)
        self.assertEqual(record["sender_name"], "Иван Петров")
        self.assertEqual(record["sender_username"], "ivan")

    def test_service_message_is_textual_when_requested(self):
        message = self.make_message(
            text=None, service=SimpleNamespace(value="forum_topic_created")
        )
        record = build_record(
            message,
            self.chat,
            chat_title="Канал",
            chat_username="chan",
            topic_id=10,
            topics={},
            include_service=True,
        )
        self.assertIn("[service]", record["text"])
        self.assertEqual(record["topic_title"], None)


if __name__ == "__main__":
    unittest.main()
