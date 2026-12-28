"""Live test of the in-chat player: upload a track, then replay by file_id."""

import asyncio
import json
import time
from pathlib import Path

import aiohttp
from aiogram import Bot
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.types import FSInputFile

import bot as app
from yandex_api import cover_url


def load_token() -> str:
    for line in Path(".env").read_text("utf-8").splitlines():
        key, _, value = line.partition("=")
        if key.strip() == "TELEGRAM_BOT_TOKEN":
            return value.strip()
    raise SystemExit("no token")


async def find_chat(token: str) -> int:
    """Ask Telegram for recent updates (bot is stopped) and take the last chat."""
    async with aiohttp.ClientSession() as s:
        async with s.get(
            f"https://api.telegram.org/bot{token}/getUpdates",
            params={"limit": 20, "offset": -20},
            timeout=aiohttp.ClientTimeout(total=40),
        ) as r:
            data = await r.json()
    chats = []
    for upd in data.get("result", []):
        msg = upd.get("message") or (upd.get("callback_query") or {}).get("message") or {}
        chat = msg.get("chat")
        if chat:
            chats.append((chat["id"], chat.get("type"), chat.get("username")))
    print("chats seen:", chats[-3:])
    if not chats:
        raise SystemExit("no chats in updates")
    return chats[-1][0]


async def main() -> None:
    import sys

    token = load_token()
    chat_id = int(sys.argv[1]) if len(sys.argv) > 1 else await find_chat(token)
    print("chat_id:", chat_id)

    tg = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    session = await app.http.get()

    albums = await app.api.albums(session, app.ARTIST_ID)
    album = await app.api.album_tracks(session, albums[0]["id"])
    track = app.api.tracks_of(album)[0]
    path = app.library.find(track["title"])
    print("track:", track["title"], "| file:", path)

    cover = cover_url(track.get("coverUri") or album.get("coverUri"), "300x300")
    thumb_path = await app.covers.get(session, str(track["id"]), cover)
    print("thumb:", thumb_path, thumb_path.stat().st_size if thumb_path else None, "bytes")

    t0 = time.time()
    sent = await tg.send_audio(
        chat_id=chat_id,
        audio=FSInputFile(path),
        caption=f"{track['title']} — {app.artist_name(album)}\n{album['title']}",
        title=track["title"],
        performer=app.artist_name(album),
        duration=(track.get("durationMs") or 0) // 1000,
        thumbnail=FSInputFile(thumb_path) if thumb_path else None,
    )
    print(f"upload took {time.time() - t0:.1f}s")
    print("file_id:", sent.audio.file_id)
    print("duration:", sent.audio.duration, "title:", sent.audio.title, "performer:", sent.audio.performer)
    print("has thumbnail:", bool(sent.audio.thumbnail))
    app.library.remember(str(track["id"]), sent.audio.file_id, path.stat().st_size)

    t0 = time.time()
    again = await tg.send_audio(
        chat_id=chat_id,
        audio=sent.audio.file_id,
        caption="Повтор по file_id",
        title=track["title"],
        performer=app.artist_name(album),
        duration=(track.get("durationMs") or 0) // 1000,
    )
    print(f"file_id replay took {time.time() - t0:.1f}s")
    print("replay has thumbnail:", bool(again.audio.thumbnail), "| duration:", again.audio.duration)

    await tg.session.close()
    await app.http.close()


if __name__ == "__main__":
    asyncio.run(main())