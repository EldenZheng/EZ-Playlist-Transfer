"""The two halves of a move: find everything on YouTube Music, then add it."""
from collections import Counter
from dataclasses import dataclass, field

from common import StopRun, bar, how, human_time, plural, say
from matcher import REVIEW_SCORE, Candidate, SongIndex
from store import KINDS, Item, Playlist, Store
from youtube_music import LimitReached, Refused, YouTubeMusic

MAX_FAILURES_IN_A_ROW = 5
PLAYLIST_BATCH = 50

# Rough seconds per item, only for the estimate shown before starting. The bars measure the real speed.
SEARCH_SECONDS = {"song": 1.3, "album": 2.0, "artist": 0.8, "podcast": 0.8, "episode": 0.8}
ADD_SECONDS = 1.6

VERBS = {"song": "like", "album": "save", "artist": "subscribe to", "podcast": "save", "episode": "save"}


# --- finding ------------------------------------------------------------------------


@dataclass
class Known:
    """What is already in YouTube Music, or about to be."""

    existing: set[str] = field(default_factory=set)
    taken: set[str] = field(default_factory=set)
    index: SongIndex = field(default_factory=SongIndex)
    channels: dict[str, str] = field(default_factory=dict)


def _ids(candidates: list[Candidate]) -> set[str]:
    return {i for c in candidates for i in (c.id, c.playlist_id) if i}


def _known(store: Store, kind: str, existing: list[Candidate]) -> Known:
    known = Known(existing=_ids(existing), taken=_ids(existing))
    if kind == "song":
        for c in existing:
            known.index.add(c, c.id)
    if kind == "artist":
        known.channels = store.channels()
    for item in store.items(kind, "matched", "added"):
        if item.in_library:
            known.taken.add(item.target_id)
        if kind == "song":
            known.index.add(item.song, item.target_id)
    return known


def match_items(
    store: Store,
    ytm: YouTubeMusic,
    kind: str,
    existing: list[Candidate],
    parts: set[str] | None = None,
    limit: int | None = None,
) -> None:
    """Find a counterpart for everything pending. Changes nothing on YouTube Music."""
    pending = store.items(kind, "pending", parts=parts, limit=limit)
    if not pending:
        return
    known = _known(store, kind, existing)
    tally: Counter = Counter()
    failures = 0
    with bar(pending, f"Finding {kind}s") as progress:
        for item in progress:
            try:
                status, note = _match_one(store, ytm, item, known)
                failures = 0
            except (StopRun, LimitReached):
                raise
            except Exception as e:  # one odd search result must not end a long run
                failures += 1
                status, note = "error", f"will retry next run: {type(e).__name__}: {e}"
                store.update(item, "pending", note=note)
                if failures >= MAX_FAILURES_IN_A_ROW:
                    raise StopRun(f"{failures} searches failed in a row. Last: {note}") from e
            tally[status] += 1
            if status in ("review", "unmatched", "error"):
                label = {"review": "check", "unmatched": "no match", "error": "error"}[status]
                say(f"  {label}: {item.label} ({note})")
            progress.set_postfix_str(
                f"{tally['matched'] + tally['exists']} found, {tally['review']} to check, {tally['unmatched']} missing"
            )


def _match_one(store: Store, ytm: YouTubeMusic, item: Item, known: Known) -> tuple[str, str]:
    if not item.song.title:
        note = "Spotify no longer has details for this"
        store.update(item, "unmatched", note=note)
        return "unmatched", note

    def settle(target: str, also: str = "", candidates: list[Candidate] | None = None) -> tuple[str, str]:
        if item.in_library and known.taken & {target, also}:
            there = known.existing & {target, also}
            status, note = "exists", "already in YouTube Music" if there else "repeats another Spotify entry"
        else:
            status, note = "matched", ""
            if item.in_library:
                known.taken.add(target)
            if item.kind == "song":
                known.index.add(item.song, target)
        store.update(item, status, target, note, candidates)
        return status, note

    if item.kind == "song" and (target := known.index.find(item.song)):
        return settle(target)
    if item.kind == "artist" and (channel := known.channels.get(item.song.title)):
        return settle(channel, candidates=[Candidate(item.song.title, id=channel, kind="artist", score=100.0)])

    candidates = ytm.find(item.kind, item.song)
    best = candidates[0] if candidates else None
    if best and best.auto:
        return settle(best.id, best.playlist_id, candidates)
    status = "review" if best and best.score >= REVIEW_SCORE else "unmatched"
    note = "; ".join(best.problems) if best else "no results"
    store.update(item, status, None, note, candidates)
    return status, note


# --- adding -------------------------------------------------------------------------------


def add_items(
    store: Store, ytm: YouTubeMusic, kind: str, existing: list[Candidate], limit: int | None = None
) -> int:
    """Like, save or subscribe, oldest first. Returns how many were added."""
    ready = store.items(kind, "matched", parts={"songs"}, limit=limit)
    if not ready:
        return 0
    done = _ids(existing)
    count = 0
    refused: list[tuple[Item, str]] = []  # since the last success

    def settle_refused() -> None:
        for item, why in refused:
            say(f"  refused: {item.label}")
            store.update(item, "review", None, why)
        refused.clear()

    for item in bar(ready, f"Adding {kind}s"):
        if item.target_id in done:
            store.update(item, "exists", item.target_id, "already in YouTube Music")
            continue
        try:
            ytm.add(kind, item.target_id)
        except LimitReached as e:
            say(f"  YouTube allows no more {kind}s for now. The rest stays queued, run again in a few hours. ({e})")
            break
        except Refused as e:
            refused.append((item, str(e)))
            if len(refused) >= MAX_FAILURES_IN_A_ROW:
                # Probably a limit, not a problem with these entries, so they stay queued.
                say(f"  YouTube refused {len(refused)} {kind}s in a row. The rest stays queued, run again later. ({e})")
                refused.clear()
                break
            continue
        store.update(item, "added", item.target_id, item.note)
        done.add(item.target_id)
        count += 1
        settle_refused()  # something worked, so the earlier refusals were about those entries
    settle_refused()
    return count


def ready_playlists(store: Store, parts: set[str], limit: int | None = None) -> list[Playlist]:
    return [p for p in store.playlists() if p.ready and p.part in parts][:limit]


def build_playlists(store: Store, ytm: YouTubeMusic, parts: set[str], limit: int | None = None) -> int:
    """Create playlists and add the songs still missing from them. Returns how many songs were added."""
    ready = ready_playlists(store, parts, limit)
    if not ready:
        return 0
    count = 0
    with bar(label="Filling playlists", total=sum(len(p.todo) for p in ready)) as progress:
        for playlist in ready:
            progress.set_postfix_str(playlist.name)
            try:
                count += _fill(store, ytm, playlist, progress)
            except LimitReached as e:
                say(f"  YouTube allows no more playlist changes for now. Run again in a few hours. ({e})")
                break
            except Refused as e:
                say(f'  "{playlist.name}": {e}')
                store.set_playlist(playlist, playlist.target_id, str(e))
    return count


def _fill(store: Store, ytm: YouTubeMusic, playlist: Playlist, progress) -> int:
    if playlist.target_id:
        present = ytm.playlist_songs(playlist.target_id)
    else:
        present = set()
        # Saved at once, so a stop after this point continues with the same playlist.
        store.set_playlist(playlist, ytm.create_playlist(playlist.name, playlist.description))

    todo: list[tuple[str, str]] = []
    for song_id, video_id in playlist.todo:
        if video_id in present:  # there already, or two Spotify songs with one counterpart
            store.mark_in_playlist(playlist, [song_id])
            progress.update()
        else:
            present.add(video_id)
            todo.append((song_id, video_id))

    count = failed = in_a_row = 0
    for start in range(0, len(todo), PLAYLIST_BATCH):
        batch = todo[start : start + PLAYLIST_BATCH]
        try:
            ytm.add_to_playlist(playlist.target_id, [video_id for _, video_id in batch])
            store.mark_in_playlist(playlist, [song_id for song_id, _ in batch])
            count += len(batch)
            progress.update(len(batch))
            continue
        except Refused:
            pass  # one bad song refuses the whole batch, so find it
        for song_id, video_id in batch:
            try:
                ytm.add_to_playlist(playlist.target_id, [video_id])
            except Refused as e:
                failed += 1
                in_a_row += 1
                if in_a_row >= MAX_FAILURES_IN_A_ROW:
                    raise Refused(f"stopped after {in_a_row} refused songs in a row, the playlist may be full") from e
            else:
                in_a_row = 0
                store.mark_in_playlist(playlist, [song_id])
                count += 1
            progress.update()
    store.set_playlist(playlist, playlist.target_id, f"{plural(failed, 'song')} refused by YouTube" if failed else "")
    return count


# --- planning and checking -------------------------------------------------------------------


def search_plan(store: Store, kinds: list[str], parts: set[str], limit: int | None) -> str:
    counts = {k: len(store.items(k, "pending", parts=parts, limit=limit)) for k in kinds}
    if not any(counts.values()):
        return ""
    parts = ", ".join(plural(n, k) for k, n in counts.items() if n)
    return f"To find: {parts}. Takes {human_time(sum(SEARCH_SECONDS[k] * n for k, n in counts.items()))}."


def add_plan(store: Store, parts: set[str], limit: int | None) -> str:
    """What would be added, or an empty string if there is nothing."""
    lines, seconds = [], 0.0
    for kind in KINDS:
        if f"{kind}s" in parts and (n := len(store.items(kind, "matched", parts={"songs"}, limit=limit))):
            lines.append(f"  {VERBS[kind]} {plural(n, kind)}")
            seconds += n * ADD_SECONDS
    if ready := ready_playlists(store, parts, limit):
        songs = sum(len(p.todo) for p in ready)
        lines.append(f"  fill {plural(len(ready), 'private playlist')} with {plural(songs, 'song')}")
        seconds += ADD_SECONDS * (2 * len(ready) + songs / PLAYLIST_BATCH)
        if undecided := sum(p.undecided for p in ready):
            lines.append(
                f"    {plural(undecided, 'playlist song')} still to decide: {how('review')}\n"
                "    Decide first to keep the order. Songs added later go to the end of a playlist."
            )
    return "\n".join([*lines, f"  This takes {human_time(seconds)}."]) if lines else ""


def check(store: Store, ytm: YouTubeMusic, requeue: bool = False) -> int:
    """Compare what this tool added with what YouTube Music now lists. Returns how many are missing."""
    missing: list[Item] = []
    for kind in KINDS:
        ours = store.items(kind, "added")
        if not ours:
            continue
        current = ytm.existing(kind)
        ids = _ids(current)
        index = SongIndex()
        if kind == "song":
            for c in current:
                index.add(c, c.id)  # YouTube may list the same song under another id
        second = {c.id: c.playlist_id for item in ours for c in item.candidates}
        lost = [
            item
            for item in ours
            if not ids & {item.target_id, second.get(item.target_id)} and not (kind == "song" and index.find(item.song))
        ]
        say(f"Check: {len(ours) - len(lost):,} of {plural(len(ours), kind)} added are in your YouTube Music library.")
        for item in lost[:20]:
            say(f"  not listed: {item.label}")
        if len(lost) > 20:
            say(f"  ...and {len(lost) - 20} more")
        missing += lost
    if missing and requeue:
        for item in missing:
            store.update(item, "matched", item.target_id, item.note)
        say(f"{len(missing)} will be added again on the next run.")
    elif missing:
        say(f"New entries can take a few minutes to show. Check later: {how('verify')}")
        say(f"If they stay missing: {how('verify --requeue')}")
    return len(missing)
