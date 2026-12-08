"""One run: read Spotify, find everything on YouTube Music, then add it. Used by the window and by migrate.py."""
import auth
import config
import spotify_reader
import transfer
from common import StopRun, plural, say
from history import sync_history
from reports import export, overview
from store import KINDS, Store
from youtube_music import LimitReached

# In this order: songs teach the tool which YouTube channel belongs to which artist.
PARTS = {
    "songs": spotify_reader.sync_songs,
    "playlists": spotify_reader.sync_playlists,
    "history": sync_history,
    "albums": spotify_reader.sync_albums,
    "artists": spotify_reader.sync_artists,
    "podcasts": spotify_reader.sync_podcasts,
    "episodes": spotify_reader.sync_episodes,
    "audiobooks": spotify_reader.sync_audiobooks,
}
WITHOUT_PREMIUM = {"history"}  # comes from a file, not from Spotify's API


def run(parts: set[str], confirm=None, limit: int | None = None, refresh: bool = False) -> None:
    """`confirm` gets the account name and the plan, and says if it may go ahead. None = dry run."""
    kinds = [k for k in KINDS if f"{k}s" in parts or (k == "song" and parts & {"playlists", "history"})]
    store = Store(config.DB)
    try:
        ytm = auth.youtube()
        account = ytm.account_name()
        say(f"YouTube Music account: {account}")
        sp = _open_spotify(store, parts)
    except BaseException:
        store.close()
        raise
    try:
        for part, sync in PARTS.items():
            if part in parts and (sp or part in WITHOUT_PREMIUM):
                sync(sp, store, full=refresh)

        say("Reading your YouTube Music library...")
        existing = {kind: ytm.existing(kind) for kind in kinds}
        say("  Already there: " + (", ".join(plural(len(found), kind) for kind, found in existing.items()) or "-"))

        if plan := transfer.search_plan(store, kinds, parts, limit):
            say(plan)
        for kind in kinds:
            transfer.match_items(store, ytm, kind, existing[kind], parts, limit)

        plan = transfer.add_plan(store, parts, limit)
        if confirm is None:
            say(f"\nDry run, nothing was changed. The real run would:\n{plan or '  add nothing'}")
            say("Matches are saved, so it will not search again.")
        elif not plan:
            say("\nNothing new to add.")
        elif confirm(account, plan):
            _add(store, ytm, parts, existing, limit)
        else:
            say("Nothing was changed.")
    except LimitReached as e:
        raise StopRun(f"YouTube Music asks to try again later: {e}") from e
    finally:  # also after Ctrl+C or a rate limit
        export(store)
        store.close()


def _open_spotify(store: Store, parts: set[str]):
    """None if Spotify is not needed, or if it is locked but there is something to do without it."""
    if parts <= WITHOUT_PREMIUM:
        return None
    sp = auth.spotify()
    try:
        spotify_reader.check_access(sp)
    except spotify_reader.NeedsPremium as e:
        if not parts & (WITHOUT_PREMIUM | set(overview(store))):
            raise
        say(f"{e}\nContinuing with your listening history and what was read from Spotify before.")
        return None
    return sp


def _add(store: Store, ytm, parts: set[str], existing: dict, limit: int | None) -> None:
    added = 0
    for kind in KINDS:
        if f"{kind}s" in parts:
            added += transfer.add_items(store, ytm, kind, existing[kind], limit)
    transfer.build_playlists(store, ytm, parts, limit)
    if added:
        transfer.check(store, ytm)
