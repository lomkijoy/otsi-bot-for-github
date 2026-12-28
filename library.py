"""Local music library: matches mp3 files to catalog tracks and caches the
Telegram file_id of every uploaded track.

Why the file_id cache: uploading ~500 MB on every tap is wasteful. The first
playback uploads the file and remembers Telegram's file_id; later plays reuse
it and are instant.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import unicodedata
from pathlib import Path

import aiohttp

logger = logging.getLogger("artist-bot")

MUSIC_DIR_DEFAULT = r"C:\Users\nikix\Music\отсикейшн треки"
AUDIO_EXTS = {".mp3", ".m4a"}

# Telegram wants a JPEG thumbnail under 200 kB with sides <= 320 px.
THUMB_SIZE = "300x300"


def normalize(text: str) -> str:
    """Case/ё/punctuation-insensitive form used for matching names."""
    text = unicodedata.normalize("NFKC", text).lower().replace("ё", "е")
    text = re.sub(r"[^\w\s]", " ", text, flags=re.UNICODE)
    return " ".join(text.split())


def strip_artist(name: str) -> str:
    """'отсикейшн - Трек' -> 'Трек'"""
    return name.rsplit(" - ", 1)[-1] if " - " in name else name


class TrackLibrary:
    def __init__(self, music_dir: Path | None = None, cache_path: Path | None = None) -> None:
        self.music_dir = music_dir or Path(MUSIC_DIR_DEFAULT)
        self.cache_path = cache_path
        self.index: dict[str, Path] = {}
        self.file_ids: dict[str, dict] = {}
        self.reload()

    # ---------- index ----------

    def reload(self) -> int:
        """Rebuild the title -> file index and load the file_id cache."""
        self.index = {}
        if self.music_dir.is_dir():
            for path in sorted(self.music_dir.rglob("*")):
                if path.suffix.lower() not in AUDIO_EXTS or not path.is_file():
                    continue
                key = normalize(strip_artist(path.stem))
                if key and key not in self.index:  # first file wins on duplicates
                    self.index[key] = path

        self.file_ids = {}
        if self.cache_path and self.cache_path.exists():
            try:
                self.file_ids = json.loads(self.cache_path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError):
                logger.warning("could not read %s", self.cache_path)

        return len(self.index)

    def find(self, title: str) -> Path | None:
        """Exact match first, then a prefix match ('Трек (Speed Up)' -> 'Трек')."""
        key = normalize(strip_artist(title))
        if not key:
            return None
        if key in self.index:
            return self.index[key]
        for name, path in self.index.items():
            if name.startswith(key + " "):
                return path
        return None

    def count(self) -> int:
        return len(self.index)

    # ---------- file_id cache ----------

    def file_id(self, track_id: str) -> str | None:
        entry = self.file_ids.get(str(track_id))
        return entry.get("file_id") if entry else None

    def remember(self, track_id: str, file_id: str, size: int | None = None) -> None:
        self.file_ids[str(track_id)] = {"file_id": file_id, "size": size}
        self._save()

    def _save(self) -> None:
        if not self.cache_path:
            return
        try:
            self.cache_path.write_text(
                json.dumps(self.file_ids, ensure_ascii=False, indent=1), "utf-8"
            )
        except OSError as exc:
            logger.warning("could not save %s: %s", self.cache_path, exc)


class CoverCache:
    """Downloads cover art to disk so it can be sent as an audio thumbnail."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = asyncio.Lock()

    def path_for(self, key: str) -> Path:
        return self.cache_dir / f"{re.sub(r'[^\w-]', '_', key)}.jpg"

    async def get(self, session: aiohttp.ClientSession, key: str, url: str) -> Path | None:
        """Return a local cover path, downloading it on first use."""
        path = self.path_for(key)
        if path.exists() and path.stat().st_size > 0:
            return path

        async with self._lock:
            if path.exists() and path.stat().st_size > 0:
                return path
            try:
                async with session.get(url) as resp:
                    if resp.status != 200:
                        return None
                    data = await resp.read()
            except (aiohttp.ClientError, asyncio.TimeoutError) as exc:
                logger.warning("cover download failed for %s: %s", key, exc)
                return None

        if not data:
            return None
        path.write_bytes(data)
        return path
