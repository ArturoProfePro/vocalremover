#!/usr/bin/env python3
"""Одноразовый вход в Google для Colab и сохранение storage_state.json.

Запускается как обычный браузер (Brave/Chromium) через CDP, а не через
Playwright-запуск с automation-флагами — иначе Google показывает
«This browser or app may not be secure».

    python remote/colab_login.py --storage-state remote/google_storage.json

Откроется отдельное окно браузера с новым профилем. Войдите в ОТДЕЛЬНЫЙ
Google-аккаунт только для Colab, пройдите 2FA/капчу руками. После входа скрипт
сохранит cookies/localStorage и закроет окно.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path


def find_browser() -> str:
    env = os.environ.get("VR_CHROMIUM_EXECUTABLE")
    if env and Path(env).exists():
        return env
    for candidate in (
        "/opt/brave-bin/brave",
        "/usr/bin/brave",
        "/usr/bin/brave-browser",
        "/usr/bin/chromium",
        "/usr/bin/google-chrome",
        shutil.which("brave-browser") or "",
        shutil.which("brave") or "",
        shutil.which("chromium") or "",
    ):
        if candidate and Path(candidate).exists():
            return candidate
    raise SystemExit("Не найден Brave/Chromium. Укажите --executable-path.")


def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_cdp(port: int, proc: subprocess.Popen, timeout: float = 25.0) -> bool:
    deadline = time.time() + timeout
    url = f"http://127.0.0.1:{port}/json/version"
    while time.time() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(0.5)
    return False


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--storage-state", default="remote/google_storage.json")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--executable-path", default="")
    parser.add_argument("--url", default="https://colab.research.google.com/?hl=en")
    parser.add_argument("--profile-dir", default="")
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except Exception as exc:
        raise SystemExit(f"Нужен playwright: pip install playwright ({exc})")

    exe = args.executable_path or find_browser()
    state_path = Path(args.storage_state).expanduser().resolve()
    state_path.parent.mkdir(parents=True, exist_ok=True)
    if args.profile_dir:
        profile_dir = Path(args.profile_dir).expanduser()
        profile_dir.mkdir(parents=True, exist_ok=True)
    else:
        profile_dir = Path.home() / ".cache" / "vocalremover" / "login_browser_profile"
        profile_dir.mkdir(parents=True, exist_ok=True)

    port = free_port()
    cmd = [
        exe,
        f"--user-data-dir={profile_dir}",
        f"--remote-debugging-port={port}",
        "--remote-debugging-address=127.0.0.1",
        "--remote-allow-origins=*",
        "--no-first-run",
        "--no-default-browser-check",
        "--password-store=basic",
        "--disable-sync",
        "--window-size=1440,950",
        args.url,
    ]
    print(f"Запускаю обычный браузер: {exe}", flush=True)
    proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if not wait_cdp(port, proc):
        proc.terminate()
        raise SystemExit("Браузер не открыл CDP-порт (возможно, не стартовал)")

    saved = False
    try:
        with sync_playwright() as p:
            browser = p.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
            context = browser.contexts[0] if browser.contexts else browser.new_context()
            page = context.pages[0] if context.pages else context.new_page()
            try:
                if "accounts.google.com" not in (page.url or ""):
                    page.goto(args.url, wait_until="domcontentloaded", timeout=90000)
            except Exception:
                pass
            print("Открыто окно браузера. Войдите в ОТДЕЛЬНЫЙ Google-аккаунт для Colab.", flush=True)
            print("Ожидание входа (до %d сек)…" % args.timeout, flush=True)

            deadline = time.time() + args.timeout
            while time.time() < deadline:
                if proc.poll() is not None:
                    print("Окно браузера закрыто до сохранения сессии.", file=sys.stderr)
                    break
                try:
                    if page.is_closed():
                        print("Вкладка закрыта до сохранения сессии.", file=sys.stderr)
                        break
                    cookies = context.cookies()
                    authed = any(
                        c.get("name") in {"SID", "__Secure-1PSID", "SAPISID"}
                        and ("google.com" in (c.get("domain") or ""))
                        for c in cookies
                    )
                    url = page.url or ""
                    if authed and "accounts.google.com" not in url and "consent.google.com" not in url:
                        try:
                            page.wait_for_load_state("domcontentloaded", timeout=15000)
                        except Exception:
                            pass
                        page.wait_for_timeout(2500)
                        url = page.url or ""
                        if "accounts.google.com" in url or "consent.google.com" in url:
                            page.wait_for_timeout(1500)
                            continue
                        body = ""
                        try:
                            body = page.locator("body").inner_text(timeout=3000)[:2000].lower()
                        except Exception:
                            pass
                        if "couldn't sign you in" in body or "не удалось выполнить вход" in body:
                            print("Google отклонил вход в браузер — попробуйте ещё раз в этом же окне.", file=sys.stderr)
                            page.wait_for_timeout(1500)
                            continue
                        tmp = state_path.with_suffix(".tmp")
                        context.storage_state(path=str(tmp))
                        tmp.replace(state_path)
                        try:
                            os.chmod(state_path, 0o600)
                        except Exception:
                            pass
                        print(f"SESSION_SAVED {state_path}", flush=True)
                        saved = True
                        break
                except Exception:
                    pass
                time.sleep(1.0)
            try:
                browser.close()
            except Exception:
                pass
    finally:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    if not saved:
        print("Сессия не сохранена.", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
