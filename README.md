# vocalremover

YouTube-ссылка (или локальный аудиофайл) → минус (инструментал) + Telegram-бот с настройками.

Стек: `yt-dlp` (скачивание) + `audio-separator` (BS-RoFormer / MelBand RoFormer / MDX / Demucs, ансамбли) + `ffmpeg`.

## Что нового (v0.2)

- Переехали с `bs-roformer-infer` на **`audio-separator`**: доступны десятки моделей, включая
  современные **MelBand RoFormer**, BS-RoFormer, MDX23C, Demucs и готовые ансамбли.
- Встроенные **профили качества** `fast` / `balanced` / `quality` (последний — ансамбль из 2 моделей).
- Любую модель можно выбрать вручную (`--model`), в том числе старыми slug'ами
  `roformer-model-...` из прошлой версии.
- Тонкая настройка инференса: `--overlap`, `--pitch-shift`, `--segment-size`, `--batch-size`,
  `--chunk-duration`, `--precision autocast|fp16`, `--torch-compile`, `--ensemble-preset`,
  `--ensemble-algorithm`, `--device`.
- Постобработка без повторного разделения: `--vocal-bleed` (сколько % вокала оставить в минусе),
  `--gain-db` (громкость), `--bitrate`, `--format` (mp3/flac/wav/m4a/ogg).
- Можно обрабатывать не только YouTube, но и **локальные файлы**.
- **Telegram-бот** (`vocalremover-bot`): присылаете ссылку/аудио — получаете минус; кнопками под
  аудио меняете остаток вокала и громкость, скачиваете отдельный вокал. Разделение делается один раз,
  последующие регулировки мгновенные (стемы кешируются).
- Конфиг-файл `vocalremover.toml` для всех настроек, включая бота.

## Установка

```bash
uv sync          # torch поставится с CUDA (cu130); ffmpeg нужен в системе
```

## CLI

```bash
# YouTube (по умолчанию профиль balanced: BS-RoFormer Vocals by Gabox, ~640 МБ)
uv run vocalremover https://youtu.be/wvwavVrX1w4

# локальный файл
uv run vocalremover ~/Music/song.mp3

# быстрый лёгкий профиль (~200 МБ, меньше VRAM)
uv run vocalremover URL --profile fast

# MelBand RoFormer (~910 МБ; на 4 ГБ GPU добавьте --precision autocast)
uv run vocalremover URL --profile quality --precision autocast

# своя модель или готовый ансамбль audio-separator
uv run vocalremover URL --model mel_band_roformer_instrumental_becruily.ckpt
uv run vocalremover URL --ensemble-preset instrumental_clean
uv run vocalremover URL --model 'mel_band_roformer_instrumental_becruily.ckpt,bs_roformer_instrumental_resurrection_unwa.ckpt' --ensemble-algorithm uvr_max_spec

# посмотреть модели / ансамбли / профили
uv run vocalremover --list-profiles
uv run vocalremover --list-models --filter instrumental --limit 20
uv run vocalremover --list-presets
```

Результат: `./output/<название>_minus.<формат>` (по умолчанию MP3 320 kbps).

### Основные опции

| Опция | Что делает |
|---|---|
| `-o, --out DIR` | куда класть результат (по умолчанию `./output`) |
| `--profile fast\|balanced\|quality` | профиль качества (по умолчанию `balanced`) |
| `--model ФАЙЛ[,ФАЙЛ]` | модель(и) audio-separator или старый slug `roformer-model-...` |
| `--ensemble-preset ИМЯ` | готовый ансамбль (см. `--list-presets`) |
| `--ensemble-algorithm АЛГОРИТМ` | `avg_wave`, `avg_fft`, `uvr_max_spec`, `max_fft`, … |
| `--device auto\|cpu\|cuda\|cuda:N` | устройство инференса |
| `--precision fp32\|autocast\|fp16` | fp32 по умолчанию (на GTX 16xx обычно быстрее); autocast/fp16 экономят VRAM |
| `--overlap N` | число перекрывающихся окон RoFormer (None = из конфига модели; больше = качественнее/медленнее) |
| `--pitch-shift N` | сдвиг высоты при разделении, полутона (-12..12) — помогает для очень низких/высоких вокалов |
| `--chunk-duration СЕК` | резать длинный трек на куски (экономия VRAM, для треков >5 мин на 4 ГБ GPU) |
| `--segment-size N`, `--batch-size N` | переопределение параметров модели (обычно не нужно) |
| `--torch-compile` | torch.compile повторяющихся блоков (первый запуск дольше) |
| `--vocal-bleed 0..100` (`--bleed`) | оставить N% изолированного вокала в минусе (0 — чистый минус, 100 — оригинал) |
| `--gain-db ДБ` (`--gain`) | громкость минуса (−40…+24 дБ) |
| `--format mp3\|flac\|wav\|m4a\|ogg`, `--bitrate 320k` | формат/битрейт результата |
| `--keep-work`, `--keep-vocals` | не удалять временные файлы / сохранить вокал wav |
| `--config PATH` | путь к TOML-конфигу |

Веса моделей качаются один раз в `~/.cache/vocalremover/models/` (sha256-проверка на стороне
audio-separator). Старые `--model roformer-model-...` работают через таблицу совместимости.

## Профили качества

| Профиль | Модель | Размер | Комментарий |
|---|---|---|---|
| `fast` | BS-RoFormer Instrumental Resurrection by unwa | ~200 МБ | быстро (~0.8× реального времени), пик VRAM ~2.9 ГБ, хороший лёгкий вариант |
| `balanced` (по умолчанию) | BS-RoFormer Vocals by Gabox | ~640 МБ | лучший instrumental SDR в замерах (~17.2), пик VRAM ~3.0 ГБ, `overlap=2` для скорости |
| `quality` | MelBand RoFormer Instrumental by becruily | ~910 МБ | современная MelBand-архитектура, отличный чистый минус; пик VRAM ~3.4 ГБ, на 4 ГБ лучше с `--precision autocast` |

На GPU 4 ГБ `fast` и `balanced` работают комфортно; для `quality` на 4 ГБ используйте
`--precision autocast` (медленнее, но меньше VRAM) или GPU с 6+ ГБ. Для длинных треков (>4 мин)
на 4 ГБ автоматически включается нарезка по 240 с, либо задайте `--chunk-duration` вручную.
Если всё же не хватает памяти — `--profile fast`, `--precision autocast` или `--device cpu`.

Полный список моделей с SDR-оценками: `uv run vocalremover --list-models --limit 100`.
Модели можно искать по названию: `--filter vocals`, `--filter gabox`, `--filter becruily` и т.п.

## Конфиг `vocalremover.toml`

Читается автоматически из `./vocalremover.toml` или `~/.config/vocalremover/config.toml`
(или явно `--config`). Пример со всеми ключами: [`vocalremover.example.toml`](vocalremover.example.toml).
CLI-аргументы перекрывают конфиг.

```toml
profile = "balanced"
device = "auto"
precision = "fp32"
vocal_bleed = 0.0
gain_db = 0.0
bitrate = "320k"
output_dir = "./output"
model_file_dir = "~/.cache/vocalremover/models"

[bot]
token = ""               # лучше через TELEGRAM_BOT_TOKEN
allowed_users = []       # chat id, которым можно пользоваться ботом
admin_users = []         # кому слать алерты об ошибках (по умолчанию = allowed_users)
webapp_url = ""          # URL Telegram Mini App (Vercel); пусто = /app отключён
job_ttl_hours = 12

[remote]
backend = "local"        # local | colab (удалённая очередь на VPS: MVSEP, fallback Colab)
server_url = "http://127.0.0.1:8791"
admin_token = ""
worker_token = ""
job_timeout = 1800
poll_interval = 2.0
```

## Telegram-бот

1. Создайте бота у [@BotFather](https://t.me/BotFather) и получите токен.
2. Задайте токен одним из способов:
   - переменная окружения: `export TELEGRAM_BOT_TOKEN=123456:ABC...`
   - или `[bot] token = "..."` в `vocalremover.toml` (файл в `.gitignore`).
3. (Рекомендуется для личного бота) Узнайте свой chat id командой `/id` и впишите его в
   `allowed_users = [123456789]` или `TELEGRAM_ALLOWED_USERS=123456789`. Иначе бот открыт всем,
   кто знает его username.
4. Запуск:

```bash
uv run vocalremover-bot
# или с явным конфигом:
uv run vocalremover-bot --config ./vocalremover.toml
```

Что умеет бот:

- Принимает **ссылку на YouTube** или **аудиофайл/voice** (до ~19 МБ — ограничение Bot API на
  скачивание; для больших треков лучше ссылка).
- **`/settings`** — inline-кнопки: профиль (⚡/⚖️/💎), остаток вокала −/+5%, громкость −/+2 dB,
  битрейт 128–320k, «присылать вокал сразу». Настройки запоминаются для чата.
- Под каждым готовым минусом — кнопки:
  - `🎤 −5% / +5%` — сколько изолированного вокала подмешать обратно (0% — чистый минус,
    100% — оригинал);
  - `🔉 −2 dB / +2 dB` — громкость минуса;
  - `🎵 Скачать вокал` — отдельная вокальная дорожка;
  - `🗑 Закрыть` — удалить кеш сессии (кнопки перестают работать).
  Пересборка идёт из закешированных стемов и занимает секунды, модель заново не запускается.
- Команды: `/profile fast|balanced|quality`, `/bleed 0..100`, `/gain -12..12`, `/model <имя>`,
  `/models [запрос]`, `/preset <имя>`, `/presets`, `/reset`, `/id`, `/help`.
- Тяжёлые задачи выполняются по одной (очередь), чтобы не переполнить VRAM; кеш сессий живёт
  `job_ttl_hours` (по умолчанию 12 часов).

## Веб-приложение (Telegram Mini App)

В каталоге `web/` лежит статический фронтенд для Vercel
(`web/`): загрузка файла или ссылки YouTube,
выбор профиля, прогресс, прослушивание и скачивание минуса/вокала. Он же
подключён к боту как **Telegram Mini App**:

- в меню чата с ботом закреплена кнопка **«Минусовка»** (открывает Mini App);
- команда **`/app`** присылает сообщение с кнопкой «Открыть приложение»;
- внутри Telegram вход выполняется автоматически через подписанный
  `initData` (проверяется на VPS по токену бота, доступ только для
  `allowed_users`), токен вводить не нужно.

Для обычного браузера остаётся вход по `X-Web-Token`: токен лежит на VPS в
`data/web_token` и вводится в настройках сайта (хранится
в localStorage). URL Mini App задаётся в `[bot] webapp_url` (`vocalremover.toml`)
или `TELEGRAM_WEBAPP_URL`; запросы идут на VPS-очередь
(`https://queue.example.com`). Подробности деплоя — в
[`remote/README.md`](remote/README.md).

## Облачная очередь GPU: MVSEP (VPS) + опциональный Colab

Помимо локального GPU бот и веб-приложение умеют отправлять задачи в очередь на
VPS. По умолчанию (`VR_BACKEND=mvsep`) её обрабатывает лёгкий воркер
[`remote/mvsep_worker.py`](remote/mvsep_worker.py): он скачивает YouTube через
`yt-dlp`, отправляет FLAC в **MVSEP API** (BS Roformer 2025.07 / 124 bands,
FLAC 16-bit) и получает готовые `vocals` + `instrumental`, после чего собирает
`minus.mp3`, `vocals.mp3` и `vocals.flac`. Ни Colab, ни Playwright, ни CU на
нашем аккаунте не нужны. Бесплатный зарегистрированный аккаунт MVSEP даёт
50 разделений в день (файл до 10 минут / 100 МБ); премиум — по кредитам от $3.
Токен MVSEP лежит на VPS в `data/mvsep_token` (в репозиторий
не коммитится).

Для отказоустойчивости можно вернуть старый on-demand Colab (`VR_BACKEND=colab`):
Playwright-лаунчер на VPS поднимает Colab-рантайм под задачу и сам нажимает
**Disconnect and delete runtime** после простоя. Компоненты и деплой:
[`remote/README.md`](remote/README.md) (`remote/queue_server.py`,
`remote/colab_launcher.py`, `remote/colab_worker.py`, `remote/colab_login.py`,
Docker Compose). В боте статус очереди показывает команда `/colab`.

Важно: Colab-режим — неофициальная UI-автоматизация (нет API запуска рантайма),
она хрупкая и расходует CU; по умолчанию он выключен.


## Правовые ограничения и ответственное использование

Проект не аффилирован с YouTube и MVSEP. Скачивание аудио через `yt-dlp` и отправка
его на разделение допустимы только для контента, на который у вас есть права или
который разрешён лицензией и законом вашей юрисдикции. Не используйте проект для
массового скачивания или распространения чужого контента и не публикуйте бота без
`allowed_users`. Пользователь несёт ответственность за соблюдение условий
используемых сервисов; при публичном размещении настройте ограничение доступа,
хранение и удаление временных файлов под свои требования.

## Примечания

- YouTube иногда требует подтверждение возраста/логин — тогда yt-dlp попросит cookies.
- Свободное место: минимум ~2× размер аудио + веса моделей (0.2–1.1 ГБ на профиль/модель).
- Есть GPU — инференс минуты; на CPU — в 10–20 раз дольше.
- Первый запуск MelBand-модели (~910 МБ) скачивает веса; это разовая операция.

## Тесты

```bash
uv run python -m unittest discover -s tests -v
```
