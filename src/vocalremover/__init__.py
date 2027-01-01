"""vocalremover — YouTube/локальное аудио -> минус (instrumental) + Telegram-бот.

Использует yt-dlp для скачивания, audio-separator (RoFormer/MelBand и др.)
для разделения и ffmpeg для микширования/кодирования.
"""

from .main import main

__version__ = "0.2.0"
__all__ = ["main", "__version__"]
