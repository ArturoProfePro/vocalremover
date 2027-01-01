FROM python:3.12-slim-bookworm

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates curl bash procps libatomic1 ffmpeg \
    && rm -rf /var/lib/apt/lists/*

# MVSEP-воркер (основной бэкенд) + Playwright/Chromium (опциональный Colab-фолбэк).
RUN pip install --no-cache-dir "requests>=2.31" "yt-dlp>=2025.1.1" "playwright==1.66.0" \
    && playwright install --with-deps chromium

WORKDIR /app
COPY queue_server.py colab_launcher.py colab_worker.py mvsep_worker.py entrypoint.sh /app/
RUN chmod +x /app/entrypoint.sh

ENTRYPOINT ["/app/entrypoint.sh"]
