"""Telegram bot: catalog, in-chat player, favorites and channel news.

Tracks play through Telegram's native audio player: the bot sends the mp3 file
(with cover art, title and performer). Audio comes from a local folder
(MUSIC_DIR) provided by the owner; each file is uploaded once and then reused
by file_id, so repeat plays are instant. Tracks without a local file fall back
to the official Yandex Music page.

The bot also keeps a per-user list of favorite tracks and relays channel posts
from the artist's channel once the bot is added there as an administrator.

Run:  set TELEGRAM_BOT_TOKEN=... && python bot.py
"""

from __future__ import annotations

import asyncio
import logging
import os
from pathlib import Path

from aiogram import BaseMiddleware, Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.exceptions import (
    TelegramBadRequest,
    TelegramForbiddenError,
    TelegramRetryAfter,
)
from aiogram.types import FSInputFile
import aiohttp
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InputMediaPhoto,
    KeyboardButton,
    Message,
    ReplyKeyboardMarkup,
)

from library import CoverCache, TrackLibrary, MUSIC_DIR_DEFAULT
from store import AudioMessagesStore, ChannelState, FavoritesStore, UserStore
from yandex_api import (
    ARTIST_ID_DEFAULT,
    WEB_ALBUM,
    WEB_TRACK,
    Session,
    YandexClient,
    cover_fallback,
    cover_url,
    fmt_duration,
)

def load_dotenv() -> None:
    """Read key=value pairs from .env next to the script (existing env wins)."""
    env_file = Path(__file__).with_name(".env")
    if not env_file.exists():
        return
    for line in env_file.read_text("utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip())


load_dotenv()

ARTIST_ID = int(os.getenv("ARTIST_ID", str(ARTIST_ID_DEFAULT)))
PAGE_SIZE = 6
FAV_PAGE_SIZE = 8
MAX_TRACK_BUTTONS = 30
MAX_ALBUM_TRACKS = 20
CACHE_FILE = Path(__file__).with_name("cache.json")
AUDIO_CACHE = Path(__file__).with_name("audio_cache.json")
COVERS_DIR = Path(__file__).with_name("covers")
MUSIC_DIR = Path(os.getenv("MUSIC_DIR") or MUSIC_DIR_DEFAULT)
FAVORITES_FILE = Path(__file__).with_name("favorites.json")
USERS_FILE = Path(__file__).with_name("users.json")
CHANNEL_STATE_FILE = Path(__file__).with_name("channel_state.json")
AUDIO_MESSAGES_FILE = Path(__file__).with_name("audio_messages.json")

# The artist's channel. The bot relays its posts to subscribers once it is
# added there as an administrator (otherwise Telegram sends no channel posts).
CHANNEL_USERNAME = os.getenv("CHANNEL_USERNAME", "otsikeyshn")
CHANNEL_CHAT = "@" + CHANNEL_USERNAME  # getChat/getChatMember need the @ prefix
CHANNEL_ID = os.getenv("CHANNEL_ID")  # optional numeric id, e.g. -1002342079478
CHANNEL_URL = f"https://t.me/{CHANNEL_USERNAME}"
YANDEX_ARTIST_URL = f"https://music.yandex.ru/artist/{ARTIST_ID}"
BROADCAST_PAUSE = 0.06  # seconds between sends, keeps us under the rate limit

TYPE_LABELS = {
    "album": "Альбом",
    "single": "Сингл",
    "ep": "EP",
    "track": "Трек",
    "music_video": "Видео",
}

api = YandexClient(cache_path=CACHE_FILE)
http = Session()
dp = Dispatcher()
library = TrackLibrary(music_dir=MUSIC_DIR, cache_path=AUDIO_CACHE)
covers = CoverCache(COVERS_DIR)
favorites = FavoritesStore(FAVORITES_FILE)
users = UserStore(USERS_FILE)
channel_state = ChannelState(CHANNEL_STATE_FILE)
audio_messages = AudioMessagesStore(AUDIO_MESSAGES_FILE)
logger = logging.getLogger("artist-bot")


def truncate_lines(text: str, limit: int) -> str:
    """Cut text to <= limit chars without breaking a URL in the middle."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    newline = cut.rfind("\n")
    if newline > limit * 0.5:
        cut = cut[:newline]
    return cut.rstrip() + "…"


async def show_text_card(callback: CallbackQuery, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Show a text card, replacing a photo card when needed (Telegram can't morph)."""
    msg = callback.message
    if msg.photo:
        try:
            await msg.delete()
        except Exception:
            pass
        await msg.answer(text, reply_markup=keyboard)
        return
    try:
        await msg.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if not is_noop_error(exc):
            raise


# ---------- helpers -------------------------------------------------------


def photo_input(url: str | None, caption: str | None = None) -> InputMediaPhoto | None:
    if not url:
        return None
    return InputMediaPhoto(media=url, caption=caption, parse_mode=ParseMode.HTML)


def is_noop_error(exc: TelegramBadRequest) -> bool:
    """Errors that just mean the message already shows what we asked for."""
    message = str(exc).lower()
    return (
        "message is not modified" in message
        or "canceled by new edit message request" in message
    )


async def answer_callback(callback: CallbackQuery, *args, **kwargs) -> None:
    """callback.answer() that tolerates an expired query (bot restarted mid-click)."""
    try:
        await callback.answer(*args, **kwargs)
    except TelegramBadRequest:
        pass


def artist_name(album: dict) -> str:
    names = [a["name"] for a in album.get("artists", []) if not a.get("composer")]
    return ", ".join(names) or "—"


def cover_of(obj: dict) -> str | None:
    return cover_url(obj.get("coverUri") or (obj.get("cover") or {}).get("uri"))


def main_menu(user_id: int | None = None) -> InlineKeyboardMarkup:
    """Inline menu: catalog, favorites, pinned channel info and social links."""
    news = "🔕 Новости выключены" if user_id and not users.news_enabled(user_id) else "🔔 Новости включены"
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📀 Альбомы и синглы", callback_data="root:albums")],
            [InlineKeyboardButton(text="⭐ Любимые треки", callback_data="fl:0")],
            [InlineKeyboardButton(text="📌 Важное из канала", callback_data="news:pinned")],
            [InlineKeyboardButton(text=news, callback_data="news:toggle")],
            [InlineKeyboardButton(text="📢 Канал", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="🎵 Яндекс Музыка", url=YANDEX_ARTIST_URL)],
        ]
    )


def menu_keyboard() -> ReplyKeyboardMarkup:
    """Persistent bottom menu."""
    return ReplyKeyboardMarkup(
        keyboard=[
            [KeyboardButton(text="📀 Альбомы"), KeyboardButton(text="⭐ Любимые")],
            [KeyboardButton(text="📢 Канал"), KeyboardButton(text="🎵 Яндекс Музыка")],
            [KeyboardButton(text="ℹ️ Меню")],
        ],
        resize_keyboard=True,
    )


def favorite_button(user_id: int, album_id: int, track_id: str) -> InlineKeyboardButton:
    added = favorites.has(user_id, album_id, track_id)
    return InlineKeyboardButton(
        text="💔 Убрать из любимых" if added else "⭐ В любимые",
        callback_data=f"fav:{album_id}-{track_id}",
    )


def track_row(album: dict, track: dict, index: int) -> InlineKeyboardButton:
    return InlineKeyboardButton(
        text=f"{index}. {track['title']}"[:56],
        callback_data=f"t:{album['id']}-{track['id']}",
    )


def track_rows(album: dict, tracks: list[dict]) -> list[list[InlineKeyboardButton]]:
    """One button per track; long track lists are capped to keep the card usable."""
    return [[track_row(album, track, i)] for i, track in enumerate(tracks[:MAX_TRACK_BUTTONS], 1)]


def albums_keyboard(albums: list[dict], page: int) -> InlineKeyboardMarkup:
    start = page * PAGE_SIZE
    rows = [
        [
            InlineKeyboardButton(
                text=f"{i}. {albums[i]['title']}"[:56],
                callback_data=f"al:{albums[i]['id']}",
            )
        ]
        for i in range(start, min(start + PAGE_SIZE, len(albums)))
    ]
    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="← Назад", callback_data=f"pg:{page - 1}"))
    if start + PAGE_SIZE < len(albums):
        nav.append(InlineKeyboardButton(text="Вперёд →", callback_data=f"pg:{page + 1}"))
    if nav:
        rows.append(nav)
    return InlineKeyboardMarkup(inline_keyboard=rows)


def can_play(track: dict) -> bool:
    """A track can be played if we have its file_id or a local mp3 file."""
    return bool(library.file_id(str(track["id"]))) or library.find(track["title"]) is not None


def can_play_item(item: dict) -> bool:
    """Same as can_play() for a favorites entry ({album, track, title})."""
    return bool(library.file_id(str(item["track"]))) or library.find(item["title"]) is not None


def album_view(album: dict) -> tuple[str, str, InlineKeyboardMarkup]:
    """Cover, caption and keyboard for one release."""
    tracks = api.tracks_of(album)
    album_id = album["id"]
    head = [
        f"<b>{album['title']}</b>",
        f"{TYPE_LABELS.get(album.get('type', ''), 'Релиз')} · "
        f"{album.get('year') or '—'} · {artist_name(album)} · {len(tracks)} трек(ов)",
        "",
    ]
    for i, track in enumerate(tracks, 1):
        head.append(f"{i}. {track['title']} · {fmt_duration(track.get('durationMs'))}")

    rows = track_rows(album, tracks)
    playable = sum(1 for t in tracks if can_play(t))
    if playable:
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"▶️ Слушать альбом ({playable})", callback_data=f"pa:{album_id}"
                )
            ]
        )
    rows.append(
        [
            InlineKeyboardButton(
                text="🎧 На Яндекс Музыке", url=WEB_ALBUM.format(id=album_id)
            )
        ]
    )
    rows.append([InlineKeyboardButton(text="← Все альбомы", callback_data="root:albums")])

    caption = "\n".join(head)
    if len(caption) > 900:
        caption = caption[:897] + "…"
    return cover_of(album), caption, InlineKeyboardMarkup(inline_keyboard=rows)


def track_view(
    album: dict, track: dict, user_id: int | None = None
) -> tuple[str, str, InlineKeyboardMarkup]:
    track_id = str(track["id"])
    artists = [a["name"] for a in track.get("artists", []) if not a.get("composer")]
    has_file = can_play(track)

    lines = [f"<b>{track['title']}</b>"]
    if artists:
        lines.append(", ".join(artists))
    lines.append(f"Длительность: {fmt_duration(track.get('durationMs'))}")
    if track.get("contentWarning") == "explicit":
        lines.append("есть маты")
    lines.append("")
    lines.append("▶️ Плеер в чате" if has_file else "🎧 Только на Яндекс Музыке")

    rows = [play_row_for(album, track) if has_file else [
        InlineKeyboardButton(text="🎧 Слушать на Яндекс Музыке", url=WEB_TRACK.format(id=track_id))
    ]]
    if user_id is not None:
        rows.append([favorite_button(user_id, album["id"], track_id)])
    rows.append([InlineKeyboardButton(text="← Треклист", callback_data=f"al:{album['id']}")])

    keyboard = InlineKeyboardMarkup(inline_keyboard=rows)
    return cover_of(track) or cover_of(album), "\n".join(lines), keyboard


def play_row_for(album: dict, track: dict) -> list[InlineKeyboardButton]:
    return [
        InlineKeyboardButton(
            text="▶️ Слушать", callback_data=f"p:{album['id']}-{track['id']}"
        )
    ]


async def edit_card(callback: CallbackQuery, cover: str | None, text: str, keyboard: InlineKeyboardMarkup) -> None:
    """Show a card: edit the current message or replace it when the media type changes."""
    msg = callback.message

    if cover and msg.photo:
        try:
            await msg.edit_media(media=photo_input(cover, text), reply_markup=keyboard)
        except TelegramBadRequest as exc:
            if is_noop_error(exc):
                return
            # Covers occasionally 404 at the requested size — retry with 300x300.
            try:
                await msg.edit_media(
                    media=photo_input(cover_fallback(cover), text), reply_markup=keyboard
                )
            except TelegramBadRequest as retry_exc:
                if not is_noop_error(retry_exc):
                    raise
        return

    if cover:
        # The previous message was text: Telegram cannot turn it into a photo.
        try:
            await msg.delete()
        except Exception:
            pass
        try:
            await msg.answer_photo(photo=cover, caption=text, reply_markup=keyboard)
        except TelegramBadRequest:
            await msg.answer_photo(photo=cover_fallback(cover), caption=text, reply_markup=keyboard)
        return

    try:
        if msg.photo:
            await msg.edit_caption(caption=text, reply_markup=keyboard)
        else:
            await msg.edit_text(text, reply_markup=keyboard)
    except TelegramBadRequest as exc:
        if not is_noop_error(exc):
            raise


# ---------- handlers ------------------------------------------------------


@dp.message(CommandStart())
async def cmd_start(message: Message) -> None:
    users.touch(message.from_user.id, message.from_user.full_name if message.from_user else "")
    await message.answer(
        "Привет! Это плеер и каталог релизов артиста.\n\n"
        "Выбери альбом, затем трек — бот пришлёт аудио, и оно заиграет во "
        "встроенном плеере Telegram. «⭐ В любимые» сохраняет трек в твой "
        "список, а «📌 Важное из канала» показывает закреплённый пост.\n\n"
        "Меню всегда под рукой — кнопки внизу экрана.",
        reply_markup=menu_keyboard(),
    )
    await message.answer("Выбери, что открыть:", reply_markup=main_menu(message.from_user.id))


@dp.message(Command("menu"))
async def cmd_menu(message: Message) -> None:
    users.touch(message.from_user.id, message.from_user.full_name if message.from_user else "")
    await message.answer("Меню:", reply_markup=main_menu(message.from_user.id))


@dp.message(F.text == "ℹ️ Меню")
async def btn_menu(message: Message) -> None:
    await cmd_menu(message)


@dp.message(F.text == "🎵 Яндекс Музыка")
async def btn_yandex(message: Message) -> None:
    await message.answer(
        "🎵 <b>БОЕВОЙ SEXY РОБОТ</b> на Яндекс Музыке:",
        reply_markup=InlineKeyboardMarkup(
            inline_keyboard=[
                [InlineKeyboardButton(text="Открыть Яндекс Музыку", url=YANDEX_ARTIST_URL)],
                [InlineKeyboardButton(text="📢 Канал", url=CHANNEL_URL)],
            ]
        ),
    )


@dp.message(Command("albums"))
@dp.message(F.text == "📀 Альбомы")
async def cmd_albums(message: Message) -> None:
    session = await http.get()
    albums = await api.albums(session, ARTIST_ID)
    if not albums:
        await message.answer("Не удалось получить список релизов. Попробуй позже.")
        return
    await message.answer_photo(
        photo=cover_of(albums[0]),
        caption=f"Релизов: {len(albums)}. Выбери альбом или сингл.",
        reply_markup=albums_keyboard(albums, 0),
    )


@dp.callback_query(F.data == "root:albums")
async def cb_root(callback: CallbackQuery) -> None:
    session = await http.get()
    albums = await api.albums(session, ARTIST_ID)
    if not albums:
        await answer_callback(callback, "Список релизов недоступен", show_alert=True)
        return
    await edit_card(
        callback,
        cover_of(albums[0]),
        f"Релизов: {len(albums)}. Выбери альбом или сингл.",
        albums_keyboard(albums, 0),
    )
    await answer_callback(callback)


@dp.callback_query(F.data.startswith("pg:"))
async def cb_page(callback: CallbackQuery) -> None:
    session = await http.get()
    albums = await api.albums(session, ARTIST_ID)
    page = int(callback.data.split(":", 1)[1])
    page = max(0, min(page, (len(albums) - 1) // PAGE_SIZE))
    await edit_card(
        callback,
        cover_of(albums[page * PAGE_SIZE]),
        f"Релизов: {len(albums)}. Выбери альбом или сингл.",
        albums_keyboard(albums, page),
    )
    await answer_callback(callback)


@dp.callback_query(F.data.startswith("al:"))
async def cb_album(callback: CallbackQuery) -> None:
    album_id = int(callback.data.split(":", 1)[1])
    session = await http.get()
    try:
        album = await api.album_tracks(session, album_id)
    except Exception as exc:
        logger.exception("album %s failed", album_id)
        await answer_callback(callback, f"Не удалось загрузить треклист: {exc}", show_alert=True)
        return
    cover, caption, keyboard = album_view(album)
    await edit_card(callback, cover, caption, keyboard)
    await answer_callback(callback)


@dp.callback_query(F.data.startswith("t:"))
async def cb_track(callback: CallbackQuery) -> None:
    album_id, _, track_id = callback.data.split(":", 1)[1].partition("-")
    session = await http.get()
    try:
        album = await api.album_tracks(session, int(album_id))
    except Exception as exc:
        logger.exception("track %s failed", track_id)
        await answer_callback(callback, f"Не удалось загрузить трек: {exc}", show_alert=True)
        return
    track = next((t for t in api.tracks_of(album) if str(t["id"]) == track_id), None)
    if track is None:
        await answer_callback(callback, "Трек не найден", show_alert=True)
        return
    user_id = callback.from_user.id if callback.from_user else None
    cover, caption, keyboard = track_view(album, track, user_id)
    await edit_card(callback, cover, caption, keyboard)
    await answer_callback(callback)


# ---------- player --------------------------------------------------------


async def clear_audio_messages(bot: Bot, chat_id: int) -> None:
    """Delete the audio messages the bot has posted in this chat."""
    for message_id in audio_messages.take(chat_id):
        try:
            await bot.delete_message(chat_id, message_id)
        except TelegramBadRequest:
            pass  # already deleted by the user or too old
        except Exception:
            logger.debug("could not delete audio message %s", message_id)


async def send_track_audio(message: Message, album: dict, track: dict) -> Message | None:
    """Send a track as a Telegram audio message (native player).

    First playback uploads the mp3 with cover art; the resulting file_id is
    cached, so later plays are instant and use no traffic. The sent message is
    remembered, so the next play can delete it and keep the chat tidy.
    """
    path = library.find(track["title"])
    track_id = str(track["id"])
    file_id = library.file_id(track_id)
    if path is None and not file_id:
        return None  # nothing to send: no local file and no cached file_id

    logger.info("send audio: %s (%s)", track["title"], track["id"])
    performers = [a["name"] for a in track.get("artists", []) if not a.get("composer")]
    performer = ", ".join(performers) or artist_name(album)
    caption = f"{track['title']} — {performer}\n{album['title']}"
    if track.get("contentWarning") == "explicit":
        caption += " · есть маты"

    if file_id:
        sent = await message.answer_audio(
            audio=file_id,
            caption=caption,
            title=track["title"],
            performer=performer,
            duration=_seconds(track.get("durationMs")),
        )
        audio_messages.add(message.chat.id, sent.message_id)
        return sent

    thumbnail = None
    cover = cover_url(track.get("coverUri") or album.get("coverUri"), "300x300")
    if cover:
        session = await http.get()
        thumb_path = await covers.get(session, track_id, cover)
        if thumb_path:
            thumbnail = FSInputFile(thumb_path)

    sent = await message.answer_audio(
        audio=FSInputFile(path),
        caption=caption,
        title=track["title"],
        performer=performer,
        duration=_seconds(track.get("durationMs")),
        thumbnail=thumbnail,
    )
    if sent.audio:
        library.remember(track_id, sent.audio.file_id, path.stat().st_size)
    audio_messages.add(message.chat.id, sent.message_id)
    return sent


def _seconds(ms: int | None) -> int | None:
    return ms // 1000 if ms else None


async def load_track(album_id: int, track_id: str) -> tuple[dict, dict | None]:
    session = await http.get()
    album = await api.album_tracks(session, album_id)
    track = next((t for t in api.tracks_of(album) if str(t["id"]) == track_id), None)
    return album, track


@dp.callback_query(F.data.startswith("pa:"))
async def cb_play_album(callback: CallbackQuery) -> None:
    album_id = int(callback.data.split(":", 1)[1])
    try:
        album, _ = await load_track(album_id, "")
    except Exception as exc:
        logger.exception("album %s play failed", album_id)
        await answer_callback(callback, f"Не удалось загрузить альбом: {exc}", show_alert=True)
        return

    tracks = [t for t in api.tracks_of(album) if can_play(t)][:MAX_ALBUM_TRACKS]
    if not tracks:
        await answer_callback(callback, "В этом альбоме нет локальных файлов", show_alert=True)
        return

    await answer_callback(callback, f"Отправляю {len(tracks)} трек(ов)…")
    await clear_audio_messages(callback.bot, callback.message.chat.id)
    for track in tracks:
        try:
            await send_track_audio(callback.message, album, track)
        except Exception:
            logger.exception("album %s: track %s failed", album_id, track["id"])
        await asyncio.sleep(0.35)


@dp.callback_query(F.data.startswith("p:"))
async def cb_play(callback: CallbackQuery) -> None:
    album_id, _, track_id = callback.data.split(":", 1)[1].partition("-")
    try:
        album, track = await load_track(int(album_id), track_id)
    except Exception as exc:
        logger.exception("track %s play failed", track_id)
        await answer_callback(callback, f"Не удалось загрузить трек: {exc}", show_alert=True)
        return
    if track is None:
        await answer_callback(callback, "Трек не найден", show_alert=True)
        return
    if not can_play(track):
        await answer_callback(callback, "Файла нет в библиотеке", show_alert=True)
        return

    await answer_callback(callback, "Загружаю…")
    await clear_audio_messages(callback.bot, callback.message.chat.id)
    try:
        await send_track_audio(callback.message, album, track)
    except Exception as exc:
        logger.exception("track %s send failed", track_id)
        await callback.message.answer(f"Не удалось отправить трек: {exc}")


@dp.message(Command("library"))
async def cmd_library(message: Message) -> None:
    library.reload()
    total = library.count()
    cached = len(library.file_ids)
    await message.answer(
        f"📁 Папка: <code>{library.music_dir}</code>\n"
        f"Файлов в библиотеке: {total}\n"
        f"Загружено в Telegram: {cached}"
    )


@dp.message(Command("rescan"))
async def cmd_rescan(message: Message) -> None:
    count = library.reload()
    await message.answer(f"Пересканировал папку: {count} файл(ов).")


# ---------- favorites -----------------------------------------------------


def favorites_keyboard(user_id: int, page: int) -> tuple[str, InlineKeyboardMarkup]:
    """Caption and keyboard for one page of the user's favorites."""
    items = favorites.list(user_id)
    start = page * FAV_PAGE_SIZE
    chunk = items[start : start + FAV_PAGE_SIZE]

    rows = [
        [
            InlineKeyboardButton(
                text=f"▶️ {item['title']}"[:56],
                callback_data=f"p:{item['album']}-{item['track']}",
            ),
            InlineKeyboardButton(text="❌", callback_data=f"fav:{item['album']}-{item['track']}"),
        ]
        for item in chunk
    ]

    playable = sum(1 for i in items if can_play_item(i))
    if playable:
        rows.append(
            [InlineKeyboardButton(text=f"▶️ Слушать все ({playable})", callback_data="fplay")]
        )
    if items:
        rows.append([InlineKeyboardButton(text="🗑 Очистить список", callback_data="fclear")])

    nav = []
    if page > 0:
        nav.append(InlineKeyboardButton(text="← Назад", callback_data=f"fl:{page - 1}"))
    if start + FAV_PAGE_SIZE < len(items):
        nav.append(InlineKeyboardButton(text="Вперёд →", callback_data=f"fl:{page + 1}"))
    if nav:
        rows.append(nav)
    rows.append([InlineKeyboardButton(text="← Меню", callback_data="root:menu")])

    caption = (
        f"⭐ Любимые треки ({len(items)})\n\n"
        "▶️ — слушать, ❌ — убрать из списка.\n"
        "Добавляй треки кнопкой «⭐ В любимые» на карточке."
    )
    return caption, InlineKeyboardMarkup(inline_keyboard=rows)


async def show_favorites(message: Message, page: int = 0) -> None:
    items = favorites.list(message.from_user.id)
    if not items:
        await message.answer(
            "⭐ Пока пусто.\n\nОткрой альбом, выбери трек и нажми «⭐ В любимые» — "
            "он появится здесь.",
            reply_markup=main_menu(message.from_user.id),
        )
        return
    page = max(0, min(page, (len(items) - 1) // FAV_PAGE_SIZE))
    caption, keyboard = favorites_keyboard(message.from_user.id, page)
    await message.answer(caption, reply_markup=keyboard)


@dp.message(F.text == "⭐ Любимые")
@dp.message(Command("favorites"))
async def cmd_favorites(message: Message) -> None:
    await show_favorites(message)


@dp.callback_query(F.data == "root:menu")
async def cb_menu(callback: CallbackQuery) -> None:
    await show_text_card(callback, "Меню:", main_menu(callback.from_user.id))
    await answer_callback(callback)


@dp.callback_query(F.data.startswith("fl:"))
async def cb_favorites(callback: CallbackQuery) -> None:
    page = int(callback.data.split(":", 1)[1])
    caption, keyboard = favorites_keyboard(callback.from_user.id, page)
    await show_text_card(callback, caption, keyboard)
    await answer_callback(callback)


@dp.callback_query(F.data.startswith("fav:"))
async def cb_favorite(callback: CallbackQuery) -> None:
    album_id, _, track_id = callback.data.split(":", 1)[1].partition("-")
    user_id = callback.from_user.id
    session = await http.get()
    try:
        album = await api.album_tracks(session, int(album_id))
    except Exception:
        await answer_callback(callback, "Не удалось загрузить трек", show_alert=True)
        return
    track = next((t for t in api.tracks_of(album) if str(t["id"]) == track_id), None)
    if track is None:
        await answer_callback(callback, "Трек не найден", show_alert=True)
        return

    added = favorites.toggle(user_id, int(album_id), track_id, track["title"])
    await answer_callback(callback, "Добавлено в любимые ⭐" if added else "Убрано из любимых")

    # Refresh whichever view the user is in: track card or favorites list.
    if callback.message.text and callback.message.text.startswith("⭐ Любимые"):
        caption, keyboard = favorites_keyboard(user_id, 0)
        await show_text_card(callback, caption, keyboard)
        return
    cover, caption, keyboard = track_view(album, track, user_id)
    await edit_card(callback, cover, caption, keyboard)


@dp.callback_query(F.data == "fclear")
async def cb_clear_favorites(callback: CallbackQuery) -> None:
    removed = favorites.clear(callback.from_user.id)
    await answer_callback(callback, f"Удалено: {removed}")
    caption, keyboard = favorites_keyboard(callback.from_user.id, 0)
    await show_text_card(callback, caption, keyboard)


@dp.callback_query(F.data == "fplay")
async def cb_play_favorites(callback: CallbackQuery) -> None:
    items = [i for i in favorites.list(callback.from_user.id) if can_play_item(i)]
    if not items:
        await answer_callback(callback, "Нет треков с локальными файлами", show_alert=True)
        return
    await answer_callback(callback, f"Отправляю {len(items)} трек(ов)…")
    await clear_audio_messages(callback.bot, callback.message.chat.id)
    for item in items[:MAX_ALBUM_TRACKS]:
        try:
            album = await api.album_tracks(await http.get(), item["album"])
            track = next(
                (t for t in api.tracks_of(album) if str(t["id"]) == item["track"]), None
            )
            if track:
                await send_track_audio(callback.message, album, track)
        except Exception:
            logger.exception("favorite %s failed", item)
        await asyncio.sleep(BROADCAST_PAUSE)


# ---------- channel -------------------------------------------------------


def is_channel(chat) -> bool:
    if CHANNEL_ID and str(chat.id) == str(CHANNEL_ID):
        return True
    username = (chat.username or "").lower()
    return bool(username) and username == CHANNEL_USERNAME.lower()


async def channel_card(bot: Bot) -> tuple[str, InlineKeyboardMarkup]:
    """Channel title, description and the pinned post as a text card."""
    chat = await bot.get_chat(CHANNEL_CHAT)
    lines = [f"<b>{chat.title}</b>"]
    if chat.description:
        lines.append(chat.description)
    pinned = getattr(chat, "pinned_message", None)
    if pinned is not None and pinned.text:
        text = pinned.text.strip()
        if len(text) > 900:
            text = truncate_lines(text, 900)
        lines.append("")
        lines.append("📌 <b>Закреплённый пост</b>")
        lines.append(text)

    keyboard = InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text="📢 Открыть канал", url=CHANNEL_URL)],
            [InlineKeyboardButton(text="🎵 Яндекс Музыка", url=YANDEX_ARTIST_URL)],
            [InlineKeyboardButton(text="← Меню", callback_data="root:menu")],
        ]
    )
    return "\n".join(lines), keyboard


@dp.message(F.text == "📢 Канал")
@dp.message(Command("channel"))
async def cmd_channel(message: Message) -> None:
    try:
        text, keyboard = await channel_card(message.bot)
    except Exception as exc:
        await message.answer(
            f"Канал: {CHANNEL_URL}\nЯндекс Музыка: {YANDEX_ARTIST_URL}\n"
            f"(не удалось загрузить описание: {exc})"
        )
        return
    await message.answer(text, reply_markup=keyboard)


@dp.callback_query(F.data == "news:pinned")
async def cb_channel_pinned(callback: CallbackQuery) -> None:
    try:
        text, keyboard = await channel_card(callback.bot)
    except Exception as exc:
        await answer_callback(callback, f"Канал недоступен: {exc}", show_alert=True)
        return
    await show_text_card(callback, text, keyboard)
    await answer_callback(callback)


@dp.callback_query(F.data == "news:toggle")
async def cb_toggle_news(callback: CallbackQuery) -> None:
    enabled = users.toggle_news(callback.from_user.id)
    await answer_callback(
        callback,
        "Новости канала включены 🔔" if enabled else "Новости канала выключены 🔕",
    )
    await callback.message.edit_reply_markup(reply_markup=main_menu(callback.from_user.id))


@dp.channel_post()
async def on_channel_post(message: Message, bot: Bot) -> None:
    """Relay a new channel post to every user who has news enabled."""
    if not is_channel(message.chat):
        return
    subscribers = users.subscribers()
    channel_state.set("last_post_id", message.message_id)
    channel_state.set("last_post_date", message.date)
    logger.info("channel post %s -> %s subscribers", message.message_id, len(subscribers))

    for user_id in subscribers:
        try:
            await bot.copy_message(
                chat_id=user_id,
                from_chat_id=message.chat.id,
                message_id=message.message_id,
            )
        except TelegramForbiddenError:
            users.set_news(user_id, False)  # user blocked the bot
        except TelegramRetryAfter as exc:
            await asyncio.sleep(exc.retry_after + 1)
        except Exception:
            logger.exception("relay to %s failed", user_id)
        await asyncio.sleep(BROADCAST_PAUSE)


@dp.message(Command("news"))
async def cmd_news(message: Message) -> None:
    """Report whether the bot can actually see channel posts."""
    from aiogram.exceptions import TelegramAPIError

    lines = [f"Канал: {CHANNEL_URL}", f"Подписчиков на новости: {len(users.subscribers())}"]
    try:
        member = await message.bot.get_chat_member(CHANNEL_CHAT, message.bot.id)
        lines.append(f"Статус бота в канале: {member.status}")
        lines.append("Посты канала приходят в бота — рассылка работает.")
    except TelegramAPIError as exc:
        lines.append(f"Статус бота в канале: неизвестен ({exc})")
        lines.append(
            "Чтобы бот рассылал посты, добавь его администратором канала:\n"
            "Управление каналом → Администраторы → Добавить администратора → "
            f"@{message.bot.username}"
        )
    await message.answer("\n".join(lines))


def load_token() -> str:
    """TELEGRAM_BOT_TOKEN from the environment, falling back to .env."""
    token = os.getenv("TELEGRAM_BOT_TOKEN")
    if token:
        return token
    env_file = Path(__file__).with_name(".env")
    if env_file.exists():
        for line in env_file.read_text("utf-8").splitlines():
            key, _, value = line.partition("=")
            if key.strip() == "TELEGRAM_BOT_TOKEN":
                return value.strip()
    raise SystemExit("Задай переменную окружения TELEGRAM_BOT_TOKEN или .env")


class ChatLogMiddleware(BaseMiddleware):
    """Logs who is using the bot and remembers every user for news broadcasts."""

    async def __call__(self, handler, event, data):
        try:
            message = getattr(event, "message", None)
            if message is None:
                callback = getattr(event, "callback_query", None)
                message = getattr(callback, "message", None)
            if message is not None and message.chat.type == "private":
                users.touch(message.chat.id, message.chat.full_name or "")
                detail = ""
                if getattr(event, "callback_query", None):
                    detail = f" cb={event.callback_query.data!r}"
                elif message.text:
                    detail = f" text={message.text!r}"
                logger.info("update from chat %s (%s)%s", message.chat.id, message.chat.type, detail)
        except Exception:  # logging must never break handling
            pass
        return await handler(event, data)


async def start_health_server():
    """Serve a tiny HTTP endpoint when PORT is set (cloud hosting health checks).

    Free hosting plans that sleep on inactivity need an external ping to stay
    awake; this endpoint gives pingers something to call. Returns the runner.
    """
    port = os.getenv("PORT")
    if not port:
        return None
    from aiohttp import web

    async def health(_request):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", int(port))
    await site.start()
    logger.info("health server listening on :%s", port)
    return runner


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    token = load_token()
    dp.update.outer_middleware(ChatLogMiddleware())

    # Telegram is blocked in some networks: TELEGRAM_PROXY (or HTTPS_PROXY)
    # routes the bot through a VPN/proxy, e.g. http://127.0.0.1:7890.
    proxy = os.getenv("TELEGRAM_PROXY") or os.getenv("HTTPS_PROXY")
    if proxy:
        logger.info("using proxy: %s", proxy)

    # Long timeout: uploading a 15-20 MB mp3 over a slow link takes a while.
    tg_session = AiohttpSession(proxy=proxy, timeout=600)
    tg = Bot(token, default=DefaultBotProperties(parse_mode=ParseMode.HTML), session=tg_session)
    health_runner = await start_health_server()
    try:
        await dp.start_polling(tg)
    finally:
        if health_runner is not None:
            await health_runner.cleanup()
        await tg.session.close()
        await http.close()


if __name__ == "__main__":
    asyncio.run(main())
