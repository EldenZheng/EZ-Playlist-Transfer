"""Move Spotify Liked Songs to YouTube Music likes. Run `python migrate.py -h` for commands."""
import argparse
import csv
import sys

from ytmusicapi.exceptions import YTMusicServerError

import auth
import config
from clients import StopRun, YouTubeMusic, sync_spotify
from matcher import REVIEW_SCORE, Candidate, SongIndex
from store import NEEDS_REVIEW, Store, Track

MAX_FAILURES_IN_A_ROW = 5


# --- matching --------------------------------------------------------------------


def match_songs(store: Store, ytm: YouTubeMusic, liked: list[Candidate], limit: int | None = None) -> None:
    """Find a YouTube Music song for every pending track. Changes nothing on YouTube Music."""
    pending = store.tracks("pending", limit=limit)
    if not pending:
        return
    print(f"Matching {len(pending)} songs...")

    liked_ids = {c.video_id for c in liked}
    taken = set(liked_ids)
    index = SongIndex()
    for c in liked:
        index.add(c, c.video_id)
    for t in store.tracks("matched", "liked"):
        index.add(t.song, t.video_id)
        taken.add(t.video_id)

    failures = 0
    for n, t in enumerate(pending, 1):
        try:
            result = _match_one(store, ytm, t, index, taken, liked_ids)
            failures = 0
        except StopRun:
            raise
        except Exception as e:  # one odd search result must not end a long run
            failures += 1
            result = f"error, will retry next run: {type(e).__name__}: {e}"
            store.update(t.id, "pending", note=result)
            if failures >= MAX_FAILURES_IN_A_ROW:
                raise StopRun(f"{failures} songs failed in a row. Last {result}") from e
        print(f"[{n}/{len(pending)}] {t.label}: {result}")


def _match_one(store, ytm, t: Track, index: SongIndex, taken: set, liked_ids: set) -> str:
    if not t.song.title:
        store.update(t.id, "unmatched", note="Spotify no longer has details for this song")
        return "no details on Spotify"

    def already(video_id: str, candidates=None) -> str:
        note = "already liked on YouTube Music" if video_id in liked_ids else "repeat of another Spotify like"
        store.update(t.id, "exists", video_id, note, candidates)
        return note

    if video_id := index.find(t.song):
        return already(video_id)

    candidates = ytm.find(t.song)
    best = candidates[0] if candidates else None
    if best and best.auto:
        if best.video_id in taken:
            return already(best.video_id, candidates)
        store.update(t.id, "matched", best.video_id, "", candidates)
        index.add(t.song, best.video_id)
        taken.add(best.video_id)
        return f"matched ({best.score:.0f})"

    status = "review" if best and best.score >= REVIEW_SCORE else "unmatched"
    note = "; ".join(best.problems) if best else "no results"
    store.update(t.id, status, None, note, candidates)
    return f"{'needs review' if status == 'review' else 'no match'} ({note})"


# --- liking -----------------------------------------------------------------------


def like_songs(
    store: Store, ytm: YouTubeMusic, liked: list[Candidate], account: str, limit: int | None, yes: bool
) -> int:
    ready = store.tracks("matched", limit=limit)
    if not ready:
        print("Nothing new to like.")
        return 0
    if not yes:
        answer = input(f'Like {len(ready)} songs on YouTube Music as "{account}"? [y/N] ')
        if answer.strip().lower() not in ("y", "yes"):
            print("Nothing was liked.")
            return 0

    done = {c.video_id for c in liked}
    count = 0
    for n, t in enumerate(ready, 1):
        if t.video_id in done:
            store.update(t.id, "exists", t.video_id, "already liked on YouTube Music")
            result = "already liked"
        else:
            try:
                ytm.like(t.video_id)
            except YTMusicServerError as e:  # this song only; access and rate problems raise StopRun
                result = f"YouTube Music refused the like: {' '.join(str(e).split())}"
                store.update(t.id, "review", None, result)
            else:
                store.update(t.id, "liked", t.video_id, t.note)
                done.add(t.video_id)
                count += 1
                result = "liked"
        print(f"[{n}/{len(ready)}] {t.label}: {result}")
    return count


def check_likes(store: Store, ytm: YouTubeMusic, requeue: bool = False) -> None:
    """Compare what this tool liked with what YouTube Music now lists."""
    current = ytm.liked()
    ids = {c.video_id for c in current}
    index = SongIndex()
    for c in current:
        index.add(c, c.video_id)  # YouTube may list the same song under another id
    ours = store.tracks("liked")
    missing = [t for t in ours if t.video_id not in ids and not index.find(t.song)]
    print(f"Check: {len(ours) - len(missing)} of {len(ours)} transferred songs are in your YouTube Music likes.")
    for t in missing[:20]:
        print(f"  not listed: {t.label}")
    if len(missing) > 20:
        print(f"  ...and {len(missing) - 20} more")
    if missing and requeue:
        for t in missing:
            store.update(t.id, "matched", t.video_id, t.note)
        print(f"{len(missing)} songs will be liked again on the next run.")
    elif missing:
        print("New likes can take a few minutes to show. Check later with: python migrate.py verify")
        print("If they stay missing: python migrate.py verify --requeue")


# --- output ------------------------------------------------------------------------


def _clock(seconds: int) -> str:
    return f"{seconds // 60}:{seconds % 60:02d}" if seconds else ""


def _write_csv(path, header: list[str], rows: list[list]) -> None:
    path.parent.mkdir(exist_ok=True)
    try:
        with open(path, "w", newline="", encoding="utf-8-sig") as f:  # the BOM makes Excel read UTF-8
            csv.writer(f).writerows([header, *rows])
    except PermissionError:
        print(f"Could not write {path}. Close it in Excel, then run: python migrate.py export")


def export(store: Store) -> None:
    song_columns = ["title", "artists", "album", "length"]

    def song_cells(s) -> list:
        return [s.title, ", ".join(s.artists), s.album, _clock(s.duration)]

    report, unmatched, alternatives = [], [], []
    for t in store.tracks():
        source = [*song_cells(t.song), t.isrc, t.url]
        pick = t.chosen
        link = f"https://music.youtube.com/watch?v={t.video_id}" if t.video_id else ""
        report.append([t.status, *source, *(song_cells(pick) if pick else [""] * 4), pick.score if pick else "", link, t.note])
        if t.status in (*NEEDS_REVIEW, "skipped"):
            best = t.candidates[0] if t.candidates else None
            closest = [best.score, best.title, ", ".join(best.artists), best.url] if best else [""] * 4
            unmatched.append([t.status, *source, t.note, *closest])
            for rank, c in enumerate(t.candidates, 1):
                alternatives.append(
                    [t.song.title, ", ".join(t.song.artists), rank, c.score, *song_cells(c), "; ".join(c.problems), c.url]
                )

    source_columns = [*song_columns, "isrc", "spotify_url"]
    _write_csv(
        config.REPORT_CSV,
        ["status", *source_columns, *(f"youtube_{c}" for c in song_columns), "score", "youtube_url", "note"],
        report,
    )
    _write_csv(
        config.UNMATCHED_CSV,
        ["status", *source_columns, "reason", "closest_score", "closest_title", "closest_artists", "closest_url"],
        unmatched,
    )
    _write_csv(
        config.ALTERNATIVES_CSV,
        ["spotify_title", "spotify_artists", "rank", "score", *song_columns, "differences", "youtube_url"],
        alternatives,
    )


def summary(store: Store) -> None:
    c = store.counts()
    print(
        f"""
{sum(c.values())} Spotify liked songs
  {c['liked']:>5} transferred
  {c['exists']:>5} already there or repeated
  {c['matched']:>5} matched, ready to like
  {c['review']:>5} need your review
  {c['unmatched']:>5} without a match
  {c['skipped']:>5} skipped by you
  {c['pending']:>5} not searched yet
Reports: {config.DATA}"""
    )
    if c["review"] or c["unmatched"]:
        print("Choose alternatives: python migrate.py review")


# --- commands ------------------------------------------------------------------------


def cmd_setup(args) -> None:
    if args.service in ("all", "spotify"):
        auth.setup_spotify()
    if args.service in ("all", "youtube"):
        auth.setup_youtube()
    print("\nNext, a trial that changes nothing: python migrate.py run --dry-run --limit 20")


def cmd_run(args) -> None:
    store = Store(config.DB)
    sp, ytm = auth.spotify(), auth.youtube()
    account = ytm.account_name()
    print(f"YouTube Music account: {account}")
    try:
        print(f"{sync_spotify(sp, store, full=args.refresh)} liked songs on Spotify")
        liked = ytm.liked()
        print(f"{len(liked)} songs already liked on YouTube Music")
        match_songs(store, ytm, liked, args.limit)
        if args.dry_run:
            print("\nDry run: nothing was liked. Matches are saved, so the real run will not search again.")
        elif like_songs(store, ytm, liked, account, args.limit, args.yes):
            check_likes(store, ytm)
    finally:  # also after Ctrl+C or a rate limit
        export(store)
        summary(store)
        store.close()


def cmd_review(args) -> None:
    from review_gui import ReviewApp

    store = Store(config.DB)
    if not store.tracks(*NEEDS_REVIEW, limit=1):
        print("Nothing to review.")
        return
    ReviewApp(store, auth.youtube(optional=True)).run()
    export(store)
    summary(store)
    if store.counts()["matched"]:
        print("Like the songs you chose: python migrate.py run")


def cmd_verify(args) -> None:
    check_likes(Store(config.DB), auth.youtube(), args.requeue)


def cmd_export(args) -> None:
    store = Store(config.DB)
    export(store)
    summary(store)


def positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252, titles do not fit
        stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Move Spotify Liked Songs to YouTube Music likes.")
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("setup", help="connect your accounts, step by step")
    p.add_argument("service", nargs="?", choices=["all", "spotify", "youtube"], default="all")
    p.set_defaults(run=cmd_setup)

    p = commands.add_parser("run", help="match and like songs; run again to resume")
    p.add_argument("--dry-run", action="store_true", help="match and write reports, like nothing")
    p.add_argument("--limit", type=positive, metavar="N", help="handle at most N songs")
    p.add_argument("--yes", action="store_true", help="do not ask before liking")
    p.add_argument("--refresh", action="store_true", help="read the whole Spotify library again")
    p.set_defaults(run=cmd_run)

    p = commands.add_parser("review", help="pick from up to 30 alternatives in a window")
    p.set_defaults(run=cmd_review)

    p = commands.add_parser("verify", help="check that transferred songs are in your likes")
    p.add_argument("--requeue", action="store_true", help="like missing ones again on the next run")
    p.set_defaults(run=cmd_verify)

    p = commands.add_parser("export", help="write the CSV reports and show totals")
    p.set_defaults(run=cmd_export)

    args = parser.parse_args()
    try:
        args.run(args)
    except StopRun as e:
        print(f"\nStopped: {e}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("\nStopped. Progress is saved; run the same command to continue.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    sys.exit(main())
