"""Локальные аудиофайлы, микширование стемов и кодирование результата через ffmpeg."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import numpy as np
import soundfile as sf

from .config import RenderSettings
from .separate import SeparatedStems
from .youtube import sanitize_filename

SR = 44100


def _run_ffmpeg(args: list[str], what: str) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg не смог {what}:\n{proc.stderr.strip()}")


def normalize_audio_to_wav(src: Path, dest_dir: Path, stem: str | None = None) -> Path:
    """Приводит любой аудиофайл к WAV 44.1 кГц / stereo / float32, не трогая исходник."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    name = sanitize_filename(stem or src.stem)
    out_path = dest_dir / f"{name}.norm.wav"
    if src.resolve() == out_path.resolve():
        out_path = dest_dir / f"{name}.normalized.wav"
    _run_ffmpeg(
        [
            "-i", str(src),
            "-ar", str(SR), "-ac", "2",
            "-c:a", "pcm_f32le",
            str(out_path),
        ],
        f"нормализовать {src.name}",
    )
    return out_path


def prepare_local_audio(path: Path, dest_dir: Path) -> tuple[Path, str]:
    """Готовит локальный аудиофайл к разделению. Возвращает (wav, безопасное название)."""
    if not path.is_file():
        raise FileNotFoundError(f"Файл не найден: {path}")
    title = sanitize_filename(path.stem)
    wav_path = normalize_audio_to_wav(path, dest_dir, stem=title)
    return wav_path, title


def _read_stereo(path: Path) -> tuple[np.ndarray, int]:
    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    if data.ndim == 1:
        data = data[:, None]
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    return data.astype(np.float32, copy=False), int(sr)


def mix_stems(
    vocals_path: Path,
    instrumental_path: Path,
    out_wav: Path,
    vocal_bleed: float = 0.0,
) -> Path:
    """Микширует минус с долей изолированного вокала.

    vocal_bleed: 0 — чистый минус, 100 — практически оригинал (весь вокал обратно).
    """
    if not (0 <= vocal_bleed <= 100):
        raise ValueError("vocal_bleed должен быть в диапазоне 0..100")
    vocals, sr_v = _read_stereo(vocals_path)
    instrumental, sr_i = _read_stereo(instrumental_path)
    if sr_v != sr_i:
        raise RuntimeError(
            f"Разная частота дискретизации у стемов: вокал {sr_v}, минус {sr_i}"
        )
    length = min(vocals.shape[0], instrumental.shape[0])
    alpha = float(vocal_bleed) / 100.0
    mixed = instrumental[:length] + vocals[:length] * alpha
    out_wav.parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(out_wav), mixed.astype(np.float32), sr_i, subtype="FLOAT")
    return out_wav


def encode_audio(
    input_wav: Path,
    out_path: Path,
    fmt: str = "mp3",
    bitrate: str = "320k",
    gain_db: float = 0.0,
    limiter: bool = False,
) -> Path:
    """Конвертирует wav в нужный формат через ffmpeg, с опциональным усилением/лимитером."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    filters: list[str] = []
    if gain_db:
        filters.append(f"volume={gain_db}dB")
    if limiter:
        filters.append("alimiter=limit=0.98:level=disabled")

    args: list[str] = ["-i", str(input_wav)]
    if filters:
        args += ["-af", ",".join(filters)]
    if fmt == "mp3":
        codec = ["-codec:a", "libmp3lame", "-b:a", bitrate]
    elif fmt == "flac":
        codec = ["-codec:a", "flac"]
    elif fmt == "wav":
        codec = ["-codec:a", "pcm_f32le"]
    elif fmt == "m4a":
        codec = ["-codec:a", "aac", "-b:a", bitrate]
    elif fmt == "ogg":
        codec = ["-codec:a", "libvorbis", "-b:a", bitrate]
    else:
        raise ValueError(f"Неизвестный формат: {fmt}")
    args += codec + [str(out_path)]
    _run_ffmpeg(args, f"сконвертировать в {fmt}")
    return out_path


def render_minus(
    stems: SeparatedStems,
    out_path: Path,
    settings: RenderSettings,
    work_dir: Path,
    *,
    vocal_bleed: float | None = None,
    gain_db: float | None = None,
) -> Path:
    """Собирает итоговый минус с учётом vocal_bleed/gain_db и кодирует в нужный формат."""
    bleed = settings.vocal_bleed if vocal_bleed is None else vocal_bleed
    gain = settings.gain_db if gain_db is None else gain_db
    source_wav = stems.instrumental
    if bleed > 0:
        work_dir.mkdir(parents=True, exist_ok=True)
        source_wav = mix_stems(
            stems.vocals,
            stems.instrumental,
            work_dir / f"{out_path.stem}_mix.wav",
            vocal_bleed=bleed,
        )
    if (
        settings.format == "wav"
        and gain == 0
        and bleed == 0
    ):
        out_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source_wav, out_path)
        return out_path
    return encode_audio(
        source_wav,
        out_path,
        fmt=settings.format,
        bitrate=settings.bitrate,
        gain_db=gain,
        limiter=(bleed > 0 or gain > 0),
    )


def encode_vocals_mp3(vocals_wav: Path, out_mp3: Path, bitrate: str = "320k") -> Path:
    """Кодирует отдельную вокальную дорожку в mp3 (для Telegram-бота)."""
    return encode_audio(vocals_wav, out_mp3, fmt="mp3", bitrate=bitrate)
