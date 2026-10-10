"""Выделение вокала из трека моделью bs-roformer -> получаем минус (instrumental)."""

from __future__ import annotations

import argparse
from pathlib import Path

# Лёгкая (204 МБ) vocals-модель по умолчанию — на 4 ГБ VRAM хватает.
# Хотите другое качество — передайте slug из `bs-roformer-download --list-models`.
DEFAULT_MODEL = "roformer-model-bs-roformer-vocals-resurrection-by-unwa"


def separate(wav_path: Path, store_dir: Path, model_slug: str = DEFAULT_MODEL,
             device: str | None = None) -> Path:
    """Запускает bs-roformer над папкой с wav. Возвращает путь к *_instrumental.wav."""
    store_dir.mkdir(parents=True, exist_ok=True)

    args = argparse.Namespace(
        model_type="bs_roformer",
        model_path=None,
        config_path=None,
        model=model_slug,
        models_dir=None,
        input_folder=str(wav_path.parent),
        store_dir=str(store_dir),
        device=device,
        device_ids=None,
    )

    # proc_folder всё делает сам: резолвит модель (скачает при первом запуске),
    # строит модель, гоняет инференс и пишет {stem}_vocals.wav / {stem}_instrumental.wav
    from bs_roformer.inference import proc_folder
    proc_folder(args)

    stem = wav_path.stem
    instrumental = store_dir / f"{stem}_instrumental.wav"
    if not instrumental.exists():
        # Фолбэк: в папке только один трек, просто берём единственный инструментал
        candidates = sorted(store_dir.glob("*_instrumental.wav"))
        if not candidates:
            raise FileNotFoundError(
                f"Не найден инструментал в {store_dir}; найдено: "
                f"{[p.name for p in store_dir.glob('*.wav')]}"
            )
        instrumental = candidates[0]
    return instrumental
