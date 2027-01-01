"""CLI: берём ссылку на YouTube (или локальный файл), получаем минус (instrumental)."""

from __future__ import annotations

import argparse
import logging
import shutil
import sys
import traceback
from dataclasses import replace
from pathlib import Path
from typing import Any

from .audio import prepare_local_audio, render_minus
from .config import (
    DEFAULT_PROFILE,
    ENSEMBLE_ALGORITHMS,
    PRECISION_CHOICES,
    PROFILES,
    SUPPORTED_FORMATS,
    ConfigError,
    RenderSettings,
    effective_model_summary,
    load_config,
    parse_model_list,
    resolve_settings,
    validate_settings,
)
from .separate import (
    configure_device_env,
    list_ensemble_presets,
    resolve_models,
    search_models,
    separate,
)
from .youtube import download_audio


def run(
    source: str,
    settings: RenderSettings,
    *,
    log_level: int = logging.INFO,
) -> Path:
    """Скачивает/готовит аудио, отделяет вокал и сохраняет минус. Возвращает путь к файлу."""
    effective = resolve_settings(validate_settings(settings))
    configure_device_env(effective.device)

    # Проверяем модели/ансамбль до долгого скачивания.
    if effective.ensemble_preset:
        presets = list_ensemble_presets(effective.model_file_dir)
        if effective.ensemble_preset not in presets:
            raise ConfigError(
                f"Ансамбль {effective.ensemble_preset!r} не найден. "
                f"Доступны: {', '.join(presets)}"
            )
    else:
        resolve_models(effective)

    outdir = effective.output_dir.expanduser().resolve()
    work = outdir / "_work"
    outdir.mkdir(parents=True, exist_ok=True)

    local_path = Path(source).expanduser()
    if local_path.is_file():
        print(f"[1/3] Готовлю локальный файл {local_path}")
        wav_path, title = prepare_local_audio(local_path, work)
    else:
        print(f"[1/3] Скачиваю аудио из {source}")
        wav_path, title = download_audio(source, work)

    print(
        f"[2/3] Отделяю вокал (профиль: {effective.profile}, "
        f"модель: {effective_model_summary(effective)})"
    )
    print("      При первом запуске модель скачается в ~/.cache/vocalremover/models")
    stems_dir = work / "stems"
    stems = separate(wav_path, stems_dir, effective, log_level=log_level)

    print(
        f"[3/3] Собираю минус ({effective.format}, {effective.bitrate}; "
        f"остаток вокала {effective.vocal_bleed:g}%, громкость {effective.gain_db:+g} dB)"
    )
    out_path = outdir / f"{title}_minus.{effective.format}"
    render_minus(stems, out_path, effective, work)

    if effective.keep_vocals:
        vocals_out = outdir / f"{title}_vocals.wav"
        shutil.copyfile(stems.vocals, vocals_out)
        print(f"[i] Вокал сохранён: {vocals_out}")

    if not effective.keep_work:
        shutil.rmtree(work, ignore_errors=True)

    print(f"\nГотово! Минус: {out_path}")
    return out_path


def to_mp3(wav_path: Path, mp3_path: Path, bitrate: str = "320k") -> Path:
    """Совместимость со старым API: конвертирует wav в mp3 через ffmpeg."""
    from .audio import encode_audio

    return encode_audio(wav_path, mp3_path, fmt="mp3", bitrate=bitrate)


def _print_models(query: str | None, limit: int, model_file_dir: Path) -> None:
    models = search_models(query or "", model_file_dir, limit=max(1, limit))
    if not models:
        print("Ничего не нашлось. Попробуйте другой запрос или без --filter.")
        return
    print(f"{'Файл модели':52} {'Тип':7} {'Inst SDR':>8} {'Voc SDR':>8}  Название")
    print("-" * 120)
    for filename, info in models:
        sdr = info.get("SDR") or {}
        inst = sdr.get("instrumental")
        voc = sdr.get("vocals")
        inst_s = f"{inst:.2f}" if isinstance(inst, (int, float)) else "—"
        voc_s = f"{voc:.2f}" if isinstance(voc, (int, float)) else "—"
        print(
            f"{filename:52} {str(info.get('Type', '?')):7} {inst_s:>8} {voc_s:>8}  "
            f"{info.get('Name', '')}"
        )
    print("\nИспользование: vocalremover URL --model <файл модели>")
    print("Любую модель/ансамбль можно задать в vocalremover.toml или в боте.")


def _print_profiles() -> None:
    for name, profile in PROFILES.items():
        default = " (по умолчанию)" if name == DEFAULT_PROFILE else ""
        print(f"{profile.label} {name}{default}")
        print(f"  {profile.description}")
        print(f"  Модели: {profile.model_summary()}")
        if profile.params:
            print(f"  Параметры: {profile.params}")
        print()


def _print_presets(query: str | None, limit: int, model_file_dir: Path) -> None:
    presets = list_ensemble_presets(model_file_dir)
    items = list(presets.items())
    if query:
        q = query.lower()
        items = [
            (name, info)
            for name, info in items
            if q in name.lower() or q in str(info.get("description", "")).lower()
        ]
    if not items:
        print("Ансамбли не найдены.")
        return
    for name, info in items[: max(1, limit)]:
        print(f"{name}: {info.get('name', '')}")
        print(f"  {info.get('description', '')}")
        print(f"  Модели: {', '.join(info.get('models', []))}")
        print(f"  Алгоритм: {info.get('algorithm', 'avg_wave')}")
        print()
    print("Использование: vocalremover URL --ensemble-preset <имя>")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vocalremover",
        description=(
            "Берёт ссылку на YouTube (или локальный аудиофайл) и делает минус (instrumental). "
            "Поддерживает выбор моделей/ансамблей и тонкую настройку."
        ),
    )
    parser.add_argument(
        "source",
        nargs="?",
        help="ссылка на YouTube (или другой сайт для yt-dlp) либо путь к локальному аудиофайлу",
    )
    parser.add_argument(
        "--config",
        default=None,
        help="путь к TOML-конфигу (по умолчанию ./vocalremover.toml или ~/.config/vocalremover/config.toml)",
    )
    parser.add_argument("-o", "--out", dest="output_dir", default=None,
                        help="куда класть результат (по умолчанию ./output)")

    models = parser.add_argument_group("модель и качество")
    models.add_argument("--profile", choices=list(PROFILES), default=None,
                        help="профиль качества: fast, balanced (по умолчанию), quality")
    models.add_argument("--model", action="append", default=None,
                        help="файл модели audio-separator, старый slug или имя; можно несколько раз/через запятую для ансамбля")
    models.add_argument("--ensemble-preset", default=None,
                        help="готовый ансамбль audio-separator (см. --list-presets)")
    models.add_argument("--ensemble-algorithm", choices=ENSEMBLE_ALGORITHMS, default=None,
                        help="алгоритм смешивания моделей (по умолчанию avg_wave)")
    models.add_argument("--models-dir", dest="model_file_dir", default=None,
                        help="папка кеша моделей (по умолчанию ~/.cache/vocalremover/models)")
    models.add_argument("--list-models", action="store_true",
                        help="показать доступные модели и выйти (--filter, --limit)")
    models.add_argument("--list-presets", action="store_true",
                        help="показать готовые ансамбли audio-separator и выйти")
    models.add_argument("--list-profiles", action="store_true",
                        help="показать встроенные профили качества и выйти")
    models.add_argument("--filter", default=None,
                        help="фильтр для --list-models / --list-presets")
    models.add_argument("--limit", type=int, default=30,
                        help="сколько строк показать в списках (по умолчанию 30)")

    tuning = parser.add_argument_group("настройки инференса")
    tuning.add_argument("--device", default=None,
                        help="auto (по умолчанию), cpu, cuda или cuda:N")
    tuning.add_argument("--precision", choices=PRECISION_CHOICES, default=None,
                        help="fp32 (по умолчанию, обычно быстрее на GTX 16xx), autocast или fp16 (меньше VRAM)")
    tuning.add_argument("--compile", dest="torch_compile", action=argparse.BooleanOptionalAction,
                        default=None, help="включить torch.compile (медленный первый запуск)")
    tuning.add_argument("--overlap", type=int, default=None,
                        help="число перекрывающихся окон RoFormer (None = из конфига модели; больше = качественнее и медленнее)")
    tuning.add_argument("--segment-size", type=int, default=None,
                        help="переопределить размер сегмента модели (обычно не нужно)")
    tuning.add_argument("--batch-size", type=int, default=None,
                        help="размер батча для MDXC/MDX (None = из конфига модели)")
    tuning.add_argument("--pitch-shift", type=int, default=None,
                        help="сдвиг высоты при обработке, полутона (-12..12; полезно для очень низких/высоких вокалов)")
    tuning.add_argument("--chunk-duration", type=float, default=None,
                        help="нарезать длинные треки на куски по N секунд (экономия VRAM)")
    tuning.add_argument("--normalization", type=float, default=None,
                        help="пиковая нормализация стемов (по умолчанию 1.0 — без изменения уровней)")
    tuning.add_argument("--amplification", type=float, default=None,
                        help="минимальный пик для усиления тихих стемов (по умолчанию 0.0)")
    tuning.add_argument("--invert-spect", action=argparse.BooleanOptionalAction,
                        default=None, help="инвертировать вторичный стем по спектру")

    output = parser.add_argument_group("постобработка и вывод")
    output.add_argument("--vocal-bleed", "--bleed", dest="vocal_bleed", type=float, default=None,
                        help="оставить в минусе N%% изолированного вокала (0 — чистый минус, 100 — оригинал)")
    output.add_argument("--gain-db", "--gain", dest="gain_db", type=float, default=None,
                        help="громкость итогового минуса в дБ (например -3 или +2)")
    output.add_argument("--format", choices=SUPPORTED_FORMATS, default=None,
                        help="формат результата (по умолчанию mp3)")
    output.add_argument("--bitrate", default=None,
                        help="битрейт для mp3/m4a/ogg (по умолчанию 320k)")
    output.add_argument("--keep-work", action=argparse.BooleanOptionalAction, default=None,
                        help="не удалять временные файлы (лежат в <out>/_work)")
    output.add_argument("--keep-vocals", action=argparse.BooleanOptionalAction, default=None,
                        help="сохранить отдельную вокальную дорожку wav")
    parser.add_argument("--debug", action="store_true", help="показать traceback при ошибке")
    return parser


def _apply_cli_overrides(args: argparse.Namespace, settings: RenderSettings) -> RenderSettings:
    updates: dict[str, Any] = {}
    if args.output_dir is not None:
        updates["output_dir"] = Path(args.output_dir).expanduser()
    if args.model_file_dir is not None:
        updates["model_file_dir"] = Path(args.model_file_dir).expanduser()
    if args.device is not None:
        updates["device"] = args.device
    if args.precision is not None:
        updates["precision"] = args.precision
    if args.torch_compile is not None:
        updates["torch_compile"] = args.torch_compile
    if args.overlap is not None:
        updates["overlap"] = args.overlap
    if args.segment_size is not None:
        updates["segment_size"] = args.segment_size
    if args.batch_size is not None:
        updates["batch_size"] = args.batch_size
    if args.pitch_shift is not None:
        updates["pitch_shift"] = args.pitch_shift
    if args.chunk_duration is not None:
        updates["chunk_duration"] = args.chunk_duration
    if args.normalization is not None:
        updates["normalization"] = args.normalization
    if args.amplification is not None:
        updates["amplification"] = args.amplification
    if args.invert_spect is not None:
        updates["invert_spect"] = args.invert_spect
    if args.vocal_bleed is not None:
        updates["vocal_bleed"] = args.vocal_bleed
    if args.gain_db is not None:
        updates["gain_db"] = args.gain_db
    if args.format is not None:
        updates["format"] = args.format
    if args.bitrate is not None:
        updates["bitrate"] = args.bitrate
    if args.keep_work is not None:
        updates["keep_work"] = args.keep_work
    if args.keep_vocals is not None:
        updates["keep_vocals"] = args.keep_vocals
    if args.ensemble_algorithm is not None:
        updates["ensemble_algorithm"] = args.ensemble_algorithm

    if args.profile is not None and args.model is None and args.ensemble_preset is None:
        updates["profile"] = args.profile
        # Явный выбор профиля на CLI заменяет модель/ансамбль из конфига.
        updates["model"] = []
        updates["ensemble_preset"] = None
    elif args.profile is not None:
        updates["profile"] = args.profile

    if args.model is not None and args.ensemble_preset is not None:
        raise ConfigError("Нельзя одновременно указывать --model и --ensemble-preset.")
    if args.model is not None:
        updates["model"] = parse_model_list(args.model)
        updates["ensemble_preset"] = None
    if args.ensemble_preset is not None:
        updates["ensemble_preset"] = args.ensemble_preset
        updates["model"] = []

    return validate_settings(replace(settings, **updates))


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        settings, _, _, config_path = load_config(args.config)
        settings = _apply_cli_overrides(args, settings)
        if config_path:
            print(f"[config] {config_path}", file=sys.stderr)
    except ConfigError as exc:
        print(f"Ошибка конфигурации: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.list_profiles:
        _print_profiles()
        return
    if args.list_models:
        _print_models(args.filter, args.limit, settings.model_file_dir)
        return
    if args.list_presets:
        _print_presets(args.filter, args.limit, settings.model_file_dir)
        return
    if not args.source:
        parser.error("нужна ссылка на YouTube или путь к локальному файлу (либо --list-models/--list-presets)")

    try:
        run(args.source, settings, log_level=logging.DEBUG if args.debug else logging.INFO)
    except KeyboardInterrupt:
        print("\nПрервано пользователем.", file=sys.stderr)
        sys.exit(130)
    except ConfigError as exc:
        print(f"Ошибка: {exc}", file=sys.stderr)
        sys.exit(2)
    except Exception as exc:
        if args.debug:
            traceback.print_exc()
        else:
            print(f"Ошибка: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
