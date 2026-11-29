#!/usr/bin/env python3
"""tg_export — быстрый экспорт чатов и форумных тем Telegram (Pyrogram).

Возможности:
  • выгрузка истории каналов, групп, супергрупп и личных чатов;
  • форумные темы: список тем, выгрузка сообщений с их id/названием;
  • докачка: повторный запуск дописывает только новые сообщения;
  • форматы JSONL (мастер-файл), CSV, Markdown, Excel;
  • параллельная выгрузка нескольких чатов.

Темы в Pyrogram 2.0.106 нет в высокоуровневом API, поэтому список тем
получается через raw-метод channels.GetForumTopics, а принадлежность
сообщения к теме — по reply_to_top_message_id.

Требуется pyrogram и api_id/api_hash (см. README.md и env.example).
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import logging
import sys
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable, Optional

# Pyrogram предупреждает об отсутствии tgcrypto при каждом импорте. Без него
# программа работает, поэтому шум в консоли не нужен.
logging.getLogger("pyrogram").setLevel(logging.ERROR)

try:
    from pyrogram import Client, enums, errors, raw
except ImportError as exc:  # pragma: no cover - зависит от окружения
    raise SystemExit(
        "Не установлен pyrogram. Выполните: pip install -r requirements.txt"
    ) from exc

from export_writers import (
    SUPPORTED_FORMATS,
    TopicSplitWriter,
    convert_jsonl,
    make_writer,
)
from tg_utils import (
    GENERAL_TOPIC_ID,
    chat_ref_key,
    env,
    get_api_credentials,
    iso_dt,
    load_env,
    normalize_chat_ref,
    parse_proxy,
    parse_topic_selection,
    resolve_topic_id,
    safe_filename,
    State,
)

CHUNK = 100  # сообщений за один запрос истории
MEDIA_FIELDS = ("document", "audio", "video", "voice", "animation", "video_note", "photo", "sticker")


# --------------------------------------------------------------------------
# Клиент и вспомогательные функции
# --------------------------------------------------------------------------

def make_client(args: argparse.Namespace) -> Client:
    api_id, api_hash = get_api_credentials()
    session_path = Path(args.session)
    workdir = session_path.parent if str(session_path.parent) else Path(".")
    workdir.mkdir(parents=True, exist_ok=True)
    try:
        proxy = parse_proxy(getattr(args, "proxy", None))
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return Client(
        name=session_path.stem,
        api_id=api_id,
        api_hash=api_hash,
        workdir=str(workdir),
        device_model="tg_export",
        system_version="Python",
        app_version="1.0",
        no_updates=True,
        sleep_threshold=120,
        proxy=proxy,
    )


def display_name(entity: Any) -> Optional[str]:
    if entity is None:
        return None
    parts = [getattr(entity, "first_name", None), getattr(entity, "last_name", None)]
    name = " ".join(part for part in parts if part)
    if name:
        return name
    return getattr(entity, "title", None) or getattr(entity, "username", None) or f"id{entity.id}"


def message_link(chat: Any, message_id: int) -> Optional[str]:
    username = getattr(chat, "username", None)
    if username:
        return f"https://t.me/{username}/{message_id}"
    chat_type = getattr(chat, "type", None)
    if chat_type in (enums.ChatType.GROUP, enums.ChatType.SUPERGROUP, enums.ChatType.CHANNEL):
        internal = str(chat.id)
        if internal.startswith("-100"):
            internal = internal[4:]
        return f"https://t.me/c/{internal}/{message_id}"
    return None


def is_forum_candidate(entity: Any) -> bool:
    return getattr(entity, "type", None) in (enums.ChatType.SUPERGROUP, enums.ChatType.CHANNEL)


async def resolve_entity(client: Client, ref: str | int) -> Any:
    if ref == "me":
        return await client.get_me()
    if isinstance(ref, str) and ref.startswith("@"):
        try:
            return await client.get_chat(ref)
        except (ValueError, errors.RPCError):
            return await client.get_chat(ref[1:])
    return await client.get_chat(ref)


async def fetch_topics(client: Client, entity: Any) -> dict[int, str]:
    """Список тем форума: id → название (raw channels.GetForumTopics)."""
    topics: dict[int, str] = {}
    if not is_forum_candidate(entity):
        return topics
    try:
        peer = await client.resolve_peer(entity.id)
    except Exception:  # noqa: BLE001
        return topics
    if not isinstance(peer, raw.types.InputPeerChannel):
        return topics
    channel = raw.types.InputChannel(channel_id=peer.channel_id, access_hash=peer.access_hash)
    offset_topic, offset_id, offset_date = 0, 0, 0
    while True:
        try:
            page = await client.invoke(
                raw.functions.channels.GetForumTopics(
                    channel=channel,
                    offset_date=offset_date,
                    offset_id=offset_id,
                    offset_topic=offset_topic,
                    limit=100,
                    q=None,
                )
            )
        except errors.RPCError:
            # У не-форума метод недоступен; тихо возвращаем пустой список.
            return topics
        batch = list(getattr(page, "topics", None) or [])
        for topic in batch:
            topics[int(topic.id)] = getattr(topic, "title", None) or f"topic-{topic.id}"
        if len(batch) < 100:
            break
        last = batch[-1]
        offset_topic = int(last.id)
        offset_id = int(getattr(last, "top_message", 0) or 0)
        offset_date = int(getattr(last, "date", 0) or 0)
    return topics


async def iter_chat_messages(
    client: Client, chat_id: int | str, chunk: int = CHUNK
) -> AsyncIterator[Any]:
    """История чата от новых к старым, порциями (устойчиво к FloodWait)."""
    offset_id = 0
    while True:
        batch: list[Any] = []
        for attempt in range(5):
            try:
                generator = client.get_chat_history(chat_id, limit=chunk, offset_id=offset_id)
                if generator is None:
                    return
                async for message in generator:
                    batch.append(message)
                break
            except errors.FloodWait as exc:
                wait = int(getattr(exc, "value", 0)) + 3
                print(f"  … Telegram просит подождать {wait} c", flush=True)
                await asyncio.sleep(wait)
            except errors.InternalServerError as exc:
                if attempt >= 4:
                    raise
                delay = min(30, 5 * (attempt + 1))
                print(f"  … временная ошибка сервера ({type(exc).__name__}), повтор через {delay} c", flush=True)
                await asyncio.sleep(delay)
        if not batch:
            return
        for message in batch:
            yield message
        offset_id = int(batch[-1].id)
        if len(batch) < chunk:
            return


def is_exportable(message: Any, include_service: bool) -> bool:
    if getattr(message, "empty", False):
        return False
    if getattr(message, "media", None) is not None:
        return True
    if getattr(message, "text", None) or getattr(message, "caption", None):
        return True
    if getattr(message, "service", None) is not None:
        return include_service
    return False


def file_info(message: Any) -> tuple[Optional[str], Optional[int], Optional[str]]:
    for attr in MEDIA_FIELDS:
        obj = getattr(message, attr, None)
        if obj is not None:
            return (
                getattr(obj, "file_name", None),
                getattr(obj, "file_size", None),
                getattr(obj, "mime_type", None),
            )
    return None, None, None


def build_record(
    message: Any,
    chat: Any,
    *,
    chat_title: str,
    chat_username: Optional[str],
    topic_id: Optional[int],
    topics: dict[int, str],
    include_service: bool,
) -> dict[str, Any]:
    text = getattr(message, "text", None) or getattr(message, "caption", None) or ""
    service = getattr(message, "service", None)
    if not text and service is not None:
        value = getattr(service, "value", service)
        text = f"[service] {value}"

    topic_title: Optional[str] = None
    if topic_id is not None:
        topic_title = topics.get(topic_id)
        if topic_title is None and topic_id == 1:
            topic_title = "General"

    sender = getattr(message, "from_user", None) or getattr(message, "sender_chat", None)
    sender_name = display_name(sender)
    sender_username = getattr(sender, "username", None) if sender is not None else None
    if sender_name is None:
        sender_name = getattr(message, "author_signature", None)

    forward_from = forward_username = None
    fwd_chat = getattr(message, "forward_from_chat", None)
    fwd_sender = getattr(message, "forward_from", None)
    if fwd_chat is not None:
        forward_from = display_name(fwd_chat)
        forward_username = getattr(fwd_chat, "username", None)
    elif fwd_sender is not None:
        forward_from = display_name(fwd_sender)
        forward_username = getattr(fwd_sender, "username", None)
    elif getattr(message, "forward_sender_name", None):
        forward_from = message.forward_sender_name

    media = getattr(message, "media", None)
    file_name, file_size, file_mime = file_info(message)
    reply_to = getattr(message, "reply_to_message_id", None)

    return {
        "chat_id": chat.id,
        "chat_title": chat_title,
        "chat_username": chat_username,
        "topic_id": topic_id,
        "topic_title": topic_title,
        "id": message.id,
        "date": iso_dt(getattr(message, "date", None)),
        "edited": iso_dt(getattr(message, "edit_date", None)),
        "sender_id": getattr(sender, "id", None) if sender is not None else None,
        "sender_name": sender_name,
        "sender_username": sender_username,
        "text": text,
        "media": getattr(media, "value", media) if media is not None else None,
        "file_name": file_name,
        "file_size": file_size,
        "file_mime": file_mime,
        "forward_from": forward_from,
        "forward_username": forward_username,
        "reply_to": reply_to,
        "views": getattr(message, "views", None),
        "link": message_link(chat, message.id),
    }


def parse_date(value: Optional[str]) -> Optional[dt.date]:
    if not value:
        return None
    text = value.strip()
    for fmt in ("%Y-%m-%d", "%d.%m.%Y"):
        try:
            return dt.datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    raise SystemExit(f"Не удалось разобрать дату {value!r}; используйте YYYY-MM-DD")


def parse_formats(raw: str) -> list[str]:
    items = [item.strip().lower() for item in raw.replace(";", ",").split(",") if item.strip()]
    if not items:
        items = ["jsonl"]
    unknown = [item for item in items if item not in SUPPORTED_FORMATS]
    if unknown:
        raise SystemExit(
            f"Неизвестный формат: {', '.join(unknown)}. Доступны: {', '.join(SUPPORTED_FORMATS)}"
        )
    return items


def collect_refs(args: argparse.Namespace) -> list[str | int]:
    refs: list[str | int] = []
    for raw_ref in (args.chat or []):
        try:
            refs.append(normalize_chat_ref(raw_ref))
        except ValueError as exc:
            raise SystemExit(str(exc)) from exc
    if args.chat_file:
        path = Path(args.chat_file)
        if not path.is_file():
            raise SystemExit(f"Файл со списком чатов не найден: {path}")
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            try:
                refs.append(normalize_chat_ref(line))
            except ValueError as exc:
                raise SystemExit(str(exc)) from exc
    seen: set[str] = set()
    unique: list[str | int] = []
    for ref in refs:
        key = chat_ref_key(ref)
        if key in seen:
            continue
        seen.add(key)
        unique.append(ref)
    if not unique:
        raise SystemExit("Не указаны чаты: используйте --chat или --chat-file")
    return unique


# --------------------------------------------------------------------------
# Выгрузка одного чата
# --------------------------------------------------------------------------

async def _export_selected_topics(
    client: Client,
    entity: Any,
    selection: set[int],
    topics: dict[int, str],
    args: argparse.Namespace,
    state: State,
    writer: Any,
    progress: Optional[Callable[[str, int, bool], None]],
    incremental: bool,
    since: Optional[dt.date],
    until: Optional[dt.date],
    limit: int,
) -> int:
    """Выгрузка выбранных тем через GetReplies — только их сообщения."""
    chat_id = entity.id
    chat_title = display_name(entity) or str(chat_id)
    chat_username = getattr(entity, "username", None)
    written = 0

    for topic_id in sorted(selection):
        if progress is not None:
            progress(chat_title, written, False)
        try:
            async for message in client.get_discussion_replies(chat_id, topic_id):
                if limit and written >= limit:
                    return written

                message_date = getattr(message, "date", None)
                if since is not None and message_date is not None and message_date.date() < since:
                    break
                if until is not None and message_date is not None and message_date.date() > until:
                    continue
                if not is_exportable(message, args.include_service):
                    continue

                if incremental:
                    last_id = state.get_last_id(chat_id, topic_id)
                    if last_id and message.id <= last_id:
                        break

                record = build_record(
                    message,
                    entity,
                    chat_title=chat_title,
                    chat_username=chat_username,
                    topic_id=topic_id,
                    topics=topics,
                    include_service=args.include_service,
                )
                writer.write(record)
                state.set_last_id(chat_id, topic_id, message.id)
                written += 1
                if progress is not None:
                    progress(chat_title, written, False)
                if written % 500 == 0:
                    state.save()
        except errors.RPCError as exc:
            print(f"  ! {chat_title}, тема {topic_id}: {type(exc).__name__}: {exc}", flush=True)
    return written


async def export_chat(
    client: Client,
    ref: str | int,
    args: argparse.Namespace,
    out_dir: Path,
    state: State,
    sem: asyncio.Semaphore,
    progress: Optional[Callable[[str, int, bool], None]] = None,
    target_dir: Optional[Path] = None,
) -> None:
    async with sem:
        try:
            entity = await resolve_entity(client, ref)
        except Exception as exc:  # noqa: BLE001
            print(f"! {ref}: не удалось открыть чат: {type(exc).__name__}: {exc}", flush=True)
            return

        chat_id = entity.id
        chat_title = display_name(entity) or str(chat_id)
        chat_username = getattr(entity, "username", None)
        topics: dict[int, str] = {}
        if not args.no_forums:
            topics = await fetch_topics(client, entity)
        is_forum = bool(topics)
        slug = safe_filename(chat_username or str(chat_id))
        chat_dir = Path(target_dir) if target_dir is not None else out_dir / slug
        chat_dir.mkdir(parents=True, exist_ok=True)

        selection = None if args.no_forums else parse_topic_selection(args.topic)
        if selection and not is_forum:
            if not args.quiet:
                print(f"  {chat_title}: чат без тем, --topic игнорируется", flush=True)
            selection = None

        filter_sig = "all" if selection is None else ",".join(str(tid) for tid in sorted(selection))
        if args.split_topics:
            filter_sig = "split:" + filter_sig

        entry = state.get(chat_id)
        same_filter = entry.get("filter") == filter_sig
        incremental = (not args.full) and same_filter
        if incremental and not args.split_topics:
            if not (chat_dir / "messages.jsonl").is_file():
                incremental = False
        if not incremental:
            state.reset_chat(chat_id)
        state.chat(chat_id)["filter"] = filter_sig

        if args.split_topics:
            topics_dir = chat_dir / "topics"
            if not incremental:
                topics_dir.mkdir(parents=True, exist_ok=True)
                for old in topics_dir.glob("*.jsonl"):
                    old.unlink()
            writer: Any = TopicSplitWriter(topics_dir, append=incremental)
        else:
            writer = make_writer("jsonl", chat_dir / "messages.jsonl", append=incremental)

        written = 0
        since = parse_date(args.since)
        until = parse_date(args.until)
        limit = int(args.limit or 0)
        last_report = time.monotonic()
        topic_ids = set(topics)

        try:
            if is_forum and selection and GENERAL_TOPIC_ID not in selection:
                # Выбраны конкретные темы: читаем только их (а не всю историю).
                written = await _export_selected_topics(
                    client,
                    entity,
                    selection,
                    topics,
                    args,
                    state,
                    writer,
                    progress,
                    incremental,
                    since,
                    until,
                    limit,
                )
            else:
                async for message in iter_chat_messages(client, entity.id):
                    if limit and written >= limit:
                        break

                    message_date = getattr(message, "date", None)
                    if since is not None and message_date is not None and message_date.date() < since:
                        break
                    if until is not None and message_date is not None and message_date.date() > until:
                        continue

                    topic_id = None if args.no_forums else resolve_topic_id(message, is_forum, topic_ids)

                    if selection is not None and topic_id not in selection:
                        continue
                    if not is_exportable(message, args.include_service):
                        continue

                    if incremental:
                        if args.split_topics or selection is not None:
                            last_id = state.get_last_id(chat_id, topic_id)
                        else:
                            last_id = state.get_last_id(chat_id)
                        if last_id and message.id <= last_id:
                            if selection is not None:
                                continue
                            break

                    record = build_record(
                        message,
                        entity,
                        chat_title=chat_title,
                        chat_username=chat_username,
                        topic_id=topic_id,
                        topics=topics,
                        include_service=args.include_service,
                    )
                    writer.write(record)
                    state.set_last_id(chat_id, topic_id, message.id)
                    written += 1

                    if progress is not None:
                        progress(chat_title, written, False)

                    if not args.quiet:
                        now = time.monotonic()
                        if written % 500 == 0 or (now - last_report) > 5:
                            print(f"    {chat_title}: {written} …", flush=True)
                            last_report = now
                    if written % 500 == 0:
                        state.save()
        except errors.RPCError as exc:
            print(f"  ! {chat_title}: {type(exc).__name__}: {exc}", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {chat_title}: {type(exc).__name__}: {exc}", flush=True)
        finally:
            writer.close()
            state.save()

        if progress is not None:
            progress(chat_title, written, True)

        meta: dict[str, Any] = {
            "chat_id": chat_id,
            "title": chat_title,
            "username": chat_username,
            "forum": is_forum,
            "topics": {str(key): value for key, value in sorted(topics.items())},
            "last_export": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
            "exported_now": written,
            "filter": filter_sig,
            "split_topics": bool(args.split_topics),
            "formats": list(args.format),
        }
        if args.split_topics:
            meta["topic_messages"] = {str(key): value for key, value in sorted(writer.counts.items())}
        (chat_dir / "meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8"
        )

        if not args.split_topics:
            master = chat_dir / "messages.jsonl"
            for fmt in args.format:
                if fmt == "jsonl":
                    continue
                try:
                    convert_jsonl(
                        master,
                        chat_dir / f"messages.{fmt}",
                        fmt,
                        title=chat_title,
                        username=chat_username,
                    )
                except Exception as exc:  # noqa: BLE001
                    print(f"  ! {chat_title}: не удалось собрать {fmt}: {exc}", flush=True)

        if written or not args.quiet:
            print(f"  {chat_title}: +{written} сообщений", flush=True)


# --------------------------------------------------------------------------
# Команды
# --------------------------------------------------------------------------

async def cmd_login(client: Client, args: argparse.Namespace) -> None:
    me = await client.get_me()
    username = getattr(me, "username", None)
    suffix = f" (@{username})" if username else ""
    print(f"Вход выполнен: {display_name(me)}{suffix}, id={me.id}")
    print(f"Сессия сохранена: {Path(args.session)}.session")


async def cmd_chats(client: Client, args: argparse.Namespace) -> None:
    limit = args.limit or 200
    kind_map = {
        enums.ChatType.CHANNEL: "канал",
        enums.ChatType.SUPERGROUP: "супергруппа",
        enums.ChatType.GROUP: "группа",
        enums.ChatType.PRIVATE: "личный",
        enums.ChatType.BOT: "бот",
    }
    print(f"{'тип':12} {'id':>18}  имя")
    count = 0
    async for dialog in client.get_dialogs(limit=limit):
        chat = dialog.chat
        kind = kind_map.get(getattr(chat, "type", None), "?")
        print(f"{kind:12} {chat.id:>18}  {display_name(chat)}")
        count += 1
    print(f"\nВсего: {count}")


async def cmd_topics(client: Client, args: argparse.Namespace) -> None:
    ref = normalize_chat_ref(args.chat)
    entity = await resolve_entity(client, ref)
    title = display_name(entity)
    print(f"{title} (id {entity.id})")
    topics = await fetch_topics(client, entity)
    if not topics:
        print("Тем не найдено: это не форум или темы недоступны.")
        return
    for topic_id, topic_title in sorted(topics.items()):
        print(f"  {topic_id:>8}  {topic_title}")
    print(f"\nВсего тем: {len(topics)}")


_last_console_progress = 0.0


def _console_progress(title: str, done: int, finished: bool) -> None:
    """Строка прогресса в консоли: сколько сообщений выгружено."""
    global _last_console_progress
    now = time.monotonic()
    if not finished and now - _last_console_progress < 0.2:
        return
    _last_console_progress = now
    print(f"\r  {title}: {done} сообщений", end="", flush=True)
    if finished:
        print()


async def cmd_export(client: Client, args: argparse.Namespace) -> None:
    refs = collect_refs(args)
    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    state = State(out_dir / ".state.json")
    sem = asyncio.Semaphore(max(1, int(args.workers or 1)))

    started = time.monotonic()
    progress = None if args.quiet else _console_progress
    tasks = [
        export_chat(client, ref, args, out_dir, state, sem, progress) for ref in refs
    ]
    await asyncio.gather(*tasks)
    state.save()

    elapsed = time.monotonic() - started
    print(f"Готово: чатов {len(refs)}, время {elapsed:.1f} c. Данные: {out_dir.resolve()}")


def cmd_state(args: argparse.Namespace) -> None:
    path = Path(args.out) / ".state.json"
    state = State(path)
    chats = state.data.get("chats") or {}
    if not chats:
        print(f"Состояние пусто или файл не найден: {path}")
        return
    for chat_id, entry in chats.items():
        print(f"{chat_id}: last_id={entry.get('last_id') or 0}, filter={entry.get('filter') or '-'}")
        for topic_id, topic in sorted((entry.get("topics") or {}).items()):
            print(f"    тема {topic_id}: last_id={topic.get('last_id') or 0} {topic.get('title') or ''}")


async def menu_export(client: Client, args: argparse.Namespace) -> None:
    chat = input("Ссылка на чат (@username, t.me/..., id): ").strip()
    if not chat:
        return
    raw_fmt = input("Форматы [jsonl,csv,md,xlsx] (Enter = jsonl): ").strip() or "jsonl"
    topic = input("Темы [all или 1,5] (Enter = all): ").strip() or "all"
    split = input("Раскладывать темы по файлам [y/N]: ").strip().lower() in {"y", "yes", "д", "да"}
    try:
        formats = parse_formats(raw_fmt)
    except SystemExit as exc:
        print(exc)
        return
    if split and any(fmt != "jsonl" for fmt in formats):
        print("--split-topics поддерживает только jsonl")
        return
    ns = argparse.Namespace(
        chat=[chat],
        chat_file=None,
        topic=topic,
        split_topics=split,
        format=formats,
        since=None,
        until=None,
        limit=0,
        workers=2,
        full=False,
        include_service=False,
        no_forums=False,
        quiet=False,
        out=args.out,
        session=args.session,
    )
    try:
        await cmd_export(client, ns)
    except SystemExit as exc:
        print(exc)


async def cmd_menu(client: Client, args: argparse.Namespace) -> None:
    while True:
        print()
        print("=" * 44)
        print("  Экспорт Telegram: чаты и темы")
        print("=" * 44)
        print("  1. Войти / проверить аккаунт")
        print("  2. Список чатов")
        print("  3. Список тем чата")
        print("  4. Экспорт чата")
        print("  5. Состояние докачки")
        print("  0. Выход")
        try:
            choice = input("Выбор: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if choice == "1":
            await cmd_login(client, args)
        elif choice == "2":
            await cmd_chats(client, argparse.Namespace(limit=200))
        elif choice == "3":
            chat = input("Ссылка на чат (@username, t.me/..., id): ").strip()
            if chat:
                await cmd_topics(client, argparse.Namespace(chat=chat))
        elif choice == "4":
            await menu_export(client, args)
        elif choice == "5":
            cmd_state(args)
        elif choice in {"0", "q", "exit", "выход"}:
            return


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def _add_common_args(parser: argparse.ArgumentParser, suppress: bool = False) -> None:
    default = argparse.SUPPRESS if suppress else None
    parser.add_argument(
        "--session", default=default, help="путь к сессии (по умолчанию .sessions/tg_export)"
    )
    parser.add_argument("--out", default=default, help="папка выгрузки (по умолчанию data)")
    parser.add_argument(
        "--proxy",
        default=default,
        help="прокси: socks5://user:pass@host:port, socks4://… или http://…",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tg_export",
        description="Быстрый экспорт чатов и тем Telegram (Pyrogram).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "Примеры:\n"
            "  python tg_export.py login\n"
            "  python tg_export.py menu          # интерактивное меню\n"
            "  python tg_export.py chats\n"
            "  python tg_export.py topics --chat @sysblok\n"
            "  python tg_export.py export --chat @sysblok --format jsonl,xlsx\n"
            "  python tg_export.py export --chat @sysblok --topic 5,12 --split-topics\n"
        ),
    )
    _add_common_args(parser)

    sub = parser.add_subparsers(dest="command", required=True)

    p_login = sub.add_parser("login", help="войти в аккаунт и проверить сессию")
    _add_common_args(p_login, suppress=True)

    p_chats = sub.add_parser("chats", help="список диалогов")
    _add_common_args(p_chats, suppress=True)
    p_chats.add_argument("--limit", type=int, default=200, help="сколько диалогов показать")

    p_topics = sub.add_parser("topics", help="список форумных тем чата")
    _add_common_args(p_topics, suppress=True)
    p_topics.add_argument("--chat", required=True, metavar="REF", help="@username, id или ссылка t.me/…")

    p_export = sub.add_parser("export", help="выгрузить историю чатов и тем")
    _add_common_args(p_export, suppress=True)
    p_export.add_argument("--chat", action="append", metavar="REF", help="чат: @username, id, t.me/… (можно несколько раз)")
    p_export.add_argument("--chat-file", metavar="FILE", help="файл со списком чатов (по строке, # — комментарий)")
    p_export.add_argument("--topic", default="all", metavar="all|ID[,ID]", help="all или номера тем через запятую")
    p_export.add_argument("--split-topics", action="store_true", help="отдельный JSONL на каждую тему")
    p_export.add_argument("--format", default="jsonl", metavar="LIST", help="jsonl,csv,md,xlsx (через запятую)")
    p_export.add_argument("--since", metavar="DATE", help="с даты YYYY-MM-DD")
    p_export.add_argument("--until", metavar="DATE", help="по дату YYYY-MM-DD")
    p_export.add_argument("--limit", type=int, default=0, help="максимум сообщений на чат (0 — без лимита)")
    p_export.add_argument("--workers", type=int, default=2, help="сколько чатов качать параллельно")
    p_export.add_argument("--full", action="store_true", help="полная перевыгрузка без докачки")
    p_export.add_argument("--include-service", action="store_true", help="включать сервисные сообщения")
    p_export.add_argument("--no-forums", action="store_true", help="не выделять темы")
    p_export.add_argument("--quiet", action="store_true", help="без прогресса")

    p_state = sub.add_parser("state", help="показать состояние докачки")
    _add_common_args(p_state, suppress=True)

    p_menu = sub.add_parser("menu", help="интерактивное меню")
    _add_common_args(p_menu, suppress=True)

    p_gui = sub.add_parser("gui", help="графический интерфейс")
    _add_common_args(p_gui, suppress=True)
    return parser


def main(argv: Optional[list[str]] = None) -> int:
    load_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.session:
        args.session = env("TG_SESSION", ".sessions/tg_export")
    if not args.out:
        args.out = env("TG_OUT", "data")
    if not getattr(args, "proxy", None):
        args.proxy = env("TG_PROXY")

    if args.command == "state":
        cmd_state(args)
        return 0

    if args.command == "gui":
        import subprocess

        gui_script = Path(__file__).with_name("tg_gui.py")
        return subprocess.call([sys.executable, str(gui_script)])

    if args.command == "export":
        args.format = parse_formats(args.format)
        if args.split_topics and any(fmt != "jsonl" for fmt in args.format):
            raise SystemExit("--split-topics поддерживает только --format jsonl")

    async def runner() -> None:
        client = make_client(args)
        # Pyrogram при недоступном Telegram перебирает дата-центры минутами.
        # Ограничиваем ожидание, чтобы пользователь быстро увидел ошибку.
        try:
            await asyncio.wait_for(client.connect(), timeout=60)
        except asyncio.TimeoutError as exc:
            raise ConnectionError("истёк таймаут подключения (60 c)") from exc
        async with client:
            if args.command == "login":
                await cmd_login(client, args)
            elif args.command == "chats":
                await cmd_chats(client, args)
            elif args.command == "topics":
                await cmd_topics(client, args)
            elif args.command == "export":
                await cmd_export(client, args)
            elif args.command == "menu":
                await cmd_menu(client, args)

    print("Подключаюсь к Telegram…", flush=True)
    try:
        asyncio.run(runner())
    except KeyboardInterrupt:
        print("\nПрервано пользователем.")
        return 130
    except (ConnectionError, OSError, asyncio.TimeoutError) as exc:
        print(f"\nНе удалось подключиться к Telegram: {exc}", file=sys.stderr)
        print(
            "Проверьте интернет. Если Telegram недоступен напрямую, задайте прокси:",
            file=sys.stderr,
        )
        print(
            "  --proxy socks5://host:port   или   TG_PROXY=socks5://host:port в .env",
            file=sys.stderr,
        )
        return 2
    except errors.ApiIdInvalid:
        print(
            "\nTelegram отклонил api_id/api_hash из .env.\n"
            "Удалите строки TG_API_ID и TG_API_HASH из .env (или сам файл) —\n"
            "тогда программа использует встроенные ключи Telegram Desktop.",
            file=sys.stderr,
        )
        return 4
    except errors.Unauthorized as exc:
        print(f"\nНе удалось войти в аккаунт: {exc}", file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
