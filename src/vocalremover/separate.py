"""Разделение трека на вокал и минус через audio-separator (RoFormer/MelBand/MDX/Demucs)."""

from __future__ import annotations

import logging
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, Iterator

import numpy as np
import soundfile as sf

from .config import (
    DEFAULT_MODELS_DIR,
    MODEL_ALIASES,
    ConfigError,
    RenderSettings,
    resolve_settings,
    validate_settings,
)

_STEM_RE = re.compile(r"_\(([^)]+)\)")

# Псевдонимы для совместимости со старыми командами (см. README).
DEFAULT_MODEL = "mel_band_roformer_instrumental_becruily.ckpt"


@dataclass(frozen=True)
class SeparatedStems:
    """Пути к извлечённым дорожкам (все wav, 44.1 кГц stereo float)."""

    vocals: Path
    instrumental: Path
    outputs: tuple[Path, ...]
    model_summary: str


def configure_device_env(device: str) -> None:
    """Настраивает CUDA_VISIBLE_DEVICES до инициализации CUDA.

    audio-separator сам выбирает CUDA при наличии; чтобы форсировать cpu или cuda:N,
    выставляем переменную окружения до первого обращения к GPU.
    """
    if device == "cpu":
        os.environ["CUDA_VISIBLE_DEVICES"] = ""
    elif device.startswith("cuda:"):
        os.environ["CUDA_VISIBLE_DEVICES"] = device.split(":", 1)[1]


@contextmanager
def _device_env(device: str) -> Iterator[None]:
    old = os.environ.get("CUDA_VISIBLE_DEVICES")
    try:
        configure_device_env(device)
        yield
    finally:
        if device == "cpu" or device.startswith("cuda:"):
            if old is None:
                os.environ.pop("CUDA_VISIBLE_DEVICES", None)
            else:
                os.environ["CUDA_VISIBLE_DEVICES"] = old


@lru_cache(maxsize=4)
def _model_registry(model_file_dir: str) -> dict[str, dict[str, Any]]:
    from audio_separator.separator import Separator

    sep = Separator(
        info_only=True,
        model_file_dir=model_file_dir,
        log_level=logging.ERROR,
    )
    raw = sep.list_supported_model_files()
    registry: dict[str, dict[str, Any]] = {}
    for model_type, models in raw.items():
        if not isinstance(models, dict):
            continue
        for name, data in models.items():
            if not isinstance(data, dict) or not data.get("filename"):
                continue
            filename = str(data["filename"])
            raw_scores = data.get("scores") or {}
            sdr: dict[str, float] = {}
            for stem, score in raw_scores.items():
                if isinstance(score, dict) and isinstance(score.get("SDR"), (int, float)):
                    sdr[str(stem).lower()] = float(score["SDR"])
            registry[filename] = {
                "Name": name,
                "Type": model_type,
                "SDR": sdr,
                "scores": raw_scores,
                "Stems": data.get("stems") or [],
            }
    return registry


@lru_cache(maxsize=4)
def _presets_registry(model_file_dir: str) -> dict[str, dict[str, Any]]:
    from audio_separator.separator import Separator

    sep = Separator(
        info_only=True,
        model_file_dir=model_file_dir,
        log_level=logging.ERROR,
    )
    return sep.list_ensemble_presets()


def list_models(model_file_dir: str | Path = DEFAULT_MODELS_DIR) -> dict[str, dict[str, Any]]:
    """Словарь доступных моделей audio-separator: filename -> метаданные."""
    path = Path(model_file_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return _model_registry(str(path))


def list_ensemble_presets(
    model_file_dir: str | Path = DEFAULT_MODELS_DIR,
) -> dict[str, dict[str, Any]]:
    """Словарь готовых ансамблей audio-separator."""
    path = Path(model_file_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    return _presets_registry(str(path))


def search_models(
    query: str,
    model_file_dir: str | Path = DEFAULT_MODELS_DIR,
    limit: int = 20,
) -> list[tuple[str, dict[str, Any]]]:
    """Ищет модели по имени файла/названию. Сортирует по SDR (instrumental, затем vocals)."""
    registry = list_models(model_file_dir)
    q = query.strip().lower()
    matches: list[tuple[str, dict[str, Any]]] = []
    for filename, info in registry.items():
        haystack = f"{filename} {info.get('Name', '')}".lower()
        if not q or q in haystack:
            matches.append((filename, info))

    def score(item: tuple[str, dict[str, Any]]) -> tuple[float, float, str]:
        sdr = item[1].get("SDR") or {}
        inst = sdr.get("instrumental")
        voc = sdr.get("vocals")
        return (
            -(float(inst) if inst is not None else -1.0),
            -(float(voc) if voc is not None else -1.0),
            item[0].lower(),
        )

    matches.sort(key=score)
    return matches[:limit]


def resolve_model_name(query: str, model_file_dir: str | Path = DEFAULT_MODELS_DIR) -> str:
    """Превращает slug/человеческое имя/часть имени в filename модели audio-separator."""
    q = query.strip()
    if not q:
        raise ConfigError("Пустое имя модели.")
    if q in MODEL_ALIASES:
        return MODEL_ALIASES[q]
    registry = list_models(model_file_dir)
    if q in registry:
        return q
    ql = q.lower()
    for filename, info in registry.items():
        if filename.lower() == ql or str(info.get("Name", "")).lower() == ql:
            return filename
    matches = search_models(q, model_file_dir, limit=8)
    if len(matches) == 1:
        return matches[0][0]
    if not matches:
        raise ConfigError(
            f"Модель {query!r} не найдена. Посмотри список: `vocalremover --list-models`"
        )
    names = "\n".join(f"  - {fn} — {info.get('Name', '')}" for fn, info in matches[:5])
    raise ConfigError(f"Модель {query!r} неоднозначна, подходят несколько:\n{names}")


def resolve_models(settings: RenderSettings) -> list[str]:
    """Возвращает итоговый список filename'ов моделей с учётом профиля и алиасов."""
    effective = resolve_settings(settings)
    if effective.ensemble_preset:
        return []
    return [resolve_model_name(m, effective.model_file_dir) for m in effective.model]


def _audio_duration(wav_path: Path) -> float:
    try:
        return float(sf.info(str(wav_path)).duration)
    except Exception:
        return 0.0


def _auto_chunk_duration(settings: RenderSettings, wav_path: Path) -> float | None:
    """Для длинных треков на GPU с 4 ГБ VRAM добавляет чанкование, чтобы не словить OOM."""
    if settings.chunk_duration is not None:
        return settings.chunk_duration
    if settings.device == "cpu":
        return None
    duration = _audio_duration(wav_path)
    if duration <= 240:
        return None
    try:
        import torch

        if not torch.cuda.is_available():
            return None
        total = torch.cuda.get_device_properties(0).total_memory
    except Exception:
        return None
    if total <= int(4.6 * 1024**3):
        print(
            "[separate] Трек длиннее 4 минут на GPU <=4 ГБ: включаю нарезку по 240 с "
            "для экономии VRAM."
        )
        return 240.0
    return None


def _ensure_stereo(data: np.ndarray) -> np.ndarray:
    if data.ndim == 1:
        data = data[:, None]
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    return data.astype(np.float32, copy=False)


def _write_wav(path: Path, data: np.ndarray, sample_rate: int) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), data, sample_rate, subtype="FLOAT")
    return path


def _sum_wavs(paths: list[Path], out_path: Path) -> Path:
    audios: list[np.ndarray] = []
    sr: int | None = None
    for path in paths:
        data, sample_rate = sf.read(str(path), dtype="float32", always_2d=True)
        data = _ensure_stereo(data)
        if sr is None:
            sr = int(sample_rate)
        elif int(sample_rate) != sr:
            raise RuntimeError(f"Разная частота дискретизации у стемов: {path}")
        audios.append(data)
    length = min(a.shape[0] for a in audios)
    assert sr is not None
    total = np.zeros((length, audios[0].shape[1]), dtype=np.float32)
    for audio in audios:
        total += audio[:length]
    return _write_wav(out_path, total, sr)


def _subtract_wavs(mix_path: Path, vocals_path: Path, out_path: Path) -> Path:
    mix, sr_mix = sf.read(str(mix_path), dtype="float32", always_2d=True)
    vocals, sr_voc = sf.read(str(vocals_path), dtype="float32", always_2d=True)
    mix = _ensure_stereo(mix)
    vocals = _ensure_stereo(vocals)
    if int(sr_mix) != int(sr_voc):
        raise RuntimeError("У микса и вокала разная частота дискретизации")
    length = min(mix.shape[0], vocals.shape[0])
    result = mix[:length] - vocals[:length]
    return _write_wav(out_path, result, int(sr_mix))


def _stem_label(path: Path) -> str:
    match = _STEM_RE.search(path.name)
    return match.group(1).strip().lower() if match else ""


def _label_is_vocals(label: str) -> bool:
    return "vocal" in label


def _label_is_instrumental(label: str) -> bool:
    return label in {"instrumental", "other", "inst", "no_vocals", "instrumental*"}


def separate(
    wav_path: Path,
    store_dir: Path,
    settings: RenderSettings,
    *,
    log_level: int = logging.INFO,
) -> SeparatedStems:
    """Запускает audio-separator и возвращает стандартизированные пути к вокалу и минусу."""
    effective = resolve_settings(validate_settings(settings))
    store_dir.mkdir(parents=True, exist_ok=True)
    store_dir = store_dir.resolve()

    with _device_env(effective.device):
        models = resolve_models(effective)
        ensemble_preset = effective.ensemble_preset
        if ensemble_preset:
            presets = list_ensemble_presets(effective.model_file_dir)
            if ensemble_preset not in presets:
                raise ConfigError(
                    f"Ансамбль {ensemble_preset!r} не найден. Доступны: {', '.join(presets)}"
                )

        chunk_duration = _auto_chunk_duration(effective, wav_path)

        from audio_separator.separator import Separator

        sep_kwargs: dict[str, Any] = dict(
            log_level=log_level,
            model_file_dir=str(effective.model_file_dir),
            output_dir=str(store_dir),
            output_format="WAV",
            normalization_threshold=effective.normalization,
            amplification_threshold=effective.amplification,
            invert_using_spec=effective.invert_spect,
            sample_rate=44100,
            use_soundfile=True,
            use_autocast=effective.precision == "autocast",
            use_native_fp16=effective.precision == "fp16",
            use_torch_compile=effective.torch_compile,
            chunk_duration=chunk_duration,
            mdxc_params={
                "segment_size": effective.segment_size or 256,
                "override_model_segment_size": effective.segment_size is not None,
                "batch_size": effective.batch_size,
                "overlap": effective.overlap,
                "pitch_shift": effective.pitch_shift,
            },
        )
        if ensemble_preset:
            sep_kwargs["ensemble_preset"] = ensemble_preset
        elif effective.ensemble_algorithm:
            sep_kwargs["ensemble_algorithm"] = effective.ensemble_algorithm

        separator = Separator(**sep_kwargs)
        if ensemble_preset:
            separator.load_model()
            model_summary = f"ансамбль {ensemble_preset}"
        else:
            if not models:
                raise ConfigError("Не выбрана ни одна модель.")
            separator.load_model(model_filename=models if len(models) > 1 else models[0])
            model_summary = (
                ", ".join(models) if len(models) > 1 else models[0]
            )

        raw_outputs = separator.separate(str(wav_path))

    outputs: list[Path] = []
    for raw in raw_outputs or []:
        candidate = Path(raw)
        if not candidate.is_absolute():
            in_store = store_dir / candidate
            if in_store.exists():
                candidate = in_store
        if not candidate.exists():
            alt = store_dir / candidate.name
            if alt.exists():
                candidate = alt
        if candidate.exists():
            outputs.append(candidate)
    if not outputs:
        outputs = sorted(store_dir.glob(f"{wav_path.stem}_*.wav"))
    if not outputs:
        raise FileNotFoundError(f"audio-separator не создал стемы в {store_dir}")

    vocal_paths: list[Path] = []
    instrumental_paths: list[Path] = []
    other_paths: list[Path] = []
    for path in outputs:
        label = _stem_label(path)
        if _label_is_vocals(label):
            vocal_paths.append(path)
        elif _label_is_instrumental(label):
            instrumental_paths.append(path)
        else:
            other_paths.append(path)

    if not vocal_paths:
        raise FileNotFoundError(
            "Среди выходов audio-separator не нашлось вокального стема: "
            + ", ".join(p.name for p in outputs)
        )
    if len(vocal_paths) == 1:
        vocals_path = vocal_paths[0]
    else:
        vocals_path = _sum_wavs(vocal_paths, store_dir / f"{wav_path.stem}_vocal_sum.wav")

    non_vocal_paths = instrumental_paths + other_paths
    if len(non_vocal_paths) == 1:
        instrumental_path = non_vocal_paths[0]
    elif len(non_vocal_paths) > 1:
        # Мультистем-модель (drums/bass/other/...): складываем всё, кроме вокала.
        instrumental_path = _sum_wavs(
            non_vocal_paths, store_dir / f"{wav_path.stem}_instrumental_sum.wav"
        )
    else:
        # Модель отдала только вокал — считаем минус как исходный микс минус вокал.
        instrumental_path = _subtract_wavs(
            wav_path, vocals_path, store_dir / f"{wav_path.stem}_instrumental.wav"
        )

    return SeparatedStems(
        vocals=vocals_path,
        instrumental=instrumental_path,
        outputs=tuple(outputs),
        model_summary=model_summary,
    )
