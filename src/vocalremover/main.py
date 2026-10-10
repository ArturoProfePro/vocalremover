"""CLI: берём ссылку на YouTube, получаем минус (instrumental) в MP3."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

from .separate import DEFAULT_MODEL, separate
from .youtube import download_audio


def to_mp3(wav_path: Path, mp3_path: Path, bitrate: str = "320k") -> Path:
    """Конвертирует wav в mp3 через ffmpeg."""
    cmd = [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(wav_path),
        "-codec:a", "libmp3lame", "-b:a", bitrate,
        str(mp3_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg не сконвертировал в mp3:\n{proc.stderr}")
    return mp3_path


def run(url: str, out_dir: str, model: str, device: str,
        keep_work: bool = False, keep_vocals: bool = False) -> Path:
    outdir = Path(out_dir).expanduser().resolve()
    work = outdir / "_work"
    outdir.mkdir(parents=True, exist_ok=True)

    print(f"[1/3] Скачиваю аудио из {url}")
    wav_path, title = download_audio(url, work)

    print(f"[2/3] Отделяю вокал (bs-roformer, модель: {model}) — при первом запуске качается ~200-700 МБ")
    stems_dir = work / "stems"
    instrumental = separate(wav_path, stems_dir, model, device=device)

    print("[3/3] Конвертирую минус в mp3 (320 kbps)")
    mp3_path = outdir / f"{title}_minus.mp3"
    to_mp3(instrumental, mp3_path)

    vocals = instrumental.with_name(
        instrumental.stem[: -len("_instrumental")] + "_vocals.wav"
    )
    if vocals.exists():
        if keep_vocals:
            shutil.copy(vocals, outdir / f"{title}_vocals.wav")
        vocals.unlink()
    if not keep_work:
        shutil.rmtree(work, ignore_errors=True)

    print(f"\nГотово! Минус: {mp3_path}")
    return mp3_path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="vocalremover",
        description="Берёт ссылку на YouTube и вытаскивает минус (инструментал) в MP3.",
    )
    parser.add_argument("url", help="ссылка на YouTube-видео")
    parser.add_argument("-o", "--out", default="./output",
                        help="куда класть результат (по умолчанию ./output)")
    parser.add_argument("--model", default=DEFAULT_MODEL,
                        help="slug модели bs-roformer (список: bs-roformer-download --list-models)")
    parser.add_argument("--device", default="auto",
                        help="cuda, cpu или auto (по умолчанию auto)")
    parser.add_argument("--keep-work", action="store_true",
                        help="не удалять временные файлы (wav, стемы)")
    parser.add_argument("--keep-vocals", action="store_true",
                        help="не удалять вокальную дорожку")
    args = parser.parse_args(argv)

    dev = None if args.device == "auto" else args.device
    try:
        run(args.url, args.out, args.model, dev,
            keep_work=args.keep_work, keep_vocals=args.keep_vocals)
    except KeyboardInterrupt:
        print("\nПрервано пользователем.", file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()
