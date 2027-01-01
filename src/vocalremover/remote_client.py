"""Клиент HTTP-очереди Colab-воркера (stdlib only)."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .config import MODEL_ALIASES, RenderSettings, resolve_settings


class RemoteError(RuntimeError):
    """Ошибка очереди/соединения с Colab-сервером."""


class RemoteClient:
    def __init__(
        self,
        server_url: str,
        admin_token: str,
        *,
        worker_token: str = "",
        timeout: float = 60.0,
    ) -> None:
        self.server_url = server_url.rstrip("/")
        self.admin_token = admin_token
        self.worker_token = worker_token
        self.timeout = timeout

    def _url(self, path: str) -> str:
        return f"{self.server_url}{path}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        admin: bool = True,
        data: bytes | None = None,
        headers: dict[str, str] | None = None,
        timeout: float | None = None,
    ) -> urllib.response.addinfourl:
        hdrs: dict[str, str] = {"Accept": "application/json"}
        if admin:
            hdrs["X-Admin-Token"] = self.admin_token
        elif self.worker_token:
            hdrs["X-Worker-Token"] = self.worker_token
        if headers:
            hdrs.update(headers)
        req = urllib.request.Request(
            self._url(path),
            data=data,
            headers=hdrs,
            method=method,
        )
        try:
            return urllib.request.urlopen(req, timeout=timeout or self.timeout)
        except urllib.error.HTTPError as exc:
            try:
                body = exc.read().decode("utf-8", errors="replace")
                payload = json.loads(body)
                message = payload.get("error") or body
            except Exception:
                message = exc.reason or str(exc)
            raise RemoteError(f"HTTP {exc.code}: {message}") from exc
        except urllib.error.URLError as exc:
            raise RemoteError(
                f"Сервер очереди Colab недоступен ({self.server_url}): {exc.reason}"
            ) from exc
        except OSError as exc:
            raise RemoteError(f"Ошибка соединения с {self.server_url}: {exc}") from exc

    def _json(
        self,
        method: str,
        path: str,
        payload: dict[str, Any] | None = None,
        *,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        data = None
        headers: dict[str, str] = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        with self._request(method, path, data=data, headers=headers, timeout=timeout) as resp:
            raw = resp.read()
        try:
            result = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise RemoteError(f"Некорректный ответ сервера очереди: {raw[:200]!r}") from exc
        if not isinstance(result, dict):
            raise RemoteError("Некорректный формат ответа сервера очереди")
        return result

    def status(self) -> dict[str, Any]:
        return self._json("GET", "/api/admin/status", timeout=20)

    def create_job(self, settings: RenderSettings, title: str) -> str:
        payload = {
            "source_type": "file",
            "title": title,
            "settings": settings_payload(settings),
        }
        result = self._json("POST", "/api/jobs", payload, timeout=30)
        job_id = result.get("job_id")
        if not job_id:
            raise RemoteError("Сервер очереди не вернул job_id")
        return str(job_id)

    def upload_input(
        self,
        job_id: str,
        file_path: Path,
        *,
        filename: str | None = None,
        timeout: float = 600.0,
    ) -> None:
        data = file_path.read_bytes()
        name = filename or file_path.name
        headers = {
            "X-Filename": name,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
        }
        with self._request(
            "PUT",
            f"/api/jobs/{job_id}/input",
            data=data,
            headers=headers,
            timeout=timeout,
        ) as resp:
            resp.read()

    def get_job(self, job_id: str) -> dict[str, Any]:
        return self._json("GET", f"/api/jobs/{job_id}", timeout=30)

    def download_result(
        self,
        job_id: str,
        kind: str,
        dest: Path,
        *,
        timeout: float = 600.0,
    ) -> Path:
        if kind not in {"minus", "vocals", "instrumental"}:
            raise ValueError(f"Неизвестный тип результата: {kind}")
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_suffix(dest.suffix + ".part")
        with self._request(
            "GET",
            f"/api/jobs/{job_id}/result/{kind}",
            timeout=timeout,
        ) as resp:
            with tmp.open("wb") as fh:
                while True:
                    chunk = resp.read(1024 * 512)
                    if not chunk:
                        break
                    fh.write(chunk)
        tmp.replace(dest)
        return dest

    def cancel_job(self, job_id: str) -> dict[str, Any]:
        return self._json("POST", f"/api/jobs/{job_id}/cancel", {}, timeout=20)


def settings_payload(settings: RenderSettings) -> dict[str, Any]:
    """Сериализует настройки для Colab-воркера (без токенов и локальных путей)."""
    effective = resolve_settings(settings)
    models = [MODEL_ALIASES.get(m, m) for m in effective.model]
    return {
        "profile": effective.profile,
        "model": models,
        "ensemble_preset": effective.ensemble_preset,
        "ensemble_algorithm": effective.ensemble_algorithm,
        "overlap": effective.overlap,
        "segment_size": effective.segment_size,
        "batch_size": effective.batch_size,
        "pitch_shift": effective.pitch_shift,
        "precision": effective.precision,
        "torch_compile": effective.torch_compile,
        "chunk_duration": effective.chunk_duration,
        "normalization": effective.normalization,
        "amplification": effective.amplification,
        "invert_spect": effective.invert_spect,
        "vocal_bleed": effective.vocal_bleed,
        "gain_db": effective.gain_db,
        "bitrate": effective.bitrate,
        "format": "mp3",
    }
