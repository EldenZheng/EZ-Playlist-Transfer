import csv
import gc
import json
import re
import sqlite3
import sys
import threading
import time
import tkinter as tk
import zipfile

import pytest
import requests
from spotipy.exceptions import SpotifyException, SpotifyOauthError
from ytmusicapi.exceptions import YTMusicServerError

import app
import auth
import common
import config
import covers
import history
import migrate
import reports
import review_gui
import runner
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
    for name in dir(config):
        if name.endswith("_CSV") or name in ("DB", "COVERS", "HISTORY"):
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

    def __init__(self, songs=(), albums=(), artists=(), playlists=None, errors=(), shows=(), episodes=(), books=()):
        self.songs, self.albums, self.artists = list(songs), list(albums), list(artists)
        self.shows, self.episodes, self.books = list(shows), list(episodes), books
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

    def current_user_saved_tracks(self, limit, offset=0):
        return self._page("songs", self.songs, limit, offset, lambda i: {"track": track(i)})

    def current_user_saved_albums(self, limit, offset):
        def wrap(i):
            return {"album": {
                "id": i, "name": f"Album {i}", "artists": [{"name": f"Artist {i}"}], "release_date": "2011-10-18",
                "total_tracks": 10, "tracks": {"items": [{"explicit": False}]},
            }}  # fmt: skip

        return self._page("albums", self.albums, limit, offset, wrap)

    def current_user_saved_shows(self, limit, offset):
        return self._page("shows", self.shows, limit, offset, lambda i: {"show": {"id": i, "name": f"Show {i}"}})

    def current_user_saved_episodes(self, limit, offset):
        def wrap(i):
            return {"episode": {"id": i, "name": f"Episode {i}", "duration_ms": 1000, "show": {"name": "Show x"}}}

        return self._page("episodes", self.episodes, limit, offset, wrap)

    def _get(self, url, limit, offset):
        assert url == "me/audiobooks"
        if self.books is None:
            raise SpotifyException(404, -1, "Not available in your country")

        def wrap(i):
            return {"id": i, "name": f"Book {i}", "authors": [{"name": "Writer"}], "external_urls": {"spotify": f"url/{i}"}}

        return self._page("books", list(self.books), limit, offset, wrap)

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
        self.podcasts = []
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
        if filter == "podcasts":
            return [{"title": f"Show {name}", "browseId": f"MPSPPL{name}"}]
        if filter == "episodes":
            return [{"title": f"Episode {name}", "videoId": f"e{name}", "podcast": {"name": "Show x"}}]
        return [song(f"v{name}", name)]

    def get_album(self, browse_id):
        return {"trackCount": self.album_tracks, "audioPlaylistId": browse_id.replace("MP", "OL")}

    def get_liked_songs(self, limit):
        return {"tracks": [song(v, v[1:]) for v in self.liked]}

    def get_library_albums(self, limit):
        return [{"title": a, "playlistId": a, "browseId": a.replace("OL", "MP")} for a in self.albums]

    def get_library_subscriptions(self, limit):
        return [{"artist": a, "browseId": f"MPLA{a}"} for a in self.artists]

    def get_library_podcasts(self, limit):
        automatic = {"title": "New Episodes", "browseId": "VLRDPN", "podcastId": "RDPN"}
        return [automatic, *({"title": p, "browseId": f"MPSP{p}", "podcastId": p} for p in self.podcasts)]

    def get_saved_episodes(self, limit):
        return {"tracks": [song(v, v[1:]) for v in self.playlists.get("SE", [])]}

    def rate_song(self, video_id, rating):
        self._maybe_fail()
        assert rating == "LIKE"
        self.liked.append(video_id)
        return {}

    def rate_playlist(self, playlist_id, rating):
        self._maybe_fail()
        assert rating == "LIKE"
        (self.albums if playlist_id.startswith("OL") else self.podcasts).append(playlist_id)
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
        self.playlists.setdefault(playlist_id, []).extend(video_ids)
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
    assert transfer.build_playlists(store, ytm, {"playlists"}) == 5
    assert api.playlists == {"PL0": ["vc", "va", "vb"], "PL1": ["vb", "vd"]}
    assert api.liked == ["va"]
    assert transfer.build_playlists(store, ytm, {"playlists"}) == 0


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
    assert transfer.build_playlists(store, ytm, {"playlists"}) == 0
    assert api.playlists == {}


def test_new_playlist_songs_are_added_later(store):
    sp, api, ytm = playlists(store, ["a"])
    transfer.build_playlists(store, ytm, {"playlists"})
    sp.playlists["p0"] = ("2", ["b", "a"])
    spotify_reader.sync_playlists(sp, store)
    match(store, ytm)
    assert transfer.build_playlists(store, ytm, {"playlists"}) == 1
    assert api.playlists == {"PL0": ["va", "vb"]}


def test_playlist_interrupted_after_adding_does_not_repeat_songs(store, monkeypatch):
    sp, api, ytm = playlists(store, ["a", "b"])
    with monkeypatch.context() as m:
        m.setattr(store, "mark_in_playlist", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt()))
        with pytest.raises(KeyboardInterrupt):
            transfer.build_playlists(store, ytm, {"playlists"})
    assert transfer.build_playlists(store, ytm, {"playlists"}) == 0
    assert api.playlists == {"PL0": ["va", "vb"]}


def test_one_bad_song_does_not_lose_the_batch(store):
    sp, api, ytm = playlists(store, ["a", "b", "c"])
    api.bad_videos = {"vb"}
    assert transfer.build_playlists(store, ytm, {"playlists"}) == 2
    assert api.playlists == {"PL0": ["va", "vc"]}
    assert store.playlists()[0].note == "1 song refused by YouTube"


def test_deleted_playlist_does_not_stop_the_others(store):
    sp, api, ytm = playlists(store, ["a"], ["b"])
    store.set_playlist(store.playlists()[0], "gone")
    transfer.build_playlists(store, ytm, {"playlists"})
    assert api.playlists == {"PL0": ["vb"]}
    assert "deleted" in store.playlists()[0].note


# --- podcasts, episodes and audiobooks -------------------------------------------------------------


def test_podcasts_and_episodes_are_saved(store):
    sp = FakeSpotify(shows=["b", "a"], episodes=["2", "1"])
    spotify_reader.sync_podcasts(sp, store)
    spotify_reader.sync_episodes(sp, store)
    api = FakeYT()
    api.podcasts = ["PLb"]
    ytm = YouTubeMusic(api)
    for kind in ("podcast", "episode"):
        match(store, ytm, kind)
        add(store, ytm, kind)
    assert statuses(store, "podcast") == {"a": "added", "b": "exists"}
    assert api.podcasts == ["PLb", "PLa"]
    assert api.playlists == {"SE": ["e1", "e2"]}
    match(store, ytm, "episode")
    transfer.check(store, ytm, requeue=True)
    assert set(statuses(store, "episode").values()) == {"added"}


@pytest.mark.parametrize("publisher, status", [("Real Maker", "matched"), ("Unknown Media", "review"), (None, "review")])
def test_podcast_copies_are_told_apart_by_their_maker(store, publisher, status):
    show = {"id": "s", "title": "Show s", "artists": [publisher] if publisher else []}
    store.save_library("podcast", [show], 1, complete=True)
    api = FakeYT()
    api.search = lambda *a, **k: [{"title": "Show s", "browseId": f"MPSP{i}"} for i in ("fan", "real")]
    api.get_podcast = lambda i, limit: {"author": {"name": "Real Maker" if i == "MPSPreal" else "Some Fan"}}
    match(store, YouTubeMusic(api), "podcast")
    item = store.items("podcast")[0]
    assert item.status == status
    assert item.target_id == ("MPSPreal" if status == "matched" else None)
    assert {c.artists[0] for c in item.candidates} == {"Real Maker", "Some Fan"}


@pytest.mark.parametrize(
    "title, podcast, problem",
    [
        ("Sleep Better #12", "Huberman Lab", None),
        ("Sleep Better #13", "Huberman Lab", "numbers in title differ"),
        ("Sleep Better #12", "Reaction Show", "podcast differs"),
        ("Focus Better #12", "Huberman Lab", "title differs"),
    ],
)
def test_episode_matching(title, podcast, problem):
    c = judge(Song("Sleep Better #12", ["Huberman Lab"]), Candidate(title, [podcast], id="x", kind="episode"))
    assert c.problems == ([problem] if problem else [])


def test_audiobooks_and_blocked_playlists_are_listed(store):
    sp = FakeSpotify(books=["1"], playlists={"theirs": ("1", None)})
    spotify_reader.sync_audiobooks(sp, store)
    spotify_reader.sync_playlists(sp, store)
    reports.export(store)
    rows = list(csv.DictReader(open(config.NOT_MOVED_CSV, encoding="utf-8-sig")))
    assert [(r["type"], r["name"]) for r in rows] == [("playlist", "List theirs"), ("audiobook", "Book 1")]
    spotify_reader.sync_audiobooks(FakeSpotify(books=None), store)  # a country without audiobooks
    assert store.audiobooks() == []


# --- listening history -----------------------------------------------------------------------------


def extended(title, seconds=200, when="2024-05-01T10:00:00Z", **extra):
    return {
        "ts": when, "ms_played": seconds * 1000, "master_metadata_track_name": title,
        "master_metadata_album_artist_name": f"Artist {title[5:]}", "master_metadata_album_album_name": "B",
        "spotify_track_uri": f"spotify:track:{title[5:]}", "reason_end": "trackdone", "incognito_mode": False, **extra,
    }  # fmt: skip


def put_history(records, name="Spotify Extended Streaming History/Streaming_History_Audio_2024_0.json"):
    config.HISTORY.mkdir(exist_ok=True)
    with zipfile.ZipFile(config.HISTORY / "my_spotify_data.zip", "a") as z:
        z.writestr(name, json.dumps(records))


def test_history_counts_real_plays_only():
    put_history(
        [
            extended("Song a"),
            extended("Song a", when="2020-01-02T10:00:00Z"),
            extended("Song a", 90, reason_end="fwdbtn"),
            extended("Song a", 5),  # skipped at once
            extended("Song b"),
            extended("Song b", incognito_mode=True),
            extended("Song b", master_metadata_track_name=None, episode_name="Podcast"),
        ]
    )
    put_history([{"endTime": "2024-05-01 10:00", "artistName": "Artist b", "trackName": "Song b", "msPlayed": 200000}] * 9,
                "Spotify Account Data/StreamingHistory_music_0.json")  # fmt: skip
    a, b = history.read_history(config.HISTORY)
    assert (a.title, a.plays, a.length, a.first[:4], a.last[:4]) == ("Song a", 3, 200, "2020", "2024")
    assert (b.title, b.plays) == ("Song b", 1)  # the past-year file would count the same plays again


def test_history_from_account_data_learns_song_length():
    plays = [{"endTime": "2024-05-01 10:00", "artistName": "A", "trackName": "T", "msPlayed": ms} for ms in (90000, 200100, 200300, 250000)]
    put_history(plays, "Spotify Account Data/StreamingHistory0.json")
    assert history.read_history(config.HISTORY)[0].length == 200


def test_history_becomes_a_playlist_and_csv(store):
    put_history([extended("Song b"), extended("Song a"), extended("Song a")])
    history.sync_history(None, store)
    spotify_reader.sync_playlists(FakeSpotify(playlists={"p": ("1", ["c"])}), store)  # must not remove it
    api = FakeYT()
    ytm = YouTubeMusic(api)
    match(store, ytm, parts={"history"})
    assert statuses(store) == {"a": "matched", "b": "matched", "c": "pending"}
    transfer.build_playlists(store, ytm, {"history"})
    assert api.playlists == {"PL0": ["va", "vb"]} and api.liked == []
    rows = list(csv.DictReader(open(config.HISTORY_CSV, encoding="utf-8-sig")))
    assert [(r["title"], r["plays"]) for r in rows] == [("Song a", "2"), ("Song b", "1")]


def test_missing_or_broken_history_is_not_fatal(store, capsys):
    assert history.sync_history(None, store) == 0
    assert "account/privacy" in capsys.readouterr().out
    (config.HISTORY / "broken.zip").write_bytes(b"not a zip")
    assert history.sync_history(None, store) == 0
    assert "Could not read" in capsys.readouterr().out


# --- covers -------------------------------------------------------------------------------------------


@pytest.fixture
def images(monkeypatch):
    calls = []

    class Reply:
        content, headers = b"picture", {"Content-Type": "image/jpeg"}

        def raise_for_status(self):
            if calls[-1] == "bad":
                raise requests.HTTPError("404")

    monkeypatch.setattr(covers.requests, "get", lambda url, timeout: calls.append(url) or Reply())
    return calls


def with_cover(store, playlist_id, name, url="ok"):
    store.save_playlist({"id": playlist_id, "position": 0, "name": name, "description": "", "snapshot": ""}, [])
    return {"id": playlist_id, "name": name, "images": [{"url": url}, {"url": "small"}]}


def test_covers_are_saved_once_under_the_playlist_name(store, images):
    lists = [with_cover(store, "1", "Rock/Pop?"), with_cover(store, "2", "rock_pop_"), with_cover(store, "3", "CON")]
    lists += [with_cover(store, "4", "Broken", "bad"), {"id": "5", "name": "None", "images": None}]
    covers.save_covers(store, lists)
    assert sorted(p.name for p in config.COVERS.iterdir()) == ["Rock_Pop_.jpg", "_CON.jpg", "rock_pop_ (2).jpg"]
    images.clear()
    covers.save_covers(store, lists)
    assert images == ["bad"]  # only the failed one again


def test_refreshed_cover_keeps_its_name(store, images):
    lists = [with_cover(store, "1", "Rock")]
    covers.save_covers(store, lists)
    covers.save_covers(store, lists, full=True)
    assert [p.name for p in config.COVERS.iterdir()] == ["Rock.jpg"]


def test_database_of_the_previous_version_still_opens(tmp_path):
    db = sqlite3.connect(tmp_path / "old.db")
    db.execute("CREATE TABLE playlists (spotify_id TEXT PRIMARY KEY, position INTEGER, name TEXT, note TEXT)")
    db.commit()
    db.close()
    store = Store(tmp_path / "old.db")
    assert store.covers() == {}
    store.close()


# --- the whole command ----------------------------------------------------------------------------


@pytest.fixture
def command(monkeypatch):
    sp = FakeSpotify(["b", "a"], ["x"], ["a", "y"], {"p": ("1", ["a", "c", "missing"])}, shows=["s"], episodes=["1"])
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
    assert (liked, albums, sorted(artists)) == (["va", "vb"], ["OLx"], ["UCa", "UCy"])
    assert api.podcasts == ["PLs"] and lists.pop("SE") == ["e1"]
    assert list(lists.values()) == [["va", "vc"]]
    capsys.readouterr()
    assert run("run") == 0
    out = capsys.readouterr().out
    assert "Nothing new to add" in out and "List p: 2 of 3 moved (1 song to decide)" in out


def test_only_chosen_parts_are_moved(command):
    run, api = command
    assert run("run", "albums", "playlists", "--yes") == 0
    assert changes(api) == ([], ["OLx"], [], {"PL0": ["va", "vc"]})


def test_copy_opens_playlists_of_other_people(command, monkeypatch, capsys):
    run, api = command
    store = Store(config.DB)
    playlists = {"theirs": ("1", None), "done": ("1", None), "mine": ("1", ["a"])}
    spotify_reader.sync_playlists(FakeSpotify(playlists=playlists), store)
    store.db.execute("UPDATE playlists SET name = 'List done' WHERE spotify_id = 'mine'")
    store.db.commit()
    store.close()
    opened = []
    monkeypatch.setattr(migrate.webbrowser, "open", opened.append)
    assert run("copy", answer="") == 0
    assert opened == ["https://open.spotify.com/playlist/theirs"]


# --- Premium ----------------------------------------------------------------------------------------


NO_PREMIUM = SpotifyException(403, -1, "url:\n Active premium subscription required for the owner of the app.")


def lose_premium(monkeypatch, sp):
    def refuse(*args, **kwargs):
        raise NO_PREMIUM

    for name in ("current_user_saved_tracks", "current_user_playlists", "playlist_items", "_get"):
        monkeypatch.setattr(sp, name, refuse)


def test_missing_premium_is_not_mistaken_for_an_unreadable_playlist(store, monkeypatch):
    sp = FakeSpotify(playlists={"p": ("1", ["a"])})
    lose_premium(monkeypatch, sp)
    with pytest.raises(spotify_reader.NeedsPremium):
        spotify_reader._read_playlist(sp, "p")
    with pytest.raises(spotify_reader.NeedsPremium):
        spotify_reader.sync_audiobooks(sp, store)


def test_other_refusals_are_not_blamed_on_premium(monkeypatch):
    sp = FakeSpotify(errors=[SpotifyException(403, -1, "url:\n User not registered in the Developer Dashboard")])
    with pytest.raises(StopRun, match="User Management") as e:
        spotify_reader.check_access(sp)
    assert not isinstance(e.value, spotify_reader.NeedsPremium)


def test_without_premium_only_history_moves(command, monkeypatch, capsys):
    run, api = command
    lose_premium(monkeypatch, auth.spotify())
    assert run("run", "songs") == 1
    assert "Premium" in capsys.readouterr().err
    put_history([extended("Song h")])
    assert run("run", "--yes") == 0
    assert changes(api) == ([], [], [], {"PL0": ["vh"]})


def test_history_needs_no_spotify_login(command, monkeypatch):
    run, api = command
    monkeypatch.setattr(auth, "spotify", lambda: pytest.fail("not needed"))
    put_history([extended("Song h")])
    assert run("run", "history", "--yes") == 0
    assert api.playlists == {"PL0": ["vh"]}


def test_what_was_read_before_still_moves_without_premium(command, monkeypatch):
    run, api = command
    assert run("run", "songs", "--dry-run") == 0
    lose_premium(monkeypatch, auth.spotify())
    assert run("run", "songs", "--yes") == 0
    assert api.liked == ["va", "vb"]


# --- the window -------------------------------------------------------------------------------------


def patient_root():
    """Opening many windows in one process, as only tests do, sometimes fails on Windows."""
    for _ in range(10):
        try:
            return review_gui.new_root()
        except tk.TclError as e:
            if "display" in str(e):
                pytest.skip(str(e))
            error = e
    raise error


@pytest.fixture
def window(command, monkeypatch, tmp_path):
    """Opens the real window with fake services. window(accounts=False) starts without any login."""
    run, api = command
    sp = auth.spotify()
    monkeypatch.setattr(auth, "spotify", lambda ask=True: sp)
    monkeypatch.setattr(common, "output", common.output)  # put back afterwards
    for name in ("SECRETS", "SPOTIFY_APP", "SPOTIFY_TOKEN", "YTM_HEADERS"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    opened = []
    monkeypatch.setattr(app, "new_root", patient_root)

    def open_window(accounts=True):
        gc.collect()  # else the working thread may clean up the previous test's window, which Tk does not allow
        if accounts:
            for path in (config.SPOTIFY_APP, config.SPOTIFY_TOKEN, config.YTM_HEADERS):
                path.write_text('{"client_id": "x"}')
        opened.append(app.App())
        settle(opened[-1])
        return opened[-1], sp, api

    yield open_window
    for w in opened:
        w.busy = False
        if not w.closing:
            w.close()


def settle(w, until=None):
    """Let the window work until its task is finished."""
    end = time.monotonic() + 20
    while w.busy if until is None else not until():
        assert time.monotonic() < end, "the window is stuck"
        w.root.update()
    if until is None:
        w.root.update()


def usable(w):
    return {part for part, (box, _) in w.checks.items() if str(box["state"]) == "normal"}


def log(w):
    return w.log.get("1.0", "end")


def test_window_starts_locked_until_connected(window):
    w, _, _ = window(accounts=False)
    assert usable(w) == set() and str(w.find_button["state"]) == "disabled"
    put_history([extended("Song h")])
    w.refresh()
    assert usable(w) == {"history"}


def test_window_locks_parts_without_premium(window, monkeypatch):
    w, sp, _ = window()
    assert usable(w) == set(runner.PARTS) - {"history"}
    lose_premium(monkeypatch, sp)
    w.work("Checking", w._check_accounts, w._show_accounts)
    settle(w)
    assert usable(w) == set()
    assert "not active" in w.account_labels["spotify"]["text"]
    assert "Premium" in w.reasons["songs"]["text"]


def test_window_finds_then_moves_after_asking(window, monkeypatch):
    w, _, api = window()
    w.find_button.invoke()
    settle(w)
    assert changes(api) == ([], [], [], {})
    assert w.numbers["songs"]["ready"]["text"] == "2" and w.review_button["text"] == "Review (1)"
    assert "python" not in log(w)

    questions = []
    for answer, liked in ((False, []), (True, ["va", "vb"])):
        monkeypatch.setattr(app.messagebox, "askyesno", lambda title, text, parent: questions.append(text) or answer)
        w.move_button.invoke()
        settle(w)
        assert api.liked == liked
    assert 'as "Me"' in questions[0] and "like 2 songs" in questions[0]
    assert w.numbers["songs"]["moved"]["text"] == "2"


def test_window_moves_only_what_is_ticked(window, monkeypatch):
    w, _, api = window()
    monkeypatch.setattr(app.messagebox, "askyesno", lambda *a, **k: True)
    for part, (box, _) in w.checks.items():
        if part != "albums" and str(box["state"]) == "normal":
            box.invoke()
    w.move_button.invoke()
    settle(w)
    assert changes(api) == ([], ["OLx"], [], {})


def test_window_can_stop_and_continue(window, monkeypatch):
    w, _, api = window()
    search = api.search

    def stop_at_second(*args, **kwargs):
        monkeypatch.setattr(api, "search", search)
        w.output.stop.set()
        return search(*args, **kwargs)

    monkeypatch.setattr(api, "search", stop_at_second)
    w.find_button.invoke()
    settle(w)
    assert "You stopped it" in log(w) and w.status["text"] == "Stopped."
    assert w.numbers["songs"]["ready"]["text"] == "1" and w.numbers["songs"]["pending"]["text"] == "1"
    w.find_button.invoke()
    settle(w)
    assert w.numbers["songs"]["ready"]["text"] == "2"


def test_window_survives_an_unexpected_error(window, monkeypatch):
    w, _, _ = window()
    monkeypatch.setattr(runner, "run", lambda *a: 1 / 0)
    w.find_button.invoke()
    settle(w)
    assert "ZeroDivisionError" in log(w) and (config.DATA / "error.log").exists()
    assert str(w.find_button["state"]) == "normal"


def test_window_review_counts_down(window):
    w, _, _ = window()
    w.find_button.invoke()
    settle(w)
    w.review_button.invoke()
    w.root.update()
    w.review_window.skip()
    w.root.update()
    assert '"Move" button' in w.review_window.details["text"]
    w.review_window.root.destroy()
    w.refresh()
    assert str(w.review_button["state"]) == "disabled"


def find(parent, kind, text=None):
    for child in parent.winfo_children():
        if child.winfo_class() == kind and (text is None or child["text"] == text):
            return child
        if found := find(child, kind, text):
            return found


def test_window_connects_both_accounts(window, monkeypatch):
    w, sp, api = window(accounts=False)
    clipboard = []
    monkeypatch.setattr(w, "_copy", clipboard.append)  # leave the real clipboard alone
    monkeypatch.setattr(w.root, "clipboard_get", lambda: "copied request")

    def connect_youtube(text):
        assert text == "copied request"
        if not clipboard and not attempts:
            attempts.append(text)
            raise StopRun("Wrong request.")
        return "Me"

    attempts = []
    monkeypatch.setattr(auth, "connect_youtube", connect_youtube)
    w.connect_youtube()
    dialog = w.root.winfo_children()[-1]
    find(dialog, "TButton", "I copied it").invoke()
    settle(w)
    assert find(dialog, "TLabel", "Wrong request.") and clipboard == [] and not w.accounts["youtube"].connected
    find(dialog, "TButton", "I copied it").invoke()
    settle(w)
    assert w.accounts["youtube"].connected and clipboard == [" "] and not dialog.winfo_exists()

    monkeypatch.setattr(auth, "connect_spotify", lambda client_id: sp)
    w.connect_spotify()
    dialog = w.root.winfo_children()[-1]
    entry = find(dialog, "TEntry")
    entry.insert(0, "not an id")
    find(dialog, "TButton", "Connect").invoke()
    assert not w.busy
    entry.delete(0, "end")
    entry.insert(0, "a" * 32)
    find(dialog, "TButton", "Connect").invoke()
    settle(w)
    assert w.accounts["spotify"].premium and "songs" in usable(w)


def test_every_hint_has_a_button():
    used = set()
    for path in config.ROOT.glob("*.py"):
        if not path.name.startswith("test_"):
            used |= set(re.findall(r"""how\(["']([^"']+)["']\)""", path.read_text(encoding="utf-8")))
    assert used and used <= set(app.BUTTONS)


def test_spotify_login_gives_up_and_can_be_stopped(monkeypatch):
    monkeypatch.setattr(config, "REDIRECT_URI", "http://127.0.0.1:8899/callback")
    login = auth._Login(client_id="x", redirect_uri=config.REDIRECT_URI, scope="s", state="right")
    monkeypatch.setattr(login, "_open_auth_url", lambda: None)
    monkeypatch.setattr(auth, "LOGIN_TIMEOUT", 0)
    with pytest.raises(SpotifyOauthError, match="in time"):
        login._get_auth_response_local_server(8899)

    monkeypatch.setattr(auth, "LOGIN_TIMEOUT", 30)
    for query, expected in (("code=c&state=right", "c"), ("code=c&state=wrong", None), ("error=denied&state=right", None)):
        def visit(query=query):
            requests.get("http://127.0.0.1:8899/favicon.ico", timeout=5)  # must not end the wait
            requests.get(f"http://127.0.0.1:8899/callback?{query}", timeout=5)

        monkeypatch.setattr(login, "_open_auth_url", lambda: threading.Thread(target=visit).start())
        if expected:
            assert login._get_auth_response_local_server(8899) == expected
        else:
            with pytest.raises(SpotifyOauthError):
                login._get_auth_response_local_server(8899)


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
