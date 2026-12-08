"""Paths and tunables."""
from pathlib import Path

ROOT = Path(__file__).resolve().parent

# Both folders are git-ignored.
SECRETS = ROOT / "secrets"
DATA = ROOT / "data"

SPOTIFY_APP = SECRETS / "spotify_app.json"
SPOTIFY_TOKEN = SECRETS / "spotify_token.json"
YTM_HEADERS = SECRETS / "ytmusic_headers.json"

DB = DATA / "progress.db"
REPORT_CSV = DATA / "report.csv"
UNMATCHED_CSV = DATA / "unmatched.csv"
ALTERNATIVES_CSV = DATA / "alternatives.csv"
PLAYLISTS_CSV = DATA / "playlists.csv"

# Must match the redirect URI registered in the Spotify dashboard exactly.
REDIRECT_URI = "http://127.0.0.1:8888/callback"
# Read-only: liked songs and albums, playlists, followed artists.
SPOTIFY_SCOPE = "user-library-read playlist-read-private playlist-read-collaborative user-follow-read"

MAX_ALTERNATIVES = 30

SEARCH_DELAY = 0.3  # seconds between YouTube Music searches
WRITE_DELAY = 1.0  # seconds between likes, saves and other changes
