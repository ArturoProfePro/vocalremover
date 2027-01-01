#!/usr/bin/env python3
"""MVSEP-воркер: забирает задачи из очереди vocalremover и обрабатывает их через MVSEP API.

Заменяет Colab-воркер: не требует GPU, Playwright и Google-аккаунта. На VPS
достаточно Python с requests/yt-dlp и ffmpeg. Токен MVSEP читается из
VR_MVSEP_TOKEN или файла /data/mvsep_token.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
from pathlib import Path
from typing import Any

import requests

log = logging.getLogger("vocalremover.mvsep_worker")

# Профили -> параметры MVSEP API. Бесплатный аккаунт (50 разделений/день)
# поддерживает FLAC 16-bit и эти модели.
PROFILE_MODELS: dict[str, dict[str, str]] = {
    "fast": {
        "sep_type": "40",
        "add_opt1": "81",
        "add_opt2": "2",
        "label": "BS Roformer 2025.07 (by MVSep Team)",
    },
    "balanced": {
        "sep_type": "40",
        "add_opt1": "171",
        "add_opt2": "2",
        "label": "BS Roformer 124 bands (by MVSep Team)",
    },
    "quality": {
        "sep_type": "40",
        "add_opt1": "171",
        "add_opt2": "2",
        "label": "BS Roformer 124 bands (by MVSep Team)",
    },
}

OUTPUT_FORMAT_FLAC = "2"  # FLAC 16-bit (доступен зарегистрированным бесплатно)


class WorkerConfig:
    def __init__(self, args: argparse.Namespace) -> None:
        self.server_url = str(args.server_url).rstrip("/")
        self.worker_token = str(args.worker_token)
        self.worker_id = str(args.worker_id)
        self.mvsep_api_url = str(args.mvsep_api_url).rstrip("/")
        self.data_dir = Path(args.data_dir)
        self.timeout_seconds = float(args.timeout)
        token = str(args.mvsep_token or "").strip()
        if not token:
            token_file = self.data_dir / "mvsep_token"
            if token_file.is_file():
                try:
                    token = token_file.read_text(encoding="utf-8").strip()
                except Exception:
                    token = ""
        self.mvsep_token = token


# ---------- очередь vocalremover ----------

def _queue_headers(cfg: WorkerConfig) -> dict[str, str]:
    return {"X-Worker-Token": cfg.worker_token}


def _queue_json(
    cfg: WorkerConfig,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = 30.0,
) -> dict[str, Any]:
    url = f"{cfg.server_url}{path}"
    last_exc: Exception | None = None
    for attempt in range(5):
        try:
            resp = requests.request(
                method,
                url,
                headers=_queue_headers(cfg),
                json=payload,
                timeout=timeout,
            )
            if resp.status_code >= 500 or resp.status_code == 429:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:500]}")
            try:
                return resp.json() if resp.content else {}
            except Exception:
                return {}
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            wait = min(15.0, 2.0 * (attempt + 1))
            log.warning("Очередь %s %s недоступна (%s); повтор через %.0fс", method, path, exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"Не удалось выполнить {method} {path}: {last_exc}")


def _progress(cfg: WorkerConfig, job_id: str, stage: str, message: str, percent: float) -> None:
    try:
        _queue_json(
            cfg,
            "POST",
            f"/api/worker/job/{job_id}/progress",
            {
                "worker_id": cfg.worker_id,
                "stage": stage,
                "message": message[:500],
                "percent": max(1.0, min(99.0, float(percent))),
            },
            timeout=15,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Не удалось отправить прогресс %s: %s", job_id, exc)


def _download_queue_input(cfg: WorkerConfig, job_id: str, filename: str, dest: Path) -> None:
    url = (
        f"{cfg.server_url}/api/worker/job/{job_id}/input"
        f"?worker_id={requests.utils.quote(cfg.worker_id, safe='')}"
    )
    last_exc: Exception | None = None
    for attempt in range(6):
        try:
            with requests.get(
                url,
                headers=_queue_headers(cfg),
                stream=True,
                timeout=(15, 300),
            ) as resp:
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
                tmp = dest.with_suffix(dest.suffix + ".part")
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_content(1024 * 512):
                        if chunk:
                            fh.write(chunk)
                if tmp.stat().st_size <= 0:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError("пустой входной файл")
                tmp.replace(dest)
                return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            wait = min(12.0, 2.0 * (attempt + 1))
            log.warning("Не удалось скачать вход (%s); повтор через %.0fс", exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"Не удалось скачать входной файл: {last_exc}")


def _put_result(cfg: WorkerConfig, job_id: str, kind: str, path: Path, content_type: str) -> None:
    data = path.read_bytes()
    url = f"{cfg.server_url}/api/worker/job/{job_id}/result/{kind}"
    last_exc: Exception | None = None
    for attempt in range(6):
        try:
            resp = requests.put(
                url,
                data=data,
                headers={
                    **_queue_headers(cfg),
                    "X-Worker-Id": cfg.worker_id,
                    "Content-Type": content_type,
                    "Content-Length": str(len(data)),
                },
                timeout=(15, 600),
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:400]}")
            return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            wait = min(15.0, 2.0 * (attempt + 1))
            log.warning("Не удалось выгрузить %s (%s); повтор через %.0fс", kind, exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"Не удалось выгрузить результат {kind}: {last_exc}")


# ---------- ffmpeg / YouTube ----------

def _run_ffmpeg(args: list[str], what: str) -> None:
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-loglevel", "error", *args],
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip()[-1800:]
        raise RuntimeError(f"ffmpeg не смог {what}:\n{tail}")


def _convert_to_flac(src: Path, dest: Path) -> None:
    _run_ffmpeg(
        [
            "-y",
            "-i",
            str(src),
            "-vn",
            "-ar",
            "44100",
            "-ac",
            "2",
            "-c:a",
            "flac",
            "-sample_fmt",
            "s16",
            str(dest),
        ],
        "конвертировать вход в FLAC",
    )


def _download_youtube(url: str, dest_dir: Path) -> tuple[Path, str]:
    try:
        import yt_dlp
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"yt-dlp не установлен: {exc}") from exc

    base_opts: dict[str, Any] = {
        "format": "bestaudio/best",
        "outtmpl": str(dest_dir / "yt_source.%(ext)s"),
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "retries": 5,
        "fragment_retries": 5,
        "socket_timeout": 30,
        "restrictfilenames": True,
    }
    variants: list[dict[str, Any]] = [
        {},
        {"extractor_args": {"youtube": {"player_client": ["android", "web_safari", "ios", "tv"]}}},
    ]
    last_exc: Exception | None = None
    for idx, extra in enumerate(variants):
        for old in dest_dir.glob("yt_source.*"):
            try:
                old.unlink()
            except Exception:
                pass
        opts = {**base_opts, **extra}
        try:
            with yt_dlp.YoutubeDL(opts) as ydl:
                info = ydl.extract_info(url, download=True)
                title = str((info or {}).get("title") or "").strip()
                path = Path(ydl.prepare_filename(info or {}))
                if not path.exists():
                    candidates = [
                        p
                        for p in dest_dir.glob("yt_source.*")
                        if p.suffix not in {".part", ".ytdl"}
                    ]
                    if candidates:
                        path = candidates[0]
                if not path.exists() or path.stat().st_size <= 0:
                    raise RuntimeError("yt-dlp не создал аудиофайл")
                return path, title
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            log.warning("yt-dlp вариант %d не сработал: %s", idx + 1, exc)
            if idx + 1 < len(variants):
                time.sleep(2)
    raise RuntimeError(f"yt-dlp: {str(last_exc)[:1200]}")


def _encode_minus(
    inst_path: Path,
    vocals_path: Path,
    out_path: Path,
    *,
    bleed: float,
    gain_db: float,
    bitrate: str,
) -> None:
    if bleed > 0:
        ratio = max(0.0, float(bleed)) / 100.0
        filters = (
            f"[0:a]volume=1.0[inst];"
            f"[1:a]volume={ratio:.6f}[voc];"
            f"[inst][voc]amix=inputs=2:normalize=0[mix];"
            f"[mix]volume={float(gain_db):g}dB,alimiter=limit=0.98:level=disabled[out]"
        )
        _run_ffmpeg(
            [
                "-y",
                "-i",
                str(inst_path),
                "-i",
                str(vocals_path),
                "-filter_complex",
                filters,
                "-map",
                "[out]",
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                bitrate,
                str(out_path),
            ],
            "собрать минус с остатком вокала",
        )
        return
    args = ["-y", "-i", str(inst_path)]
    filters: list[str] = []
    if gain_db:
        filters.append(f"volume={float(gain_db):g}dB")
    if gain_db > 0:
        filters.append("alimiter=limit=0.98:level=disabled")
    if filters:
        args += ["-af", ",".join(filters)]
    args += ["-vn", "-c:a", "libmp3lame", "-b:a", bitrate, str(out_path)]
    _run_ffmpeg(args, "закодировать минус в MP3")


# ---------- MVSEP API ----------

def _mvsep_create(cfg: WorkerConfig, flac_path: Path, profile: str) -> tuple[str, dict[str, str]]:
    model = PROFILE_MODELS.get(profile) or PROFILE_MODELS["balanced"]
    url = f"{cfg.mvsep_api_url}/separation/create"
    with flac_path.open("rb") as fh:
        files = {"audiofile": ("input.flac", fh, "audio/flac")}
        data = {
            "api_token": cfg.mvsep_token,
            "sep_type": model["sep_type"],
            "add_opt1": model["add_opt1"],
            "add_opt2": model["add_opt2"],
            "output_format": OUTPUT_FORMAT_FLAC,
            "is_demo": "0",
        }
        try:
            resp = requests.post(url, data=data, files=files, timeout=(30, 300))
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"MVSEP недоступен: {exc}") from exc
    try:
        payload = resp.json()
    except Exception:
        payload = {}
    if resp.status_code >= 400 or not payload.get("success"):
        msg = (
            payload.get("message")
            or " / ".join(payload.get("errors") or [])
            or payload.get("data", {}).get("message")
            or resp.text[:500]
        )
        raise RuntimeError(f"MVSEP отказал в создании задачи: {msg}")
    result = payload.get("data") or {}
    job_hash = str(result.get("hash") or "")
    if not job_hash:
        raise RuntimeError("MVSEP не вернул hash задачи")
    return job_hash, model


def _mvsep_delete(cfg: WorkerConfig, job_hash: str) -> None:
    if not job_hash:
        return
    try:
        requests.post(
            f"{cfg.mvsep_api_url}/separation/delete",
            data={"api_token": cfg.mvsep_token, "hash": job_hash},
            timeout=20,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Не удалось удалить задачу MVSEP %s: %s", job_hash, exc)


def _mvsep_wait(
    cfg: WorkerConfig,
    job_hash: str,
    queue_job_id: str,
    deadline: float,
) -> dict[str, Any]:
    poll_errors = 0
    last_msg = ""
    while time.time() < deadline:
        try:
            resp = requests.get(
                f"{cfg.mvsep_api_url}/separation/get",
                params={"hash": job_hash},
                timeout=30,
            )
            payload = resp.json()
            poll_errors = 0
        except Exception as exc:  # noqa: BLE001
            poll_errors += 1
            log.warning("Не удалось опросить MVSEP (%s)", exc)
            if poll_errors >= 15:
                raise RuntimeError(f"MVSEP перестал отвечать: {exc}") from exc
            time.sleep(3)
            continue
        if not payload.get("success"):
            msg = str(payload.get("message") or payload.get("data") or payload)[:500]
            raise RuntimeError(f"MVSEP не нашёл задачу: {msg}")
        status = str(payload.get("status") or "")
        data = payload.get("data") or {}
        if status == "done":
            return data
        if status == "failed":
            msg = str(data.get("message") or "неизвестная ошибка")[:1200]
            raise RuntimeError(f"MVSEP не смог разделить трек: {msg}")
        if status == "waiting":
            qc = data.get("queue_count")
            order = data.get("current_order")
            if order and qc:
                msg = f"MVSEP: в очереди (позиция {order}, всего {qc})"
            elif qc:
                msg = f"MVSEP: в очереди, задач впереди: {qc}"
            else:
                msg = "MVSEP: задача в очереди"
            _progress(cfg, queue_job_id, "queue", msg, 25)
        elif status == "distributing":
            done_chunks = data.get("finished_chunks") or 0
            all_chunks = data.get("all_chunks") or 0
            msg = f"MVSEP: распределение по GPU ({done_chunks}/{all_chunks})"
            _progress(cfg, queue_job_id, "processing", msg, 45)
        elif status == "merging":
            _progress(cfg, queue_job_id, "processing", "MVSEP: склейка результата", 65)
        else:
            _progress(cfg, queue_job_id, "processing", "MVSEP: разделяю вокал на GPU", 45)
        if status != last_msg:
            log.info("MVSEP job %s status=%s", job_hash, status)
            last_msg = status
        time.sleep(3)
    raise RuntimeError("MVSEP не уложился в отведённое время")


def _pick_stems(files: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    def kind(f: dict[str, Any]) -> str:
        return str(f.get("type") or "").strip().lower()

    def name(f: dict[str, Any]) -> str:
        return str(f.get("download") or f.get("url") or "").lower()

    usable = [f for f in files if f.get("url")]
    # отбрасываем дополнительные fullness-стемы, если вдруг пришли
    standard = [f for f in usable if "fullness" not in kind(f) and "fullness" not in name(f)]
    pool = standard or usable
    vocal_candidates = [f for f in pool if "vocal" in kind(f) or "vocal" in name(f)]
    inst_candidates = [
        f
        for f in pool
        if f not in vocal_candidates
        and (
            any(w in kind(f) for w in ("inst", "other", "music", "accompan"))
            or any(w in name(f) for w in ("instrum", "inst", "other", "music"))
        )
    ]
    if not vocal_candidates and pool:
        vocal_candidates = [pool[0]]
    if not inst_candidates and len(pool) >= 2:
        inst_candidates = [f for f in pool if f is not vocal_candidates[0]]
    if not vocal_candidates or not inst_candidates:
        raise RuntimeError(
            "MVSEP вернул неожиданный набор стемов: "
            + ", ".join(f"{f.get('type')}:{f.get('download')}" for f in files)[:800]
        )

    def best(cands: list[dict[str, Any]]) -> dict[str, Any]:
        # предпочитаем точные названия без лишних уточнений
        return min(cands, key=lambda f: (len(kind(f)), name(f)))

    return best(vocal_candidates), best(inst_candidates)


def _download_file(url: str, dest: Path, content_type: str = "application/octet-stream") -> None:
    last_exc: Exception | None = None
    for attempt in range(6):
        try:
            with requests.get(url, stream=True, timeout=(15, 300)) as resp:
                if resp.status_code >= 400:
                    raise RuntimeError(f"HTTP {resp.status_code}")
                tmp = dest.with_suffix(dest.suffix + ".part")
                with tmp.open("wb") as fh:
                    for chunk in resp.iter_content(1024 * 512):
                        if chunk:
                            fh.write(chunk)
                if tmp.stat().st_size <= 0:
                    tmp.unlink(missing_ok=True)
                    raise RuntimeError("пустой файл")
                tmp.replace(dest)
                return
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            wait = min(12.0, 2.0 * (attempt + 1))
            log.warning("Не удалось скачать %s (%s); повтор через %.0fс", url[:80], exc, wait)
            time.sleep(wait)
    raise RuntimeError(f"Не удалось скачать стем с MVSEP: {last_exc}")


# ---------- обработка задачи ----------

def _clean_error(exc: Exception) -> str:
    text = re.sub(r"<[^>]+>", " ", str(exc))
    text = re.sub(r"\s+", " ", text).strip()
    return f"{type(exc).__name__}: {text[:1200]}"


def _process_job(cfg: WorkerConfig, job: dict[str, Any]) -> None:
    job_id = str(job["id"])
    settings = dict(job.get("settings") or {})
    title = str(job.get("title") or "track")
    profile = str(settings.get("profile") or "balanced")
    log.info("Взял задачу %s: %s (%s, профиль %s)", job_id, title, job.get("source_type"), profile)
    job_dir = Path(tempfile.mkdtemp(prefix=f"vr_mvsep_{job_id}_", dir="/tmp"))
    mvsep_hash = ""
    try:
        _progress(cfg, job_id, "preparing", "Готовлю входное аудио", 5)
        source_type = str(job.get("source_type") or "file")
        if source_type == "url":
            _progress(cfg, job_id, "downloading", "Скачиваю аудио из YouTube", 10)
            downloaded, yt_title = _download_youtube(str(job.get("source_url") or ""), job_dir)
            if yt_title:
                title = yt_title
        else:
            input_name = str(job.get("input_filename") or "input.wav")
            suffix = Path(input_name).suffix or ".wav"
            downloaded = job_dir / f"input{suffix}"
            _download_queue_input(cfg, job_id, input_name, downloaded)

        _progress(cfg, job_id, "preparing", "Готовлю FLAC для MVSEP", 15)
        upload_flac = job_dir / "source.flac"
        _convert_to_flac(downloaded, upload_flac)
        try:
            downloaded.unlink(missing_ok=True)
        except Exception:
            pass
        size_mb = upload_flac.stat().st_size / (1024 * 1024)
        if size_mb > 99.0:
            raise RuntimeError(
                f"FLAC для MVSEP получился {size_mb:.1f} МБ (лимит бесплатного тарифа 100 МБ). "
                "Сократите трек или оформите кредиты/премиум MVSEP."
            )

        _progress(cfg, job_id, "uploading", "Отправляю аудио в MVSEP", 20)
        mvsep_hash, model = _mvsep_create(cfg, upload_flac, profile)
        log.info("MVSEP job %s создан: hash=%s", job_id, mvsep_hash)

        deadline = time.time() + cfg.timeout_seconds
        result = _mvsep_wait(cfg, mvsep_hash, job_id, deadline)
        files = result.get("files") or []
        vocals_file, inst_file = _pick_stems(files)

        _progress(cfg, job_id, "fetching", "Скачиваю стемы из MVSEP", 72)
        stem_vocals = job_dir / "vocals.flac"
        stem_inst = job_dir / "instrumental.flac"
        _download_file(str(vocals_file["url"]), stem_vocals)
        _download_file(str(inst_file["url"]), stem_inst)

        _progress(cfg, job_id, "rendering", "Собираю MP3 и FLAC", 85)
        minus_mp3 = job_dir / "minus.mp3"
        vocals_mp3 = job_dir / "vocals.mp3"
        bitrate = str(settings.get("bitrate") or "320k")
        if not re.fullmatch(r"\d{2,3}k", bitrate):
            bitrate = "320k"
        _encode_minus(
            stem_inst,
            stem_vocals,
            minus_mp3,
            bleed=float(settings.get("vocal_bleed") or 0),
            gain_db=float(settings.get("gain_db") or 0),
            bitrate=bitrate,
        )
        _run_ffmpeg(
            [
                "-y",
                "-i",
                str(stem_vocals),
                "-vn",
                "-c:a",
                "libmp3lame",
                "-b:a",
                "192k",
                str(vocals_mp3),
            ],
            "закодировать вокал в MP3",
        )

        _progress(cfg, job_id, "rendering", "Загружаю результат на сервер", 92)
        _put_result(cfg, job_id, "minus", minus_mp3, "audio/mpeg")
        _put_result(cfg, job_id, "vocals_mp3", vocals_mp3, "audio/mpeg")
        _put_result(cfg, job_id, "vocals", stem_vocals, "audio/flac")
        _put_result(cfg, job_id, "instrumental", stem_inst, "audio/flac")

        model_summary = f"MVSEP · {model['label']}"
        _queue_json(
            cfg,
            "POST",
            f"/api/worker/job/{job_id}/complete",
            {
                "worker_id": cfg.worker_id,
                "title": title,
                "model_summary": model_summary,
                "meta": {
                    "profile": settings.get("profile"),
                    "model": model_summary,
                    "vocal_bleed": settings.get("vocal_bleed"),
                    "gain_db": settings.get("gain_db"),
                    "bitrate": settings.get("bitrate"),
                    "mvsep_algorithm": result.get("algorithm"),
                    "mvsep_output_format": result.get("output_format"),
                },
            },
        )
        log.info("Задача %s выполнена (MVSEP: %s)", job_id, result.get("algorithm"))
    except Exception as exc:  # noqa: BLE001
        log.error("Ошибка задачи %s: %s\n%s", job_id, exc, traceback.format_exc())
        clean = re.sub(r"<[^>]+>", " ", str(exc))
        clean = " ".join(clean.split())[:1200]
        try:
            _queue_json(
                cfg,
                "POST",
                f"/api/worker/job/{job_id}/fail",
                {"worker_id": cfg.worker_id, "error": f"{type(exc).__name__}: {clean}"},
                timeout=30,
            )
        except Exception:
            log.exception("Не удалось сообщить о провале задачи")
    finally:
        if mvsep_hash:
            _mvsep_delete(cfg, mvsep_hash)
        shutil.rmtree(job_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="MVSEP-воркер для очереди vocalremover")
    parser.add_argument("--server-url", default=os.environ.get("VR_SERVER_URL", "http://127.0.0.1:8791"))
    parser.add_argument("--worker-token", default=os.environ.get("VR_WORKER_TOKEN", ""))
    parser.add_argument("--worker-id", default=os.environ.get("VR_WORKER_ID", "mvsep_worker"))
    parser.add_argument("--mvsep-token", default=os.environ.get("VR_MVSEP_TOKEN", ""))
    parser.add_argument("--mvsep-api-url", default=os.environ.get("VR_MVSEP_API_URL", "https://mvsep.com/api"))
    parser.add_argument("--data-dir", default=os.environ.get("VR_DATA_DIR", "/data"))
    parser.add_argument("--timeout", type=float, default=float(os.environ.get("VR_MVSEP_TIMEOUT", "1500")))
    parser.add_argument("--log-level", default=os.environ.get("VR_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not args.worker_token:
        raise SystemExit("Нужен VR_WORKER_TOKEN")
    cfg = WorkerConfig(args)
    if not cfg.mvsep_token:
        raise SystemExit("Нужен VR_MVSEP_TOKEN или файл /data/mvsep_token")
    if not shutil.which("ffmpeg"):
        raise SystemExit("Нужен ffmpeg в PATH")

    info = {
        "gpu_name": "MVSEP Cloud",
        "device": "mvsep",
        "torch": "",
        "pid": os.getpid(),
    }
    log.info("Старт MVSEP-воркера %s. Очередь: %s, MVSEP: %s", cfg.worker_id, cfg.server_url, cfg.mvsep_api_url)
    # регистрация с бесконечными повторами, пока очередь не поднимется
    while True:
        try:
            resp = requests.post(
                f"{cfg.server_url}/api/worker/register",
                headers=_queue_headers(cfg),
                json={"worker_id": cfg.worker_id, **info},
                timeout=15,
            )
            if resp.status_code == 200:
                break
            log.warning("Регистрация в очереди: HTTP %s: %s", resp.status_code, resp.text[:200])
        except Exception as exc:  # noqa: BLE001
            log.warning("Очередь недоступна при регистрации: %s", exc)
        time.sleep(3)

    log.info("MVSEP-воркер зарегистрирован в очереди")
    errors = 0
    while True:
        try:
            resp = requests.get(
                f"{cfg.server_url}/api/worker/next",
                headers=_queue_headers(cfg),
                params={"worker_id": cfg.worker_id, "timeout": 20},
                timeout=(10, 35),
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")
            job = (resp.json() or {}).get("job")
            errors = 0
        except Exception as exc:  # noqa: BLE001
            errors += 1
            wait = min(10.0, 1.5 * errors)
            log.warning("Ошибка опроса очереди (%s); пауза %.1fс", exc, wait)
            time.sleep(wait)
            continue
        if job is None:
            continue
        _process_job(cfg, job)


if __name__ == "__main__":
    main()
