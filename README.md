# EZ Spotify to YouTube Music

Moves your Spotify **Liked Songs** to your YouTube Music **Liked Music**. It gives each song a real thumbs up, not a spot in a separate playlist.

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
python migrate.py run --dry-run --limit 20    # trial: likes nothing
python migrate.py run --dry-run               # match everything, still likes nothing
python migrate.py review                      # decide on doubtful songs in a window
python migrate.py run                         # like the matched songs (asks first)
```

You can stop at any time with Ctrl+C. Run the same command again to continue.

| Command | What it does |
|---|---|
| `setup [spotify\|youtube]` | Connect both accounts, or redo one |
| `run` | Match new songs, then like them. `--dry-run`, `--limit N`, `--yes` (do not ask), `--refresh` (read all of Spotify again) |
| `review` | Choose from up to 30 alternatives per song, or search yourself |
| `verify` | Check that transferred songs show in your likes. `--requeue` likes missing ones again on the next run |
| `export` | Write the CSV files again and show totals |

## Accounts

**Spotify:** you create a free personal app in the Spotify dashboard, and `setup` walks you through it. Spotify requires **Premium** for this. The tool asks only for permission to read your library.

**YouTube Music:** `setup` reads a copied browser request from your clipboard, because Google sign-in is [broken in ytmusicapi](https://github.com/sigma67/ytmusicapi/issues/813). The login lasts until you log out of that browser session.

## Matching

Each result gets a score: title 40%, artist 30%, length 20%, album 10%. A song is accepted automatically only if all of these hold:

- Title and artist match closely.
- Length is within 7 seconds, or 3 if the titles agree only without their brackets.
- It is the same version. Live, remix, acoustic, cover, "Taylor's Version" and a different featured artist all count as other versions. Remasters do not.
- It is a song, not a video.

Everything else waits for you in `review`. Songs already liked on YouTube Music, and repeats within Spotify, are skipped.

Songs are liked oldest first, so the order stays the same. YouTube shares likes with YouTube Music, so they can also appear in your YouTube liked videos.

## Files

Both folders are ignored by git.

| Path | Content |
|---|---|
| `secrets/` | Logins. **Anyone with `ytmusic_headers.json` can use your Google session, so never share it.** |
| `data/progress.db` | Progress. Delete it to start over |
| `data/unmatched.csv` | Songs without an accepted match, and why |
| `data/alternatives.csv` | Up to 30 alternatives for each of those |
| `data/report.csv` | Every song and its result |

## Tests

```powershell
pip install pytest
pytest
```
