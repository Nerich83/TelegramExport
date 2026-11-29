"""Тесты чистых утилит: без сети, аккаунта и Telethon."""

import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tg_utils import (
    auto_folder_name,
    chat_ref_key,
    format_date_mask,
    normalize_chat_ref,
    parse_proxy,
    parse_topic_selection,
    resolve_topic_id,
    safe_filename,
    State,
)


class ChatRefTests(unittest.TestCase):
    def test_username_variants(self):
        self.assertEqual(normalize_chat_ref("@sysblok"), "@sysblok")
        self.assertEqual(normalize_chat_ref("sysblok"), "@sysblok")
        self.assertEqual(normalize_chat_ref("  @sysblok  "), "@sysblok")

    def test_tme_links(self):
        self.assertEqual(normalize_chat_ref("https://t.me/sysblok"), "@sysblok")
        self.assertEqual(normalize_chat_ref("http://telegram.me/sysblok"), "@sysblok")
        self.assertEqual(normalize_chat_ref("t.me/sysblok/123"), "@sysblok")
        self.assertEqual(normalize_chat_ref("https://t.me/sysblok/123?single"), "@sysblok")

    def test_private_link(self):
        self.assertEqual(normalize_chat_ref("https://t.me/c/1234567890/55"), -1001234567890)

    def test_numeric_and_me(self):
        self.assertEqual(normalize_chat_ref("-1001234567890"), -1001234567890)
        self.assertEqual(normalize_chat_ref("me"), "me")

    def test_invite_link_rejected(self):
        with self.assertRaises(ValueError):
            normalize_chat_ref("https://t.me/+AbCdEfGh")

    def test_garbage_rejected(self):
        with self.assertRaises(ValueError):
            normalize_chat_ref("это не чат")

    def test_ref_key_is_stable(self):
        self.assertEqual(chat_ref_key("@SysBlok"), "@sysblok")
        self.assertEqual(chat_ref_key(-100123), "-100123")


class ProxyTests(unittest.TestCase):
    def test_socks5_with_credentials(self):
        self.assertEqual(
            parse_proxy("socks5://user:pass@127.0.0.1:1080"),
            {
                "scheme": "socks5",
                "hostname": "127.0.0.1",
                "port": 1080,
                "username": "user",
                "password": "pass",
            },
        )

    def test_no_scheme_defaults_to_socks5(self):
        self.assertEqual(
            parse_proxy("127.0.0.1:9050"),
            {"scheme": "socks5", "hostname": "127.0.0.1", "port": 9050, "username": None, "password": None},
        )

    def test_http_default_port(self):
        self.assertEqual(parse_proxy("http://proxy.local")["port"], 8080)

    def test_empty_and_bad(self):
        self.assertIsNone(parse_proxy(""))
        self.assertIsNone(parse_proxy(None))
        with self.assertRaises(ValueError):
            parse_proxy("ftp://proxy.local:21")


class FilenameTests(unittest.TestCase):
    def test_forbidden_characters(self):
        self.assertEqual(safe_filename("Новости / Срочно"), "Новости_Срочно")
        self.assertEqual(safe_filename('a<b>c:d"e'), "a_b_c_d_e")

    def test_empty_and_long(self):
        self.assertEqual(safe_filename(""), "chat")
        self.assertEqual(safe_filename("..."), "chat")
        self.assertLessEqual(len(safe_filename("x" * 300)), 80)

    def test_auto_folder_name(self):
        self.assertEqual(auto_folder_name("Форум"), "Форум")
        self.assertEqual(auto_folder_name("Форум", ["Новости"]), "Форум_Новости")
        self.assertEqual(auto_folder_name("Форум", ["Новости", "Идеи"]), "Форум_Новости_Идеи")
        self.assertEqual(auto_folder_name("A/B"), "A_B")
        self.assertEqual(
            auto_folder_name("Форум", ["Новости"], "05.01.2025-10.03.2025"),
            "Форум_Новости_05.01.2025-10.03.2025",
        )
        self.assertEqual(auto_folder_name("Форум", [], "с_05.01.2025"), "Форум_с_05.01.2025")


class DateMaskTests(unittest.TestCase):
    def test_mask(self):
        self.assertEqual(format_date_mask(""), "")
        self.assertEqual(format_date_mask("1"), "1")
        self.assertEqual(format_date_mask("12"), "12.")
        self.assertEqual(format_date_mask("123"), "12.3")
        self.assertEqual(format_date_mask("1234"), "12.34.")
        self.assertEqual(format_date_mask("12345"), "12.34.5")
        self.assertEqual(format_date_mask("12345678"), "12.34.5678")
        self.assertEqual(format_date_mask("12.03.2025"), "12.03.2025")
        self.assertEqual(format_date_mask("ab12cd03ef2025"), "12.03.2025")


class TopicTests(unittest.TestCase):
    @staticmethod
    def msg(msg_id=10, top=None):
        return SimpleNamespace(id=msg_id, reply_to_top_message_id=top)

    def test_reply_top_id(self):
        self.assertEqual(resolve_topic_id(self.msg(top=5), True), 5)

    def test_topic_create_message(self):
        self.assertEqual(resolve_topic_id(self.msg(msg_id=42), True, {42}), 42)

    def test_general_topic(self):
        self.assertEqual(resolve_topic_id(self.msg(), True), 1)

    def test_non_forum(self):
        self.assertIsNone(resolve_topic_id(self.msg(top=5), False))

    def test_parse_selection(self):
        self.assertIsNone(parse_topic_selection("all"))
        self.assertIsNone(parse_topic_selection(""))
        self.assertEqual(parse_topic_selection("1, 5"), {1, 5})
        self.assertEqual(parse_topic_selection("1;5"), {1, 5})
        with self.assertRaises(ValueError):
            parse_topic_selection("1,x")


class StateTests(unittest.TestCase):
    def test_roundtrip_and_incremental_cursor(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".state.json"
            state = State(path)
            state.chat(-1001)["filter"] = "all"
            state.set_last_id(-1001, None, 100)
            state.set_last_id(-1001, 5, 500)
            state.set_topic_title(-1001, 5, "Новости")
            state.save()

            loaded = State(path)
            self.assertEqual(loaded.get_last_id(-1001), 100)
            self.assertEqual(loaded.get_last_id(-1001, 5), 500)
            self.assertEqual(loaded.get(-1001)["topics"]["5"]["title"], "Новости")
            self.assertEqual(loaded.get(-1001)["filter"], "all")

    def test_broken_file_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".state.json"
            path.write_text("{not json", encoding="utf-8")
            self.assertEqual(State(path).data["chats"], {})

    def test_reset_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".state.json"
            state = State(path)
            state.set_last_id(1, None, 10)
            state.reset_chat(1)
            self.assertEqual(state.get_last_id(1), 0)
            state.save()
            self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["chats"], {})


if __name__ == "__main__":
    unittest.main()
