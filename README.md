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

## Scaling Note
At ~4.8 MB per daily episode, GitHub Pages comfortably holds ~200 episodes (~6+ months) before approaching its 1 GB soft repository limit. To migrate audio hosting to Cloudflare R2 (or another CDN) later without changing the RSS feed URL, pass `--base-url` for audio URLs or update the enclosure host while keeping `feed.xml` on GitHub Pages.
