"""Persistent JSON stores: favorites, bot users and channel state.

Everything is kept in small JSON files next to the bot so that data survives
restarts. The bot runs a single event loop, so no locking is needed beyond the
atomic write on save.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

logger = logging.getLogger("artist-bot")


class JsonStore:
    """Loads a JSON document on init and writes it back on save()."""

    def __init__(self, path: Path, default: Any = None) -> None:
        self.path = path
        self._default = {} if default is None else default
        self._data: Any = self._load()

    def _load(self) -> Any:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text("utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                logger.warning("could not read %s: %s", self.path, exc)
        return json.loads(json.dumps(self._default))

    def save(self) -> None:
        try:
            self.path.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=1), "utf-8"
            )
        except OSError as exc:
            logger.warning("could not save %s: %s", self.path, exc)

    @property
    def data(self) -> Any:
        return self._data


class FavoritesStore(JsonStore):
    """user_id -> [{"album": int, "track": str, "title": str}], newest first."""

    def list(self, user_id: int) -> list[dict]:
        return self._data.get(str(user_id), [])

    def has(self, user_id: int, album_id: int, track_id: str) -> bool:
        return any(
            i["album"] == album_id and i["track"] == track_id
            for i in self.list(user_id)
        )

    def add(self, user_id: int, album_id: int, track_id: str, title: str) -> bool:
        if self.has(user_id, album_id, track_id):
            return False
        self._data.setdefault(str(user_id), []).insert(
            0, {"album": album_id, "track": track_id, "title": title}
        )
        self.save()
        return True

    def remove(self, user_id: int, album_id: int, track_id: str) -> bool:
        items = self.list(user_id)
        kept = [i for i in items if not (i["album"] == album_id and i["track"] == track_id)]
        if len(kept) == len(items):
            return False
        self._data[str(user_id)] = kept
        self.save()
        return True

    def toggle(self, user_id: int, album_id: int, track_id: str, title: str) -> bool:
        """Add when missing, remove when present. Returns True if now added."""
        if self.has(user_id, album_id, track_id):
            self.remove(user_id, album_id, track_id)
            return False
        self.add(user_id, album_id, track_id, title)
        return True

    def clear(self, user_id: int) -> int:
        removed = len(self.list(user_id))
        self._data[str(user_id)] = []
        self.save()
        return removed


class UserStore(JsonStore):
    """user_id -> {"name": str, "news": bool} — everyone who ever talked to the bot."""

    def touch(self, user_id: int, name: str = "") -> None:
        key = str(user_id)
        is_new = key not in self._data
        entry = self._data.setdefault(key, {"name": name, "news": True})
        changed = is_new
        if name and entry.get("name") != name:
            entry["name"] = name
            changed = True
        if changed:
            self.save()

    def news_enabled(self, user_id: int) -> bool:
        return bool(self._data.get(str(user_id), {}).get("news", True))

    def toggle_news(self, user_id: int) -> bool:
        key = str(user_id)
        entry = self._data.setdefault(key, {"name": "", "news": True})
        entry["news"] = not entry.get("news", True)
        self.save()
        return bool(entry["news"])

    def set_news(self, user_id: int, enabled: bool) -> None:
        self._data.setdefault(str(user_id), {"name": "", "news": True})["news"] = enabled
        self.save()

    def subscribers(self) -> list[int]:
        return [int(uid) for uid, entry in self._data.items() if entry.get("news", True)]

    def count(self) -> int:
        return len(self._data)


class AudioMessagesStore(JsonStore):
    """chat_id -> [message_id, ...] — audio messages the bot has posted there.

    Used to delete the previous track when a new one is played, so the chat
    never piles up audio messages.
    """

    def get(self, chat_id: int) -> list[int]:
        return list(self._data.get(str(chat_id), []))

    def add(self, chat_id: int, message_id: int) -> None:
        self._data.setdefault(str(chat_id), []).append(message_id)
        self.save()

    def take(self, chat_id: int) -> list[int]:
        """Return the stored ids and forget them (they are about to be deleted)."""
        ids = self._data.pop(str(chat_id), [])
        if ids:
            self.save()
        return ids


class ChannelState(JsonStore):
    """Remembers the channel and the last broadcast post id."""

    def get(self, key: str, default: Any = None) -> Any:
        return self._data.get(key, default)

    def set(self, key: str, value: Any) -> None:
        self._data[key] = value
        self.save()