import csv
import json
import sys

import pytest
import requests
from spotipy.exceptions import SpotifyException
from ytmusicapi.exceptions import YTMusicServerError

import auth
import common
import config
import migrate
import reports
import spotify_reader
import transfer
from common import StopRun
from matcher import Candidate, Song, judge, rank, same_recording, strip_noise
from store import Store
from youtube_music import YouTubeMusic


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No real waiting, and no writing to the real data folder."""
    sleeps = []
    monkeypatch.setattr(common.time, "sleep", sleeps.append)
    monkeypatch.setattr(config, "DATA", tmp_path)
    for name in ("DB", "REPORT_CSV", "UNMATCHED_CSV", "ALTERNATIVES_CSV", "PLAYLISTS_CSV"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    return sleeps


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


# --- matching ------------------------------------------------------------------------


def verdict(source, title, artists, album="", duration=None, **extra):
    c = Candidate(title, artists, album, source.duration if duration is None else duration, id="v", **extra)
    return judge(source, c)


LOVE_STORY = Song("Love Story", ["Taylor Swift"], "Fearless", 235)


@pytest.mark.parametrize(
    "source, title, artists, album, duration",
    [
        (Song("Wonderwall - Remastered", ["Oasis"], "Morning Glory", 258), "Wonderwall", ["Oasis"], "Morning Glory", 259),
        (Song("Hotel California - 2013 Remaster", ["Eagles"], "Hotel California", 391), "Hotel California", ["The Eagles"], "Legacy", 392),
        (Song("Señorita", ["Shawn Mendes", "Camila Cabello"], "", 191), "Senorita", ["Shawn Mendes & Camila Cabello"], "", 191),
        (Song("晴天", ["Jay Chou"], "葉惠美", 269), "晴天", ["周杰倫"], "葉惠美", 270),
        (Song("Love Story (Taylor’s Version)", ["Taylor Swift"], "", 235), "Love Story (Taylor's Version)", ["Taylor Swift"], "", 236),
        (Song("Levitating (feat. DaBaby)", ["Dua Lipa", "DaBaby"], "", 203), "Levitating (feat. DaBaby)", ["Dua Lipa"], "", 204),
    ],
)
def test_accepts_same_recording(source, title, artists, album, duration):
    assert verdict(source, title, artists, album, duration).problems == []


@pytest.mark.parametrize(
    "source, title, artists, duration",
    [
        (LOVE_STORY, "Love Story (Taylor’s Version)", ["Taylor Swift"], 236),
        (LOVE_STORY, "Love Story", ["Some Cover Band"], 235),
        (LOVE_STORY, "Love Story (Live)", ["Taylor Swift"], 235),
        (LOVE_STORY, "Love Story", ["Taylor Swift"], 260),
        (LOVE_STORY, "Love Story", ["Taylor Swift"], 0),
        (Song("Levitating", ["Dua Lipa"], "", 203), "Levitating (feat. DaBaby)", ["Dua Lipa"], 203),
        (Song("Levitating (feat. DaBaby)", ["Dua Lipa", "DaBaby"], "", 203), "Levitating", ["Dua Lipa"], 203),
        (Song("Runaway, Pt. 1", ["A"], "", 200), "Runaway, Pt. 2", ["A"], 200),
        (Song("Queen", ["Queen"], "", 200), "Queen", ["Queen Latifah"], 200),
        (Song("晴天", ["Jay Chou"], "晴天", 269), "晴天", ["別人"], 269),
    ],
)
def test_sends_other_recordings_to_review(source, title, artists, duration):
    assert verdict(source, title, artists, duration=duration).problems


def test_videos_are_never_accepted_automatically():
    assert verdict(LOVE_STORY, "Love Story", ["Taylor Swift"], is_song=False).problems == ["video, not a song"]


def test_strip_noise_keeps_version_words():
    assert strip_noise("Song (feat. X) [Official Video]") == "Song"
    assert strip_noise("Song - Live / Remastered 2009") == "Song - Live / Remastered 2009"
    assert strip_noise("Song feat. X (Remix)") == "Song(Remix)"
    assert strip_noise("(Remastered)") == "(Remastered)"  # never empty


def test_rank_removes_repeats_and_limits():
    found = [Candidate("Love Story", ["Taylor Swift"], "Fearless", 235, id=f"v{i % 40}") for i in range(80)]
    ranked = rank(LOVE_STORY, found, 30)
    assert [c.id for c in ranked] == [f"v{i}" for i in range(30)]


def test_explicit_version_wins_tie():
    source = Song("SICKO MODE", ["Travis Scott"], "ASTROWORLD", 312, explicit=True)
    clean = Candidate("SICKO MODE", ["Travis Scott"], "ASTROWORLD", 312, explicit=False, id="clean")
    explicit = Candidate("SICKO MODE", ["Travis Scott"], "ASTROWORLD", 312, explicit=True, id="explicit")
    assert rank(source, [clean, explicit], 30)[0].id == "explicit"


def test_same_recording_is_strict():
    assert same_recording(LOVE_STORY, Song("Love Story", ["Taylor Swift"], "Other Album", 237))
    assert not same_recording(LOVE_STORY, Song("Love Story (Taylor’s Version)", ["Taylor Swift"], "", 235))
    solo = Song("Levitating", ["Dua Lipa"], "", 203)
    assert not same_recording(solo, Song("Levitating (feat. DaBaby)", ["Dua Lipa", "DaBaby"], "", 203))


ALBUM = Song("Fearless", ["Taylor Swift"], year=2008, tracks=13, explicit=False)


@pytest.mark.parametrize(
    "title, artists, year, problem",
    [
        ("Fearless", ["Taylor Swift"], 2008, None),
        ("Fearless (Remastered)", ["Taylor Swift"], 2015, None),
        ("Fearless (Taylor's Version)", ["Taylor Swift"], 2021, "other version: version"),
        ("Fearless (Deluxe)", ["Taylor Swift"], 2008, "other edition"),
        ("Fearless", ["Someone Else"], 2008, "artist differs"),
    ],
)
def test_albums(title, artists, year, problem):
    c = judge(ALBUM, Candidate(title, artists, year=year, id="x", kind="album"))
    assert c.problems == ([problem] if problem else [])


# --- Spotify ----------------------------------------------------------------------------


def track(i, **extra):
    return {
        "id": i, "name": f"Song {i}", "type": "track", "duration_ms": 200499,
        "artists": [{"name": f"Artist {i}"}], "album": {"name": "B"}, **extra,
    }  # fmt: skip


class FakeSpotify:
    """playlists: {id: (snapshot, entries)}, where entries=None means it cannot be read."""

    def __init__(self, songs=(), albums=(), artists=(), playlists=None, errors=()):
        self.songs, self.albums, self.artists = list(songs), list(albums), list(artists)
        self.playlists, self.errors, self.calls = playlists or {}, list(errors), []

    def _page(self, name, everything, limit, offset, wrap):
        self.calls.append(name)
        if self.errors:
            raise self.errors.pop(0)
        more = offset + limit < len(everything)
        return {
            "items": [wrap(x) for x in everything[offset : offset + limit]],
            "total": len(everything),
            "next": "url" if more else None,
        }

    def current_user_saved_tracks(self, limit, offset):
        return self._page("songs", self.songs, limit, offset, lambda i: {"track": track(i)})

    def current_user_saved_albums(self, limit, offset):
        def wrap(i):
            return {"album": {
                "id": i, "name": f"Album {i}", "artists": [{"name": f"Artist {i}"}], "release_date": "2011-10-18",
                "total_tracks": 10, "tracks": {"items": [{"explicit": False}]},
            }}  # fmt: skip

        return self._page("albums", self.albums, limit, offset, wrap)

    def current_user_followed_artists(self, limit, after):
        start = self.artists.index(after) + 1 if after else 0
        page = self._page("artists", self.artists, limit, start, lambda i: {"id": i, "name": f"Artist {i}"})
        page["cursors"] = {"after": page["items"][-1]["id"] if page["next"] else None}
        return {"artists": page}

    def current_user_playlists(self, limit, offset):
        def wrap(i):
            return {"id": i, "name": f"List {i}", "description": "Rock &amp; <b>roll</b>", "snapshot_id": self.playlists[i][0]}

        return self._page("playlists", list(self.playlists), limit, offset, wrap)

    def playlist_items(self, playlist_id, limit, offset):
        entries = self.playlists[playlist_id][1]
        if entries is None:
            self.calls.append(playlist_id)
            raise SpotifyException(403, -1, "Forbidden")
        return self._page(playlist_id, entries, limit, offset, lambda e: {"item": track(e) if isinstance(e, str) else e})


def ids(store, kind="song", **kwargs):
    return [item.id for item in store.items(kind, **kwargs)]


def statuses(store, kind="song"):
    return {item.id: item.status for item in store.items(kind)}


def set_status(store, item_id, status, target=None, kind="song"):
    store.update(next(i for i in store.items(kind) if i.id == item_id), status, target)


def test_reads_everything_then_only_new_likes(store):
    old = [f"s{i}" for i in range(120, 0, -1)]
    assert spotify_reader.sync_songs(FakeSpotify(old), store) == 120
    assert ids(store) == old[::-1]  # oldest first
    assert store.items("song")[0].song.duration == 200

    sp = FakeSpotify(["new2", "new1", *old])
    spotify_reader.sync_songs(sp, store)
    assert len(sp.calls) == 1
    assert ids(store) == [*old[::-1], "new1", "new2"]


def test_drops_unliked_songs_but_keeps_progress(store):
    spotify_reader.sync_songs(FakeSpotify(["c", "b", "a"]), store)
    set_status(store, "a", "added", "va")
    set_status(store, "c", "matched", "vc")
    spotify_reader.sync_songs(FakeSpotify(["d", "c"]), store)
    assert statuses(store) == {"a": "added", "c": "matched", "d": "pending"}


def test_reads_albums_and_artists_over_several_pages(store):
    names = [f"x{i}" for i in range(70)]
    sp = FakeSpotify(albums=names, artists=names)
    assert spotify_reader.sync_albums(sp, store) == 70
    assert spotify_reader.sync_artists(sp, store) == 70
    album = store.items("album")[0].song
    assert (album.year, album.tracks, album.explicit) == (2011, 10, False)
    assert len(ids(store, "artist")) == 70


def test_reads_playlists_again_only_if_changed(store):
    sp = FakeSpotify(playlists={"p": ("1", ["a", "b"]), "q": ("1", ["b", "c"])})
    spotify_reader.sync_playlists(sp, store)
    assert ids(store) == ["a", "b", "c"]
    assert not any(item.in_library for item in store.items("song"))

    sp.playlists["q"] = ("2", ["c"])
    sp.calls.clear()
    spotify_reader.sync_playlists(sp, store)
    assert sp.calls == ["playlists", "q"]

    del sp.playlists["p"]
    spotify_reader.sync_playlists(sp, store)
    assert ids(store) == ["c"]


def test_playlist_with_local_file_podcast_and_removed_song(store):
    local = track(None, is_local=True, uri="spotify:local:A:B:C:200", name="My Demo")
    entries = ["a", local, {"type": "episode", "id": "e", "name": "Podcast"}, {}]
    spotify_reader.sync_playlists(FakeSpotify(playlists={"p": ("1", entries)}), store)
    playlist = store.playlists()[0]
    assert (playlist.total, playlist.left_out) == (2, 2)
    mine = store.items("song")[1]
    assert (mine.song.title, mine.url) == ("My Demo", "")


def test_playlist_of_someone_else_is_reported_not_fatal(store):
    sp = FakeSpotify(playlists={"theirs": ("1", None), "mine": ("1", ["a"])})
    spotify_reader.sync_playlists(sp, store)
    assert {p.id: p.blocked for p in store.playlists()} == {"theirs": True, "mine": False}


def test_unliked_song_stays_if_a_playlist_has_it(store):
    sp = FakeSpotify(["b", "a"], playlists={"p": ("1", ["a"])})
    spotify_reader.sync_songs(sp, store)
    spotify_reader.sync_playlists(sp, store)
    sp.songs = []
    spotify_reader.sync_songs(sp, store)
    assert {i.id: i.in_library for i in store.items("song")} == {"a": False}


def test_spotify_rate_limit_waits_as_told(store, isolated):
    limit = SpotifyException(429, -1, "slow", headers={"Retry-After": "7"})
    spotify_reader.sync_songs(FakeSpotify(["a"], errors=[limit]), store)
    assert isolated == [8]


def test_spotify_quota_stops_without_retrying(store, isolated):
    quota = SpotifyException(429, -1, "quota", reason="QUOTA_EXCEEDED", headers={"Retry-After": "3600"})
    sp = FakeSpotify(["a"], errors=[quota])
    with pytest.raises(StopRun, match="60 min"):
        spotify_reader.sync_songs(sp, store)
    assert len(sp.calls) == 1 and isolated == []


# --- YouTube Music ------------------------------------------------------------------------


def song(video_id, name, artist=None, duration=200):
    artist = artist or f"Artist {name}"
    return {
        "videoId": video_id, "title": f"Song {name}", "artists": [{"name": artist, "id": f"UC{artist[7:]}"}],
        "album": {"name": "B"}, "duration_seconds": duration, "videoType": "MUSIC_VIDEO_TYPE_ATV",
        "isExplicit": False, "isAvailable": True,
    }  # fmt: skip


def server_error(code, message="message"):
    return YTMusicServerError(f"Server returned HTTP {code}: Reason.\n{message}")


class FakeYT:
    """Finds "Song x" as video "vx", "Album x" as "OLx", "Artist x" as "UCx", unless listed as absent."""

    def __init__(self, liked=(), absent=(), errors=()):
        self.liked, self.absent, self.errors = list(liked), set(absent), list(errors)
        self.albums, self.artists, self.playlists = [], [], {}
        self.bad_videos, self.album_tracks, self.searches = set(), 10, 0

    def _maybe_fail(self):
        if self.errors and (error := self.errors.pop(0)):
            raise error

    def get_account_info(self):
        return {"accountName": "Me"}

    def search(self, query, filter, limit):
        self.searches += 1
        self._maybe_fail()
        name = query.lower().split()[1]
        if name in self.absent:
            if filter not in ("songs", "videos"):
                return []
            return [song(f"{filter}{self.searches}-{i}", f"unrelated {i}", "Nobody at all", 90) for i in range(20)]
        if filter == "albums":
            return [{
                "title": f"Album {name}", "artists": [{"name": f"Artist {name}"}], "year": "2011",
                "playlistId": None, "browseId": f"MP{name}", "isExplicit": False,
            }]  # fmt: skip
        if filter == "artists":
            return [{"artist": f"Artist {name}", "browseId": f"UC{name}"}]
        return [song(f"v{name}", name)]

    def get_album(self, browse_id):
        return {"trackCount": self.album_tracks, "audioPlaylistId": browse_id.replace("MP", "OL")}

    def get_liked_songs(self, limit):
        return {"tracks": [song(v, v[1:]) for v in self.liked]}

    def get_library_albums(self, limit):
        return [{"title": a, "playlistId": a, "browseId": a.replace("OL", "MP")} for a in self.albums]

    def get_library_subscriptions(self, limit):
        return [{"artist": a, "browseId": f"MPLA{a}"} for a in self.artists]

    def rate_song(self, video_id, rating):
        self._maybe_fail()
        assert rating == "LIKE"
        self.liked.append(video_id)
        return {}

    def rate_playlist(self, playlist_id, rating):
        self._maybe_fail()
        assert rating == "LIKE"
        self.albums.append(playlist_id)
        return {}

    def subscribe_artist(self, channel_id):
        self._maybe_fail()
        self.artists.append(channel_id)
        return {}

    def create_playlist(self, title, description, privacy):
        self._maybe_fail()
        assert privacy == "PRIVATE" and "<" not in title + description
        playlist_id = f"PL{len(self.playlists)}"
        self.playlists[playlist_id] = []
        return playlist_id

    def get_playlist(self, playlist_id, limit):
        return {"tracks": [song(v, v[1:]) for v in self.playlists[playlist_id]]}

    def add_playlist_items(self, playlist_id, video_ids, duplicates):
        self._maybe_fail()
        if self.bad_videos & set(video_ids):
            raise server_error(400)
        self.playlists[playlist_id] += video_ids
        return {"status": "STATUS_SUCCEEDED"}


def prepare(store, names, **fake):
    spotify_reader.sync_songs(FakeSpotify(names), store)
    api = FakeYT(**fake)
    return api, YouTubeMusic(api)


def match(store, ytm, kind="song", **kwargs):
    transfer.match_items(store, ytm, kind, ytm.existing(kind), **kwargs)


def add(store, ytm, kind="song", **kwargs):
    return transfer.add_items(store, ytm, kind, ytm.existing(kind), **kwargs)


def test_matching_changes_nothing_and_skips_existing(store):
    api, ytm = prepare(store, ["c", "b", "a"], liked=["vb"])
    match(store, ytm)
    assert statuses(store) == {"a": "matched", "b": "exists", "c": "matched"}
    assert api.liked == ["vb"]


def test_likes_oldest_first_and_only_once(store):
    api, ytm = prepare(store, ["c", "b", "a"])
    match(store, ytm)
    assert add(store, ytm) == 3
    assert api.liked == ["va", "vb", "vc"]
    assert add(store, ytm) == 0


def test_interrupted_run_resumes(store):
    api, ytm = prepare(store, ["c", "b", "a"], errors=[None, KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        match(store, ytm)
    assert statuses(store) == {"a": "matched", "b": "pending", "c": "pending"}
    match(store, ytm)
    assert set(statuses(store).values()) == {"matched"}
    assert api.searches == 4  # "a" was not searched again


def test_missing_song_gets_30_alternatives_and_csv(store):
    api, ytm = prepare(store, ["b", "a"], absent=["a"])
    match(store, ytm)
    item = store.items("song", "unmatched")[0]
    assert item.id == "a" and len(item.candidates) == 30

    reports.export(store)
    rows = list(csv.DictReader(open(config.UNMATCHED_CSV, encoding="utf-8-sig")))
    assert [r["title"] for r in rows] == ["Song a"] and rows[0]["spotify_url"].endswith("/track/a")
    assert len(list(csv.DictReader(open(config.ALTERNATIVES_CSV, encoding="utf-8-sig")))) == 30
    assert len(list(csv.DictReader(open(config.REPORT_CSV, encoding="utf-8-sig")))) == 2


@pytest.mark.parametrize(
    "error", [server_error(429), server_error(503), requests.ConnectionError(), json.JSONDecodeError("html", "<", 0)]
)
def test_temporary_errors_are_retried(store, error):
    api, ytm = prepare(store, ["a"], errors=[error])
    match(store, ytm)
    assert statuses(store) == {"a": "matched"}


def test_lasting_rate_limit_stops_with_progress_saved(store):
    api, ytm = prepare(store, ["b", "a"], errors=[None, *[server_error(429)] * 6])
    with pytest.raises(StopRun):
        match(store, ytm)
    assert statuses(store) == {"a": "matched", "b": "pending"}


def test_expired_login_stops_at_once(store):
    api, ytm = prepare(store, ["a"])
    match(store, ytm)
    api.errors = [server_error(401)]
    with pytest.raises(StopRun, match="setup youtube"):
        add(store, ytm)
    assert statuses(store) == {"a": "matched"}


def test_ok_reply_that_did_nothing_is_noticed(store):
    api, ytm = prepare(store, ["a"])
    match(store, ytm)
    api.rate_song = lambda *args: {"actions": [{"showEngagementPanelEndpoint": {}}]}
    with pytest.raises(StopRun, match="confirmation"):
        add(store, ytm)
    assert statuses(store) == {"a": "matched"}


def test_one_refused_song_goes_to_review(store):
    api, ytm = prepare(store, ["b", "a"])
    match(store, ytm)
    api.errors = [server_error(400)]
    add(store, ytm)
    assert statuses(store) == {"a": "review", "b": "added"}


def test_many_refusals_in_a_row_keep_everything_queued(store):
    api, ytm = prepare(store, list("gfedcba"))
    match(store, ytm)
    api.errors = [None, *[server_error(400)] * 5]
    add(store, ytm)
    assert statuses(store) == {"a": "added", **dict.fromkeys("bcdefg", "matched")}


def test_one_broken_search_does_not_end_the_run(store):
    api, ytm = prepare(store, ["b", "a"], errors=[KeyError("parser")])
    match(store, ytm)
    assert statuses(store) == {"a": "pending", "b": "matched"}


def test_verify_requeues_missing(store):
    api, ytm = prepare(store, ["b", "a"])
    match(store, ytm)
    add(store, ytm)
    api.liked.remove("va")
    transfer.check(store, ytm)
    assert statuses(store) == {"a": "added", "b": "added"}
    transfer.check(store, ytm, requeue=True)
    assert statuses(store) == {"a": "matched", "b": "added"}


def test_empty_youtube_library():
    class Empty:
        def get_liked_songs(self, limit):
            raise KeyError("Unable to find 'musicPlaylistShelfRenderer' using path")

    assert YouTubeMusic(Empty()).existing("song") == []


# --- albums and artists --------------------------------------------------------------------


def test_album_is_saved_unless_track_count_differs(store):
    spotify_reader.sync_albums(FakeSpotify(albums=["b", "a"]), store)
    api = FakeYT()
    ytm = YouTubeMusic(api)
    match(store, ytm, "album", limit=1)
    api.album_tracks = 16
    match(store, ytm, "album")
    assert statuses(store, "album") == {"a": "matched", "b": "review"}
    assert store.items("album", "review")[0].note == "16 tracks instead of 10"
    add(store, ytm, "album")
    assert api.albums == ["OLa"]


def test_existing_album_and_artist_are_skipped(store):
    sp = FakeSpotify(albums=["a"], artists=["a"])
    spotify_reader.sync_albums(sp, store)
    spotify_reader.sync_artists(sp, store)
    api = FakeYT()
    api.albums, api.artists = ["OLa"], ["UCa"]
    ytm = YouTubeMusic(api)
    for kind in ("album", "artist"):
        match(store, ytm, kind)
        assert statuses(store, kind) == {"a": "exists"}


def test_artist_channel_is_learned_from_songs(store):
    api, ytm = prepare(store, ["a"])
    match(store, ytm)
    spotify_reader.sync_artists(FakeSpotify(artists=["a", "b"]), store)
    api.searches = 0
    match(store, ytm, "artist")
    assert api.searches == 1  # only "b"
    add(store, ytm, "artist")
    assert sorted(api.artists) == ["UCa", "UCb"]


def test_artists_with_the_same_name_need_review(store):
    spotify_reader.sync_artists(FakeSpotify(artists=["a"]), store)
    api = FakeYT()
    api.search = lambda *a, **k: [{"artist": "Artist a", "browseId": "UC1"}, {"artist": "Artist a", "browseId": "UC2"}]
    match(store, YouTubeMusic(api), "artist")
    assert statuses(store, "artist") == {"a": "review"}


def test_subscription_limit_keeps_the_rest_queued(store):
    spotify_reader.sync_artists(FakeSpotify(artists=["c", "b", "a"]), store)
    api = FakeYT()
    ytm = YouTubeMusic(api)
    match(store, ytm, "artist")
    api.errors = [None, server_error(400, "Too many recent subscriptions. Please try again in a few hours.")]
    assert add(store, ytm, "artist") == 1
    assert statuses(store, "artist") == {"a": "added", "b": "matched", "c": "matched"}


# --- playlists ---------------------------------------------------------------------------------


def playlists(store, *lists, liked=(), **fake):
    sp = FakeSpotify(liked, playlists={f"p{i}": ("1", entries) for i, entries in enumerate(lists)})
    spotify_reader.sync_songs(sp, store)
    spotify_reader.sync_playlists(sp, store)
    api = FakeYT(**fake)
    ytm = YouTubeMusic(api)
    match(store, ytm)
    return sp, api, ytm


def test_playlists_keep_order_and_do_not_like_songs(store):
    sp, api, ytm = playlists(store, ["c", "a", "b"], ["b", "d"], liked=["a"])
    add(store, ytm)
    assert transfer.build_playlists(store, ytm) == 5
    assert api.playlists == {"PL0": ["vc", "va", "vb"], "PL1": ["vb", "vd"]}
    assert api.liked == ["va"]
    assert transfer.build_playlists(store, ytm) == 0


def test_liking_a_song_first_found_for_a_playlist(store):
    sp, api, ytm = playlists(store, ["a"])
    sp.songs = ["a"]
    spotify_reader.sync_songs(sp, store)
    match(store, ytm)
    assert add(store, ytm) == 1
    assert api.liked == ["va"]


def test_playlist_waits_until_all_songs_were_searched(store):
    sp, api, ytm = playlists(store, ["a", "b"])
    set_status(store, "b", "pending")
    assert transfer.build_playlists(store, ytm) == 0
    assert api.playlists == {}


def test_new_playlist_songs_are_added_later(store):
    sp, api, ytm = playlists(store, ["a"])
    transfer.build_playlists(store, ytm)
    sp.playlists["p0"] = ("2", ["b", "a"])
    spotify_reader.sync_playlists(sp, store)
    match(store, ytm)
    assert transfer.build_playlists(store, ytm) == 1
    assert api.playlists == {"PL0": ["va", "vb"]}


def test_playlist_interrupted_after_adding_does_not_repeat_songs(store, monkeypatch):
    sp, api, ytm = playlists(store, ["a", "b"])
    with monkeypatch.context() as m:
        m.setattr(store, "mark_in_playlist", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            transfer.build_playlists(store, ytm)
    assert transfer.build_playlists(store, ytm) == 0
    assert api.playlists == {"PL0": ["va", "vb"]}


def test_one_bad_song_does_not_lose_the_batch(store):
    sp, api, ytm = playlists(store, ["a", "b", "c"])
    api.bad_videos = {"vb"}
    assert transfer.build_playlists(store, ytm) == 2
    assert api.playlists == {"PL0": ["va", "vc"]}
    assert store.playlists()[0].note == "1 song refused by YouTube"


def test_deleted_playlist_does_not_stop_the_others(store):
    sp, api, ytm = playlists(store, ["a"], ["b"])
    store.set_playlist(store.playlists()[0], "gone")
    transfer.build_playlists(store, ytm)
    assert api.playlists == {"PL0": ["vb"]}
    assert "deleted" in store.playlists()[0].note


# --- the whole command ----------------------------------------------------------------------------


@pytest.fixture
def command(monkeypatch):
    sp = FakeSpotify(["b", "a"], ["x"], ["a", "y"], {"p": ("1", ["a", "c", "missing"])})
    api = FakeYT(absent=["missing"])
    monkeypatch.setattr(auth, "spotify", lambda: sp)
    monkeypatch.setattr(auth, "youtube", lambda optional=False: YouTubeMusic(api))

    def run(*args, answer="y"):
        monkeypatch.setattr("builtins.input", lambda prompt: answer)
        monkeypatch.setattr(sys, "argv", ["migrate.py", *args])
        monkeypatch.setattr(sys.stdout, "reconfigure", lambda **k: None, raising=False)
        monkeypatch.setattr(sys.stderr, "reconfigure", lambda **k: None, raising=False)
        return migrate.main()

    return run, api


def changes(api):
    return api.liked, api.albums, api.artists, api.playlists


def test_dry_run_and_answering_no_change_nothing(command, capsys):
    run, api = command
    assert run("run", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "like 2 songs" in out and "save 1 album" in out and "subscribe to 2 artists" in out
    assert "fill 1 private playlist with 2 songs" in out and "1 playlist song still to decide" in out
    assert run("run", answer="") == 0
    assert changes(api) == ([], [], [], {})


def test_full_run_then_nothing_left(command, capsys):
    run, api = command
    assert run("run") == 0
    liked, albums, artists, lists = changes(api)
    assert (liked, albums, sorted(artists), lists) == (["va", "vb"], ["OLx"], ["UCa", "UCy"], {"PL0": ["va", "vc"]})
    capsys.readouterr()
    assert run("run") == 0
    out = capsys.readouterr().out
    assert "Nothing new to add" in out and "List p: 2 of 3 moved (1 song to decide)" in out


def test_only_chosen_parts_are_moved(command):
    run, api = command
    assert run("run", "albums", "playlists", "--yes") == 0
    assert changes(api) == ([], ["OLx"], [], {"PL0": ["va", "vc"]})


# --- copied browser login ----------------------------------------------------------------------

COOKIE = "SID=abc; __Secure-3PAPISID=x/y!z"
FETCH = 'fetch("https://music.youtube.com/youtubei/v1/browse?prettyPrint=false", {\n  "headers": %s,\n  "body": "{}",\n  "method": "POST"\n});'


@pytest.mark.parametrize(
    "text",
    [
        FETCH % json.dumps({"authorization": "SAPISIDHASH 1_a", "x-goog-authuser": "0", "cookie": COOKIE}),
        f"POST /youtubei/v1/browse HTTP/2\r\nHost: music.youtube.com\r\nX-Goog-AuthUser: 0\r\nAuthorization: SAPISIDHASH 1_a\r\nCookie: {COOKIE}\r\n",
        f"curl 'https://music.youtube.com/youtubei/v1/browse' \\\n  -H 'x-goog-authuser: 0' \\\n  -b $'{COOKIE.replace('!', chr(92) + 'u0021')}' \\\n  --data-raw '{{}}'",
    ],
    ids=["chrome-fetch", "firefox", "curl"],
)
def test_parses_copied_request(text):
    headers = {k.lower(): v for k, v in auth.parse_headers(text).items()}
    assert headers["cookie"] == COOKIE
    assert headers["x-goog-authuser"] == "0"
    assert "SAPISIDHASH" in headers["authorization"]


@pytest.mark.parametrize(
    "text, message",
    [
        (FETCH % '{"x-goog-authuser": "0"}', "Node.js"),
        (FETCH % '{"x-goog-authuser": "0", "cookie": "SID=1"}', "logged out"),
        (FETCH % json.dumps({"cookie": COOKIE}), "browse"),
        ('curl ^"https://music.youtube.com^"', "cmd"),
    ],
)
def test_explains_wrong_copy(text, message):
    with pytest.raises(ValueError, match=message):
        auth.parse_headers(text)
