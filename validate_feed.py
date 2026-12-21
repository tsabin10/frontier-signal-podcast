#!/usr/bin/env python3
"""Validate Frontier Signal podcast RSS 2.0 feed locally and/or live over HTTPS."""

from __future__ import annotations

import argparse
import email.utils
import re
import struct
import sys
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

NS = {
    "itunes": "http://www.itunes.com/dtds/podcast-1.0.dtd",
    "content": "http://purl.org/rss/1.0/modules/content/",
    "atom": "http://www.w3.org/2005/Atom",
}
DURATION_HMS_RE = re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$")
USER_AGENT = "FrontierSignalFeedValidator/1.0"

BITRATES_V1_L3 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
BITRATES_V2_L3 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
SAMPLE_RATES_V1 = (44100, 48000, 32000, 0)
SAMPLE_RATES_V2 = (22050, 24000, 16000, 0)
SAMPLE_RATES_V25 = (11025, 12000, 8000, 0)
MIN_SPOTIFY_KBPS = 95.0
MIN_SPOTIFY_SAMPLE_RATE = 44100


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req: Any, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Any:
        raise urllib.error.HTTPError(req.full_url, code, f"Unexpected redirect to {newurl}", headers, fp)


def make_opener() -> urllib.request.OpenerDirector:
    return urllib.request.build_opener(NoRedirectHandler())


def http_request(url: str, method: str = "GET", headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
    req_headers = {"User-Agent": USER_AGENT}
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, method=method, headers=req_headers)
    opener = make_opener()
    with opener.open(req, timeout=30) as resp:
        body = resp.read() if method != "HEAD" else b""
        resp_headers = {k.lower(): v for k, v in resp.headers.items()}
        return int(resp.status), resp_headers, body


def check_jpeg_dimensions(path: Path) -> tuple[bool, str]:
    data = path.read_bytes()
    if data[:2] != b"\xff\xd8":
        return False, f"{path.name} is not a valid JPEG"
    i = 2
    while i + 4 <= len(data):
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xC0, 0xC1, 0xC2):
            _length, _precision, h, w, comps = struct.unpack(">HBHHB", data[i + 2 : i + 10])
            ok = 1400 <= w <= 3000 and 1400 <= h <= 3000 and comps == 3
            return ok, f"{path.name}: {w}x{h}, components={comps} (expected 1400-3000 square RGB)"
        if marker == 0xD9 or marker == 0xDA:
            break
        seg_len = struct.unpack(">H", data[i + 2 : i + 4])[0]
        i += 2 + seg_len
    return False, f"Could not find SOF marker in {path.name}"


def _parse_mpeg_frame_header(data: bytes, offset: int) -> tuple[float, int, int, int, int] | None:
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
    if ver_id == 3:
        mpeg_ver = 1.0
        br = BITRATES_V1_L3[br_idx] * 1000
        sr = SAMPLE_RATES_V1[sr_idx]
        spf = 1152
        frame_len = (144 * br) // sr + pad
    else:
        mpeg_ver = 2.0 if ver_id == 2 else 2.5
        br = BITRATES_V2_L3[br_idx] * 1000
        sr = SAMPLE_RATES_V2[sr_idx] if ver_id == 2 else SAMPLE_RATES_V25[sr_idx]
        spf = 576
        frame_len = (72 * br) // sr + pad
    if sr <= 0 or frame_len < 4:
        return None
    return mpeg_ver, br, sr, spf, frame_len


def check_mp3_spotify_spec(path: Path) -> tuple[bool, str]:
    data = path.read_bytes()
    size = len(data)
    pos = 0
    if size >= 10 and data[:3] == b"ID3":
        flags = data[5]
        tag_size = (
            ((data[6] & 0x7F) << 21)
            | ((data[7] & 0x7F) << 14)
            | ((data[8] & 0x7F) << 7)
            | (data[9] & 0x7F)
        )
        pos = 10 + tag_size + (10 if (flags & 0x10) else 0)
    end = size - 128 if size >= 128 and data[-128:-125] == b"TAG" else size

    total_samples = 0
    audio_bytes = 0
    sample_rate = 0
    mpeg_version = 0.0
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
            if i + frame_len + 4 <= end and _parse_mpeg_frame_header(data, i + frame_len) is None:
                i += 1
                continue
            first_frame_checked = True
            frame_bytes = data[i : i + frame_len]
            if b"Xing" in frame_bytes or b"Info" in frame_bytes:
                i += frame_len
                continue
        if sample_rate == 0:
            sample_rate = sr
            mpeg_version = ver
        total_samples += spf
        audio_bytes += frame_len
        i += frame_len

    duration = (total_samples / sample_rate) if sample_rate > 0 else 0.0
    avg_kbps = ((audio_bytes * 8.0) / (duration * 1000.0)) if duration > 0 else 0.0
    ok = (
        mpeg_version == 1.0
        and sample_rate >= MIN_SPOTIFY_SAMPLE_RATE
        and avg_kbps >= MIN_SPOTIFY_KBPS
    )
    msg = (
        f"{path.name}: MPEG-{mpeg_version:g}, {sample_rate} Hz, "
        f"{avg_kbps:.1f} kbps, {size} bytes, {duration:.2f}s"
    )
    return ok, msg


def validate_rss_xml(
    xml_bytes: bytes,
    expected_feed_url: str | None = None,
) -> tuple[list[str], list[str], dict[str, Any]]:
    errors: list[str] = []
    passed: list[str] = []
    info: dict[str, Any] = {"enclosures": [], "cover_url": None, "link": None}

    def check(cond: bool, ok_msg: str, err_msg: str) -> None:
        if cond:
            passed.append(ok_msg)
        else:
            errors.append(err_msg)

    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as exc:
        return [f"XML parse error: {exc}"], [], info

    check(root.tag == "rss" and root.attrib.get("version") == "2.0", "RSS 2.0 root element valid", f"Invalid root tag/version: {root.tag} {root.attrib}")

    channel = root.find("channel")
    if channel is None:
        return errors + ["Missing <channel> element"], passed, info

    def text_of(parent: ET.Element, path: str) -> str:
        el = parent.find(path, NS)
        return (el.text or "").strip() if el is not None else ""

    title = text_of(channel, "title")
    link = text_of(channel, "link")
    description = text_of(channel, "description")
    language = text_of(channel, "language")
    author = text_of(channel, "itunes:author")
    explicit = text_of(channel, "itunes:explicit")
    itunes_type = text_of(channel, "itunes:type")
    owner_name = text_of(channel, "itunes:owner/itunes:name")
    owner_email = text_of(channel, "itunes:owner/itunes:email")
    info["link"] = link

    check(bool(title), f"Channel title present: {title!r}", "Missing <title>")
    check(link.startswith("https://"), f"Channel HTTPS link: {link}", f"Channel <link> must be HTTPS: {link!r}")
    check(bool(description), "Channel description present", "Missing <description>")
    check(bool(language), f"Channel language: {language}", "Missing <language>")
    check(bool(author), f"Channel itunes:author: {author}", "Missing <itunes:author>")
    check(explicit in ("true", "false"), f"Channel itunes:explicit: {explicit}", f"Invalid <itunes:explicit>: {explicit!r} (must be lowercase true/false)")
    check(itunes_type in ("episodic", "serial"), f"Channel itunes:type: {itunes_type}", f"Invalid <itunes:type>: {itunes_type!r}")
    check(bool(owner_name) and bool(owner_email) and "@" in owner_email, f"Channel itunes:owner valid: {owner_name} <{owner_email}>", "Missing or invalid <itunes:owner> name/email")

    atom_self = channel.find('atom:link[@rel="self"]', NS)
    atom_href = atom_self.attrib.get("href", "") if atom_self is not None else ""
    if expected_feed_url:
        check(atom_href == expected_feed_url, f"atom:link rel=self matches {expected_feed_url}", f"atom:link href={atom_href!r} != expected {expected_feed_url!r}")
    else:
        check(atom_href.startswith("https://") and atom_href.endswith(".xml"), f"atom:link rel=self valid: {atom_href}", f"Invalid atom:link rel=self: {atom_href!r}")

    itunes_img = channel.find("itunes:image", NS)
    cover_url = itunes_img.attrib.get("href", "") if itunes_img is not None else ""
    info["cover_url"] = cover_url
    check(cover_url.startswith("https://"), f"Channel itunes:image HTTPS URL: {cover_url}", f"Missing or non-HTTPS <itunes:image href>: {cover_url!r}")

    rss_img_url = text_of(channel, "image/url")
    check(rss_img_url.startswith("https://") and bool(text_of(channel, "image/title")) and text_of(channel, "image/link").startswith("https://"), "Standard RSS <image> valid", "Missing or invalid standard RSS <image>")

    cat = channel.find("itunes:category", NS)
    cat_text = cat.attrib.get("text", "") if cat is not None else ""
    check(bool(cat_text), f"Channel itunes:category: {cat_text}", "Missing <itunes:category>")

    items = channel.findall("item")
    check(len(items) > 0, f"Found {len(items)} item(s)", "Feed has zero <item> elements")

    seen_guids: set[str] = set()
    pub_dts = []

    for idx, item in enumerate(items, start=1):
        i_title = text_of(item, "title")
        i_desc = text_of(item, "description")
        i_guid = text_of(item, "guid")
        i_pub = text_of(item, "pubDate")
        i_dur = text_of(item, "itunes:duration")
        i_type = text_of(item, "itunes:episodeType")
        i_exp = text_of(item, "itunes:explicit")
        i_ep = item.find("itunes:episode", NS)
        enclosure = item.find("enclosure")

        label = f"Item #{idx} ({i_title[:40]})"
        check(bool(i_title) and bool(i_desc), f"{label}: title & description present", f"{label}: missing title or description")
        check(bool(i_guid) and i_guid not in seen_guids, f"{label}: unique guid={i_guid}", f"{label}: missing or duplicate guid={i_guid!r}")
        seen_guids.add(i_guid)

        try:
            dt = email.utils.parsedate_to_datetime(i_pub)
            pub_dts.append(dt)
            passed.append(f"{label}: valid RFC 2822 pubDate ({i_pub})")
        except Exception as exc:
            errors.append(f"{label}: invalid pubDate {i_pub!r}: {exc}")

        dur_ok = (i_dur.isdigit() and int(i_dur) > 0) or bool(DURATION_HMS_RE.match(i_dur))
        check(dur_ok, f"{label}: valid itunes:duration={i_dur}", f"{label}: invalid itunes:duration={i_dur!r}")
        check(i_type in ("full", "trailer", "bonus"), f"{label}: itunes:episodeType={i_type}", f"{label}: invalid itunes:episodeType={i_type!r}")
        check(i_exp in ("true", "false"), f"{label}: itunes:explicit={i_exp}", f"{label}: invalid itunes:explicit={i_exp!r}")

        if i_type == "trailer":
            check(i_ep is None, f"{label}: trailer omits itunes:episode", f"{label}: trailer must NOT have <itunes:episode>")
        elif i_type == "full":
            ep_val = (i_ep.text or "").strip() if i_ep is not None else ""
            check(ep_val.isdigit() and int(ep_val) > 0, f"{label}: itunes:episode={ep_val}", f"{label}: full episode requires positive integer <itunes:episode>, got {ep_val!r}")

        if enclosure is None:
            errors.append(f"{label}: missing <enclosure>")
        else:
            enc_url = enclosure.attrib.get("url", "")
            enc_len = enclosure.attrib.get("length", "")
            enc_type = enclosure.attrib.get("type", "")
            enc_ok = enc_url.startswith("https://") and enc_len.isdigit() and int(enc_len) > 0 and enc_type == "audio/mpeg"
            check(enc_ok, f"{label}: enclosure valid ({enc_len} bytes, {enc_type})", f"{label}: invalid enclosure {enclosure.attrib}")
            if enc_ok:
                info["enclosures"].append(
                    {"title": i_title, "url": enc_url, "length": int(enc_len), "type": enc_type}
                )

    if len(pub_dts) == len(items) and len(pub_dts) > 1:
        is_rev_chrono = all(pub_dts[i] >= pub_dts[i + 1] for i in range(len(pub_dts) - 1))
        check(is_rev_chrono, "Items sorted in reverse-chronological order", "Items are NOT sorted reverse-chronologically by pubDate")

    return errors, passed, info


def validate_live(feed_url: str) -> tuple[list[str], list[str]]:
    errors: list[str] = []
    passed: list[str] = []

    def check(cond: bool, ok_msg: str, err_msg: str) -> None:
        if cond:
            passed.append(ok_msg)
        else:
            errors.append(err_msg)

    try:
        status, headers, body = http_request(feed_url, "GET")
    except Exception as exc:
        return [f"Live GET {feed_url} failed: {exc}"], []

    ctype = headers.get("content-type", "")
    check(status == 200, f"GET {feed_url} -> HTTP 200", f"GET {feed_url} -> HTTP {status}")
    check("xml" in ctype.lower(), f"feed.xml Content-Type: {ctype}", f"feed.xml unexpected Content-Type: {ctype!r}")

    xml_errors, xml_passed, info = validate_rss_xml(body, expected_feed_url=feed_url)
    errors.extend(xml_errors)
    passed.extend(xml_passed)

    if info.get("link"):
        try:
            st, _h, _b = http_request(info["link"], "HEAD")
            check(st == 200, f"HEAD {info['link']} -> HTTP 200", f"HEAD {info['link']} -> HTTP {st}")
        except Exception as exc:
            errors.append(f"HEAD {info['link']} failed: {exc}")

    if info.get("cover_url"):
        try:
            st, h, _b = http_request(info["cover_url"], "HEAD")
            c_len = int(h.get("content-length") or 0)
            c_type = h.get("content-type", "")
            check(
                st == 200 and "image/jpeg" in c_type.lower() and c_len > 0,
                f"HEAD cover art -> HTTP 200, {c_type}, {c_len} bytes",
                f"HEAD cover art invalid: status={st}, type={c_type!r}, len={c_len}",
            )
        except Exception as exc:
            errors.append(f"HEAD cover art {info['cover_url']} failed: {exc}")

    for enc in info["enclosures"]:
        url = enc["url"]
        expected_len = enc["length"]
        try:
            st, h, _b = http_request(url, "HEAD")
            accept_ranges = h.get("accept-ranges", "")
            c_type = h.get("content-type", "")
            c_len = int(h.get("content-length") or -1)
            check(st == 200, f"HEAD {url} -> HTTP 200", f"HEAD {url} -> HTTP {st}")
            check("bytes" in accept_ranges.lower(), f"Accept-Ranges: {accept_ranges} ({url})", f"Missing Accept-Ranges: bytes on {url} (got {accept_ranges!r})")
            check(
                "audio/mpeg" in c_type.lower() or "audio/mp3" in c_type.lower(),
                f"Content-Type: {c_type} ({url})",
                f"Unexpected Content-Type on {url}: {c_type!r}",
            )
            check(c_len == expected_len, f"Exact Content-Length match: {c_len} bytes ({url})", f"Content-Length mismatch on {url}: server={c_len} vs feed={expected_len}")
        except Exception as exc:
            errors.append(f"HEAD {url} failed: {exc}")

        try:
            st, h, body = http_request(url, "GET", headers={"Range": "bytes=0-1023"})
            expected_cr = f"bytes 0-1023/{expected_len}"
            actual_cr = h.get("content-range", "")
            check(
                st == 206 and actual_cr == expected_cr and len(body) == 1024,
                f"Range bytes=0-1023 -> HTTP 206, Content-Range: {actual_cr}, 1024 bytes ({url})",
                f"Range check failed on {url}: status={st}, content-range={actual_cr!r}, len={len(body)}",
            )
        except Exception as exc:
            errors.append(f"Range GET {url} failed: {exc}")

    return errors, passed


def main() -> int:
    parser = argparse.ArgumentParser(description="Validate Frontier Signal podcast RSS feed.")
    parser.add_argument("--local", type=Path, help="Path to local feed.xml")
    parser.add_argument("--live", help="Live HTTPS URL to feed.xml")
    parser.add_argument("--site-dir", type=Path, help="Optional local site directory for cover art check")
    args = parser.parse_args()

    if not args.local and not args.live:
        parser.error("Provide --local and/or --live")

    all_errors: list[str] = []
    all_passed: list[str] = []

    if args.local:
        print(f"=== Local RSS validation: {args.local} ===")
        xml_bytes = args.local.read_bytes()
        errs, ok, info = validate_rss_xml(xml_bytes)
        all_errors.extend(errs)
        all_passed.extend(ok)
        site_dir = args.site_dir or args.local.parent
        if info.get("cover_url"):
            cover_name = urllib.parse.unquote(Path(urllib.parse.urlparse(info["cover_url"]).path).name)
            cover_path = site_dir / "assets" / cover_name
            if cover_path.exists():
                j_ok, j_msg = check_jpeg_dimensions(cover_path)
                if j_ok:
                    all_passed.append(f"Cover art dimensions valid: {j_msg}")
                else:
                    all_errors.append(f"Cover art invalid: {j_msg}")
        for enc in info.get("enclosures", []):
            audio_name = urllib.parse.unquote(Path(urllib.parse.urlparse(enc["url"]).path).name)
            audio_path = site_dir / "audio" / audio_name
            if not audio_path.exists():
                all_errors.append(f"Local audio file missing: {audio_path}")
                continue
            local_bytes = audio_path.stat().st_size
            if local_bytes == enc["length"]:
                all_passed.append(f"Local audio byte length match: {audio_name} ({local_bytes} bytes)")
            else:
                all_errors.append(
                    f"Local audio byte length mismatch for {audio_name}: file={local_bytes} vs feed={enc['length']}"
                )
            m_ok, m_msg = check_mp3_spotify_spec(audio_path)
            if m_ok:
                all_passed.append(f"Spotify/Apple MP3 spec valid: {m_msg}")
            else:
                all_errors.append(
                    f"Spotify/Apple MP3 spec FAILED (requires MPEG-1, >=44100 Hz, >=96 kbps): {m_msg}"
                )

    if args.live:
        print(f"=== Live HTTPS & byte-range validation: {args.live} ===")
        errs, ok = validate_live(args.live)
        all_errors.extend(errs)
        all_passed.extend(ok)

    for msg in all_passed:
        print(f"PASS: {msg}")
    for msg in all_errors:
        print(f"FAIL: {msg}")

    print(f"\nSummary: {len(all_passed)} passed, {len(all_errors)} failed")
    return 0 if not all_errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
