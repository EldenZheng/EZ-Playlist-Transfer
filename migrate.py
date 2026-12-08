"""Move a Spotify library to YouTube Music. Run `python migrate.py -h` for commands."""
import argparse
import sys

import auth
import config
import spotify_reader
import transfer
from common import StopRun, plural, say
from reports import export, summary
from store import KINDS, NEEDS_REVIEW, Store
from youtube_music import LimitReached

# In this order: songs teach the tool which YouTube channel belongs to which artist.
PARTS = {
    "songs": spotify_reader.sync_songs,
    "playlists": spotify_reader.sync_playlists,
    "albums": spotify_reader.sync_albums,
    "artists": spotify_reader.sync_artists,
}


def cmd_setup(args) -> None:
    if args.service in ("all", "spotify"):
        auth.setup_spotify()
    if args.service in ("all", "youtube"):
        auth.setup_youtube()
    print("\nNext, a trial that changes nothing: python migrate.py run --dry-run --limit 20")


def cmd_run(args) -> None:
    what = set(args.what or PARTS)
    kinds = [k for k in KINDS if f"{k}s" in what or (k == "song" and "playlists" in what)]
    scope = "all" if {"songs", "playlists"} <= what else "library" if "songs" in what else "playlists"

    store = Store(config.DB)
    sp, ytm = auth.spotify(), auth.youtube()
    account = ytm.account_name()
    say(f"YouTube Music account: {account}")
    try:
        for part, sync in PARTS.items():
            if part in what:
                sync(sp, store, full=args.refresh)

        say("Reading your YouTube Music library...")
        existing = {kind: ytm.existing(kind) for kind in kinds}
        say("  Already there: " + ", ".join(plural(len(found), kind) for kind, found in existing.items()))

        if plan := transfer.search_plan(store, kinds, scope, args.limit):
            say(plan)
        for kind in kinds:
            transfer.match_items(store, ytm, kind, existing[kind], scope if kind == "song" else "all", args.limit)

        plan = transfer.add_plan(store, what, args.limit)
        if args.dry_run:
            say(f"\nDry run, nothing was changed. The real run would:\n{plan or '  add nothing'}")
            say("Matches are saved, so it will not search again.")
        elif not plan:
            say("\nNothing new to add.")
        elif args.yes or _confirm(account, plan):
            _add(store, ytm, what, existing, args.limit)
    except LimitReached as e:
        raise StopRun(f"YouTube Music asks to try again later: {e}") from e
    finally:  # also after Ctrl+C or a rate limit
        export(store)
        summary(store)
        store.close()


def _confirm(account: str, plan: str) -> bool:
    say(f'\nOn YouTube Music, as "{account}", this will:\n{plan}')
    if input("Continue? [y/N] ").strip().lower() in ("y", "yes"):
        return True
    say("Nothing was changed.")
    return False


def _add(store: Store, ytm, what: set[str], existing: dict, limit: int | None) -> None:
    added = 0
    for kind in KINDS:
        if f"{kind}s" in what:
            added += transfer.add_items(store, ytm, kind, existing[kind], limit)
    if "playlists" in what:
        transfer.build_playlists(store, ytm, limit)
    if added:
        transfer.check(store, ytm)


def cmd_review(args) -> None:
    from review_gui import ReviewApp

    store = Store(config.DB)
    if not any(store.items(kind, *NEEDS_REVIEW, limit=1) for kind in KINDS):
        print("Nothing to review.")
        return
    ReviewApp(store, auth.youtube(optional=True)).run()
    export(store)
    summary(store)
    print("Add what you chose: python migrate.py run")


def cmd_verify(args) -> None:
    transfer.check(Store(config.DB), auth.youtube(), args.requeue)


def cmd_export(args) -> None:
    store = Store(config.DB)
    export(store)
    summary(store)


def positive(text: str) -> int:
    if (value := int(text)) < 1:
        raise argparse.ArgumentTypeError("must be 1 or more")
    return value


def part(text: str) -> str:
    if text not in PARTS:
        raise argparse.ArgumentTypeError(f"{text!r} is not one of: {', '.join(PARTS)}")
    return text


def main() -> int:
    for stream in (sys.stdout, sys.stderr):  # Windows consoles default to cp1252, titles do not fit
        stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Move a Spotify library to YouTube Music.")
    commands = parser.add_subparsers(dest="command", required=True)

    p = commands.add_parser("setup", help="connect your accounts, step by step")
    p.add_argument("service", nargs="?", choices=["all", "spotify", "youtube"], default="all")
    p.set_defaults(run=cmd_setup)

    p = commands.add_parser("run", help="find and add everything; run again to resume")
    p.add_argument("what", nargs="*", type=part, help=f"only these: {', '.join(PARTS)} (default: all)")
    p.add_argument("--dry-run", action="store_true", help="find matches and write reports, change nothing")
    p.add_argument("--limit", type=positive, metavar="N", help="handle at most N of each kind")
    p.add_argument("--yes", action="store_true", help="do not ask before adding")
    p.add_argument("--refresh", action="store_true", help="read everything on Spotify again, not only what is new")
    p.set_defaults(run=cmd_run)

    p = commands.add_parser("review", help="pick from up to 30 alternatives in a window")
    p.set_defaults(run=cmd_review)

    p = commands.add_parser("verify", help="check that everything added is in your library")
    p.add_argument("--requeue", action="store_true", help="add missing ones again on the next run")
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
