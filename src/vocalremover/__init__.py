"""vocalremover — YouTube-ссылка -> минус (instrumental) в MP3.

Использует yt-dlp для скачивания и bs-roformer (bs-roformer-infer) для разделения.
"""

from .main import main

__all__ = ["main"]
