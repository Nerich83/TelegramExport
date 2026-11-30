#!/usr/bin/env python3
"""Графический интерфейс (tkinter) для tg_export.

Онлайн-экспорт через Pyrogram: вход (телефон/код/2FA), список чатов, темы
форума, настройки форматов и лог. Ключи API — встроенные ключи Telegram
Desktop, если TG_API_ID/TG_API_HASH не заданы в .env.

Запуск: python tg_gui.py  (или telegram_export.bat, python tg_export.py gui).
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import logging
import os
import queue
import sys
import threading
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk
from typing import Any, Callable, Optional

logging.getLogger("pyrogram").setLevel(logging.ERROR)

from pyrogram import Client, errors

from tg_export import (
    display_name,
    export_chat,
    fetch_topics,
    make_client,
    resolve_entity,
)
from tg_utils import (
    State,
    auto_folder_name,
    env,
    format_date_mask,
    load_env,
    normalize_chat_ref,
)

APP_TITLE = "Экспорт Telegram: чаты и темы"
SESSION_DEFAULT = ".sessions/tg_export"
OUT_DEFAULT = "data"
GUI_STATE_FILE = Path(__file__).with_name("gui_state.json")


class GuiState:
    """Небольшой JSON-файл: телефон, папка, списки чатов и тем между запусками."""

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {}
        try:
            if path.is_file():
                loaded = json.loads(path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    self.data = loaded
        except (OSError, ValueError):
            self.data = {}

    def get(self, key: str, default: Any = None) -> Any:
        value = self.data.get(key)
        return default if value is None else value

    def set(self, key: str, value: Any) -> None:
        self.data[key] = value

    def save(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(self.data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError:
            pass


class LoginStep(Exception):
    """Не ошибка, а следующий шаг входа (ввести код/пароль)."""


class QueueWriter:
    """Подмена stdout: строки экспорта уходят в очередь GUI."""

    def __init__(self, events: queue.Queue):
        self.events = events

    def write(self, text: str) -> None:
        if text:
            self.events.put(("log", str(text)))

    def flush(self) -> None:
        pass


class Bridge:
    """Отдельный поток с event loop, в котором живёт Pyrogram-клиент."""

    def __init__(self, events: queue.Queue, session_path: str):
        self.events = events
        self.session_path = session_path
        self.loop = asyncio.new_event_loop()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        self.client: Optional[Client] = None
        self.code_hash: Optional[str] = None
        self.phone: Optional[str] = None
        self.proxy_used: Optional[str] = None

    def _run(self) -> None:
        asyncio.set_event_loop(self.loop)
        self.loop.run_forever()

    def submit(self, coro, on_done: Optional[Callable[[Any, Optional[BaseException]], None]] = None) -> None:
        future = asyncio.run_coroutine_threadsafe(coro, self.loop)

        def done(fut) -> None:
            try:
                result = fut.result()
                error = None
            except BaseException as exc:  # noqa: BLE001
                result, error = None, exc
            self.events.put(("done", on_done, result, error))

        future.add_done_callback(done)

    def stop(self) -> None:
        try:
            if self.client is not None and self.client.is_connected:
                asyncio.run_coroutine_threadsafe(self.client.disconnect(), self.loop)
        except Exception:  # noqa: BLE001
            pass
        self.loop.call_soon_threadsafe(self.loop.stop)

    def _require(self) -> Client:
        if self.client is None or not self.client.is_connected:
            raise RuntimeError("Сначала войдите в аккаунт (кнопка «Войти»).")
        return self.client

    async def login(self, phone: str, code: str, password: str, proxy: Optional[str]):
        args = argparse.Namespace(session=self.session_path, proxy=proxy)
        if self.client is None or proxy != self.proxy_used:
            if self.client is not None:
                await self.client.disconnect()
            self.client = make_client(args)
            self.proxy_used = proxy
        client = self.client
        if not client.is_connected:
            await asyncio.wait_for(client.connect(), timeout=60)

        try:
            me = await client.get_me()
            self.code_hash = None
            return me
        except errors.Unauthorized:
            pass

        if not phone:
            raise LoginStep("Введите номер телефона (с кодом страны) и нажмите «Войти».")
        if not self.code_hash:
            sent = await client.send_code(phone)
            self.code_hash = getattr(sent, "phone_code_hash", None)
            self.phone = phone
            raise LoginStep("Код отправлен в Telegram. Введите код и нажмите «Войти» ещё раз.")

        try:
            await client.sign_in(self.phone, self.code_hash, code)
        except errors.SessionPasswordNeeded:
            if not password:
                raise LoginStep("Включена двухфакторная защита: введите пароль 2FA.")
            await client.check_password(password)
        me = await client.get_me()
        self.code_hash = None
        return me

    async def list_chats(self, limit: int = 200) -> list[dict[str, Any]]:
        client = self._require()
        items: list[dict[str, Any]] = []
        async for dialog in client.get_dialogs(limit=limit):
            chat = dialog.chat
            username = getattr(chat, "username", None)
            kind = getattr(getattr(chat, "type", None), "value", "")
            items.append(
                {
                    "ref": ("@" + username) if username else chat.id,
                    "name": display_name(chat) or str(chat.id),
                    "type": kind,
                }
            )
        return items

    async def list_topics(self, ref: str) -> dict[str, Any]:
        client = self._require()
        entity = await resolve_entity(client, normalize_chat_ref(ref))
        topics = await fetch_topics(client, entity)
        return {"entity": display_name(entity), "topics": topics}

    async def export(self, args: argparse.Namespace, target_dir: Optional[Path] = None) -> str:
        client = self._require()
        sem = asyncio.Semaphore(1)
        out_dir = Path(args.out)
        out_dir.mkdir(parents=True, exist_ok=True)
        target = Path(target_dir) if target_dir is not None else None
        if target is not None:
            target.mkdir(parents=True, exist_ok=True)
        state = State(out_dir / ".state.json")
        writer = QueueWriter(self.events)
        ref = normalize_chat_ref(args.chat[0])

        def progress(title: str, done: int, finished: bool) -> None:
            self.events.put(("progress", title, done, finished))

        with contextlib.redirect_stdout(writer), contextlib.redirect_stderr(writer):
            await export_chat(
                client, ref, args, out_dir, state, sem, progress=progress, target_dir=target
            )
        state.save()
        return str((target or out_dir).resolve())


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.root.title(APP_TITLE)
        self.root.geometry("1000x880")
        self.root.minsize(900, 760)
        self.events: queue.Queue = queue.Queue()
        self.session_path = env("TG_SESSION", SESSION_DEFAULT)
        self.bridge = Bridge(self.events, self.session_path)
        self.gui_state = GuiState(GUI_STATE_FILE)
        self.chat_items: list[dict[str, Any]] = []
        self.topic_ids: list[int] = []
        self.topic_titles: list[str] = []
        self._topics_cache: dict[str, dict[str, str]] = {}
        self.action_buttons: list[ttk.Button] = []
        self._build()
        self._restore_state()
        self._poll_id = self.root.after(120, self._poll)
        self.root.protocol("WM_DELETE_WINDOW", self.close)

    def _button(self, parent, text: str, command, **kwargs) -> ttk.Button:
        button = ttk.Button(parent, text=text, command=command, **kwargs)
        self.action_buttons.append(button)
        return button

    def _build(self) -> None:
        main = ttk.Frame(self.root, padding=10)
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)

        # --- аккаунт ---
        account = ttk.LabelFrame(main, text="Аккаунт", padding=8)
        account.grid(row=0, column=0, sticky="ew", pady=(0, 8))
        account.columnconfigure(1, weight=1)

        ttk.Label(account, text="Телефон").grid(row=0, column=0, sticky="w")
        self.phone_var = tk.StringVar()
        ttk.Entry(account, textvariable=self.phone_var).grid(row=0, column=1, sticky="ew", padx=6)
        self._button(account, "Войти", self.on_login).grid(row=0, column=2, sticky="w")

        code_frame = ttk.Frame(account)
        code_frame.grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ttk.Label(code_frame, text="Код").pack(side="left")
        self.code_var = tk.StringVar()
        ttk.Entry(code_frame, textvariable=self.code_var, width=10).pack(side="left", padx=(4, 12))
        ttk.Label(code_frame, text="2FA").pack(side="left")
        self.pass_var = tk.StringVar()
        ttk.Entry(code_frame, textvariable=self.pass_var, width=12, show="*").pack(
            side="left", padx=(4, 0)
        )

        ttk.Label(
            account,
            text="Если после входа система запрашивает код или двухфакторную аутентификацию — "
            "введите нужные данные и снова нажмите «Войти».",
            foreground="#666",
            wraplength=840,
            justify="left",
        ).grid(row=2, column=0, columnspan=4, sticky="w", pady=(6, 0))

        self.status_var = tk.StringVar(value="Не подключено")
        ttk.Label(account, textvariable=self.status_var, foreground="#555").grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(6, 0)
        )

        ttk.Label(account, text="Прокси").grid(row=4, column=0, sticky="w", pady=(6, 0))
        self.proxy_var = tk.StringVar(value=env("TG_PROXY", "") or "")
        ttk.Entry(account, textvariable=self.proxy_var).grid(
            row=4, column=1, columnspan=3, sticky="ew", padx=6, pady=(6, 0)
        )
        ttk.Label(account, text="socks5://host:port — если Telegram недоступен", foreground="#888").grid(
            row=5, column=1, columnspan=3, sticky="w", padx=6
        )

        # --- чат ---
        chat_frame = ttk.LabelFrame(main, text="Чат", padding=8)
        chat_frame.grid(row=1, column=0, sticky="ew", pady=(0, 8))
        chat_frame.columnconfigure(1, weight=1)

        ttk.Label(chat_frame, text="Ссылка / id").grid(row=0, column=0, sticky="w")
        self.chat_var = tk.StringVar()
        ttk.Entry(chat_frame, textvariable=self.chat_var).grid(row=0, column=1, sticky="ew", padx=6)
        self._button(chat_frame, "Список чатов", self.on_chats).grid(row=0, column=2, padx=4)
        self._button(chat_frame, "Темы", self.on_topics).grid(row=0, column=3)

        chat_list_frame = ttk.Frame(chat_frame)
        chat_list_frame.grid(row=1, column=0, columnspan=4, sticky="nsew", pady=(6, 0))
        chat_list_frame.columnconfigure(0, weight=1)
        self.chats_list = tk.Listbox(chat_list_frame, height=6, exportselection=False)
        self.chats_list.grid(row=0, column=0, sticky="nsew")
        chat_scroll = ttk.Scrollbar(chat_list_frame, orient="vertical", command=self.chats_list.yview)
        chat_scroll.grid(row=0, column=1, sticky="ns")
        self.chats_list.configure(yscrollcommand=chat_scroll.set)
        self.chats_list.bind("<<ListboxSelect>>", self.on_chat_pick)

        # --- темы ---
        topics_frame = ttk.LabelFrame(main, text="Темы (не выбрано — все темы)", padding=8)
        topics_frame.grid(row=2, column=0, sticky="ew", pady=(0, 8))
        topics_frame.columnconfigure(0, weight=1)
        topics_list_frame = ttk.Frame(topics_frame)
        topics_list_frame.grid(row=0, column=0, columnspan=3, sticky="nsew")
        topics_list_frame.columnconfigure(0, weight=1)
        self.topics_list = tk.Listbox(
            topics_list_frame, height=7, selectmode=tk.EXTENDED, exportselection=False
        )
        self.topics_list.grid(row=0, column=0, sticky="nsew")
        topics_scroll = ttk.Scrollbar(topics_list_frame, orient="vertical", command=self.topics_list.yview)
        topics_scroll.grid(row=0, column=1, sticky="ns")
        self.topics_list.configure(yscrollcommand=topics_scroll.set)
        self._button(topics_frame, "Выбрать все", lambda: self.topics_list.select_set(0, tk.END)).grid(
            row=1, column=0, sticky="w", pady=(4, 0)
        )
        self._button(topics_frame, "Снять выбор", lambda: self.topics_list.select_clear(0, tk.END)).grid(
            row=1, column=1, sticky="w", pady=(4, 0)
        )

        # --- экспорт ---
        exp = ttk.LabelFrame(main, text="Экспорт", padding=8)
        exp.grid(row=3, column=0, sticky="ew", pady=(0, 8))
        exp.columnconfigure(1, weight=1)

        ttk.Label(exp, text="Корень").grid(row=0, column=0, sticky="w")
        self.out_var = tk.StringVar(value=env("TG_OUT", OUT_DEFAULT))
        ttk.Entry(exp, textvariable=self.out_var).grid(row=0, column=1, sticky="ew", padx=6)
        self._button(exp, "Обзор…", self.on_pick_dir).grid(row=0, column=2)

        ttk.Label(exp, text="Папка:").grid(row=1, column=0, sticky="w", pady=(4, 0))
        self.folder_var = tk.StringVar(value=OUT_DEFAULT)
        ttk.Label(exp, textvariable=self.folder_var, foreground="#444").grid(
            row=1, column=1, columnspan=2, sticky="w", padx=6, pady=(4, 0)
        )

        formats_frame = ttk.Frame(exp)
        formats_frame.grid(row=2, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(formats_frame, text="Форматы:").pack(side="left")
        self.format_vars = {"csv": tk.BooleanVar(value=True), "md": tk.BooleanVar(), "xlsx": tk.BooleanVar()}
        for name, var in self.format_vars.items():
            ttk.Checkbutton(formats_frame, text=name, variable=var).pack(side="left", padx=(8, 0))

        options = ttk.Frame(exp)
        options.grid(row=3, column=0, columnspan=3, sticky="w", pady=(6, 0))
        self.split_var = tk.BooleanVar()
        self.full_var = tk.BooleanVar()
        self.service_var = tk.BooleanVar()
        ttk.Checkbutton(options, text="отдельные файлы тем", variable=self.split_var).pack(side="left")
        ttk.Checkbutton(options, text="полная перевыгрузка", variable=self.full_var).pack(side="left", padx=(12, 0))
        ttk.Checkbutton(options, text="сервисные", variable=self.service_var).pack(side="left", padx=(12, 0))

        dates = ttk.Frame(exp)
        dates.grid(row=4, column=0, columnspan=3, sticky="w", pady=(6, 0))
        ttk.Label(dates, text="С даты").pack(side="left")
        self.since_var = tk.StringVar()
        self.since_entry = ttk.Entry(dates, textvariable=self.since_var, width=12)
        self.since_entry.pack(side="left", padx=(4, 12))
        self._attach_date_mask(self.since_var, self.since_entry)
        ttk.Label(dates, text="По дату").pack(side="left")
        self.until_var = tk.StringVar()
        self.until_entry = ttk.Entry(dates, textvariable=self.until_var, width=12)
        self.until_entry.pack(side="left", padx=(4, 12))
        self._attach_date_mask(self.until_var, self.until_entry)
        ttk.Label(dates, text="Лимит").pack(side="left")
        self.limit_var = tk.IntVar(value=0)
        ttk.Spinbox(dates, from_=0, to=10_000_000, increment=100, width=10, textvariable=self.limit_var).pack(
            side="left", padx=(4, 0)
        )

        actions = ttk.Frame(exp)
        actions.grid(row=5, column=0, columnspan=3, sticky="ew", pady=(8, 0))
        self._button(actions, "Экспортировать", self.on_export).pack(side="left")

        # --- лог ---
        log_frame = ttk.LabelFrame(main, text="Лог", padding=4)
        log_frame.grid(row=4, column=0, sticky="nsew")
        log_frame.columnconfigure(0, weight=1)
        log_frame.rowconfigure(0, weight=1)
        self.log_text = tk.Text(log_frame, height=12, wrap="word", state="disabled")
        self.log_text.grid(row=0, column=0, sticky="nsew")
        log_scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview)
        log_scroll.grid(row=0, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=log_scroll.set)

        self.status_line = ttk.Label(main, text="Готов к работе", foreground="#333")
        self.status_line.grid(row=5, column=0, sticky="ew", pady=(6, 0))

        self.chat_var.trace_add("write", lambda *_args: self._update_folder_label())
        self.out_var.trace_add("write", lambda *_args: self._update_folder_label())
        self.since_var.trace_add("write", lambda *_args: self._update_folder_label())
        self.until_var.trace_add("write", lambda *_args: self._update_folder_label())
        self.topics_list.bind("<<ListboxSelect>>", lambda _event: self._update_folder_label())
        self._bind_clipboard_shortcuts()

        self.root.rowconfigure(0, weight=1)

    # ------------------------------------------------------------------
    # Сохранение состояния и вспомогательные методы
    # ------------------------------------------------------------------

    def _restore_state(self) -> None:
        self.phone_var.set(self.gui_state.get("phone", ""))
        self.out_var.set(self.gui_state.get("out", env("TG_OUT", OUT_DEFAULT)))
        self.chat_items = list(self.gui_state.get("chats", []) or [])
        self._fill_chats()
        self._topics_cache = dict(self.gui_state.get("topics", {}) or {})
        chat_ref = str(self.gui_state.get("chat", "") or "")
        if chat_ref:
            self.chat_var.set(chat_ref)
            self._show_topics(self._topics_cache.get(chat_ref, {}))
        self._update_folder_label()

    def _save_state(self) -> None:
        self.gui_state.set("phone", self.phone_var.get().strip())
        self.gui_state.set("out", self.out_var.get().strip())
        self.gui_state.set("chat", self.chat_var.get().strip())
        self.gui_state.set("chats", self.chat_items)
        self.gui_state.set("topics", self._topics_cache)
        self.gui_state.save()

    def _fill_chats(self) -> None:
        self.chats_list.delete(0, tk.END)
        for item in self.chat_items:
            self.chats_list.insert(tk.END, f"{item.get('name', '')}  [{item.get('type', '')}]")

    def _show_topics(self, topics: dict[str, str]) -> None:
        self.topics_list.delete(0, tk.END)
        self.topic_ids = []
        self.topic_titles = []
        try:
            items = sorted(((int(key), value) for key, value in topics.items()), key=lambda pair: pair[0])
        except (TypeError, ValueError):
            items = [(key, value) for key, value in topics.items()]
        for topic_id, title in items:
            self.topics_list.insert(tk.END, f"{int(topic_id):>8}  {title}")
            self.topic_ids.append(int(topic_id))
            self.topic_titles.append(str(title))

    def _period_text(self) -> Optional[str]:
        since = format_date_mask(self.since_var.get()).strip()
        until = format_date_mask(self.until_var.get()).strip()
        if since and until:
            return f"{since}-{until}"
        if since:
            return f"с_{since}"
        if until:
            return f"по_{until}"
        return None

    def _update_folder_label(self) -> None:
        ref = self.chat_var.get().strip()
        root = self.out_var.get().strip() or OUT_DEFAULT
        chat_name = ref
        for item in self.chat_items:
            if str(item.get("ref")) == ref:
                chat_name = item.get("name") or ref
                break
        if not ref:
            self.folder_var.set(root)
            return
        selected = [self.topic_titles[index] for index in self.topics_list.curselection()]
        self.folder_var.set(str(Path(root) / auto_folder_name(chat_name, selected, self._period_text())))

    def _attach_date_mask(self, var: tk.StringVar, entry: ttk.Entry) -> None:
        def on_write(*_args) -> None:
            formatted = format_date_mask(var.get())
            if formatted != var.get():
                var.set(formatted)
                entry.icursor("end")

        var.trace_add("write", on_write)

    def _bind_clipboard_shortcuts(self) -> None:
        """Ctrl+C/V/X в любой раскладке.

        На русской раскладке keysym буквы — кириллический (или неизвестный
        Tk), поэтому дополнительно ориентируемся на keycode (VK в Windows):
        C=67, V=86, X=88 одинаковы для английской и русской раскладок.
        """
        self.root.bind_all("<Control-KeyPress>", self._on_ctrl_key)

    def _on_ctrl_key(self, event) -> Optional[str]:
        keycode = getattr(event, "keycode", None)
        keysym = (getattr(event, "keysym", "") or "").lower()
        # Латинские Ctrl+C/V/X обрабатывает сам Tk — не мешаем.
        if keysym in {"c", "v", "x"}:
            return None
        if keycode == 67 or keysym in {"cyrillic_es"}:
            return self._clipboard_action(event, "<<Copy>>")
        if keycode == 86 or keysym in {"cyrillic_em"}:
            return self._clipboard_action(event, "<<Paste>>")
        if keycode == 88 or keysym in {"cyrillic_che"}:
            return self._clipboard_action(event, "<<Cut>>")
        return None

    @staticmethod
    def _clipboard_action(event, sequence: str) -> str:
        try:
            event.widget.event_generate(sequence)
        except tk.TclError:
            pass
        return "break"

    def _poll(self) -> None:
        try:
            if not self.root.winfo_exists():
                return
        except tk.TclError:
            return
        try:
            while True:
                event = self.events.get_nowait()
                if event[0] == "log":
                    self._append_log(event[1])
                elif event[0] == "progress":
                    self._on_progress(*event[1:])
                elif event[0] == "done":
                    _, callback, result, error = event
                    if callback:
                        callback(result, error)
        except queue.Empty:
            pass
        self._poll_id = self.root.after(120, self._poll)

    def _append_log(self, text: str) -> None:
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text)
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _set_busy(self, busy: bool) -> None:
        self.root.configure(cursor="watch" if busy else "")
        state = "disabled" if busy else "normal"
        for button in self.action_buttons:
            button.configure(state=state)

    # ------------------------------------------------------------------
    # Обработчики
    # ------------------------------------------------------------------

    def on_login(self) -> None:
        self.status_var.set("Подключаюсь к Telegram…")
        self._set_busy(True)
        self.bridge.submit(
            self.bridge.login(
                self.phone_var.get().strip(),
                self.code_var.get().strip(),
                self.pass_var.get(),
                self.proxy_var.get().strip() or None,
            ),
            self._on_login_done,
        )

    def _on_login_done(self, result, error) -> None:
        self._set_busy(False)
        if isinstance(error, LoginStep):
            self.status_var.set(str(error))
            self._append_log(str(error) + "\n")
            return
        if error is not None:
            if isinstance(error, errors.ApiIdInvalid):
                messagebox.showerror(
                    "Ошибка ключей",
                    "Telegram отклонил api_id/api_hash из .env.\n\n"
                    "Удалите строки TG_API_ID и TG_API_HASH из .env (или сам файл) —\n"
                    "тогда будут использованы встроенные ключи Telegram Desktop.",
                )
            else:
                messagebox.showerror("Ошибка входа", str(error))
            self.status_var.set(f"Ошибка: {error}")
            return
        username = getattr(result, "username", None)
        suffix = f" (@{username})" if username else ""
        text = f"Вошли: {display_name(result)}{suffix}"
        self.status_var.set(text)
        self._append_log(text + "\n")

    def on_chats(self) -> None:
        self._set_busy(True)
        self.bridge.submit(self.bridge.list_chats(), self._on_chats_done)

    def _on_chats_done(self, result, error) -> None:
        self._set_busy(False)
        if error is not None:
            messagebox.showerror("Список чатов", str(error))
            return
        self.chat_items = list(result or [])
        self._fill_chats()
        self._append_log(f"Диалогов: {len(self.chat_items)}\n")
        self._save_state()

    def on_chat_pick(self, _event=None) -> None:
        selection = self.chats_list.curselection()
        if not selection:
            return
        index = selection[0]
        if index < len(self.chat_items):
            ref = str(self.chat_items[index]["ref"])
            self.chat_var.set(ref)
            self._show_topics(self._topics_cache.get(ref, {}))
            self._save_state()

    def on_topics(self) -> None:
        ref = self.chat_var.get().strip()
        if not ref:
            messagebox.showinfo("Темы", "Укажите чат: @username, ссылку t.me/… или id.")
            return
        self._set_busy(True)
        self.bridge.submit(self.bridge.list_topics(ref), self._on_topics_done)

    def _on_topics_done(self, result, error) -> None:
        self._set_busy(False)
        if error is not None:
            messagebox.showerror("Темы", str(error))
            return
        topics = (result or {}).get("topics") or {}
        ref = self.chat_var.get().strip()
        self._topics_cache[ref] = {str(key): value for key, value in topics.items()}
        self._show_topics(topics)
        self._save_state()
        entity = (result or {}).get("entity") or ""
        if topics:
            self._append_log(f"{entity}: тем {len(topics)}\n")
        else:
            self._append_log(f"{entity}: тем не найдено (не форум или нет доступа)\n")

    def on_pick_dir(self) -> None:
        chosen = filedialog.askdirectory(initialdir=self.out_var.get() or ".")
        if chosen:
            self.out_var.set(chosen)

    def on_export(self) -> None:
        chat = self.chat_var.get().strip()
        if not chat:
            messagebox.showinfo("Экспорт", "Укажите чат: @username, ссылку t.me/… или id.")
            return
        formats = ["jsonl"] + [name for name, var in self.format_vars.items() if var.get()]
        split = self.split_var.get()
        if split and any(fmt != "jsonl" for fmt in formats):
            messagebox.showerror(
                "Экспорт", "«Отдельные файлы тем» работает только с JSONL: снимите CSV/MD/XLSX."
            )
            return
        selected = [self.topic_ids[index] for index in self.topics_list.curselection()]
        topic = ",".join(str(topic_id) for topic_id in selected) if selected else "all"
        try:
            limit = int(self.limit_var.get() or 0)
        except (tk.TclError, ValueError):
            limit = 0

        args = argparse.Namespace(
            chat=[chat],
            chat_file=None,
            topic=topic,
            split_topics=split,
            format=formats,
            since=self.since_var.get().strip() or None,
            until=self.until_var.get().strip() or None,
            limit=limit,
            workers=1,
            full=self.full_var.get(),
            include_service=self.service_var.get(),
            no_forums=False,
            quiet=False,
            out=self.out_var.get().strip() or OUT_DEFAULT,
            session=self.session_path,
            proxy=self.proxy_var.get().strip() or None,
        )
        folder = self.folder_var.get().strip()
        target = Path(folder) if folder else Path(self.out_var.get().strip() or OUT_DEFAULT)
        self._save_state()
        self._append_log(f"\n=== Экспорт {chat} ({', '.join(formats)}) ===\n")
        self.status_line.configure(text="Скачано: 0 сообщений")
        self._set_busy(True)
        self.bridge.submit(self.bridge.export(args, target), self._on_export_done)

    def _on_progress(self, title: str, done: int, finished: bool) -> None:
        text = f"Скачано: {done} сообщений"
        if finished:
            text += " — готово"
        self.status_line.configure(text=text)

    def _on_export_done(self, result, error) -> None:
        self._set_busy(False)
        if error is not None:
            self.status_line.configure(text=f"Ошибка: {error}")
            self._append_log(f"Ошибка: {error}\n")
            messagebox.showerror("Экспорт", str(error))
            return
        self._append_log(f"Готово: {result}\n")

    def close(self) -> None:
        self._save_state()
        if getattr(self, "_poll_id", None):
            try:
                self.root.after_cancel(self._poll_id)
            except tk.TclError:
                pass
            self._poll_id = None
        self.bridge.stop()
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def run() -> int:
    load_env()
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except tk.TclError:
        pass
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    if sys.argv[1:] and sys.argv[1] in {"-h", "--help"}:
        print("Графический интерфейс экспорта чатов и тем Telegram.")
        print("Запуск: python tg_gui.py  (или telegram_export.bat, python tg_export.py gui)")
        raise SystemExit(0)
    raise SystemExit(run())
