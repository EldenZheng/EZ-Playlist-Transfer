"""Read the listening history from Spotify's data download.

No service can import plays with their dates, so the history is kept as a CSV file
and the most played songs become a playlist.
"""
import csv
import hashlib
import json
import re
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import config
from common import how, say
from matcher import fold

PLAYLIST_ID = "history:most-played"
MIN_PLAY = 30_000  # milliseconds; Spotify itself counts a play from 30 seconds

PRIVACY_PAGE = "https://www.spotify.com/account/privacy/"
HELP = """  No listening history found, skipped. To include it:
    1. Open {page} and request "Extended streaming history"
       (everything) or "Account data" (the past year). Spotify emails you when it is ready.
    2. Put the zip file, as it is, in {folder}
    3. Use: {command}"""


@dataclass
class Played:
    title: str
    artist: str
    album: str = ""
    plays: int = 0
    milliseconds: int = 0
    first: str = "9999"
    last: str = ""
    ids: Counter = field(default_factory=Counter)
    lengths: Counter = field(default_factory=Counter)  # seconds of each play, to learn the song's length

    @property
    def length(self) -> int:
        """Full plays all take the same time, so the most common value is the length of the song."""
        if not self.lengths:
            return 0
        seconds, times = max(self.lengths.items(), key=lambda x: (x[1], x[0]))
        return seconds if times > 1 else max(self.lengths)


def _records(folder: Path):
    """Every record of every streaming history file, zipped or not."""
    for path in sorted(folder.rglob("*")):
        if path.suffix.lower() == ".zip":
            with zipfile.ZipFile(path) as z:
                for name in z.namelist():
                    if _is_history(name):
                        yield from json.loads(z.read(name).decode("utf-8-sig"))
        elif path.is_file() and _is_history(path.name):
            yield from json.loads(path.read_text(encoding="utf-8-sig"))


def _is_history(name: str) -> bool:
    return bool(re.search(r"streaming_?history[^/]*\.json$", name, re.I))


def available() -> bool:
    """Is there a file that may hold a history?"""
    return any(p.suffix.lower() == ".zip" or _is_history(p.name) for p in config.HISTORY.rglob("*"))


def read_history(folder: Path) -> list[Played]:
    """Songs by number of plays, most played first. Podcasts and private sessions are left out."""
    extended: dict[tuple, Played] = {}
    basic: dict[tuple, Played] = {}
    for r in _records(folder):
        if "ms_played" in r:
            title, artist = r.get("master_metadata_track_name"), r.get("master_metadata_album_artist_name")
            milliseconds, when, songs = r["ms_played"], r.get("ts") or "", extended
            if r.get("incognito_mode"):
                continue
        else:
            title, artist = r.get("trackName"), r.get("artistName")
            milliseconds, when, songs = r.get("msPlayed") or 0, r.get("endTime") or "", basic
        if not title or not artist or milliseconds < MIN_PLAY:
            continue
        song = songs.setdefault((fold(artist), fold(title)), Played(title, artist))
        song.plays += 1
        song.milliseconds += milliseconds
        song.first, song.last = min(song.first, when), max(song.last, when)
        song.album = song.album or r.get("master_metadata_album_album_name") or ""
        if uri := r.get("spotify_track_uri"):
            song.ids[uri.rsplit(":", 1)[-1]] += 1
        if r.get("reason_end", "trackdone") == "trackdone":
            song.lengths[round(milliseconds / 1000)] += 1
    # Both downloads cover the past year, so counting them together would count plays twice.
    return sorted((extended or basic).values(), key=lambda s: (-s.plays, -s.milliseconds))


def _write_csv(songs: list[Played]) -> None:
    config.DATA.mkdir(exist_ok=True)
    try:
        with open(config.HISTORY_CSV, "w", newline="", encoding="utf-8-sig") as f:
            out = csv.writer(f)
            out.writerow(["rank", "title", "artist", "album", "plays", "hours", "first_played", "last_played"])
            for rank, s in enumerate(songs, 1):
                hours = round(s.milliseconds / 3_600_000, 2)
                out.writerow([rank, s.title, s.artist, s.album, s.plays, hours, s.first[:10], s.last[:10]])
    except PermissionError:
        say(f"Could not write {config.HISTORY_CSV}. Close it in Excel, then run again.")


def sync_history(sp, store, full: bool = False) -> int:
    """Turn the history into a CSV file and a "Most Played" playlist, moved like any other playlist."""
    config.HISTORY.mkdir(exist_ok=True)
    try:
        songs = read_history(config.HISTORY)
    except (ValueError, zipfile.BadZipFile, OSError) as e:
        say(f"  Could not read the listening history, skipped: {e}")
        return 0
    if not songs:
        say(HELP.format(page=PRIVACY_PAGE, folder=config.HISTORY, command=how("run history")))
        return 0
    _write_csv(songs)

    top = [
        {
            "id": s.ids.most_common(1)[0][0] if s.ids else f"history:{fold(s.artist)}:{fold(s.title)}",
            "title": s.title,
            "artists": [s.artist],
            "album": s.album,
            "duration": s.length,
        }
        for s in songs[: config.HISTORY_TOP]
    ]
    snapshot = hashlib.sha256("\n".join(s["id"] for s in top).encode()).hexdigest()
    if full or store.snapshots().get(PLAYLIST_ID) != snapshot:
        info = {
            "id": PLAYLIST_ID,
            "position": 9999,  # after the real playlists
            "name": "Spotify Most Played",
            "description": f"My {len(top)} most played songs on Spotify, most played first.",
            "snapshot": snapshot,
        }
        store.save_playlist(info, top)
    plays = sum(s.plays for s in songs)
    say(f"  Listening history: {plays:,} plays of {len(songs):,} songs, saved in {config.HISTORY_CSV}")
    return len(songs)
