"""CSV files and totals."""
import csv
from dataclasses import dataclass

import config
from common import how, plural, say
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
        say(f"Could not write {path}. Close it in Excel, then use: {how('export')}")


def playlist_state(p: Playlist) -> str:
    if p.copied:
        return "someone else owns it, but you have your own playlist with this name"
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
    in_playlists, playlists, covers = store.playlist_names(), store.playlists(), store.covers()
    report, unmatched, alternatives = [], [], []
    for kind in KINDS:
        for item in store.items(kind):
            member_of = ", ".join(in_playlists.get(item.id, [])) if kind == "song" else ""
            source = [kind, *_cells(item.song), item.isrc, item.url, member_of]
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
        ["name", "state", "songs", "moved", "to_decide", "left_out", "note", "cover", "spotify_url", "youtube_url"],
        [
            [p.name, playlist_state(p), p.total, p.added, p.undecided, p.left_out, p.note]
            + [covers.get(p.id, ""), p.url, p.target_url]
            for p in playlists
        ],
    )
    blocked = [["playlist", p.name, "", "someone else owns it", p.url] for p in playlists if p.blocked and not p.copied]
    books = [
        ["audiobook", b["name"], b["authors"], "YouTube Music has no audiobooks", b["url"]] for b in store.audiobooks()
    ]
    _write(config.NOT_MOVED_CSV, ["type", "name", "by", "reason", "spotify_url"], blocked + books)


@dataclass
class Tally:
    total: int
    moved: int = 0
    ready: int = 0
    review: int = 0
    pending: int = 0


def overview(store: Store) -> dict[str, Tally]:
    """How far each part of a run is. Parts that were never read from Spotify are left out."""
    parts = {}
    for kind in KINDS:
        if store.spotify_total(kind) is not None:
            n = store.counts(kind)
            review = sum(n[status] for status in NEEDS_REVIEW)
            parts[f"{kind}s"] = Tally(sum(n.values()), n["added"] + n["exists"], n["matched"], review, n["pending"])
    playlists = store.playlists()
    if own := [p for p in playlists if p.part == "playlists"]:
        done = sum(playlist_state(p) == "done" for p in own)
        ready, review, pending = (sum(map(bool, x)) for x in zip(*((p.ready, p.undecided, p.pending) for p in own)))
        parts["playlists"] = Tally(len(own), done, ready, review, pending)
    for p in playlists:
        if p.part == "history":
            parts["history"] = Tally(p.total, p.added, len(p.todo), p.undecided, p.pending)
    if books := store.audiobooks():
        parts["audiobooks"] = Tally(len(books))
    return parts


def summary(store: Store) -> None:
    rows = {
        "Liked songs": store.counts("song"),
        "Other playlist songs": store.counts("song", in_library=False),
        **{f"{kind.capitalize()}s": store.counts(kind) for kind in KINDS if kind != "song"},
    }
    rows = {name: counts for name, counts in rows.items() if any(counts.values())}
    columns = {
        "moved": "added",
        "already there": "exists",
        "ready": "matched",
        "to review": "review",
        "no match": "unmatched",
        "skipped": "skipped",
        "not searched": "pending",
    }
    say()
    if rows:
        say(" " * 22 + "".join(f"{name:>{len(name) + 2}}" for name in ["total", *columns]))
        for label, counts in rows.items():
            cells = "".join(f"{counts[status]:>{len(name) + 2},}" for name, status in columns.items())
            say(f"{label:<22}{sum(counts.values()):>7,}{cells}")

    if playlists := store.playlists():
        say(f"\n{plural(len(playlists), 'playlist')}")
        for p in playlists:
            if p.blocked:
                say(f"  {p.name}: {playlist_state(p)}")
                continue
            left_out = f", {p.left_out} podcast episodes or removed songs left out" if p.left_out else ""
            say(f"  {p.name}: {p.added} of {p.total} moved ({playlist_state(p)}{left_out})")
        if any(p.blocked and not p.copied for p in playlists):
            say(f"Copy the ones someone else owns: {how('copy')}")
    if books := store.audiobooks():
        say(f"\n{plural(len(books), 'audiobook')} cannot be moved, listed in {config.NOT_MOVED_CSV}")

    say(f"\nReports: {config.DATA}")
    if store.covers():
        say(f"Covers:  {config.COVERS}")
    if any(counts[status] for counts in rows.values() for status in NEEDS_REVIEW):
        say(f"Choose alternatives: {how('review')}")
