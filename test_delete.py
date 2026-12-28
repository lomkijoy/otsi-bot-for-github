"""Live check: playing a new track deletes the previous audio message."""

import asyncio
import sys
from types import SimpleNamespace

from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode

import bot as app
from test_player import load_token


class FakeMessage:
    """Minimal stand-in for aiogram's Message: enough for send_track_audio."""

    def __init__(self, bot: Bot, chat_id: int) -> None:
        self.bot = bot
        self.chat = SimpleNamespace(id=chat_id)

    async def answer_audio(self, **kwargs):
        return await self.bot.send_audio(chat_id=self.chat.id, **kwargs)


async def main() -> None:
    chat_id = int(sys.argv[1])
    tg = Bot(load_token(), default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    session = await app.http.get()

    albums = await app.api.albums(session, app.ARTIST_ID)
    pairs = []
    for album_meta in albums:
        album = await app.api.album_tracks(session, album_meta["id"])
        for track in app.api.tracks_of(album):
            if app.library.find(track["title"]):
                pairs.append((album, track))
        if len(pairs) >= 2:
            break
    if len(pairs) < 2:
        print("need two local tracks, found", len(pairs))
        return

    for i, (album, track) in enumerate(pairs):
        await app.clear_audio_messages(tg, chat_id)
        sent = await app.send_track_audio(FakeMessage(tg, chat_id), album, track)
        print(f"sent #{i + 1}: {track['title']} -> message {sent.message_id}")

    print("audio_messages state:", app.audio_messages.get(chat_id))
    print("after final clear:", app.audio_messages.get(chat_id))
    await app.clear_audio_messages(tg, chat_id)
    print("deleted:", not app.audio_messages.get(chat_id))

    await tg.session.close()
    await app.http.close()


if __name__ == "__main__":
    asyncio.run(main())
