"""Upload every local track to Telegram once and cache its file_id.

Why: on a cloud host there is no local music folder, so the bot can only play
tracks whose file_id is already known. This script uploads each track once
(and immediately deletes the message) so the cache is complete.

Usage:  python warm_cache.py <chat_id>
"""

from __future__ import annotations

import asyncio
import sys
from types import SimpleNamespace

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

import bot as app
from test_player import load_token


class FakeMessage:
    """Minimal Message stand-in: enough for send_track_audio()."""

    def __init__(self, bot: Bot, chat_id: int) -> None:
        self.bot = bot
        self.chat = SimpleNamespace(id=chat_id)

    async def answer_audio(self, **kwargs):
        return await self.bot.send_audio(chat_id=self.chat.id, **kwargs)


async def main() -> None:
    chat_id = int(sys.argv[1]) if len(sys.argv) > 1 else 0
    tg = Bot(load_token(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    session = await app.http.get()

    albums = await app.api.albums(session, app.ARTIST_ID)
    todo = []
    for meta in albums:
        album = await app.api.album_tracks(session, meta["id"])
        for track in app.api.tracks_of(album):
            if app.library.file_id(str(track["id"])):
                continue
            if app.library.find(track["title"]):
                todo.append((album, track))

    print(f"to warm: {len(todo)} tracks")
    fake = FakeMessage(tg, chat_id)
    for i, (album, track) in enumerate(todo, 1):
        title = track["title"]
        try:
            sent = await app.send_track_audio(fake, album, track)
            if sent is None:
                print(f"[{i}/{len(todo)}] SKIP (no file): {title}")
                continue
            # Keep the chat clean: the message was only needed to get file_id.
            try:
                await tg.delete_message(chat_id, sent.message_id)
            except Exception:
                pass
            print(f"[{i}/{len(todo)}] OK: {title} (message {sent.message_id})")
        except Exception as exc:
            print(f"[{i}/{len(todo)}] FAIL: {title}: {exc}")
        await asyncio.sleep(1.1)

    print("done, cached:", len(app.library.file_ids))
    await tg.session.close()
    await app.http.close()


if __name__ == "__main__":
    asyncio.run(main())
