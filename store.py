"""Progress database. Everything is saved as soon as it is processed, so a run can stop anywhere."""
import json
import sqlite3
from collections import Counter, defaultdict
from pathlib import Path

from matcher import Candidate, Song, youtube_url

KINDS = ("song", "album", "artist", "podcast", "episode")

# pending   not searched yet
# matched   has a chosen YouTube Music counterpart
# review    possible match, needs a person
# unmatched nothing close enough
# added     liked, saved or subscribed by this tool
# exists    was already in YouTube Music, or repeats another Spotify entry
# skipped   a person chose to leave it out
STATUSES = ("pending", "matched", "review", "unmatched", "added", "exists", "skipped")
NEEDS_REVIEW = ("review", "unmatched")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    kind       TEXT NOT NULL,              -- one of KINDS
    spotify_id TEXT NOT NULL,
    position   INTEGER,                    -- higher = saved more recently; NULL = only in playlists
    title      TEXT NOT NULL,
    artists    TEXT NOT NULL,              -- JSON list
    album      TEXT NOT NULL,
    duration   INTEGER NOT NULL,           -- seconds
    explicit   INTEGER,
    isrc       TEXT NOT NULL,
    year       INTEGER NOT NULL,
    tracks     INTEGER NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    target_id  TEXT,                       -- YouTube Music id
    note       TEXT NOT NULL DEFAULT '',
    candidates TEXT NOT NULL DEFAULT '[]', -- JSON list, best first
    PRIMARY KEY (kind, spotify_id)
);
CREATE INDEX IF NOT EXISTS items_status ON items (kind, status);
CREATE TABLE IF NOT EXISTS playlists (
    spotify_id  TEXT PRIMARY KEY,
    position    INTEGER NOT NULL,
    name        TEXT NOT NULL,
    description TEXT NOT NULL,
    snapshot    TEXT NOT NULL,              -- changes whenever the playlist changes on Spotify
    target_id   TEXT,
    blocked     INTEGER NOT NULL DEFAULT 0, -- Spotify does not let apps read it
    left_out    INTEGER NOT NULL DEFAULT 0, -- podcast episodes and removed songs
    note        TEXT NOT NULL DEFAULT '',
    cover       TEXT NOT NULL DEFAULT ''    -- file name in playlist-covers
);
CREATE TABLE IF NOT EXISTS playlist_songs (
    playlist_id TEXT NOT NULL,
    spotify_id  TEXT NOT NULL,
    position    INTEGER NOT NULL,
    added       INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (playlist_id, spotify_id)
);
CREATE INDEX IF NOT EXISTS playlist_songs_song ON playlist_songs (spotify_id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

# Place of a song when taking the playlists one after another.
_PLAYLIST_ORDER = """(
    SELECT MIN(p.position * 100000 + ps.position) FROM playlist_songs ps
    JOIN playlists p ON p.spotify_id = ps.playlist_id
    WHERE ps.spotify_id = items.spotify_id AND items.kind = 'song'
)"""

# Which songs belong to which part of a run. The history playlist is made by this tool, see history.py.
_SONG_PARTS = {
    "songs": "position IS NOT NULL",
    "playlists": "spotify_id IN (SELECT spotify_id FROM playlist_songs WHERE playlist_id NOT LIKE 'history:%')",
    "history": "spotify_id IN (SELECT spotify_id FROM playlist_songs WHERE playlist_id LIKE 'history:%')",
}


class Item:
    def __init__(self, row: sqlite3.Row):
        self.kind: str = row["kind"]
        self.id: str = row["spotify_id"]
        self.in_library: bool = row["position"] is not None
        self.status: str = row["status"]
        self.target_id: str | None = row["target_id"]
        self.note: str = row["note"]
        self.isrc: str = row["isrc"]
        self.song = Song(
            row["title"],
            json.loads(row["artists"]),
            row["album"],
            row["duration"],
            None if row["explicit"] is None else bool(row["explicit"]),
            row["year"],
            row["tracks"],
        )
        self.candidates = [Candidate(**c) for c in json.loads(row["candidates"])]

    @property
    def url(self) -> str:
        if ":" in self.id:  # local files, and history entries without an id
            return ""
        return f"https://open.spotify.com/{ {'song': 'track', 'podcast': 'show'}.get(self.kind, self.kind) }/{self.id}"

    @property
    def target_url(self) -> str:
        return youtube_url(self.kind, self.target_id) if self.target_id else ""

    @property
    def label(self) -> str:
        return " - ".join(filter(None, [self.song.title, ", ".join(self.song.artists)]))

    @property
    def chosen(self) -> Candidate | None:
        return next((c for c in self.candidates if c.id == self.target_id), None)


class Playlist:
    def __init__(self, row: sqlite3.Row, songs: list[tuple[str, str | None, str, int]]):
        self.id: str = row["spotify_id"]
        self.name: str = row["name"]
        self.description: str = row["description"]
        self.target_id: str | None = row["target_id"]
        self.blocked = bool(row["blocked"])
        self.left_out: int = row["left_out"]
        self.note: str = row["note"]
        self.part = "history" if self.id.startswith("history:") else "playlists"
        self.copied = False  # blocked, but the user has a playlist of their own with the same name
        self.total = len(songs)
        self.added = sum(added for *_, added in songs)
        self.pending = sum(status == "pending" for _, _, status, _ in songs)
        self.undecided = sum(status in NEEDS_REVIEW for _, _, status, _ in songs)
        # (Spotify id, video id) still to add, in order
        self.todo = [
            (spotify_id, target)
            for spotify_id, target, status, added in songs
            if target and not added and status in ("matched", "added", "exists")
        ]

    @property
    def ready(self) -> bool:
        """Wait until every song was searched: songs added later would land at the end."""
        return not self.blocked and not self.pending and bool(self.todo)

    @property
    def url(self) -> str:
        return f"https://open.spotify.com/playlist/{self.id}" if self.part == "playlists" else ""

    @property
    def target_url(self) -> str:
        return f"https://music.youtube.com/playlist?list={self.target_id}" if self.target_id else ""


class Store:
    def __init__(self, path: Path | str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        if "cover" not in [row["name"] for row in self.db.execute("PRAGMA table_info(playlists)")]:
            self.db.execute("ALTER TABLE playlists ADD COLUMN cover TEXT NOT NULL DEFAULT ''")  # older version

    def close(self) -> None:
        self.db.close()

    # --- what is on Spotify ---

    def library_ids(self, kind: str) -> set[str]:
        rows = self.db.execute("SELECT spotify_id FROM items WHERE kind = ? AND position IS NOT NULL", (kind,))
        return {row[0] for row in rows}

    def spotify_total(self, kind: str) -> int | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = ?", (f"{kind}_total",)).fetchone()
        return int(row[0]) if row else None

    def _insert(self, kind: str, entry: dict, position: int | None) -> None:
        defaults = {"artists": [], "album": "", "duration": 0, "explicit": None, "isrc": "", "year": 0, "tracks": 0}
        row = {**defaults, **entry, "kind": kind, "position": position}
        row["artists"] = json.dumps(row["artists"], ensure_ascii=False)
        self.db.execute(
            """INSERT INTO items (kind, spotify_id, position, title, artists, album, duration, explicit, isrc, year, tracks)
               VALUES (:kind, :id, :position, :title, :artists, :album, :duration, :explicit, :isrc, :year, :tracks)
               ON CONFLICT (kind, spotify_id) DO UPDATE SET position = COALESCE(excluded.position, position)""",
            row,
        )

    def save_library(self, kind: str, newest_first: list[dict], total: int, complete: bool) -> None:
        """Add entries, keeping progress on known ones.

        With complete=True the list is everything saved, so entries since removed from
        Spotify are dropped unless they were already dealt with.
        """
        with self.db:
            base = 0
            if not complete:
                row = self.db.execute("SELECT COALESCE(MAX(position), 0) FROM items WHERE kind = ?", (kind,))
                base = row.fetchone()[0]
            for i, entry in enumerate(newest_first):
                self._insert(kind, entry, base + len(newest_first) - i)
            if complete:
                gone = self.library_ids(kind) - {entry["id"] for entry in newest_first}
                self.db.executemany(
                    """UPDATE items SET position = NULL
                       WHERE kind = ? AND spotify_id = ? AND status NOT IN ('added', 'exists')""",
                    [(kind, spotify_id) for spotify_id in gone],
                )
                self._drop_unused()
            self.db.execute("INSERT OR REPLACE INTO meta VALUES (?, ?)", (f"{kind}_total", str(total)))

    def _drop_unused(self) -> None:
        self.db.execute(
            """DELETE FROM items WHERE position IS NULL AND NOT (
                   kind = 'song' AND spotify_id IN (SELECT spotify_id FROM playlist_songs))"""
        )

    def snapshots(self) -> dict[str, str]:
        return {row[0]: row[1] for row in self.db.execute("SELECT spotify_id, snapshot FROM playlists")}

    def save_playlist(self, info: dict, songs: list[dict], left_out: int = 0, blocked: bool = False) -> None:
        with self.db:
            self.db.execute(
                """INSERT INTO playlists (spotify_id, position, name, description, snapshot, blocked, left_out)
                   VALUES (:id, :position, :name, :description, :snapshot, :blocked, :left_out)
                   ON CONFLICT (spotify_id) DO UPDATE SET position = excluded.position, name = excluded.name,
                       description = excluded.description, snapshot = excluded.snapshot,
                       blocked = excluded.blocked, left_out = excluded.left_out""",
                {**info, "blocked": int(blocked), "left_out": left_out},
            )
            rows = self.db.execute(
                "SELECT spotify_id FROM playlist_songs WHERE playlist_id = ? AND added", (info["id"],)
            )
            added = {row[0] for row in rows}
            self.db.execute("DELETE FROM playlist_songs WHERE playlist_id = ?", (info["id"],))
            for i, song in enumerate(songs):
                self._insert("song", song, None)
                self.db.execute(
                    "INSERT OR IGNORE INTO playlist_songs VALUES (?, ?, ?, ?)",
                    (info["id"], song["id"], i, int(song["id"] in added)),
                )
            self._drop_unused()

    def keep_playlists(self, ids: set[str]) -> None:
        """Forget playlists deleted on Spotify, unless they were already copied."""
        gone = [(i,) for i in self.snapshots() if i not in ids and not i.startswith("history:")]
        with self.db:
            self.db.executemany("DELETE FROM playlists WHERE spotify_id = ? AND target_id IS NULL", gone)
            self.db.execute("DELETE FROM playlist_songs WHERE playlist_id NOT IN (SELECT spotify_id FROM playlists)")
            self._drop_unused()

    # --- progress ---

    def items(
        self, kind: str, *statuses: str, parts: set[str] | None = None, limit: int | None = None
    ) -> list[Item]:
        """Oldest first, so the newest ends up on top in YouTube Music too.

        parts: only songs that belong to these parts of a run, see _SONG_PARTS. None = everything.
        """
        statuses = statuses or STATUSES
        where, order = "", "position IS NULL, position, playlist_order"
        if kind == "song" and parts is not None:
            where = f"AND ({' OR '.join(sql for part, sql in _SONG_PARTS.items() if part in parts) or '0'})"
            if "songs" not in parts:
                order = "playlist_order"
        rows = self.db.execute(
            f"""SELECT *, {_PLAYLIST_ORDER} AS playlist_order FROM items
                WHERE kind = ? AND status IN ({','.join('?' * len(statuses))}) {where}
                ORDER BY {order} LIMIT ?""",
            (kind, *statuses, -1 if limit is None else limit),
        )
        return [Item(row) for row in rows]

    def update(
        self,
        item: Item,
        status: str,
        target_id: str | None = None,
        note: str = "",
        candidates: list[Candidate] | None = None,
    ) -> None:
        assert status in STATUSES, status
        key = (item.kind, item.id)
        with self.db:
            self.db.execute(
                "UPDATE items SET status = ?, target_id = ?, note = ? WHERE kind = ? AND spotify_id = ?",
                (status, target_id, note, *key),
            )
            if candidates is not None:
                self.db.execute(
                    "UPDATE items SET candidates = ? WHERE kind = ? AND spotify_id = ?",
                    (json.dumps([c.to_dict() for c in candidates], ensure_ascii=False), *key),
                )

    def counts(self, kind: str, in_library: bool = True) -> dict[str, int]:
        """With in_library=False, songs that are only in playlists."""
        rows = self.db.execute(
            "SELECT status, COUNT(*) FROM items WHERE kind = ? AND (position IS NOT NULL) = ? GROUP BY status",
            (kind, in_library),
        )
        found = {row[0]: row[1] for row in rows}
        return {status: found.get(status, 0) for status in STATUSES}

    def channels(self) -> dict[str, str]:
        """YouTube channel of each Spotify artist, learned from matched songs.

        Only songs with a single artist on both sides count, so there is no doubt who is who.
        """
        votes: dict[str, Counter] = defaultdict(Counter)
        for item in self.items("song", "matched", "added", "exists"):
            pick = item.chosen
            if pick and pick.is_song and len(item.song.artists) == 1 and len(pick.artist_ids) == 1 and pick.artist_ids[0]:
                votes[item.song.artists[0]][pick.artist_ids[0]] += 1
        return {artist: counter.most_common(1)[0][0] for artist, counter in votes.items()}

    # --- playlists ---

    def playlists(self) -> list[Playlist]:
        songs = defaultdict(list)
        for row in self.db.execute(
            """SELECT ps.playlist_id, ps.spotify_id, i.target_id, i.status, ps.added FROM playlist_songs ps
               JOIN items i ON i.kind = 'song' AND i.spotify_id = ps.spotify_id ORDER BY ps.position"""
        ):
            songs[row[0]].append(tuple(row)[1:])
        rows = self.db.execute("SELECT * FROM playlists ORDER BY position").fetchall()
        playlists = [Playlist(row, songs[row["spotify_id"]]) for row in rows]
        own = {p.name.casefold() for p in playlists if not p.blocked}
        for p in playlists:
            p.copied = p.blocked and p.name.casefold() in own
        return playlists

    def covers(self) -> dict[str, str]:
        return {row[0]: row[1] for row in self.db.execute("SELECT spotify_id, cover FROM playlists WHERE cover <> ''")}

    def set_cover(self, playlist_id: str, file_name: str) -> None:
        with self.db:
            self.db.execute("UPDATE playlists SET cover = ? WHERE spotify_id = ?", (file_name, playlist_id))

    # --- audiobooks, which can only be listed ---

    def set_audiobooks(self, books: list[dict]) -> None:
        with self.db:
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('audiobooks', ?)", (json.dumps(books),))

    def audiobooks(self) -> list[dict]:
        row = self.db.execute("SELECT value FROM meta WHERE key = 'audiobooks'").fetchone()
        return json.loads(row[0]) if row else []

    def playlist_names(self) -> dict[str, list[str]]:
        """Playlists each song is in."""
        names = defaultdict(list)
        for song, name in self.db.execute(
            """SELECT ps.spotify_id, p.name FROM playlist_songs ps
               JOIN playlists p ON p.spotify_id = ps.playlist_id ORDER BY p.position"""
        ):
            names[song].append(name)
        return names

    def set_playlist(self, playlist: Playlist, target_id: str | None, note: str = "") -> None:
        playlist.target_id, playlist.note = target_id, note
        with self.db:
            self.db.execute(
                "UPDATE playlists SET target_id = ?, note = ? WHERE spotify_id = ?", (target_id, note, playlist.id)
            )

    def mark_in_playlist(self, playlist: Playlist, song_ids: list[str]) -> None:
        with self.db:
            self.db.executemany(
                "UPDATE playlist_songs SET added = 1 WHERE playlist_id = ? AND spotify_id = ?",
                [(playlist.id, song_id) for song_id in song_ids],
            )
