"""Move a Spotify library to YouTube Music. Opens the window, or runs one command: see `python migrate.py -h`."""
import argparse
import sys
import webbrowser

import auth
import config
import runner
import transfer
from common import StopRun, plural, say
from reports import export, overview, summary
from runner import PARTS
from store import KINDS, NEEDS_REVIEW, Store


def cmd_window(args) -> None:
    from app import App

    App().run()


def cmd_setup(args) -> None:
    if args.service in ("all", "spotify"):
        auth.setup_spotify()
    if args.service in ("all", "youtube"):
        auth.setup_youtube()
    print("\nNext, a trial that changes nothing: python migrate.py run --dry-run --limit 20")


def cmd_run(args) -> None:
    confirm = None if args.dry_run else (lambda account, plan: True) if args.yes else _confirm
    try:
        runner.run(set(args.what or PARTS), confirm, args.limit, args.refresh)
    finally:
        _summary()


def _confirm(account: str, plan: str) -> bool:
    say(f'\nOn YouTube Music, as "{account}", this will:\n{plan}')
    return input("Continue? [y/N] ").strip().lower() in ("y", "yes")


def _summary() -> None:
    store = Store(config.DB)
    if overview(store):  # something was read from Spotify
        summary(store)
    store.close()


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


def cmd_copy(args) -> None:
    """Spotify does not let apps read playlists of other people, but you can copy them in Spotify itself."""
    blocked = [p for p in Store(config.DB).playlists() if p.blocked and not p.copied]
    if not blocked:
        print("No playlists to copy. If you have not done so yet, first run: python migrate.py run playlists --dry-run")
        return
    print(
        f"""{plural(len(blocked), 'playlist')} to copy. For each one, in the Spotify desktop app or web player:
  1. Click a song, then press Ctrl+A to select all songs.
  2. Right-click, choose "Add to playlist", then "New playlist".
  3. Give the new playlist the same name, so this tool knows it is done.
"""
    )
    for n, p in enumerate(blocked, 1):
        if input(f"[{n}/{len(blocked)}] {p.name}: press Enter to open it, or type s to skip: ").strip().lower() != "s":
            webbrowser.open(p.url)
    print("\nWhen you have copied them: python migrate.py run playlists")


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
        if stream:  # there is none when started without a console
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Move a Spotify library to YouTube Music.")
    parser.set_defaults(run=cmd_window)
    commands = parser.add_subparsers(title="commands", description="Without a command, the window opens.")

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

    p = commands.add_parser("copy", help="copy playlists other people own, so they can be moved")
    p.set_defaults(run=cmd_copy)

    p = commands.add_parser("verify", help="check that everything added is in your library")
    p.add_argument("--requeue", action="store_true", help="add missing ones again on the next run")
    p.set_defaults(run=cmd_verify)

    p = commands.add_parser("export", help="write the CSV reports and show totals")
    p.set_defaults(run=cmd_export)

    args = parser.parse_args()
    for folder in (config.COVERS, config.HISTORY):  # there from the start, so they are easy to find
        folder.mkdir(exist_ok=True)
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
