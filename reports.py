"""CSV files and totals."""
import csv

import config
from common import plural, say
from matcher import Song
from store import KINDS, NEEDS_REVIEW, Playlist, Store

_COLUMNS = ["title", "artists", "album", "length", "year", "tracks"]


def clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else ""


def _cells(s: Song | None) -> list:
    if s is None:
        return [""] * len(_COLUMNS)
    return [s.title, ", ".join(s.artists), s.album, clock(s.duration), s.year or "", s.tracks or ""]


def _write(path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(exist_ok=True)
    try:
        with open(path, "w", newline="", encoding="utf-8-sig") as f:  # the BOM makes Excel read UTF-8
            csv.writer(f).writerows([header, *rows])
    except PermissionError:
        say(f"Could not write {path}. Close it in Excel, then run: python migrate.py export")


def playlist_state(p: Playlist) -> str:
    if p.blocked:
        return "cannot be read, someone else owns it"
    if p.pending:
        return f"waiting, {plural(p.pending, 'song')} not searched yet"
    if p.todo:
        return "ready"
    if p.undecided:
        return f"{plural(p.undecided, 'song')} to decide"
    return "done" if p.target_id else "no songs to move"


def export(store: Store) -> None:
    in_playlists = store.playlist_names()
    report, unmatched, alternatives = [], [], []
    for kind in KINDS:
        for item in store.items(kind):
            playlists = ", ".join(in_playlists.get(item.id, [])) if kind == "song" else ""
            source = [kind, *_cells(item.song), item.isrc, item.url, playlists]
            pick = item.chosen
            report.append(
                [item.status, *source, *_cells(pick), pick.score if pick else "", item.target_url, item.note]
            )
            if item.status in (*NEEDS_REVIEW, "skipped"):
                best = item.candidates[0] if item.candidates else None
                closest = [best.score, best.title, ", ".join(best.artists), best.url] if best else [""] * 4
                unmatched.append([item.status, *source, item.note, *closest])
                for rank, c in enumerate(item.candidates, 1):
                    alternatives.append(
                        [kind, item.song.title, ", ".join(item.song.artists), rank, c.score, *_cells(c)]
                        + ["; ".join(c.problems), c.url]
                    )

    source_columns = ["type", *_COLUMNS, "isrc", "spotify_url", "playlists"]
    _write(
        config.REPORT_CSV,
        ["status", *source_columns, *(f"youtube_{c}" for c in _COLUMNS), "score", "youtube_url", "note"],
        report,
    )
    _write(
        config.UNMATCHED_CSV,
        ["status", *source_columns, "reason", "closest_score", "closest_title", "closest_artists", "closest_url"],
        unmatched,
    )
    _write(
        config.ALTERNATIVES_CSV,
        ["type", "spotify_title", "spotify_artists", "rank", "score", *_COLUMNS, "differences", "youtube_url"],
        alternatives,
    )
    _write(
        config.PLAYLISTS_CSV,
        ["name", "state", "songs", "moved", "to_decide", "left_out", "note", "spotify_url", "youtube_url"],
        [
            [p.name, playlist_state(p), p.total, p.added, p.undecided, p.left_out, p.note, p.url, p.target_url]
            for p in store.playlists()
        ],
    )


def summary(store: Store) -> None:
    columns = {
        "liked songs": store.counts("song", "library"),
        "other playlist songs": store.counts("song", "only_playlists"),
        "albums": store.counts("album", "library"),
        "artists": store.counts("artist", "library"),
    }
    columns = {name: counts for name, counts in columns.items() if any(counts.values())}
    rows = {
        "moved": "added",
        "already there or repeated": "exists",
        "found, ready": "matched",
        "need your review": "review",
        "without a match": "unmatched",
        "skipped by you": "skipped",
        "not searched yet": "pending",
    }
    say()
    if columns:
        say(" " * 27 + "".join(f"{name:>22}" for name in columns))
        for label, status in rows.items():
            say(f"{label:<27}" + "".join(f"{counts[status]:>22,}" for counts in columns.values()))
        say(f"{'total':<27}" + "".join(f"{sum(counts.values()):>22,}" for counts in columns.values()))

    if playlists := store.playlists():
        say(f"\n{plural(len(playlists), 'playlist')}")
        for p in playlists:
            left_out = f", {p.left_out} podcast episodes or removed songs left out" if p.left_out else ""
            say(f"  {p.name}: {p.added} of {p.total} moved ({playlist_state(p)}{left_out})")

    say(f"\nReports: {config.DATA}")
    if any(counts[status] for counts in columns.values() for status in NEEDS_REVIEW):
        say("Choose alternatives: python migrate.py review")
