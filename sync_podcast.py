#!/usr/bin/env python3
"""Drive-to-RSS podcast publisher for Frontier Signal.

Monitors a Google Drive folder for Show Assets and "Episode N — YYYY-MM-DD"
subfolders, downloads new or updated media into a GitHub Pages worktree,
generates an Apple Podcasts- and Spotify-compliant RSS 2.0 feed.xml plus a
minimal landing page, and commits/pushes changes to the gh-pages branch.
"""

from __future__ import annotations

import argparse
import email.utils
import html
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape, quoteattr

DEFAULT_DRIVE_FOLDER_ID = "1EIrViVu_atkbLTiKD0zXQuBgzKyeDuLs"
DEFAULT_BASE_URL = "https://tsabin10.github.io/frontier-signal-podcast"
DEFAULT_SHOW_ASSETS_NAME = "Show Assets"
EPISODE_FOLDER_RE = re.compile(
    r"^Episode\s+(\d+)\s*[—–-]\s*(\d{4}-\d{2}-\d{2})$", re.IGNORECASE
)
LAST_BUILD_DATE_RE = re.compile(
    r"<lastBuildDate>.*?</lastBuildDate>", re.DOTALL
)
PACIFIC_STD_TZ = timezone(timedelta(hours=-8))
AUDIO_EXTENSIONS = (".m4a", ".mp3", ".wav", ".aac")
TRANSCODED_MP3_RE = re.compile(r"_\d+k\.mp3$", re.IGNORECASE)
ARCHIVE_AUDIO_RE = re.compile(r"_archive", re.IGNORECASE)

BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
SAMPLE_RATES_V1 = (44100, 48000, 32000, 0)
SAMPLE_RATES_V2 = (22050, 24000, 16000, 0)
SAMPLE_RATES_V25 = (11025, 12000, 8000, 0)

TARGET_MP3_KBPS = 128
MIN_SPOTIFY_KBPS = 95.0
MIN_SPOTIFY_SAMPLE_RATE = 44100

RSS_NAMESPACES = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
}


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_cmd(cmd: list[str], cwd: Path | None = None, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd else None,
        text=True,
        capture_output=True,
        check=check,
    )


def drive_ls(folder_id: str) -> list[dict[str, Any]]:
    result = run_cmd(["gdrive", "readonly", "ls", folder_id, "--json"])
    payload = result.stdout.strip()
    if not payload:
        return []
    data = json.loads(payload)
    if not isinstance(data, list):
        raise ValueError(f"Unexpected gdrive ls output for {folder_id}: {type(data)}")
    return data


def drive_download_atomic(file_id: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest.with_name(f".{dest.name}.tmp")
    try:
        if tmp_path.exists():
            tmp_path.unlink()
        run_cmd(["gdrive", "readonly", "download", file_id, "--out", str(tmp_path)])
        if not tmp_path.exists() or tmp_path.stat().st_size == 0:
            raise RuntimeError(f"Downloaded file {file_id} is missing or empty")
        os.replace(tmp_path, dest)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def drive_read_json(file_id: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fs_meta_") as tmp_dir:
        tmp_file = Path(tmp_dir) / "meta.json"
        drive_download_atomic(file_id, tmp_file)
        with tmp_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in Drive file {file_id}")
        return data


def _parse_mpeg_frame_header(data: bytes, offset: int) -> tuple[float, int, int, int, int] | None:
    """Return (mpeg_version, bitrate_bps, sample_rate, samples_per_frame, frame_len) for Layer III."""
    if offset + 4 > len(data):
        return None
    if data[offset] != 0xFF or (data[offset + 1] & 0xE0) != 0xE0:
        return None
    b1, b2 = data[offset + 1], data[offset + 2]
    ver_id = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    br_idx = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    pad = (b2 >> 1) & 0x01
    if ver_id == 1 or layer != 1 or br_idx in (0, 15) or sr_idx == 3:
        return None
    if ver_id == 3:  # MPEG 1 Layer III
        mpeg_ver = 1.0
        br = BITRATES_V1_L3[br_idx] * 1000
        sr = SAMPLE_RATES_V1[sr_idx]
        spf = 1152
        frame_len = (144 * br) // sr + pad
    else:  # MPEG 2 / 2.5 Layer III
        mpeg_ver = 2.0 if ver_id == 2 else 2.5
        br = BITRATES_V2_L3[br_idx] * 1000
        sr = SAMPLE_RATES_V2[sr_idx] if ver_id == 2 else SAMPLE_RATES_V25[sr_idx]
        spf = 576
        frame_len = (72 * br) // sr + pad
    if sr <= 0 or frame_len < 4:
        return None
    return mpeg_ver, br, sr, spf, frame_len


def inspect_mp3_spec(path: Path) -> dict[str, Any]:
    """Inspect MPEG Layer III version, sample rate, average audio bitrate, and duration."""
    data = path.read_bytes()
    size = len(data)
    pos = 0

    # Skip ID3v2 tag (plus optional 10-byte footer)
    if size >= 10 and data[:3] == b"ID3":
        flags = data[5]
        tag_size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        pos = 10 + tag_size + (10 if (flags & 0x10) else 0)

    # Strip trailing ID3v1 tag (128 bytes)
    end = size - 128 if size >= 128 and data[-128:-125] == b"TAG" else size

    total_samples = 0
    audio_bytes = 0
    sample_rate = 0
    mpeg_version = 0.0
    frame_count = 0
    first_frame_checked = False
    i = pos

    while i + 4 <= end:
        hdr = _parse_mpeg_frame_header(data, i)
        if hdr is None:
            i += 1
            continue
        ver, _br, sr, spf, frame_len = hdr
        if i + frame_len > end:
            break
        if not first_frame_checked:
            # Verify sync by checking the following frame header when space remains
            if i + frame_len + 4 <= end and _parse_mpeg_frame_header(data, i + frame_len) is None:
                i += 1
                continue
            first_frame_checked = True
            frame_bytes = data[i : i + frame_len]
            # Exclude leading Xing / Info VBR/CBR metadata header frame from audio specs
            if b"Xing" in frame_bytes or b"Info" in frame_bytes:
                i += frame_len
                continue
        if sample_rate == 0:
            sample_rate = sr
            mpeg_version = ver
        total_samples += spf
        audio_bytes += frame_len
        frame_count += 1
        i += frame_len

    duration = (total_samples / sample_rate) if sample_rate > 0 else 0.0
    avg_kbps = ((audio_bytes * 8.0) / (duration * 1000.0)) if duration > 0 else 0.0
    spotify_compliant = (
        mpeg_version == 1.0
        and sample_rate >= MIN_SPOTIFY_SAMPLE_RATE
        and avg_kbps >= MIN_SPOTIFY_KBPS
    )
    return {
        "mpeg_version": mpeg_version,
        "sample_rate": sample_rate,
        "avg_kbps": round(avg_kbps, 1),
        "duration_seconds": round(duration, 2),
        "frame_count": frame_count,
        "spotify_compliant": spotify_compliant,
    }


def compute_mp3_duration_seconds(path: Path) -> float:
    """Compute MP3 duration by walking MPEG Layer III frames (pure Python stdlib)."""
    return float(inspect_mp3_spec(path)["duration_seconds"])


def inspect_audio_spec(path: Path, filename_hint: str | None = None) -> dict[str, Any]:
    """Inspect MP3 frames or probe non-MP3 containers (.m4a/.wav/.aac) via ffprobe."""
    ext = Path(filename_hint).suffix.lower() if filename_hint else path.suffix.lower()
    if ext == ".mp3":
        spec = dict(inspect_mp3_spec(path))
        spec["codec"] = "mp3"
        return spec

    res = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_format",
            "-show_streams",
            "-of",
            "json",
            str(path),
        ]
    )
    info = json.loads(res.stdout or "{}")
    streams = info.get("streams") or []
    audio_stream = next(
        (s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"),
        streams[0] if streams and isinstance(streams[0], dict) else {},
    )
    fmt = info.get("format") if isinstance(info.get("format"), dict) else {}
    raw_br = audio_stream.get("bit_rate") or fmt.get("bit_rate") or 0
    raw_dur = fmt.get("duration") or audio_stream.get("duration") or 0.0
    try:
        sample_rate = int(audio_stream.get("sample_rate") or 0)
    except (TypeError, ValueError):
        sample_rate = 0
    try:
        avg_kbps = round(float(raw_br) / 1000.0, 1)
    except (TypeError, ValueError):
        avg_kbps = 0.0
    try:
        duration_seconds = round(float(raw_dur), 2)
    except (TypeError, ValueError):
        duration_seconds = 0.0
    return {
        "codec": str(audio_stream.get("codec_name") or ext.lstrip(".") or "unknown"),
        "mpeg_version": 0.0,
        "sample_rate": sample_rate,
        "avg_kbps": avg_kbps,
        "duration_seconds": duration_seconds,
        "frame_count": 0,
        "spotify_compliant": False,  # Always standardize non-MP3 to MPEG-1 44.1kHz 128k mono MP3
    }


def normalize_episode_metadata(
    ep_meta: dict[str, Any],
    fallback_ep_num: int,
    fallback_date: str,
) -> dict[str, Any]:
    """Normalize episode metadata across legacy and v2 generator schemas."""
    raw_ep_num = ep_meta.get("episode_number")
    try:
        episode_number = int(raw_ep_num) if raw_ep_num is not None else fallback_ep_num
    except (TypeError, ValueError):
        episode_number = fallback_ep_num

    raw_season = ep_meta.get("season_number")
    try:
        season_number: int | None = int(raw_season) if raw_season is not None else None
    except (TypeError, ValueError):
        season_number = None

    date_val = str(
        ep_meta.get("date") or ep_meta.get("publication_date") or fallback_date
    ).strip()

    title = str(
        ep_meta.get("title")
        or ep_meta.get("episode_title")
        or f"Episode {episode_number} ({date_val})"
    ).strip()

    description = str(ep_meta.get("description") or "").strip()
    if not description:
        summary = str(ep_meta.get("summary") or "").strip()
        desc = summary
        chapters = ep_meta.get("chapters")
        if isinstance(chapters, list) and chapters:
            chap_lines = [
                f"{str(c['start']).strip()} — {str(c['title']).strip()}"
                for c in chapters
                if isinstance(c, dict) and c.get("start") and c.get("title")
            ]
            if chap_lines:
                chap_block = "Chapters:\n" + "\n".join(chap_lines)
                desc = f"{desc}\n\n{chap_block}" if desc else chap_block
        sources = ep_meta.get("sources")
        if isinstance(sources, list) and sources:
            src_lines = [
                f"- {str(s['title']).strip()}: {str(s['url']).strip()}"
                for s in sources
                if isinstance(s, dict) and s.get("title") and s.get("url")
            ]
            if src_lines:
                sources_block = "\n\nSources:\n" + "\n".join(src_lines)
                if len(desc) + len(sources_block) <= 3900:
                    desc = desc + sources_block
        description = desc

    raw_duration = (
        ep_meta.get("duration_seconds")
        if ep_meta.get("duration_seconds") is not None
        else ep_meta.get("audio_duration_seconds")
    )

    audio_filename_raw = ep_meta.get("audio_filename")
    audio_filename = str(audio_filename_raw).strip() if audio_filename_raw else None

    pub_date_raw = ep_meta.get("pub_date_rfc2822")
    pub_date_rfc2822 = str(pub_date_raw).strip() if pub_date_raw else None

    episode_type = str(ep_meta.get("episode_type") or "full").strip().lower()
    explicit = bool(ep_meta.get("explicit", False))

    return {
        "episode_number": episode_number,
        "season_number": season_number,
        "date": date_val,
        "title": title,
        "description": description,
        "duration_seconds": raw_duration,
        "audio_filename": audio_filename,
        "pub_date_rfc2822": pub_date_rfc2822,
        "episode_type": episode_type,
        "explicit": explicit,
    }


def ensure_spotify_compliant_mp3(
    raw_path: Path,
    audio_dir: Path,
    source_filename: str,
    target_kbps: int = TARGET_MP3_KBPS,
) -> tuple[str, bool, dict[str, Any]]:
    """Ensure audio is MPEG-1 MP3, >=44.1 kHz, >=96 kbps; transcode with ffmpeg if needed."""
    audio_dir.mkdir(parents=True, exist_ok=True)
    in_spec = inspect_audio_spec(raw_path, filename_hint=source_filename)
    if in_spec["spotify_compliant"]:
        dest = audio_dir / source_filename
        if raw_path.resolve() != dest.resolve():
            os.replace(raw_path, dest)
        log(
            f"  Audio OK (already Spotify-compliant: MPEG-{in_spec['mpeg_version']:g}, "
            f"{in_spec['sample_rate']} Hz, {in_spec['avg_kbps']} kbps): {source_filename}"
        )
        return source_filename, False, in_spec

    published_filename = f"{Path(source_filename).stem}_{target_kbps}k.mp3"
    dest = audio_dir / published_filename
    tmp_out = audio_dir / f".{published_filename}.tmp"
    src_desc = (
        f"MPEG-{in_spec['mpeg_version']:g}"
        if in_spec.get("codec") == "mp3" and in_spec.get("mpeg_version", 0.0) > 0
        else str(in_spec.get("codec") or "unknown")
    )
    log(
        f"  Transcoding {source_filename} ({src_desc}, "
        f"{in_spec['sample_rate']} Hz, {in_spec['avg_kbps']} kbps) -> "
        f"{published_filename} (MPEG-1, 44100 Hz, {target_kbps}k mono)..."
    )
    try:
        if tmp_out.exists():
            tmp_out.unlink()
        run_cmd(
            [
                "ffmpeg",
                "-y",
                "-v",
                "error",
                "-i",
                str(raw_path),
                "-vn",
                "-map_metadata",
                "0",
                "-c:a",
                "libmp3lame",
                "-ar",
                "44100",
                "-ac",
                "1",
                "-b:a",
                f"{target_kbps}k",
                "-id3v2_version",
                "3",
                "-f",
                "mp3",
                str(tmp_out),
            ]
        )
        if not tmp_out.exists() or tmp_out.stat().st_size == 0:
            raise RuntimeError(f"ffmpeg produced empty output for {published_filename}")
        out_spec = inspect_mp3_spec(tmp_out)
        if not out_spec["spotify_compliant"]:
            raise RuntimeError(
                f"Transcoded file {published_filename} still failed Spotify compliance: {out_spec}"
            )
        os.replace(tmp_out, dest)
    except Exception:
        if tmp_out.exists():
            tmp_out.unlink()
        raise
    finally:
        if raw_path.exists():
            raw_path.unlink()

    log(
        f"  Transcode verified: {published_filename} -> MPEG-{out_spec['mpeg_version']:g}, "
        f"{out_spec['sample_rate']} Hz, {out_spec['avg_kbps']} kbps, "
        f"{dest.stat().st_size} bytes, {out_spec['duration_seconds']:.2f}s"
    )
    return published_filename, True, out_spec


def normalize_rfc2822(date_str: str | None, fallback_iso_date: str | None = None) -> tuple[str, datetime]:
    if date_str:
        dt = email.utils.parsedate_to_datetime(date_str.strip())
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PACIFIC_STD_TZ)
        return email.utils.format_datetime(dt), dt
    if fallback_iso_date:
        d = datetime.strptime(fallback_iso_date, "%Y-%m-%d").replace(
            hour=7, minute=30, second=0, tzinfo=PACIFIC_STD_TZ
        )
        return email.utils.format_datetime(d), d
    now = datetime.now(timezone.utc)
    return email.utils.format_datetime(now), now


def format_duration_display(seconds: int) -> str:
    h, rem = divmod(max(0, int(seconds)), 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


def text_to_html_paragraphs(text: str) -> str:
    blocks = re.split(r"\n\s*\n", text.strip())
    html_blocks = []
    for block in blocks:
        lines = [html.escape(line.strip()) for line in block.splitlines() if line.strip()]
        if lines:
            html_blocks.append(f"<p>{'<br/>'.join(lines)}</p>")
    return "\n".join(html_blocks)


def safe_cdata(content: str) -> str:
    return "<![CDATA[" + content.replace("]]>", "]]]]><![CDATA[>") + "]]>"


def url_join_segment(base_url: str, folder: str, filename: str) -> str:
    return f"{base_url.rstrip('/')}/{folder}/{urllib.parse.quote(filename, safe='')}"


def strip_last_build_date(xml_text: str) -> str:
    return LAST_BUILD_DATE_RE.sub("<lastBuildDate>__IGNORED__</lastBuildDate>", xml_text)


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"show": {}, "episodes": {}}
    with state_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("show", {})
    data.setdefault("episodes", {})
    return data


def find_file_by_name(items: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    target = name.lower()
    for item in items:
        if (
            item.get("mimeType") != "application/vnd.google-apps.folder"
            and item.get("name", "").lower() == target
        ):
            return item
    return None


def find_episode_audio(
    items: list[dict[str, Any]], preferred_name: str | None, date_str: str
) -> dict[str, Any] | None:
    def _is_candidate_file(item: dict[str, Any]) -> bool:
        return item.get("mimeType") != "application/vnd.google-apps.folder"

    def _is_archive(item: dict[str, Any]) -> bool:
        return bool(ARCHIVE_AUDIO_RE.search(item.get("name", "")))

    # 1. Exact/case-insensitive match on preferred filename (unless archived)
    if preferred_name:
        match = find_file_by_name(items, preferred_name)
        if match and not _is_archive(match):
            return match

    # 2. Conventional source filenames (.m4a preferred over .mp3)
    for fallback_name in (
        f"Frontier_Signal_{date_str}.m4a",
        f"Frontier_Signal_{date_str}.mp3",
    ):
        match = find_file_by_name(items, fallback_name)
        if match and not _is_archive(match):
            return match

    # 3. Single non-archived, non-transcoded audio file
    raw_candidates = [
        item
        for item in items
        if _is_candidate_file(item)
        and Path(item.get("name", "")).suffix.lower() in AUDIO_EXTENSIONS
        and not _is_archive(item)
        and not TRANSCODED_MP3_RE.search(item.get("name", ""))
    ]
    if len(raw_candidates) == 1:
        return raw_candidates[0]

    # 4. Fallback to already-transcoded MP3 (e.g. Ep 3 where original was archived)
    fallback_128k = find_file_by_name(items, f"Frontier_Signal_{date_str}_128k.mp3")
    if fallback_128k and not _is_archive(fallback_128k):
        return fallback_128k
    transcoded_candidates = [
        item
        for item in items
        if _is_candidate_file(item)
        and TRANSCODED_MP3_RE.search(item.get("name", ""))
        and not _is_archive(item)
    ]
    if len(transcoded_candidates) == 1:
        return transcoded_candidates[0]

    return None


find_episode_mp3 = find_episode_audio


def resolve_duration(
    mp3_path: Path,
    meta_duration: Any,
    label: str,
    measured_override: float | None = None,
) -> int:
    measured = (
        measured_override
        if measured_override is not None
        else compute_mp3_duration_seconds(mp3_path)
    )
    measured_int = round(measured) if measured > 0 else 0
    meta_int = 0
    if meta_duration is not None:
        try:
            meta_int = round(float(meta_duration))
        except (TypeError, ValueError):
            meta_int = 0
    if measured_int > 0 and meta_int > 0 and abs(measured_int - meta_int) > 5:
        log(
            f"WARNING: Duration mismatch for {label}: measured={measured:.2f}s "
            f"vs metadata={meta_int}s"
        )
    if measured_int > 0:
        return measured_int
    if meta_int > 0:
        return meta_int
    raise RuntimeError(f"Unable to determine duration for {label}")


def build_rss_xml(
    base_url: str,
    show_meta: dict[str, Any],
    cover_filename: str,
    items: list[dict[str, Any]],
    build_dt: datetime,
) -> str:
    base_url = base_url.rstrip("/")
    feed_url = f"{base_url}/feed.xml"
    site_url = f"{base_url}/"
    cover_url = url_join_segment(base_url, "assets", cover_filename)

    show_title = str(show_meta["show_title"])
    subtitle = str(show_meta.get("subtitle", "")).strip()
    description = str(show_meta["description"]).strip()
    author = str(show_meta.get("author", show_title)).strip()
    owner_email = str(show_meta.get("owner_email", "")).strip()
    language = str(show_meta.get("language", "en-us")).strip()
    category = str(show_meta.get("category", "Science")).strip()
    subcategory = str(show_meta.get("subcategory", "")).strip()
    explicit = "true" if bool(show_meta.get("explicit", False)) else "false"

    sorted_items = sorted(
        items,
        key=lambda x: (x["pub_dt"], int(x.get("episode_number") or 0)),
        reverse=True,
    )
    channel_pub_date = (
        sorted_items[0]["pub_date_rfc2822"]
        if sorted_items
        else email.utils.format_datetime(build_dt)
    )
    last_build_date = email.utils.format_datetime(build_dt)
    copyright_year = sorted_items[0]["pub_dt"].year if sorted_items else build_dt.year

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        (
            '<rss version="2.0" '
            'xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" '
            'xmlns:content="http://purl.org/rss/1.0/modules/content/" '
            'xmlns:atom="http://www.w3.org/2005/Atom">'
        ),
        "  <channel>",
        f"    <title>{xml_escape(show_title)}</title>",
        f"    <link>{xml_escape(site_url)}</link>",
        f"    <language>{xml_escape(language)}</language>",
        f"    <copyright>{xml_escape(f'© {copyright_year} {show_title}')}</copyright>",
        f"    <description>{xml_escape(description)}</description>",
        (
            f'    <atom:link href={quoteattr(feed_url)} '
            'rel="self" type="application/rss+xml"/>'
        ),
        f"    <pubDate>{xml_escape(channel_pub_date)}</pubDate>",
        f"    <lastBuildDate>{xml_escape(last_build_date)}</lastBuildDate>",
        "    <generator>Frontier Signal Drive-to-RSS Publisher</generator>",
        "    <itunes:type>episodic</itunes:type>",
        f"    <itunes:author>{xml_escape(author)}</itunes:author>",
    ]
    if subtitle:
        lines.append(f"    <itunes:subtitle>{xml_escape(subtitle)}</itunes:subtitle>")
    lines.extend(
        [
            f"    <itunes:summary>{xml_escape(description)}</itunes:summary>",
            f"    <itunes:explicit>{explicit}</itunes:explicit>",
            "    <itunes:owner>",
            f"      <itunes:name>{xml_escape(author)}</itunes:name>",
            f"      <itunes:email>{xml_escape(owner_email)}</itunes:email>",
            "    </itunes:owner>",
            f"    <itunes:image href={quoteattr(cover_url)}/>",
            "    <image>",
            f"      <url>{xml_escape(cover_url)}</url>",
            f"      <title>{xml_escape(show_title)}</title>",
            f"      <link>{xml_escape(site_url)}</link>",
            "    </image>",
        ]
    )
    if subcategory:
        lines.extend(
            [
                f"    <itunes:category text={quoteattr(category)}>",
                f"      <itunes:category text={quoteattr(subcategory)}/>",
                "    </itunes:category>",
            ]
        )
    else:
        lines.append(f"    <itunes:category text={quoteattr(category)}/>")

    for item in sorted_items:
        ep_type = str(item.get("episode_type", "full")).lower()
        ep_num = item.get("episode_number")
        item_title = str(item["title"])
        item_desc = str(item["description"]).strip()
        item_html = text_to_html_paragraphs(item_desc)
        item_anchor = "trailer" if ep_type == "trailer" else f"episode-{ep_num}"
        item_link = f"{base_url}/#{item_anchor}"
        item_guid = str(item["guid"])
        item_pub_date = str(item["pub_date_rfc2822"])
        audio_url = url_join_segment(base_url, "audio", item["audio_filename"])
        audio_bytes = int(item["audio_bytes"])
        duration_sec = int(item["duration_seconds"])
        item_explicit = "true" if bool(item.get("explicit", False)) else "false"

        lines.extend(
            [
                "    <item>",
                f"      <title>{xml_escape(item_title)}</title>",
                f"      <itunes:title>{xml_escape(item_title)}</itunes:title>",
                f"      <link>{xml_escape(item_link)}</link>",
                f'      <guid isPermaLink="false">{xml_escape(item_guid)}</guid>',
                f"      <pubDate>{xml_escape(item_pub_date)}</pubDate>",
                f"      <description>{xml_escape(item_desc)}</description>",
                f"      <content:encoded>{safe_cdata(item_html)}</content:encoded>",
                (
                    f"      <enclosure url={quoteattr(audio_url)} "
                    f'length="{audio_bytes}" type="audio/mpeg"/>'
                ),
                f"      <itunes:author>{xml_escape(author)}</itunes:author>",
                f"      <itunes:summary>{xml_escape(item_desc)}</itunes:summary>",
                f"      <itunes:duration>{duration_sec}</itunes:duration>",
                f"      <itunes:explicit>{item_explicit}</itunes:explicit>",
                f"      <itunes:episodeType>{xml_escape(ep_type)}</itunes:episodeType>",
                f"      <itunes:image href={quoteattr(cover_url)}/>",
            ]
        )
        if ep_type != "trailer" and isinstance(ep_num, int) and ep_num > 0:
            lines.append(f"      <itunes:episode>{ep_num}</itunes:episode>")
        lines.append("    </item>")

    lines.extend(["  </channel>", "</rss>", ""])
    xml_text = "\n".join(lines)
    # Guarantee strict XML well-formedness before writing to disk
    ET.fromstring(xml_text.encode("utf-8"))
    return xml_text


def build_index_html(
    base_url: str,
    show_meta: dict[str, Any],
    cover_filename: str,
    items: list[dict[str, Any]],
) -> str:
    base_url = base_url.rstrip("/")
    feed_url = f"{base_url}/feed.xml"
    cover_url = f"assets/{urllib.parse.quote(cover_filename, safe='')}"
    show_title = html.escape(str(show_meta["show_title"]))
    subtitle = html.escape(str(show_meta.get("subtitle", "")))
    description = html.escape(str(show_meta["description"]))
    author = html.escape(str(show_meta.get("author", show_meta["show_title"])))

    sorted_items = sorted(
        items,
        key=lambda x: (x["pub_dt"], int(x.get("episode_number") or 0)),
        reverse=True,
    )

    cards = []
    for item in sorted_items:
        ep_type = str(item.get("episode_type", "full")).lower()
        ep_num = item.get("episode_number")
        anchor = "trailer" if ep_type == "trailer" else f"episode-{ep_num}"
        badge = "Trailer" if ep_type == "trailer" else f"Episode {ep_num}"
        date_label = item["pub_dt"].strftime("%b %d, %Y")
        dur_label = format_duration_display(int(item["duration_seconds"]))
        size_mb = int(item["audio_bytes"]) / (1024 * 1024)
        audio_src = f"audio/{urllib.parse.quote(item['audio_filename'], safe='')}"
        title_html = html.escape(str(item["title"]))
        desc_html = text_to_html_paragraphs(str(item["description"]))
        cards.append(
            f"""      <article class="episode" id="{anchor}">
        <div class="meta-row">
          <span class="badge">{html.escape(badge)}</span>
          <span class="meta">{html.escape(date_label)} &middot; {html.escape(dur_label)} &middot; {size_mb:.1f} MB</span>
        </div>
        <h2>{title_html}</h2>
        <audio controls preload="none" src="{html.escape(audio_src)}"></audio>
        <div class="desc">
          {desc_html}
        </div>
      </article>"""
        )

    episodes_html = "\n".join(cards)
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{show_title} — Podcast</title>
  <link rel="alternate" type="application/rss+xml" title="{show_title}" href="feed.xml">
  <style>
    :root {{
      --bg: #0b1020;
      --card: #121a30;
      --border: #243154;
      --text: #e8eefc;
      --muted: #9eb0d4;
      --accent: #5cb3ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.55;
    }}
    .wrap {{
      max-width: 820px;
      margin: 0 auto;
      padding: 2.5rem 1.25rem 4rem;
    }}
    header {{
      display: flex;
      gap: 1.5rem;
      align-items: center;
      margin-bottom: 2.5rem;
      flex-wrap: wrap;
    }}
    .cover {{
      width: 168px;
      height: 168px;
      border-radius: 14px;
      object-fit: cover;
      border: 1px solid var(--border);
      flex-shrink: 0;
    }}
    .hero-text {{
      flex: 1;
      min-width: 240px;
    }}
    h1 {{
      margin: 0 0 0.3rem;
      font-size: 2rem;
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      color: var(--accent);
      margin: 0 0 0.65rem;
      font-weight: 500;
    }}
    .show-desc {{
      color: var(--muted);
      margin: 0 0 1rem;
      font-size: 0.95rem;
    }}
    .rss-link {{
      display: inline-block;
      background: var(--accent);
      color: #081121;
      text-decoration: none;
      font-weight: 600;
      padding: 0.5rem 0.95rem;
      border-radius: 8px;
      font-size: 0.9rem;
    }}
    .rss-url {{
      display: block;
      margin-top: 0.55rem;
      color: var(--muted);
      font-size: 0.8rem;
      word-break: break-all;
    }}
    .episode {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 1.25rem 1.4rem;
      margin-bottom: 1.15rem;
    }}
    .meta-row {{
      display: flex;
      align-items: center;
      gap: 0.65rem;
      flex-wrap: wrap;
      margin-bottom: 0.4rem;
    }}
    .badge {{
      background: rgba(92, 179, 255, 0.16);
      color: var(--accent);
      padding: 0.15rem 0.55rem;
      border-radius: 999px;
      font-size: 0.78rem;
      font-weight: 600;
    }}
    .meta {{
      color: var(--muted);
      font-size: 0.84rem;
    }}
    h2 {{
      margin: 0 0 0.8rem;
      font-size: 1.2rem;
      line-height: 1.3;
    }}
    audio {{
      width: 100%;
      margin-bottom: 0.85rem;
    }}
    .desc p {{
      margin: 0 0 0.7rem;
      color: var(--muted);
      font-size: 0.92rem;
    }}
    .desc p:last-child {{ margin-bottom: 0; }}
    footer {{
      margin-top: 2rem;
      color: var(--muted);
      font-size: 0.82rem;
      text-align: center;
    }}
  </style>
</head>
<body>
  <main class="wrap">
    <header>
      <img class="cover" src="{html.escape(cover_url)}" alt="{show_title} cover art">
      <div class="hero-text">
        <h1>{show_title}</h1>
        <p class="subtitle">{subtitle}</p>
        <p class="show-desc">{description}</p>
        <a class="rss-link" href="feed.xml">Subscribe via RSS</a>
        <code class="rss-url">{html.escape(feed_url)}</code>
      </div>
    </header>
    <section aria-label="Episodes">
{episodes_html}
    </section>
    <footer>Hosted by {author} &middot; Automated Drive-to-RSS feed</footer>
  </main>
</body>
</html>
"""


def sync_git_pull(site_dir: Path) -> None:
    if not (site_dir / ".git").exists():
        return
    res = run_cmd(["git", "pull", "--ff-only", "origin", "gh-pages"], cwd=site_dir, check=False)
    if res.returncode != 0:
        log(f"WARNING: git pull on {site_dir} returned {res.returncode}: {res.stderr.strip()}")


def write_text_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)


def run_youtube_shorts_sync(drive_folder_id: str, dry_run: bool) -> dict[str, Any]:
    shorts_script = Path(__file__).resolve().parent / "upload_shorts.py"
    if not shorts_script.exists():
        return {"status": "skipped_missing_script"}
    if not dry_run and not os.environ.get("YOUTUBE_FRONTIER_SIGNAL_REFRESH_TOKEN", "").strip():
        log("Skipping YouTube Shorts upload (YOUTUBE_FRONTIER_SIGNAL_REFRESH_TOKEN not set).")
        return {"status": "skipped_missing_token"}

    cmd = [
        sys.executable,
        str(shorts_script),
        "--drive-folder-id",
        drive_folder_id,
        "--json-summary",
    ]
    if dry_run:
        cmd.append("--dry-run")

    res = subprocess.run(cmd, text=True, capture_output=True, check=False)
    if res.stderr.strip():
        for line in res.stderr.strip().splitlines():
            log(f"[shorts] {line}")

    stdout = res.stdout.strip()
    if stdout:
        try:
            parsed = json.loads(stdout)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass

    return {
        "status": "failed",
        "returncode": res.returncode,
        "stderr": res.stderr.strip()[:500],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Sync Frontier Signal from Google Drive to RSS.")
    parser.add_argument("--drive-folder-id", default=DEFAULT_DRIVE_FOLDER_ID)
    parser.add_argument(
        "--site-dir",
        type=Path,
        default=Path(__file__).resolve().parent / ".site",
    )
    parser.add_argument("--base-url", default=DEFAULT_BASE_URL)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--no-push", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--skip-shorts", action="store_true")
    parser.add_argument("--json-summary", action="store_true")
    args = parser.parse_args()

    site_dir: Path = args.site_dir.resolve()
    assets_dir = site_dir / "assets"
    audio_dir = site_dir / "audio"
    state_path = site_dir / "published_state.json"
    feed_path = site_dir / "feed.xml"
    index_path = site_dir / "index.html"
    nojekyll_path = site_dir / ".nojekyll"

    if not args.dry_run and not args.no_push:
        sync_git_pull(site_dir)

    old_state = load_state(state_path)
    is_initial_publish = not bool(old_state.get("show")) and not bool(old_state.get("episodes"))

    new_state: dict[str, Any] = {
        "drive_folder_id": args.drive_folder_id,
        "base_url": args.base_url.rstrip("/"),
        "show": dict(old_state.get("show", {})),
        "episodes": dict(old_state.get("episodes", {})),
    }

    changes: list[str] = []
    published_episodes_summary: list[dict[str, Any]] = []
    media_downloaded = False

    # 1. Inspect root Drive folder
    root_items = drive_ls(args.drive_folder_id)
    show_folder = next(
        (
            item
            for item in root_items
            if item.get("mimeType") == "application/vnd.google-apps.folder"
            and item.get("name", "").strip().lower() == DEFAULT_SHOW_ASSETS_NAME.lower()
        ),
        None,
    )
    if show_folder is None:
        raise RuntimeError(f'Could not find "{DEFAULT_SHOW_ASSETS_NAME}" subfolder in {args.drive_folder_id}')

    # 2. Sync Show Assets
    show_items = drive_ls(show_folder["id"])
    show_meta_file = find_file_by_name(show_items, "show_metadata.json")
    if show_meta_file is None:
        raise RuntimeError("show_metadata.json missing inside Show Assets")

    prev_show = old_state.get("show", {})
    show_meta_changed = (
        args.force
        or prev_show.get("metadata_id") != show_meta_file["id"]
        or prev_show.get("metadata_modified") != show_meta_file.get("modifiedTime")
        or not isinstance(prev_show.get("metadata"), dict)
    )
    if show_meta_changed:
        log("Reading updated show_metadata.json from Drive...")
        show_meta = drive_read_json(show_meta_file["id"])
        changes.append("show_metadata.json")
    else:
        show_meta = prev_show["metadata"]

    cover_filename = str(show_meta.get("cover_art_filename") or "Frontier_Signal_Thumbnail.jpg")
    cover_file = find_file_by_name(show_items, cover_filename)
    if cover_file is None:
        raise RuntimeError(f"Cover art {cover_filename} missing inside Show Assets")

    cover_local = assets_dir / cover_filename
    cover_changed = (
        args.force
        or prev_show.get("cover_id") != cover_file["id"]
        or prev_show.get("cover_modified") != cover_file.get("modifiedTime")
        or prev_show.get("cover_filename") != cover_filename
        or not cover_local.exists()
    )
    if cover_changed:
        if args.dry_run:
            log(f"[dry-run] Would download cover art {cover_filename}")
        else:
            log(f"Downloading cover art {cover_filename}...")
            drive_download_atomic(cover_file["id"], cover_local)
            media_downloaded = True
        changes.append(f"cover:{cover_filename}")

    trailer_meta = show_meta.get("trailer") or {}
    source_trailer_filename = str(
        trailer_meta.get("audio_filename") or "Frontier_Signal_Trailer.mp3"
    )
    trailer_file = find_file_by_name(show_items, source_trailer_filename)
    if trailer_file is None:
        raise RuntimeError(f"Trailer MP3 {source_trailer_filename} missing inside Show Assets")

    prev_source_trailer = prev_show.get("source_trailer_filename") or prev_show.get("trailer_filename")
    prev_trailer_published = prev_show.get("trailer_filename") or source_trailer_filename
    prev_trailer_local = audio_dir / prev_trailer_published
    prev_trailer_spec = prev_show.get("trailer_spec") if isinstance(prev_show.get("trailer_spec"), dict) else None
    trailer_spec_needs_upgrade = False
    if prev_trailer_local.exists():
        if prev_trailer_spec is None:
            prev_trailer_spec = inspect_mp3_spec(prev_trailer_local)
        trailer_spec_needs_upgrade = not bool(prev_trailer_spec.get("spotify_compliant"))

    trailer_changed = (
        args.force
        or prev_show.get("trailer_id") != trailer_file["id"]
        or prev_show.get("trailer_modified") != trailer_file.get("modifiedTime")
        or prev_source_trailer != source_trailer_filename
        or not prev_trailer_local.exists()
        or trailer_spec_needs_upgrade
    )
    trailer_transcoded = bool(prev_show.get("trailer_transcoded", False))
    trailer_spec: dict[str, Any] = dict(prev_trailer_spec or {})

    if trailer_changed:
        if args.dry_run:
            log(f"[dry-run] Would download/normalize trailer {source_trailer_filename}")
            trailer_filename = prev_trailer_published
            trailer_bytes = int(trailer_file.get("size") or prev_show.get("trailer_bytes") or 0)
            trailer_duration = int(trailer_meta.get("duration_seconds") or prev_show.get("trailer_duration") or 0)
        else:
            log(f"Downloading trailer {source_trailer_filename}...")
            raw_trailer_tmp = audio_dir / f".raw_{source_trailer_filename}.tmp"
            try:
                drive_download_atomic(trailer_file["id"], raw_trailer_tmp)
                trailer_filename, trailer_transcoded, trailer_spec = ensure_spotify_compliant_mp3(
                    raw_trailer_tmp, audio_dir, source_trailer_filename
                )
            finally:
                if raw_trailer_tmp.exists():
                    raw_trailer_tmp.unlink()
            if prev_trailer_published != trailer_filename and prev_trailer_local.exists():
                prev_trailer_local.unlink()
                log(f"  Removed superseded trailer audio {prev_trailer_published}")
            trailer_local = audio_dir / trailer_filename
            trailer_bytes = trailer_local.stat().st_size
            trailer_duration = resolve_duration(
                trailer_local,
                trailer_meta.get("duration_seconds"),
                trailer_filename,
                measured_override=float(trailer_spec["duration_seconds"]),
            )
            media_downloaded = True
        changes.append(f"trailer:{source_trailer_filename}")
    else:
        trailer_filename = prev_trailer_published
        trailer_local = audio_dir / trailer_filename
        trailer_bytes = trailer_local.stat().st_size
        trailer_duration = int(prev_show.get("trailer_duration") or 0) or resolve_duration(
            trailer_local, trailer_meta.get("duration_seconds"), trailer_filename
        )

    trailer_guid = str(prev_show.get("trailer_guid") or "frontier-signal:trailer")
    new_state["show"] = {
        "folder_id": show_folder["id"],
        "metadata_id": show_meta_file["id"],
        "metadata_modified": show_meta_file.get("modifiedTime"),
        "metadata": show_meta,
        "cover_id": cover_file["id"],
        "cover_modified": cover_file.get("modifiedTime"),
        "cover_filename": cover_filename,
        "cover_bytes": (
            cover_local.stat().st_size
            if cover_local.exists()
            else int(cover_file.get("size") or 0)
        ),
        "trailer_id": trailer_file["id"],
        "trailer_modified": trailer_file.get("modifiedTime"),
        "source_trailer_filename": source_trailer_filename,
        "trailer_filename": trailer_filename,
        "trailer_transcoded": trailer_transcoded,
        "trailer_spec": trailer_spec,
        "trailer_bytes": trailer_bytes,
        "trailer_duration": trailer_duration,
        "trailer_guid": trailer_guid,
    }

    trailer_pub_rfc, trailer_pub_dt = normalize_rfc2822(
        trailer_meta.get("pub_date_rfc2822"), "2026-12-19"
    )
    feed_items: list[dict[str, Any]] = [
        {
            "episode_number": 0,
            "episode_type": str(trailer_meta.get("episode_type") or "trailer").lower(),
            "title": str(trailer_meta.get("title") or f"{show_meta['show_title']} — Trailer"),
            "description": str(trailer_meta.get("description") or show_meta["description"]),
            "audio_filename": trailer_filename,
            "audio_bytes": trailer_bytes,
            "duration_seconds": trailer_duration,
            "explicit": bool(trailer_meta.get("explicit", show_meta.get("explicit", False))),
            "pub_date_rfc2822": trailer_pub_rfc,
            "pub_dt": trailer_pub_dt,
            "guid": trailer_guid,
        }
    ]

    # 3. Discover and sync Episode subfolders
    episode_folders: list[tuple[int, str, dict[str, Any]]] = []
    for item in root_items:
        if item.get("mimeType") != "application/vnd.google-apps.folder":
            continue
        m = EPISODE_FOLDER_RE.match(item.get("name", "").strip())
        if not m:
            continue
        ep_num = int(m.group(1))
        date_str = m.group(2)
        episode_folders.append((ep_num, date_str, item))

    episode_folders.sort(key=lambda x: (x[0], x[1]))
    new_episode_labels: list[str] = []
    updated_episode_labels: list[str] = []

    for ep_num, date_str, folder in episode_folders:
        ep_key = f"{ep_num}:{date_str}"
        ep_items = drive_ls(folder["id"])
        meta_file = find_file_by_name(ep_items, "metadata.json")
        if meta_file is None:
            log(f"WARNING: Skipping {folder['name']} (metadata.json not found yet)")
            continue

        prev_ep = old_state.get("episodes", {}).get(ep_key, {})
        is_new_ep = ep_key not in old_state.get("episodes", {})
        meta_changed = (
            args.force
            or is_new_ep
            or prev_ep.get("metadata_id") != meta_file["id"]
            or prev_ep.get("metadata_modified") != meta_file.get("modifiedTime")
            or not isinstance(prev_ep.get("metadata"), dict)
        )
        if meta_changed:
            log(f"Reading metadata.json for {folder['name']}...")
            ep_meta = drive_read_json(meta_file["id"])
        else:
            ep_meta = prev_ep["metadata"]

        norm_meta = normalize_episode_metadata(ep_meta, ep_num, date_str)
        audio_file = find_episode_audio(ep_items, norm_meta["audio_filename"], date_str)
        if audio_file is None:
            log(f"WARNING: Skipping {folder['name']} (audio file not found yet)")
            continue
        source_audio_filename = str(audio_file["name"])

        prev_source_filename = prev_ep.get("source_audio_filename") or prev_ep.get("audio_filename")
        prev_published_filename = prev_ep.get("audio_filename") or source_audio_filename
        prev_local = audio_dir / prev_published_filename
        prev_spec = prev_ep.get("audio_spec") if isinstance(prev_ep.get("audio_spec"), dict) else None
        spec_needs_upgrade = False
        if prev_local.exists():
            if prev_spec is None:
                prev_spec = inspect_mp3_spec(prev_local)
            spec_needs_upgrade = not bool(prev_spec.get("spotify_compliant"))

        audio_changed = (
            args.force
            or is_new_ep
            or prev_ep.get("audio_id") != audio_file["id"]
            or prev_ep.get("audio_modified") != audio_file.get("modifiedTime")
            or prev_source_filename != source_audio_filename
            or not prev_local.exists()
            or spec_needs_upgrade
        )
        was_transcoded = bool(prev_ep.get("transcoded", False))
        audio_spec: dict[str, Any] = dict(prev_spec or {})

        if audio_changed:
            if args.dry_run:
                log(f"[dry-run] Would download/normalize {source_audio_filename} for {folder['name']}")
                audio_filename = prev_published_filename
                audio_bytes = int(audio_file.get("size") or prev_ep.get("audio_bytes") or 0)
                duration_sec = int(norm_meta["duration_seconds"] or prev_ep.get("duration_seconds") or 0)
            else:
                log(f"Downloading {source_audio_filename} for {folder['name']}...")
                raw_tmp = audio_dir / f".raw_{source_audio_filename}.tmp"
                try:
                    drive_download_atomic(audio_file["id"], raw_tmp)
                    audio_filename, was_transcoded, audio_spec = ensure_spotify_compliant_mp3(
                        raw_tmp, audio_dir, source_audio_filename
                    )
                finally:
                    if raw_tmp.exists():
                        raw_tmp.unlink()
                if prev_published_filename != audio_filename and prev_local.exists():
                    prev_local.unlink()
                    log(f"  Removed superseded episode audio {prev_published_filename}")
                audio_local = audio_dir / audio_filename
                audio_bytes = audio_local.stat().st_size
                duration_sec = resolve_duration(
                    audio_local,
                    norm_meta["duration_seconds"],
                    audio_filename,
                    measured_override=float(audio_spec["duration_seconds"]),
                )
                media_downloaded = True
        else:
            audio_filename = prev_published_filename
            audio_local = audio_dir / audio_filename
            audio_bytes = audio_local.stat().st_size
            duration_sec = int(prev_ep.get("duration_seconds") or 0) or resolve_duration(
                audio_local, norm_meta["duration_seconds"], audio_filename
            )

        resolved_ep_num = int(norm_meta["episode_number"])
        guid = str(prev_ep.get("guid") or f"frontier-signal:episode:{resolved_ep_num}:{date_str}")
        pub_rfc, pub_dt = normalize_rfc2822(norm_meta["pub_date_rfc2822"], date_str)
        ep_type = str(norm_meta["episode_type"] or "full").lower()
        ep_title = str(norm_meta["title"])
        ep_desc = str(norm_meta["description"])
        ep_explicit = bool(ep_meta.get("explicit", show_meta.get("explicit", False)))

        if is_new_ep:
            new_episode_labels.append(f"Episode {resolved_ep_num} ({date_str})")
            changes.append(f"new:episode-{resolved_ep_num}:{date_str}")
        elif meta_changed or audio_changed:
            updated_episode_labels.append(f"Episode {resolved_ep_num} ({date_str})")
            changes.append(f"update:episode-{resolved_ep_num}:{date_str}")

        new_state["episodes"][ep_key] = {
            "folder_id": folder["id"],
            "folder_name": folder["name"],
            "episode_number": resolved_ep_num,
            "date": date_str,
            "metadata_id": meta_file["id"],
            "metadata_modified": meta_file.get("modifiedTime"),
            "metadata": ep_meta,
            "audio_id": audio_file["id"],
            "audio_modified": audio_file.get("modifiedTime"),
            "source_audio_filename": source_audio_filename,
            "audio_filename": audio_filename,
            "transcoded": was_transcoded,
            "audio_spec": audio_spec,
            "audio_bytes": audio_bytes,
            "duration_seconds": duration_sec,
            "guid": guid,
        }

        ep_record = {
            "episode_number": resolved_ep_num,
            "date": date_str,
            "episode_type": ep_type,
            "title": ep_title,
            "description": ep_desc,
            "audio_filename": audio_filename,
            "audio_bytes": audio_bytes,
            "duration_seconds": duration_sec,
            "explicit": ep_explicit,
            "pub_date_rfc2822": pub_rfc,
            "pub_dt": pub_dt,
            "guid": guid,
        }
        feed_items.append(ep_record)
        published_episodes_summary.append(
            {
                "episode_number": resolved_ep_num,
                "date": date_str,
                "title": ep_title,
                "source_audio_filename": source_audio_filename,
                "audio_filename": audio_filename,
                "transcoded": was_transcoded,
                "audio_spec": audio_spec,
                "audio_bytes": audio_bytes,
                "duration_seconds": duration_sec,
                "guid": guid,
                "is_new": is_new_ep,
            }
        )

    # 4. Render RSS XML and index.html
    build_dt = datetime.now(timezone.utc)
    rss_xml = build_rss_xml(args.base_url, show_meta, cover_filename, feed_items, build_dt)
    index_html = build_index_html(args.base_url, show_meta, cover_filename, feed_items)
    state_json = json.dumps(new_state, indent=2, ensure_ascii=False, sort_keys=True) + "\n"

    existing_feed = feed_path.read_text(encoding="utf-8") if feed_path.exists() else None
    existing_index = index_path.read_text(encoding="utf-8") if index_path.exists() else None
    existing_state = state_path.read_text(encoding="utf-8") if state_path.exists() else None

    feed_semantic_changed = (
        existing_feed is None
        or strip_last_build_date(existing_feed) != strip_last_build_date(rss_xml)
    )
    index_changed = existing_index != index_html
    state_changed = existing_state != state_json
    nojekyll_missing = not nojekyll_path.exists()

    dirty_git = False
    if not args.dry_run and (site_dir / ".git").exists():
        st = run_cmd(["git", "status", "--porcelain"], cwd=site_dir)
        dirty_git = bool(st.stdout.strip())

    has_changes = any(
        [
            media_downloaded,
            feed_semantic_changed,
            index_changed,
            state_changed,
            nojekyll_missing,
            dirty_git,
            bool(changes),
        ]
    )

    if args.dry_run:
        shorts_summary = (
            {"status": "skipped_flag"}
            if args.skip_shorts
            else run_youtube_shorts_sync(args.drive_folder_id, dry_run=True)
        )
        rss_status = "changes_pending" if has_changes else "up_to_date"
        combined_status = (
            "changes_pending"
            if (has_changes or shorts_summary.get("status") == "changes_pending")
            else "up_to_date"
        )
        summary = {
            "status": combined_status,
            "rss_status": rss_status,
            "feed_url": f"{args.base_url.rstrip('/')}/feed.xml",
            "changes": changes,
            "new_episodes": [e for e in published_episodes_summary if e["is_new"]],
            "total_episodes": len(published_episodes_summary),
            "pushed": False,
            "youtube_shorts": shorts_summary,
        }
        if args.json_summary:
            print(json.dumps(summary, indent=2))
        else:
            log(f"[dry-run] status={summary['status']} changes={changes}")
        return 0

    if not has_changes:
        shorts_summary = (
            {"status": "skipped_flag"}
            if args.skip_shorts
            else run_youtube_shorts_sync(args.drive_folder_id, dry_run=False)
        )
        combined_status = (
            "shorts_uploaded"
            if shorts_summary.get("status") in ("uploaded", "partial")
            else "up_to_date"
        )
        summary = {
            "status": combined_status,
            "rss_status": "up_to_date",
            "feed_url": f"{args.base_url.rstrip('/')}/feed.xml",
            "changes": [],
            "new_episodes": [],
            "total_episodes": len(published_episodes_summary),
            "pushed": False,
            "youtube_shorts": shorts_summary,
        }
        if args.json_summary:
            print(json.dumps(summary, indent=2))
        else:
            log(
                "Feed is already up to date; no commit created. "
                f"Shorts status={shorts_summary.get('status')}"
            )
        return 0

    # Write site files atomically (only rewrite feed.xml when semantically changed)
    site_dir.mkdir(parents=True, exist_ok=True)
    if nojekyll_missing:
        nojekyll_path.touch()
    if feed_semantic_changed:
        write_text_atomic(feed_path, rss_xml)
    if index_changed:
        write_text_atomic(index_path, index_html)
    if state_changed:
        write_text_atomic(state_path, state_json)

    pushed = False
    commit_sha = None
    if not args.no_push and (site_dir / ".git").exists():
        run_cmd(["git", "add", "-A"], cwd=site_dir)
        staged = run_cmd(["git", "status", "--porcelain"], cwd=site_dir)
        if staged.stdout.strip():
            if is_initial_publish:
                ep_part = ", ".join(
                    f"Episode {e['episode_number']}" for e in published_episodes_summary
                )
                commit_msg = f"Initial publish: Show Assets, {ep_part}" if ep_part else "Initial publish: Show Assets"
            elif new_episode_labels:
                commit_msg = f"Publish {', '.join(new_episode_labels)}"
            elif updated_episode_labels:
                commit_msg = f"Update {', '.join(updated_episode_labels)}"
            else:
                commit_msg = "Update Frontier Signal feed and show assets"
            run_cmd(["git", "commit", "-m", commit_msg], cwd=site_dir)
            run_cmd(["git", "push", "origin", "gh-pages"], cwd=site_dir)
            commit_sha = run_cmd(["git", "rev-parse", "--short", "HEAD"], cwd=site_dir).stdout.strip()
            pushed = True
            log(f"Published commit {commit_sha} to gh-pages: {commit_msg}")

    shorts_summary = (
        {"status": "skipped_flag"}
        if args.skip_shorts
        else run_youtube_shorts_sync(args.drive_folder_id, dry_run=False)
    )
    summary = {
        "status": "published" if pushed else "updated_local",
        "feed_url": f"{args.base_url.rstrip('/')}/feed.xml",
        "changes": changes,
        "new_episodes": [e for e in published_episodes_summary if e["is_new"]],
        "updated_episodes": updated_episode_labels,
        "total_episodes": len(published_episodes_summary),
        "trailer_bytes": trailer_bytes,
        "trailer_duration_seconds": trailer_duration,
        "commit": commit_sha,
        "pushed": pushed,
        "youtube_shorts": shorts_summary,
    }
    if args.json_summary:
        print(json.dumps(summary, indent=2))
    else:
        log(
            f"Sync complete: status={summary['status']}, episodes={summary['total_episodes']}, "
            f"shorts={shorts_summary.get('status')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
