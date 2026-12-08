# EZ Playlist Transfer

Moves your Spotify library to YouTube Music:

| On Spotify | On YouTube Music |
|---|---|
| Liked Songs | Liked Music, with a real thumbs up, not a separate playlist |
| Playlists you own | New private playlists, same name and order |
| Saved albums | Albums in your library |
| Followed artists | Subscriptions |
| Podcasts | Podcasts in your library |
| Saved episodes | Episodes for Later |
| Listening history | A private "Spotify Most Played" playlist, and a CSV file |
| Playlist covers | Image files in `playlist-covers/` |

## Start

Needs Windows and [Python](https://www.python.org/downloads/) 3.10 or newer. Double-click **`EZ Playlist Transfer.bat`**. The first time, it also installs what it needs.

1. **Connect** both accounts. The window shows the steps, and checks whether Spotify Premium is active.
2. **Choose** what to move.
3. **Find matches.** This changes nothing on YouTube Music. Tick "Trial" to start with 20 of each.
4. **Review** the doubtful ones. Playlist songs you decide on later are added at the end of the playlist.
5. **Move.** It shows the plan and asks first.

You can stop or close it at any time, and continue later. Expect about 20 minutes of searching and 30 minutes of adding per 1,000 songs.

### Without Premium

Spotify answers only to apps whose owner has Premium, so without it most parts are locked. Two things still work: your most played songs (see [Extras](#extras)), and moving what was read from Spotify while Premium was active. So read everything with **Find matches** before you cancel.

### Command line

Everything also works without the window. Only tested on Windows:

```powershell
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt

python migrate.py                             # open the window
python migrate.py setup                       # connect both accounts, step by step
python migrate.py run --dry-run --limit 20    # trial: changes nothing
python migrate.py run --dry-run               # find everything, still changes nothing
python migrate.py review                      # decide on doubtful matches in a window
python migrate.py run                         # add everything (asks first)
```

| Command | What it does |
|---|---|
| `setup [spotify\|youtube]` | Connect both accounts, or redo one |
| `run [parts]` | Find and add everything, or only the parts you name: `songs`, `playlists`, `history`, `albums`, `artists`, `podcasts`, `episodes`, `audiobooks`. `--dry-run`, `--limit N` (at most N of each), `--yes` (do not ask), `--refresh` (read all of Spotify again) |
| `review` | Choose from up to 30 alternatives each, or search yourself |
| `copy` | Opens playlists other people own one by one, so you can copy them in Spotify |
| `verify` | Check that everything except playlists shows in your library. `--requeue` adds missing ones again on the next run |
| `export` | Write the CSV files again and show totals |

## Accounts

**Spotify:** you create a free personal app in the Spotify dashboard, and the window walks you through it. Spotify requires **Premium** for this. Apps can no longer see which subscription you have, so the tool sends a small request and looks at whether Spotify refuses it. It asks only for permission to read.

**YouTube Music:** the tool reads a copied browser request from your clipboard, because Google sign-in is [broken in ytmusicapi](https://github.com/sigma67/ytmusicapi/issues/813). The login lasts until you log out of that browser session.

## Extras

**Playlists someone else owns**, including Spotify's own such as Discover Weekly: Spotify does not let apps read them, with or without Premium. The **Copy** button next to Playlists (or `python migrate.py copy`) opens each one and tells you how to copy it to a playlist of your own. The next run moves your copy.

**Listening history:** YouTube Music cannot import plays. Instead, your 100 most played songs become a playlist, and all of them are listed in `data/history.csv`.

1. On [Spotify's privacy page](https://www.spotify.com/account/privacy/), request "Extended streaming history" (everything) or "Account data" (the past year). Spotify emails you when it is ready.
2. Press **Add file** and choose the zip file, or put it in `spotify-history/`.
3. Find and move as usual. This works without Premium.

**Covers:** the covers of all your playlists are saved in `playlist-covers/`, named after the playlist. The tool cannot set them on YouTube Music.

**Audiobooks:** YouTube Music has none, so they are only listed in `data/not_moved.csv`.

## Matching

Only clear matches are accepted automatically. Everything else waits for you in `review`.

- **Songs:** title, artist, length and album are compared. Length must be within 7 seconds, or 3 if the titles agree only without their brackets. Live, remix, acoustic, cover, "Taylor's Version" and a different featured artist count as other versions. Remasters do not. Videos are never accepted automatically.
- **Albums:** title, artist, edition and number of tracks must agree.
- **Artists:** the channel is taken from your matched songs where possible. Otherwise the name must match, and only one artist may have it.
- **Podcasts:** the name must match. Popular shows often have copies with the same name. `review` then shows who made each one.
- **Episodes:** title, number and podcast must agree.

Anything already in your YouTube Music library, and repeats within Spotify, are skipped. Songs are added oldest first, so the order stays the same.

## What does not move

- **Playlist folders**, and who else can edit a playlist. New playlists are always private.
- **Podcast episodes inside playlists.** They are left out and counted.
- **Play counts and dates** in YouTube Music itself.
- **Audiobooks.**

Local files in playlists are searched by their tags, like other songs.

The tool only adds. It never removes anything from YouTube Music, and never changes Spotify.

## Good to know

- YouTube shares likes and subscriptions with YouTube Music, so they can also appear in your YouTube account.
- YouTube limits how many artists you can subscribe to in a short time. The rest stays queued: run again some hours later.
- Very long lists of likes are reportedly cut off at 5,000 to 10,000 entries, with the oldest hidden.

## Files

All of these are in the app's folder and ignored by git.

| Path | Content |
|---|---|
| `secrets/` | Logins. **Anyone with `ytmusic_headers.json` can use your Google session, so never share it.** |
| `playlist-covers/` | Playlist covers |
| `spotify-history/` | Put Spotify's data download here |
| `data/progress.db` | Progress. If you delete it, the next run starts over and creates the playlists a second time |
| `data/unmatched.csv` | Everything without an accepted match, and why |
| `data/alternatives.csv` | Up to 30 alternatives for each of those |
| `data/playlists.csv` | Each playlist and how far it is |
| `data/history.csv` | Every song you played, with plays and hours |
| `data/not_moved.csv` | Audiobooks, and playlists you could still copy |
| `data/report.csv` | Everything and its result |
| `data/error.log` | Details of the last unexpected problem, if there was one |

## Tests

```powershell
pip install pytest
pytest
```
