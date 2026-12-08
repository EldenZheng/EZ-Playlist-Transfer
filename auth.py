"""Guided sign-in for both services. Everything is stored in secrets/, which git ignores."""
import json
import logging
import re
import secrets
import shlex
import time
import webbrowser

import requests
import spotipy
import ytmusicapi
from spotipy.cache_handler import CacheFileHandler
from spotipy.exceptions import SpotifyOauthError, SpotifyStateError
from spotipy.oauth2 import SpotifyPKCE, start_local_http_server
from ytmusicapi import YTMusic
from ytmusicapi.exceptions import YTMusicError

import common
import config
from common import StopRun, how, say
from spotify_reader import check_access
from youtube_music import YouTubeMusic

logging.getLogger("spotipy").setLevel(logging.CRITICAL)  # errors are reported by this tool instead

LOGIN_TIMEOUT = 300  # seconds to approve access in the browser
DASHBOARD = "https://developer.spotify.com/dashboard"

SPOTIFY_STEPS = f"""
SPOTIFY  (your account needs Premium: Spotify requires it for personal API apps)

  1. The dashboard opens in your browser. Log in and choose "Create app".
  2. Name and description: anything.
  3. Redirect URI, exactly this:   {config.REDIRECT_URI}
  4. Tick "Web API", accept the terms, save.
  5. Copy the Client ID. The client secret is not needed, so leave it alone.
"""

YOUTUBE_STEPS = """
YOUTUBE MUSIC  (Google sign-in is currently broken in ytmusicapi, so this copies your browser login)

  1. music.youtube.com opens in your browser. Make sure you are logged in to the right account.
  2. Press F12, open the Network tab, and type  browse  in the filter box.
  3. Click Library on the page. A line starting with "browse?" appears.
  4. Right-click that line, then:
       Chrome / Edge:  Copy > Copy as fetch (Node.js)
       Firefox:        Copy Value > Copy Request Headers
  5. Come back here and press Enter. The clipboard is read directly, so do not paste.

  What you copy gives access to your Google account. Never share it or paste it anywhere else.
"""


# --- Spotify ------------------------------------------------------------------------


class _Login(SpotifyPKCE):
    def _get_auth_response_local_server(self, redirect_port: int) -> str:
        """Like spotipy's own, which waits forever if the browser window is closed."""
        with start_local_http_server(redirect_port) as server:
            server.state, server.timeout = None, 1
            self._open_auth_url()
            deadline = time.monotonic() + LOGIN_TIMEOUT
            while not server.auth_code and not server.error:
                common.output.check()
                if time.monotonic() > deadline:
                    raise SpotifyOauthError("access was not approved in the browser in time")
                server.handle_request()
        if server.error:
            raise server.error
        if server.state != self.state:
            raise SpotifyStateError(self.state, server.state)
        return server.auth_code


def _spotify_client(client_id: str) -> spotipy.Spotify:
    config.SECRETS.mkdir(exist_ok=True)
    manager = _Login(
        client_id=client_id,
        redirect_uri=config.REDIRECT_URI,
        scope=config.SPOTIFY_SCOPE,
        state=secrets.token_urlsafe(16),
        cache_handler=CacheFileHandler(cache_path=str(config.SPOTIFY_TOKEN)),
    )
    # A plain session turns off spotipy's own retries, which would silently sleep
    # through a Retry-After of several hours. spotify_reader.py handles retries.
    return spotipy.Spotify(auth_manager=manager, requests_session=requests.Session(), requests_timeout=30)


def is_client_id(text: str) -> bool:
    return bool(re.fullmatch(r"[0-9a-f]{32}", text))


def saved_client_id() -> str:
    return json.loads(config.SPOTIFY_APP.read_text(encoding="utf-8"))["client_id"] if config.SPOTIFY_APP.exists() else ""


def connect_spotify(client_id: str) -> spotipy.Spotify:
    """Log in through the browser. An earlier login stays as it is until this one works."""
    sp = _spotify_client(client_id)
    try:
        sp.auth_manager.get_access_token(check_cache=False)
    except requests.RequestException as e:
        raise StopRun(f"Could not reach Spotify: {e}") from e
    except OSError as e:
        raise StopRun(f"Could not finish the Spotify login: {e}\nIs another program using port 8888?") from e
    except SpotifyOauthError as e:
        raise StopRun(f"Spotify login failed: {e}\nCheck the Client ID and the redirect URI.") from e
    config.SPOTIFY_APP.write_text(json.dumps({"client_id": client_id}), encoding="utf-8")
    return sp


def setup_spotify() -> None:
    print(SPOTIFY_STEPS)
    input("Press Enter to open the dashboard... ")
    webbrowser.open(DASHBOARD)
    while not is_client_id(client_id := input("Client ID: ").strip()):
        print("  That is not a Client ID. It is 32 characters, 0-9 and a-f.")
    print("Approve access in the browser window that opens...")
    sp = connect_spotify(client_id)
    print(f"Spotify connected, Premium is active: {check_access(sp)} liked songs.")


def spotify(ask: bool = True) -> spotipy.Spotify:
    """ask=False raises StopRun instead of opening the browser when a new approval is needed."""
    if not config.SPOTIFY_APP.exists() or not config.SPOTIFY_TOKEN.exists():
        raise StopRun(f"Spotify is not set up. Use: {how('setup')}")
    sp = _spotify_client(saved_client_id())
    manager = sp.auth_manager
    token = manager.cache_handler.get_cached_token() or {}
    if not set(config.SPOTIFY_SCOPE.split()) <= set((token.get("scope") or "").split()):
        if not ask:
            raise StopRun(f"Spotify needs your approval again. Use: {how('setup spotify')}")
        say("Spotify needs your approval for more read access. Approve it in the browser window that opens...")
    try:
        manager.get_access_token()  # opens the browser by itself if the saved approval is not enough
    except SpotifyOauthError as e:
        raise StopRun(f"Spotify login expired: {e}\nUse: {how('setup spotify')}") from e
    except requests.RequestException as e:
        raise StopRun(f"Could not reach Spotify: {e}") from e
    return sp


# --- YouTube Music ----------------------------------------------------------------------


def _from_curl(text: str) -> dict:
    if '^"' in text:
        raise ValueError('That is "Copy as cURL (cmd)". Use "Copy as fetch (Node.js)" instead.')
    tokens = []
    for token in shlex.split(re.sub(r"\\\r?\n", " ", text)):
        # Chrome writes $'...' with ! style escapes when a value contains "!"
        tokens.append(re.sub(r"\\u([0-9a-f]{4})", lambda m: chr(int(m[1], 16)), token[1:]) if token[:1] == "$" else token)
    headers = {}
    for flag, value in zip(tokens, tokens[1:]):
        if flag in ("-H", "--header") and ":" in value:
            name, _, content = value.partition(":")
            headers[name] = content.strip()
        elif flag in ("-b", "--cookie"):
            headers["cookie"] = value
    return headers


def parse_headers(text: str) -> dict:
    """Accept what Chrome, Edge or Firefox copy, and keep only the headers that matter."""
    text = text.strip()
    if text.startswith("curl"):
        raw = _from_curl(text)
    elif text.startswith(("fetch(", "await fetch(")):
        start = text.find("{", text.find('"headers"'))
        raw = json.JSONDecoder().raw_decode(text, start)[0] if '"headers"' in text else {}
    else:
        raw = json.loads(ytmusicapi.setup(headers_raw=text.replace("\r\n", "\n")))
    raw = {name.lower().strip(): value for name, value in raw.items()}

    if "cookie" not in raw:
        raise ValueError('No login cookie in there. In Chrome pick "Copy as fetch (Node.js)", not plain "fetch".')
    if "__Secure-3PAPISID" not in raw["cookie"]:
        raise ValueError("That request was made while logged out. Log in to music.youtube.com first.")
    if "x-goog-authuser" not in raw:
        raise ValueError('Wrong request. Pick one whose name starts with "browse?".')

    wanted = ("cookie", "x-goog-authuser", "x-goog-pageid", "x-goog-visitor-id")
    kept = {name: raw[name] for name in wanted if name in raw}
    # ytmusicapi signs each request itself, it only checks that this header is present.
    kept["authorization"] = raw.get("authorization", "SAPISIDHASH generated")
    lines = "\n".join(f"{name}: {value}" for name, value in kept.items())
    return json.loads(ytmusicapi.setup(headers_raw=lines))


def _take_clipboard() -> str:
    import tkinter

    root = tkinter.Tk()
    root.withdraw()
    try:
        return root.clipboard_get()
    except tkinter.TclError:
        return ""
    finally:
        root.destroy()


def _clear_clipboard() -> None:
    import tkinter

    root = tkinter.Tk()
    root.withdraw()
    root.clipboard_clear()
    root.clipboard_append(" ")
    root.update()
    root.destroy()


def connect_youtube(copied: str) -> str:
    """Check and save the login in a copied browser request. Returns the account name."""
    try:
        headers = parse_headers(copied)
        name = YouTubeMusic(YTMusic(headers)).account_name()
    except (ValueError, YTMusicError) as e:
        raise StopRun(str(e)) from e
    config.SECRETS.mkdir(exist_ok=True)
    config.YTM_HEADERS.write_text(json.dumps(headers, indent=2), encoding="utf-8")
    return name


def setup_youtube() -> None:
    print(YOUTUBE_STEPS)
    input("Press Enter to open YouTube Music... ")
    webbrowser.open("https://music.youtube.com")
    while True:
        input("Copied the request? Press Enter... ")
        try:
            name = connect_youtube(_take_clipboard())
            break
        except StopRun as e:
            print(f"  {e}\n  Try again, or press Ctrl+C to stop.")
    _clear_clipboard()
    print(f"YouTube Music connected as {name}. Clipboard cleared.")
    print("Close that browser tab, but do not log out: logging out cancels this login.")


def youtube(optional: bool = False) -> YouTubeMusic:
    """optional=True falls back to an anonymous client, which can search but not like."""
    if config.YTM_HEADERS.exists():
        api = YTMusic(json.loads(config.YTM_HEADERS.read_text(encoding="utf-8")))
    elif optional:
        api = YTMusic()
    else:
        raise StopRun(f"YouTube Music is not set up. Use: {how('setup')}")
    return YouTubeMusic(api, config.SEARCH_DELAY, config.WRITE_DELAY)
