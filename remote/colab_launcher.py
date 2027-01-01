#!/usr/bin/env python3
"""On-demand запуск Colab-рантайма через Playwright для очереди vocalremover.

Работает на VPS рядом с queue_server.py:
  * видит задачу в очереди -> открывает Colab под сохранённой Google-сессией,
    загружает сгенерированный ноутбук с colab_worker.py, выбирает GPU и жмёт Run all;
  * ждёт, пока Colab-воркер заберёт и обработает задачи;
  * когда очередь пуста и воркер отключился (или по таймауту) нажимает
    Runtime -> Disconnect and delete runtime и закрывает браузер.

Требует: pip install playwright && playwright install chromium
Сессия Google: JSON storage_state, полученный remote/colab_login.py.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("vocalremover.launcher")

DEFAULT_CONFIG: dict[str, Any] = {
    "storage_state": "/data/google_storage.json",
    "gpu_type": "T4",
    "headless": True,
    "poll_interval": 5.0,
    "disconnect_grace_seconds": 15.0,
    "idle_disconnect_seconds": 150.0,
    "max_runtime_seconds": 1800.0,
    "launch_timeout_seconds": 360.0,
    "notebook_url": "",
    "screenshots_dir": "/data/logs",
    "worker_script": "/app/colab_worker.py",
    "colab_url": "https://colab.research.google.com/notebooks/empty.ipynb?hl=en",
    "locale": "en-US",
    "timezone": "UTC",
    "public_url": "",
    "public_url_file": "/data/public_url",
}


class LoginRequiredError(RuntimeError):
    """Google-сессия отсутствует/истекла — нужен повторный colab_login.py."""


def _load_config(path: str | Path | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_CONFIG)
    cfg_path = Path(path or os.environ.get("VR_LAUNCHER_CONFIG", "/app/config.json"))
    if cfg_path.is_file():
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                cfg.update(data)
        except Exception as exc:
            log.warning("Не удалось прочитать %s: %s", cfg_path, exc)
    for env_key, cfg_key in (
        ("VR_STORAGE_STATE", "storage_state"),
        ("VR_PUBLIC_URL_FILE", "public_url_file"),
        ("VR_WORKER_SCRIPT", "worker_script"),
        ("VR_SCREENSHOTS_DIR", "screenshots_dir"),
    ):
        if os.environ.get(env_key):
            cfg[cfg_key] = os.environ[env_key]
    if os.environ.get("VR_PUBLIC_URL"):
        cfg["public_url"] = os.environ["VR_PUBLIC_URL"]
    if os.environ.get("VR_GPU_TYPE"):
        cfg["gpu_type"] = os.environ["VR_GPU_TYPE"]
    return cfg


class ColabLauncher:
    def __init__(
        self,
        cfg: dict[str, Any],
        *,
        server_url: str,
        admin_token: str,
        worker_token: str,
    ) -> None:
        self.cfg = cfg
        self.server_url = server_url.rstrip("/")
        self.admin_token = admin_token
        self.worker_token = worker_token
        self.screenshots_dir = Path(str(cfg.get("screenshots_dir") or "/data/logs"))
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)
        self._last_hb_error = 0.0
        self._hb_lock = threading.Lock()
        self._hb_phase = "idle"
        self._hb_active = False
        self._hb_message = "Ожидаю задачи"
        self._hb_stop = threading.Event()
        self._hb_thread = threading.Thread(target=self._hb_loop, daemon=True, name="launcher-heartbeat")
        self._hb_thread.start()
        self._diag_last: set[str] = set()
        self._diag_at = 0.0

    def diagnose_session(self, session: "Session") -> None:
        """Снимает полезные строки из вывода Colab (для отладки воркера)."""
        now = time.time()
        if now - self._diag_at < 8.0:
            return
        self._diag_at = now
        try:
            # прокручиваем все прокручиваемые контейнеры вниз, чтобы Colab отрендерил output ячейки
            session.page.evaluate(
                """() => {
                    for (const el of document.querySelectorAll('*')) {
                        try {
                            if (el.scrollHeight > el.clientHeight + 200) el.scrollTop = el.scrollHeight;
                        } catch (e) {}
                    }
                    try { window.scrollTo(0, document.documentElement.scrollHeight); } catch (e) {}
                }"""
            )
            session.page.wait_for_timeout(400)
            body = session.page.locator("body").inner_text(timeout=3000)
        except Exception:
            return
        interesting: list[str] = []
        for raw in body.splitlines():
            line = raw.strip()
            if not line:
                continue
            if (
                line.startswith("[worker colab_")
                or line.startswith("vocalremover worker env ready")
                or "Traceback (most recent call last)" in line
                or "ModuleNotFoundError" in line
                or "Successfully installed" in line
                or line.startswith("ERROR:")
                or line.startswith("RuntimeError:")
                or line.startswith("Exception:")
            ):
                if line not in self._diag_last:
                    self._diag_last.add(line)
                    interesting.append(line)
        if interesting:
            log.info("Colab output: %s", " || ".join(interesting[-8:])[:1800])
        try:
            session.page.screenshot(path=str(self.screenshots_dir / "latest_waiting.png"))
        except Exception:
            pass

    # ---------- queue API ----------

    def _api(self, method: str, path: str, payload: dict[str, Any] | None = None, timeout: float = 20.0) -> dict[str, Any]:
        data = None
        headers = {"X-Admin-Token": self.admin_token, "Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        req = urllib.request.Request(f"{self.server_url}{path}", data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
            return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"HTTP {exc.code} {path}: {body[:300]}") from exc
        except Exception as exc:
            raise RuntimeError(f"Очередь недоступна ({self.server_url}{path}): {exc}") from exc

    def status(self) -> dict[str, Any]:
        return self._api("GET", "/api/admin/status")

    def heartbeat(self, phase: str, session_active: bool, message: str = "") -> None:
        try:
            self._api(
                "POST",
                "/api/admin/launcher_heartbeat",
                {"phase": phase, "session_active": session_active, "message": message[:500]},
                timeout=8.0,
            )
        except Exception as exc:  # noqa: BLE001
            now = time.time()
            if now - self._last_hb_error > 30:
                self._last_hb_error = now
                log.warning("heartbeat failed: %s", exc)

    def _hb_loop(self) -> None:
        while not self._hb_stop.wait(4.0):
            with self._hb_lock:
                phase, active, message = self._hb_phase, self._hb_active, self._hb_message
            self.heartbeat(phase, active, message)

    def set_phase(self, phase: str, active: bool, message: str = "") -> None:
        with self._hb_lock:
            self._hb_phase = phase
            self._hb_active = active
            self._hb_message = message
        self.heartbeat(phase, active, message)

    # ---------- notebook generation ----------

    def _public_url(self) -> str:
        static = str(self.cfg.get("public_url") or "").strip()
        if static.startswith(("http://", "https://")):
            return static.rstrip("/")
        path = Path(str(self.cfg.get("public_url_file") or "/data/public_url"))
        if path.is_file():
            try:
                lines = path.read_text(encoding="utf-8").strip().splitlines()
            except Exception:
                lines = []
            for line in lines:
                line = line.strip()
                if line.startswith(("http://", "https://")):
                    return line.rstrip("/")
        raise RuntimeError(f"Публичный URL туннеля ещё не готов ({path})")

    def _generate_notebook(self, public_url: str, idle_timeout: int) -> Path:
        script_path = Path(str(self.cfg.get("worker_script") or "/app/colab_worker.py"))
        if not script_path.is_file():
            raise RuntimeError(f"Не найден colab_worker.py: {script_path}")
        worker_source = script_path.read_text(encoding="utf-8")
        env_cell = (
            "import os\n"
            f"os.environ['VR_SERVER_URL'] = {json.dumps(public_url)}\n"
            f"os.environ['VR_WORKER_TOKEN'] = {json.dumps(self.worker_token)}\n"
            f"os.environ['VR_WORKER_IDLE_TIMEOUT'] = {json.dumps(str(idle_timeout))}\n"
            "print('vocalremover worker env ready')\n"
        )

        def cell_source(text: str) -> list[str]:
            lines = text.splitlines(keepends=True)
            return lines if lines else [""]

        nb = {
            "nbformat": 4,
            "nbformat_minor": 0,
            "metadata": {
                "colab": {"provenance": [], "toc_visible": False},
                "kernelspec": {"name": "python3", "display_name": "Python 3"},
                "language_info": {"name": "python"},
            },
            "cells": [
                {
                    "cell_type": "code",
                    "metadata": {},
                    "execution_count": None,
                    "outputs": [],
                    "source": cell_source(env_cell),
                },
                {
                    "cell_type": "code",
                    "metadata": {},
                    "execution_count": None,
                    "outputs": [],
                    "source": cell_source(worker_source),
                },
            ],
        }
        path = self.screenshots_dir / f"colab_worker_{int(time.time())}.ipynb"
        path.write_text(json.dumps(nb, ensure_ascii=False), encoding="utf-8")
        return path

    def _screenshot(self, page: Any, name: str) -> None:
        try:
            ts = time.strftime("%Y%m%d_%H%M%S")
            path = self.screenshots_dir / f"{ts}_{name}.png"
            page.screenshot(path=str(path), full_page=False)
            log.info("Скриншот: %s", path)
        except Exception:
            pass

    # ---------- Colab UI helpers ----------

    def _is_login_page(self, page: Any) -> bool:
        try:
            url = page.url or ""
        except Exception:
            return True
        if "accounts.google.com" in url or "consent.google.com" in url or "/ServiceLogin" in url:
            return True
        try:
            body = page.locator("body").inner_text(timeout=3000)[:4000]
        except Exception:
            body = ""
        low = body.lower()
        if "sign in to continue" in low or "войдите, чтобы продолжить" in low:
            return True
        return False

    @staticmethod
    def _visible_button(page: Any, pattern: str) -> Any:
        regex = re.compile(pattern, re.I)
        return page.get_by_role("button", name=regex).filter(visible=True).first

    def _open_menu_item(self, page: Any, menu_pattern: str, item_pattern: str, timeout: float = 7000) -> bool:
        try:
            self._visible_button(page, f"^(?:{menu_pattern})$").click(timeout=timeout)
        except Exception:
            try:
                self._visible_button(page, menu_pattern).click(timeout=timeout)
            except Exception:
                return False
        page.wait_for_timeout(350)
        try:
            item = (
                page.locator('[role="menuitem"]')
                .filter(visible=True)
                .filter(has_text=re.compile(item_pattern, re.I))
                .first
            )
            item.click(timeout=timeout)
            return True
        except Exception:
            return False

    def _dismiss_run_anyway(self, page: Any) -> None:
        try:
            btn = (
                page.get_by_role("button", name=re.compile(r"Run anyway|Выполнить в любом случае", re.I))
                .filter(visible=True)
                .first
            )
            if btn.count() > 0 and btn.is_visible():
                btn.click(timeout=3000)
                page.wait_for_timeout(800)
        except Exception:
            pass

    def _open_notebook(self, page: Any, context: Any, nb_path: Path) -> Any:
        notebook_url = str(self.cfg.get("notebook_url") or "").strip()
        if notebook_url:
            log.info("Открываю ноутбук по NOTEBOOK_URL: %s", notebook_url)
            page.goto(notebook_url, wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(3000)
            if self._is_login_page(page):
                self._screenshot(page, "login_required")
                raise LoginRequiredError("Google-сессия отсутствует или истекла")
            self._dismiss_run_anyway(page)
            return page

        url = str(self.cfg.get("colab_url") or "https://colab.research.google.com/notebooks/empty.ipynb?hl=en")
        log.info("Открываю Colab: %s", url)
        page.goto(url, wait_until="domcontentloaded", timeout=90000)
        page.wait_for_timeout(3500)
        if self._is_login_page(page):
            self._screenshot(page, "login_required")
            raise LoginRequiredError(
                "Colab просит вход в Google. Сохранённая сессия отсутствует/устарела."
            )
        try:
            self._visible_button(page, r"^File$|^Файл$").wait_for(state="visible", timeout=10000)
        except Exception:
            # корневая страница Colab иногда открывает лендинг без меню — идём на пустой ноутбук
            try:
                if "empty.ipynb" not in (page.url or ""):
                    page.goto(
                        "https://colab.research.google.com/notebooks/empty.ipynb?hl=en",
                        wait_until="domcontentloaded",
                        timeout=90000,
                    )
                    page.wait_for_timeout(3000)
                    if self._is_login_page(page):
                        self._screenshot(page, "login_required")
                        raise LoginRequiredError("Colab просит вход в Google")
                    self._visible_button(page, r"^File$|^Файл$").wait_for(state="visible", timeout=30000)
                else:
                    raise RuntimeError("no File button")
            except LoginRequiredError:
                raise
            except Exception:
                self._screenshot(page, "no_colab_ui")
                raise RuntimeError("Не дождался интерфейса Colab после открытия страницы")

        log.info("Загружаю сгенерированный ноутбук в Colab…")
        if not self._open_menu_item(page, r"File|Файл", r"Upload notebook|Загрузить блокнот"):
            self._screenshot(page, "upload_menu_failed")
            raise RuntimeError("Не нашёл пункт File -> Upload notebook")
        page.wait_for_timeout(800)
        try:
            file_input = page.locator('input[type="file"]').first
            file_input.wait_for(state="attached", timeout=8000)
            file_input.set_input_files(str(nb_path))
        except Exception as exc:  # noqa: BLE001
            self._screenshot(page, "upload_failed")
            raise RuntimeError(f"Не удалось передать .ipynb в Colab: {exc}") from exc

        # после загрузки Colab уходит на /drive/<id>; заголовок становится <файл> - Colab
        try:
            page.wait_for_url(re.compile(r"/drive/"), timeout=45000)
        except Exception:
            # иногда URL остаётся /notebooks/..., проверяем заголовок
            try:
                page.wait_for_function(
                    "() => !document.title.toLowerCase().startsWith('scratchpad')",
                    timeout=15000,
                )
            except Exception:
                pass
        page.wait_for_timeout(2500)
        title = ""
        try:
            title = page.title()
        except Exception:
            pass
        log.info("Ноутбук открыт: %s (%s)", title, page.url)
        if self._is_login_page(page):
            self._screenshot(page, "login_required_after_upload")
            raise LoginRequiredError("Google-сессия истекла после загрузки ноутбука")
        if "scratchpad" in title.lower():
            self._screenshot(page, "upload_not_detected")
            raise RuntimeError("Ноутбук не загрузился: открыт пустой scratchpad")
        self._dismiss_run_anyway(page)
        return page

    def _select_gpu_radio(self, page: Any, gpu_type: str) -> bool:
        patterns = [
            rf"^{re.escape(gpu_type)}\s*GPU$",
            rf"^{re.escape(gpu_type)}$",
            rf"{re.escape(gpu_type)}",
        ]
        for pat in patterns:
            try:
                radios = page.get_by_role("radio", name=re.compile(pat, re.I)).filter(visible=True)
                if radios.count() > 0:
                    radio = radios.first
                    try:
                        radio.check(timeout=4000)
                    except Exception:
                        radio.click(timeout=4000)
                    page.wait_for_timeout(400)
                    return True
            except Exception:
                continue
        # fallback: клик по подписи
        try:
            lbl = page.get_by_text(re.compile(rf"^{re.escape(gpu_type)}\s*GPU$", re.I)).filter(visible=True).first
            lbl.click(timeout=3000)
            return True
        except Exception:
            return False

    def _ensure_gpu_runtime(self, page: Any) -> None:
        gpu_type = str(self.cfg.get("gpu_type") or "T4")
        log.info("Выбираю GPU-рантайм (%s)…", gpu_type)
        if not self._open_menu_item(page, r"Runtime|Среда выполнения", r"Change runtime type|Изменить тип среды"):
            self._screenshot(page, "runtime_menu_failed")
            raise RuntimeError("Не нашёл Runtime -> Change runtime type")
        page.wait_for_timeout(1200)
        if not self._select_gpu_radio(page, gpu_type):
            self._screenshot(page, "gpu_select_failed")
            raise RuntimeError(f"Не нашёл переключатель GPU {gpu_type} в окне Change runtime type")
        page.wait_for_timeout(500)
        saved = False
        try:
            dlg = page.locator("md-dialog").filter(visible=True).first
            btn = dlg.locator("md-filled-button, md-text-button, button").filter(visible=True).filter(
                has_text=re.compile(r"^\s*Save\s*$|^\s*Сохранить\s*$", re.I)
            )
            if btn.count() > 0:
                btn.first.click(timeout=5000)
                saved = True
            else:
                save_text = dlg.get_by_text(re.compile(r"^\s*Save\s*$|^\s*Сохранить\s*$", re.I)).filter(visible=True)
                if save_text.count() > 0:
                    save_text.first.click(timeout=5000)
                    saved = True
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось нажать Save в диалоге GPU: %s", exc)
        if not saved:
            self._screenshot(page, "gpu_save_failed")
            raise RuntimeError("Не удалось сохранить выбор GPU в Colab")
        page.wait_for_timeout(1200)
        try:
            if page.locator("md-dialog").filter(visible=True).count() > 0:
                page.screenshot(path=str(self.screenshots_dir / f"{int(time.time())}_gpu_dialog_still_open.png"))
                log.warning("Диалог Change runtime type всё ещё открыт после Save")
        except Exception:
            pass
        log.info("GPU-рантайм выбран: %s", gpu_type)

    def _run_all(self, page: Any) -> None:
        log.info("Нажимаю Run all…")
        self._dismiss_run_anyway(page)
        ok = False
        # 1) кнопка на панели инструментов ("Run all cells in notebook")
        try:
            btn = (
                page.get_by_role("button", name=re.compile(r"Run all cells in notebook", re.I))
                .filter(visible=True)
                .first
            )
            if btn.count() > 0:
                btn.click(timeout=5000)
                ok = True
                log.info("Run all через кнопку панели")
        except Exception as exc:  # noqa: BLE001
            log.debug("toolbar Run all не сработал: %s", exc)
        # 2) меню Runtime -> Run all (видимый пункт)
        if not ok:
            try:
                self._visible_button(page, r"^(?:Runtime|Среда выполнения)$").click(timeout=5000)
                page.wait_for_timeout(400)
                item = (
                    page.locator('[role="menuitem"]')
                    .filter(visible=True)
                    .filter(has_text=re.compile(r"Run all", re.I))
                    .first
                )
                if item.count() > 0:
                    item.click(timeout=5000)
                    ok = True
                    log.info("Run all через меню Runtime")
            except Exception as exc:  # noqa: BLE001
                log.debug("menu Run all не сработал: %s", exc)
        # 3) горячая клавиша
        if not ok:
            try:
                page.keyboard.press("Control+F9")
                ok = True
                log.info("Run all через Ctrl+F9")
            except Exception:
                ok = False
        if not ok:
            self._screenshot(page, "run_all_failed")
            raise RuntimeError("Не удалось нажать Run all")
        page.wait_for_timeout(4000)
        self._dismiss_run_anyway(page)
        try:
            page.screenshot(path=str(self.screenshots_dir / "latest_after_run_all.png"))
        except Exception:
            pass

    def _confirm_runtime_dialog(self, page: Any) -> bool:
        try:
            dialogs = page.locator("md-dialog").filter(visible=True)
            if dialogs.count() == 0:
                return False
            dlg = dialogs.last
            try:
                text = dlg.inner_text(timeout=1500)[:400].replace("\n", " ")
            except Exception:
                text = ""
            log.info("Диалог подтверждения: %s", text)
            for pattern in (
                r"^\s*Delete\s*$",
                r"^\s*Yes\s*$",
                r"^\s*Disconnect",
                r"^\s*OK\s*$",
                r"^\s*Удалить\s*$",
                r"^\s*Да\s*$",
            ):
                btn = dlg.locator("md-filled-button, md-text-button, button, [role=button]").filter(
                    visible=True
                ).filter(has_text=re.compile(pattern, re.I))
                if btn.count() > 0:
                    btn.first.click(timeout=4000)
                    page.wait_for_timeout(1200)
                    return True
            # если подписи нет — жмём основную filled-кнопку
            filled = dlg.locator("md-filled-button").filter(visible=True)
            if filled.count() > 0:
                filled.first.click(timeout=4000)
                page.wait_for_timeout(1200)
                return True
        except Exception as exc:  # noqa: BLE001
            log.debug("dialog confirm failed: %s", exc)
        return False

    def _disconnect_runtime(self, page: Any) -> bool:
        if page is None:
            return False
        try:
            if page.is_closed():
                return False
        except Exception:
            return False
        for attempt in range(2):
            try:
                log.info("Отключаю Colab-рантайм (попытка %d)…", attempt + 1)
                ok = self._open_menu_item(
                    page,
                    r"Runtime|Среда выполнения",
                    r"Disconnect and delete runtime|Отключить и удалить среду выполнения",
                    timeout=7000,
                )
                if not ok:
                    page.wait_for_timeout(500)
                    continue
                page.wait_for_timeout(900)
                self._confirm_runtime_dialog(page)
                page.wait_for_timeout(1400)
                self._screenshot(page, "after_disconnect")
                log.info("Команда Disconnect and delete runtime отправлена")
                return True
            except Exception as exc:  # noqa: BLE001
                log.warning("disconnect attempt %d failed: %s", attempt + 1, exc)
            page.wait_for_timeout(1200)
        self._screenshot(page, "disconnect_failed")
        log.error("Не удалось нажать Disconnect and delete runtime — рантайм может остаться активным!")
        return False

    # ---------- session lifecycle ----------

    def start_session(self) -> "Session":
        from playwright.sync_api import sync_playwright

        state_path = Path(str(self.cfg.get("storage_state") or "/data/google_storage.json"))
        if not state_path.is_file() or state_path.stat().st_size < 50:
            raise LoginRequiredError(
                f"Нет сохранённой Google-сессии ({state_path}). "
                "Запустите remote/colab_login.py и скопируйте storage_state.json на VPS."
            )
        public_url = self._public_url()
        idle_timeout = int(os.environ.get("VR_WORKER_IDLE_TIMEOUT", "90"))
        nb_path = self._generate_notebook(public_url, idle_timeout)
        log.info("Ноутбук для Colab: %s (публичный URL: %s)", nb_path, public_url)

        self.set_phase("opening_notebook", True, "Открываю Colab под сохранённой сессией")
        pw = None
        browser = None
        context = None
        page = None
        try:
            pw = sync_playwright().start()
            headless = bool(self.cfg.get("headless", True))
            browser = pw.chromium.launch(
                headless=headless,
                args=[
                    "--no-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-blink-features=AutomationControlled",
                    "--disable-background-timer-throttling",
                    "--disable-backgrounding-occluded-windows",
                    "--disable-renderer-backgrounding",
                ],
            )
            version = "130"
            try:
                version = str(browser.version).split(".")[0]
            except Exception:
                pass
            ua = (
                f"Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
                f"Chrome/{version}.0.0.0 Safari/537.36"
            )
            context = browser.new_context(
                storage_state=str(state_path),
                user_agent=ua,
                locale=str(self.cfg.get("locale") or "en-US"),
                timezone_id=str(self.cfg.get("timezone") or "UTC"),
                viewport={"width": 1440, "height": 1000},
                accept_downloads=True,
            )
            page = context.new_page()
            page.set_default_timeout(20000)
            page = self._open_notebook(page, context, nb_path)
            self.set_phase("selecting_gpu", True, "Выбираю GPU в настройках Colab")
            self._ensure_gpu_runtime(page)
            self.set_phase("running_notebook", True, "Запускаю ноутбук в Colab (Run all)")
            self._run_all(page)
            session = Session(
                pw=pw,
                browser=browser,
                context=context,
                page=page,
                started_at=time.time(),
                notebook_path=nb_path,
                state_path=state_path,
            )
            return session
        except Exception:
            try:
                if page is not None:
                    self._screenshot(page, "start_session_error")
            except Exception:
                pass
            try:
                if context is not None:
                    context.close()
            except Exception:
                pass
            try:
                if browser is not None:
                    browser.close()
            except Exception:
                pass
            try:
                if pw is not None:
                    pw.stop()
            except Exception:
                pass
            raise

    def save_storage_state(self, session: "Session") -> None:
        try:
            tmp = session.state_path.with_suffix(".tmp")
            session.context.storage_state(path=str(tmp))
            tmp.replace(session.state_path)
        except Exception as exc:  # noqa: BLE001
            log.warning("Не удалось сохранить Google storage_state: %s", exc)

    def stop_session(self, session: "Session", reason: str, *, disconnect: bool = True) -> None:
        log.info("Останавливаю сессию Colab (%s)", reason)
        try:
            if disconnect and session.page is not None:
                self._disconnect_runtime(session.page)
            self.save_storage_state(session)
        except Exception:
            log.exception("Ошибка при остановке сессии Colab")
        finally:
            for obj, method in (
                (session.context, "close"),
                (session.browser, "close"),
            ):
                try:
                    getattr(obj, method)()
                except Exception:
                    pass
            try:
                session.pw.stop()
            except Exception:
                pass
            try:
                if session.notebook_path is not None:
                    session.notebook_path.unlink(missing_ok=True)
            except Exception:
                pass


@dataclass
class Session:
    pw: Any
    browser: Any
    context: Any
    page: Any
    started_at: float
    notebook_path: Path | None
    state_path: Path


# ---------- основной цикл ----------

def run_loop(launcher: ColabLauncher, cfg: dict[str, Any]) -> None:
    poll = float(cfg.get("poll_interval") or 5.0)
    grace = float(cfg.get("disconnect_grace_seconds") or 15.0)
    idle_force = float(cfg.get("idle_disconnect_seconds") or 150.0)
    launch_timeout = float(cfg.get("launch_timeout_seconds") or 360.0)
    max_runtime = float(cfg.get("max_runtime_seconds") or 1800.0)

    session: Session | None = None
    empty_since: float | None = None
    no_worker_since: float | None = None
    launch_not_before = 0.0
    last_launch_error_phase = ""
    last_launch_error_msg = ""

    while True:
        try:
            status = launcher.status()
        except Exception as exc:  # noqa: BLE001
            log.warning("Не могу получить статус очереди: %s", exc)
            launcher.set_phase("offline", False, f"очередь недоступна: {exc}")
            time.sleep(poll)
            continue

        now = time.time()
        pending = int(status.get("pending") or 0)
        running = int(status.get("running") or 0)
        worker_online = bool(status.get("worker_online"))

        if session is None:
            if pending > 0 and now >= launch_not_before:
                log.info("В очереди %d задач(и) — запускаю Colab-рантайм…", pending)
                try:
                    session = launcher.start_session()
                    empty_since = None
                    no_worker_since = None
                    last_launch_error_phase = ""
                    last_launch_error_msg = ""
                    log.info("Colab-сессия запущена; жду регистрации воркера")
                    launcher.set_phase("launching", True, "Рантайм запускается, жду воркер")
                except LoginRequiredError as exc:
                    launch_not_before = now + 60.0
                    last_launch_error_phase = "login_required"
                    last_launch_error_msg = str(exc)
                    log.error("Нужна Google-авторизация: %s", exc)
                    launcher.set_phase("login_required", False, str(exc))
                except Exception as exc:  # noqa: BLE001
                    launch_not_before = now + 15.0
                    last_launch_error_phase = "error"
                    last_launch_error_msg = f"{type(exc).__name__}: {exc}"
                    log.exception("Не удалось запустить Colab-сессию")
                    launcher.set_phase("error", False, last_launch_error_msg)
            else:
                if last_launch_error_phase:
                    launcher.set_phase(last_launch_error_phase, False, last_launch_error_msg)
                else:
                    launcher.set_phase("idle", False, "Ожидаю задачи")
            time.sleep(poll)
            continue

        # есть активная сессия
        try:
            if session.page.is_closed():
                log.warning("Страница Colab неожиданно закрылась — сбрасываю сессию")
                launcher.stop_session(session, "browser page closed", disconnect=False)
                session = None
                launch_not_before = time.time() + 5.0
                time.sleep(poll)
                continue
        except Exception:
            pass

        if pending == 0 and running == 0:
            if empty_since is None:
                empty_since = now
            no_worker_since = None
        else:
            empty_since = None

        if pending > 0 and running == 0 and not worker_online:
            if no_worker_since is None:
                no_worker_since = now
        else:
            no_worker_since = None

        if worker_online:
            launcher.set_phase(
                "running",
                True,
                f"Colab-воркер онлайн; в очереди {pending}, выполняется {running}",
            )
        else:
            launcher.set_phase(
                "launching",
                True,
                "Открываю ноутбук и запускаю воркер…",
            )
            launcher.diagnose_session(session)

        stop_reason: str | None = None
        if empty_since is not None:
            if not worker_online and now - empty_since >= grace:
                stop_reason = "очередь пуста, воркер завершился по idle-таймауту"
            elif now - empty_since >= idle_force:
                stop_reason = f"нет задач {idle_force:.0f}s"
        elif no_worker_since is not None and now - no_worker_since > launch_timeout:
            stop_reason = "воркер не появился или не забирает задачи"
        elif running == 0 and now - session.started_at > max_runtime:
            stop_reason = f"сессия длится больше {max_runtime:.0f}s"

        if stop_reason:
            log.info("Останавливаю Colab: %s", stop_reason)
            launcher.set_phase("disconnecting", True, f"Закрываю рантайм: {stop_reason}")
            try:
                launcher.stop_session(session, stop_reason, disconnect=True)
            finally:
                session = None
                empty_since = None
                no_worker_since = None
                if pending > 0:
                    launch_not_before = time.time() + 10.0
            time.sleep(poll)
            continue

        time.sleep(poll)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Playwright-лаунчер on-demand Colab для vocalremover")
    parser.add_argument("--config", default=None, help="путь к config.json")
    parser.add_argument("--server-url", default=os.environ.get("VR_SERVER_URL", "http://127.0.0.1:8791"))
    parser.add_argument("--admin-token", default=os.environ.get("VR_ADMIN_TOKEN", ""))
    parser.add_argument("--worker-token", default=os.environ.get("VR_WORKER_TOKEN", ""))
    parser.add_argument("--check-login", action="store_true", help="проверить Google-сессию и выйти")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, os.environ.get("VR_LOG_LEVEL", "INFO").upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    cfg = _load_config(args.config)
    if not args.admin_token or not args.worker_token:
        raise SystemExit("Нужны VR_ADMIN_TOKEN и VR_WORKER_TOKEN")
    launcher = ColabLauncher(
        cfg,
        server_url=args.server_url,
        admin_token=args.admin_token,
        worker_token=args.worker_token,
    )

    if args.check_login:
        try:
            from playwright.sync_api import sync_playwright
        except Exception as exc:
            raise SystemExit(f"playwright не установлен: {exc}")
        state_path = Path(str(cfg.get("storage_state") or "/data/google_storage.json"))
        if not state_path.is_file():
            raise SystemExit(f"Нет storage_state: {state_path}")
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-dev-shm-usage"])
            context = browser.new_context(storage_state=str(state_path), locale="en-US")
            page = context.new_page()
            page.goto(str(cfg.get("colab_url") or "https://colab.research.google.com/notebooks/empty.ipynb?hl=en"),
                      wait_until="domcontentloaded", timeout=90000)
            page.wait_for_timeout(3000)
            if launcher._is_login_page(page):
                launcher._screenshot(page, "check_login_failed")
                print("NOT_LOGGED_IN")
                sys.exit(1)
            launcher._screenshot(page, "check_login_ok")
            print("LOGGED_IN")
            browser.close()
        return

    log.info("Launcher старт: server=%s gpu=%s headless=%s", args.server_url, cfg.get("gpu_type"), cfg.get("headless"))
    try:
        run_loop(launcher, cfg)
    except KeyboardInterrupt:
        log.info("Остановлен пользователем")


if __name__ == "__main__":
    main()
