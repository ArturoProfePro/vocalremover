# Облачная очередь vocalremover (MVSEP по умолчанию, Colab — fallback)

Схема по умолчанию: локальный Telegram-бот и веб-приложение кладут задачу в очередь
на VPS (через SSH-туннель / HTTPS). Лёгкий `mvsep_worker.py` забирает её из
`queue_server.py`, скачивает YouTube через `yt-dlp` (или берёт загруженный файл),
конвертирует в FLAC и отправляет в **MVSEP API** (`https://mvsep.com/api`).
Готовые стемы `vocals`/`instrumental` скачиваются, из них собираются
`minus.mp3`, `vocals.mp3` и `vocals.flac`, после чего они выгружаются в очередь.
Задача MVSEP удаляется после получения результата. GPU/Colab/CU не используются.

Старый вариант (`VR_BACKEND=colab`) — on-demand Colab: Playwright-лаунчер открывает
Colab под Google-сессией, выбирает GPU, запускает `colab_worker.py` и после простоя
нажимает **Disconnect and delete runtime**. Он оставлен как fallback.

```
Telegram bot / Web App (Vercel)
   │  HTTP 127.0.0.1:8791 (SSH-туннель) / HTTPS sslip.io
   ▼
VPS Docker: queue_server.py ◄── mvsep_worker.py (yt-dlp + ffmpeg → MVSEP API)
   ▲                                   │
   │ (fallback)                        ▼
   └── colab_launcher.py ── Colab runtime: colab_worker.py (audio-separator)
```

## Файлы

- `queue_server.py` — HTTP+SQLite очередь (stdlib), веб-API `/api/web/*`, Telegram initData auth.
- `mvsep_worker.py` — основной воркер: очередь → yt-dlp/FLAC → MVSEP API → ffmpeg → результаты.
- `colab_launcher.py`, `colab_worker.py`, `colab_login.py` — опциональный Colab-fallback.
- `Dockerfile`, `entrypoint.sh`, `docker-compose.yml`, `config.example.json` — деплой на VPS.

## MVSEP-воркер

- Токен: `~/vocalremover/data/mvsep_token` (chmod 600) или `VR_MVSEP_TOKEN`.
  Аккаунт MVSEP зарегистрирован на `your@email.example`; токен уже записан на VPS.
- Профили → модели MVSEP: `fast` = BS Roformer 2025.07 (`add_opt1=81`),
  `balanced`/`quality` = BS Roformer 124 bands (`add_opt1=171`), overlap 50%,
  выход FLAC 16-bit (`output_format=2`). Бесплатный лимит MVSEP — 50 разделений/день,
  файл до 10 минут / 100 МБ; вход перед отправкой сжимается в FLAC.
- Включён по умолчанию: `VR_BACKEND=mvsep` (переменная в `docker-compose.yml`).
  Для возврата Colab: `VR_BACKEND=colab`.
- Внутри контейнера нужны `ffmpeg`, Python-пакеты `requests`, `yt-dlp`
  (уже установлены в работающем контейнере и добавлены в `Dockerfile`).
- Проверка: `docker logs -f vocalremover-colab` — должны быть строки
  `starting MVSEP worker`, `worker registered: mvsep_worker (MVSEP Cloud)`.

## 1. Деплой на VPS

На VPS (пример: `user@your-vps`, каталог `~/vocalremover`):

```bash
mkdir -p ~/vocalremover/data/logs ~/vocalremover/data/jobs
# скопировать сюда файлы из remote/ (кроме лишнего)
cd ~/vocalremover
cp config.example.json config.json
cat > .env <<'EOF'
VR_ADMIN_TOKEN=<openssl rand -hex 24>
VR_WORKER_TOKEN=<openssl rand -hex 24>
EOF
chmod 600 .env
docker compose up -d --build
docker logs -f vocalremover-colab
```

### Публичный HTTPS-адрес очереди

Используется отдельный поддомен `queue.example.com` (DNS `sslip.io`
указывает на IP VPS; Let's Encrypt-сертификат Caddy получает сам). В Caddyfile:

```caddy
queue.example.com {
	encode zstd gzip
	reverse_proxy vocalremover-colab:8791
}
```

Затем `docker exec caddy caddy validate/reload ...` (см. ниже) и:

```bash
echo "https://queue.example.com" > ~/vocalremover/data/public_url
curl -s "https://queue.example.com/healthz"
```

Публичный URL не содержит секретного пути: API защищён токенами
`X-Admin-Token` / `X-Worker-Token` / `X-Web-Token`, а браузерный веб-клиент
ходит только в `/api/web/*`.

### Веб-приложение и Telegram Mini App (frontend на Vercel)

В каталоге `web/` — статический фронтенд: загрузка файла или ссылки YouTube,
профиль/параметры, прогресс очереди, плеер и скачивание MP3/FLAC. Задеплоен на
Vercel: `https://vocalremover-web.vercel.app`. Адрес API задаётся в
`web/config.js`.

Он же открывается как Telegram Mini App из бота: кнопка **«Минусовка»** в меню
чата (`setChatMenuButton` типа `web_app`, ставится ботом при старте из
`[bot] webapp_url`) и команда `/app` с inline-кнопкой `web_app`. Внутри
Telegram фронтенд передаёт `Telegram.WebApp.initData` в заголовке
`X-Telegram-Init-Data`; `queue_server.py` проверяет подпись initData токеном
бота и пускает только `telegram_allowed_users`. Для этого на VPS нужны файлы
`data/telegram_bot_token` (токен бота) и `data/telegram_allowed_users` (chat/user
id по одному или через запятую; можно также задать `VR_TELEGRAM_BOT_TOKEN` /
`VR_TELEGRAM_ALLOWED_USERS`). Токен бота в лог не пишется.

Для обычного браузера остаётся токен веб-доступа в `data/web_token` (вводится
в интерфейсе один раз и сохраняется в localStorage браузера):

```bash
[ -f ~/vocalremover/data/web_token ] || \
  (umask 077; openssl rand -hex 24 > ~/vocalremover/data/web_token)
```

После обновления `queue_server.py` его нужно скопировать в контейнер и
перезапустить:

```bash
docker cp queue_server.py vocalremover-colab:/app/queue_server.py
docker restart vocalremover-colab
```

Веб-эндпоинты (`/api/web/ping`, `/api/web/jobs`, `/api/web/jobs/<id>`,
`/api/web/jobs/<id>/input`, `/api/web/jobs/<id>/result/{minus,vocals}`,
`/api/web/jobs/<id>/cancel`) принимают либо `X-Web-Token`, либо валидный
`X-Telegram-Init-Data`; CORS настраивается `VR_ALLOWED_ORIGINS` (по умолчанию
`*`). Перевыложить фронт:

```bash
vercel deploy web --prod --yes --project vocalremover-web --create-if-missing
```

### Старый вариант через example.com / туннель

Colab-воркеру нужен стабильный HTTPS-URL. На этом VPS удобно отдать очередь
через уже работающий Caddy (он держит 80/443 и валидный сертификат):

1. Сгенерировать секретный префикс и записать его в `data/proxy_path`:
   ```bash
   SECRET="vr-$(openssl rand -hex 10)"
   echo "$SECRET" > ~/vocalremover/data/proxy_path
   ```
2. Добавить в Caddyfile сайта (перед `handle {` — SPA-фолбэком) блок:
   ```caddy
   handle_path /${SECRET}/* {
       reverse_proxy vocalremover-colab:8791
   }
   ```
3. Подключить контейнер к сети Caddy (`docker-compose.yml` уже содержит внешнюю
   сеть `proxy`; для ручного подключения: `docker network connect proxy vocalremover-colab`).
4. Проверить и перезагрузить Caddy:
   ```bash
   docker exec caddy caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
   docker exec caddy caddy reload --config /etc/caddy/Caddyfile --adapter caddyfile
   ```
5. Записать публичный URL в `data/public_url` (лаунчер читает его при каждом запуске):
   ```bash
   echo "https://example.com/$SECRET" > ~/vocalremover/data/public_url
   curl -s "https://example.com/$SECRET/healthz"
   ```
   `curl` должен вернуть `{"ok": true, "service": "vocalremover-colab-queue"}`.

Замечание: Cloudflare Free ограничивает один запрос ~100 МБ; входной WAV
(44.1 кГц stereo float32 ≈ 21 МБ/мин) для треков длиннее ~4.5 мин может не пройти —
для них лучше использовать URL-источник или сжатый вход.

Старый вариант с `cloudflared` quick tunnel в 2026-12 упирается в NXDOMAIN у
`*.trycloudflare.com`; `localhost.run` бесплатно сильно троттлит. Их можно
использовать как временную альтернативу, если прописать URL в `data/public_url`.

Локальный SSH-туннель к очереди (systemd user service на ПК):

```ini
# ~/.config/systemd/user/vocalremover-colab-tunnel.service
[Unit]
Description=SSH tunnel to vocalremover Colab queue (127.0.0.1:8791)
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/ssh -i %h/.ssh/id_ed25519 -o BatchMode=yes -o ExitOnForwardFailure=yes -o ServerAliveInterval=30 -o ServerAliveCountMax=3 -N -L 127.0.0.1:8791:127.0.0.1:8791 user@your-vps
Restart=always
RestartSec=5

[Install]
WantedBy=default.target
```

```bash
systemctl --user daemon-reload
systemctl --user enable --now vocalremover-colab-tunnel.service
curl -s http://127.0.0.1:8791/healthz
```

## 2. Одноразовый Google-вход (отдельный аккаунт!)

Используйте **отдельный Google-аккаунт только для Colab**, не основной: сессия
(`storage_state.json`) будет лежать на VPS, а UI-автоматизация может привлекать
внимание проверок Google. Гарантий сохранности аккаунта нет.

Локально (на ПК с браузером/экраном):

```bash
uv venv ~/.cache/vocalremover-pw --python 3.14
uv pip install --python ~/.cache/vocalremover-pw/bin/python playwright==1.66.0
~/.cache/vocalremover-pw/bin/python -m playwright install chromium

~/.cache/vocalremover-pw/bin/python remote/colab_login.py \
    --storage-state remote/google_storage.json
```

Откроется видимое окно Chromium: войдите в отдельный Google-аккаунт (2FA/капчу
проходите руками), после входа скрипт напечатает `SESSION_SAVED ...` и закроет окно.
Если окно не открывается, укажите `--executable-path /usr/bin/chromium`.

Скопируйте сессию на VPS:

```bash
scp -i ~/.ssh/id_ed25519 remote/google_storage.json \
    user@your-vps:~/vocalremover/data/google_storage.json
ssh -i ~/.ssh/id_ed25519 user@your-vps \
    'chmod 600 ~/vocalremover/data/google_storage.json'
```

Вход через обычный Brave/Chromium по CDP (не через Playwright-запуск с automation-флагами):
иначе Google показывает «This browser or app may not be secure». Если окно не открывается,
укажите `--executable-path /usr/bin/chromium` или `/opt/brave-bin/brave`.

Проверка сессии без запуска GPU (в контейнере):

```bash
ssh -i ~/.ssh/id_ed25519 user@your-vps \
  'docker exec vocalremover-colab python /app/colab_launcher.py --check-login \
   --admin-token "$(grep VR_ADMIN_TOKEN ~/vocalremover/.env | cut -d= -f2)" \
   --worker-token "$(grep VR_WORKER_TOKEN ~/vocalremover/.env | cut -d= -f2)" 2>&1 | tail -5'
```

Должно вывести `LOGGED_IN` (или скриншот ошибки в `data/logs/`). Если Google показывает
капчу/2FA/«verify it's you» — повторите `colab_login.py` и обновите файл на VPS.

## 3. Включение Colab в боте

В локальном `vocalremover.toml` добавьте:

```toml
[remote]
backend = "colab"                       # было local
server_url = "http://127.0.0.1:8791"    # SSH-туннель к VPS
admin_token = "<VR_ADMIN_TOKEN с VPS>"
worker_token = "<VR_WORKER_TOKEN с VPS>"
job_timeout = 1800
poll_interval = 2.0
```

Перезапустите бота (`uv run vocalremover-bot`). Проверка в Telegram: `/colab` —
показывает очередь, фазу лаунчера и онлайн-воркер. При первом заказе лаунчер
поднимет Colab-рантайм (~1–3 мин: установка `audio-separator` + загрузка модели),
затем воркер обработает задачу; после простоя 90с воркер выйдет, а лаунчер нажмёт
`Disconnect and delete runtime`.

## Отладка

- `docker logs -f vocalremover-colab` — логи очереди, cloudflared и лаунчера.
- `~/vocalremover/data/logs/` — скриншоты шагов Colab и сгенерированные `.ipynb`.
- `~/vocalremover/data/cloudflared.log` — лог quick tunnel.
- `/colab` в боте — состояние очереди; `/colab` при `backend = "local"` подскажет,
  как включить.
- Если Colab изменил вёрстку — поправьте селекторы в `colab_launcher.py`
  (`_open_notebook`, `_ensure_gpu_runtime`, `_run_all`, `_disconnect_runtime`).

## Ограничения

- UI-автоматизация Colab — хрупкая и неофициальная; Google может менять интерфейс,
  требовать капчу/повторный вход с датацентрового IP VPS.
- Старт рантайма и установка зависимостей тоже расходуют CU/квоту — для потока
  коротких треков это может быть невыгоднее локального GPU.
- Сессия Google лежит на VPS в `data/google_storage.json` (chmod 600) и обновляется
  лаунчером после каждой сессии; не используйте основной аккаунт.
- Если контейнер убили во время активного рантайма, рантайм может остаться до
  idle-таймаута Colab — по возможности останавливайте контейнер штатно.
