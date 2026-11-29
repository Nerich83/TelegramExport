"""Вспомогательные функции экспортёра Telegram.

Модуль намеренно не зависит от Telethon: здесь разбор ссылок, имена файлов,
определение темы сообщения и хранилище состояния (то, что можно проверить
юнит-тестами без сети и без аккаунта).
"""

from __future__ import annotations

import json
import os
import re
import sys
import unicodedata
from pathlib import Path
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

ENV_FILE = Path(__file__).resolve().parent / ".env"

# Ключи официального клиента Telegram Desktop. Позволяют работать без
# регистрации приложения на my.telegram.org. Если Telegram их отклонит или
# нужны свои — задайте TG_API_ID/TG_API_HASH в .env.
DEFAULT_API_ID = 2040
DEFAULT_API_HASH = "b18441a1ff607e10a989891a5462e627"
_warned_default_api = False

_TME_RE = re.compile(r"^(?:https?://)?(?:www\.)?t(?:elegram)?\.me/(.+)$", re.IGNORECASE)
_USERNAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
_INT_RE = re.compile(r"^-?\d+$")
_FORBIDDEN_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')

GENERAL_TOPIC_ID = 1


# --------------------------------------------------------------------------
# Конфигурация
# --------------------------------------------------------------------------

def load_env(path: Optional[Path] = None) -> None:
    """Прочитать .env в os.environ, не перетирая уже заданные переменные."""
    path = Path(path) if path else ENV_FILE
    if not path.is_file():
        return
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return
    for raw in lines:
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        if line.startswith("export "):
            line = line[len("export "):]
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def env(name: str, default: Optional[str] = None) -> Optional[str]:
    value = os.environ.get(name)
    return value if value not in (None, "") else default


def get_api_credentials() -> tuple[int, str]:
    """api_id/api_hash: свои из окружения/.env или встроенные ключи Desktop."""
    load_env()
    raw_id = env("TG_API_ID")
    raw_hash = env("TG_API_HASH")
    if raw_id and raw_hash:
        try:
            api_id = int(raw_id)
        except ValueError as exc:
            raise SystemExit(f"TG_API_ID должен быть числом, получено: {raw_id!r}") from exc
        return api_id, raw_hash

    global _warned_default_api
    if not _warned_default_api:
        _warned_default_api = True
        print(
            "Ключи API не заданы: используются встроенные ключи Telegram Desktop (api_id 2040).\n"
            "Регистрация приложения не нужна, но формально это обход правил Telegram —\n"
            "при проблемах задайте свои TG_API_ID и TG_API_HASH в .env.",
            file=sys.stderr,
        )
    return DEFAULT_API_ID, DEFAULT_API_HASH


# --------------------------------------------------------------------------
# Ссылки на чаты
# --------------------------------------------------------------------------

def normalize_chat_ref(raw: str) -> str | int:
    """Привести @username / ссылку t.me / числовой id к значению для get_entity.

    Возвращает "@username", "me" или int id.
    """
    s = (raw or "").strip()
    if not s:
        raise ValueError("пустая ссылка на чат")

    if s.lower() in {"me", "self", "saved", "избранное", "избранное (you)"}:
        return "me"

    match = _TME_RE.match(s)
    if match:
        rest = match.group(1).strip("/")
        rest = rest.split("?", 1)[0].split("#", 1)[0]
        lowered = rest.lower()
        if rest.startswith("+") or lowered.startswith(("joinchat/", "addstickers/", "share/")):
            raise ValueError(
                f"{raw!r}: пригласительная или служебная ссылка. Сначала откройте её в "
                "Telegram и вступите в чат, затем укажите @username или id чата."
            )
        private = re.fullmatch(r"c/(\d+)(?:/\d+)?", rest)
        if private:
            return int(f"-100{private.group(1)}")
        public = re.fullmatch(r"([A-Za-z][A-Za-z0-9_]{3,31})(?:/\d+)?", rest)
        if public:
            return "@" + public.group(1)
        raise ValueError(f"{raw!r}: не удалось разобрать ссылку t.me")

    if s.startswith("@"):
        name = s[1:]
        if not _USERNAME_RE.fullmatch(name):
            raise ValueError(f"{raw!r}: некорректный @username")
        return s

    if _INT_RE.fullmatch(s):
        return int(s)

    if _USERNAME_RE.fullmatch(s):
        return "@" + s

    raise ValueError(
        f"{raw!r}: ожидается @username, числовой id, ссылка t.me/… или «me»"
    )


def chat_ref_key(ref: str | int) -> str:
    """Стабильный ключ для дедупликации списка чатов."""
    if isinstance(ref, int):
        return str(ref)
    return ref.lower() if ref.startswith("@") else ref


def parse_proxy(value: Optional[str]) -> Optional[dict[str, Any]]:
    """Разобрать прокси для Pyrogram: socks5://user:pass@host:port.

    Поддерживаются схемы socks5, socks4 и http; без схемы предполагается socks5.
    """
    if not value:
        return None
    text = str(value).strip()
    if not text:
        return None
    if "://" not in text:
        text = "socks5://" + text
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in {"socks5", "socks4", "http"}:
        raise ValueError(
            f"Неподдерживаемый тип прокси: {scheme!r}. Доступны socks5, socks4, http"
        )
    host = parsed.hostname
    if not host:
        raise ValueError(f"В адресе прокси не указан хост: {value!r}")
    default_port = 1080 if scheme.startswith("socks") else 8080
    port = parsed.port or default_port
    return {
        "scheme": scheme,
        "hostname": host,
        "port": int(port),
        "username": parsed.username,
        "password": parsed.password,
    }


# --------------------------------------------------------------------------
# Имена
# --------------------------------------------------------------------------

def safe_filename(name: Any, max_len: int = 80) -> str:
    """Сделать безопасное имя файла/папки (Windows-совместимое)."""
    text = unicodedata.normalize("NFC", str(name or ""))
    text = _FORBIDDEN_FILENAME_RE.sub("_", text)
    text = re.sub(r"\s+", "_", text)
    text = re.sub(r"_+", "_", text).strip(" ._")
    text = text[:max_len].rstrip(" ._")
    return text or "chat"


def auto_folder_name(
    chat_name: Any,
    topic_titles: Iterable[str] = (),
    period: Optional[str] = None,
) -> str:
    """Имя папки экспорта: чат, темы и период (если задан)."""
    parts = [safe_filename(chat_name)]
    parts.extend(safe_filename(title) for title in topic_titles if title)
    if period:
        parts.append(safe_filename(period))
    return "_".join(parts)


def format_date_mask(value: Any) -> str:
    """Форматировать ввод даты как ДД.ММ.ГГГГ (точки ставятся сами)."""
    digits = re.sub(r"\D", "", str(value or ""))[:8]
    if not digits:
        return ""
    result = digits[0:2]
    if len(digits) > 2:
        result += "." + digits[2:4]
    if len(digits) > 4:
        result += "." + digits[4:8]
    if len(digits) in (2, 4):
        result += "."
    return result


# --------------------------------------------------------------------------
# Сообщения и темы
# --------------------------------------------------------------------------

def iso_dt(value: Any) -> Optional[str]:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        try:
            return value.isoformat(timespec="seconds")
        except TypeError:
            return value.isoformat()
    return str(value)


def resolve_topic_id(
    message: Any, is_forum: bool, topic_ids: Optional[set[int]] = None
) -> Optional[int]:
    """Определить id темы (forum topic) для сообщения Pyrogram.

    В форумной супергруппе у сообщений темы заполнено ``reply_to_top_message_id``.
    General-тема (id 1) reply не имеет; первое сообщение обычной темы — это
    сообщение с id, совпадающим с id темы.
    """
    if not is_forum:
        return None
    top = getattr(message, "reply_to_top_message_id", None)
    if top:
        return int(top)
    if topic_ids and int(getattr(message, "id", 0)) in topic_ids:
        return int(message.id)
    return GENERAL_TOPIC_ID


def parse_topic_selection(raw: Optional[str]) -> Optional[set[int]]:
    """'all'/None → None (все темы), '1,5' → {1, 5}."""
    if raw is None:
        return None
    text = str(raw).strip()
    if not text or text.lower() == "all":
        return None
    ids: set[int] = set()
    for part in text.replace(";", ",").split(","):
        part = part.strip()
        if not part:
            continue
        try:
            ids.add(int(part))
        except ValueError as exc:
            raise ValueError(f"--topic: {part!r} не является номером темы") from exc
    return ids or None


# --------------------------------------------------------------------------
# Состояние (для докачки)
# --------------------------------------------------------------------------

class State:
    """Файл состояния: какие чаты и темы уже выгружены и до какого сообщения."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.data: dict[str, Any] = {"version": 1, "chats": {}}
        self._dirty = False
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict) and isinstance(loaded.get("chats"), dict):
                    self.data = {"version": 1, "chats": loaded["chats"]}
            except (OSError, ValueError):
                # Повреждённый state не должен ломать экспорт: начинаем заново.
                self.data = {"version": 1, "chats": {}}

    def chat(self, chat_id: int | str) -> dict[str, Any]:
        return self.data["chats"].setdefault(str(chat_id), {})

    def get(self, chat_id: int | str) -> dict[str, Any]:
        return self.data["chats"].get(str(chat_id), {})

    def get_last_id(self, chat_id: int | str, topic_id: Optional[int] = None) -> int:
        entry = self.get(chat_id)
        if topic_id is None:
            return int(entry.get("last_id") or 0)
        topic = (entry.get("topics") or {}).get(str(topic_id)) or {}
        return int(topic.get("last_id") or 0)

    def set_last_id(self, chat_id: int | str, topic_id: Optional[int], message_id: int) -> None:
        entry = self.chat(chat_id)
        if topic_id is None:
            if message_id > int(entry.get("last_id") or 0):
                entry["last_id"] = int(message_id)
        else:
            topics = entry.setdefault("topics", {})
            topic = topics.setdefault(str(topic_id), {})
            if message_id > int(topic.get("last_id") or 0):
                topic["last_id"] = int(message_id)
        self._dirty = True

    def set_topic_title(self, chat_id: int | str, topic_id: int, title: str) -> None:
        entry = self.chat(chat_id)
        topic = entry.setdefault("topics", {}).setdefault(str(topic_id), {})
        if title and topic.get("title") != title:
            topic["title"] = title
            self._dirty = True

    def reset_chat(self, chat_id: int | str) -> None:
        if self.data["chats"].pop(str(chat_id), None) is not None:
            self._dirty = True

    def save(self) -> None:
        if not self._dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        self._dirty = False
