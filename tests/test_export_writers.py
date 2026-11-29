"""Тесты писателей форматов и конвертации JSONL → CSV/MD/XLSX."""

import json
import tempfile
import unittest
from pathlib import Path

from export_writers import (
    CsvWriter,
    JsonlWriter,
    MarkdownWriter,
    TopicSplitWriter,
    XlsxWriter,
    convert_jsonl,
    make_writer,
    read_jsonl,
)


def record(msg_id=1, topic_id=None, topic_title=None, text="привет"):
    return {
        "chat_id": -1001,
        "chat_title": "Тест",
        "chat_username": "test_chat",
        "topic_id": topic_id,
        "topic_title": topic_title,
        "id": msg_id,
        "date": "2025-06-01T10:00:00+00:00",
        "edited": None,
        "sender_id": 7,
        "sender_name": "Иван",
        "sender_username": "ivan",
        "text": text,
        "media": None,
        "file_name": None,
        "file_size": None,
        "file_mime": None,
        "forward_from": None,
        "forward_username": None,
        "reply_to": None,
        "views": 3,
        "link": "https://t.me/test_chat/1",
    }


class JsonlTests(unittest.TestCase):
    def test_append_keeps_previous_records(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "messages.jsonl"
            first = JsonlWriter(path)
            first.write(record(1))
            first.close()

            second = JsonlWriter(path, append=True)
            second.write(record(2))
            second.close()

            rows = list(read_jsonl(path))
            self.assertEqual([row["id"] for row in rows], [1, 2])
            self.assertEqual(rows[0]["text"], "привет")


class CsvTests(unittest.TestCase):
    def test_header_written_once_on_append(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "messages.csv"
            writer = CsvWriter(path)
            writer.write(record(1))
            writer.close()

            writer = CsvWriter(path, append=True)
            writer.write(record(2))
            writer.close()

            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertTrue(lines[0].startswith("chat_id,chat_title"))
            self.assertEqual(len(lines), 3)  # шапка + 2 строки


class MarkdownTests(unittest.TestCase):
    def test_topic_headings_and_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "messages.md"
            writer = MarkdownWriter(path, title="Тест", username="test_chat")
            writer.write(record(1, topic_id=5, topic_title="Новости"))
            writer.write(record(2, topic_id=5, topic_title="Новости"))
            writer.write(record(3, topic_id=None))
            writer.close()

            text = path.read_text(encoding="utf-8")
            self.assertIn("# Тест (@test_chat)", text)
            self.assertEqual(text.count("## Новости (id 5)"), 1)
            self.assertIn("## Общий чат (General)", text)
            self.assertEqual(text.count("**2025-06-01 10:00** · Иван"), 3)


class XlsxTests(unittest.TestCase):
    def test_workbook_is_readable(self):
        from openpyxl import load_workbook

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "messages.xlsx"
            writer = XlsxWriter(path)
            writer.write(record(1))
            writer.write(record(2))
            writer.close()

            book = load_workbook(path, read_only=True)
            try:
                sheet = book["messages"]
                rows = list(sheet.iter_rows(values_only=True))
            finally:
                book.close()
            self.assertEqual(rows[0][0], "chat_id")
            self.assertEqual(rows[1][0], -1001)
            self.assertEqual(len(rows), 3)


class ConvertTests(unittest.TestCase):
    def test_jsonl_to_csv(self):
        with tempfile.TemporaryDirectory() as tmp:
            jsonl = Path(tmp) / "messages.jsonl"
            writer = JsonlWriter(jsonl)
            for index in range(3):
                writer.write(record(index + 1))
            writer.close()

            target = Path(tmp) / "messages.csv"
            convert_jsonl(jsonl, target, "csv")
            lines = target.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 4)
            self.assertIn("привет", lines[1])

    def test_unknown_format(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                make_writer("pdf", Path(tmp) / "x.pdf")


class TopicSplitTests(unittest.TestCase):
    def test_two_files_by_topic(self):
        with tempfile.TemporaryDirectory() as tmp:
            writer = TopicSplitWriter(Path(tmp) / "topics")
            writer.write(record(1, topic_id=5, topic_title="Новости"))
            writer.write(record(2, topic_id=5, topic_title="Новости"))
            writer.write(record(3, topic_id=None))
            writer.close()

            files = sorted(p.name for p in (Path(tmp) / "topics").glob("*.jsonl"))
            self.assertEqual(files, ["0_general.jsonl", "5_Новости.jsonl"])
            news = list(read_jsonl(Path(tmp) / "topics" / "5_Новости.jsonl"))
            self.assertEqual([row["id"] for row in news], [1, 2])


if __name__ == "__main__":
    unittest.main()
