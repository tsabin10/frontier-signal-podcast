#!/usr/bin/env python3
"""Option 1 workflow for Frontier Signal: Spotify-hosted prep + YouTube Shorts.

Scans "Episode N — YYYY-MM-DD" subfolders inside the Frontier Signals Google
Drive folder, transcodes any non-compliant episode MP3 to Spotify/Apple-ready
MPEG-1 Layer III (44.1 kHz, 128 kbps mono), uploads the ready MP3 and a
copy-paste Spotify_Upload_Kit_EpNN_YYYY-MM-DD.txt back into the episode's Drive
folder, and automatically chains upload_shorts.py to schedule new YouTube Shorts.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from sync_podcast import inspect_mp3_spec  # noqa: E402

DEFAULT_DRIVE_FOLDER_ID = "1EIrViVu_atkbLTiKD0zXQuBgzKyeDuLs"
DEFAULT_TARGET_KBPS = 128
EPISODE_FOLDER_RE = re.compile(
    r"^Episode\s+(\d+)\s*[—–-]\s*(\d{4}-\d{2}-\d{2})$", re.IGNORECASE
)
TRANSCODED_MP3_RE = re.compile(r"_\d+k\.mp3$", re.IGNORECASE)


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


def drive_upload_or_update(
    local_path: Path,
    parent_id: str,
    mime_type: str,
    existing_file_id: str | None = None,
) -> dict[str, Any]:
    if existing_file_id:
        cmd = [
            "gdrive",
            "mutate",
            "update",
            existing_file_id,
            str(local_path),
            "--mime-type",
            mime_type,
            "--json",
        ]
    else:
        cmd = [
            "gdrive",
            "mutate",
            "upload",
            str(local_path),
            "--parent",
            parent_id,
            "--mime-type",
            mime_type,
            "--json",
        ]
    res = run_cmd(cmd)
    payload = res.stdout.strip()
    if not payload:
        raise RuntimeError(f"Empty JSON output from gdrive for {local_path.name}")
    data = json.loads(payload)
    if isinstance(data, dict) and "file" in data and isinstance(data["file"], dict):
        data = data["file"]
    if not isinstance(data, dict) or not data.get("id"):
        raise RuntimeError(f"gdrive response missing file id for {local_path.name}: {payload[:300]}")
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


def find_source_mp3(
    items: list[dict[str, Any]], preferred_name: str | None, date_str: str
) -> dict[str, Any] | None:
    if preferred_name:
        match = find_file_by_name(items, preferred_name)
        if match:
            return match
    fallback_name = f"Frontier_Signal_{date_str}.mp3"
    match = find_file_by_name(items, fallback_name)
    if match:
        return match
    candidates = [
        item
        for item in items
        if item.get("mimeType") != "application/vnd.google-apps.folder"
        and item.get("name", "").lower().endswith(".mp3")
        and not TRANSCODED_MP3_RE.search(item.get("name", ""))
    ]
    if len(candidates) == 1:
        return candidates[0]
    return None


def load_state(state_path: Path) -> dict[str, Any]:
    if not state_path.exists():
        return {"drive_folder_id": DEFAULT_DRIVE_FOLDER_ID, "episodes": {}}
    with state_path.open("r", encoding="utf-8") as f:
        data = json.load(f)
    data.setdefault("episodes", {})
    return data


def save_state_atomic(state_path: Path, state: dict[str, Any]) -> None:
    state_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = state_path.with_name(f".{state_path.name}.tmp")
    tmp.write_text(json.dumps(state, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, state_path)


def format_duration_hms(seconds: float) -> str:
    total = max(0, round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}m {s:02d}s"


def transcode_to_spotify_mp3(src_path: Path, out_path: Path, target_kbps: int) -> dict[str, Any]:
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-i",
        str(src_path),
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
        str(out_path),
    ]
    run_cmd(cmd)
    if not out_path.exists() or out_path.stat().st_size == 0:
        raise RuntimeError(f"ffmpeg produced empty output for {out_path.name}")
    out_spec = inspect_mp3_spec(out_path)
    if not out_spec.get("spotify_compliant"):
        raise RuntimeError(f"Transcoded output {out_path.name} failed Spotify compliance check: {out_spec}")
    return out_spec


def build_upload_kit_text(
    episode_number: int,
    date_str: str,
    ep_meta: dict[str, Any],
    ready_mp3_name: str,
    ready_mp3_id: str,
    ready_mp3_bytes: int,
    audio_spec: dict[str, Any],
) -> str:
    title = str(ep_meta.get("title") or f"Episode {episode_number} ({date_str})").strip()
    description = str(ep_meta.get("description") or "").strip()
    ep_type = str(ep_meta.get("episode_type") or "full").strip().capitalize()
    explicit = "Yes" if bool(ep_meta.get("explicit", False)) else "No"
    duration_sec = float(audio_spec.get("duration_seconds") or ep_meta.get("duration_seconds") or 0)
    duration_str = format_duration_hms(duration_sec)
    size_mb = ready_mp3_bytes / (1024 * 1024)
    mp3_url = f"https://drive.google.com/file/d/{ready_mp3_id}/view"
    spec_str = (
        f"MPEG-{audio_spec['mpeg_version']:g} · {audio_spec['sample_rate']:,} Hz · "
        f"{audio_spec['avg_kbps']:.1f} kbps mono"
    )
    return (
        "============================================================\n"
        "FRONTIER SIGNAL — SPOTIFY FOR CREATORS UPLOAD KIT\n"
        "============================================================\n\n"
        "EPISODE TITLE (copy & paste)\n"
        "----------------------------\n"
        f"{title}\n\n"
        "EPISODE DETAILS\n"
        "---------------\n"
        f"Episode Number : {episode_number}\n"
        f"Episode Type   : {ep_type}\n"
        f"Explicit       : {explicit}\n"
        f"Date           : {date_str}\n"
        f"Duration       : {duration_str} ({round(duration_sec)}s)\n"
        f"Ready Audio    : {ready_mp3_name}\n"
        f"File Size      : {size_mb:.1f} MB ({ready_mp3_bytes:,} bytes)\n"
        f"Audio Spec     : {spec_str}\n"
        f"Drive Link     : {mp3_url}\n\n"
        "EPISODE DESCRIPTION & CHAPTERS (copy & paste)\n"
        "---------------------------------------------\n"
        f"{description}\n\n"
        "UPLOAD STEPS (SPOTIFY FOR CREATORS)\n"
        "-----------------------------------\n"
        f"1. Open Spotify for Creators (web or mobile app) and tap + / New episode.\n"
        f"2. Download & select {ready_mp3_name} from Drive ({mp3_url}).\n"
        "3. Paste the Episode Title and Episode Description & Chapters above.\n"
        f"4. Set Episode Number = {episode_number}, Type = {ep_type}, Explicit = {explicit}, then click Publish.\n"
    )


def run_youtube_shorts_sync(drive_folder_id: str, dry_run: bool) -> dict[str, Any]:
    shorts_script = SCRIPT_DIR / "upload_shorts.py"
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
        description="Prepare Spotify-ready 128k MP3s + Upload Kits in Drive and schedule YouTube Shorts."
    )
    parser.add_argument("--drive-folder-id", default=DEFAULT_DRIVE_FOLDER_ID)
    parser.add_argument(
        "--state-file",
        type=Path,
        default=SCRIPT_DIR / "spotify_prep_state.json",
    )
    parser.add_argument("--episodes", help="Comma-separated episode numbers to include (e.g. 2,3)")
    parser.add_argument("--target-kbps", type=int, default=DEFAULT_TARGET_KBPS)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--skip-shorts", action="store_true")
    parser.add_argument("--json-summary", action="store_true")
    args = parser.parse_args()

    state_path = args.state_file.resolve()
    state = load_state(state_path)
    state["drive_folder_id"] = args.drive_folder_id
    episodes_filter = parse_episodes_arg(args.episodes)

    root_items = drive_ls(args.drive_folder_id)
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

    prepared_episodes: list[dict[str, Any]] = []
    skipped_episodes: list[str] = []
    pending_dry_run: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for ep_num, date_str, folder in episode_folders:
        ep_key = f"{ep_num}:{date_str}"
        folder_id = str(folder["id"])
        folder_name = str(folder["name"])
        ep_items = drive_ls(folder_id)
        item_ids_present = {str(it.get("id")) for it in ep_items if it.get("id")}

        meta_file = find_file_by_name(ep_items, "metadata.json")
        if meta_file is None:
            log(f"WARNING: Skipping {folder_name} (metadata.json not found yet)")
            continue

        prev_ep = state.get("episodes", {}).get(ep_key, {})
        source_mp3_hint = (
            prev_ep.get("metadata", {}).get("audio_filename")
            if isinstance(prev_ep.get("metadata"), dict)
            else None
        )
        source_mp3_file = find_source_mp3(ep_items, source_mp3_hint, date_str)
        if source_mp3_file is None:
            log(f"WARNING: Skipping {folder_name} (source MP3 not found yet)")
            continue

        kit_name = f"Spotify_Upload_Kit_Ep{ep_num:02d}_{date_str}.txt"
        existing_kit_file = find_file_by_name(ep_items, kit_name)

        already_synced = (
            not args.force
            and bool(prev_ep)
            and prev_ep.get("metadata_id") == meta_file["id"]
            and prev_ep.get("metadata_modified") == meta_file.get("modifiedTime")
            and prev_ep.get("source_mp3_id") == source_mp3_file["id"]
            and prev_ep.get("source_mp3_modified") == source_mp3_file.get("modifiedTime")
            and str(prev_ep.get("ready_mp3_id") or "") in item_ids_present
            and str(prev_ep.get("upload_kit_id") or "") in item_ids_present
        )
        if already_synced:
            skipped_episodes.append(folder_name)
            continue

        if args.dry_run:
            log(f"[dry-run] Would prepare Spotify kit + {args.target_kbps}k MP3 for {folder_name}")
            pending_dry_run.append(
                {
                    "episode_number": ep_num,
                    "date": date_str,
                    "folder_name": folder_name,
                    "source_mp3_name": source_mp3_file["name"],
                    "upload_kit_name": kit_name,
                }
            )
            continue

        log(f"Preparing Spotify Upload Kit for {folder_name}...")
        try:
            with tempfile.TemporaryDirectory(prefix="fs_spotify_prep_") as tmp_dir:
                tmp_path = Path(tmp_dir)
                local_meta = tmp_path / "metadata.json"
                drive_download_atomic(str(meta_file["id"]), local_meta)
                with local_meta.open("r", encoding="utf-8") as f:
                    ep_meta = json.load(f)
                if not isinstance(ep_meta, dict):
                    raise ValueError(f"Expected JSON object in metadata.json for {folder_name}")

                # Re-resolve source MP3 using metadata.json["audio_filename"] if specified
                resolved_source = find_source_mp3(
                    ep_items, ep_meta.get("audio_filename"), date_str
                )
                if resolved_source is None:
                    raise RuntimeError(f"Source MP3 missing in {folder_name}")
                source_mp3_file = resolved_source
                source_mp3_name = str(source_mp3_file["name"])

                raw_mp3 = tmp_path / source_mp3_name
                drive_download_atomic(str(source_mp3_file["id"]), raw_mp3)
                src_spec = inspect_mp3_spec(raw_mp3)

                if src_spec.get("spotify_compliant"):
                    ready_mp3_name = source_mp3_name
                    ready_mp3_id = str(source_mp3_file["id"])
                    ready_mp3_bytes = raw_mp3.stat().st_size
                    ready_spec = src_spec
                    transcoded = False
                    log(
                        f"  Source MP3 already Spotify-compliant (MPEG-{src_spec['mpeg_version']:g}, "
                        f"{src_spec['sample_rate']} Hz, {src_spec['avg_kbps']} kbps): {source_mp3_name}"
                    )
                else:
                    ready_mp3_name = f"{Path(source_mp3_name).stem}_{args.target_kbps}k.mp3"
                    transcoded_mp3 = tmp_path / ready_mp3_name
                    log(
                        f"  Transcoding {source_mp3_name} (MPEG-{src_spec['mpeg_version']:g}, "
                        f"{src_spec['sample_rate']} Hz, {src_spec['avg_kbps']} kbps) -> "
                        f"{ready_mp3_name} (MPEG-1, 44100 Hz, {args.target_kbps}k mono)..."
                    )
                    ready_spec = transcode_to_spotify_mp3(
                        raw_mp3, transcoded_mp3, args.target_kbps
                    )
                    ready_mp3_bytes = transcoded_mp3.stat().st_size
                    existing_ready = find_file_by_name(ep_items, ready_mp3_name)
                    existing_ready_id = str(existing_ready["id"]) if existing_ready else None
                    action = "Updating" if existing_ready_id else "Uploading"
                    log(f"  {action} {ready_mp3_name} ({ready_mp3_bytes:,} bytes) to Drive...")
                    uploaded_mp3 = drive_upload_or_update(
                        transcoded_mp3,
                        folder_id,
                        "audio/mpeg",
                        existing_file_id=existing_ready_id,
                    )
                    ready_mp3_id = str(uploaded_mp3["id"])
                    transcoded = True

                resolved_ep_num = int(ep_meta.get("episode_number") or ep_num)
                kit_name = f"Spotify_Upload_Kit_Ep{resolved_ep_num:02d}_{date_str}.txt"
                existing_kit_file = find_file_by_name(ep_items, kit_name)
                existing_kit_id = str(existing_kit_file["id"]) if existing_kit_file else None
                kit_text = build_upload_kit_text(
                    resolved_ep_num,
                    date_str,
                    ep_meta,
                    ready_mp3_name,
                    ready_mp3_id,
                    ready_mp3_bytes,
                    ready_spec,
                )
                local_kit = tmp_path / kit_name
                local_kit.write_text(kit_text, encoding="utf-8")
                action = "Updating" if existing_kit_id else "Uploading"
                log(f"  {action} {kit_name} to Drive...")
                uploaded_kit = drive_upload_or_update(
                    local_kit,
                    folder_id,
                    "text/plain",
                    existing_file_id=existing_kit_id,
                )
                upload_kit_id = str(uploaded_kit["id"])

            record = {
                "episode_number": resolved_ep_num,
                "date": date_str,
                "folder_id": folder_id,
                "folder_name": folder_name,
                "metadata_id": str(meta_file["id"]),
                "metadata_modified": meta_file.get("modifiedTime"),
                "metadata": ep_meta,
                "source_mp3_id": str(source_mp3_file["id"]),
                "source_mp3_modified": source_mp3_file.get("modifiedTime"),
                "source_mp3_name": source_mp3_name,
                "ready_mp3_id": ready_mp3_id,
                "ready_mp3_name": ready_mp3_name,
                "ready_mp3_url": f"https://drive.google.com/file/d/{ready_mp3_id}/view",
                "ready_mp3_bytes": ready_mp3_bytes,
                "transcoded": transcoded,
                "audio_spec": ready_spec,
                "upload_kit_id": upload_kit_id,
                "upload_kit_name": kit_name,
                "upload_kit_url": f"https://drive.google.com/file/d/{upload_kit_id}/view",
                "prepared_at_utc": datetime.now(timezone.utc).isoformat(),
            }
            state["episodes"][ep_key] = record
            save_state_atomic(state_path, state)
            prepared_episodes.append(record)
            log(f"  -> Prepared Ep {resolved_ep_num}: MP3={ready_mp3_id}, Kit={upload_kit_id}")
        except Exception as exc:
            err_msg = str(exc)
            log(f"  -> ERROR preparing {folder_name}: {err_msg}")
            errors.append({"episode_number": ep_num, "folder_name": folder_name, "error": err_msg})

    shorts_summary = (
        {"status": "skipped_flag"}
        if args.skip_shorts
        else run_youtube_shorts_sync(args.drive_folder_id, dry_run=args.dry_run)
    )

    if args.dry_run:
        has_pending = bool(pending_dry_run) or shorts_summary.get("status") == "changes_pending"
        summary = {
            "status": "changes_pending" if has_pending else "up_to_date",
            "dry_run": True,
            "pending_episodes": pending_dry_run,
            "skipped_episodes": skipped_episodes,
            "youtube_shorts": shorts_summary,
        }
    else:
        shorts_active = shorts_summary.get("status") in ("uploaded", "partial")
        if errors and not prepared_episodes and not shorts_active:
            combined_status = "failed"
        elif prepared_episodes or shorts_active:
            combined_status = "processed"
        else:
            combined_status = "up_to_date"
        summary = {
            "status": combined_status,
            "prepared_count": len(prepared_episodes),
            "prepared_episodes": [
                {
                    "episode_number": r["episode_number"],
                    "date": r["date"],
                    "title": r["metadata"].get("title"),
                    "description": r["metadata"].get("description"),
                    "episode_type": r["metadata"].get("episode_type", "full"),
                    "explicit": bool(r["metadata"].get("explicit", False)),
                    "ready_mp3_id": r["ready_mp3_id"],
                    "ready_mp3_name": r["ready_mp3_name"],
                    "ready_mp3_url": r["ready_mp3_url"],
                    "ready_mp3_bytes": r["ready_mp3_bytes"],
                    "transcoded": r["transcoded"],
                    "audio_spec": r["audio_spec"],
                    "upload_kit_id": r["upload_kit_id"],
                    "upload_kit_name": r["upload_kit_name"],
                    "upload_kit_url": r["upload_kit_url"],
                }
                for r in prepared_episodes
            ],
            "skipped_episodes": skipped_episodes,
            "errors": errors,
            "youtube_shorts": shorts_summary,
        }

    if args.json_summary:
        print(json.dumps(summary, indent=2, ensure_ascii=False))
    else:
        log(f"Sync complete: status={summary['status']}, prepared={len(prepared_episodes)}, errors={len(errors)}")
    return 0 if not errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
