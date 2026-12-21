# Frontier Signal Podcast Publisher

Automated Google Drive-to-RSS 2.0 publisher hosting **Frontier Signal** on GitHub Pages.

## Live URLs
- **RSS Feed**: `https://tsabin10.github.io/frontier-signal-podcast/feed.xml`
- **Podcast Website**: `https://tsabin10.github.io/frontier-signal-podcast/`

## Branch Architecture
- `main`: publisher source code (`sync_podcast.py`, `validate_feed.py`, `README.md`).
- `gh-pages`: published static site (`.nojekyll`, `feed.xml`, `index.html`, `published_state.json`, `assets/`, `audio/`), mounted locally at `.site/` via git worktree.

## Usage
```bash
# Sync new/updated assets and episodes from Google Drive and push to gh-pages
python3 sync_podcast.py --json-summary

# Validate local feed.xml and cover art dimensions
python3 validate_feed.py --local .site/feed.xml

# Validate live HTTPS feed, HTTP 200 (no redirects), exact byte lengths, and HTTP 206 byte-range support
python3 validate_feed.py --live https://tsabin10.github.io/frontier-signal-podcast/feed.xml
```

## YouTube Shorts Automation (`upload_shorts.py`)
`sync_podcast.py` automatically invokes `upload_shorts.py` after each RSS sync pass (skip with `--skip-shorts`) so the Mon/Wed/Fri 1:00 AM PT trigger publishes both the podcast feed and YouTube Shorts in one step.

Uploads and schedules new Shorts from each episode's `shorts_metadata.json` via the YouTube Data API v3 (`videos.insert`, `categoryId: "28"`, `privacyStatus: "private"`, `selfDeclaredMadeForKids: false`).

- **Required env vars**: `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`, and `YOUTUBE_FRONTIER_SIGNAL_REFRESH_TOKEN` (dedicated to the **Frontier Signal** channel; `UCf3DUEotWjuUzgcZ9aHNb1Q` is explicitly blocked).
- **Duplicate tracking**: Local manifest `youtube_shorts_state.json` (gitignored), saved atomically after each upload.
- **Scheduling**: Uses `scheduled_publish_iso` (`09:00`, `13:00`, `17:00` `America/Los_Angeles`). If any slot is in the past, schedules the first clip 15 minutes from now and spaces remaining clips 4 hours apart.

```bash
# Preview pending Shorts and computed publishAt times without uploading
python3 upload_shorts.py --dry-run --json-summary

# Upload & schedule all new Shorts (optionally restrict with --episodes 1,2)
python3 upload_shorts.py --json-summary

# Re-verify scheduled status via videos.list
python3 upload_shorts.py --verify-only --json-summary
```

## Audio Normalization
Every audio file synced from Drive is inspected before publishing. Files that are already Spotify-compliant (`MPEG-1`, `>=44.1 kHz`, `>=96 kbps`, such as the show trailer) are published untouched. Non-compliant episodes (such as `MPEG-2`, `22.05 kHz`, `16 kbps`) are automatically transcoded with `ffmpeg` (`libmp3lame`) to **MPEG-1 Layer III, 44.1 kHz, 128 kbps CBR mono** using a versioned filename (`*_128k.mp3`) so Spotify re-fetches the updated audio while preserving the stable `<guid>`.

## Scaling Note
At ~37 MB per 40-minute episode encoded at 128 kbps, GitHub Pages comfortably holds ~25 episodes before approaching its 1 GB soft repository limit. To migrate audio hosting to Cloudflare R2 (or another CDN) later without changing the RSS feed URL, pass `--base-url` for audio URLs or update the enclosure host while keeping `feed.xml` on GitHub Pages.
