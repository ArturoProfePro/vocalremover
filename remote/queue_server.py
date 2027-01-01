#!/usr/bin/env python3
"""Очередь задач для on-demand Colab-воркера (stdlib only: HTTP + SQLite).

Запускается на VPS. Бот кладёт задачу и входной WAV, Colab-воркер забирает
задачу long-poll'ом, загружает результат, Playwright-лаунчер следит за очередью
через /api/admin/status и поднимает/гасит Colab-рантайм по необходимости.

Авторизация: заголовки X-Admin-Token / X-Worker-Token.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import threading
import time
import uuid
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, parse_qsl, urlparse

log = logging.getLogger("vocalremover.queue")

ID_RE = re.compile(r"^[0-9a-f]{8,32}$")
RESULT_KINDS = {
    "minus": ("minus.mp3", "audio/mpeg", "has_minus"),
    "vocals": ("vocals.flac", "audio/flac", "has_vocals"),
    "vocals_mp3": ("vocals.mp3", "audio/mpeg", "has_vocals_mp3"),
    "instrumental": ("instrumental.flac", "audio/flac", "has_instrumental"),
}
MAX_INPUT_BYTES = int(os.environ.get("VR_MAX_INPUT_MB", "300")) * 1024 * 1024
MAX_RESULT_BYTES = int(os.environ.get("VR_MAX_RESULT_MB", "500")) * 1024 * 1024
TELEGRAM_INIT_DATA_MAX_AGE = 7 * 24 * 3600.0


def validate_telegram_init_data(
    init_data: str,
    bot_token: str,
    allowed_users: set[int] | None = None,
    *,
    max_age_seconds: float = TELEGRAM_INIT_DATA_MAX_AGE,
) -> dict[str, Any] | None:
    """Проверяет подпись Telegram WebApp initData и возвращает данные пользователя.

    См. https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app
    """
    if not init_data or not bot_token:
        return None
    try:
        pairs = parse_qsl(init_data, keep_blank_values=True)
    except Exception:
        return None
    if not pairs:
        return None
    values: dict[str, str] = {}
    received_hash = ""
    for key, value in pairs:
        if key == "hash":
            received_hash = value
            continue
        values[key] = value
    if not received_hash:
        return None
    data_check_string = "\n".join(f"{key}={values[key]}" for key in sorted(values))
    secret_key = hmac.new(b"WebAppData", bot_token.encode("utf-8"), hashlib.sha256).digest()
    computed = hmac.new(
        secret_key, data_check_string.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    if not hmac.compare_digest(computed, received_hash.lower()):
        return None
    try:
        auth_date = int(values.get("auth_date") or "0")
    except (TypeError, ValueError):
        return None
    if max_age_seconds and auth_date > 0 and time.time() - auth_date > max_age_seconds:
        return None
    try:
        user = json.loads(values.get("user") or "{}")
    except Exception:
        return None
    if not isinstance(user, dict):
        return None
    user_id = user.get("id")
    if isinstance(user_id, bool) or not isinstance(user_id, int):
        return None
    if allowed_users is not None and user_id not in allowed_users:
        return None
    return {
        "user": user,
        "user_id": user_id,
        "query_id": values.get("query_id"),
        "auth_date": auth_date,
    }


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.message = message


class QueueStore:
    def __init__(
        self,
        data_dir: Path,
        *,
        worker_idle_timeout: int = 90,
        job_timeout_seconds: int = 2700,
        retention_hours: float = 24.0,
    ) -> None:
        self.data_dir = data_dir
        self.jobs_dir = data_dir / "jobs"
        self.jobs_dir.mkdir(parents=True, exist_ok=True)
        self.worker_idle_timeout = worker_idle_timeout
        self.job_timeout_seconds = job_timeout_seconds
        self.retention_seconds = retention_hours * 3600.0
        self.db_path = data_dir / "queue.db"
        self.lock = threading.RLock()
        self.cond = threading.Condition(self.lock)
        self.conn = sqlite3.connect(str(self.db_path), check_same_thread=False, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self._init_db()
        self.workers: dict[str, dict[str, Any]] = {}
        self.launcher_state: dict[str, Any] = {
            "phase": "unknown",
            "session_active": False,
            "message": "",
            "updated_at": 0.0,
        }
        self.started_at = time.time()
        self.last_activity = self.started_at

    def _init_db(self) -> None:
        with self.lock:
            self.conn.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    stage TEXT DEFAULT '',
                    message TEXT DEFAULT '',
                    percent REAL DEFAULT 0,
                    error TEXT,
                    source_type TEXT NOT NULL DEFAULT 'file',
                    source_url TEXT,
                    title TEXT DEFAULT 'track',
                    settings_json TEXT NOT NULL,
                    worker_id TEXT,
                    has_input INTEGER DEFAULT 0,
                    input_filename TEXT,
                    input_size INTEGER DEFAULT 0,
                    has_minus INTEGER DEFAULT 0,
                    has_vocals INTEGER DEFAULT 0,
                    has_vocals_mp3 INTEGER DEFAULT 0,
                    has_instrumental INTEGER DEFAULT 0,
                    model_summary TEXT DEFAULT '',
                    result_meta_json TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    claimed_at REAL,
                    started_at REAL,
                    finished_at REAL
                );
                CREATE INDEX IF NOT EXISTS idx_jobs_status_created ON jobs(status, created_at);
                """
            )
            columns = {
                row["name"] for row in self.conn.execute("PRAGMA table_info(jobs)").fetchall()
            }
            if "has_vocals_mp3" not in columns:
                self.conn.execute(
                    "ALTER TABLE jobs ADD COLUMN has_vocals_mp3 INTEGER DEFAULT 0"
                )
            self.conn.commit()

    # ---------- helpers ----------

    def job_dir(self, job_id: str) -> Path:
        if not ID_RE.match(job_id):
            raise ApiError(400, "Некорректный job_id")
        return self.jobs_dir / job_id

    def _row_dict(self, row: sqlite3.Row | None) -> dict[str, Any] | None:
        return dict(row) if row is not None else None

    def _fetch_job(self, job_id: str) -> dict[str, Any] | None:
        cur = self.conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,))
        return self._row_dict(cur.fetchone())

    def _touch(self, now: float | None = None) -> None:
        self.last_activity = now or time.time()

    def _update_job(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        fields["updated_at"] = time.time()
        cols = ", ".join(f"{k} = ?" for k in fields)
        values = list(fields.values()) + [job_id]
        self.conn.execute(f"UPDATE jobs SET {cols} WHERE id = ?", values)
        self.conn.commit()
        self._touch()

    def _delete_input_file(self, job: dict[str, Any]) -> None:
        if job.get("input_filename"):
            try:
                (self.job_dir(job["id"]) / job["input_filename"]).unlink(missing_ok=True)
            except Exception:
                pass

    # ---------- workers ----------

    def register_worker(self, worker_id: str, info: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            now = time.time()
            self.workers[worker_id] = {
                "worker_id": worker_id,
                "gpu_name": str(info.get("gpu_name") or ""),
                "device": str(info.get("device") or ""),
                "torch": str(info.get("torch") or ""),
                "pid": info.get("pid"),
                "registered_at": now,
                "last_seen": now,
            }
            self._touch(now)
        log.info("worker registered: %s (%s)", worker_id, info.get("gpu_name"))
        return {
            "ok": True,
            "server_time": time.time(),
            "idle_timeout_seconds": self.worker_idle_timeout,
            "poll_timeout_seconds": 20,
        }

    def heartbeat_worker(self, worker_id: str, info: dict[str, Any] | None = None) -> None:
        with self.lock:
            now = time.time()
            w = self.workers.get(worker_id)
            if w is None:
                self.workers[worker_id] = {
                    "worker_id": worker_id,
                    "gpu_name": str((info or {}).get("gpu_name") or ""),
                    "device": str((info or {}).get("device") or ""),
                    "torch": str((info or {}).get("torch") or ""),
                    "registered_at": now,
                    "last_seen": now,
                }
            else:
                w["last_seen"] = now
            self._touch(now)

    def disconnect_worker(self, worker_id: str, reason: str = "") -> None:
        with self.lock:
            w = self.workers.get(worker_id)
            if w is not None:
                w["last_seen"] = 0.0
                w["disconnected_at"] = time.time()
                w["disconnect_reason"] = reason
            self._touch()
            self.cond.notify_all()
        log.info("worker disconnected: %s (%s)", worker_id, reason)

    def _worker_online(self, w: dict[str, Any], now: float) -> bool:
        if not w.get("last_seen"):
            return False
        online = now - float(w["last_seen"]) <= 75.0
        if online:
            # воркер считается занятым, если у него есть running-задача
            return True
        return False

    # ---------- jobs ----------

    def create_job(
        self,
        *,
        source_type: str,
        source_url: str | None,
        title: str,
        settings: dict[str, Any],
    ) -> dict[str, Any]:
        if source_type not in {"file", "url"}:
            raise ApiError(400, "source_type должен быть file или url")
        if source_type == "url" and not source_url:
            raise ApiError(400, "Для source_type=url нужен url")
        now = time.time()
        job_id = uuid.uuid4().hex[:12]
        ready = 1 if source_type == "url" else 0
        with self.cond:
            self.conn.execute(
                """
                INSERT INTO jobs (
                    id, status, stage, message, percent, source_type, source_url, title,
                    settings_json, has_input, created_at, updated_at
                ) VALUES (?, 'queued', 'queued', 'В очереди', 0, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    source_type,
                    source_url,
                    title or "track",
                    json.dumps(settings, ensure_ascii=False),
                    ready,
                    now,
                    now,
                ),
            )
            self.conn.commit()
            self._touch(now)
            self.cond.notify_all()
        log.info(
            "job created: %s (%s, %s)",
            job_id,
            source_type,
            settings.get("profile", "?"),
        )
        return {"job_id": job_id, "status": "queued"}

    def set_input(self, job_id: str, filename: str, content_type: str, reader: Any, length: int) -> None:
        if length <= 0:
            raise ApiError(400, "Пустой файл")
        if length > MAX_INPUT_BYTES:
            raise ApiError(413, f"Файл больше {MAX_INPUT_BYTES // (1024 * 1024)} МБ")
        with self.lock:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            if job["status"] != "queued":
                raise ApiError(409, "Задача уже не в очереди")
            if job["source_type"] != "file":
                raise ApiError(400, "Эта задача не принимает входной файл")
            if job["has_input"]:
                raise ApiError(409, "Входной файл уже загружен")
        safe_suffix = Path(filename or "input.wav").suffix.lower()
        if not re.fullmatch(r"\.[a-z0-9]{1,6}", safe_suffix):
            safe_suffix = ".wav"
        stored_name = f"input{safe_suffix}"
        jdir = self.job_dir(job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        tmp_path = jdir / (stored_name + ".part")
        remaining = length
        with tmp_path.open("wb") as fh:
            while remaining > 0:
                chunk = reader.read(min(1024 * 1024, remaining))
                if not chunk:
                    break
                fh.write(chunk)
                remaining -= len(chunk)
        if remaining != 0:
            tmp_path.unlink(missing_ok=True)
            raise ApiError(400, "Соединение оборвалось до конца загрузки")
        tmp_path.replace(jdir / stored_name)
        with self.cond:
            self._update_job(
                job_id,
                has_input=1,
                input_filename=stored_name,
                input_size=length,
                stage="uploaded",
                message="Файл загружен, ждёт воркер",
            )
            self.cond.notify_all()
        log.info("job input uploaded: %s (%d байт)", job_id, length)

    def claim_next(self, worker_id: str, timeout: float) -> dict[str, Any] | None:
        deadline = time.time() + max(0.0, timeout)
        with self.cond:
            self.heartbeat_worker(worker_id)
            while True:
                now = time.time()
                row = self.conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'queued' AND (has_input = 1 OR source_type = 'url')
                    ORDER BY created_at ASC LIMIT 1
                    """
                ).fetchone()
                if row is not None:
                    job = dict(row)
                    self._update_job(
                        job["id"],
                        status="running",
                        worker_id=worker_id,
                        claimed_at=now,
                        started_at=now,
                        stage="claimed",
                        message="Задача получена Colab-воркером",
                        percent=1,
                    )
                    self.cond.notify_all()
                    log.info("job claimed: %s by %s", job["id"], worker_id)
                    job = self._fetch_job(job["id"]) or job
                    return {
                        "id": job["id"],
                        "title": job["title"],
                        "source_type": job["source_type"],
                        "source_url": job["source_url"],
                        "input_filename": job.get("input_filename"),
                        "input_path": f"/api/worker/job/{job['id']}/input",
                        "settings": json.loads(job["settings_json"]),
                        "created_at": job["created_at"],
                    }
                remaining = deadline - time.time()
                if remaining <= 0:
                    return None
                self.cond.wait(timeout=min(remaining, 5.0))
                # обновляем last_seen, пока ждём long-poll
                self.heartbeat_worker(worker_id)

    def worker_progress(self, job_id: str, worker_id: str, data: dict[str, Any]) -> None:
        with self.lock:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            if job["worker_id"] != worker_id:
                raise ApiError(403, "Задача принадлежит другому воркеру")
            if job["status"] != "running":
                raise ApiError(409, "Задача уже не выполняется")
            self._update_job(
                job_id,
                stage=str(data.get("stage") or job["stage"] or ""),
                message=str(data.get("message") or job["message"] or ""),
                percent=float(data.get("percent") or job["percent"] or 0),
            )
            self.heartbeat_worker(worker_id)

    def store_result_bytes(
        self,
        job_id: str,
        worker_id: str,
        kind: str,
        body: bytes,
    ) -> None:
        if kind not in RESULT_KINDS:
            raise ApiError(404, "Неизвестный тип результата")
        if len(body) > MAX_RESULT_BYTES:
            raise ApiError(413, "Результат слишком большой")
        filename, _ctype, column = RESULT_KINDS[kind]
        with self.lock:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            if job["worker_id"] != worker_id:
                raise ApiError(403, "Задача принадлежит другому воркеру")
            if job["status"] != "running":
                raise ApiError(409, "Задача уже не выполняется")
        jdir = self.job_dir(job_id)
        jdir.mkdir(parents=True, exist_ok=True)
        tmp = jdir / (filename + ".part")
        tmp.write_bytes(body)
        tmp.replace(jdir / filename)
        with self.lock:
            self._update_job(job_id, **{column: 1})
            self.heartbeat_worker(worker_id)
        log.info("job result stored: %s %s (%d байт)", job_id, kind, len(body))

    def complete_job(self, job_id: str, worker_id: str, data: dict[str, Any]) -> None:
        with self.cond:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            if job["worker_id"] != worker_id:
                raise ApiError(403, "Задача принадлежит другому воркеру")
            if job["status"] != "running":
                raise ApiError(409, "Задача уже не выполняется")
            if not job["has_minus"]:
                raise ApiError(400, "Не загружен минус (result/minus)")
            meta = data.get("meta") if isinstance(data.get("meta"), dict) else {}
            self._update_job(
                job_id,
                status="done",
                stage="done",
                message="Готово",
                percent=100,
                error=None,
                title=str(data.get("title") or job["title"] or "track"),
                model_summary=str(data.get("model_summary") or job.get("model_summary") or ""),
                result_meta_json=json.dumps(meta, ensure_ascii=False),
                finished_at=time.time(),
            )
            self._delete_input_file(job)
            self.heartbeat_worker(worker_id)
            self.cond.notify_all()
        log.info("job completed: %s", job_id)

    def fail_job(self, job_id: str, worker_id: str | None, error: str) -> None:
        with self.cond:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            if worker_id and job["worker_id"] and job["worker_id"] != worker_id:
                raise ApiError(403, "Задача принадлежит другому воркеру")
            if job["status"] not in {"queued", "running"}:
                # задача уже отменена/завершена — не перетираем финальный статус
                log.info("fail_job ignored for job %s in status %s", job_id, job["status"])
                return
            self._update_job(
                job_id,
                status="error",
                stage="error",
                message="Ошибка",
                error=str(error)[:4000],
                finished_at=time.time(),
            )
            self._delete_input_file(job)
            if worker_id:
                self.heartbeat_worker(worker_id)
            self.cond.notify_all()
        log.warning("job failed: %s: %s", job_id, str(error)[:300])

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        with self.cond:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            if job["status"] not in {"queued", "running"}:
                raise ApiError(409, "Задачу нельзя отменить")
            if job["status"] == "queued":
                self._update_job(job_id, status="canceled", stage="canceled",
                                 message="Отменено", error="Отменено пользователем",
                                 finished_at=time.time())
                self._delete_input_file(job)
            else:
                self._update_job(job_id, message="Запрошена отмена (дождёмся воркера)")
                self._update_job(job_id, status="canceled", stage="canceled",
                                 message="Отменено", error="Отменено пользователем",
                                 finished_at=time.time())
            self.cond.notify_all()
        return {"ok": True}

    def job_public(self, job: dict[str, Any]) -> dict[str, Any]:
        settings = {}
        try:
            settings = json.loads(job.get("settings_json") or "{}")
        except Exception:
            pass
        now = time.time()
        workers = [
            {
                "worker_id": wid,
                "gpu_name": w.get("gpu_name", ""),
                "online": self._worker_online(w, now),
                "last_seen": w.get("last_seen", 0),
            }
            for wid, w in self.workers.items()
        ]
        worker_online = any(w["online"] for w in workers)
        return {
            "id": job["id"],
            "status": job["status"],
            "stage": job.get("stage") or "",
            "message": job.get("message") or "",
            "percent": job.get("percent") or 0,
            "error": job.get("error"),
            "title": job.get("title") or "track",
            "model_summary": job.get("model_summary") or "",
            "source_type": job.get("source_type"),
            "worker_id": job.get("worker_id"),
            "worker_online": worker_online,
            "launcher_phase": self.launcher_state.get("phase", "unknown"),
            "has_minus": bool(job.get("has_minus")),
            "has_vocals": bool(job.get("has_vocals")),
            "has_vocals_mp3": bool(job.get("has_vocals_mp3")),
            "has_instrumental": bool(job.get("has_instrumental")),
            "created_at": job.get("created_at"),
            "started_at": job.get("started_at"),
            "finished_at": job.get("finished_at"),
            "settings": {
                "profile": settings.get("profile"),
                "vocal_bleed": settings.get("vocal_bleed"),
                "gain_db": settings.get("gain_db"),
                "bitrate": settings.get("bitrate"),
                "model": settings.get("model"),
                "ensemble_preset": settings.get("ensemble_preset"),
            },
        }

    def get_job_public(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            return self.job_public(job)

    def get_job_internal(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self._fetch_job(job_id)
            if job is None:
                raise ApiError(404, "Задача не найдена")
            return job

    def set_launcher_state(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            self.launcher_state = {
                "phase": str(data.get("phase") or "unknown"),
                "session_active": bool(data.get("session_active")),
                "message": str(data.get("message") or ""),
                "updated_at": time.time(),
            }
        return {"ok": True, "worker_idle_timeout": self.worker_idle_timeout}

    def admin_status(self) -> dict[str, Any]:
        now = time.time()
        with self.lock:
            pending_rows = self.conn.execute(
                "SELECT id, title, source_type, has_input, created_at, stage, message FROM jobs WHERE status = 'queued' ORDER BY created_at"
            ).fetchall()
            running_rows = self.conn.execute(
                "SELECT id, title, worker_id, created_at, started_at, stage, message FROM jobs WHERE status = 'running' ORDER BY created_at"
            ).fetchall()
            recent_done = self.conn.execute(
                "SELECT COUNT(*) AS c FROM jobs WHERE status IN ('done','error') AND finished_at > ?",
                (now - 3600.0,),
            ).fetchone()["c"]
            workers = []
            for wid, w in self.workers.items():
                online = self._worker_online(w, now)
                workers.append(
                    {
                        "worker_id": wid,
                        "gpu_name": w.get("gpu_name", ""),
                        "device": w.get("device", ""),
                        "torch": w.get("torch", ""),
                        "online": online,
                        "last_seen": w.get("last_seen", 0),
                    }
                )
            worker_online = any(w["online"] for w in workers)
            launcher = dict(self.launcher_state)
            # если heartbeat лаунчера давно не обновлялся — считаем offline
            if launcher.get("updated_at") and now - float(launcher["updated_at"]) > 45:
                launcher["phase"] = "offline"
                launcher["session_active"] = False
            return {
                "ok": True,
                "server_time": now,
                "started_at": self.started_at,
                "pending": len(pending_rows),
                "running": len(running_rows),
                "done_last_hour": recent_done,
                "pending_jobs": [dict(r) for r in pending_rows],
                "running_jobs": [dict(r) for r in running_rows],
                "workers": workers,
                "worker_online": worker_online,
                "launcher": launcher,
                "last_activity": self.last_activity,
            }

    def cleanup_old(self) -> None:
        cutoff = time.time() - self.retention_seconds
        with self.lock:
            old = self.conn.execute(
                "SELECT id FROM jobs WHERE status IN ('done','error','canceled') AND finished_at < ?",
                (cutoff,),
            ).fetchall()
            ids = [r["id"] for r in old]
            for job_id in ids:
                self.conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
            self.conn.commit()
            # зависшие queued-задачи без входного файла (бот не долил input)
            orphan_cutoff = time.time() - 900.0
            orphan = self.conn.execute(
                "SELECT * FROM jobs WHERE status = 'queued' AND has_input = 0 AND source_type = 'file' AND created_at < ?",
                (orphan_cutoff,),
            ).fetchall()
            for row in orphan:
                job = dict(row)
                self._update_job(
                    job["id"],
                    status="error",
                    stage="error",
                    message="Таймаут загрузки входного файла",
                    error="Бот не загрузил входной файл",
                    finished_at=time.time(),
                )
            # просроченные running-задачи
            stale = self.conn.execute(
                "SELECT * FROM jobs WHERE status = 'running' AND COALESCE(claimed_at, started_at, created_at) < ?",
                (time.time() - self.job_timeout_seconds,),
            ).fetchall()
            for row in stale:
                job = dict(row)
                self._update_job(
                    job["id"],
                    status="error",
                    stage="error",
                    message="Таймаут задачи",
                    error="Воркер не завершил задачу вовремя",
                    finished_at=time.time(),
                )
                self._delete_input_file(job)
            if stale:
                self.cond.notify_all()
        for job_id in ids:
            shutil.rmtree(self.jobs_dir / job_id, ignore_errors=True)
        # чистим входные файлы завершённых задач
        with self.lock:
            done_inputs = self.conn.execute(
                "SELECT * FROM jobs WHERE status IN ('done','error','canceled') AND has_input = 1 AND input_filename IS NOT NULL"
            ).fetchall()
            for row in done_inputs:
                job = dict(row)
                jdir = self.jobs_dir / job["id"]
                for child in jdir.glob("input*"):
                    child.unlink(missing_ok=True)
                self.conn.execute("UPDATE jobs SET has_input = 0 WHERE id = ?", (job["id"],))
            self.conn.commit()


class QueueHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, addr: tuple[str, int], handler: type[BaseHTTPRequestHandler], store: QueueStore,
                 admin_token: str, worker_token: str, web_token: str = "",
                 allowed_origins: list[str] | None = None,
                 telegram_bot_token: str = "",
                 telegram_allowed_users: set[int] | list[int] | None = None) -> None:
        super().__init__(addr, handler)
        self.store = store
        self.admin_token = admin_token
        self.worker_token = worker_token
        self.web_token = web_token
        self.allowed_origins = allowed_origins or ["*"]
        self.telegram_bot_token = telegram_bot_token
        self.telegram_allowed_users = {int(x) for x in (telegram_allowed_users or [])}


class Handler(BaseHTTPRequestHandler):
    server: QueueHTTPServer
    protocol_version = "HTTP/1.1"

    # ---------- низкоуровневые ответы ----------

    def log_message(self, fmt: str, *args: Any) -> None:
        path = getattr(self, "path", "")
        if path.startswith("/healthz") or "/worker/next" in path:
            return
        log.debug("%s - %s", self.address_string(), fmt % args)

    def _cors_origin(self) -> str | None:
        origins = self.server.allowed_origins
        if "*" in origins:
            return "*"
        origin = self.headers.get("Origin", "")
        if origin and origin in origins:
            return origin
        return None

    def _send_cors_headers(self) -> None:
        origin = self._cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
            self.send_header("Vary", "Origin")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, PUT, OPTIONS")
        self.send_header(
            "Access-Control-Allow-Headers",
            "Content-Type, X-Web-Token, X-Telegram-Init-Data, X-Filename, "
            "X-Admin-Token, X-Worker-Token, X-Worker-Id",
        )
        self.send_header("Access-Control-Max-Age", "86400")

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _send_bytes(self, status: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None) -> None:
        try:
            self.send_response(status)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra_headers or {}).items():
                self.send_header(k, v)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _send_file(self, path: Path, content_type: str) -> None:
        if not path.is_file():
            self._send_json(404, {"error": "Файл не найден"})
            return
        size = path.stat().st_size
        try:
            self.send_response(200)
            self._send_cors_headers()
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(size))
            self.send_header("Connection", "close")
            self.end_headers()
            with path.open("rb") as fh:
                while True:
                    chunk = fh.read(1024 * 512)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        if length > 2 * 1024 * 1024:
            raise ApiError(413, "Слишком большой JSON")
        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise ApiError(400, f"Некорректный JSON: {exc}") from exc
        if not isinstance(data, dict):
            raise ApiError(400, "Ожидался JSON-объект")
        return data

    def _read_body(self, limit: int) -> bytes:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            raise ApiError(400, "Пустое тело запроса")
        if length > limit:
            raise ApiError(413, "Слишком большой запрос")
        chunks: list[bytes] = []
        remaining = length
        while remaining > 0:
            chunk = self.rfile.read(min(1024 * 512, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        if remaining != 0:
            raise ApiError(400, "Соединение оборвалось")
        return b"".join(chunks)

    def _role(self) -> str | None:
        admin = self.headers.get("X-Admin-Token", "")
        worker = self.headers.get("X-Worker-Token", "")
        web = self.headers.get("X-Web-Token", "")
        if admin and hmac.compare_digest(admin, self.server.admin_token):
            return "admin"
        if worker and hmac.compare_digest(worker, self.server.worker_token):
            return "worker"
        if web and self.server.web_token and hmac.compare_digest(web, self.server.web_token):
            return "web"
        init_data = self.headers.get("X-Telegram-Init-Data", "")
        if init_data and self.server.telegram_bot_token:
            auth = validate_telegram_init_data(
                init_data,
                self.server.telegram_bot_token,
                self.server.telegram_allowed_users,
            )
            if auth is not None:
                return "web"
        return None

    def _require(self, role: str) -> None:
        got = self._role()
        if got is None:
            raise ApiError(401, "Требуется токен")
        if role == "admin" and got != "admin":
            raise ApiError(403, "Нужен admin-токен")
        if role == "worker" and got not in {"worker", "admin"}:
            raise ApiError(403, "Нужен worker-токен")
        if role == "web" and got not in {"web", "admin"}:
            raise ApiError(403, "Нужен web-токен")

    def do_OPTIONS(self) -> None:
        try:
            self.send_response(204)
            self._send_cors_headers()
            self.send_header("Content-Length", "0")
            self.send_header("Connection", "close")
            self.end_headers()
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    # ---------- маршруты ----------

    def do_GET(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            query = parse_qs(parsed.query)
            if path == "/healthz":
                self._send_json(200, {"ok": True, "service": "vocalremover-colab-queue"})
                return
            if path == "/api/web/ping":
                self._require("web")
                st = self.server.store.admin_status()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "service": "vocalremover-colab-queue",
                        "server_time": time.time(),
                        "pending": st.get("pending", 0),
                        "running": st.get("running", 0),
                        "worker_online": st.get("worker_online", False),
                        "launcher_phase": (st.get("launcher") or {}).get("phase", "unknown"),
                    },
                )
                return
            m = re.fullmatch(r"/api/web/jobs/([0-9a-f]{8,32})", path)
            if m:
                self._require("web")
                self._send_json(200, self.server.store.get_job_public(m.group(1)))
                return
            m = re.fullmatch(r"/api/web/jobs/([0-9a-f]{8,32})/result/(minus|vocals|vocals_mp3|instrumental)", path)
            if m:
                self._require("web")
                kind = m.group(2)
                filename, ctype, _col = RESULT_KINDS[kind]
                job = self.server.store.get_job_internal(m.group(1))
                self._send_file(self.server.store.job_dir(job["id"]) / filename, ctype)
                return
            if path == "/api/worker/next":
                self._require("worker")
                worker_id = (query.get("worker_id") or [""])[0]
                if not worker_id or not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", worker_id):
                    raise ApiError(400, "Нужен worker_id")
                try:
                    timeout = float((query.get("timeout") or ["20"])[0])
                except ValueError:
                    timeout = 20.0
                timeout = max(0.0, min(timeout, 30.0))
                job = self.server.store.claim_next(worker_id, timeout)
                self._send_json(200, {"job": job, "server_time": time.time()})
                return
            m = re.fullmatch(r"/api/worker/job/([0-9a-f]{8,32})/input", path)
            if m:
                self._require("worker")
                job = self.server.store.get_job_internal(m.group(1))
                worker_id = (query.get("worker_id") or [""])[0]
                if job.get("worker_id") and worker_id and job["worker_id"] != worker_id:
                    raise ApiError(403, "Задача принадлежит другому воркеру")
                if not job.get("input_filename"):
                    raise ApiError(404, "Входной файл уже удалён или отсутствует")
                self._send_file(self.server.store.job_dir(job["id"]) / job["input_filename"],
                                "application/octet-stream")
                return
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{8,32})", path)
            if m:
                self._require("admin")
                self._send_json(200, self.server.store.get_job_public(m.group(1)))
                return
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{8,32})/result/(minus|vocals|vocals_mp3|instrumental)", path)
            if m:
                self._require("admin")
                kind = m.group(2)
                filename, ctype, _col = RESULT_KINDS[kind]
                job = self.server.store.get_job_internal(m.group(1))
                self._send_file(self.server.store.job_dir(job["id"]) / filename, ctype)
                return
            if path == "/api/admin/status":
                self._require("admin")
                self._send_json(200, self.server.store.admin_status())
                return
            self._send_json(404, {"error": "Не найдено"})
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            log.exception("GET %s failed", self.path)
            self._send_json(500, {"error": f"Внутренняя ошибка: {exc}"})

    def do_POST(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            if path in {"/api/jobs", "/api/web/jobs"}:
                is_web = path == "/api/web/jobs"
                self._require("web" if is_web else "admin")
                data = self._read_json()
                source_type = str(data.get("source_type") or "file")
                source_url = data.get("url") or data.get("source_url")
                title = str(data.get("title") or "track")[:200]
                settings = data.get("settings")
                if not isinstance(settings, dict):
                    raise ApiError(400, "Нужен объект settings")
                if source_type == "url":
                    if not source_url or not str(source_url).startswith(("http://", "https://")):
                        raise ApiError(400, "Для source_type=url нужен http(s) URL")
                    if is_web:
                        host = (urlparse(str(source_url)).hostname or "").lower()
                        allowed_hosts = {
                            "youtube.com",
                            "www.youtube.com",
                            "m.youtube.com",
                            "music.youtube.com",
                            "youtu.be",
                            "www.youtu.be",
                        }
                        if host not in allowed_hosts:
                            raise ApiError(400, "Для веб-задачи поддерживаются только ссылки YouTube")
                if source_type not in {"file", "url"}:
                    raise ApiError(400, "source_type должен быть file или url")
                result = self.server.store.create_job(
                    source_type=source_type,
                    source_url=str(source_url) if source_url else None,
                    title=title,
                    settings=settings,
                )
                self._send_json(201, result)
                return
            m = re.fullmatch(r"/api/web/jobs/([0-9a-f]{8,32})/cancel", path)
            if m:
                self._require("web")
                self._send_json(200, self.server.store.cancel_job(m.group(1)))
                return
            if path == "/api/worker/register":
                self._require("worker")
                data = self._read_json()
                worker_id = str(data.get("worker_id") or "")
                if not re.fullmatch(r"[A-Za-z0-9_-]{4,64}", worker_id):
                    raise ApiError(400, "Некорректный worker_id")
                self._send_json(200, self.server.store.register_worker(worker_id, data))
                return
            if path == "/api/worker/heartbeat":
                self._require("worker")
                data = self._read_json()
                worker_id = str(data.get("worker_id") or "")
                if not worker_id:
                    raise ApiError(400, "Нужен worker_id")
                self.server.store.heartbeat_worker(worker_id, data)
                self._send_json(200, {"ok": True})
                return
            if path == "/api/worker/disconnect":
                self._require("worker")
                data = self._read_json()
                worker_id = str(data.get("worker_id") or "")
                if worker_id:
                    self.server.store.disconnect_worker(worker_id, str(data.get("reason") or ""))
                self._send_json(200, {"ok": True})
                return
            m = re.fullmatch(r"/api/worker/job/([0-9a-f]{8,32})/progress", path)
            if m:
                self._require("worker")
                data = self._read_json()
                worker_id = str(data.get("worker_id") or "")
                self.server.store.worker_progress(m.group(1), worker_id, data)
                self._send_json(200, {"ok": True})
                return
            m = re.fullmatch(r"/api/worker/job/([0-9a-f]{8,32})/complete", path)
            if m:
                self._require("worker")
                data = self._read_json()
                worker_id = str(data.get("worker_id") or "")
                self.server.store.complete_job(m.group(1), worker_id, data)
                self._send_json(200, {"ok": True})
                return
            m = re.fullmatch(r"/api/worker/job/([0-9a-f]{8,32})/fail", path)
            if m:
                self._require("worker")
                data = self._read_json()
                worker_id = str(data.get("worker_id") or "") or None
                self.server.store.fail_job(m.group(1), worker_id, str(data.get("error") or "unknown error"))
                self._send_json(200, {"ok": True})
                return
            if path == "/api/admin/launcher_heartbeat":
                self._require("admin")
                data = self._read_json()
                self._send_json(200, self.server.store.set_launcher_state(data))
                return
            m = re.fullmatch(r"/api/jobs/([0-9a-f]{8,32})/cancel", path)
            if m:
                self._require("admin")
                self._send_json(200, self.server.store.cancel_job(m.group(1)))
                return
            self._send_json(404, {"error": "Не найдено"})
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            log.exception("POST %s failed", self.path)
            self._send_json(500, {"error": f"Внутренняя ошибка: {exc}"})

    def do_PUT(self) -> None:
        try:
            parsed = urlparse(self.path)
            path = parsed.path
            m = re.fullmatch(r"/api/(?:jobs|web/jobs)/([0-9a-f]{8,32})/input", path)
            if m:
                self._require("admin" if path.startswith("/api/jobs/") else "web")
                length = int(self.headers.get("Content-Length") or "0")
                filename = self.headers.get("X-Filename", "input.wav")
                ctype = self.headers.get("Content-Type", "application/octet-stream")
                self.server.store.set_input(m.group(1), filename, ctype, self.rfile, length)
                self._send_json(200, {"ok": True})
                return
            m = re.fullmatch(r"/api/worker/job/([0-9a-f]{8,32})/result/(minus|vocals|vocals_mp3|instrumental)", path)
            if m:
                self._require("worker")
                worker_id = self.headers.get("X-Worker-Id", "")
                if not worker_id:
                    raise ApiError(400, "Нужен заголовок X-Worker-Id")
                length = int(self.headers.get("Content-Length") or "0")
                if length <= 0:
                    raise ApiError(400, "Пустой файл")
                if length > MAX_RESULT_BYTES:
                    raise ApiError(413, "Результат слишком большой")
                body = self._read_body(MAX_RESULT_BYTES)
                self.server.store.store_result_bytes(m.group(1), worker_id, m.group(2), body)
                self._send_json(200, {"ok": True})
                return
            self._send_json(404, {"error": "Не найдено"})
        except ApiError as exc:
            self._send_json(exc.status, {"error": exc.message})
        except Exception as exc:  # noqa: BLE001
            log.exception("PUT %s failed", self.path)
            self._send_json(500, {"error": f"Внутренняя ошибка: {exc}"})


def _maintenance_loop(store: QueueStore, stop: threading.Event) -> None:
    while not stop.wait(30.0):
        try:
            store.cleanup_old()
        except Exception:
            log.exception("maintenance failed")


def build_server(
    host: str,
    port: int,
    data_dir: Path,
    *,
    admin_token: str,
    worker_token: str,
    web_token: str = "",
    allowed_origins: list[str] | None = None,
    telegram_bot_token: str = "",
    telegram_allowed_users: set[int] | list[int] | None = None,
    worker_idle_timeout: int = 90,
    job_timeout_seconds: int = 2700,
    retention_hours: float = 24.0,
) -> QueueHTTPServer:
    store = QueueStore(
        data_dir,
        worker_idle_timeout=worker_idle_timeout,
        job_timeout_seconds=job_timeout_seconds,
        retention_hours=retention_hours,
    )
    return QueueHTTPServer(
        (host, port), Handler, store, admin_token, worker_token,
        web_token=web_token, allowed_origins=allowed_origins,
        telegram_bot_token=telegram_bot_token,
        telegram_allowed_users=telegram_allowed_users,
    )


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Очередь задач vocalremover для Colab-воркера")
    parser.add_argument("--host", default=os.environ.get("VR_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("VR_PORT", "8791")))
    parser.add_argument("--data-dir", default=os.environ.get("VR_DATA_DIR", "/data"))
    parser.add_argument("--admin-token", default=os.environ.get("VR_ADMIN_TOKEN", ""))
    parser.add_argument("--worker-token", default=os.environ.get("VR_WORKER_TOKEN", ""))
    parser.add_argument("--web-token", default=os.environ.get("VR_WEB_TOKEN", ""))
    parser.add_argument(
        "--telegram-bot-token",
        default=os.environ.get("VR_TELEGRAM_BOT_TOKEN", os.environ.get("TELEGRAM_BOT_TOKEN", "")),
    )
    parser.add_argument(
        "--telegram-allowed-users",
        default=os.environ.get("VR_TELEGRAM_ALLOWED_USERS", ""),
    )
    parser.add_argument("--allowed-origins", default=os.environ.get("VR_ALLOWED_ORIGINS", "*"))
    parser.add_argument("--worker-idle-timeout", type=int, default=int(os.environ.get("VR_WORKER_IDLE_TIMEOUT", "90")))
    parser.add_argument("--job-timeout", type=int, default=int(os.environ.get("VR_JOB_TIMEOUT", "2700")))
    parser.add_argument("--retention-hours", type=float, default=float(os.environ.get("VR_RETENTION_HOURS", "24")))
    parser.add_argument("--log-level", default=os.environ.get("VR_LOG_LEVEL", "INFO"))
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if not args.admin_token or not args.worker_token:
        raise SystemExit("Нужны VR_ADMIN_TOKEN и VR_WORKER_TOKEN")
    data_dir = Path(args.data_dir)
    web_token = args.web_token
    if not web_token:
        token_file = data_dir / "web_token"
        if token_file.is_file():
            try:
                web_token = token_file.read_text(encoding="utf-8").strip()
            except Exception:
                web_token = ""
    telegram_bot_token = str(args.telegram_bot_token or "").strip()
    if not telegram_bot_token:
        tg_file = data_dir / "telegram_bot_token"
        if tg_file.is_file():
            try:
                telegram_bot_token = tg_file.read_text(encoding="utf-8").strip()
            except Exception:
                telegram_bot_token = ""
    raw_allowed = str(args.telegram_allowed_users or "")
    if not raw_allowed:
        tg_users_file = data_dir / "telegram_allowed_users"
        if tg_users_file.is_file():
            try:
                raw_allowed = tg_users_file.read_text(encoding="utf-8")
            except Exception:
                raw_allowed = ""
    telegram_allowed_users: set[int] = set()
    for part in re.split(r"[\s,]+", raw_allowed.strip()):
        if not part:
            continue
        if re.fullmatch(r"-?\d+", part):
            telegram_allowed_users.add(int(part))
        else:
            log.warning("VR_TELEGRAM_ALLOWED_USERS: пропускаю некорректный id %r", part)
    if telegram_bot_token and telegram_allowed_users:
        log.info(
            "Telegram Mini App auth включён (allowed users: %s)",
            sorted(telegram_allowed_users),
        )
    elif telegram_bot_token and not telegram_allowed_users:
        log.warning(
            "Telegram bot token задан, но VR_TELEGRAM_ALLOWED_USERS пуст — "
            "Mini App авторизация будет отклонять всех"
        )
    if not web_token and not (telegram_bot_token and telegram_allowed_users):
        log.warning("VR_WEB_TOKEN не задан — веб-API /api/web/* будет недоступен")
    allowed_origins = [o.strip() for o in str(args.allowed_origins).split(",") if o.strip()] or ["*"]

    server = build_server(
        args.host,
        args.port,
        data_dir,
        admin_token=args.admin_token,
        worker_token=args.worker_token,
        web_token=web_token,
        allowed_origins=allowed_origins,
        telegram_bot_token=telegram_bot_token,
        telegram_allowed_users=telegram_allowed_users,
        worker_idle_timeout=args.worker_idle_timeout,
        job_timeout_seconds=args.job_timeout,
        retention_hours=args.retention_hours,
    )
    stop = threading.Event()
    t = threading.Thread(target=_maintenance_loop, args=(server.store, stop), daemon=True)
    t.start()
    log.info("queue server listening on %s:%s, data=%s", args.host, args.port, args.data_dir)
    try:
        server.serve_forever(poll_interval=0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        server.server_close()


if __name__ == "__main__":
    main()
