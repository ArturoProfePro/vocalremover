"""Скачивание аудио с YouTube через yt-dlp + нормализация в WAV (44.1 kHz stereo float)."""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

from yt_dlp import YoutubeDL

_ILLEGAL_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

SR = 44100


def sanitize_filename(name: str, maxlen: int = 120) -> str:
    """Превращает название видео в безопасное имя файла."""
    cleaned = _ILLEGAL_CHARS.sub("_", name).strip(" .")
    return (cleaned[:maxlen] or "track").strip(" .") or "track"


def _ytdl_opts(dest_dir: Path, name: str) -> dict:
    return {
        "format": "bestaudio/best",
        "outtmpl": str(dest_dir / f"{name}.%(ext)s"),
        "final_ext": "wav",
        "postprocessors": [
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "wav",
                "preferredquality": "0",
            }
        ],
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 10,
        "socket_timeout": 30,
    }


def _clean_url(url: str) -> str:
    """Убирает бэш-эскейпы (\\? и т.п.) и дополняет схему — пользователи часто
    копируют URL уже заэкранированным."""
    u = url.strip().replace("\\", "")
    if not u.startswith(("http://", "https://")):
        u = "https://" + u
    return u


def _extract_video_info(url: str) -> dict:
    """Достаёт info о видео; падает с понятной ошибкой, если это не видео."""
    with YoutubeDL({"quiet": True, "noplaylist": True}) as ydl:
        info = ydl.extract_info(url, download=False)
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise ValueError("Плейлист пуст.")
        info = entries[0]
    if not info.get("title"):
        raise ValueError(
            f"По ссылке {url} не нашлось видео (title пустой). "
            "Проверь URL — должен быть вида https://www.youtube.com/watch?v=XXXX"
        )
    if not info.get("duration"):
        raise ValueError(
            f"По ссылке {url} найдено '{info['title']}', но это не видео "
            "(нет длительности). Проверь URL."
        )
    return info


def download_audio(url: str, dest_dir: Path) -> tuple[Path, str]:
    """Качает аудио из YouTube в dest_dir. Возвращает (путь к wav, название)."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    url = _clean_url(url)

    # Сначала узнаем название видео (без скачивания)
    info = _extract_video_info(url)
    title = sanitize_filename(info.get("title") or "track")
    duration = info.get("duration") or 0

    print(f"[youtube] Название: {title} ({duration // 60}:{duration % 60:02d})")
    print("[youtube] Скачиваю аудио...")
    with YoutubeDL(_ytdl_opts(dest_dir, title)) as ydl:
        ydl.download([url])

    wavs = sorted(dest_dir.glob(f"{title}.wav")) or sorted(dest_dir.glob("*.wav"))
    if not wavs:
        found = [p.name for p in dest_dir.iterdir()]
        raise FileNotFoundError(
            f"yt-dlp не создал wav в {dest_dir} (файлы в папке: {found}). "
            "Видео может быть недоступно/age-restricted."
        )

    wav_path = wavs[0]
    print(f"[youtube] Скачано: {wav_path}")
    return normalize_wav(wav_path, dest_dir), title


def normalize_wav(wav_path: Path, dest_dir: Path) -> Path:
    """Приводит wav к 44100 Hz / stereo / float32 — формату, который ждёт bs-roformer."""
    out_path = dest_dir / f"{wav_path.stem}.norm.wav"
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(wav_path),
        "-ar", str(SR), "-ac", "2",
        "-c:a", "pcm_f32le",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        print(f"[ffmpeg] не удалось нормализовать, оставляю как есть:\n{proc.stderr}", file=sys.stderr)
        return wav_path
    wav_path.unlink(missing_ok=True)
    return out_path
