"""Core Echo360 download logic.

Echo360 serves each lecture as one or more video "sources" (e.g. a screen
capture and a camera). Each source is an HLS master playlist that points at a
video variant playlist plus a shared audio rendition playlist. Segments are
byte ranges inside a single fragmented-MP4 file, so they can be fetched in
parallel with HTTP Range requests and written straight into place.
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from urllib.parse import urljoin

import requests

BASE = "https://echo360.org"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_tls = threading.local()


def log(*a):
    print(time.strftime("%H:%M:%S"), *a, flush=True)


def require_tools():
    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise SystemExit(
            "error: missing required program(s): " + ", ".join(missing) +
            "\nInstall ffmpeg first (macOS: `brew install ffmpeg`, Debian/Ubuntu: `sudo apt install ffmpeg`)."
        )


def make_session(cookies: list[dict]):
    """Cookie header shared by all threads; one requests.Session per thread."""
    cookie_header = "; ".join(f"{c['name']}={c['value']}" for c in cookies)

    class Session:
        _cookie_header = cookie_header

        def get(self, url, **kw):
            s = getattr(_tls, "session", None)
            if s is None:
                s = requests.Session()
                s.headers.update({"User-Agent": UA, "Cookie": cookie_header})
                adapter = requests.adapters.HTTPAdapter(pool_connections=32, pool_maxsize=32)
                s.mount("https://", adapter)
                s.mount("http://", adapter)
                _tls.session = s
            return s.get(url, timeout=90, **kw)

    return Session()


def section_uuid(course_arg: str) -> str:
    m = re.search(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", course_arg)
    if not m:
        raise SystemExit(f"error: could not find a section UUID in {course_arg!r}")
    return m.group(0)


def parse_player_json(html: str) -> dict:
    m = re.search(r'Echo\["echoPlayerV2FullApp"\]\(', html)
    if not m:
        raise RuntimeError("player payload not found (are you still logged in?)")
    obj, _ = json.JSONDecoder().raw_decode(html[m.end():])
    return json.loads(obj)


def sanitize(name: str) -> str:
    name = re.sub(r'[\\/:*?"<>|]', "_", name)
    name = re.sub(r"\s+", " ", name).strip().rstrip(".")
    return name[:180]


def parse_iso_date(lesson: dict) -> str:
    for key in ("startTimeUTC", "captureStartedAt"):
        val = lesson.get(key)
        if val:
            return val[:10]
    lid = lesson.get("lesson", {}).get("id", "")
    m = re.search(r"_(\d{4}-\d{2}-\d{2})T", lid)
    if m:
        return m.group(1)
    created = lesson.get("lesson", {}).get("createdAt") or lesson.get("lesson", {}).get("updatedAt")
    if created:
        return created[:10]
    return "0000-00-00"


def list_lessons(session, uuid: str) -> list[dict]:
    r = session.get(f"{BASE}/section/{uuid}/syllabus")
    if r.status_code in (401, 403):
        raise SystemExit("error: not logged in to Echo360 (session expired or missing cookies)")
    r.raise_for_status()
    data = r.json()
    if data.get("status") != "ok":
        raise RuntimeError(f"syllabus {uuid} failed: {data}")
    lessons = []
    for item in data["data"]:
        l = item["lesson"]
        medias = l.get("medias") or []
        if not medias:
            continue
        lessons.append({
            "lesson_id": l["lesson"]["id"],
            "name": l["lesson"].get("name") or l["lesson"].get("displayName") or l["lesson"]["id"],
            "date": parse_iso_date(l),
        })
    return lessons


def resolve_lesson(session, lesson_id: str) -> dict:
    r = session.get(f"{BASE}/lesson/{lesson_id}/classroom")
    if r.status_code in (401, 403):
        raise SystemExit("error: not logged in to Echo360 (session expired or missing cookies)")
    r.raise_for_status()
    payload = parse_player_json(r.text)
    video = payload.get("video") or {}
    playables = video.get("playableMedias") or []
    info = payload.get("sectionInfo") or {}
    return {
        "title": payload.get("title"),
        "duration": video.get("duration"),
        "courseLabel": info.get("label"),
        "courseIdentifier": (info.get("course") or {}).get("courseIdentifier"),
        "courseName": (info.get("course") or {}).get("courseName"),
        "playables": [
            {"trackType": p.get("trackType"), "sourceIndex": p.get("sourceIndex"),
             "uri": p.get("uri"), "isHls": p.get("isHls")}
            for p in playables
        ],
    }


def course_label(uuid: str, lessons: list[dict], session) -> str:
    """Human label like 'COMPSCI 589 - Machine Learning' (falls back to UUID)."""
    if lessons:
        try:
            info = resolve_lesson(session, lessons[0]["lesson_id"])
            ident, name = info.get("courseIdentifier"), info.get("courseName")
            if ident and name:
                return sanitize(f"{ident} - {name}")
            if info.get("courseLabel"):
                return sanitize(info["courseLabel"])
        except Exception:
            pass
    return uuid


def parse_master_playlist(text: str):
    """Return (variants, audio_renditions) from an HLS master playlist."""
    variants = []
    media_audio = {}
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("#EXT-X-MEDIA:") and "TYPE=AUDIO" in line:
            attrs = dict(re.findall(r'([A-Z-]+)="([^"]*)"', line))
            media_audio[attrs.get("GROUP-ID")] = attrs.get("URI")
        elif line.startswith("#EXT-X-STREAM-INF:"):
            attrs = dict(re.findall(r'([A-Z-]+)=("[^"]*"|[^,]*)', line))
            attrs = {k: v.strip('"') for k, v in attrs.items()}
            nxt = lines[i + 1] if i + 1 < len(lines) else None
            if nxt and not nxt.startswith("#"):
                variants.append({
                    "uri": nxt,
                    "bandwidth": int(attrs.get("BANDWIDTH", 0) or 0),
                    "resolution": attrs.get("RESOLUTION", ""),
                    "codecs": attrs.get("CODECS", ""),
                    "audio": attrs.get("AUDIO"),
                    "is_audio_only": "RESOLUTION" not in attrs,
                })
            i += 1
        i += 1
    return variants, media_audio


def pick_variant(variants):
    def res_pixels(res):
        m = re.match(r"(\d+)x(\d+)", res or "")
        return int(m.group(1)) * int(m.group(2)) if m else 0
    videos = [v for v in variants if not v["is_audio_only"]]
    if not videos:
        return None
    videos.sort(key=lambda v: (res_pixels(v["resolution"]), v["bandwidth"]), reverse=True)
    return videos[0]


def resolve_sources(session, lesson_id: str) -> list[dict]:
    """Resolve a lesson into downloadable source entries (one per video source)."""
    info = resolve_lesson(session, lesson_id)
    by_src: dict[int, list[dict]] = {}
    for p in info["playables"]:
        by_src.setdefault(p["sourceIndex"], []).append(p)
    entries = []
    for src_idx in sorted(by_src):
        pls = by_src[src_idx]
        av = [p for p in pls if set(p["trackType"] or []) == {"Audio", "Video"}]
        stream = av[0] if av else pls[0]
        if not stream.get("uri"):
            continue
        try:
            mr = session.get(stream["uri"])
            if mr.status_code in (401, 403):
                raise RuntimeError(
                    f"HTTP {mr.status_code} fetching stream (Echo360 session may have expired — "
                    "log in to https://echo360.org again in your browser and re-run)"
                )
            mr.raise_for_status()
            variants, media_audio = parse_master_playlist(mr.text)
        except Exception as e:
            log(f"  ! master playlist failed for source {src_idx}: {e}")
            continue
        v = pick_variant(variants)
        if v is None:
            continue
        base = stream["uri"].rsplit("/", 1)[0] + "/"
        audio_uri = media_audio.get(v.get("audio")) if v.get("audio") else None
        entries.append({
            "sourceIndex": src_idx,
            "variant": v["uri"],
            "resolution": v["resolution"],
            "bandwidth": v["bandwidth"],
            "codec": v.get("codecs"),
            "playlist_url": urljoin(base, v["uri"]),
            "master_url": stream["uri"],
            "audio_playlist": urljoin(base, audio_uri) if audio_uri else None,
        })
    return entries


def parse_media_playlist(text: str):
    """Parse a media playlist into byte-range or URI segments."""
    segs = []
    lines = [l.strip() for l in text.splitlines() if l.strip()]
    pending_range = None
    pending_len = None
    last_end = 0
    for line in lines:
        if line.startswith("#EXT-X-MAP:"):
            attrs = dict(re.findall(r'([A-Z-]+)=("[^"]*"|[^,]*)', line))
            uri = attrs["URI"].strip('"')
            br = attrs.get("BYTERANGE", "").strip('"')
            if br:
                length, off = br.split("@")
                segs.append({"uri": uri, "offset": int(off), "length": int(length)})
                last_end = int(off) + int(length)
        elif line.startswith("#EXT-X-BYTERANGE:"):
            br = line.split(":", 1)[1]
            if "@" in br:
                length, off = br.split("@")
                pending_range = int(off)
                pending_len = int(length)
            else:
                pending_len = int(br)
                pending_range = last_end
        elif line.startswith("#"):
            continue
        else:
            if pending_len is not None:
                segs.append({"uri": line, "offset": pending_range, "length": pending_len})
                last_end = pending_range + pending_len
                pending_range = pending_len = None
            else:
                segs.append({"uri": line, "offset": None, "length": None})
    return segs


def download_playlist(session, playlist_url: str, dest_path, threads: int = 16, retries: int = 6):
    """Download a media playlist (parallel byte ranges or separate segments) to dest_path."""
    dest_path = Path(dest_path)
    r = session.get(playlist_url)
    r.raise_for_status()
    segs = parse_media_playlist(r.text)
    if not segs:
        raise RuntimeError(f"empty media playlist {playlist_url}")
    base_dir = playlist_url.rsplit("/", 1)[0] + "/"

    # Case 1: byte-range segments from a single mp4 -> write in place with pwrite
    if all(s["offset"] is not None for s in segs) and len({s["uri"] for s in segs}) == 1:
        file_url = urljoin(base_dir, segs[0]["uri"])
        total = max(s["offset"] + s["length"] for s in segs)
        tmp_path = str(dest_path) + ".part"
        with open(tmp_path, "wb") as f:
            f.truncate(total)

        def fetch(seg):
            off, ln = seg["offset"], seg["length"]
            last_err = None
            for attempt in range(retries):
                try:
                    rr = session.get(file_url, headers={"Range": f"bytes={off}-{off + ln - 1}"})
                    if rr.status_code not in (200, 206):
                        raise RuntimeError(f"HTTP {rr.status_code}")
                    data = rr.content
                    if len(data) != ln:
                        raise RuntimeError(f"short read {len(data)} != {ln}")
                    fd = os.open(tmp_path, os.O_WRONLY)
                    try:
                        os.pwrite(fd, data, off)
                    finally:
                        os.close(fd)
                    return ln
                except Exception as e:  # noqa: BLE001
                    last_err = e
                    time.sleep(1.5 * (attempt + 1))
            raise RuntimeError(f"segment {off}:{ln} failed: {last_err}")

        with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as ex:
            for n, _ in enumerate(ex.map(fetch, segs), 1):
                if n % 50 == 0 or n == len(segs):
                    log(f"    {dest_path.name}: {n}/{len(segs)} segments")
        os.replace(tmp_path, dest_path)
        expected = total
    else:
        # Case 2: separate segment URIs -> download then concatenate in order
        tmp_dir = Path(str(dest_path) + ".segs")
        tmp_dir.mkdir(parents=True, exist_ok=True)

        def fetch_idx(item):
            idx, seg = item
            url = urljoin(base_dir, seg["uri"])
            for attempt in range(retries):
                try:
                    rr = session.get(url)
                    rr.raise_for_status()
                    (tmp_dir / f"{idx:06d}.seg").write_bytes(rr.content)
                    return idx, len(rr.content)
                except Exception:  # noqa: BLE001
                    time.sleep(1.5 * (attempt + 1))
            raise RuntimeError(f"segment {idx} failed")

        with concurrent.futures.ThreadPoolExecutor(max_workers=threads) as ex:
            results = dict(ex.map(fetch_idx, enumerate(segs)))
        expected = 0
        with open(str(dest_path) + ".part", "wb") as out:
            for i in range(len(segs)):
                p = tmp_dir / f"{i:06d}.seg"
                out.write(p.read_bytes())
                expected += results[i]
                p.unlink()
        tmp_dir.rmdir()
        os.replace(str(dest_path) + ".part", dest_path)
    return expected


def has_audio(path: Path) -> bool:
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=codec_type", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=60).stdout.strip()
        return "audio" in out
    except Exception:
        return False


def mux(video_path: Path, audio_path: Path, out_path: Path) -> None:
    """Copy video + audio streams into a new mp4 (no re-encoding)."""
    subprocess.run(
        ["ffmpeg", "-y", "-loglevel", "error", "-i", str(video_path), "-i", str(audio_path),
         "-map", "0:v:0", "-map", "1:a:0", "-c", "copy",
         "-movflags", "+faststart", str(out_path)],
        check=True, timeout=1800)


def download_course(session, uuid: str, output_root: Path, threads: int = 16,
                    skip_existing: bool = True, list_only: bool = False):
    lessons = list_lessons(session, uuid)
    label = course_label(uuid, lessons, session)
    log(f"=== {label}: {len(lessons)} lessons with media")
    resolved = []
    for i, les in enumerate(lessons):
        try:
            sources = resolve_sources(session, les["lesson_id"])
        except SystemExit:
            raise
        except Exception as e:
            log(f"  ! resolve failed {les['name']}: {e}")
            sources = []
        resolved.append({**les, "sources": sources})
        if list_only:
            desc = ", ".join(f"src{s['sourceIndex']}:{s['resolution']}" for s in sources) or "no streams"
            log(f"   {les['date']} | {les['name'][:70]} | {desc}")
        elif (i + 1) % 10 == 0 or i + 1 == len(lessons):
            log(f"  resolved {i + 1}/{len(lessons)} lessons")
    if list_only:
        files = sum(max(1, len(r["sources"])) for r in resolved)
        log(f"=== {label}: {len(resolved)} lessons, ~{files} files")
        return 0, []

    course_dir = output_root / label
    course_dir.mkdir(parents=True, exist_ok=True)
    log(f"=== Downloading to {course_dir}")
    failures = []
    done = 0

    for idx, les in enumerate(resolved):
        sources = les["sources"]
        if not sources:
            log(f"  [!] no playable streams: {les['name']}")
            failures.append((les["name"], "no streams"))
            continue
        multi = len(sources) > 1
        base = sanitize(f"{les['date']} - {les['name']}"[:150])
        audio_tmp = course_dir / f".{base}.audio.mp4"
        audio_url = next((s.get("audio_playlist") for s in sources if s.get("audio_playlist")), None)

        targets = []
        audio_needed = False
        for src in sources:
            suffix = f" [source{src['sourceIndex']}]" if multi else ""
            dest = course_dir / f"{base}{suffix}.mp4"
            targets.append((src, dest))
            if not (skip_existing and dest.exists() and dest.stat().st_size > 100_000):
                audio_needed = True
            elif not has_audio(dest):
                audio_needed = True

        def refresh(want_src_idx):
            nonlocal audio_url
            fresh = resolve_sources(session, les["lesson_id"])
            if fresh:
                les["sources"] = fresh
                src_new = next((s for s in fresh if s["sourceIndex"] == want_src_idx), fresh[0])
                if src_new.get("audio_playlist"):
                    audio_url = src_new["audio_playlist"]
                return src_new
            return None

        def get_audio():
            nonlocal audio_url
            if not audio_url:
                return False
            for attempt in range(1, 4):
                try:
                    t0 = time.time()
                    log(f"  [{idx + 1}/{len(resolved)}] audio for {base[:55]}")
                    size = download_playlist(session, audio_url, audio_tmp, threads=threads)
                    log(f"      audio {size / 1e6:.1f} MB in {time.time() - t0:.1f}s")
                    return audio_tmp.exists() and audio_tmp.stat().st_size > 1000
                except Exception as e:  # noqa: BLE001
                    log(f"  [audio retry {attempt}] {base[:40]}: {e}")
                    refresh(sources[0]["sourceIndex"])
                    time.sleep(2)
            return False

        audio_ready = False
        if audio_needed:
            audio_ready = get_audio()
            if not audio_ready and not audio_url:
                log(f"  [!] no separate audio rendition found for {base[:50]}")

        for src, dest in targets:
            need_video = not (skip_existing and dest.exists() and dest.stat().st_size > 100_000)
            need_mux = (not need_video) and (not has_audio(dest))
            if not need_video and not need_mux:
                log(f"  [skip] {dest.name} ({dest.stat().st_size / 1e6:.1f} MB)")
                continue
            if need_mux and not audio_ready:
                audio_ready = get_audio()

            if need_video:
                for attempt in range(1, 4):
                    try:
                        t0 = time.time()
                        log(f"  [{idx + 1}/{len(resolved)}] {dest.name} ({src['resolution']})")
                        video_part = Path(str(dest) + ".video.part")
                        vsize = download_playlist(session, src["playlist_url"], video_part, threads=threads)
                        dt = time.time() - t0
                        if audio_ready and audio_tmp.exists():
                            log(f"      video {vsize / 1e6:.1f} MB in {dt:.1f}s; muxing audio")
                            mux(video_part, audio_tmp, dest)
                            video_part.unlink(missing_ok=True)
                        else:
                            if not audio_url:
                                log("      no audio stream available; keeping video only")
                            os.replace(video_part, dest)
                        if has_audio(dest):
                            done += 1
                        else:
                            log(f"  [WARN] {dest.name} has no audio track")
                        break
                    except Exception as e:  # noqa: BLE001
                        log(f"  [retry {attempt}] {dest.name}: {e}")
                        new_src = refresh(src["sourceIndex"])
                        if new_src:
                            src = new_src
                        if attempt >= 3:
                            failures.append((dest.name, str(e)))
                            break
                        time.sleep(3)
            elif need_mux and audio_ready and audio_tmp.exists():
                log(f"  [mux] adding audio to existing {dest.name} ({dest.stat().st_size / 1e6:.1f} MB)")
                mux_tmp = Path(str(dest) + ".mux.mp4")
                try:
                    mux(dest, audio_tmp, mux_tmp)
                    os.replace(mux_tmp, dest)
                    done += 1
                    log("      muxed ok")
                except Exception as e:  # noqa: BLE001
                    mux_tmp.unlink(missing_ok=True)
                    log(f"  [ERROR] mux {dest.name}: {e}")
                    failures.append((dest.name, f"mux: {e}"))
        audio_tmp.unlink(missing_ok=True)
    return done, failures
