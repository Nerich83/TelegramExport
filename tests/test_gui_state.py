"""Тесты сохранения состояния GUI (без окна)."""

import tempfile
import unittest
from pathlib import Path

from tg_gui import GuiState


class GuiStateTests(unittest.TestCase):
    def test_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "gui_state.json"
            state = GuiState(path)
            state.set("phone", "+79991234567")
            state.set("out", "data")
            state.set("chats", [{"ref": "@x", "name": "X", "type": "channel"}])
            state.set("topics", {"@x": {"5": "Новости"}})
            state.set("chat", "@x")
            state.save()

            loaded = GuiState(path)
            self.assertEqual(loaded.get("phone"), "+79991234567")
            self.assertEqual(loaded.get("chat"), "@x")
            self.assertEqual(loaded.get("chats")[0]["name"], "X")
            self.assertEqual(loaded.get("topics")["@x"]["5"], "Новости")

    def test_missing_and_broken(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = GuiState(Path(tmp) / "none.json")
            self.assertEqual(missing.data, {})

            broken_path = Path(tmp) / "broken.json"
            broken_path.write_text("{not json", encoding="utf-8")
            broken = GuiState(broken_path)
            self.assertEqual(broken.data, {})

    def test_default(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = GuiState(Path(tmp) / "none.json")
            self.assertEqual(state.get("out", "data"), "data")


if __name__ == "__main__":
    unittest.main()
