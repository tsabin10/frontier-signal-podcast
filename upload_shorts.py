#!/usr/bin/env python3
"""Automated Google Drive -> YouTube Shorts uploader for Frontier Signal.

Scans "Episode N — YYYY-MM-DD" subfolders inside the Frontier Signals Google
Drive folder, reads shorts_metadata.json, tracks uploaded filenames in a local
state manifest to prevent duplicate uploads, schedules each clip via YouTube
Data API v3 (videos.insert), and verifies scheduled status via videos.list.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

DEFAULT_DRIVE_FOLDER_ID = "1EIrViVu_atkbLTiKD0zXQuBgzKyeDuLs"
DEFAULT_EXPECTED_CHANNEL_NAME = "Frontier Signal"
BLOCKED_CHANNEL_IDS = {"UCf3DUEotWjuUzgcZ9aHNb1Q"}  # Cannabis Science & Cultivation Digest
PACIFIC_TZ = ZoneInfo("America/Los_Angeles")
EPISODE_FOLDER_RE = re.compile(
    r"^Episode\s+(\d+)\s*[—–-]\s*(\d{4}-\d{2}-\d{2})$", re.IGNORECASE
)
TOKEN_URL = "https://oauth2.googleapis.com/token"
CHANNELS_URL = "https://www.googleapis.com/youtube/v3/channels"
VIDEOS_URL = "https://www.googleapis.com/youtube/v3/videos"
UPLOAD_URL = "https://www.googleapis.com/upload/youtube/v3/videos?uploadType=resumable&part=snippet,status"
CHUNK_SIZE = 8 * 1024 * 1024  # 8 MB


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def run_cmd(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, text=True, capture_output=True, check=True)


def drive_ls(folder_id: str) -> list[dict[str, Any]]:
    res = run_cmd(["gdrive", "readonly", "ls", folder_id, "--json"])
    payload = res.stdout.strip()
    if not payload:
        return []
    data = json.loads(payload)
    if not isinstance(data, list):
        raise ValueError(f"Unexpected gdrive ls output for {folder_id}: {type(data)}")
    return data


def drive_download_atomic(file_id: str, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(f".{dest.name}.tmp")
    try:
        if tmp.exists():
            tmp.unlink()
        run_cmd(["gdrive", "readonly", "download", file_id, "--out", str(tmp)])
        if not tmp.exists() or tmp.stat().st_size == 0:
            raise RuntimeError(f"Downloaded Drive file {file_id} is missing or empty")
        os.replace(tmp, dest)
    except Exception:
        if tmp.exists():
            tmp.unlink()
        raise


def drive_read_json(file_id: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="fs_shorts_meta_") as tmp_dir:
        tmp_file = Path(tmp_dir) / "shorts_metadata.json"
        drive_download_atomic(file_id, tmp_file)
        with tmp_file.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            raise ValueError(f"Expected JSON object in Drive file {file_id}")
        return data


def find_file_by_name(items: list[dict[str, Any]], name: str) -> dict[str, Any] | None:
    for item in items:
        if (
            item.get("mimeType") != "application/vnd.google-apps.folder"
            and item.get("name") == name
        ):
            return item
    target = name.lower()
    for item in items:
        if (
            item.get("mimeType") != "application/vnd.google-apps.folder"
            and item.get("name", "").lower() == target
        ):
            return item
    return None


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"channel_id": None, "channel_title": None, "uploaded_by_filename": {}}
    with state_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("channel_id", None)
    data.setdefault("channel_title", None)
    data.setdefault("uploaded_by_filename", {})
    return data


def save_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f".{state_path.name}.tmp")
    content = json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n"
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, state_path)


def sanitize_title(raw_title: str) -> str:
    title = raw_title.strip()
    if len(title) <= 100:
        return title
    return title[:97].rstrip() + "..."


def sanitize_tags(raw_tags: list[Any] | None) -> list[str]:
    if not raw_tags:
        return []
    out: list[str] = []
    total_len = 0
    for tag in raw_tags:
        t = str(tag).strip()
        if not t:
            continue
        cost = len(t) + (2 if " " in t else 0) + (1 if out else 0)
        if total_len + cost > 500:
            break
        out.append(t)
        total_len += cost
    return out


def parse_iso_to_pt(iso_str: str | None, fallback_date: str, slot: int) -> datetime:
    if iso_str:
        normalized = iso_str.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=PACIFIC_TZ)
        return dt.astimezone(PACIFIC_TZ)
    # Default daily slots: 09:00, 13:00, 17:00 America/Los_Angeles
    base_hour = 9 + max(0, slot - 1) * 4
    d = datetime.strptime(fallback_date, "%Y-%m-%d")
    return datetime(d.year, d.month, d.day, min(base_hour, 23), 0, 0, tzinfo=PACIFIC_TZ)


def compute_publish_schedule(
    pending_clips: list[dict[str, Any]],
    now_pt: datetime | None = None,
) -> list[dict[str, Any]]:
    """Assign publishAt ISO timestamps in America/Los_Angeles.

    Keeps future 09:00 / 13:00 / 17:00 PT slots intact when valid; if a slot is
    already in the past (or too close), schedules starting 15 minutes from now
    and spaces subsequent clips at least 4 hours apart.
    """
    anchor = (now_pt or datetime.now(PACIFIC_TZ)).astimezone(PACIFIC_TZ).replace(
        second=0, microsecond=0
    )
    min_lead = anchor + timedelta(minutes=15)
    past_cutoff = anchor + timedelta(minutes=2)

    last_scheduled: datetime | None = None
    scheduled_clips: list[dict[str, Any]] = []

    for clip in pending_clips:
        target = parse_iso_to_pt(
            clip.get("requested_publish_iso"),
            clip["episode_date"],
            int(clip["slot"]),
        )
        if last_scheduled is None:
            scheduled = min_lead if target <= past_cutoff else target
        else:
            min_next = max(min_lead, last_scheduled + timedelta(hours=4))
            scheduled = min_next if (target <= past_cutoff or target < min_next) else target
        last_scheduled = scheduled
        enriched = dict(clip)
        enriched["scheduled_publish_iso"] = scheduled.isoformat()
        scheduled_clips.append(enriched)

    return scheduled_clips


def build_video_payload(clip: dict[str, Any]) -> dict[str, Any]:
    title = sanitize_title(str(clip["youtube_title"]))
    description = str(clip.get("youtube_description") or "")[:5000]
    tags = sanitize_tags(clip.get("youtube_tags"))
    category_id = str(clip.get("category_id") or "28")
    made_for_kids = bool(clip.get("made_for_kids", False))
    return {
        "snippet": {
            "title": title,
            "description": description,
            "tags": tags,
            "categoryId": category_id,
        },
        "status": {
            "privacyStatus": "private",
            "publishAt": clip["scheduled_publish_iso"],
            "selfDeclaredMadeForKids": made_for_kids,
        },
    }


def discover_pending_clips(
    drive_folder_id: str,
    state: dict[str, Any],
    episodes_filter: set[int] | None,
) -> tuple[list[dict[str, Any]], list[str]]:
    uploaded_by_name = state.get("uploaded_by_filename", {})
    uploaded_drive_ids = {
        rec.get("drive_file_id")
        for rec in uploaded_by_name.values()
        if isinstance(rec, dict) and rec.get("drive_file_id")
    }

    root_items = drive_ls(drive_folder_id)
    episode_folders: list[tuple[int, str, dict[str, Any]]] = []
    for item in root_items:
        if item.get("mimeType") != "application/vnd.google-apps.folder":
            continue
        m = EPISODE_FOLDER_RE.match(item.get("name", "").strip())
        if not m:
            continue
        ep_num = int(m.group(1))
        date_str = m.group(2)
        if episodes_filter is not None and ep_num not in episodes_filter:
            continue
        episode_folders.append((ep_num, date_str, item))

    episode_folders.sort(key=lambda x: (x[0], x[1]))
    pending: list[dict[str, Any]] = []
    skipped_already_uploaded: list[str] = []

    for ep_num, date_str, folder in episode_folders:
        ep_items = drive_ls(folder["id"])
        meta_file = find_file_by_name(ep_items, "shorts_metadata.json")
        if meta_file is None:
            log(f"Skipping {folder['name']} (no shorts_metadata.json found)")
            continue

        shorts_meta = drive_read_json(meta_file["id"])
        raw_shorts = shorts_meta.get("shorts")
        if not isinstance(raw_shorts, list) or not raw_shorts:
            log(f"Skipping {folder['name']} (empty or missing 'shorts' array)")
            continue

        resolved_ep_num = int(shorts_meta.get("episode_number") or ep_num)
        resolved_date = str(
            shorts_meta.get("date") or shorts_meta.get("episode_date") or date_str
        )
        sorted_shorts = sorted(
            enumerate(raw_shorts, start=1),
            key=lambda pair: int(
                pair[1].get("slot") or pair[1].get("short_number") or pair[0]
            ),
        )

        for fallback_slot, short in sorted_shorts:
            filename = str(
                short.get("video_filename") or short.get("filename") or ""
            ).strip()
            if not filename:
                log(f"WARNING: Skipping clip without video_filename in {folder['name']}")
                continue

            mp4_file = find_file_by_name(ep_items, filename)
            if mp4_file is None:
                log(f"WARNING: Missing MP4 '{filename}' in {folder['name']}; skipping")
                continue

            drive_file_id = str(mp4_file["id"])
            if filename in uploaded_by_name or drive_file_id in uploaded_drive_ids:
                skipped_already_uploaded.append(filename)
                continue

            slot = int(short.get("slot") or short.get("short_number") or fallback_slot)
            requested_publish_iso = (
                short.get("scheduled_publish_iso")
                or short.get("publish_at_iso")
                or short.get("scheduled_publish_time")
            )
            youtube_tags = short.get("youtube_tags") or short.get("tags") or []
            pending.append(
                {
                    "episode_number": resolved_ep_num,
                    "episode_date": resolved_date,
                    "folder_id": folder["id"],
                    "folder_name": folder["name"],
                    "slot": slot,
                    "video_filename": filename,
                    "drive_file_id": drive_file_id,
                    "file_size_bytes": int(mp4_file.get("size") or 0),
                    "requested_publish_iso": requested_publish_iso,
                    "youtube_title": str(short.get("youtube_title") or ""),
                    "youtube_description": str(short.get("youtube_description") or ""),
                    "youtube_tags": youtube_tags,
                    "category_id": str(short.get("category_id") or "28"),
                    "made_for_kids": bool(short.get("made_for_kids", False)),
                }
            )

    pending.sort(key=lambda c: (c["episode_number"], c["slot"]))
    return pending, skipped_already_uploaded


def safe_http_error_message(exc: urllib.error.HTTPError) -> str:
    try:
        raw = exc.read().decode("utf-8", errors="replace")
    except Exception:
        raw = ""
    raw = raw.strip().replace("\n", " ")
    if len(raw) > 500:
        raw = raw[:500] + "..."
    return f"HTTP {exc.code} {exc.reason}: {raw}" if raw else f"HTTP {exc.code} {exc.reason}"


def get_access_token() -> str:
    client_id = os.environ.get("YOUTUBE_OAUTH_CLIENT_ID", "").strip()
    client_secret = os.environ.get("YOUTUBE_OAUTH_CLIENT_SECRET", "").strip()
    refresh_token = os.environ.get("YOUTUBE_FRONTIER_SIGNAL_REFRESH_TOKEN", "").strip()

    missing = [
        name
        for name, val in (
            ("YOUTUBE_OAUTH_CLIENT_ID", client_id),
            ("YOUTUBE_OAUTH_CLIENT_SECRET", client_secret),
            ("YOUTUBE_FRONTIER_SIGNAL_REFRESH_TOKEN", refresh_token),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            "Missing required environment variable(s): " + ", ".join(missing)
        )

    data = urllib.parse.urlencode(
        {
            "client_id": client_id,
            "client_secret": client_secret,
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
        }
    ).encode("utf-8")
    req = urllib.request.Request(TOKEN_URL, data=data, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"OAuth token refresh failed ({safe_http_error_message(exc)})") from None

    access_token = payload.get("access_token", "")
    if not access_token:
        raise RuntimeError("OAuth token refresh response did not include an access_token")
    return str(access_token)


def verify_channel_identity(
    access_token: str,
    state: dict[str, Any],
    expected_name: str,
    expected_id: str | None,
    allow_any_channel: bool,
) -> tuple[str, str]:
    url = f"{CHANNELS_URL}?part=snippet,status&mine=true"
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {access_token}"})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"channels.list failed ({safe_http_error_message(exc)})") from None

    items = payload.get("items") or []
    if not items:
        raise RuntimeError("Authenticated Google account has no YouTube channel (channels.list returned empty)")

    channel = items[0]
    channel_id = str(channel.get("id") or "")
    channel_title = str(channel.get("snippet", {}).get("title") or "")

    if channel_id in BLOCKED_CHANNEL_IDS:
        raise RuntimeError(
            f"SAFETY BLOCK: Token belongs to blocked channel '{channel_title}' ({channel_id}), "
            "NOT Frontier Signal. Aborting before any upload."
        )

    required_id = expected_id or state.get("channel_id")
    if required_id and channel_id != required_id:
        raise RuntimeError(
            f"Channel ID mismatch: authenticated '{channel_title}' ({channel_id}) != expected ({required_id})"
        )

    if not allow_any_channel and expected_name:
        if expected_name.lower() not in channel_title.lower():
            raise RuntimeError(
                f"Channel name mismatch: authenticated '{channel_title}' ({channel_id}) "
                f"does not contain '{expected_name}'. Aborting before any upload."
            )

    return channel_id, channel_title


def resumable_upload_mp4(
    access_token: str,
    body: dict[str, Any],
    mp4_path: Path,
) -> dict[str, Any]:
    file_size = mp4_path.stat().st_size
    init_bytes = json.dumps(body, ensure_ascii=False).encode("utf-8")
    init_req = urllib.request.Request(
        UPLOAD_URL,
        data=init_bytes,
        method="POST",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json; charset=UTF-8",
            "X-Upload-Content-Length": str(file_size),
            "X-Upload-Content-Type": "video/mp4",
        },
    )
    try:
        with urllib.request.urlopen(init_req, timeout=60) as resp:
            upload_session_url = resp.headers.get("Location")
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"videos.insert init failed ({safe_http_error_message(exc)})") from None

    if not upload_session_url:
        raise RuntimeError("videos.insert init succeeded without a Location header")

    offset = 0
    with mp4_path.open("rb") as f:
        while offset < file_size:
            f.seek(offset)
            chunk = f.read(CHUNK_SIZE)
            if not chunk:
                break
            end = offset + len(chunk) - 1
            headers = {
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "video/mp4",
                "Content-Length": str(len(chunk)),
                "Content-Range": f"bytes {offset}-{end}/{file_size}",
            }
            req = urllib.request.Request(
                upload_session_url, data=chunk, method="PUT", headers=headers
            )
            last_err: Exception | None = None
            for attempt in range(1, 4):
                try:
                    with urllib.request.urlopen(req, timeout=180) as resp:
                        resp_body = resp.read().decode("utf-8")
                        return json.loads(resp_body)
                except urllib.error.HTTPError as exc:
                    if exc.code == 308:
                        range_hdr = exc.headers.get("Range") or ""
                        if range_hdr.startswith("bytes=") and "-" in range_hdr:
                            last_byte = int(range_hdr.split("-", 1)[1])
                            offset = last_byte + 1
                        else:
                            offset = end + 1
                        last_err = None
                        break
                    if 500 <= exc.code < 600 and attempt < 3:
                        last_err = RuntimeError(safe_http_error_message(exc))
                        time.sleep(2 ** attempt)
                        continue
                    raise RuntimeError(
                        f"videos.insert upload failed ({safe_http_error_message(exc)})"
                    ) from None
                except urllib.error.URLError as exc:
                    if attempt < 3:
                        last_err = exc
                        time.sleep(2 ** attempt)
                        continue
                    raise RuntimeError(f"videos.insert network error: {exc}") from None
            if last_err is not None:
                raise RuntimeError(f"videos.insert upload failed after retries: {last_err}")

    raise RuntimeError("videos.insert completed loop without receiving video resource JSON")


def verify_videos(access_token: str, video_ids: list[str]) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for i in range(0, len(video_ids), 50):
        batch = video_ids[i : i + 50]
        params = urllib.parse.urlencode({"part": "snippet,status", "id": ",".join(batch)})
        req = urllib.request.Request(
            f"{VIDEOS_URL}?{params}",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"videos.list failed ({safe_http_error_message(exc)})") from None

        found_map = {str(item.get("id")): item for item in payload.get("items") or []}
        for vid in batch:
            item = found_map.get(vid)
            if not item:
                results.append(
                    {"video_id": vid, "verified": False, "error": "Not returned by videos.list"}
                )
                continue
            snippet = item.get("snippet") or {}
            status = item.get("status") or {}
            privacy = status.get("privacyStatus")
            publish_at = status.get("publishAt")
            made_for_kids = status.get("selfDeclaredMadeForKids")
            category_id = str(snippet.get("categoryId") or "")
            checks = {
                "privacy_private": privacy == "private",
                "publish_at_set": bool(publish_at),
                "not_made_for_kids": made_for_kids is False,
                "category_28": category_id == "28",
            }
            publish_at_pt = None
            if publish_at:
                try:
                    dt = datetime.fromisoformat(str(publish_at).replace("Z", "+00:00"))
                    publish_at_pt = dt.astimezone(PACIFIC_TZ).isoformat()
                except ValueError:
                    publish_at_pt = str(publish_at)
            results.append(
                {
                    "video_id": vid,
                    "title": snippet.get("title"),
                    "privacyStatus": privacy,
                    "publishAt": publish_at,
                    "publishAt_pt": publish_at_pt,
                    "selfDeclaredMadeForKids": made_for_kids,
                    "categoryId": category_id,
                    "uploadStatus": status.get("uploadStatus"),
                    "studio_url": f"https://studio.youtube.com/video/{vid}/edit",
                    "shorts_url": f"https://youtube.com/shorts/{vid}",
                    "checks": checks,
                    "verified": all(checks.values()),
                }
            )
    return results


def parse_episodes_arg(raw: str | None) -> set[int] | None:
    if not raw:
        return None
    out: set[int] = set()
    for part in raw.split(","):
        part = part.strip()
        if part:
            out.add(int(part))
    return out or None


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Upload and schedule Frontier Signal YouTube Shorts from Google Drive."
    )
    parser.add_argument("--drive-folder-id", default=DEFAULT_DRIVE_FOLDER_ID)
    parser.add_argument(
        "--state-file",
        type=Path,
        default=Path(__file__).resolve().parent / "youtube_shorts_state.json",
    )
    parser.add_argument("--episodes", help="Comma-separated episode numbers to include (e.g. 1,2)")
    parser.add_argument("--expected-channel-name", default=DEFAULT_EXPECTED_CHANNEL_NAME)
    parser.add_argument("--expected-channel-id", help="Exact YouTube channel ID required")
    parser.add_argument(
        "--allow-any-channel",
        action="store_true",
        help="Skip channel title substring check (still blocks Cannabis Science channel)",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--verify-only", action="store_true")
    parser.add_argument("--json-summary", action="store_true")
    args = parser.parse_args()

    state_path: Path = args.state_file.resolve()
    state = load_state(state_path)
    episodes_filter = parse_episodes_arg(args.episodes)

    if args.verify_only:
        access_token = get_access_token()
        ch_id, ch_title = verify_channel_identity(
            access_token,
            state,
            args.expected_channel_name,
            args.expected_channel_id,
            args.allow_any_channel,
        )
        uploaded_recs = [
            rec
            for rec in state.get("uploaded_by_filename", {}).values()
            if isinstance(rec, dict)
            and rec.get("video_id")
            and (episodes_filter is None or int(rec.get("episode_number") or 0) in episodes_filter)
        ]
        video_ids = [str(r["video_id"]) for r in uploaded_recs]
        verifications = verify_videos(access_token, video_ids) if video_ids else []
        all_ok = all(v.get("verified") for v in verifications) if verifications else True
        summary = {
            "status": "verified" if all_ok else "verification_failed",
            "channel_id": ch_id,
            "channel_title": ch_title,
            "checked_count": len(verifications),
            "verifications": verifications,
        }
        if args.json_summary:
            print(json.dumps(summary, indent=2))
        else:
            log(f"Verified {len(verifications)} video(s) on '{ch_title}' ({ch_id}); all_ok={all_ok}")
        return 0 if all_ok else 1

    pending_raw, skipped_existing = discover_pending_clips(
        args.drive_folder_id, state, episodes_filter
    )
    pending = compute_publish_schedule(pending_raw)

    if args.dry_run:
        planned = []
        for clip in pending:
            payload = build_video_payload(clip)
            planned.append(
                {
                    "episode_number": clip["episode_number"],
                    "episode_date": clip["episode_date"],
                    "slot": clip["slot"],
                    "video_filename": clip["video_filename"],
                    "drive_file_id": clip["drive_file_id"],
                    "file_size_bytes": clip["file_size_bytes"],
                    "requested_publish_iso": clip.get("requested_publish_iso"),
                    "scheduled_publish_iso": clip["scheduled_publish_iso"],
                    "payload": payload,
                }
            )
        summary = {
            "status": "changes_pending" if planned else "up_to_date",
            "dry_run": True,
            "pending_count": len(planned),
            "skipped_already_uploaded": skipped_existing,
            "planned_uploads": planned,
        }
        if args.json_summary:
            print(json.dumps(summary, indent=2))
        else:
            log(f"[dry-run] {len(planned)} Short(s) pending, {len(skipped_existing)} already uploaded")
        return 0

    if not pending:
        summary = {
            "status": "up_to_date",
            "uploaded_count": 0,
            "skipped_already_uploaded": skipped_existing,
            "uploads": [],
            "verifications": [],
        }
        if args.json_summary:
            print(json.dumps(summary, indent=2))
        else:
            log("No new YouTube Shorts to upload.")
        return 0

    access_token = get_access_token()
    ch_id, ch_title = verify_channel_identity(
        access_token,
        state,
        args.expected_channel_name,
        args.expected_channel_id,
        args.allow_any_channel,
    )
    state["channel_id"] = ch_id
    state["channel_title"] = ch_title
    save_state_atomic(state_path, state)
    log(f"Authenticated YouTube channel: '{ch_title}' ({ch_id})")

    uploaded_records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for clip in pending:
        filename = clip["video_filename"]
        payload = build_video_payload(clip)
        log(
            f"Uploading Ep {clip['episode_number']} Slot {clip['slot']}: {filename} "
            f"(publishAt={clip['scheduled_publish_iso']})..."
        )
        try:
            with tempfile.TemporaryDirectory(prefix="fs_short_dl_") as tmp_dir:
                local_mp4 = Path(tmp_dir) / filename
                drive_download_atomic(clip["drive_file_id"], local_mp4)
                video_resp = resumable_upload_mp4(access_token, payload, local_mp4)
            video_id = str(video_resp.get("id") or "")
            if not video_id:
                raise RuntimeError("Upload succeeded without returning a video ID")
            rec = {
                "video_id": video_id,
                "episode_number": clip["episode_number"],
                "episode_date": clip["episode_date"],
                "slot": clip["slot"],
                "drive_file_id": clip["drive_file_id"],
                "video_filename": filename,
                "youtube_title": payload["snippet"]["title"],
                "scheduled_publish_iso": clip["scheduled_publish_iso"],
                "uploaded_at_utc": datetime.now(timezone.utc).isoformat(),
                "studio_url": f"https://studio.youtube.com/video/{video_id}/edit",
                "shorts_url": f"https://youtube.com/shorts/{video_id}",
            }
            # Persist immediately so a partial run never double-uploads on retry
            state["uploaded_by_filename"][filename] = rec
            save_state_atomic(state_path, state)
            uploaded_records.append(rec)
            log(f"  -> Uploaded video_id={video_id} ({rec['studio_url']})")
        except Exception as exc:
            err_msg = str(exc)
            log(f"  -> ERROR uploading {filename}: {err_msg}")
            errors.append(
                {
                    "episode_number": clip["episode_number"],
                    "slot": clip["slot"],
                    "video_filename": filename,
                    "error": err_msg,
                }
            )
            if "quotaexceeded" in err_msg.lower():
                log("Stopping remaining uploads due to YouTube API quotaExceeded.")
                break

    verifications: list[dict[str, Any]] = []
    if uploaded_records:
        try:
            verifications = verify_videos(
                access_token, [r["video_id"] for r in uploaded_records]
            )
        except Exception as exc:
            log(f"WARNING: Post-upload videos.list verification failed: {exc}")

    status = "uploaded" if uploaded_records and not errors else (
        "partial" if uploaded_records and errors else "failed"
    )
    summary = {
        "status": status,
        "channel_id": ch_id,
        "channel_title": ch_title,
        "uploaded_count": len(uploaded_records),
        "skipped_already_uploaded": skipped_existing,
        "uploads": uploaded_records,
        "verifications": verifications,
        "errors": errors,
    }
    if args.json_summary:
        print(json.dumps(summary, indent=2))
    else:
        log(f"Shorts sync complete: status={status}, uploaded={len(uploaded_records)}, errors={len(errors)}")
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
