# EZ Playlist Transfer

Moves your Spotify library to YouTube Music:

| On Spotify | On YouTube Music |
|---|---|
| Liked Songs | Liked Music, with a real thumbs up, not a separate playlist |
| Playlists you own | New private playlists, same name and order |
| Saved albums | Albums in your library |
| Followed artists | Subscriptions |

## Install

Needs Python 3.10 or newer. In PowerShell:

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

## Use

```powershell
python migrate.py setup                       # connect both accounts, step by step
python migrate.py run --dry-run --limit 20    # trial: changes nothing
python migrate.py run --dry-run               # find everything, still changes nothing
python migrate.py review                      # decide on doubtful matches in a window
python migrate.py run                         # add everything (asks first)
```

Review before the real run. Playlist songs you decide on later are added at the end of the playlist.

You can stop at any time with Ctrl+C. Run the same command again to continue. Progress bars show the count and the estimated time left. Expect about 20 minutes of searching and 30 minutes of adding per 1,000 songs.

| Command | What it does |
|---|---|
| `setup [spotify\|youtube]` | Connect both accounts, or redo one |
| `run [songs] [playlists] [albums] [artists]` | Find and add everything, or only the parts you name. `--dry-run`, `--limit N` (at most N of each), `--yes` (do not ask), `--refresh` (read all of Spotify again) |
| `review` | Choose from up to 30 alternatives each, or search yourself |
| `verify` | Check that songs, albums and artists show in your library. `--requeue` adds missing ones again on the next run |
| `export` | Write the CSV files again and show totals |

## Accounts

**Spotify:** you create a free personal app in the Spotify dashboard, and `setup` walks you through it. Spotify requires **Premium** for this, so move before you cancel. The tool asks only for permission to read.

**YouTube Music:** `setup` reads a copied browser request from your clipboard, because Google sign-in is [broken in ytmusicapi](https://github.com/sigma67/ytmusicapi/issues/813). The login lasts until you log out of that browser session.

## Matching

Only clear matches are accepted automatically. Everything else waits for you in `review`.

- **Songs:** title, artist, length and album are compared. Length must be within 7 seconds, or 3 if the titles agree only without their brackets. Live, remix, acoustic, cover, "Taylor's Version" and a different featured artist count as other versions. Remasters do not. Videos are never accepted automatically.
- **Albums:** title, artist, edition and number of tracks must agree.
- **Artists:** the channel is taken from your matched songs where possible. Otherwise the name must match, and only one artist may have it.

Anything already in your YouTube Music library, and repeats within Spotify, are skipped. Songs are added oldest first, so the order stays the same.

## What does not move

- **Playlists someone else owns**, including Spotify's own such as Discover Weekly. Spotify does not let apps read them. Copy the songs into a new playlist of your own first.
- **Playlist folders**, cover images, and who else can edit a playlist. New playlists are always private.
- **Podcasts and audiobooks.** Podcast episodes inside playlists are left out and counted.
- **Listening history, play counts and dates added.**

Local files in playlists are searched by their tags, like other songs.

The tool only adds. It never removes anything from YouTube Music, and never changes Spotify.

## Good to know

- YouTube shares likes and subscriptions with YouTube Music, so they can also appear in your YouTube account.
- YouTube limits how many artists you can subscribe to in a short time. The rest stays queued: run again some hours later.
- Very long lists of likes are reportedly cut off at 5,000 to 10,000 entries, with the oldest hidden.

## Files

Both folders are ignored by git.

| Path | Content |
|---|---|
| `secrets/` | Logins. **Anyone with `ytmusic_headers.json` can use your Google session, so never share it.** |
| `data/progress.db` | Progress. If you delete it, the next run starts over and creates the playlists a second time |
| `data/unmatched.csv` | Everything without an accepted match, and why |
| `data/alternatives.csv` | Up to 30 alternatives for each of those |
| `data/playlists.csv` | Each playlist and how far it is |
| `data/report.csv` | Everything and its result |

## Tests

```powershell
pip install pytest
pytest
```
