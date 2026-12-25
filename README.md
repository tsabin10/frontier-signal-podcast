# Frontier Signal Automation

Automated Mon/Wed/Fri 1:00 AM PT workflow for **Frontier Signal** (Spotify-hosted for full Partner Program & Memberships eligibility, plus automated YouTube Shorts publishing and Drive-based Spotify Upload Kits).

## Primary Workflow — Option 1 (`sync_frontier_signal.py`)
Runs every **Monday, Wednesday, and Friday at 1:00 AM Pacific**:
1. Scans the Google Drive **Frontier Signals** folder (`1EIrViVu_atkbLTiKD0zXQuBgzKyeDuLs`) for new or updated `Episode N — YYYY-MM-DD` folders.
2. Inspects each episode audio file (`.m4a`, `.mp3`, `.wav`, or `.aac`, skipping `*_archive*` files) and transcodes non-compliant audio via `ffmpeg` (`libmp3lame`) to **MPEG-1 Layer III, 44.1 kHz, 128 kbps CBR mono** (`*_128k.mp3`).
3. Normalizes episode metadata (supporting both `title`/`description`/`duration_seconds` and `episode_title`/`summary`/`chapters`/`sources`/`audio_duration_seconds` schemas) and uploads `Frontier_Signal_YYYY-MM-DD_128k.mp3` plus a copy-paste `Spotify_Upload_Kit_EpNN_YYYY-MM-DD.txt` directly into the episode's Drive folder.
4. Automatically invokes `upload_shorts.py` to upload and schedule any new YouTube Shorts to **Frontier Signal** (`UCBh5DRfd-qMLxC2AOIwNyDw`).
5. Writes/updates a structured **`publishing_config.json`** in each episode Drive folder containing hosting URLs, episode metadata, audio details, Upload Kit link, and verified YouTube Shorts metadata.

```bash
# Run full Spotify prep + YouTube Shorts sync
python3 sync_frontier_signal.py --json-summary

# Preview pending Spotify prep + Shorts without uploading
python3 sync_frontier_signal.py --dry-run --json-summary

# Limit to specific episode numbers (e.g. Episodes 2 and 3)
python3 sync_frontier_signal.py --episodes 2,3 --json-summary
```

Duplicate tracking manifests (`spotify_prep_state.json` and `youtube_shorts_state.json`) are stored locally and gitignored.

## YouTube Shorts Uploader (`upload_shorts.py`)
Uploads and schedules new Shorts from each episode's `shorts_metadata.json` via the YouTube Data API v3 (`videos.insert`, `categoryId: "28"`, `privacyStatus: "private"`, `selfDeclaredMadeForKids: false`).

- **Required env vars**: `YOUTUBE_OAUTH_CLIENT_ID`, `YOUTUBE_OAUTH_CLIENT_SECRET`, and `YOUTUBE_FRONTIER_SIGNAL_REFRESH_TOKEN` (dedicated to the **Frontier Signal** channel; `UCf3DUEotWjuUzgcZ9aHNb1Q` is explicitly blocked).
- **Scheduling**: Uses `scheduled_publish_iso` (`09:00`, `13:00`, `17:00` `America/Los_Angeles`). If any slot is in the past, schedules the first clip 15 minutes from now and spaces remaining clips 4 hours apart.

```bash
python3 upload_shorts.py --dry-run --json-summary
python3 upload_shorts.py --verify-only --json-summary
```

## Optional Self-Hosted RSS Backup (`sync_podcast.py` + `validate_feed.py`)
The GitHub Pages RSS 2.0 publisher remains available as a self-hosted backup feed (`https://tsabin10.github.io/frontier-signal-podcast/feed.xml`):

```bash
python3 sync_podcast.py --skip-shorts --json-summary
python3 validate_feed.py --local .site/feed.xml --live https://tsabin10.github.io/frontier-signal-podcast/feed.xml
```

### Audio Normalization & Scaling Note
Both `sync_frontier_signal.py` and `sync_podcast.py` normalize non-compliant episodes to **MPEG-1 Layer III, 44.1 kHz, 128 kbps mono** (~35–37 MB per 40-minute episode). If you ever use the GitHub Pages RSS backup long-term, its ~1 GB soft repo limit holds ~25 episodes at 128 kbps before migrating audio hosting to Cloudflare R2 via `--base-url`.
