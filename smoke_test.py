"""Smoke test over the whole catalog: albums, tracks, covers, rendered cards."""

import asyncio

import aiohttp

import bot
from yandex_api import cover_url


async def main() -> None:
    client = bot.api
    session = await bot.http.get()

    albums = await client.albums(session, bot.ARTIST_ID)
    print(f"albums: {len(albums)}")

    bad_covers: list[str] = []
    total_tracks = 0
    for album in albums:
        cover = bot.cover_of(album)
        if cover:
            async with session.get(cover) as resp:
                if resp.status != 200:
                    bad_covers.append(f"album {album['id']} {cover}")

        full = await client.album_tracks(session, album["id"])
        tracks = client.tracks_of(full)
        total_tracks += len(tracks)
        _, caption, keyboard = bot.album_view(full)
        buttons = [b for row in keyboard.inline_keyboard for b in row]
        track_buttons = [b for b in buttons if (b.callback_data or "").startswith("t:")]
        assert len(track_buttons) == min(len(tracks), bot.MAX_TRACK_BUTTONS), album["id"]
        assert len(caption) <= 1024, (album["id"], len(caption))
        print(
            f"  {album['id']:<10} {len(tracks):>2} tracks, {len(buttons)} buttons, "
            f"caption {len(caption):>4} chars  {album['title'][:40]}"
        )

        for track in tracks:
            tcover = bot.cover_of(track)
            if tcover:
                async with session.get(tcover) as resp:
                    if resp.status != 200:
                        bad_covers.append(f"track {track['id']} {tcover}")

    print(f"\ntotal tracks: {total_tracks}")
    print(f"broken covers: {len(bad_covers)}")
    for item in bad_covers[:10]:
        print("  !", item)

    # deepest album -> exercise both card renderers
    deepest = max(albums, key=lambda a: len(client.tracks_of(a)))
    full = await client.album_tracks(session, deepest["id"])
    tracks = client.tracks_of(full)
    cover, caption, keyboard = bot.album_view(full)
    print(f"\n=== album card: {deepest['title']} ({len(tracks)} tracks) ===")
    print(caption)
    print("buttons:")
    for row in keyboard.inline_keyboard:
        for b in row:
            print(f"  [{b.text}] -> {b.callback_data or b.url}")

    cover, caption, keyboard = bot.track_view(full, tracks[0])
    print(f"\n=== track card: {tracks[0]['title']} ===")
    print(caption)
    for row in keyboard.inline_keyboard:
        for b in row:
            print(f"  [{b.text}] -> {b.callback_data or b.url}")

    # callback payloads must fit Telegram's 64-byte limit
    for album in albums:
        for track in client.tracks_of(await client.album_tracks(session, album["id"])):
            data = f"t:{album['id']}-{track['id']}"
            assert len(data.encode()) <= 64, data
    print("\nall callback payloads within 64 bytes")

    print("sample cover url:", cover_url(albums[0].get("coverUri")))
    await bot.http.close()


if __name__ == "__main__":
    asyncio.run(main())