"""Progress database. Every song is saved as soon as it is processed, so a run can stop anywhere."""
import json
import sqlite3
from pathlib import Path

from matcher import Candidate, Song

# pending   not searched yet
# matched   has a chosen YouTube Music song, not liked yet
# review    possible match, needs a person
# unmatched nothing close enough
# liked     liked by this tool
# exists    already in YouTube Music likes, or a repeat of another Spotify like
# skipped   a person chose to leave it out
STATUSES = ("pending", "matched", "review", "unmatched", "liked", "exists", "skipped")
NEEDS_REVIEW = ("review", "unmatched")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS tracks (
    spotify_id TEXT PRIMARY KEY,
    position   INTEGER NOT NULL,          -- higher = liked more recently
    title      TEXT NOT NULL,
    artists    TEXT NOT NULL,             -- JSON list
    album      TEXT NOT NULL,
    duration   INTEGER NOT NULL,          -- seconds
    explicit   INTEGER NOT NULL,
    isrc       TEXT NOT NULL,
    status     TEXT NOT NULL DEFAULT 'pending',
    video_id   TEXT,
    note       TEXT NOT NULL DEFAULT '',
    candidates TEXT NOT NULL DEFAULT '[]' -- JSON list, best first
);
CREATE INDEX IF NOT EXISTS tracks_status ON tracks (status, position);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class Track:
    def __init__(self, row: sqlite3.Row):
        self.id: str = row["spotify_id"]
        self.status: str = row["status"]
        self.video_id: str | None = row["video_id"]
        self.note: str = row["note"]
        self.isrc: str = row["isrc"]
        self.song = Song(
            row["title"], json.loads(row["artists"]), row["album"], row["duration"], bool(row["explicit"])
        )
        self.candidates = [Candidate(**c) for c in json.loads(row["candidates"])]

    @property
    def url(self) -> str:
        return f"https://open.spotify.com/track/{self.id}"

    @property
    def label(self) -> str:
        return f"{self.song.title} - {', '.join(self.song.artists)}"

    @property
    def chosen(self) -> Candidate | None:
        return next((c for c in self.candidates if c.video_id == self.video_id), None)


class Store:
    def __init__(self, path: Path | str):
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)

    def close(self) -> None:
        self.db.close()

    # --- Spotify library ---

    def known_ids(self) -> set[str]:
        return {row[0] for row in self.db.execute("SELECT spotify_id FROM tracks")}

    def spotify_total(self) -> int | None:
        row = self.db.execute("SELECT value FROM meta WHERE key = 'spotify_total'").fetchone()
        return int(row[0]) if row else None

    def save_library(self, newest_first: list[dict], total: int, complete: bool) -> None:
        """Add songs, keeping progress on known ones.

        With complete=True the list is the whole library, so songs since removed from
        Spotify are dropped unless they were already dealt with.
        """
        with self.db:
            base = 0
            if not complete:
                base = self.db.execute("SELECT COALESCE(MAX(position), 0) FROM tracks").fetchone()[0]
            for i, t in enumerate(newest_first):
                self.db.execute(
                    """INSERT INTO tracks (spotify_id, position, title, artists, album, duration, explicit, isrc)
                       VALUES (:id, :position, :title, :artists, :album, :duration, :explicit, :isrc)
                       ON CONFLICT (spotify_id) DO UPDATE SET position = excluded.position""",
                    {
                        **t,
                        "artists": json.dumps(t["artists"], ensure_ascii=False),
                        "position": base + len(newest_first) - i,
                    },
                )
            if complete:
                keep = {t["id"] for t in newest_first}
                gone = [
                    (row[0],)
                    for row in self.db.execute("SELECT spotify_id FROM tracks WHERE status NOT IN ('liked', 'exists')")
                    if row[0] not in keep
                ]
                self.db.executemany("DELETE FROM tracks WHERE spotify_id = ?", gone)
            self.db.execute("INSERT OR REPLACE INTO meta VALUES ('spotify_total', ?)", (str(total),))

    # --- progress ---

    def tracks(self, *statuses: str, limit: int | None = None) -> list[Track]:
        """Oldest like first, so the newest ends up on top in YouTube Music too."""
        statuses = statuses or STATUSES
        marks = ",".join("?" * len(statuses))
        rows = self.db.execute(
            f"SELECT * FROM tracks WHERE status IN ({marks}) ORDER BY position LIMIT ?",
            (*statuses, -1 if limit is None else limit),
        )
        return [Track(row) for row in rows]

    def update(
        self,
        spotify_id: str,
        status: str,
        video_id: str | None = None,
        note: str = "",
        candidates: list[Candidate] | None = None,
    ) -> None:
        assert status in STATUSES, status
        with self.db:
            self.db.execute(
                "UPDATE tracks SET status = ?, video_id = ?, note = ? WHERE spotify_id = ?",
                (status, video_id, note, spotify_id),
            )
            if candidates is not None:
                self.db.execute(
                    "UPDATE tracks SET candidates = ? WHERE spotify_id = ?",
                    (json.dumps([c.to_dict() for c in candidates], ensure_ascii=False), spotify_id),
                )

    def counts(self) -> dict[str, int]:
        found = dict(self.db.execute("SELECT status, COUNT(*) FROM tracks GROUP BY status").fetchall())
        return {status: found.get(status, 0) for status in STATUSES}
