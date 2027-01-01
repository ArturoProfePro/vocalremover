"""Telegram-бот: YouTube-ссылка или аудиофайл -> минус, с регулировкой вокала/громкости."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
import shutil
import sys
import time
import traceback
import uuid
from dataclasses import asdict, dataclass, fields, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .audio import (
    encode_audio,
    encode_vocals_mp3,
    mix_stems,
    prepare_local_audio,
    render_minus,
)
from .config import (
    DEFAULT_PROFILE,
    PROFILES,
    BotOptions,
    ConfigError,
    RemoteOptions,
    RenderSettings,
    effective_model_summary,
    load_config,
    resolve_settings,
    validate_settings,
)
from .remote_client import RemoteClient, RemoteError
from .separate import (
    SeparatedStems,
    configure_device_env,
    list_ensemble_presets,
    resolve_model_name,
    search_models,
    separate,
)
from .youtube import _clean_url, download_audio, sanitize_filename

logger = logging.getLogger("vocalremover.bot")

URL_RE = re.compile(r"https?://\S+|(?:www\.)?(?:youtube\.com|youtu\.be|music\.youtube\.com)/\S+", re.I)
AUDIO_EXTENSIONS = {".wav", ".mp3", ".flac", ".ogg", ".oga", ".opus", ".m4a", ".aac", ".aiff", ".webm"}
MIME_EXT = {
    "audio/mpeg": ".mp3",
    "audio/mp3": ".mp3",
    "audio/wav": ".wav",
    "audio/x-wav": ".wav",
    "audio/ogg": ".ogg",
    "audio/opus": ".opus",
    "audio/mp4": ".m4a",
    "audio/x-m4a": ".m4a",
    "audio/flac": ".flac",
    "audio/aac": ".aac",
}
BITRATES = ("128k", "192k", "256k", "320k")


@dataclass
class UserSettings:
    """Персональные настройки чата (сохраняются в JSON)."""

    profile: str = DEFAULT_PROFILE
    model: list[str] | None = None
    ensemble_preset: str | None = None
    vocal_bleed: float = 0.0
    gain_db: float = 0.0
    bitrate: str = "320k"
    keep_vocals: bool = False

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class UserStore:
    """Хранилище пользовательских настроек в state_dir/bot_state.json."""

    def __init__(self, state_dir: Path, defaults: UserSettings) -> None:
        self.state_dir = state_dir
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.path = self.state_dir / "bot_state.json"
        self.defaults = defaults
        self._users: dict[str, dict[str, Any]] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            users = raw.get("users", {})
            if isinstance(users, dict):
                self._users = users
        except Exception as exc:
            logger.warning("Не удалось прочитать %s: %s", self.path, exc)

    def _save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps({"users": self._users}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def get(self, chat_id: int) -> UserSettings:
        raw = self._users.get(str(chat_id))
        if not isinstance(raw, dict):
            return replace(self.defaults, model=list(self.defaults.model) if self.defaults.model else None)
        result = replace(self.defaults, model=list(self.defaults.model) if self.defaults.model else None)
        try:
            valid_fields = {f.name for f in fields(UserSettings) if not f.name.startswith("_")}
            data = {k: v for k, v in raw.items() if k in valid_fields}
            if "profile" in data and data["profile"] not in PROFILES:
                data.pop("profile")
            if "bitrate" in data and data["bitrate"] not in BITRATES:
                data.pop("bitrate")
            if "vocal_bleed" in data:
                data["vocal_bleed"] = max(0.0, min(100.0, float(data["vocal_bleed"])))
            if "gain_db" in data:
                data["gain_db"] = max(-24.0, min(12.0, float(data["gain_db"])))
            if "model" in data:
                m = data["model"]
                if m is None:
                    data["model"] = None
                elif isinstance(m, str):
                    data["model"] = [m]
                elif isinstance(m, list):
                    data["model"] = [str(x) for x in m]
                else:
                    data.pop("model")
            if "ensemble_preset" in data and not isinstance(data["ensemble_preset"], (str, type(None))):
                data.pop("ensemble_preset")
            if "keep_vocals" in data:
                data["keep_vocals"] = bool(data["keep_vocals"])
            result = replace(result, **data)
        except Exception as exc:
            logger.warning("Игнорирую битые настройки чата %s: %s", chat_id, exc)
        return result

    def save(self, chat_id: int, settings: UserSettings) -> None:
        self._users[str(chat_id)] = settings.to_dict()
        self._save()


@dataclass
class JobMeta:
    job_id: str
    chat_id: int
    title: str
    created_at: float
    model_summary: str
    profile: str
    vocal_bleed: float
    gain_db: float
    bitrate: str
    output_file: str = "minus.mp3"

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "JobMeta":
        return cls(
            job_id=str(data["job_id"]),
            chat_id=int(data["chat_id"]),
            title=str(data.get("title", "track")),
            created_at=float(data.get("created_at", 0)),
            model_summary=str(data.get("model_summary", "")),
            profile=str(data.get("profile", DEFAULT_PROFILE)),
            vocal_bleed=float(data.get("vocal_bleed", 0)),
            gain_db=float(data.get("gain_db", 0)),
            bitrate=str(data.get("bitrate", "320k")),
            output_file=str(data.get("output_file", "minus.mp3")),
        )


class JobStore:
    """Кеш разделённых стемов и результатов, чтобы менять микс без повторного разделения."""

    def __init__(self, jobs_dir: Path, ttl_hours: float) -> None:
        self.jobs_dir = jobs_dir
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.ttl_seconds = ttl_hours * 3600.0

    def job_dir(self, job_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{8}", job_id):
            raise ValueError("Некорректный id задачи")
        return self.jobs_dir / job_id

    def save_meta(self, meta: JobMeta) -> None:
        job_dir = self.job_dir(meta.job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        tmp = job_dir / "meta.tmp"
        tmp.write_text(json.dumps(asdict(meta), ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(job_dir / "meta.json")

    def load_meta(self, job_id: str) -> JobMeta | None:
        meta_path = self.job_dir(job_id) / "meta.json"
        if not meta_path.exists():
            return None
        try:
            return JobMeta.from_dict(json.loads(meta_path.read_text(encoding="utf-8")))
        except Exception:
            return None

    def delete(self, job_id: str) -> None:
        shutil.rmtree(self.job_dir(job_id), ignore_errors=True)

    def cleanup(self) -> None:
        now = time.time()
        if not self.jobs_dir.exists():
            return
        for child in self.jobs_dir.iterdir():
            if not child.is_dir():
                continue
            meta = self.load_meta(child.name)
            created = meta.created_at if meta else child.stat().st_mtime
            if now - created > self.ttl_seconds:
                shutil.rmtree(child, ignore_errors=True)


def _move_into(src: Path, dst: Path) -> Path:
    dst.parent.mkdir(parents=True, exist_ok=True)
    if src.resolve() == dst.resolve():
        return dst
    shutil.move(str(src), str(dst))
    return dst


def _shorten(text: str, limit: int) -> str:
    text = " ".join(text.split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def format_job_caption(meta: JobMeta) -> str:
    return (
        f"🎵 {_shorten(meta.title, 150)} — минус\n"
        f"Модель: {_shorten(meta.model_summary, 180)}\n"
        f"Остаток вокала: {meta.vocal_bleed:g}% · Громкость: {meta.gain_db:+g} dB · {meta.bitrate}"
    )


def job_keyboard(job_id: str, meta: JobMeta) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup

    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("🎤 −5%", callback_data=f"j|b|-|{job_id}"),
                InlineKeyboardButton(f"Вокал: {meta.vocal_bleed:g}%", callback_data="j|noop"),
                InlineKeyboardButton("🎤 +5%", callback_data=f"j|b|+|{job_id}"),
            ],
            [
                InlineKeyboardButton("🔉 −2 dB", callback_data=f"j|g|-|{job_id}"),
                InlineKeyboardButton(f"Громкость: {meta.gain_db:+g} dB", callback_data="j|noop"),
                InlineKeyboardButton("🔊 +2 dB", callback_data=f"j|g|+|{job_id}"),
            ],
            [
                InlineKeyboardButton("🎵 Скачать вокал", callback_data=f"j|v|{job_id}"),
                InlineKeyboardButton("🗑 Закрыть", callback_data=f"j|d|{job_id}"),
            ],
        ]
    )


class VocalRemoverBot:
    def __init__(
        self,
        base_settings: RenderSettings,
        options: BotOptions,
        remote_options: RemoteOptions | None = None,
    ) -> None:
        self.base_settings = validate_settings(base_settings)
        self.options = options
        self.admin_ids = list(options.admin_users) if options.admin_users else list(options.allowed_users)
        self.remote = remote_options or RemoteOptions()
        self.base_effective = resolve_settings(self.base_settings)
        self.defaults = self._make_defaults()
        self.users = UserStore(options.state_dir, self.defaults)
        self.jobs = JobStore(options.jobs_dir, options.job_ttl_hours)
        self.job_lock = asyncio.Lock()
        self.render_lock = asyncio.Lock()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._last_cleanup = 0.0
        self.work_root = Path(options.jobs_dir).parent / "work"
        self.remote_client: RemoteClient | None = None
        if self.remote.backend == "colab":
            self.remote_client = RemoteClient(
                self.remote.server_url,
                self.remote.admin_token,
                worker_token=self.remote.worker_token,
            )

    def _make_defaults(self) -> UserSettings:
        base = self.base_settings
        model = list(base.model) if base.model else None
        ensemble = base.ensemble_preset
        if model and ensemble:
            model = None
        return UserSettings(
            profile=base.profile,
            model=model,
            ensemble_preset=ensemble,
            vocal_bleed=base.vocal_bleed,
            gain_db=base.gain_db,
            bitrate=base.bitrate if base.bitrate in BITRATES else "320k",
            keep_vocals=base.keep_vocals,
        )

    def user_settings_to_render(self, user: UserSettings) -> RenderSettings:
        settings = replace(
            self.base_settings,
            profile=user.profile,
            model=list(user.model) if user.model else [],
            ensemble_preset=user.ensemble_preset,
            vocal_bleed=user.vocal_bleed,
            gain_db=user.gain_db,
            bitrate=user.bitrate,
            keep_vocals=user.keep_vocals,
            format="mp3",
            keep_work=False,
        )
        return resolve_settings(validate_settings(settings))

    # ---------- Telegram guards / helpers ----------

    def _allowed(self, chat_id: int) -> bool:
        return not self.options.allowed_users or chat_id in self.options.allowed_users

    async def _ensure_allowed(self, update: Any) -> bool:
        chat = update.effective_chat
        chat_id = chat.id if chat else (update.effective_user.id if update.effective_user else 0)
        if self._allowed(chat_id):
            return True
        if update.callback_query:
            await update.callback_query.answer("⛔ Доступ ограничен", show_alert=True)
        elif update.effective_message:
            await update.effective_message.reply_text(
                f"⛔ Доступ к боту ограничен.\nВаш chat id: {chat_id}"
            )
        return False

    async def _notify_admins(self, bot: Any, text: str) -> None:
        """Шлёт алерт об ошибке в личку указанным admin_users (по user/chat id)."""
        if not self.admin_ids or bot is None:
            return
        alert = _shorten(text, 3900)
        for admin_id in dict.fromkeys(self.admin_ids):
            try:
                await bot.send_message(chat_id=admin_id, text=alert)
            except Exception as exc:  # noqa: BLE001
                logger.warning("Не удалось отправить алерт админу %s: %s", admin_id, exc)

    async def _maybe_cleanup(self) -> None:
        now = time.time()
        if now - self._last_cleanup < 3600:
            return
        self._last_cleanup = now
        try:
            await asyncio.to_thread(self.jobs.cleanup)
        except Exception:
            logger.exception("Ошибка очистки старых задач")

    async def _reply_or_edit(self, update: Any, text: str, reply_markup: Any = None) -> None:
        if update.callback_query:
            try:
                await update.callback_query.edit_message_text(text=text, reply_markup=reply_markup)
            except Exception:
                pass
        elif update.effective_message:
            await update.effective_message.reply_text(text=text, reply_markup=reply_markup)

    # ---------- UI builders ----------

    def settings_panel(self, chat_id: int) -> tuple[str, Any]:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup

        user = self.users.get(chat_id)
        settings = self.user_settings_to_render(user)
        profile = PROFILES[user.profile]
        backend_line = (
            f"Бэкенд: ☁️ удалённая очередь GPU ({self.remote.server_url})"
            if self.remote.backend == "colab"
            else "Бэкенд: 🖥 локальный GPU/CPU"
        )
        lines = [
            "⚙️ Настройки",
            "",
            f"Профиль: {profile.label} ({user.profile})",
            f"Модель: {_shorten(effective_model_summary(settings), 200)}",
            backend_line,
            f"Остаток вокала: {user.vocal_bleed:g}%  (0% — чистый минус, 100% — оригинал)",
            f"Громкость: {user.gain_db:+g} dB",
            f"Битрейт MP3: {user.bitrate}",
            f"Присылать вокал сразу: {'да' if user.keep_vocals else 'нет'}",
        ]
        if user.model or user.ensemble_preset:
            lines.append("")
            lines.append("Модель переопределена вручную: /model reset или /profile — вернуть профиль.")

        rows = [
            [
                InlineKeyboardButton(
                    ("✅ " if user.profile == name else "") + PROFILES[name].label,
                    callback_data=f"s|profile|{name}",
                )
                for name in PROFILES
            ],
            [
                InlineKeyboardButton("🎤 −5%", callback_data="s|bleed|-"),
                InlineKeyboardButton(f"{user.vocal_bleed:g}%", callback_data="s|noop"),
                InlineKeyboardButton("🎤 +5%", callback_data="s|bleed|+"),
            ],
            [
                InlineKeyboardButton("🔉 −2 dB", callback_data="s|gain|-"),
                InlineKeyboardButton(f"{user.gain_db:+g} dB", callback_data="s|noop"),
                InlineKeyboardButton("🔊 +2 dB", callback_data="s|gain|+"),
            ],
            [
                InlineKeyboardButton(
                    ("✅ " if user.bitrate == br else "") + br,
                    callback_data=f"s|bitrate|{br}",
                )
                for br in ("128k", "192k", "256k", "320k")
            ],
            [
                InlineKeyboardButton(
                    f"🎵 Вокал сразу: {'вкл' if user.keep_vocals else 'выкл'}",
                    callback_data="s|keep|toggle",
                ),
                InlineKeyboardButton("🔄 Сброс", callback_data="s|reset|1"),
            ],
            [InlineKeyboardButton("✖️ Закрыть", callback_data="s|close|1")],
        ]
        return "\n".join(lines), InlineKeyboardMarkup(rows)

    def _webapp_url(self) -> str:
        return (self.options.webapp_url or "").strip()

    @staticmethod
    def help_text() -> str:
        return (
            "🎧 Как пользоваться:\n"
            "1. Пришлите ссылку на YouTube (или аудиофайл до ~19 МБ).\n"
            "2. Бот отделит вокал и пришлёт минус в MP3.\n"
            "3. Под аудио кнопками можно менять остаток вокала (0–100%) и громкость "
            "(−24…+12 dB) без повторного разделения, а также скачать вокал.\n\n"
            "Команды:\n"
            "/app — открыть веб-приложение (Telegram Mini App)\n"
            "/settings — настройки профиля, вокала, громкости и битрейта\n"
            "/profile fast|balanced|quality — профиль качества\n"
            "/bleed 0..100 — оставить N% вокала в минусе\n"
            "/gain -12..12 — громкость минуса в дБ\n"
            "/model <имя/файл> — своя модель (см. /models)\n"
            "/models [запрос] — список моделей\n"
            "/preset <имя> — готовый ансамбль (см. /presets)\n"
            "/presets [запрос] — список ансамблей\n"
            "/reset — сбросить настройки\n"
            "/colab — статус очереди разделения (VPS)\n"
            "/id — показать chat id"
        )

    def start_keyboard(self) -> Any:
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

        rows: list[list[Any]] = []
        webapp_url = self._webapp_url()
        if webapp_url:
            rows.append(
                [
                    InlineKeyboardButton(
                        "🎵 Открыть приложение", web_app=WebAppInfo(url=webapp_url)
                    )
                ]
            )
        rows.extend(
            [
                [
                    InlineKeyboardButton("⚙️ Настройки", callback_data="m|settings|1"),
                    InlineKeyboardButton("❔ Помощь", callback_data="m|help|1"),
                ],
                [
                    InlineKeyboardButton("⚡ Быстро", callback_data="s|profile|fast"),
                    InlineKeyboardButton("⚖️ Баланс", callback_data="s|profile|balanced"),
                    InlineKeyboardButton("💎 Максимум", callback_data="s|profile|quality"),
                ],
            ]
        )
        return InlineKeyboardMarkup(rows)

    # ---------- Handlers: commands ----------

    async def cmd_start(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        text = (
            "👋 Привет! Пришлите ссылку на YouTube или аудиофайл — сделаю минус.\n"
            "Можно настроить модель, остаток вокала и громкость в /settings."
        )
        if self._webapp_url():
            text += (
                "\n\n🎵 Веб-приложение «Минусовка» — кнопка в меню чата или команда /app."
            )
        await update.effective_message.reply_text(text, reply_markup=self.start_keyboard())

    async def cmd_app(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        webapp_url = self._webapp_url()
        if not webapp_url:
            await update.effective_message.reply_text(
                "Веб-приложение не настроено: укажите webapp_url в [bot] vocalremover.toml."
            )
            return
        from telegram import InlineKeyboardButton, InlineKeyboardMarkup, WebAppInfo

        keyboard = InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🎵 Открыть приложение", web_app=WebAppInfo(url=webapp_url)
                    )
                ]
            ]
        )
        await update.effective_message.reply_text(
            "🎵 Веб-приложение «Минусовка»\n\n"
            "Загрузите аудиофайл или вставьте ссылку YouTube, выберите профиль, "
            "следите за прогрессом и скачивайте минус и вокал.\n\n"
            "Кнопка «Минусовка» также закреплена в меню чата (слева от поля ввода).",
            reply_markup=keyboard,
        )

    async def cmd_help(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        await update.effective_message.reply_text(self.help_text())

    async def cmd_id(self, update: Any, context: Any) -> None:
        chat = update.effective_chat
        user = update.effective_user
        await update.effective_message.reply_text(
            f"chat_id: {chat.id if chat else '?'}\nuser_id: {user.id if user else '?'}"
        )

    async def cmd_colab(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        if self.remote.backend != "colab" or self.remote_client is None:
            await update.effective_message.reply_text(
                "Бэкенд: локальный GPU/CPU.\n"
                "Чтобы включить on-demand Colab, задайте в vocalremover.toml:\n"
                "[remote]\nbackend = \"colab\"\nserver_url = \"http://127.0.0.1:8791\"\n"
                "admin_token = \"...\"\nworker_token = \"...\""
            )
            return
        try:
            st = await asyncio.to_thread(self.remote_client.status)
        except Exception as exc:
            await update.effective_message.reply_text(f"Colab-очередь недоступна: {_shorten(str(exc), 500)}")
            return
        launcher = st.get("launcher") or {}
        workers = st.get("workers") or []
        lines = [
            "☁️ Очередь разделения (VPS)",
            f"В очереди: {st.get('pending', 0)} · выполняется: {st.get('running', 0)}",
        ]
        if launcher.get("updated_at") and launcher.get("phase") not in {"", "unknown"}:
            lines.append(
                f"Лаунчер: {launcher.get('phase', '?')}"
                + (f" — {launcher.get('message')}" if launcher.get("message") else "")
            )
        lines.append(f"Воркер онлайн: {'да' if st.get('worker_online') else 'нет'}")
        for w in workers:
            if w.get("online"):
                lines.append(f"  • {w.get('gpu_name') or 'GPU'} ({w.get('worker_id')})")
        await update.effective_message.reply_text("\n".join(lines))

    async def cmd_settings(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        text, markup = self.settings_panel(update.effective_chat.id)
        await update.effective_message.reply_text(text, reply_markup=markup)

    async def cmd_profile(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        chat_id = update.effective_chat.id
        args = context.args or []
        user = self.users.get(chat_id)
        if not args:
            lines = [f"Текущий профиль: {PROFILES[user.profile].label} ({user.profile})", ""]
            for name, profile in PROFILES.items():
                lines.append(f"{profile.label} {name}: {profile.description}")
                lines.append(f"  Модели: {profile.model_summary()}")
            lines.append("\nСменить: /profile fast|balanced|quality")
            await update.effective_message.reply_text("\n".join(lines))
            return
        name = args[0].strip().lower()
        if name not in PROFILES:
            await update.effective_message.reply_text(
                f"Неизвестный профиль. Доступны: {', '.join(PROFILES)}"
            )
            return
        user = replace(user, profile=name, model=None, ensemble_preset=None)
        self.users.save(chat_id, user)
        await update.effective_message.reply_text(
            f"Профиль: {PROFILES[name].label} ({name})\nМодели: {PROFILES[name].model_summary()}"
        )

    async def cmd_bleed(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        chat_id = update.effective_chat.id
        user = self.users.get(chat_id)
        args = context.args or []
        if not args:
            await update.effective_message.reply_text(
                f"Остаток вокала: {user.vocal_bleed:g}%.\nЗадать: /bleed 0..100 (0 — чистый минус, 100 — оригинал)"
            )
            return
        try:
            value = float(args[0].replace("%", ""))
        except ValueError:
            await update.effective_message.reply_text("Нужно число от 0 до 100, например: /bleed 10")
            return
        if not (0 <= value <= 100):
            await update.effective_message.reply_text("Значение должно быть в диапазоне 0..100")
            return
        self.users.save(chat_id, replace(user, vocal_bleed=value))
        await update.effective_message.reply_text(f"Остаток вокала: {value:g}%")

    async def cmd_gain(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        chat_id = update.effective_chat.id
        user = self.users.get(chat_id)
        args = context.args or []
        if not args:
            await update.effective_message.reply_text(
                f"Громкость минуса: {user.gain_db:+g} dB.\nЗадать: /gain -12 (от -24 до +12 dB)"
            )
            return
        try:
            value = float(args[0].replace("дб", "").replace("db", "").replace(",", "."))
        except ValueError:
            await update.effective_message.reply_text("Нужно число, например: /gain -3")
            return
        if not (-24 <= value <= 12):
            await update.effective_message.reply_text("Значение должно быть в диапазоне -24..+12 dB")
            return
        self.users.save(chat_id, replace(user, gain_db=value))
        await update.effective_message.reply_text(f"Громкость минуса: {value:+g} dB")

    async def cmd_reset(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        chat_id = update.effective_chat.id
        self.users.save(
            chat_id,
            replace(
                self.defaults,
                model=list(self.defaults.model) if self.defaults.model else None,
            ),
        )
        await update.effective_message.reply_text("Настройки сброшены к значениям по умолчанию. /settings")

    async def cmd_model(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        chat_id = update.effective_chat.id
        user = self.users.get(chat_id)
        args = context.args or []
        if not args:
            settings = self.user_settings_to_render(user)
            await update.effective_message.reply_text(
                f"Текущая модель: {effective_model_summary(settings)}\n\n"
                "Сменить: /model <часть имени или файл>. Список: /models [запрос].\n"
                "Вернуть модель профиля: /model reset"
            )
            return
        query = " ".join(args).strip()
        if query.lower() in {"reset", "default", "сброс"}:
            self.users.save(chat_id, replace(user, model=None, ensemble_preset=None))
            await update.effective_message.reply_text(
                f"Модель сброшена на профиль {PROFILES[user.profile].label}: "
                f"{PROFILES[user.profile].model_summary()}"
            )
            return
        try:
            filename = await asyncio.to_thread(
                resolve_model_name, query, self.base_effective.model_file_dir
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"Не получилось выбрать модель: {exc}")
            return
        self.users.save(chat_id, replace(user, model=[filename], ensemble_preset=None))
        await update.effective_message.reply_text(
            f"Модель: {filename}\nПри первом использовании она скачается в кеш. /settings"
        )

    async def cmd_models(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        query = " ".join(context.args or []).strip()
        try:
            models = await asyncio.to_thread(
                search_models, query, self.base_effective.model_file_dir, 12
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"Не удалось получить список моделей: {exc}")
            return
        if not models:
            await update.effective_message.reply_text("Ничего не нашлось. Попробуйте другой запрос.")
            return
        lines = [f"Модели{f' по запросу «{query}»' if query else ''} (топ {len(models)}):", ""]
        for filename, info in models:
            sdr = info.get("SDR") or {}
            inst = sdr.get("instrumental")
            voc = sdr.get("vocals")
            score_parts = []
            if isinstance(inst, (int, float)):
                score_parts.append(f"inst {inst:.2f}")
            if isinstance(voc, (int, float)):
                score_parts.append(f"voc {voc:.2f}")
            score = f" [{', '.join(score_parts)}]" if score_parts else ""
            lines.append(f"• {filename}{score}\n  {info.get('Name', '')}")
        lines.append("\nВыбрать: /model <файл или запрос>")
        await update.effective_message.reply_text(_shorten("\n".join(lines), 3900))

    async def cmd_presets(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        query = " ".join(context.args or []).strip().lower()
        try:
            presets = await asyncio.to_thread(
                list_ensemble_presets, self.base_effective.model_file_dir
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"Не удалось получить ансамбли: {exc}")
            return
        items = [
            (name, info)
            for name, info in presets.items()
            if not query
            or query in name.lower()
            or query in str(info.get("description", "")).lower()
        ]
        if not items:
            await update.effective_message.reply_text("Ансамбли не найдены.")
            return
        lines = ["Готовые ансамбли audio-separator:", ""]
        for name, info in items[:12]:
            lines.append(f"• {name}: {info.get('description', '')}")
        lines.append("\nВыбрать: /preset <имя> (сброс: /preset reset)")
        await update.effective_message.reply_text(_shorten("\n".join(lines), 3900))

    async def cmd_preset(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        chat_id = update.effective_chat.id
        user = self.users.get(chat_id)
        args = context.args or []
        if not args:
            await update.effective_message.reply_text(
                "Укажите имя ансамбля: /preset instrumental_clean\nСписок: /presets"
            )
            return
        name = args[0].strip()
        if name.lower() in {"reset", "default", "сброс"}:
            self.users.save(chat_id, replace(user, ensemble_preset=None, model=None))
            await update.effective_message.reply_text(
                f"Ансамбль сброшен, используется профиль {PROFILES[user.profile].label}."
            )
            return
        try:
            presets = await asyncio.to_thread(
                list_ensemble_presets, self.base_effective.model_file_dir
            )
        except Exception as exc:
            await update.effective_message.reply_text(f"Ошибка: {exc}")
            return
        if name not in presets:
            await update.effective_message.reply_text(
                f"Ансамбль {name!r} не найден. Доступны: {', '.join(presets)}"
            )
            return
        self.users.save(chat_id, replace(user, ensemble_preset=name, model=None))
        info = presets[name]
        await update.effective_message.reply_text(
            f"Ансамбль: {name}\n{info.get('description', '')}\n"
            f"Модели: {', '.join(info.get('models', []))}\nАлгоритм: {info.get('algorithm', 'avg_wave')}"
        )

    # ---------- Handlers: callbacks ----------

    async def on_callback(self, update: Any, context: Any) -> None:
        query = update.callback_query
        if query is None:
            return
        if not await self._ensure_allowed(update):
            return
        data = query.data or ""
        parts = data.split("|")
        if data.startswith("s|"):
            await self._handle_settings_callback(update, context, parts)
        elif data.startswith("m|"):
            await query.answer()
            await self._handle_menu_callback(update, context, parts)
        elif data.startswith("j|"):
            await self._handle_job_callback(update, context, parts)
        else:
            await query.answer()

    async def _handle_menu_callback(self, update: Any, context: Any, parts: list[str]) -> None:
        query = update.callback_query
        action = parts[1] if len(parts) > 1 else ""
        chat_id = update.effective_chat.id
        if action == "settings":
            text, markup = self.settings_panel(chat_id)
            await self._reply_or_edit(update, text, markup)
        elif action == "help":
            await self._reply_or_edit(update, self.help_text())
        else:
            await query.answer()

    async def _handle_settings_callback(self, update: Any, context: Any, parts: list[str]) -> None:
        query = update.callback_query
        chat_id = update.effective_chat.id
        user = self.users.get(chat_id)
        action = parts[1] if len(parts) > 1 else ""
        arg = parts[2] if len(parts) > 2 else ""
        if action == "noop":
            await query.answer()
            return
        if action == "profile" and arg in PROFILES:
            user = replace(user, profile=arg, model=None, ensemble_preset=None)
            self.users.save(chat_id, user)
            await query.answer(f"Профиль: {PROFILES[arg].label}")
        elif action == "bleed":
            delta = 5.0 if arg == "+" else -5.0
            user = replace(user, vocal_bleed=max(0.0, min(100.0, user.vocal_bleed + delta)))
            self.users.save(chat_id, user)
            await query.answer(f"Остаток вокала: {user.vocal_bleed:g}%")
        elif action == "gain":
            delta = 2.0 if arg == "+" else -2.0
            user = replace(user, gain_db=max(-24.0, min(12.0, user.gain_db + delta)))
            self.users.save(chat_id, user)
            await query.answer(f"Громкость: {user.gain_db:+g} dB")
        elif action == "bitrate" and arg in BITRATES:
            user = replace(user, bitrate=arg)
            self.users.save(chat_id, user)
            await query.answer(f"Битрейт: {arg}")
        elif action == "keep":
            user = replace(user, keep_vocals=not user.keep_vocals)
            self.users.save(chat_id, user)
            await query.answer("Вокал сразу: " + ("вкл" if user.keep_vocals else "выкл"))
        elif action == "reset":
            user = replace(
                self.defaults,
                model=list(self.defaults.model) if self.defaults.model else None,
            )
            self.users.save(chat_id, user)
            await query.answer("Настройки сброшены")
        elif action == "close":
            await query.answer()
            try:
                await query.edit_message_text("Настройки сохранены. Пришлите ссылку или аудио.")
            except Exception:
                pass
            return
        else:
            await query.answer()
            return
        try:
            text, markup = self.settings_panel(chat_id)
            await query.edit_message_text(text=text, reply_markup=markup)
        except Exception:
            pass

    async def _handle_job_callback(self, update: Any, context: Any, parts: list[str]) -> None:
        query = update.callback_query
        chat_id = update.effective_chat.id
        action = parts[1] if len(parts) > 1 else ""
        if action == "noop":
            await query.answer()
            return
        if len(parts) < 3:
            await query.answer("Некорректная кнопка")
            return
        job_id = parts[2] if action in {"v", "d"} else parts[3]
        meta = self.jobs.load_meta(job_id)
        if meta is None or meta.chat_id != chat_id:
            await query.answer("Сессия истекла — отправьте трек заново.", show_alert=True)
            return
        job_dir = self.jobs.job_dir(job_id)

        if action == "d":
            await query.answer("Сессия закрыта")
            try:
                await query.edit_message_caption(
                    caption=format_job_caption(meta) + "\n\n🗑 Сессия закрыта, кнопки отключены.",
                    reply_markup=None,
                )
            except Exception:
                pass
            await asyncio.to_thread(self.jobs.delete, job_id)
            return

        if action == "v":
            await query.answer("Готовлю вокал…")
            try:
                vocals_path = await asyncio.to_thread(self._ensure_vocals_mp3, job_dir, meta)
                await self._send_audio(
                    context.bot,
                    chat_id,
                    vocals_path,
                    f"🎤 {_shorten(meta.title, 150)} — вокал\nОтдельная вокальная дорожка · {meta.bitrate}",
                )
            except Exception as exc:
                logger.exception("Не удалось отправить вокал")
                await context.bot.send_message(chat_id, f"Не получилось отправить вокал: {_shorten(str(exc), 500)}")
            return

        if action not in {"b", "g"}:
            await query.answer()
            return
        direction = parts[2]
        bleed = meta.vocal_bleed
        gain = meta.gain_db
        if action == "b":
            delta = 5.0 if direction == "+" else -5.0
            bleed = max(0.0, min(100.0, bleed + delta))
        else:
            delta = 2.0 if direction == "+" else -2.0
            gain = max(-24.0, min(12.0, gain + delta))
        await query.answer(
            f"Вокал: {bleed:g}% · Громкость: {gain:+g} dB"
        )
        old_message = query.message
        try:
            async with self.render_lock:
                meta, out_path = await asyncio.to_thread(
                    self._rerender_job, job_dir, meta, bleed, gain
                )
            await self._send_audio(
                context.bot,
                chat_id,
                out_path,
                format_job_caption(meta),
                title=f"{meta.title} — минус",
                keyboard=job_keyboard(job_id, meta),
            )
            try:
                await old_message.delete()
            except Exception:
                pass
        except Exception as exc:
            logger.exception("Ошибка пересборки минуса")
            await context.bot.send_message(
                chat_id, f"Не получилось пересобрать минус: {_shorten(str(exc), 500)}"
            )

    # ---------- Handlers: inputs ----------

    async def on_text(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        msg = update.effective_message
        text = (msg.text or "").strip()
        match = URL_RE.search(text)
        if not match:
            await msg.reply_text(
                "Пришлите ссылку на YouTube (например https://youtu.be/...) или аудиофайл.\n"
                "Настройки: /settings, помощь: /help"
            )
            return
        url = _clean_url(match.group(0))
        chat_id = update.effective_chat.id
        status = await msg.reply_text("📥 Принято в очередь…")
        self._spawn_job(context.bot, chat_id, status, "url", url, None)

    async def on_media(self, update: Any, context: Any) -> None:
        if not await self._ensure_allowed(update):
            return
        msg = update.effective_message
        media = msg.audio or msg.voice
        original_name = None
        if media is None and msg.document is not None:
            doc = msg.document
            mime = (doc.mime_type or "").lower()
            if mime.startswith("audio/") or Path(doc.file_name or "").suffix.lower() in AUDIO_EXTENSIONS:
                media = doc
                original_name = doc.file_name
            else:
                await msg.reply_text("Это не похоже на аудиофайл. Пришлите mp3/wav/m4a/ogg или ссылку.")
                return
        if media is None:
            return
        if getattr(media, "file_name", None):
            original_name = media.file_name
        if getattr(msg.audio, "title", None) and not original_name:
            original_name = msg.audio.title + ".mp3"
        if msg.voice is not None and not original_name:
            original_name = "voice_message.ogg"
        if msg.caption and not original_name:
            original_name = sanitize_filename(msg.caption[:80]) + ".mp3"

        file_size = getattr(media, "file_size", None) or 0
        max_bytes = int(self.options.max_upload_mb * 1024 * 1024)
        if file_size > max_bytes:
            await msg.reply_text(
                f"Файл больше {self.options.max_upload_mb:g} МБ — Telegram Bot API не даст мне его скачать. "
                "Пришлите меньший файл или ссылку на YouTube."
            )
            return

        chat_id = update.effective_chat.id
        status = await msg.reply_text("📥 Скачиваю аудио из Telegram…")
        work_dir = self.work_root / uuid.uuid4().hex[:10]
        work_dir.mkdir(parents=True, exist_ok=True)
        try:
            tg_file = await context.bot.get_file(media.file_id)
            suffix = ""
            if original_name:
                suffix = Path(original_name).suffix.lower()
            if suffix not in AUDIO_EXTENSIONS:
                if tg_file.file_path:
                    suffix = Path(tg_file.file_path).suffix.lower()
                if suffix not in AUDIO_EXTENSIONS:
                    suffix = MIME_EXT.get((getattr(media, "mime_type", "") or "").lower(), ".ogg")
            title = sanitize_filename(
                Path(original_name).stem if original_name else f"audio_{datetime.now():%Y%m%d_%H%M}"
            )
            dest = work_dir / f"{title}{suffix}"
            await tg_file.download_to_drive(custom_path=str(dest))
            await self._edit_status(status, "📥 Принято в очередь…")
        except Exception as exc:
            logger.exception("Ошибка скачивания файла из Telegram")
            shutil.rmtree(work_dir, ignore_errors=True)
            await status.edit_text(f"Не получилось скачать файл: {_shorten(str(exc), 500)}")
            return
        self._spawn_job(context.bot, chat_id, status, "file", str(dest), title, work_dir)

    # ---------- Job pipeline ----------

    def _spawn_job(
        self,
        bot: Any,
        chat_id: int,
        status_message: Any,
        kind: str,
        value: str,
        title_hint: str | None,
        existing_work_dir: Path | None = None,
    ) -> None:
        task = asyncio.create_task(
            self._process_job(bot, chat_id, status_message, kind, value, title_hint, existing_work_dir)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _edit_status(self, status_message: Any, text: str) -> None:
        try:
            await status_message.edit_text(text)
        except Exception:
            pass

    async def _process_job(
        self,
        bot: Any,
        chat_id: int,
        status_message: Any,
        kind: str,
        value: str,
        title_hint: str | None,
        existing_work_dir: Path | None = None,
    ) -> None:
        await self._maybe_cleanup()
        async with self.job_lock:
            if self.remote.backend == "colab":
                await self._process_job_colab(
                    bot, chat_id, status_message, kind, value, title_hint, existing_work_dir
                )
                return
            user_settings = self.users.get(chat_id)
            settings = self.user_settings_to_render(user_settings)
            work_dir = existing_work_dir or (self.work_root / uuid.uuid4().hex[:10])
            work_dir.mkdir(parents=True, exist_ok=True)
            job_id = uuid.uuid4().hex[:8]
            job_dir = self.jobs.job_dir(job_id)
            keep_work = self.base_settings.keep_work
            try:
                if kind == "url":
                    await self._edit_status(
                        status_message,
                        "📥 Скачиваю аудио с YouTube…\n"
                        f"Модель: {_shorten(effective_model_summary(settings), 160)}",
                    )
                    wav_path, title = await asyncio.to_thread(download_audio, value, work_dir)
                else:
                    await self._edit_status(status_message, "🎧 Готовлю аудио из файла…")
                    wav_path, title = await asyncio.to_thread(
                        prepare_local_audio, Path(value), work_dir
                    )
                    if title_hint:
                        # используем имя, сохранённое при скачивании из Telegram
                        pass

                await self._edit_status(
                    status_message,
                    "🎛 Разделяю вокал и инструментал…\n"
                    f"Профиль: {PROFILES[user_settings.profile].label}\n"
                    f"Модель: {_shorten(effective_model_summary(settings), 160)}\n"
                    "Первый запуск может скачать модель — подождите.",
                )
                stems_dir = work_dir / "stems"
                stems = await asyncio.to_thread(
                    separate, wav_path, stems_dir, settings, log_level=logging.WARNING
                )

                await self._edit_status(status_message, "🎚 Собираю MP3…")
                meta, out_path = await asyncio.to_thread(
                    self._finalize_job,
                    job_id,
                    chat_id,
                    title,
                    stems_dir,
                    stems,
                    settings,
                    user_settings,
                )

                await self._send_audio(
                    bot,
                    chat_id,
                    out_path,
                    format_job_caption(meta),
                    title=f"{meta.title} — минус",
                    keyboard=job_keyboard(job_id, meta),
                )
                try:
                    await status_message.delete()
                except Exception:
                    pass

                if user_settings.keep_vocals:
                    try:
                        vocals_path = await asyncio.to_thread(
                            self._ensure_vocals_mp3, job_dir, meta
                        )
                        await self._send_audio(
                            bot,
                            chat_id,
                            vocals_path,
                            f"🎤 {_shorten(meta.title, 150)} — вокал\nОтдельная вокальная дорожка · {meta.bitrate}",
                        )
                    except Exception:
                        logger.exception("Не удалось отправить вокал")

            except asyncio.CancelledError:
                shutil.rmtree(job_dir, ignore_errors=True)
                raise
            except Exception as exc:
                logger.exception("Ошибка обработки задачи")
                shutil.rmtree(job_dir, ignore_errors=True)
                message = _shorten(str(exc), 800)
                hint = ""
                if "out of memory" in message.lower() or "cuda" in message.lower() and "memory" in message.lower():
                    hint = (
                        "\n\nПохоже, не хватило видеопамяти. Попробуйте профиль ⚡ Быстро "
                        "(/profile fast) или уменьшите модель."
                    )
                await self._edit_status(
                    status_message,
                    f"❌ Не получилось: {message}{hint}",
                )
                await self._notify_admins(
                    bot,
                    "🚨 Ошибка задачи (локальный бэкенд)\n"
                    f"Чат: {chat_id}\n"
                    f"Источник: {kind}: {_shorten(value, 200)}\n"
                    f"Ошибка: {message}{hint}",
                )
            finally:
                if not keep_work:
                    shutil.rmtree(work_dir, ignore_errors=True)

    # ---------- Colab remote backend ----------

    def _remote_status_text(self, job: dict[str, Any], settings: RenderSettings) -> str:
        status = job.get("status")
        model = _shorten(effective_model_summary(settings), 160)
        if status == "queued":
            phase = str(job.get("launcher_phase") or "unknown")
            phases = {
                "opening_notebook": "🚀 Открываю ноутбук в Colab…",
                "starting": "🚀 Запускаю Colab GPU-рантайм…",
                "selecting_gpu": "🚀 Выбираю GPU в Colab…",
                "running": "🚀 Запускаю воркер в Colab…",
                "launching": "🚀 Запускаю Colab GPU-рантайм…",
                "login_required": "⚠️ Нужна авторизация Google в Colab (сессия истекла)",
            }
            head = phases.get(
                phase,
                "⏳ Задача в очереди — запускаю Colab GPU-рантайм…",
            )
            return (
                f"{head}\n"
                f"Модель: {model}\n"
                "Первый запуск рантайма занимает ~1–3 мин (зависимости + модель)."
            )
        if status == "running":
            message = _shorten(str(job.get("message") or "Идёт разделение на GPU…"), 220)
            return (
                f"🎛 Обрабатывается в Colab GPU…\n{message}\n"
                f"Модель: {_shorten(str(job.get('model_summary') or model), 160)}"
            )
        if status == "done":
            return "✅ Готово"
        if status in {"error", "canceled"}:
            return f"❌ Ошибка Colab: {_shorten(str(job.get('error') or status), 400)}"
        return f"⏳ Colab: {status}"

    def _submit_remote_job(self, settings: RenderSettings, title: str, wav_path: Path) -> str:
        if self.remote_client is None:
            raise RemoteError("Colab-бэкенд не настроен")
        remote_id = self.remote_client.create_job(settings, title)
        self.remote_client.upload_input(
            remote_id,
            wav_path,
            filename=f"{sanitize_filename(title)}.wav",
        )
        return remote_id

    def _fetch_remote_result(
        self,
        local_job_id: str,
        remote_job_id: str,
        remote_job: dict[str, Any],
        user_settings: UserSettings,
        fallback_title: str,
        chat_id: int,
    ) -> tuple[JobMeta, Path]:
        if self.remote_client is None:
            raise RemoteError("Colab-бэкенд не настроен")
        job_dir = self.jobs.job_dir(local_job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        client = self.remote_client
        minus = client.download_result(remote_job_id, "minus", job_dir / "minus.mp3")
        if remote_job.get("has_vocals"):
            client.download_result(remote_job_id, "vocals", job_dir / "vocals.flac")
        if remote_job.get("has_instrumental"):
            client.download_result(remote_job_id, "instrumental", job_dir / "instrumental.flac")
        meta = JobMeta(
            job_id=local_job_id,
            chat_id=chat_id,
            title=sanitize_filename(str(remote_job.get("title") or fallback_title)),
            created_at=time.time(),
            model_summary=str(remote_job.get("model_summary") or ""),
            profile=user_settings.profile,
            vocal_bleed=user_settings.vocal_bleed,
            gain_db=user_settings.gain_db,
            bitrate=user_settings.bitrate,
            output_file="minus.mp3",
        )
        self.jobs.save_meta(meta)
        return meta, minus

    async def _process_job_colab(
        self,
        bot: Any,
        chat_id: int,
        status_message: Any,
        kind: str,
        value: str,
        title_hint: str | None,
        existing_work_dir: Path | None,
    ) -> None:
        user_settings = self.users.get(chat_id)
        settings = self.user_settings_to_render(user_settings)
        work_dir = existing_work_dir or (self.work_root / uuid.uuid4().hex[:10])
        work_dir.mkdir(parents=True, exist_ok=True)
        local_job_id = uuid.uuid4().hex[:8]
        job_dir = self.jobs.job_dir(local_job_id)
        keep_work = self.base_settings.keep_work
        remote_job_id: str | None = None
        try:
            if kind == "url":
                await self._edit_status(
                    status_message,
                    "📥 Скачиваю аудио с YouTube…\n"
                    f"Модель: {_shorten(effective_model_summary(settings), 160)}",
                )
                wav_path, title = await asyncio.to_thread(download_audio, value, work_dir)
            else:
                await self._edit_status(status_message, "🎧 Готовлю аудио из файла…")
                wav_path, title = await asyncio.to_thread(prepare_local_audio, Path(value), work_dir)

            await self._edit_status(
                status_message,
                "☁️ Отправляю задачу в очередь обработки…\n"
                f"Профиль: {PROFILES[user_settings.profile].label}\n"
                f"Модель: {_shorten(effective_model_summary(settings), 160)}",
            )
            remote_job_id = await asyncio.to_thread(
                self._submit_remote_job, settings, title, wav_path
            )

            deadline = time.monotonic() + self.remote.job_timeout
            last_text = ""
            last_edit = 0.0
            remote_job: dict[str, Any] = {}
            poll_errors = 0
            login_warned = False
            while True:
                if self.remote_client is None:
                    raise RemoteError("Colab-бэкенд не настроен")
                try:
                    remote_job = await asyncio.to_thread(self.remote_client.get_job, remote_job_id)
                    poll_errors = 0
                except Exception as poll_exc:
                    poll_errors += 1
                    logger.warning("Не удалось опросить очередь Colab (%d): %s", poll_errors, poll_exc)
                    now = time.monotonic()
                    if poll_errors >= 3 and (now - last_edit >= 3.0 or last_text != "conn"):
                        await self._edit_status(
                            status_message,
                            f"⚠️ Связь с очередью Colab прервалась, повторяю…\n{_shorten(str(poll_exc), 200)}",
                        )
                        last_text = "conn"
                        last_edit = now
                    if now > deadline:
                        raise TimeoutError(
                            f"Colab не уложился в {self.remote.job_timeout:g} с "
                            f"(последняя ошибка связи: {poll_exc}). Проверьте /colab и логи на VPS."
                        ) from poll_exc
                    await asyncio.sleep(max(self.remote.poll_interval, 3.0))
                    continue
                status = remote_job.get("status")
                if (
                    not login_warned
                    and status == "queued"
                    and (
                        remote_job.get("launcher_phase") == "login_required"
                        or "авторизац" in str(remote_job.get("message") or "").lower()
                    )
                ):
                    login_warned = True
                    await self._notify_admins(
                        bot,
                        "⚠️ Colab: нужна авторизация Google\n"
                        f"Чат: {chat_id}, задача: {remote_job_id}\n"
                        "Сессия истекла или отсутствует. Запустите remote/colab_login.py "
                        "и обновите /data/google_storage.json на VPS.",
                    )
                text = self._remote_status_text(remote_job, settings)
                now = time.monotonic()
                if text != last_text and (now - last_edit >= 2.5 or status in {"done", "error", "canceled"}):
                    await self._edit_status(status_message, text)
                    last_text = text
                    last_edit = now
                if status == "done":
                    break
                if status in {"error", "canceled"}:
                    raise RuntimeError(str(remote_job.get("error") or "Задача в Colab завершилась ошибкой"))
                if now > deadline:
                    raise TimeoutError(
                        f"Colab не уложился в {self.remote.job_timeout:g} с (статус: {status}). "
                        "Проверьте /colab и логи лаунчера на VPS."
                    )
                await asyncio.sleep(self.remote.poll_interval)

            await self._edit_status(status_message, "⬇️ Забираю результат из Colab…")
            meta, out_path = await asyncio.to_thread(
                self._fetch_remote_result,
                local_job_id,
                remote_job_id,
                remote_job,
                user_settings,
                title,
                chat_id,
            )
            await self._send_audio(
                bot,
                chat_id,
                out_path,
                format_job_caption(meta),
                title=f"{meta.title} — минус",
                keyboard=job_keyboard(local_job_id, meta),
            )
            try:
                await status_message.delete()
            except Exception:
                pass
            if user_settings.keep_vocals:
                try:
                    vocals_path = await asyncio.to_thread(self._ensure_vocals_mp3, job_dir, meta)
                    await self._send_audio(
                        bot,
                        chat_id,
                        vocals_path,
                        f"🎤 {_shorten(meta.title, 150)} — вокал\nОтдельная вокальная дорожка · {meta.bitrate}",
                    )
                except Exception:
                    logger.exception("Не удалось отправить вокал")
        except asyncio.CancelledError:
            shutil.rmtree(job_dir, ignore_errors=True)
            raise
        except Exception as exc:
            logger.exception("Ошибка удалённой задачи Colab")
            shutil.rmtree(job_dir, ignore_errors=True)
            if remote_job_id and self.remote_client is not None:
                try:
                    job_state = await asyncio.to_thread(self.remote_client.get_job, remote_job_id)
                    if job_state.get("status") in {"queued", "running"}:
                        await asyncio.to_thread(self.remote_client.cancel_job, remote_job_id)
                except Exception:
                    pass
            message = _shorten(str(exc), 800)
            hint = ""
            low = message.lower()
            if "недоступен" in low or "connection" in low or "refused" in low:
                hint = (
                    "\n\nПроверьте SSH-туннель к VPS и очередь Colab: "
                    "`uv run vocalremover-bot` / `/colab`."
                )
            elif "авторизац" in low or "login" in low:
                hint = "\n\nНужно обновить Google-сессию для Colab на VPS."
            await self._edit_status(status_message, f"❌ Не получилось: {message}{hint}")
            await self._notify_admins(
                bot,
                "🚨 Ошибка задачи (Colab)\n"
                f"Чат: {chat_id}\n"
                f"Удалённая задача: {remote_job_id or '—'}\n"
                f"Источник: {kind}: {_shorten(value, 200)}\n"
                f"Ошибка: {message}{hint}",
            )
        finally:
            if not keep_work:
                shutil.rmtree(work_dir, ignore_errors=True)

    def _finalize_job(
        self,
        job_id: str,
        chat_id: int,
        title: str,
        stems_dir: Path,
        stems: SeparatedStems,
        settings: RenderSettings,
        user_settings: UserSettings,
    ) -> tuple[JobMeta, Path]:
        job_dir = self.jobs.job_dir(job_id)
        job_dir.mkdir(parents=True, exist_ok=True)
        vocals = _move_into(stems.vocals, job_dir / "vocals.wav")
        instrumental = _move_into(stems.instrumental, job_dir / "instrumental.wav")
        shutil.rmtree(stems_dir, ignore_errors=True)
        meta = JobMeta(
            job_id=job_id,
            chat_id=chat_id,
            title=sanitize_filename(title),
            created_at=time.time(),
            model_summary=stems.model_summary,
            profile=user_settings.profile,
            vocal_bleed=user_settings.vocal_bleed,
            gain_db=user_settings.gain_db,
            bitrate=user_settings.bitrate,
        )
        normalized_stems = SeparatedStems(
            vocals=vocals,
            instrumental=instrumental,
            outputs=(vocals, instrumental),
            model_summary=stems.model_summary,
        )
        out_path = job_dir / meta.output_file
        render_minus(normalized_stems, out_path, settings, job_dir)
        # render_minus при vocal_bleed>0 пишет промежуточный *_mix.wav — он не нужен
        for leftover in job_dir.glob("*_mix.wav"):
            leftover.unlink(missing_ok=True)
        self.jobs.save_meta(meta)
        return meta, out_path

    @staticmethod
    def _find_stem(job_dir: Path, name: str) -> Path:
        for ext in (".wav", ".flac"):
            candidate = job_dir / f"{name}{ext}"
            if candidate.exists():
                return candidate
        raise FileNotFoundError(f"Сессия истекла: {name} не найден")

    def _rerender_job(
        self,
        job_dir: Path,
        meta: JobMeta,
        bleed: float,
        gain: float,
    ) -> tuple[JobMeta, Path]:
        vocals = self._find_stem(job_dir, "vocals")
        instrumental = self._find_stem(job_dir, "instrumental")
        out_name = f"minus_{int(round(bleed))}_{int(round(gain * 10))}.mp3"
        out_path = job_dir / out_name
        if bleed > 0:
            mix_path = job_dir / f"mix_{uuid.uuid4().hex[:8]}.wav"
            try:
                mix_stems(vocals, instrumental, mix_path, vocal_bleed=bleed)
                encode_audio(
                    mix_path,
                    out_path,
                    fmt="mp3",
                    bitrate=meta.bitrate,
                    gain_db=gain,
                    limiter=(bleed > 0 or gain > 0),
                )
            finally:
                mix_path.unlink(missing_ok=True)
        else:
            encode_audio(
                instrumental,
                out_path,
                fmt="mp3",
                bitrate=meta.bitrate,
                gain_db=gain,
                limiter=(gain > 0),
            )
        meta = replace(meta, vocal_bleed=bleed, gain_db=gain, output_file=out_name)
        self.jobs.save_meta(meta)
        # подчистим предыдущие промежуточные рендеры этой сессии
        for old in job_dir.glob("minus*.mp3"):
            if old.name != out_name:
                old.unlink(missing_ok=True)
        return meta, out_path

    def _ensure_vocals_mp3(self, job_dir: Path, meta: JobMeta) -> Path:
        out_path = job_dir / "vocals.mp3"
        vocals = self._find_stem(job_dir, "vocals")
        if not out_path.exists():
            encode_vocals_mp3(vocals, out_path, bitrate=meta.bitrate)
        return out_path

    async def _send_audio(
        self,
        bot: Any,
        chat_id: int,
        path: Path,
        caption: str,
        *,
        title: str | None = None,
        keyboard: Any = None,
    ) -> Any:
        size = path.stat().st_size
        max_telegram = 49 * 1024 * 1024
        if size > max_telegram:
            raise RuntimeError(
                f"Файл {size / 1024 / 1024:.1f} МБ больше лимита Telegram (~50 МБ). "
                "Уменьшите битрейт в /settings."
            )
        kwargs: dict[str, Any] = {
            "chat_id": chat_id,
            "caption": _shorten(caption, 1020),
            "read_timeout": 180,
            "write_timeout": 180,
        }
        if title:
            kwargs["title"] = _shorten(title, 64)
        if keyboard is not None:
            kwargs["reply_markup"] = keyboard
        with path.open("rb") as fh:
            return await bot.send_audio(audio=fh, **kwargs)

    # ---------- App wiring ----------

    async def _post_init(self, application: Any) -> None:
        from telegram import BotCommand

        await asyncio.to_thread(self.jobs.cleanup)
        commands = [
            BotCommand("start", "Запуск и помощь"),
            BotCommand("app", "Открыть веб-приложение"),
            BotCommand("settings", "Настройки"),
            BotCommand("profile", "Профиль качества: fast/balanced/quality"),
            BotCommand("bleed", "Сколько % вокала оставить (0..100)"),
            BotCommand("gain", "Громкость минуса в дБ"),
            BotCommand("model", "Выбрать модель"),
            BotCommand("models", "Список моделей"),
            BotCommand("preset", "Готовый ансамбль"),
            BotCommand("presets", "Список ансамблей"),
            BotCommand("reset", "Сбросить настройки"),
            BotCommand("colab", "Статус очереди разделения"),
            BotCommand("id", "Показать chat id"),
            BotCommand("help", "Справка"),
        ]
        try:
            await application.bot.set_my_commands(commands)
        except Exception:
            logger.warning("Не удалось установить меню команд", exc_info=True)
        webapp_url = self._webapp_url()
        if webapp_url:
            from telegram import MenuButtonWebApp, WebAppInfo

            try:
                await application.bot.set_chat_menu_button(
                    menu_button=MenuButtonWebApp(
                        text="Минусовка",
                        web_app=WebAppInfo(url=webapp_url),
                    )
                )
                logger.info("Кнопка меню Telegram Mini App установлена: %s", webapp_url)
            except Exception:
                logger.warning(
                    "Не удалось установить кнопку меню веб-приложения", exc_info=True
                )

    async def on_error(self, update: Any, context: Any) -> None:
        logger.error("Ошибка Telegram-хендлера: %s", context.error, exc_info=context.error)
        try:
            chat_id = None
            user_id = None
            if update is not None:
                chat = getattr(update, "effective_chat", None)
                user = getattr(update, "effective_user", None)
                chat_id = getattr(chat, "id", None)
                user_id = getattr(user, "id", None)
            err = context.error
            tb_lines = []
            if err is not None and err.__traceback__ is not None:
                tb_lines = traceback.format_exception(type(err), err, err.__traceback__)
            text = (
                "🚨 Ошибка Telegram-хендлера\n"
                f"Чат: {chat_id if chat_id is not None else '?'} · user: {user_id if user_id is not None else '?'}\n"
                f"{type(err).__name__ if err else 'Error'}: {_shorten(str(err), 1200)}"
            )
            if tb_lines:
                text += "\n" + _shorten(tb_lines[-1].strip(), 400)
            bot = getattr(context, "bot", None)
            await self._notify_admins(bot, text)
        except Exception:  # noqa: BLE001
            logger.exception("Не удалось отправить алерт админу")


def build_application(bot: VocalRemoverBot, token: str) -> Any:
    from telegram.ext import (
        Application,
        CallbackQueryHandler,
        CommandHandler,
        MessageHandler,
        filters,
    )

    app = (
        Application.builder()
        .token(token)
        .concurrent_updates(True)
        .post_init(bot._post_init)
        .build()
    )
    app.add_handler(CommandHandler("start", bot.cmd_start))
    app.add_handler(CommandHandler("app", bot.cmd_app))
    app.add_handler(CommandHandler("help", bot.cmd_help))
    app.add_handler(CommandHandler("settings", bot.cmd_settings))
    app.add_handler(CommandHandler("profile", bot.cmd_profile))
    app.add_handler(CommandHandler("bleed", bot.cmd_bleed))
    app.add_handler(CommandHandler("gain", bot.cmd_gain))
    app.add_handler(CommandHandler("model", bot.cmd_model))
    app.add_handler(CommandHandler("models", bot.cmd_models))
    app.add_handler(CommandHandler("preset", bot.cmd_preset))
    app.add_handler(CommandHandler("presets", bot.cmd_presets))
    app.add_handler(CommandHandler("reset", bot.cmd_reset))
    app.add_handler(CommandHandler("colab", bot.cmd_colab))
    app.add_handler(CommandHandler("id", bot.cmd_id))
    app.add_handler(CallbackQueryHandler(bot.on_callback))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, bot.on_text))
    app.add_handler(
        MessageHandler(filters.AUDIO | filters.VOICE | filters.Document.ALL, bot.on_media)
    )
    app.add_error_handler(bot.on_error)
    return app


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="vocalremover-bot",
        description="Telegram-бот для вырезания минуса из YouTube/аудио.",
    )
    parser.add_argument("--config", default=None, help="путь к vocalremover.toml")
    parser.add_argument("--token", default=None, help="токен бота (или TELEGRAM_BOT_TOKEN / [bot].token)")
    parser.add_argument("--allowed-users", default=None,
                        help="chat id через запятую (переопределяет конфиг)")
    args = parser.parse_args(argv)

    logging.basicConfig(
        format="%(asctime)s - %(levelname)s - %(name)s - %(message)s",
        level=logging.INFO,
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)

    try:
        settings, options, remote_options, config_path = load_config(args.config)
        if args.token:
            options = replace(options, token=args.token.strip())
        if args.allowed_users is not None:
            ids = [int(x.strip()) for x in args.allowed_users.split(",") if x.strip()]
            options = replace(options, allowed_users=ids)
        settings = validate_settings(settings)
    except (ConfigError, ValueError) as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        sys.exit(2)

    if not options.token:
        print(
            "Не задан токен Telegram-бота.\n"
            "Создайте бота у @BotFather и задайте TELEGRAM_BOT_TOKEN в окружении\n"
            "или [bot] token = \"...\" в vocalremover.toml.",
            file=sys.stderr,
        )
        sys.exit(2)

    configure_device_env(settings.device)
    if options.allowed_users:
        print(f"[bot] Разрешённые chat id: {options.allowed_users}")
    else:
        print("[bot] Внимание: список allowed_users пуст — бот доступен всем, кто знает его username.")
        print("[bot] Свой chat id можно узнать командой /id и вписать в [bot] allowed_users.")
    admin_ids = options.admin_users or options.allowed_users
    if admin_ids:
        print(f"[bot] Алерты об ошибках: {admin_ids}")
    else:
        print("[bot] Внимание: admin_users/allowed_users пусты — алерты об ошибках некуда слать.")
    if config_path:
        print(f"[bot] Конфиг: {config_path}")
    if remote_options.backend == "colab":
        print(f"[bot] Бэкенд: удалённая очередь {remote_options.server_url}")
    else:
        print("[bot] Бэкенд: локальный GPU/CPU")

    bot = VocalRemoverBot(settings, options, remote_options)
    app = build_application(bot, options.token)
    app.run_polling(drop_pending_updates=False)


if __name__ == "__main__":
    main()
