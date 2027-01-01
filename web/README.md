# Веб-приложение «Минусовка» (Telegram Mini App)

Статический фронтенд (HTML/CSS/JS без сборщика) для деплоя на Vercel.
Запросы идут в очередь на VPS. Адрес API задаётся в `config.js`
(скопируйте `config.example.js` в `config.js` и укажите свой домен очереди).

## Telegram Mini App

Бот открывает этот же сайт как Telegram Mini App: кнопка **«Минусовка»** в меню
чата и команда **`/app`** (URL задаётся в `[bot] webapp_url` в
`vocalremover.toml`). Фронтенд подключает `telegram-web-app.js`, вызывает
`WebApp.ready()/expand()` и передаёт `Telegram.WebApp.initData` в заголовке
`X-Telegram-Init-Data`. Бэкенд проверяет подпись initData токеном бота и пускает
только разрешённых пользователей — токен вводить не нужно.

## Обычный браузер

Вне Telegram авторизация — заголовок `X-Web-Token`: токен создаётся на VPS в
`data/web_token`, вводится один раз в настройках сайта
(пилюля подключения справа сверху) и хранится только в `localStorage` браузера.

## Деплой

```bash
vercel deploy web --prod --yes --project vocalremover-web --create-if-missing
```

После деплоя укажите URL фронтенда в `[bot] webapp_url`.

## Локальный предпросмотр

```bash
python3 -m http.server 8000 --directory web
```

## Что умеет

- загрузка аудиофайла (до 300 МБ) или ссылки YouTube;
- профили `fast` (BS Roformer 2025.07) / `balanced` и `quality` (BS Roformer
  124 bands) через MVSEP API, остаток вокала, громкость, битрейт;
- живой прогресс очереди MVSEP, отмена задачи, восстановление задачи после
  перезагрузки и повторы загрузки результата;
- вкладки **Оригинал** (для локального файла) / **Минус** / **Вокал** с плеером;
- скачивание минуса MP3, вокала MP3 (192 kbps) и вокала FLAC (lossless).
