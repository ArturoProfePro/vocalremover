"""Тесты авторизации Telegram Mini App (initData) в очереди Colab."""

from __future__ import annotations

import hashlib
import hmac
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path

REMOTE_DIR = Path(__file__).resolve().parents[1] / "remote"
if str(REMOTE_DIR) not in sys.path:
    sys.path.insert(0, str(REMOTE_DIR))

import queue_server as qs  # noqa: E402

BOT_TOKEN = "123456:TEST_BOT_TOKEN"
USER_ID = 1568156117


def make_init_data(
    bot_token: str = BOT_TOKEN,
    user_id: int = USER_ID,
    auth_date: int | None = None,
) -> str:
    data = {
        "auth_date": str(int(auth_date if auth_date is not None else time.time())),
        "query_id": "AAEtest",
        "user": json.dumps(
            {"id": user_id, "first_name": "Artur", "username": "artur"},
            separators=(",", ":"),
        ),
    }
    data_check_string = "\n".join(f"{k}={data[k]}" for k in sorted(data))
    secret_key = hmac.new(b"WebAppData", bot_token.encode(), hashlib.sha256).digest()
    digest = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    return urllib.parse.urlencode({**data, "hash": digest})


class TelegramInitDataTests(unittest.TestCase):
    def test_validate_signature_and_user(self) -> None:
        init_data = make_init_data()
        auth = qs.validate_telegram_init_data(init_data, BOT_TOKEN, {USER_ID})
        self.assertIsNotNone(auth)
        self.assertEqual(auth["user_id"], USER_ID)
        self.assertIsNone(qs.validate_telegram_init_data(init_data, BOT_TOKEN, {1}))
        self.assertIsNone(qs.validate_telegram_init_data(init_data, "999:OTHER", {USER_ID}))
        self.assertIsNone(qs.validate_telegram_init_data(init_data + "0", BOT_TOKEN, {USER_ID}))
        self.assertIsNone(
            qs.validate_telegram_init_data(
                make_init_data(auth_date=int(time.time()) - 30 * 24 * 3600),
                BOT_TOKEN,
                {USER_ID},
            )
        )

    def test_web_api_accepts_telegram_init_data(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        srv = qs.build_server(
            "127.0.0.1",
            0,
            Path(tmp.name),
            admin_token="adm",
            worker_token="wrk",
            web_token="webtok",
            allowed_origins=["https://example.vercel.app"],
            telegram_bot_token=BOT_TOKEN,
            telegram_allowed_users={USER_ID},
        )
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.shutdown)

        def get(headers: dict[str, str]) -> tuple[int, dict[str, str], bytes]:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", "/api/web/ping", headers=headers)
            resp = conn.getresponse()
            body = resp.read()
            hdrs = dict(resp.getheaders())
            conn.close()
            return resp.status, hdrs, body

        init_data = make_init_data()
        status, headers, body = get(
            {
                "X-Telegram-Init-Data": init_data,
                "Origin": "https://example.vercel.app",
            }
        )
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])
        self.assertEqual(headers.get("Access-Control-Allow-Origin"), "https://example.vercel.app")

        self.assertEqual(get({"X-Telegram-Init-Data": make_init_data(user_id=1)})[0], 401)
        self.assertEqual(get({"X-Telegram-Init-Data": make_init_data(bot_token="bad")})[0], 401)
        self.assertEqual(get({"X-Web-Token": "webtok"})[0], 200)
        self.assertEqual(get({})[0], 401)


if __name__ == "__main__":
    unittest.main()
