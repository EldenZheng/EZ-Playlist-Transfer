"""Spotify and YouTube Music access, with pacing and retries in one place."""
import json
import random
import re
import time

import requests
from spotipy.exceptions import SpotifyException
from ytmusicapi.exceptions import YTMusicServerError

from config import MAX_ALTERNATIVES
from matcher import Candidate, Song, core_title, rank

MAX_ATTEMPTS = 6
MAX_WAIT = 300  # seconds; a longer wait means stop and resume later


class StopRun(Exception):
    """The run cannot continue now. Progress is saved; the message says what to do."""


def _wait(seconds: float, why: str) -> None:
    print(f"  {why}; waiting {seconds:.0f}s")
    time.sleep(seconds)


# --- Spotify ---------------------------------------------------------------------


def _spotify_page(sp, offset: int) -> dict:
    for attempt in range(MAX_ATTEMPTS):
        try:
            return sp.current_user_saved_tracks(limit=50, offset=offset)
        except SpotifyException as e:
            if e.http_status == 429:
                wait = int(e.headers.get("Retry-After") or 5 * 2**attempt)
                if e.reason == "QUOTA_EXCEEDED" or wait > MAX_WAIT:
                    raise StopRun(f"Spotify quota reached. Try again in about {max(1, wait // 60)} min.") from e
                _wait(wait + 1, "Spotify rate limit")
            elif e.http_status >= 500:
                _wait(5 * 2**attempt, f"Spotify error {e.http_status}")
            elif e.http_status in (401, 403):
                raise StopRun(
                    f"Spotify refused access ({e.http_status}): {e.msg}\n"
                    "Check that the app owner has Premium and that your account is listed under\n"
                    "User Management in the dashboard, then run: python migrate.py setup spotify"
                ) from e
            else:
                raise
        except (requests.ConnectionError, requests.Timeout):
            _wait(5 * 2**attempt, "Spotify connection problem")
    raise StopRun("Spotify is not responding. Try again later.")


def _parse_saved(item: dict) -> dict | None:
    track = item.get("track") or item.get("item")
    if not track or not track.get("id"):
        return None
    return {
        "id": track["id"],
        "title": track.get("name") or "",
        "artists": [a["name"] for a in track.get("artists", []) if a.get("name")],
        "album": (track.get("album") or {}).get("name") or "",
        "duration": round((track.get("duration_ms") or 0) / 1000),
        "explicit": int(bool(track.get("explicit"))),
        "isrc": (track.get("external_ids") or {}).get("isrc") or "",
    }


def sync_spotify(sp, store, full: bool = False) -> int:
    """Read liked songs into the store and return Spotify's total.

    After the first time only new likes are read, unless the totals show that
    something was also removed.
    """
    known = store.known_ids()
    previous = store.spotify_total()
    quick = not full and previous is not None
    items: list[dict] = []
    offset = 0
    while True:
        page = _spotify_page(sp, offset)
        total = page["total"]
        for item in page["items"]:
            track = _parse_saved(item)
            if quick and track and track["id"] in known:
                if total == previous + len(items):
                    store.save_library(items, total, complete=False)
                    return total
                quick = False  # likes were removed too: read everything
            if track:
                items.append(track)
        offset += len(page["items"])
        print(f"\r  Spotify: {min(offset, total)}/{total}", end="", flush=True)
        if not page["items"] or not page.get("next"):
            break
    print()
    if offset < total:  # never treat a cut-off list as the whole library: it would drop progress
        raise StopRun(f"Spotify returned only {offset} of {total} songs. Run again.")
    store.save_library(items, total, complete=True)
    return total


# --- YouTube Music -----------------------------------------------------------------


def to_candidate(item: dict) -> Candidate | None:
    if not item.get("videoId") or item.get("isAvailable") is False:
        return None
    return Candidate(
        title=item.get("title") or "",
        artists=[a["name"] for a in item.get("artists") or [] if a.get("name")],
        album=(item.get("album") or {}).get("name") or "",
        duration=item.get("duration_seconds") or 0,
        explicit=item.get("isExplicit"),
        video_id=item["videoId"],
        is_song=item.get("videoType") in (None, "MUSIC_VIDEO_TYPE_ATV"),
    )


class YouTubeMusic:
    """Wraps ytmusicapi. Slows down for good each time YouTube pushes back."""

    def __init__(self, api, search_delay: float = 0.0, like_delay: float = 0.0):
        self.api = api
        self.search_delay = search_delay
        self.like_delay = like_delay

    def _call(self, delay: float, function, *args, **kwargs):
        time.sleep(delay * random.uniform(0.7, 1.3))
        for attempt in range(MAX_ATTEMPTS):
            try:
                return function(*args, **kwargs)
            except YTMusicServerError as e:
                found = re.search(r"HTTP (\d+)", str(e))
                code = int(found[1]) if found else 0
                if code in (401, 403):
                    raise StopRun(
                        f"YouTube Music refused access ({code}). The saved login probably expired.\n"
                        "Run: python migrate.py setup youtube"
                    ) from e
                if code != 429 and code < 500:
                    raise
                why = "YouTube Music rate limit" if code == 429 else f"YouTube Music error {code}"
            except json.JSONDecodeError:
                why = "YouTube Music sent an unreadable reply"  # usually its "unusual traffic" page
            except (requests.ConnectionError, requests.Timeout):
                why = "YouTube Music connection problem"
            self.search_delay = min(self.search_delay * 1.5, 5)
            self.like_delay = min(self.like_delay * 1.5, 10)
            if attempt < MAX_ATTEMPTS - 1:
                _wait(min(MAX_WAIT, 10 * 2**attempt) * random.uniform(1, 1.3), why)
        raise StopRun("YouTube Music keeps refusing requests. Wait an hour or so, then run again.")

    def account_name(self) -> str:
        try:
            return self._call(0, self.api.get_account_info)["accountName"]
        except (KeyError, IndexError, TypeError) as e:  # logged-out replies have no account block
            raise StopRun("The YouTube Music login is not valid. Run: python migrate.py setup youtube") from e

    def liked(self) -> list[Candidate]:
        try:
            tracks = self._call(0, self.api.get_liked_songs, limit=None)["tracks"]
        except KeyError as e:
            if "musicPlaylistShelfRenderer" not in str(e):
                raise
            tracks = []  # ytmusicapi fails this way when there are no likes yet
        return [
            Candidate(
                title=t.get("title") or "",
                artists=[a["name"] for a in t.get("artists") or [] if a.get("name")],
                album=(t.get("album") or {}).get("name") or "",
                duration=t.get("duration_seconds") or 0,
                video_id=t["videoId"],
            )
            for t in tracks
            if t.get("videoId")
        ]

    def like(self, video_id: str) -> None:
        self._call(self.like_delay, self.api.rate_song, video_id, "LIKE")

    def search(self, query: str, kind: str = "songs") -> list[Candidate]:
        results = self._call(self.search_delay, self.api.search, query, filter=kind, limit=20)
        return [c for c in map(to_candidate, results) if c]

    def find(self, song: Song, limit: int = MAX_ALTERNATIVES) -> list[Candidate]:
        """Best matches first. Widens the search only while there is no confident match."""
        artist = song.artists[0] if song.artists else ""
        simple = core_title(song.title)
        searches = [
            (f"{song.title} {artist}", "songs"),
            (f"{simple} {artist} {song.album}", "songs"),
            (f"{simple} {artist}", "videos"),
            (simple, "songs"),
        ]
        found: list[Candidate] = []
        for query, kind in searches:
            found += self.search(query.strip(), kind)
            ranked = rank(song, found, limit)
            if ranked and ranked[0].auto:
                break
        return ranked
