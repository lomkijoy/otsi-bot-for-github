
import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any

import aiohttp

logger = logging.getLogger("artist-bot")

API = "https://api.music.yandex.net"
ARTIST_ID_DEFAULT = 17401575
HEADERS = {
@@ -51,10 +54,17 @@


class YandexClient:
    def __init__(self, cache_path: Path | None = None, ttl: int = 6 * 3600) -> None:
    def __init__(
        self,
        cache_path: Path | None = None,
        ttl: int = 6 * 3600,
        retry_after_error: int = 30 * 60,
    ) -> None:
self._cache_path = cache_path
self._ttl = ttl
        self._retry_after_error = retry_after_error
self._cache: dict[str, Any] = {}
        self._failed_at: dict[str, float] = {}
self._lock = asyncio.Lock()
if cache_path and cache_path.exists():
try:
@@ -71,55 +81,80 @@
return payload["result"]

async def _cached(self, session: aiohttp.ClientSession, path: str) -> dict:
        """Return cached data, refreshing it from the API when stale.

        The API is geo-blocked outside Russia (HTTP 451), so a cloud-hosted
        bot may never refresh. In that case the last known data is served
        instead of failing, and the API is not retried for a while.
        """
        now = time.time()
async with self._lock:
hit = self._cache.get(path)
            if hit and time.time() - hit["at"] < self._ttl:
            if hit and now - hit["at"] < self._ttl:
                return hit["data"]
            recently_failed = now - self._failed_at.get(path, 0) < self._retry_after_error
        if recently_failed and hit:
            return hit["data"]

        try:
            data = await self._get(session, path)
        except (aiohttp.ClientError, asyncio.TimeoutError, RuntimeError) as exc:
            if hit:
                logger.warning(
                    "Yandex API unavailable (%s) — serving cached %s", exc, path
                )
                self._failed_at[path] = now
return hit["data"]
        data = await self._get(session, path)
            raise

async with self._lock:
self._cache[path] = {"at": time.time(), "data": data}
            self._failed_at.pop(path, None)
if self._cache_path:
                self._cache_path.write_text(
                    json.dumps(self._cache, ensure_ascii=False), "utf-8"
                )
                try:
                    self._cache_path.write_text(
                        json.dumps(self._cache, ensure_ascii=False), "utf-8"
                    )
                except OSError as exc:
                    logger.warning("could not save %s: %s", self._cache_path, exc)
return data

async def artist(self, session: aiohttp.ClientSession, artist_id: int) -> dict:
return await self._cached(session, f"/artists/{artist_id}")

async def albums(self, session: aiohttp.ClientSession, artist_id: int) -> list[dict]:
"""Albums + singles of an artist, oldest first."""
result = await self._cached(
session, f"/artists/{artist_id}/direct-albums?sort=ASC&limit=100"
)
return result.get("albums", [])

async def album_tracks(self, session: aiohttp.ClientSession, album_id: int) -> dict:
"""Album metadata together with its track list."""
return await self._cached(session, f"/albums/{album_id}/with-tracks")

@staticmethod
def tracks_of(album: dict) -> list[dict]:
"""Volumes come either as {"tracks": [...]} or as a bare list of tracks."""
tracks: list[dict] = []
for volume in album.get("volumes", []):
if isinstance(volume, dict):
tracks.extend(volume.get("tracks", []))
elif isinstance(volume, list):
tracks.extend(volume)
return tracks


class Session:
"""Shared aiohttp session with a small retry policy."""

def __init__(self) -> None:
self._session: aiohttp.ClientSession | None = None

async def get(self) -> aiohttp.ClientSession:
if self._session is None or self._session.closed:
self._session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20))
return self._session

async def close(self) -> None:
if self._session and not self._session.closed:
