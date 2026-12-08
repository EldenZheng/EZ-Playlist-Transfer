import csv
import json

import pytest
import requests
from spotipy.exceptions import SpotifyException
from ytmusicapi.exceptions import YTMusicServerError

import auth
import clients
import config
import migrate
from clients import StopRun, YouTubeMusic, sync_spotify
from matcher import Candidate, Song, judge, rank, same_recording, strip_noise
from store import Store


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    """No real waiting, and no writing to the real data folder."""
    sleeps = []
    monkeypatch.setattr(clients.time, "sleep", sleeps.append)
    monkeypatch.setattr(config, "DATA", tmp_path)
    for name in ("REPORT_CSV", "UNMATCHED_CSV", "ALTERNATIVES_CSV"):
        monkeypatch.setattr(config, name, tmp_path / getattr(config, name).name)
    return sleeps


@pytest.fixture
def store():
    s = Store(":memory:")
    yield s
    s.close()


# --- matching ------------------------------------------------------------------------


def verdict(source, title, artists, album="", duration=None, **extra):
    c = Candidate(title, artists, album, source.duration if duration is None else duration, video_id="v", **extra)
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
    found = [Candidate("Love Story", ["Taylor Swift"], "Fearless", 235, video_id=f"v{i % 40}") for i in range(80)]
    ranked = rank(LOVE_STORY, found, 30)
    assert [c.video_id for c in ranked] == [f"v{i}" for i in range(30)]


def test_explicit_version_wins_tie():
    source = Song("SICKO MODE", ["Travis Scott"], "ASTROWORLD", 312, explicit=True)
    clean = Candidate("SICKO MODE", ["Travis Scott"], "ASTROWORLD", 312, explicit=False, video_id="clean")
    explicit = Candidate("SICKO MODE", ["Travis Scott"], "ASTROWORLD", 312, explicit=True, video_id="explicit")
    assert rank(source, [clean, explicit], 30)[0].video_id == "explicit"


def test_same_recording_is_strict():
    assert same_recording(LOVE_STORY, Song("Love Story", ["Taylor Swift"], "Other Album", 237))
    assert not same_recording(LOVE_STORY, Song("Love Story (Taylor’s Version)", ["Taylor Swift"], "", 235))
    solo = Song("Levitating", ["Dua Lipa"], "", 203)
    assert not same_recording(solo, Song("Levitating (feat. DaBaby)", ["Dua Lipa", "DaBaby"], "", 203))


# --- Spotify ----------------------------------------------------------------------------


class FakeSpotify:
    def __init__(self, ids, errors=()):
        self.ids, self.errors, self.calls = list(ids), list(errors), 0

    def current_user_saved_tracks(self, limit, offset):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        part = self.ids[offset : offset + limit]
        items = [
            {"track": {"id": i, "name": f"Song {i}", "artists": [{"name": "A"}], "album": {"name": "B"}, "duration_ms": 200499}}
            for i in part
        ]
        more = offset + limit < len(self.ids)
        return {"items": items, "total": len(self.ids), "next": "url" if more else None}


def library(store):
    return [t.id for t in store.tracks()]


def test_sync_reads_everything_then_only_new_likes(store):
    old = [f"s{i}" for i in range(120, 0, -1)]
    assert sync_spotify(FakeSpotify(old), store) == 120
    assert library(store) == old[::-1]  # oldest first
    assert store.tracks()[0].song.duration == 200

    sp = FakeSpotify(["new2", "new1", *old])
    sync_spotify(sp, store)
    assert sp.calls == 1
    assert library(store) == [*old[::-1], "new1", "new2"]


def test_sync_drops_unliked_songs_but_keeps_progress(store):
    sync_spotify(FakeSpotify(["c", "b", "a"]), store)
    store.update("a", "liked", "va")
    store.update("c", "matched", "vc")
    sync_spotify(FakeSpotify(["d", "c"]), store)
    assert {t.id: t.status for t in store.tracks()} == {"a": "liked", "c": "matched", "d": "pending"}


def test_spotify_rate_limit_waits_as_told(store, isolated):
    limit = SpotifyException(429, -1, "slow", headers={"Retry-After": "7"})
    sync_spotify(FakeSpotify(["a"], [limit]), store)
    assert isolated == [8]


def test_spotify_quota_stops_without_retrying(store, isolated):
    quota = SpotifyException(429, -1, "quota", reason="QUOTA_EXCEEDED", headers={"Retry-After": "3600"})
    sp = FakeSpotify(["a"], [quota])
    with pytest.raises(StopRun, match="60 min"):
        sync_spotify(sp, store)
    assert sp.calls == 1 and isolated == []


# --- YouTube Music ------------------------------------------------------------------------


def result(video_id, title, artist="A", duration=200, kind="MUSIC_VIDEO_TYPE_ATV"):
    return {
        "videoId": video_id, "title": title, "artists": [{"name": artist}], "album": {"name": "B"},
        "duration_seconds": duration, "videoType": kind, "isExplicit": False, "isAvailable": True,
    }  # fmt: skip


class FakeYT:
    """Finds every "Song x" as video "vx", except those listed as absent."""

    def __init__(self, liked=(), absent=(), errors=()):
        self.liked, self.absent, self.errors = list(liked), set(absent), list(errors)
        self.searches = 0

    def _maybe_fail(self):
        if self.errors and (error := self.errors.pop(0)):
            raise error

    def search(self, query, filter, limit):
        self.searches += 1
        self._maybe_fail()
        name = query.lower().split()[1]
        if name in self.absent:
            return [result(f"{filter}{self.searches}-{i}", f"Unrelated {i}", "Nobody", 90) for i in range(20)]
        return [result(f"v{name}", f"Song {name}")]

    def get_liked_songs(self, limit):
        return {"tracks": [result(v, f"Song {v[1:]}") for v in self.liked]}

    def rate_song(self, video_id, rating):
        self._maybe_fail()
        assert rating == "LIKE"
        self.liked.append(video_id)


def prepare(store, names, **fake):
    sync_spotify(FakeSpotify(names), store)
    api = FakeYT(**fake)
    ytm = YouTubeMusic(api)
    return api, ytm, ytm.liked()


def statuses(store):
    return {t.id: t.status for t in store.tracks()}


def test_matching_never_likes_and_skips_existing(store):
    api, ytm, liked = prepare(store, ["c", "b", "a"], liked=["vb"])
    migrate.match_songs(store, ytm, liked)
    assert statuses(store) == {"a": "matched", "b": "exists", "c": "matched"}
    assert api.liked == ["vb"]


def test_likes_oldest_first_and_only_once(store):
    api, ytm, liked = prepare(store, ["c", "b", "a"])
    migrate.match_songs(store, ytm, liked)
    assert migrate.like_songs(store, ytm, liked, "me", None, yes=True) == 3
    assert api.liked == ["va", "vb", "vc"]
    assert migrate.like_songs(store, ytm, ytm.liked(), "me", None, yes=True) == 0
    assert api.liked == ["va", "vb", "vc"]


def test_saying_no_likes_nothing(store, monkeypatch):
    api, ytm, liked = prepare(store, ["a"])
    migrate.match_songs(store, ytm, liked)
    monkeypatch.setattr("builtins.input", lambda prompt: "")
    migrate.like_songs(store, ytm, liked, "me", None, yes=False)
    assert api.liked == [] and statuses(store) == {"a": "matched"}


def test_interrupted_run_resumes(store):
    api, ytm, liked = prepare(store, ["c", "b", "a"], errors=[None, KeyboardInterrupt()])
    with pytest.raises(KeyboardInterrupt):
        migrate.match_songs(store, ytm, liked)
    assert statuses(store) == {"a": "matched", "b": "pending", "c": "pending"}
    migrate.match_songs(store, ytm, liked)
    assert set(statuses(store).values()) == {"matched"}
    assert api.searches == 4  # "a" was not searched again


def test_missing_song_gets_30_alternatives_and_csv(store):
    api, ytm, liked = prepare(store, ["b", "a"], absent=["a"])
    migrate.match_songs(store, ytm, liked)
    track = store.tracks("unmatched")[0]
    assert track.id == "a" and len(track.candidates) == 30

    migrate.export(store)
    rows = list(csv.DictReader(open(config.UNMATCHED_CSV, encoding="utf-8-sig")))
    assert [r["title"] for r in rows] == ["Song a"] and rows[0]["spotify_url"].endswith("/a")
    assert len(list(csv.DictReader(open(config.ALTERNATIVES_CSV, encoding="utf-8-sig")))) == 30
    assert len(list(csv.DictReader(open(config.REPORT_CSV, encoding="utf-8-sig")))) == 2


def server_error(code):
    return YTMusicServerError(f"Server returned HTTP {code}: Reason.\nmessage")


@pytest.mark.parametrize(
    "error", [server_error(429), server_error(503), requests.ConnectionError(), json.JSONDecodeError("html", "<", 0)]
)
def test_temporary_errors_are_retried(store, error):
    api, ytm, liked = prepare(store, ["a"], errors=[error])
    migrate.match_songs(store, ytm, liked)
    assert statuses(store) == {"a": "matched"}


def test_lasting_rate_limit_stops_with_progress_saved(store):
    api, ytm, liked = prepare(store, ["b", "a"], errors=[None, *[server_error(429)] * 6])
    with pytest.raises(StopRun):
        migrate.match_songs(store, ytm, liked)
    assert statuses(store) == {"a": "matched", "b": "pending"}


def test_expired_login_stops_at_once(store):
    api, ytm, liked = prepare(store, ["a"])
    migrate.match_songs(store, ytm, liked)
    api.errors = [server_error(401)]
    with pytest.raises(StopRun, match="setup youtube"):
        migrate.like_songs(store, ytm, liked, "me", None, yes=True)
    assert statuses(store) == {"a": "matched"}


def test_one_refused_like_goes_to_review(store):
    api, ytm, liked = prepare(store, ["b", "a"])
    migrate.match_songs(store, ytm, liked)
    api.errors = [server_error(400)]
    migrate.like_songs(store, ytm, liked, "me", None, yes=True)
    assert statuses(store) == {"a": "review", "b": "liked"}


def test_one_broken_search_does_not_end_the_run(store):
    api, ytm, liked = prepare(store, ["b", "a"], errors=[KeyError("parser")])
    migrate.match_songs(store, ytm, liked)
    assert statuses(store) == {"a": "pending", "b": "matched"}


def test_verify_requeues_missing(store):
    api, ytm, liked = prepare(store, ["b", "a"])
    migrate.match_songs(store, ytm, liked)
    migrate.like_songs(store, ytm, liked, "me", None, yes=True)
    api.liked.remove("va")
    migrate.check_likes(store, ytm)
    assert statuses(store) == {"a": "liked", "b": "liked"}
    migrate.check_likes(store, ytm, requeue=True)
    assert statuses(store) == {"a": "matched", "b": "liked"}


def test_account_without_likes():
    class Empty:
        def get_liked_songs(self, limit):
            raise KeyError("Unable to find 'musicPlaylistShelfRenderer' using path")

    assert YouTubeMusic(Empty()).liked() == []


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
