"""Read the Spotify library into the store. Nothing on Spotify is ever changed."""
import html

import requests
from spotipy.exceptions import SpotifyException

from common import StopRun, bar, how, say, wait
from covers import save_covers

MAX_ATTEMPTS = 6
MAX_WAIT = 300  # seconds; a longer wait means stop and resume later


class NeedsPremium(StopRun):
    """Spotify answers only to apps whose owner has Premium."""


def _call(function, *args, unreadable_ok: bool = False, **kwargs) -> dict | None:
    """Call Spotify with retries. unreadable_ok=True returns None if this one thing may not be read."""
    for attempt in range(MAX_ATTEMPTS):
        try:
            return function(*args, **kwargs)
        except SpotifyException as e:
            if e.http_status == 429:
                seconds = int(e.headers.get("Retry-After") or 5 * 2**attempt)
                if e.reason == "QUOTA_EXCEEDED" or seconds > MAX_WAIT:
                    raise StopRun(f"Spotify quota reached. Try again in about {max(1, seconds // 60)} min.") from e
                wait(seconds + 1, "Spotify rate limit")
            elif e.http_status >= 500:
                wait(5 * 2**attempt, f"Spotify error {e.http_status}")
            elif e.http_status == 403 and "premium" in e.msg.lower():
                raise NeedsPremium(
                    "Spotify is locked: it needs an active Premium subscription on the account that created the app.\n"
                    "After a change of subscription, it can take a few hours to unlock."
                ) from e
            elif unreadable_ok and e.http_status in (403, 404):
                return None
            elif e.http_status in (401, 403):
                raise StopRun(
                    f"Spotify refused access ({e.http_status}): {e.msg}\n"
                    "If someone else created the app, they must add you under User Management in the dashboard.\n"
                    f"Then use: {how('setup spotify')}"
                ) from e
            else:
                raise
        except (requests.ConnectionError, requests.Timeout):
            wait(5 * 2**attempt, "Spotify connection problem")
    raise StopRun("Spotify is not responding. Try again later.")


def check_access(sp) -> int:
    """The number of liked songs, or NeedsPremium.

    Spotify no longer tells apps which subscription someone has. It refuses every request
    if the owner of the app has no Premium, so a small request gives the answer.
    """
    return _call(sp.current_user_saved_tracks, limit=1)["total"]


# --- turning Spotify's answers into rows ------------------------------------------------


def _artists(entry: dict) -> list[str]:
    return [a["name"] for a in entry.get("artists") or [] if a.get("name")]


def parse_track(track: dict | None) -> dict | None:
    """None for podcast episodes and songs that no longer exist."""
    if not track or track.get("type", "track") != "track":
        return None
    # Files from your own computer have no id, but their tags are enough to search with.
    track_id = track.get("id") or (track.get("uri") if track.get("is_local") else None)
    if not track_id:
        return None
    return {
        "id": track_id,
        "title": track.get("name") or "",
        "artists": _artists(track),
        "album": (track.get("album") or {}).get("name") or "",
        "duration": round((track.get("duration_ms") or 0) / 1000),
        "explicit": None if track.get("is_local") else int(bool(track.get("explicit"))),
        "isrc": (track.get("external_ids") or {}).get("isrc") or "",
    }


def parse_album(album: dict | None) -> dict | None:
    if not album or not album.get("id"):
        return None
    songs = (album.get("tracks") or {}).get("items") or []
    return {
        "id": album["id"],
        "title": album.get("name") or "",
        "artists": _artists(album),
        "explicit": int(any(s.get("explicit") for s in songs)) if songs else None,
        "year": int((album.get("release_date") or "0")[:4]),
        "tracks": album.get("total_tracks") or 0,
    }


# --- everything saved: songs, albums, podcasts, episodes ----------------------------------------------------------


def _sync_saved(store, kind: str, label: str, fetch, parse, full: bool) -> int:
    """Read newest first and return Spotify's total.

    After the first time only new entries are read, unless the totals show that
    something was also removed.
    """
    known = store.library_ids(kind)
    previous = store.spotify_total(kind)
    quick = not full and previous is not None
    entries: list[dict] = []
    offset = 0
    with bar(label=label, total=previous or 0) as progress:
        while True:
            page = _call(fetch, limit=50, offset=offset)
            total = progress.total = page["total"]
            for saved in page["items"]:
                entry = parse(saved)
                if quick and entry and entry["id"] in known:
                    if total == previous + len(entries):
                        store.save_library(kind, entries, total, complete=False)
                        progress.update(total - progress.n)
                        return total
                    quick = False  # something was removed too: read everything
                if entry:
                    entries.append(entry)
            offset += len(page["items"])
            progress.update(len(page["items"]))
            if not page["items"] or not page.get("next"):
                break
    if offset < total:  # never treat a cut-off list as the whole library: it would drop progress
        raise StopRun(f"Spotify returned only {offset} of {total}. Run again.")
    store.save_library(kind, entries, total, complete=True)
    return total


def sync_songs(sp, store, full: bool = False) -> int:
    def parse(saved):
        return parse_track(saved.get("track") or saved.get("item"))

    return _sync_saved(store, "song", "Reading liked songs", sp.current_user_saved_tracks, parse, full)


def sync_albums(sp, store, full: bool = False) -> int:
    def parse(saved):
        return parse_album(saved.get("album") or saved.get("item"))

    return _sync_saved(store, "album", "Reading albums", sp.current_user_saved_albums, parse, full)


def sync_podcasts(sp, store, full: bool = False) -> int:
    def parse(saved):
        show = saved.get("show") or {}
        publisher = show.get("publisher")  # being phased out by Spotify, only used for display
        return show.get("id") and {
            "id": show["id"],
            "title": show.get("name") or "",
            "artists": [publisher] if publisher else [],
        }

    return _sync_saved(store, "podcast", "Reading podcasts", sp.current_user_saved_shows, parse, full)


def sync_episodes(sp, store, full: bool = False) -> int:
    def parse(saved):
        episode = saved.get("episode") or {}
        show = (episode.get("show") or {}).get("name")
        return episode.get("id") and {
            "id": episode["id"],
            "title": episode.get("name") or "",
            "artists": [show] if show else [],
            "duration": round((episode.get("duration_ms") or 0) / 1000),
        }

    return _sync_saved(store, "episode", "Reading episodes", sp.current_user_saved_episodes, parse, full)


def sync_audiobooks(sp, store, full: bool = False) -> int:
    """YouTube Music has no audiobooks, so they are only listed in a report."""
    books: list[dict] = []
    while True:
        # spotipy has no function for this one. Countries without audiobooks may get an error.
        page = _call(sp._get, "me/audiobooks", limit=50, offset=len(books), unreadable_ok=True)
        entries = (page or {}).get("items") or []
        for entry in entries:
            book = (entry or {}).get("audiobook") or entry or {}
            authors = ", ".join(a["name"] for a in book.get("authors") or [] if a.get("name"))
            url = (book.get("external_urls") or {}).get("spotify") or ""
            books.append({"name": book.get("name") or "", "authors": authors, "url": url})
        if not entries or not page.get("next"):
            break
    store.set_audiobooks(books)
    return len(books)


# --- followed artists --------------------------------------------------------------------------


def sync_artists(sp, store, full: bool = False) -> int:
    """Spotify lists these in no useful order, so they are always read in full."""
    entries: list[dict] = []
    after = None
    with bar(label="Reading artists", total=0) as progress:
        while True:
            page = _call(sp.current_user_followed_artists, limit=50, after=after)["artists"]
            entries += [{"id": a["id"], "title": a["name"]} for a in page["items"] if a and a.get("id")]
            progress.total = max(page.get("total") or 0, len(entries))
            progress.update(len(page["items"]))
            after = (page.get("cursors") or {}).get("after")
            if not after or not page["items"]:
                break
    if len(entries) < progress.total:
        raise StopRun(f"Spotify returned only {len(entries)} of {progress.total} artists. Run again.")
    store.save_library("artist", entries, len(entries), complete=True)
    return len(entries)


# --- playlists -----------------------------------------------------------------------------------


def _read_playlist(sp, playlist_id: str) -> tuple[list[dict], int] | None:
    """Songs and the number of entries left out, or None if Spotify does not let apps read it."""
    songs: list[dict] = []
    left_out = offset = 0
    while True:
        page = _call(sp.playlist_items, playlist_id, limit=100, offset=offset, unreadable_ok=True)
        if page is None or "items" not in page:
            return None
        for entry in page["items"]:
            track = (entry or {}).get("item") or (entry or {}).get("track")
            if song := parse_track(track):
                songs.append(song)
            else:
                left_out += 1
        offset += len(page["items"])
        if not page["items"] or not page.get("next"):
            break
    if offset < page.get("total", offset):
        raise StopRun(f"Spotify returned only {offset} of {page['total']} playlist songs. Run again.")
    return songs, left_out


def sync_playlists(sp, store, full: bool = False) -> int:
    """Only playlists that changed since the last time are read again."""
    found: list[dict] = []
    offset = 0
    while True:
        page = _call(sp.current_user_playlists, limit=50, offset=offset)
        found += [p for p in page["items"] if p and p.get("id")]
        offset += len(page["items"])
        if not page["items"] or not page.get("next"):
            break
    if offset < page["total"]:
        raise StopRun(f"Spotify returned only {offset} of {page['total']} playlists. Run again.")

    known = store.snapshots()
    blocked = []
    for position, p in enumerate(bar(found, "Reading playlists") if found else []):
        snapshot = p.get("snapshot_id") or ""
        if not full and snapshot and known.get(p["id"]) == snapshot:
            continue
        info = {
            "id": p["id"],
            "position": position,
            "name": p.get("name") or "Untitled",
            "description": html.unescape(p.get("description") or ""),
            "snapshot": snapshot,
        }
        content = _read_playlist(sp, p["id"])
        if content is None:
            blocked.append(info["name"])
            store.save_playlist(info, [], blocked=True)
        else:
            store.save_playlist(info, *content)
    store.keep_playlists({p["id"] for p in found})
    save_covers(store, found, full)
    if blocked:
        say(f"  Spotify does not let apps read these, because someone else owns them: {', '.join(blocked)}")
        say(f"  You can copy them to playlists of your own, step by step: {how('copy')}")
    return len(found)
