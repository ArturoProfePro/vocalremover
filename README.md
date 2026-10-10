# vocalremover

YouTube-ссылка → минус (инструментал) в MP3.

Стек: `yt-dlp` (скачивание аудио) + `bs-roformer` (`bs-roformer-infer`, инференс-обёртка над обученными весами).

## Установка

```bash
uv sync          # torch поставится с CUDA (cu130); ffmpeg нужен в системе
```

## Использование

```bash
uv run vocalremover https://youtu.be/wvwavVrX1w4?si=LSyWQLQeZzGjM9Nh
```

Результат: `./output/<название>_minus.mp3` (320 kbps).

Опции:

- `-o, --out DIR` — куда класть результат (по умолчанию `./output`)
- `--model SLUG` — другая модель bs-roformer (список: `bs-roformer-download --list-models`).
  По умолчанию лёгкая vocals-модель `roformer-model-bs-roformer-vocals-resurrection-by-unwa` (~200 МБ).
  Например 6-стем SW-модель: `--model roformer-model-bs-roformer-sw-by-jarredou` (~700 МБ).
- `--device cuda|cpu|auto` (по умолчанию auto — сам выберет GPU, если есть)
- `--keep-work` — не удалять временные wav/стемы (лежат в `<out>/_work`)
- `--keep-vocals` — не удалять отдельную вокальную дорожку

Веса модели качаются один раз в `~/.cache/bs-roformer-infer/` (sha256-проверка).

## Примечания

- YouTube иногда требует подтверждение возраста/логин — тогда yt-dlp попросит cookies.
- Свободное место: минимум ~2× размер аудио + веса модели (200–700 МБ).
- Есть GPU — инференс минуты; на CPU — ровесник в 10–20 раз дольше.
