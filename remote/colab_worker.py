#!/usr/bin/env python3
"""Colab-воркер: забирает задачи из очереди vocalremover и возвращает минус + стемы.

Запускается в ячейке Colab (launcher подставляет SERVER_URL/WORKER_TOKEN в начало
ячейки) либо локально для тестов:

    VR_SERVER_URL=http://127.0.0.1:8791 VR_WORKER_TOKEN=... python remote/colab_worker.py

Зависимости на Colab доустанавливаются автоматически (audio-separator, audioread).
"""

import importlib.metadata
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
import uuid
from pathlib import Path
from typing import Any

import requests

SERVER_URL = os.environ.get("VR_SERVER_URL", "").rstrip("/")
WORKER_TOKEN = os.environ.get("VR_WORKER_TOKEN", "")
WORKER_ID = os.environ.get("VR_WORKER_ID") or ("colab_" + uuid.uuid4().hex[:8])
MODEL_DIR = Path(
    os.environ.get("VR_MODEL_DIR")
    or ("/content/vocalremover_models" if Path("/content").is_dir() else "~/.cache/vocalremover/models")
).expanduser()
IDLE_TIMEOUT_OVERRIDE = os.environ.get("VR_WORKER_IDLE_TIMEOUT")

STEAM_ALIASES = {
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
_STEM_RE = re.compile(r"_\(([^)]+)\)")


def _log(msg: str) -> None:
    print(f"[worker {WORKER_ID}] {msg}", flush=True)


def _headers() -> dict[str, str]:
    return {"X-Worker-Token": WORKER_TOKEN}


def _session() -> requests.Session:
    s = requests.Session()
    s.headers.update(_headers())
    return s


def _url(path: str) -> str:
    return f"{SERVER_URL}{path}"


def _request_retry(
    method: str,
    url: str,
    *,
    attempts: int = 5,
    timeout: float = 60,
    headers: dict[str, str] | None = None,
    **kwargs: Any,
) -> requests.Response:
    last_exc: Exception | None = None
    merged_headers = {**_headers(), **(headers or {})}
    for i in range(attempts):
        try:
            resp = requests.request(method, url, headers=merged_headers, timeout=timeout, **kwargs)
            if resp.status_code >= 500 or resp.status_code == 429:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            return resp
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            wait = min(15.0, 2.0 * (i + 1))
            _log(f"HTTP {method} {url} failed ({exc}); retry in {wait:.0f}s")
            time.sleep(wait)
    raise RuntimeError(f"Не удалось выполнить {method} {url}: {last_exc}")


def _post_json(path: str, payload: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    resp = _request_retry("POST", _url(path), json=payload, timeout=timeout)
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code} {path}: {resp.text[:500]}")
    try:
        return resp.json()
    except Exception:
        return {}


def _download_input(job_id: str, dest: Path, timeout: float = 300) -> None:
    url = _url(f"/api/worker/job/{job_id}/input") + f"?worker_id={WORKER_ID}"
    last_exc: Exception | None = None
    for attempt in range(6):
        try:
            with requests.get(url, headers=_headers(), stream=True, timeout=(15, timeout)) as resp:
                if resp.status_code >= 400:
                    body = ""
                    try:
                        body = resp.text[:300]
                    except Exception:
                        pass
                    raise RuntimeError(f"HTTP {resp.status_code} download input: {body}")
                with dest.open("wb") as fh:
                    for chunk in resp.iter_content(1024 * 512):
                        if chunk:
                            fh.write(chunk)
            if dest.stat().st_size <= 0:
                raise RuntimeError("пустой входной файл")
            return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            wait = min(15.0, 2.0 * (attempt + 1))
            _log(f"Не удалось скачать input ({exc}); повтор через {wait:.0f}s")
            time.sleep(wait)
    raise RuntimeError(f"Не удалось скачать входной файл: {last_exc}")


def _put_file(path: str, file_path: Path, content_type: str, timeout: float = 300) -> None:
    size = file_path.stat().st_size
    data = file_path.read_bytes()
    resp = _request_retry(
        "PUT",
        _url(path),
        data=data,
        timeout=timeout,
        headers={"X-Worker-Id": WORKER_ID, "Content-Type": content_type,
                 "Content-Length": str(size)},
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code} {path}: {resp.text[:500]}")


def _pip_install(packages: list[str]) -> None:
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input", *packages]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "")[-2500:]
        _log(f"pip install failed:\n{tail}")
        raise RuntimeError(f"pip install failed: {tail[-800:]}")
    tail = (proc.stdout or "").strip().splitlines()
    if tail:
        _log("pip: " + tail[-1][:300])


def _ensure_runtime() -> None:
    """Доустанавливает минимально нужные зависимости на Colab и проверяет ffmpeg."""
    need_install = False
    try:
        import audio_separator  # noqa: F401
        import soundfile  # noqa: F401
        import numpy  # noqa: F401
        import librosa  # noqa: F401
        import onnxruntime  # noqa: F401
        import pydub  # noqa: F401
        from rotary_embedding_torch import RotaryEmbedding  # noqa: F401
    except Exception:
        need_install = True
    beartype_old = False
    try:
        ver = importlib.metadata.version("beartype")
        parts = tuple(int(x) for x in re.findall(r"\d+", ver)[:2])
        if parts < (0, 20):
            beartype_old = True
    except Exception:
        beartype_old = True

    if need_install:
        _log("Устанавливаю audio-separator и минимальные зависимости (один раз на рантайм)…")
        # Ставим audio-separator без тяжёлых/проблемных extras (diffq/onnx2torch/Demucs),
        # которые не нужны для RoFormer/MelBand, а остальные зависимости — по списку.
        _pip_install(["--no-deps", "audio-separator>=0.49.1"])
        _pip_install(
            [
                "audioread>=3.0",
                "beartype>=0.23.1",
                "onnxruntime",
                "librosa",
                "soundfile",
                "pydub",
                "audioop-lts",
                "rotary-embedding-torch>=0.6.1,<0.7.0",
                "ml-collections",
                "pyyaml",
                "tqdm",
                "requests",
                "einops",
                "numpy",
                "scipy",
                "six",
            ]
        )
        _log("Зависимости установлены")
    elif beartype_old:
        _log("Обновляю beartype для MelBand RoFormer…")
        _pip_install(["beartype>=0.23.1"])

    if shutil.which("ffmpeg") is None:
        _log("ffmpeg не найден, устанавливаю…")
        subprocess.run(["apt-get", "-qq", "update"], check=False)
        subprocess.run(["apt-get", "-qq", "install", "-y", "ffmpeg"], check=False)
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg недоступен")

    import torch

    if torch.cuda.is_available():
        _log(f"GPU: {torch.cuda.get_device_name(0)} (torch {torch.__version__})")
    else:
        _log(f"ВНИМАНИЕ: CUDA недоступна, работа на CPU (torch {torch.__version__})")
    MODEL_DIR.mkdir(parents=True, exist_ok=True)


class Heartbeat:
    def __init__(self, info: dict[str, Any]) -> None:
        self.info = info
        self.stop_event = threading.Event()
        self.thread = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.stop_event.wait(10.0):
            try:
                requests.post(
                    _url("/api/worker/heartbeat"),
                    headers=_headers(),
                    json={"worker_id": WORKER_ID, **self.info},
                    timeout=8,
                )
            except Exception:
                pass

    def __enter__(self) -> "Heartbeat":
        self.thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.stop_event.set()
        self.thread.join(timeout=1.0)


# ---------- разрешение имён моделей ----------

def _resolve_model_names(model_names: list[str]) -> list[str]:
    from audio_separator.separator import Separator

    info = Separator(info_only=True, model_file_dir=str(MODEL_DIR), log_level=logging.ERROR)
    raw = info.list_supported_model_files()
    known: dict[str, str] = {}
    for _model_type, models in raw.items():
        if not isinstance(models, dict):
            continue
        for friendly, data in models.items():
            if isinstance(data, dict) and data.get("filename"):
                known[str(data["filename"])] = str(friendly)
    resolved: list[str] = []
    for original in model_names:
        q = STEAM_ALIASES.get(original, original).strip()
        if q in known:
            resolved.append(q)
            continue
        ql = q.lower()
        exact = [fn for fn, name in known.items() if fn.lower() == ql or name.lower() == ql]
        if exact:
            resolved.append(exact[0])
            continue
        sub = [fn for fn, name in known.items() if ql in fn.lower() or ql in name.lower()]
        if len(sub) == 1:
            resolved.append(sub[0])
            continue
        if not sub:
            raise ValueError(f"Модель {original!r} не найдена")
        raise ValueError(f"Модель {original!r} неоднозначна: {', '.join(sub[:5])}")
    return resolved


# ---------- аудио-хелперы ----------

def _ffmpeg(args: list[str], what: str) -> None:
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", *args]
    proc = subprocess.run(cmd, capture_output=True, text=True)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg не смог {what}: {proc.stderr.strip()[:1000]}")


def _normalize_to_wav(src: Path, dest: Path) -> Path:
    _ffmpeg(
        ["-i", str(src), "-ar", "44100", "-ac", "2", "-c:a", "pcm_f32le", str(dest)],
        f"нормализовать {src.name}",
    )
    return dest


def _download_youtube(url: str, dest_dir: Path) -> tuple[Path, str]:
    try:
        import yt_dlp
    except ImportError:
        subprocess.check_call([sys.executable, "-m", "pip", "install", "-q", "yt-dlp"])
        import yt_dlp

    opts_probe = {"quiet": True, "no_warnings": True, "noplaylist": True}
    with yt_dlp.YoutubeDL(opts_probe) as ydl:
        info = ydl.extract_info(url, download=False)
    title = str(info.get("title") or "track")
    safe = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", title).strip(" .")[:100] or "track"
    raw = dest_dir / f"{safe}.%(ext)s"
    opts = {
        "format": "bestaudio/best",
        "outtmpl": str(raw),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "retries": 10,
        "socket_timeout": 30,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "wav", "preferredquality": "0"}],
    }
    with yt_dlp.YoutubeDL(opts) as ydl:
        ydl.download([url])
    wavs = sorted(dest_dir.glob(f"{safe}.wav")) or sorted(dest_dir.glob("*.wav"))
    if not wavs:
        raise RuntimeError("yt-dlp не создал wav")
    wav_path = _normalize_to_wav(wavs[0], dest_dir / f"{safe}.norm.wav")
    return wav_path, safe


def _read_stereo(path: Path):
    import numpy as np
    import soundfile as sf

    data, sr = sf.read(str(path), dtype="float32", always_2d=True)
    if data.shape[1] == 1:
        data = np.repeat(data, 2, axis=1)
    elif data.shape[1] > 2:
        data = data[:, :2]
    return data.astype(np.float32, copy=False), int(sr)


def _write_flac(path: Path, data, sr: int) -> None:
    import soundfile as sf

    sf.write(str(path), data, sr, format="FLAC", subtype="PCM_24")


def _stem_label(path: Path) -> str:
    m = _STEM_RE.search(path.name)
    return m.group(1).strip().lower() if m else ""


def _find_stems(outputs: list[Path], mix_wav: Path, work_dir: Path) -> tuple[Path, Path]:
    import numpy as np
    import soundfile as sf

    vocal_paths: list[Path] = []
    non_vocal_paths: list[Path] = []
    for path in outputs:
        label = _stem_label(path)
        if "vocal" in label:
            vocal_paths.append(path)
        else:
            non_vocal_paths.append(path)
    if not vocal_paths:
        raise RuntimeError("Не найден вокальный стем: " + ", ".join(p.name for p in outputs))
    if len(vocal_paths) == 1:
        vocals_path = vocal_paths[0]
    else:
        data_list = []
        sr = None
        for p in vocal_paths:
            d, s = _read_stereo(p)
            sr = s
            data_list.append(d)
        n = min(d.shape[0] for d in data_list)
        total = sum(d[:n] for d in data_list)
        vocals_path = work_dir / "vocals_sum.wav"
        sf.write(str(vocals_path), total.astype(np.float32), sr, subtype="FLOAT")

    if len(non_vocal_paths) == 1:
        instrumental_path = non_vocal_paths[0]
    elif len(non_vocal_paths) > 1:
        data_list = []
        sr = None
        for p in non_vocal_paths:
            d, s = _read_stereo(p)
            sr = s
            data_list.append(d)
        n = min(d.shape[0] for d in data_list)
        total = sum(d[:n] for d in data_list)
        instrumental_path = work_dir / "instrumental_sum.wav"
        sf.write(str(instrumental_path), total.astype(np.float32), sr, subtype="FLOAT")
    else:
        # только вокал: минус = исходный микс - вокал
        mix, sr = _read_stereo(mix_wav)
        vocals, _ = _read_stereo(vocals_path)
        n = min(mix.shape[0], vocals.shape[0])
        instrumental_path = work_dir / "instrumental_sub.wav"
        sf.write(str(instrumental_path), (mix[:n] - vocals[:n]).astype(np.float32), sr, subtype="FLOAT")
    return vocals_path, instrumental_path


def _encode_mp3(src: Path, out_path: Path, bitrate: str, gain_db: float, limiter: bool) -> None:
    args = ["-i", str(src)]
    filters = []
    if gain_db:
        filters.append(f"volume={gain_db}dB")
    if limiter:
        filters.append("alimiter=limit=0.98:level=disabled")
    if filters:
        args += ["-af", ",".join(filters)]
    args += ["-codec:a", "libmp3lame", "-b:a", bitrate, str(out_path)]
    _ffmpeg(args, "закодировать в mp3")


def _prepare_outputs(
    vocals_wav: Path,
    instrumental_wav: Path,
    job_dir: Path,
    *,
    bleed: float,
    gain_db: float,
    bitrate: str,
) -> tuple[Path, Path, Path, Path]:
    """Возвращает пути (minus_mp3, vocals_mp3, vocals_flac, instrumental_flac)."""
    import numpy as np

    vocals, sr_v = _read_stereo(vocals_wav)
    instrumental, sr_i = _read_stereo(instrumental_wav)
    if sr_v != sr_i:
        raise RuntimeError("Разная частота дискретизации у стемов")
    n = min(vocals.shape[0], instrumental.shape[0])
    vocals = vocals[:n]
    instrumental = instrumental[:n]
    # сохраняем стемы во FLAC, чтобы бот мог потом пересобирать микс кнопками
    stem_vocals = job_dir / "vocals.flac"
    stem_inst = job_dir / "instrumental.flac"
    _write_flac(stem_vocals, vocals, sr_v)
    _write_flac(stem_inst, instrumental, sr_i)

    minus_mp3 = job_dir / "minus.mp3"
    if bleed > 0:
        mixed = instrumental + vocals * (float(bleed) / 100.0)
        mixed_wav = job_dir / "mixed.wav"
        import soundfile as sf

        sf.write(str(mixed_wav), mixed.astype(np.float32), sr_i, subtype="FLOAT")
        _encode_mp3(mixed_wav, minus_mp3, bitrate, gain_db, limiter=(bleed > 0 or gain_db > 0))
    else:
        _encode_mp3(instrumental_wav, minus_mp3, bitrate, gain_db, limiter=(gain_db > 0))

    # Отдельный MP3 вокала для быстрого прослушивания/скачивания на сайте.
    # FLAC-стемы остаются для бота и lossless-скачивания.
    vocals_mp3 = job_dir / "vocals.mp3"
    _encode_mp3(stem_vocals, vocals_mp3, "192k", 0.0, limiter=False)
    return minus_mp3, vocals_mp3, stem_vocals, stem_inst


def _process_job(job: dict[str, Any], info: dict[str, Any]) -> None:
    job_id = str(job["id"])
    settings = job.get("settings") or {}
    title = str(job.get("title") or "track")
    _log(f"Взял задачу {job_id}: {title} ({job.get('source_type')})")
    _post_json(
        f"/api/worker/job/{job_id}/progress",
        {"worker_id": WORKER_ID, "stage": "preparing", "message": "Готовлю входное аудио", "percent": 5},
    )
    base = Path("/content") if Path("/content").is_dir() and os.access("/content", os.W_OK) else None
    job_dir = Path(tempfile.mkdtemp(prefix=f"vr_{job_id}_", dir=str(base) if base else None))
    try:
        if job.get("source_type") == "url":
            _post_json(
                f"/api/worker/job/{job_id}/progress",
                {"worker_id": WORKER_ID, "stage": "downloading", "message": "Скачиваю аудио из YouTube", "percent": 10},
            )
            wav_path, yt_title = _download_youtube(str(job.get("source_url")), job_dir)
            if yt_title:
                title = yt_title
        else:
            input_name = job.get("input_filename") or "input.wav"
            suffix = Path(input_name).suffix or ".wav"
            input_path = job_dir / f"input{suffix}"
            _download_input(job_id, input_path)
            wav_path = _normalize_to_wav(input_path, job_dir / "input.norm.wav")
            try:
                input_path.unlink(missing_ok=True)
            except Exception:
                pass

        _post_json(
            f"/api/worker/job/{job_id}/progress",
            {"worker_id": WORKER_ID, "stage": "separating",
             "message": "Разделяю вокал на GPU (первый запуск может скачивать модель)", "percent": 20},
        )

        from audio_separator.separator import Separator

        with Heartbeat(info):
            stems_dir = job_dir / "stems"
            stems_dir.mkdir(parents=True, exist_ok=True)
            models = list(settings.get("model") or [])
            ensemble_preset = settings.get("ensemble_preset")
            separator_kwargs: dict[str, Any] = dict(
                log_level=logging.WARNING,
                model_file_dir=str(MODEL_DIR),
                output_dir=str(stems_dir),
                output_format="WAV",
                normalization_threshold=float(settings.get("normalization", 1.0)),
                amplification_threshold=float(settings.get("amplification", 0.0)),
                invert_using_spec=bool(settings.get("invert_spect", False)),
                sample_rate=44100,
                use_soundfile=True,
                use_autocast=settings.get("precision") == "autocast",
                use_native_fp16=settings.get("precision") == "fp16",
                use_torch_compile=bool(settings.get("torch_compile", False)),
                chunk_duration=settings.get("chunk_duration"),
                mdxc_params={
                    "segment_size": settings.get("segment_size") or 256,
                    "override_model_segment_size": settings.get("segment_size") is not None,
                    "batch_size": settings.get("batch_size"),
                    "overlap": settings.get("overlap"),
                    "pitch_shift": int(settings.get("pitch_shift") or 0),
                },
            )
            if ensemble_preset:
                separator_kwargs["ensemble_preset"] = ensemble_preset
            elif settings.get("ensemble_algorithm"):
                separator_kwargs["ensemble_algorithm"] = settings.get("ensemble_algorithm")
            sep = Separator(**separator_kwargs)
            if ensemble_preset:
                sep.load_model()
                model_summary = f"ансамбль {ensemble_preset}"
            else:
                resolved = _resolve_model_names(models)
                if not resolved:
                    raise RuntimeError("Не выбрана модель")
                sep.load_model(model_filename=resolved if len(resolved) > 1 else resolved[0])
                model_summary = ", ".join(resolved) if len(resolved) > 1 else resolved[0]

            raw_outputs = sep.separate(str(wav_path))
            outputs: list[Path] = []
            for raw in raw_outputs or []:
                p = Path(raw)
                if not p.is_absolute():
                    cand = stems_dir / p
                    if cand.exists():
                        p = cand
                if not p.exists():
                    cand = stems_dir / p.name
                    if cand.exists():
                        p = cand
                if p.exists():
                    outputs.append(p)
            if not outputs:
                outputs = sorted(stems_dir.glob("*.wav"))
            if not outputs:
                raise RuntimeError("audio-separator не создал стемы")
            vocals_wav, instrumental_wav = _find_stems(outputs, wav_path, job_dir)

        _post_json(
            f"/api/worker/job/{job_id}/progress",
            {"worker_id": WORKER_ID, "stage": "rendering", "message": "Собираю MP3 и загружаю результат", "percent": 85},
        )
        minus_mp3, vocals_mp3, stem_vocals, stem_inst = _prepare_outputs(
            vocals_wav,
            instrumental_wav,
            job_dir,
            bleed=float(settings.get("vocal_bleed") or 0),
            gain_db=float(settings.get("gain_db") or 0),
            bitrate=str(settings.get("bitrate") or "320k"),
        )

        _put_file(f"/api/worker/job/{job_id}/result/minus", minus_mp3, "audio/mpeg")
        _put_file(f"/api/worker/job/{job_id}/result/vocals_mp3", vocals_mp3, "audio/mpeg")
        _put_file(f"/api/worker/job/{job_id}/result/vocals", stem_vocals, "audio/flac")
        _put_file(f"/api/worker/job/{job_id}/result/instrumental", stem_inst, "audio/flac")
        _post_json(
            f"/api/worker/job/{job_id}/complete",
            {
                "worker_id": WORKER_ID,
                "title": title,
                "model_summary": model_summary,
                "meta": {
                    "profile": settings.get("profile"),
                    "model": settings.get("model"),
                    "ensemble_preset": settings.get("ensemble_preset"),
                    "vocal_bleed": settings.get("vocal_bleed"),
                    "gain_db": settings.get("gain_db"),
                    "bitrate": settings.get("bitrate"),
                },
            },
        )
        _log(f"Задача {job_id} выполнена")
    except Exception as exc:  # noqa: BLE001
        _log(f"Ошибка задачи {job_id}: {exc}\n{traceback.format_exc()}")
        clean_err = re.sub(r"<[^>]+>", " ", str(exc))
        clean_err = " ".join(clean_err.split())[:1200]
        try:
            _post_json(
                f"/api/worker/job/{job_id}/fail",
                {"worker_id": WORKER_ID, "error": f"{type(exc).__name__}: {clean_err}"},
                timeout=30,
            )
        except Exception:
            pass
    finally:
        shutil.rmtree(job_dir, ignore_errors=True)


def main() -> None:
    if not SERVER_URL or not WORKER_TOKEN:
        raise SystemExit("Нужны VR_SERVER_URL и VR_WORKER_TOKEN")
    _log(f"Старт воркера. Сервер: {SERVER_URL}")
    _ensure_runtime()
    import torch

    gpu_name = torch.cuda.get_device_name(0) if torch.cuda.is_available() else "CPU"
    device = "cuda" if torch.cuda.is_available() else "cpu"
    info = {
        "gpu_name": gpu_name,
        "device": device,
        "torch": torch.__version__,
        "pid": os.getpid(),
    }
    # регистрация с повторами (сервер может быть ещё недоступен при старте рантайма)
    reg_deadline = time.time() + 300
    idle_timeout = float(IDLE_TIMEOUT_OVERRIDE or 90)
    while True:
        try:
            resp = requests.post(
                _url("/api/worker/register"),
                headers=_headers(),
                json={"worker_id": WORKER_ID, **info},
                timeout=15,
            )
            if resp.status_code == 200:
                data = resp.json()
                idle_timeout = float(IDLE_TIMEOUT_OVERRIDE or data.get("idle_timeout_seconds") or 90)
                _log(f"Зарегистрирован: {worker_id_gpu(info)}; idle timeout {idle_timeout:.0f}s")
                break
            _log(f"Регистрация: HTTP {resp.status_code}: {resp.text[:200]}")
        except Exception as exc:  # noqa: BLE001
            _log(f"Сервер недоступен ({exc}), повторяю…")
        if time.time() > reg_deadline:
            raise SystemExit("Не удалось зарегистрироваться на сервере очереди")
        time.sleep(3.0)

    # основной цикл long-poll
    idle_since: float | None = None
    consecutive_errors = 0
    while True:
        try:
            resp = requests.get(
                _url("/api/worker/next"),
                headers=_headers(),
                params={"worker_id": WORKER_ID, "timeout": 20},
                timeout=(10, 35),
            )
            consecutive_errors = 0
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            job = (resp.json() or {}).get("job")
        except Exception as exc:  # noqa: BLE001
            consecutive_errors += 1
            _log(f"Ошибка опроса очереди: {exc}")
            time.sleep(min(10.0, 1.5 * consecutive_errors))
            continue

        if job is None:
            now = time.time()
            if idle_since is None:
                idle_since = now
                _log("Очередь пуста, запускаю таймер простоя…")
            if now - idle_since >= idle_timeout:
                _log(f"Простой {idle_timeout:.0f}s — выхожу")
                break
            continue

        idle_since = None
        _process_job(job, info)

    try:
        requests.post(
            _url("/api/worker/disconnect"),
            headers=_headers(),
            json={"worker_id": WORKER_ID, "reason": "idle_timeout"},
            timeout=10,
        )
    except Exception:
        pass
    _log("Воркер остановлен (IDLE_STOP)")


def worker_id_gpu(info: dict[str, Any]) -> str:
    return f"{WORKER_ID} / {info.get('gpu_name')}"


if __name__ == "__main__":
    main()
