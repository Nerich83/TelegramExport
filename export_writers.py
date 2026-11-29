"""Запись выгруженных сообщений в JSONL, CSV, Markdown и XLSX.

Источник истины всегда JSONL (построчный JSON): его можно дописывать при
докачке и из него же собираются остальные форматы. Модуль не зависит от
Telethon.
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import Any, Iterable, Optional

from tg_utils import safe_filename

# Порядок колонок для табличных форматов.
FIELDS = [
    "chat_id",
    "chat_title",
    "chat_username",
    "topic_id",
    "topic_title",
    "id",
    "date",
    "edited",
    "sender_id",
    "sender_name",
    "sender_username",
    "text",
    "media",
    "file_name",
    "file_size",
    "file_mime",
    "forward_from",
    "forward_username",
    "reply_to",
    "views",
    "link",
]

SUPPORTED_FORMATS = ("jsonl", "csv", "md", "xlsx")


class JsonlWriter:
    """Построчный JSON. Дописывание безопасно и не требует перезаписи."""

    ext = "jsonl"

    def __init__(self, path: str | Path, append: bool = False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fh = self.path.open("a" if append else "w", encoding="utf-8", newline="\n")
        self.count = 0

    def write(self, record: dict[str, Any]) -> None:
        self._fh.write(json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n")
        self.count += 1

    def close(self) -> None:
        self._fh.close()


class CsvWriter:
    ext = "csv"

    def __init__(self, path: str | Path, append: bool = False):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fresh = not append or not self.path.exists() or self.path.stat().st_size == 0
        self._fh = self.path.open("a" if append else "w", encoding="utf-8", newline="")
        self._writer = csv.DictWriter(
            self._fh, fieldnames=FIELDS, extrasaction="ignore", lineterminator="\n"
        )
        if self._fresh:
            self._writer.writeheader()
        self.count = 0

    def write(self, record: dict[str, Any]) -> None:
        self._writer.writerow({key: record.get(key) for key in FIELDS})
        self.count += 1

    def close(self) -> None:
        self._fh.close()


class MarkdownWriter:
    """Читаемый Markdown: заголовок чата, подзаголовки тем, сообщения."""

    ext = "md"

    def __init__(
        self,
        path: str | Path,
        append: bool = False,
        title: Optional[str] = None,
        username: Optional[str] = None,
    ):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._fresh = not append or not self.path.exists() or self.path.stat().st_size == 0
        self._fh = self.path.open("a" if append else "w", encoding="utf-8", newline="\n")
        if self._fresh:
            header = f"# {title or 'Telegram export'}"
            if username:
                header += f" (@{username})"
            self._fh.write(header + "\n")
        self._topic: Any = object()  # заведомо «другая» тема, чтобы сработал заголовок
        self.count = 0

    def _topic_heading(self, record: dict[str, Any]) -> str:
        title = record.get("topic_title")
        topic_id = record.get("topic_id")
        if not title and topic_id in (None, 1):
            return "Общий чат (General)"
        if not title:
            return f"Тема {topic_id}"
        return f"{title} (id {topic_id})" if topic_id else str(title)

    def write(self, record: dict[str, Any]) -> None:
        if record.get("topic_id") != self._topic:
            self._topic = record.get("topic_id")
            self._fh.write("\n## " + self._topic_heading(record) + "\n\n")
        moment = (record.get("date") or "")[:16].replace("T", " ")
        who = record.get("sender_name") or record.get("sender_username") or "—"
        text = record.get("text") or ""
        if not text and record.get("media"):
            text = f"[{record.get('media')}]"
        self._fh.write(f"**{moment}** · {who}\n\n{text}\n\n")
        self.count += 1

    def close(self) -> None:
        self._fh.close()


class XlsxWriter:
    """XLSX через openpyxl в потоковом режиме (мало памяти на больших выгрузках)."""

    ext = "xlsx"

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            from openpyxl import Workbook
        except ImportError as exc:  # pragma: no cover - зависит от окружения
            raise RuntimeError(
                "Для --format xlsx нужен openpyxl: pip install openpyxl"
            ) from exc
        self._wb = Workbook(write_only=True)
        self._ws = self._wb.create_sheet("messages")
        self._ws.append(FIELDS)
        self.count = 0

    def write(self, record: dict[str, Any]) -> None:
        self._ws.append([record.get(key) for key in FIELDS])
        self.count += 1

    def close(self) -> None:
        self._wb.save(str(self.path))


def make_writer(
    fmt: str,
    path: str | Path,
    *,
    append: bool = False,
    title: Optional[str] = None,
    username: Optional[str] = None,
):
    if fmt == "jsonl":
        return JsonlWriter(path, append=append)
    if fmt == "csv":
        return CsvWriter(path, append=append)
    if fmt == "md":
        return MarkdownWriter(path, append=append, title=title, username=username)
    if fmt == "xlsx":
        return XlsxWriter(path)
    raise ValueError(f"Неизвестный формат: {fmt!r}. Доступны: {', '.join(SUPPORTED_FORMATS)}")


def convert_jsonl(
    jsonl_path: str | Path,
    out_path: str | Path,
    fmt: str,
    *,
    title: Optional[str] = None,
    username: Optional[str] = None,
) -> Path:
    """Собрать csv/md/xlsx из мастер-файла JSONL (перезаписывая результат)."""
    source = Path(jsonl_path)
    target = Path(out_path)
    if fmt == "jsonl":
        return source
    writer = make_writer(fmt, target, append=False, title=title, username=username)
    try:
        with source.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    writer.write(json.loads(line))
    finally:
        writer.close()
    return target


def read_jsonl(path: str | Path) -> Iterable[dict[str, Any]]:
    with Path(path).open("r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line:
                yield json.loads(line)


class TopicSplitWriter:
    """Раскладка сообщений по отдельным файлам тем (только JSONL).

    Файлы: topics/<id>_<slug>.jsonl; для General — topics/1_general.jsonl.
    """

    ext = "jsonl"

    def __init__(self, base_dir: str | Path, append: bool = False):
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.append = append
        self._writers: dict[str, JsonlWriter] = {}
        self.counts: dict[int, int] = {}

    def _key(self, record: dict[str, Any]) -> str:
        topic_id = record.get("topic_id")
        slug = safe_filename(record.get("topic_title") or ("general" if topic_id in (None, 1) else f"topic-{topic_id}"))
        return f"{topic_id if topic_id is not None else 0}_{slug}"

    def write(self, record: dict[str, Any]) -> None:
        key = self._key(record)
        writer = self._writers.get(key)
        if writer is None:
            writer = JsonlWriter(self.base_dir / f"{key}.jsonl", append=self.append)
            self._writers[key] = writer
        writer.write(record)
        topic_id = record.get("topic_id") or 0
        self.counts[topic_id] = self.counts.get(topic_id, 0) + 1

    def close(self) -> None:
        for writer in self._writers.values():
            writer.close()
        self._writers.clear()
