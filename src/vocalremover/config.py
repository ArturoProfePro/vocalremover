"""Настройки vocalremover: профили качества, TOML-конфиг и параметры бота."""

from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any

DEFAULT_OUTPUT_DIR = "./output"
DEFAULT_MODELS_DIR = "~/.cache/vocalremover/models"
DEFAULT_STATE_DIR = "~/.local/state/vocalremover"
DEFAULT_JOBS_DIR = "~/.cache/vocalremover/bot_jobs"

SUPPORTED_FORMATS = ("mp3", "flac", "wav", "m4a", "ogg")
PRECISION_CHOICES = ("fp32", "autocast", "fp16")
ENSEMBLE_ALGORITHMS = (
    "avg_wave",
    "median_wave",
    "min_wave",
    "max_wave",
    "avg_fft",
    "median_fft",
    "min_fft",
    "max_fft",
    "uvr_max_spec",
    "uvr_min_spec",
    "ensemble_wav",
)

# Старые slug'и из bs-roformer-infer — чтобы существующие команды продолжали работать.
MODEL_ALIASES: dict[str, str] = {
    "roformer-model-bs-roformer-chorus-male-female-by-sucial": "model_chorus_bs_roformer_ep_267_sdr_24.1275.ckpt",
    "roformer-model-bs-roformer-de-reverb": "deverb_bs_roformer_8_384dim_10depth.ckpt",
    "roformer-model-bs-roformer-instrumental-resurrection-by-unwa": "bs_roformer_instrumental_resurrection_unwa.ckpt",
    "roformer-model-bs-roformer-male-female-by-aufr33": "bs_roformer_male_female_by_aufr33_sdr_7.2889.ckpt",
    "roformer-model-bs-roformer-sw-by-jarredou": "BS-Roformer-SW.ckpt",
    "roformer-model-bs-roformer-vocals-by-gabox": "bs_roformer_vocals_gabox.ckpt",
    "roformer-model-bs-roformer-vocals-resurrection-by-unwa": "bs_roformer_vocals_resurrection_unwa.ckpt",
    "roformer-model-bs-roformer-vocals-revive-by-unwa": "bs_roformer_vocals_revive_unwa.ckpt",
    "roformer-model-bs-roformer-vocals-revive-v2-by-unwa": "bs_roformer_vocals_revive_v2_unwa.ckpt",
    "roformer-model-bs-roformer-vocals-revive-v3e-by-unwa": "bs_roformer_vocals_revive_v3e_unwa.ckpt",
}


@dataclass(frozen=True)
class Profile:
    """Готовый профиль качества: какие модели брать и какие параметры применить."""

    name: str
    label: str
    description: str
    models: tuple[str, ...] = ()
    ensemble_preset: str | None = None
    params: dict[str, Any] = field(default_factory=dict)

    def model_summary(self) -> str:
        if self.ensemble_preset:
            return f"ансамбль: {self.ensemble_preset}"
        return ", ".join(self.models) if self.models else "модель из настроек"


PROFILES: dict[str, Profile] = {
    "fast": Profile(
        name="fast",
        label="⚡ Быстро",
        description=(
            "Лёгкая BS-RoFormer Instrumental Resurrection by unwa (~200 МБ): "
            "быстро, мало VRAM (~2.9 ГБ пик), хороший базовый минус."
        ),
        models=("bs_roformer_instrumental_resurrection_unwa.ckpt",),
    ),
    "balanced": Profile(
        name="balanced",
        label="⚖️ Баланс",
        description=(
            "BS-RoFormer Vocals by Gabox (~640 МБ): лучший instrumental SDR в замерах (~17.2), "
            "пик VRAM ~3.0 ГБ — безопасно для GPU 4 ГБ. overlap=2 для разумной скорости."
        ),
        models=("bs_roformer_vocals_gabox.ckpt",),
        params={"overlap": 2},
    ),
    "quality": Profile(
        name="quality",
        label="💎 Качество",
        description=(
            "MelBand RoFormer Instrumental by becruily (~910 МБ): современная MelBand-архитектура, "
            "отличный чистый минус. Нужно ~4+ ГБ VRAM (на 4 ГБ лучше --precision autocast)."
        ),
        models=("mel_band_roformer_instrumental_becruily.ckpt",),
    ),
}

DEFAULT_PROFILE = "balanced"


@dataclass
class RenderSettings:
    """Параметры скачивания, разделения и рендера минуса."""

    profile: str = DEFAULT_PROFILE
    # Явный список моделей audio-separator. Пусто -> берём модели из профиля.
    model: list[str] = field(default_factory=list)
    ensemble_preset: str | None = None
    ensemble_algorithm: str | None = None

    device: str = "auto"  # auto | cpu | cuda | cuda:N
    precision: str = "fp32"  # fp32 | autocast | fp16 (на GTX 16xx fp32 обычно быстрее)
    torch_compile: bool = False

    # Настройки инференса RoFormer / MDXC
    overlap: int | None = None  # число перекрывающихся окон (None = из конфига модели)
    segment_size: int | None = None  # переопределить размер сегмента (обычно не нужно)
    batch_size: int | None = None
    pitch_shift: int = 0
    chunk_duration: float | None = None  # секунды; режет длинные треки на куски (экономия VRAM)

    # Общие настройки audio-separator
    normalization: float = 1.0
    amplification: float = 0.0
    invert_spect: bool = False

    # Постобработка и вывод
    vocal_bleed: float = 0.0  # % изолированного вокала, который возвращаем в минус (0..100)
    gain_db: float = 0.0  # громкость результата, дБ (-40..+24)
    format: str = "mp3"
    bitrate: str = "320k"
    keep_work: bool = False
    keep_vocals: bool = False

    output_dir: Path = field(default_factory=lambda: Path(DEFAULT_OUTPUT_DIR))
    model_file_dir: Path = field(default_factory=lambda: Path(DEFAULT_MODELS_DIR))


@dataclass
class BotOptions:
    """Настройки Telegram-бота."""

    token: str = ""
    allowed_users: list[int] = field(default_factory=list)
    # Кому слать алерты об ошибках (chat/user id). Пусто -> allowed_users.
    admin_users: list[int] = field(default_factory=list)
    # URL Telegram Mini App (статический фронтенд на Vercel). Пусто -> /app отключён.
    webapp_url: str = ""
    state_dir: Path = field(default_factory=lambda: Path(DEFAULT_STATE_DIR))
    jobs_dir: Path = field(default_factory=lambda: Path(DEFAULT_JOBS_DIR))
    job_ttl_hours: float = 12.0
    max_upload_mb: float = 19.0  # лимит Bot API на скачивание файла ~20 МБ


@dataclass
class RemoteOptions:
    """Настройки удалённого Colab-воркера (очередь на VPS)."""

    backend: str = "local"  # local | colab
    server_url: str = "http://127.0.0.1:8791"
    admin_token: str = ""
    worker_token: str = ""
    job_timeout: float = 1800.0
    poll_interval: float = 2.0


class ConfigError(ValueError):
    """Понятная ошибка в конфиге или аргументах."""


_INT_RE = re.compile(r"^-?\d+$")
_DEVICE_RE = re.compile(r"^(auto|cpu|cuda(:\d+)?)$")
_BITRATE_RE = re.compile(r"^\d{2,3}k$")


def parse_model_list(value: Any) -> list[str]:
    """Принимает строку (через запятую) или список строк -> список моделей."""
    if value is None:
        return []
    if isinstance(value, str):
        parts = [p.strip() for p in value.split(",")]
    elif isinstance(value, (list, tuple)):
        parts = []
        for item in value:
            if not isinstance(item, str):
                raise ConfigError(f"Ожидалась строка с моделью, получено: {item!r}")
            parts.extend(p.strip() for p in item.split(","))
    else:
        raise ConfigError(f"Поле model должно быть строкой или списком, получено: {value!r}")
    return [p for p in parts if p]


def _as_bool(name: str, value: Any) -> bool:
    if isinstance(value, bool):
        return value
    raise ConfigError(f"Поле {name} должно быть true/false, получено: {value!r}")


def _as_float(name: str, value: Any) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"Поле {name} должно быть числом, получено: {value!r}")
    return float(value)


def _as_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Поле {name} должно быть целым числом, получено: {value!r}")
    return value


def validate_settings(settings: RenderSettings) -> RenderSettings:
    """Проверяет значения и возвращает нормализованную копию настроек."""
    if settings.profile not in PROFILES:
        raise ConfigError(
            f"Неизвестный профиль {settings.profile!r}. Доступны: {', '.join(PROFILES)}"
        )
    if not isinstance(settings.model, list):
        settings = replace(settings, model=parse_model_list(settings.model))
    settings = replace(settings, model=[m.strip() for m in settings.model if m.strip()])

    if settings.ensemble_preset and settings.model:
        raise ConfigError("Нельзя одновременно задавать --model и --ensemble-preset.")
    if settings.ensemble_algorithm and settings.ensemble_algorithm not in ENSEMBLE_ALGORITHMS:
        raise ConfigError(
            f"Неизвестный алгоритм ансамбля {settings.ensemble_algorithm!r}. "
            f"Доступны: {', '.join(ENSEMBLE_ALGORITHMS)}"
        )
    if not _DEVICE_RE.match(settings.device):
        raise ConfigError("device должен быть auto, cpu, cuda или cuda:N")
    if settings.precision not in PRECISION_CHOICES:
        raise ConfigError(
            f"precision должен быть одним из: {', '.join(PRECISION_CHOICES)}"
        )
    if settings.overlap is not None and not (1 <= settings.overlap <= 64):
        raise ConfigError("overlap должен быть в диапазоне 1..64")
    if settings.segment_size is not None and not (32 <= settings.segment_size <= 4096):
        raise ConfigError("segment_size должен быть в диапазоне 32..4096")
    if settings.batch_size is not None and settings.batch_size < 1:
        raise ConfigError("batch_size должен быть >= 1")
    if not (-12 <= settings.pitch_shift <= 12):
        raise ConfigError("pitch_shift должен быть в диапазоне -12..12")
    if settings.chunk_duration is not None and settings.chunk_duration <= 0:
        raise ConfigError("chunk_duration должен быть больше 0 секунд")
    if not (0 < settings.normalization <= 1.0):
        raise ConfigError("normalization должна быть в диапазоне (0, 1]")
    if not (0 <= settings.amplification <= settings.normalization):
        raise ConfigError("amplification должна быть в диапазоне 0..normalization")
    if not (0 <= settings.vocal_bleed <= 100):
        raise ConfigError("vocal_bleed (остаток вокала, %) должен быть в диапазоне 0..100")
    if not (-40 <= settings.gain_db <= 24):
        raise ConfigError("gain_db должен быть в диапазоне -40..+24 дБ")
    if settings.format not in SUPPORTED_FORMATS:
        raise ConfigError(
            f"format должен быть одним из: {', '.join(SUPPORTED_FORMATS)}"
        )
    if not isinstance(settings.bitrate, str) or not _BITRATE_RE.match(settings.bitrate):
        raise ConfigError("bitrate должен быть вида 128k, 192k, 256k, 320k")
    return replace(
        settings,
        output_dir=Path(settings.output_dir).expanduser(),
        model_file_dir=Path(settings.model_file_dir).expanduser(),
    )


def resolve_settings(settings: RenderSettings) -> RenderSettings:
    """Применяет модели/параметры выбранного профиля там, где не задан явный override."""
    settings = validate_settings(settings)
    profile = PROFILES[settings.profile]
    explicit_model = bool(settings.model)
    explicit_ensemble = bool(settings.ensemble_preset)
    updates: dict[str, Any] = {}
    if not explicit_model and not explicit_ensemble and profile.models:
        updates["model"] = list(profile.models)
    if not explicit_ensemble and profile.ensemble_preset and not explicit_model:
        updates["ensemble_preset"] = profile.ensemble_preset
    if not explicit_model and not explicit_ensemble:
        for key, value in profile.params.items():
            current = getattr(settings, key)
            if current is None and value is not None:
                updates[key] = value
    if not updates:
        return settings
    return replace(settings, **updates)


def effective_model_summary(settings: RenderSettings) -> str:
    """Короткое человекочитаемое описание выбранных моделей."""
    settings = resolve_settings(settings)
    if settings.ensemble_preset:
        return f"ансамбль {settings.ensemble_preset}"
    if len(settings.model) > 1:
        return f"ансамбль: {', '.join(settings.model)}"
    return settings.model[0] if settings.model else "модель по умолчанию"


def _coerce_render_value(name: str, value: Any) -> Any:
    """Приводит значение из TOML/JSON к типу поля RenderSettings."""
    if name == "model":
        return parse_model_list(value)
    if name in {"output_dir", "model_file_dir"}:
        if not isinstance(value, (str, Path)):
            raise ConfigError(f"Поле {name} должно быть путём (строкой)")
        return Path(value).expanduser()
    if name == "profile":
        if not isinstance(value, str):
            raise ConfigError("profile должен быть строкой")
        return value
    if name in {"ensemble_preset", "ensemble_algorithm"}:
        if value is not None and not isinstance(value, str):
            raise ConfigError(f"{name} должен быть строкой или null")
        return value
    if name == "device":
        if not isinstance(value, str):
            raise ConfigError("device должен быть строкой")
        return value
    if name == "precision":
        if not isinstance(value, str):
            raise ConfigError("precision должен быть строкой")
        return value
    if name in {"torch_compile", "invert_spect", "keep_work", "keep_vocals"}:
        return _as_bool(name, value)
    if name in {"overlap", "segment_size", "batch_size"}:
        if value is None:
            return None
        return _as_int(name, value)
    if name == "pitch_shift":
        return _as_int(name, value)
    if name in {"chunk_duration", "normalization", "amplification", "vocal_bleed", "gain_db"}:
        if value is None and name == "chunk_duration":
            return None
        return _as_float(name, value)
    if name in {"format", "bitrate"}:
        if not isinstance(value, str):
            raise ConfigError(f"{name} должен быть строкой")
        return value
    return value


def settings_from_dict(data: dict[str, Any]) -> RenderSettings:
    """Собирает RenderSettings из словаря (TOML/JSON)."""
    defaults = RenderSettings()
    known = {f.name: f for f in fields(RenderSettings)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ConfigError(f"Неизвестные ключи настроек: {', '.join(unknown)}")
    updates: dict[str, Any] = {}
    for key, value in data.items():
        updates[key] = _coerce_render_value(key, value)
    settings = replace(defaults, **updates)
    return validate_settings(settings)


def _coerce_bot_value(name: str, value: Any) -> Any:
    if name == "token":
        if not isinstance(value, str):
            raise ConfigError("bot.token должен быть строкой")
        return value
    if name == "webapp_url":
        if not isinstance(value, str):
            raise ConfigError("bot.webapp_url должен быть строкой")
        return value.strip()
    if name in {"allowed_users", "admin_users"}:
        if not isinstance(value, list):
            raise ConfigError(f"bot.{name} должен быть списком chat id")
        result: list[int] = []
        for item in value:
            if isinstance(item, bool):
                raise ConfigError(f"bot.{name}: ожидались числа")
            if isinstance(item, int):
                result.append(item)
            elif isinstance(item, str) and _INT_RE.match(item.strip()):
                result.append(int(item.strip()))
            else:
                raise ConfigError(f"bot.{name}: некорректный chat id {item!r}")
        return result
    if name in {"state_dir", "jobs_dir"}:
        if not isinstance(value, (str, Path)):
            raise ConfigError(f"bot.{name} должен быть путём")
        return Path(value).expanduser()
    if name == "job_ttl_hours":
        return _as_float(name, value)
    if name == "max_upload_mb":
        return _as_float(name, value)
    return value


def bot_options_from_dict(data: dict[str, Any]) -> BotOptions:
    known = {f.name: f for f in fields(BotOptions)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ConfigError(f"Неизвестные ключи [bot]: {', '.join(unknown)}")
    options = BotOptions()
    updates = {}
    for key, value in data.items():
        updates[key] = _coerce_bot_value(key, value)
    options = replace(options, **updates)
    if options.job_ttl_hours <= 0:
        raise ConfigError("bot.job_ttl_hours должен быть больше 0")
    if options.max_upload_mb <= 0:
        raise ConfigError("bot.max_upload_mb должен быть больше 0")
    if options.webapp_url:
        if not options.webapp_url.startswith(("http://", "https://")):
            raise ConfigError("bot.webapp_url должен начинаться с http:// или https://")
        options = replace(options, webapp_url=options.webapp_url.rstrip("/"))
    return options


def remote_options_from_dict(data: dict[str, Any]) -> RemoteOptions:
    known = {f.name for f in fields(RemoteOptions)}
    unknown = sorted(set(data) - set(known))
    if unknown:
        raise ConfigError(f"Неизвестные ключи [remote]: {', '.join(unknown)}")
    options = RemoteOptions()
    updates: dict[str, Any] = {}
    for key, value in data.items():
        if key == "backend":
            if not isinstance(value, str) or value not in {"local", "colab"}:
                raise ConfigError("remote.backend должен быть local или colab")
            updates[key] = value
        elif key in {"server_url", "admin_token", "worker_token"}:
            if not isinstance(value, str):
                raise ConfigError(f"remote.{key} должен быть строкой")
            updates[key] = value
        elif key in {"job_timeout", "poll_interval"}:
            updates[key] = _as_float(key, value)
        else:
            raise ConfigError(f"Некорректный ключ [remote]: {key}")
    options = replace(options, **updates)
    options = replace(options, server_url=options.server_url.rstrip("/"))
    if not options.server_url.startswith(("http://", "https://")):
        raise ConfigError("remote.server_url должен начинаться с http:// или https://")
    if options.job_timeout <= 0:
        raise ConfigError("remote.job_timeout должен быть больше 0")
    if options.poll_interval < 0.5:
        raise ConfigError("remote.poll_interval должен быть >= 0.5")
    if options.backend == "colab" and (not options.admin_token or not options.worker_token):
        raise ConfigError(
            "Для remote.backend='colab' нужны admin_token и worker_token "
            "(из .env на VPS / vocalremover.toml)"
        )
    return options


def find_config_path(path: str | Path | None = None) -> Path | None:
    """Ищет файл конфигурации: явный путь -> env -> ./vocalremover.toml -> ~/.config."""
    if path is not None:
        candidate = Path(path).expanduser()
        if not candidate.is_file():
            raise ConfigError(f"Файл конфигурации не найден: {candidate}")
        return candidate
    env_path = os.environ.get("VOCALREMOVER_CONFIG")
    if env_path:
        candidate = Path(env_path).expanduser()
        if not candidate.is_file():
            raise ConfigError(f"Файл конфигурации из VOCALREMOVER_CONFIG не найден: {candidate}")
        return candidate
    for candidate in (
        Path.cwd() / "vocalremover.toml",
        Path.home() / ".config" / "vocalremover" / "config.toml",
    ):
        if candidate.is_file():
            return candidate
    return None


def load_config(
    path: str | Path | None = None,
) -> tuple[RenderSettings, BotOptions, RemoteOptions, Path | None]:
    """Читает TOML-конфиг. Возвращает (настройки, бот, remote, путь к файлу)."""
    config_path = find_config_path(path)
    render_data: dict[str, Any] = {}
    bot_data: dict[str, Any] = {}
    remote_data: dict[str, Any] = {}
    if config_path is not None:
        try:
            raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
        except tomllib.TOMLDecodeError as exc:
            raise ConfigError(f"Ошибка синтаксиса TOML в {config_path}: {exc}") from exc
        render_data = {k: v for k, v in raw.items() if k not in {"bot", "remote"}}
        if "bot" in raw:
            if not isinstance(raw["bot"], dict):
                raise ConfigError("Секция [bot] должна быть таблицей")
            bot_data = dict(raw["bot"])
        if "remote" in raw:
            if not isinstance(raw["remote"], dict):
                raise ConfigError("Секция [remote] должна быть таблицей")
            remote_data = dict(raw["remote"])

    settings = settings_from_dict(render_data)
    bot_options = bot_options_from_dict(bot_data)
    remote_options = remote_options_from_dict(remote_data)

    env_token = os.environ.get("TELEGRAM_BOT_TOKEN")
    if env_token:
        bot_options = replace(bot_options, token=env_token.strip())
    env_webapp = os.environ.get("TELEGRAM_WEBAPP_URL")
    if env_webapp is not None:
        webapp_url = env_webapp.strip().rstrip("/")
        if webapp_url and not webapp_url.startswith(("http://", "https://")):
            raise ConfigError("TELEGRAM_WEBAPP_URL должен начинаться с http:// или https://")
        bot_options = replace(bot_options, webapp_url=webapp_url)
    env_allowed = os.environ.get("TELEGRAM_ALLOWED_USERS")
    if env_allowed is not None and env_allowed.strip():
        ids: list[int] = []
        for part in env_allowed.split(","):
            part = part.strip()
            if not part:
                continue
            if not _INT_RE.match(part):
                raise ConfigError("TELEGRAM_ALLOWED_USERS: ожидались chat id через запятую")
            ids.append(int(part))
        bot_options = replace(bot_options, allowed_users=ids)
    env_admins = os.environ.get("TELEGRAM_ADMIN_USERS")
    if env_admins is not None and env_admins.strip():
        ids = []
        for part in env_admins.split(","):
            part = part.strip()
            if not part:
                continue
            if not _INT_RE.match(part):
                raise ConfigError("TELEGRAM_ADMIN_USERS: ожидались chat id через запятую")
            ids.append(int(part))
        bot_options = replace(bot_options, admin_users=ids)
    env_backend = os.environ.get("VOCALREMOVER_BACKEND")
    if env_backend:
        if env_backend not in {"local", "colab"}:
            raise ConfigError("VOCALREMOVER_BACKEND должен быть local или colab")
        remote_options = replace(remote_options, backend=env_backend)
    env_server = os.environ.get("VOCALREMOVER_REMOTE_URL")
    if env_server:
        remote_options = replace(remote_options, server_url=env_server.strip().rstrip("/"))
    env_admin = os.environ.get("VOCALREMOVER_REMOTE_ADMIN_TOKEN")
    if env_admin:
        remote_options = replace(remote_options, admin_token=env_admin.strip())
    env_worker = os.environ.get("VOCALREMOVER_REMOTE_WORKER_TOKEN")
    if env_worker:
        remote_options = replace(remote_options, worker_token=env_worker.strip())
    if remote_options.backend == "colab" and (
        not remote_options.admin_token or not remote_options.worker_token
    ):
        raise ConfigError(
            "Для remote.backend='colab' нужны admin_token и worker_token "
            "(в [remote] или VOCALREMOVER_REMOTE_*_TOKEN)"
        )

    return settings, bot_options, remote_options, config_path
