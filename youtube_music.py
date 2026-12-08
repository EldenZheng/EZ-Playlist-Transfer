"""YouTube Music access: searching, reading the library, and adding to it, with pacing and retries."""
import json
import random
import re
import time

import requests
from ytmusicapi.exceptions import YTMusicGatedError, YTMusicServerError

from common import StopRun, wait
from config import MAX_ALTERNATIVES
from matcher import Candidate, Song, best_first, core_title, rank

MAX_ATTEMPTS = 6
MAX_WAIT = 300  # seconds

_FILTERS = {"song": "songs", "video": "videos", "album": "albums", "artist": "artists"}
_GATED = "YouTube asked for a confirmation in the app, so it may be limiting your account for now. Try again tomorrow."


class Refused(Exception):
    """YouTube Music does not accept this one thing."""


class LimitReached(Exception):
    """YouTube allows no more of this action for some hours, for example too many subscriptions."""


def _names(entry: dict) -> list[str]:
    return [a["name"] for a in entry.get("artists") or [] if a.get("name")]


def to_candidate(entry: dict, kind: str = "song") -> Candidate | None:
    """Turn a search result or library entry into a candidate."""
    if kind == "artist":
        channel = (entry.get("browseId") or "").removeprefix("MPLA")  # the library adds this prefix
        return Candidate(title=entry.get("artist") or "", id=channel, kind="artist") if channel else None
    if kind == "album":
        year = str(entry.get("year") or "")
        return Candidate(
            title=entry.get("title") or "",
            artists=_names(entry),
            explicit=entry.get("isExplicit"),
            year=int(year) if year.isdigit() else 0,
            id=entry.get("browseId") or "",
            kind="album",
            playlist_id=entry.get("playlistId") or "",
        )
    if not entry.get("videoId") or entry.get("isAvailable") is False:
        return None
    return Candidate(
        title=entry.get("title") or "",
        artists=_names(entry),
        album=(entry.get("album") or {}).get("name") or "",
        duration=entry.get("duration_seconds") or 0,
        explicit=entry.get("isExplicit"),
        id=entry["videoId"],
        is_song=entry.get("videoType") in (None, "MUSIC_VIDEO_TYPE_ATV"),
        artist_ids=[a.get("id") for a in entry.get("artists") or [] if a.get("name")],
    )


class YouTubeMusic:
    """Wraps ytmusicapi. Slows down for good each time YouTube pushes back."""

    def __init__(self, api, search_delay: float = 0.0, write_delay: float = 0.0):
        self.api = api
        self.search_delay = search_delay
        self.write_delay = write_delay

    def _call(self, delay: float, function, *args, **kwargs):
        time.sleep(delay * random.uniform(0.7, 1.3))
        for attempt in range(MAX_ATTEMPTS):
            try:
                return function(*args, **kwargs)
            except YTMusicGatedError as e:
                raise StopRun(_GATED) from e
            except YTMusicServerError as e:
                message = " ".join(str(e).split())
                found = re.search(r"HTTP (\d+)", message)
                code = int(found[1]) if found else 0
                if re.search(r"too many recent|maximum number|try again in", message, re.I):
                    raise LimitReached(message) from e
                if code in (401, 403):
                    raise StopRun(
                        f"YouTube Music refused access: {message}\n"
                        "The saved login probably expired. Run: python migrate.py setup youtube"
                    ) from e
                if code != 429 and code < 500:
                    raise Refused(message) from e
                why = "YouTube Music rate limit" if code == 429 else f"YouTube Music error {code}"
            except json.JSONDecodeError:
                why = "YouTube Music sent an unreadable reply"  # usually its "unusual traffic" page
            except (requests.ConnectionError, requests.Timeout):
                why = "YouTube Music connection problem"
            self.search_delay = min(self.search_delay * 1.5, 5)
            self.write_delay = min(self.write_delay * 1.5, 10)
            if attempt < MAX_ATTEMPTS - 1:
                wait(min(MAX_WAIT, 10 * 2**attempt) * random.uniform(1, 1.3), why)
        raise StopRun("YouTube Music keeps refusing requests. Wait an hour or so, then run again.")

    def _write(self, function, *args, **kwargs):
        reply = self._call(self.write_delay, function, *args, **kwargs)
        # YouTube can answer "OK" with a dialog to show and do nothing else.
        if isinstance(reply, dict) and any("showEngagementPanelEndpoint" in a for a in reply.get("actions") or []):
            raise StopRun(_GATED)
        return reply

    # --- library ---

    def account_name(self) -> str:
        try:
            return self._call(0, self.api.get_account_info)["accountName"]
        except (KeyError, IndexError, TypeError) as e:  # logged-out replies have no account block
            raise StopRun("The YouTube Music login is not valid. Run: python migrate.py setup youtube") from e

    def _songs_in(self, function, *args) -> list[Candidate]:
        try:
            entries = self._call(0, function, *args, limit=None)["tracks"]
        except KeyError as e:
            if "musicPlaylistShelfRenderer" not in str(e):
                raise
            entries = []  # ytmusicapi fails this way on an empty playlist
        # Songs that became unavailable still count as present.
        return [c for e in entries if (c := to_candidate({**e, "isAvailable": True}))]

    def existing(self, kind: str) -> list[Candidate]:
        """Liked songs, saved albums or subscribed artists."""
        try:
            if kind == "song":
                return self._songs_in(self.api.get_liked_songs)
            function = self.api.get_library_albums if kind == "album" else self.api.get_library_subscriptions
            return [c for e in self._call(0, function, limit=None) if (c := to_candidate(e, kind))]
        except (KeyError, IndexError, TypeError) as e:
            raise StopRun(
                f"Could not read your YouTube Music {kind}s ({type(e).__name__}: {e}).\n"
                "YouTube may have changed its pages. Try: pip install -U ytmusicapi"
            ) from e

    def add(self, kind: str, target_id: str) -> None:
        """Like a song, save an album or subscribe to an artist."""
        if kind == "song":
            self._write(self.api.rate_song, target_id, "LIKE")
        elif kind == "album":
            playlist_id = self._call(self.search_delay, self.api.get_album, target_id).get("audioPlaylistId")
            if not playlist_id:
                raise Refused("YouTube Music does not offer to save this album")
            self._write(self.api.rate_playlist, playlist_id, "LIKE")
        else:
            self._write(self.api.subscribe_artist, target_id)

    # --- playlists ---

    def create_playlist(self, name: str, description: str) -> str:
        """Always private: what becomes public is for the owner to decide."""
        name, description = (re.sub(r"[<>]", "", text).strip() for text in (name, description))  # YouTube rejects < >
        reply = self._write(self.api.create_playlist, name[:150] or "Untitled", description, "PRIVATE")
        if not isinstance(reply, str):
            raise Refused("YouTube Music did not create the playlist")
        return reply

    def playlist_songs(self, playlist_id: str) -> set[str]:
        try:
            return {c.id for c in self._songs_in(self.api.get_playlist, playlist_id)}
        except (KeyError, IndexError, TypeError) as e:
            raise Refused("could not open this playlist on YouTube Music, was it deleted?") from e

    def add_to_playlist(self, playlist_id: str, video_ids: list[str]) -> None:
        reply = self._write(self.api.add_playlist_items, playlist_id, video_ids, duplicates=True)
        if not isinstance(reply, dict) or "SUCCEEDED" not in str(reply.get("status")):
            raise Refused("YouTube Music did not add the songs")

    # --- searching ---

    def search(self, query: str, kind: str = "song") -> list[Candidate]:
        """kind: song, video, album or artist."""
        results = self._call(self.search_delay, self.api.search, query, filter=_FILTERS[kind], limit=20)
        target = "song" if kind == "video" else kind
        return [c for r in results if (c := to_candidate(r, target))]

    def find(self, kind: str, wanted: Song, limit: int = MAX_ALTERNATIVES) -> list[Candidate]:
        """Best matches first. Widens the search only while there is no confident match."""
        return {"song": self._find_song, "album": self._find_album, "artist": self._find_artist}[kind](wanted, limit)

    def _find_song(self, song: Song, limit: int) -> list[Candidate]:
        artist = song.artists[0] if song.artists else ""
        simple = core_title(song.title)
        searches = [
            (f"{song.title} {artist}", "song"),
            (f"{simple} {artist} {song.album}", "song"),
            (f"{simple} {artist}", "video"),
            (simple, "song"),
        ]
        found: list[Candidate] = []
        for query, kind in searches:
            found += self.search(query.strip(), kind)
            ranked = rank(song, found, limit)
            if ranked and ranked[0].auto:
                break
        return ranked

    def _find_album(self, album: Song, limit: int) -> list[Candidate]:
        artist = album.artists[0] if album.artists else ""
        simple = core_title(album.title)
        found: list[Candidate] = []
        counts: dict[str, int] = {}
        for query in dict.fromkeys([f"{album.title} {artist}", f"{simple} {artist}", simple]):
            found += self.search(query.strip(), "album")
            ranked = rank(album, found, limit)
            for c in ranked:
                if not c.auto or not album.tracks:
                    continue
                if c.id not in counts:
                    details = self._call(self.search_delay, self.api.get_album, c.id)
                    counts[c.id] = details.get("trackCount") or len(details.get("tracks") or [])
                c.tracks = counts[c.id]
                if c.tracks == album.tracks:
                    break
                c.problems.append(f"{c.tracks} tracks instead of {album.tracks}")
            ranked = best_first(ranked)
            if ranked and ranked[0].auto:
                break
        return ranked

    def _find_artist(self, artist: Song, limit: int) -> list[Candidate]:
        ranked = rank(artist, self.search(artist.title, "artist"), limit)
        namesakes = [c for c in ranked if c.auto]
        if len(namesakes) > 1:
            for c in namesakes:
                c.problems.append(f"{len(namesakes)} artists have this name")
        return ranked
