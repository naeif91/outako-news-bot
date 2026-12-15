#!/usr/bin/env python3
"""
Trending Anime AMV Clip Bot for X (Twitter).

Workflow:
  1. Fetches currently trending SFW anime (all genres) from AniList GraphQL API,
     prioritizing well-known trending titles with high popularity so YouTube has
     strong AMV edits for them.
  2. Searches YouTube via yt-dlp for high-view AMV edits (12s–4m), filtering out
     trailers, PVs, reactions, openings/endings, reviews, and full episodes.
  3. Downloads the top AMV and slices the best 12–15s moment:
       - If the AMV is already 12–16s: keeps it intact without cutting.
       - If longer: uses YouTube's Most Replayed heatmap peak (or ~35% drop point
         as fallback) with smooth audio fade-in/fade-out.
  4. Extracts 4 keyframes from the final clip and sends them to Gemini Vision
     to write an engaging, natural Arabic tweet (link-free, hashtag-free).
  5. Uploads the MP4 natively via X API v2 chunked tweet_video upload and posts it.
"""

from __future__ import annotations

import argparse
import base64
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import requests
from google import genai
from google.genai import types

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"
BASE_DIR = Path(__file__).resolve().parent
POSTED_CLIPS_FILE = BASE_DIR / "posted_clips.json"
NEW_REFRESH_TOKEN_FILE = BASE_DIR / ".new_refresh_token"

MAX_CLIPS_PER_DAY = int(os.environ.get("MAX_CLIPS_PER_DAY", "2"))
CLIP_DURATION_SECONDS = int(os.environ.get("CLIP_DURATION_SECONDS", "12"))
KEEP_WHOLE_MAX_SECONDS = int(os.environ.get("KEEP_WHOLE_MAX_SECONDS", "16"))
MIN_AMV_DURATION_SECONDS = int(os.environ.get("MIN_AMV_DURATION_SECONDS", "12"))
MAX_AMV_DURATION_SECONDS = int(os.environ.get("MAX_AMV_DURATION_SECONDS", "240"))
ANIME_COOLDOWN_DAYS = int(os.environ.get("ANIME_COOLDOWN_DAYS", "14"))

JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
MIXED_WORD_RE = re.compile(r"[\u0600-\u06FF][A-Za-z]|[A-Za-z][\u0600-\u06FF]")

EXCLUDE_TITLE_RE = re.compile(
    r"\b("
    r"trailer|teaser|pv|preview|promo|commercial|cm|"
    r"reaction|reacts|review|explained|recap|analysis|breakdown|"
    r"episode\s*\d+|ep\s*\d+|full\s*episode|"
    r"1\s*hour|10\s*hours|hour\s*loop|extended|"
    r"ost|soundtrack|opening|ending|creditless|ncop|nced|op\s*\d+|ed\s*\d+|theme\s*song|"
    r"lyrics|karaoke|cover|piano|guitar|violin|remix\s*full|"
    r"interview|podcast|live\s*action|gameplay|walkthrough"
    r")\b",
    re.IGNORECASE,
)

POSITIVE_AMV_RE = re.compile(r"\b(amv|edit|mmv|mad|sakuga|twixtor|gmvs?)\b", re.IGNORECASE)


def load_posted_clips() -> list[dict[str, str]]:
    if not POSTED_CLIPS_FILE.exists():
        return []
    try:
        data = json.loads(POSTED_CLIPS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_posted_clips(history: list[dict[str, str]]) -> None:
    POSTED_CLIPS_FILE.write_text(
        json.dumps(history[-300:], ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def get_yt_cookies_file(work_dir: Path) -> Path | None:
    yt_cookies = os.environ.get("YT_COOKIES", "").strip()
    if not yt_cookies:
        return None
    cookies_file = work_dir / "cookies.txt"
    if not cookies_file.exists():
        cookies_file.write_text(yt_cookies, encoding="utf-8")
    return cookies_file


def fetch_trending_anime(limit: int = 40) -> list[dict[str, Any]]:
    """Fetch currently trending SFW anime across all genres from AniList."""
    query = """
    query ($perPage: Int) {
      Page(page: 1, perPage: $perPage) {
        media(type: ANIME, sort: TRENDING_DESC, isAdult: false) {
          id
          title {
            romaji
            english
          }
          genres
          averageScore
          popularity
          trending
          description(asHtml: false)
          studios(isMain: true) {
            nodes {
              name
            }
          }
        }
      }
    }
    """
    resp = requests.post(
        ANILIST_GRAPHQL_URL,
        json={"query": query, "variables": {"perPage": limit}},
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        timeout=20,
    )
    resp.raise_for_status()
    media_list = resp.json().get("data", {}).get("Page", {}).get("media", [])

    candidates: list[dict[str, Any]] = []
    for m in media_list:
        genres = [str(g) for g in (m.get("genres") or [])]
        if any(g.lower() in ("hentai", "ecchi") for g in genres):
            continue
        title_obj = m.get("title") or {}
        english_title = str(title_obj.get("english") or "").strip()
        romaji_title = str(title_obj.get("romaji") or "").strip()
        title = english_title or romaji_title
        if not title:
            continue
        studios = [
            n.get("name", "")
            for n in (m.get("studios") or {}).get("nodes", [])
            if n.get("name")
        ]
        desc = re.sub(r"<[^>]+>", " ", str(m.get("description") or "")).strip()
        candidates.append(
            {
                "anilist_id": str(m["id"]),
                "title": title,
                "romaji": romaji_title or title,
                "genres": genres,
                "score": int(m.get("averageScore") or 0),
                "popularity": int(m.get("popularity") or 0),
                "trending": int(m.get("trending") or 0),
                "studio": studios[0] if studios else "",
                "description": desc[:500],
            }
        )

    # Prefer trending anime with real fanbases (more likely to have high-quality AMVs)
    popular_first = [c for c in candidates if c["popularity"] >= 5000]
    rest = [c for c in candidates if c["popularity"] < 5000]
    return popular_first + rest


def clean_search_title(title: str) -> str:
    """Strip season suffixes/punctuation so YouTube AMV search hits broader, better edits."""
    cleaned = re.sub(
        r"\b(season\s*\d+|part\s*\d+|cour\s*\d+|\d+(st|nd|rd|th)\s*season|\d+(st|nd|rd|th)\s*cour)\b",
        "",
        title,
        flags=re.IGNORECASE,
    )
    cleaned = re.sub(r"[:\-–—|/]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned or title


def search_best_amv(
    anime: dict[str, Any],
    posted_youtube_ids: set[str],
    work_dir: Path,
) -> dict[str, Any] | None:
    """Search YouTube for the best AMV edit for a trending anime using yt-dlp metadata."""
    base_name = clean_search_title(anime["title"])
    queries = [
        f"ytsearch10:{base_name} AMV",
        f"ytsearch8:{base_name} anime edit",
    ]
    cookies_file = get_yt_cookies_file(work_dir)

    for query in queries:
        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--dump-json",
            "--no-warnings",
            "--js-runtimes",
            "node",
            "--remote-components",
            "ejs:github",
        ]
        if cookies_file:
            cmd.extend(["--cookies", str(cookies_file)])
        cmd.append(query)

        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except subprocess.TimeoutExpired:
            continue

        if not proc.stdout.strip():
            continue

        valid_entries: list[dict[str, Any]] = []
        for line in proc.stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue

            vid_id = str(entry.get("id") or "").strip()
            vid_title = str(entry.get("title") or "").strip()
            duration = entry.get("duration")
            view_count = int(entry.get("view_count") or 0)

            if not vid_id or vid_id in posted_youtube_ids:
                continue
            if not isinstance(duration, (int, float)):
                continue
            if duration < MIN_AMV_DURATION_SECONDS or duration > MAX_AMV_DURATION_SECONDS:
                continue
            if EXCLUDE_TITLE_RE.search(vid_title):
                continue
            if not POSITIVE_AMV_RE.search(vid_title):
                continue

            # Rank by views with slight preference for clean AMV/edit lengths
            score = view_count
            if 12 <= duration <= 180:
                score = int(score * 1.15)

            valid_entries.append(
                {
                    "youtube_id": vid_id,
                    "youtube_url": f"https://www.youtube.com/watch?v={vid_id}",
                    "video_title": vid_title,
                    "duration": float(duration),
                    "view_count": view_count,
                    "rank_score": score,
                }
            )

        if valid_entries:
            valid_entries.sort(key=lambda x: x["rank_score"], reverse=True)
            best = valid_entries[0]
            print(
                f"Selected AMV for {anime['title']}: '{best['video_title']}' "
                f"({best['duration']:.0f}s, {best['view_count']:,} views)"
            )
            return best

    return None


def pick_best_slice_window(
    duration: float,
    info_json: dict[str, Any] | None,
) -> tuple[float, float, bool]:
    """
    Determine (start_sec, slice_duration, was_sliced).
    - If video is <= KEEP_WHOLE_MAX_SECONDS (default 16s), keep it whole.
    - Otherwise, center CLIP_DURATION_SECONDS around YouTube's Most Replayed heatmap peak.
    - Fallback: start around 35% of duration (typical AMV chorus/drop).
    """
    if duration <= KEEP_WHOLE_MAX_SECONDS:
        return 0.0, duration, False

    clip_len = float(min(CLIP_DURATION_SECONDS, max(8.0, duration - 1.0)))
    heatmap = (info_json or {}).get("heatmap")

    if isinstance(heatmap, list) and heatmap:
        best_bucket: dict[str, Any] | None = None
        best_val = -1.0
        for bucket in heatmap:
            if not isinstance(bucket, dict):
                continue
            b_start = float(bucket.get("start_time", 0.0))
            b_end = float(bucket.get("end_time", b_start))
            val = float(bucket.get("value", 0.0))
            # Skip very intro/outro credits when video is long enough
            if duration >= 35 and (b_start < 5.0 or b_end > duration - 5.0):
                continue
            if val > best_val:
                best_val = val
                best_bucket = bucket

        if best_bucket is not None and best_val > 0.1:
            peak_mid = (
                float(best_bucket.get("start_time", 0.0))
                + float(best_bucket.get("end_time", 0.0))
            ) / 2.0
            start_sec = max(0.0, min(peak_mid - (clip_len / 2.0), duration - clip_len))
            print(f"Using YouTube Most Replayed peak at {peak_mid:.1f}s -> slicing from {start_sec:.1f}s")
            return start_sec, clip_len, True

    # Fallback: 35% into the AMV (past slow intro, right into the main drop)
    start_sec = max(0.0, min(max(8.0, duration * 0.35), duration - clip_len))
    print(f"No heatmap available -> slicing from 35% mark ({start_sec:.1f}s)")
    return start_sec, clip_len, True


def has_audio_stream(video_path: Path) -> bool:
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "csv=p=0",
            str(video_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return bool(probe.stdout.strip())


def download_and_slice_amv(youtube_url: str, work_dir: Path, cookies_file: Path | None) -> Path:
    """Download AMV via yt-dlp (+ info JSON for heatmap) and render X-compatible MP4."""
    raw_path = work_dir / "source.mp4"
    info_path = work_dir / "source.info.json"
    clip_path = work_dir / "clip_amv.mp4"

    cmd = [
        "yt-dlp",
        "--no-playlist",
        "--write-info-json",
        "--js-runtimes",
        "node",
        "--remote-components",
        "ejs:github",
        "-f",
        "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[height<=720]/best",
        "--merge-output-format",
        "mp4",
        "-o",
        str(raw_path),
    ]
    if cookies_file:
        cmd.extend(["--cookies", str(cookies_file)])
    cmd.append(youtube_url)

    subprocess.run(cmd, check=True, timeout=180)

    info_json: dict[str, Any] | None = None
    if info_path.exists():
        try:
            info_json = json.loads(info_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            info_json = None

    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(raw_path),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    duration = float(probe.stdout.strip() or "30")
    start_sec, clip_len, was_sliced = pick_best_slice_window(duration, info_json)

    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-ss",
        f"{start_sec:.2f}",
        "-i",
        str(raw_path),
        "-t",
        f"{clip_len:.2f}",
        "-vf",
        "scale='min(1280,iw)':-2",
        "-c:v",
        "libx264",
        "-preset",
        "fast",
        "-crf",
        "23",
        "-pix_fmt",
        "yuv420p",
    ]

    if has_audio_stream(raw_path):
        if was_sliced and clip_len >= 4.0:
            fade_out_start = max(0.5, clip_len - 0.6)
            ffmpeg_cmd.extend(
                [
                    "-af",
                    f"afade=t=in:st=0:d=0.4,afade=t=out:st={fade_out_start:.2f}:d=0.6",
                ]
            )
        ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        ffmpeg_cmd.append("-an")

    ffmpeg_cmd.extend(["-movflags", "+faststart", str(clip_path)])
    subprocess.run(ffmpeg_cmd, check=True, timeout=120)
    return clip_path


def extract_key_frames(clip_path: Path, work_dir: Path) -> list[bytes]:
    """Extract 4 evenly spaced keyframes from the clip for Gemini Vision analysis."""
    probe = subprocess.run(
        [
            "ffprobe",
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(clip_path),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    dur = float(probe.stdout.strip() or str(CLIP_DURATION_SECONDS))
    timestamps = [max(0.5, dur * ratio) for ratio in (0.15, 0.40, 0.65, 0.88)]

    frames: list[bytes] = []
    for idx, ts in enumerate(timestamps):
        out_jpg = work_dir / f"frame_{idx}.jpg"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{ts:.2f}",
                "-i",
                str(clip_path),
                "-frames:v",
                "1",
                "-q:v",
                "4",
                str(out_jpg),
            ],
            check=True,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=30,
        )
        if out_jpg.exists():
            frames.append(out_jpg.read_bytes())
    return frames


def call_gemini_with_retry(client: genai.Client, model_name: str, contents: Any, attempts: int = 3) -> str:
    delays = (5, 12, 20)
    last_exc: Exception | None = None
    for idx in range(attempts):
        try:
            resp = client.models.generate_content(model=model_name, contents=contents)
            return (resp.text or "").strip()
        except Exception as exc:
            last_exc = exc
            msg = str(exc)
            if any(code in msg for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")) and idx < attempts - 1:
                wait_s = delays[min(idx, len(delays) - 1)]
                print(f"Gemini temporary overload. Retrying in {wait_s}s...")
                time.sleep(wait_s)
                continue
            raise
    if last_exc:
        raise last_exc
    return ""


def generate_clip_tweet(anime: dict[str, Any], frames: list[bytes]) -> str | None:
    """Analyze the AMV clip frames with Gemini Vision and write an engaging Arabic tweet."""
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    prompt = f"""أنت صانع محتوى أنمي محترف على منصة إكس (تويتر).
شاهد اللقطات الأربع المرفقة من مونتاج أنمي قصير (AMV) لأنمي متصدر حالياً في التريند العالمي، ثم اكتب تغريدة عربية واحدة قصيرة وجذابة تعبّر عن جمالية المشهد أو الأجواء الظاهرة في المونتاج (التحريك، القتال، الإخراج، الفخامة، أو المشاعر):

القواعد الصارمة:
- إذا ظهرت في اللقطات أي مشاهد غير لائقة أو إيحائية (NSFW/Ecchi)، أخرج كلمة `SKIP` فقط.
- اكتب بأسلوب بشري طبيعي وحماسي يجذب محبي الأنمي للتفاعل والرد (بحد أقصى 200 حرف).
- اذكر اسم الأنمي بشكل واضح (وباسمه العربي المشهور مع الإنجليزي إن وُجد).
- اختم بسؤال تفاعلي خفيف وقصير (3 إلى 5 كلمات مثل «كم تعطون المونتاج من 10؟» أو «من يتابعه هالموسم؟»).
- **ممنوع تماماً كتابة أي حرف ياباني** وممنوع خلط حروف إنجليزية داخل كلمة عربية.
- **لا تضف أي هاشتاقات (`#`) ولا روابط خارجية** حتى لا تقلل الخوارزمية من وصول الفيديو.
- أخرج نص التغريدة النهائي فقط دون علامات تنصيص أو شرح.

معلومات الأنمي:
- الاسم: {anime["title"]} ({anime["romaji"]})
- الاستوديو: {anime["studio"] or "غير محدد"}
- التصنيفات: {", ".join(anime["genres"])}
- التقييم: {anime["score"]}%
- نبذة: {anime["description"][:300]}
"""

    parts: list[Any] = [prompt]
    for frame_bytes in frames:
        parts.append(types.Part.from_bytes(data=frame_bytes, mime_type="image/jpeg"))

    tweet = call_gemini_with_retry(client, model_name, parts).strip().strip('"').strip("'")
    if not tweet or tweet.upper().startswith("SKIP"):
        return None

    tweet = re.sub(r"(?:^|\s)#[\w\u0600-\u06FF]+", "", tweet).strip()
    if JAPANESE_CHAR_RE.search(tweet) or MIXED_WORD_RE.search(tweet):
        clean_prompt = (
            "أعد كتابة التغريدة التالية بإزالة أي أحرف يابانية أو تداخل حروف إنجليزية داخل كلمات عربية، "
            "وبدون أي هاشتاقات أو روابط. أخرج التغريدة النهائية فقط:\n\n"
            f"{tweet}"
        )
        cleaned = call_gemini_with_retry(client, model_name, clean_prompt).strip().strip('"').strip("'")
        if cleaned and not cleaned.upper().startswith("SKIP"):
            tweet = re.sub(r"(?:^|\s)#[\w\u0600-\u06FF]+", "", cleaned).strip()

    if len(tweet) > 275:
        tweet = tweet[:272].rstrip() + "..."
    return tweet


def refresh_x_oauth2_tokens() -> str:
    client_id = os.environ["X_CLIENT_ID"]
    client_secret = os.environ["X_CLIENT_SECRET"]
    refresh_token = os.environ["X_REFRESH_TOKEN"]

    basic_auth = base64.b64encode(f"{client_id}:{client_secret}".encode("utf-8")).decode("ascii")
    resp = requests.post(
        "https://api.x.com/2/oauth2/token",
        headers={
            "Authorization": f"Basic {basic_auth}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": client_id,
        },
        timeout=30,
    )
    resp.raise_for_status()
    token_data = resp.json()
    access_token = str(token_data["access_token"])

    new_refresh = token_data.get("refresh_token")
    if new_refresh:
        NEW_REFRESH_TOKEN_FILE.write_text(str(new_refresh).strip(), encoding="utf-8")

    return access_token


def upload_video_v2(clip_path: Path, access_token: str) -> str:
    """Upload MP4 video via X API v2 chunked media upload (initialize -> append -> finalize -> status)."""
    video_bytes = clip_path.read_bytes()
    total_bytes = len(video_bytes)
    headers = {"Authorization": f"Bearer {access_token}"}

    init_resp = requests.post(
        "https://api.x.com/2/media/upload/initialize",
        headers=headers,
        json={
            "media_type": "video/mp4",
            "total_bytes": total_bytes,
            "media_category": "tweet_video",
        },
        timeout=30,
    )
    init_resp.raise_for_status()
    media_id = str(init_resp.json()["data"]["id"])

    chunk_size = 2 * 1024 * 1024  # 2 MB chunks
    segment_index = 0
    for offset in range(0, total_bytes, chunk_size):
        chunk = video_bytes[offset : offset + chunk_size]
        append_resp = requests.post(
            f"https://api.x.com/2/media/upload/{media_id}/append",
            headers=headers,
            data={"segment_index": str(segment_index)},
            files={"media": ("clip.mp4", chunk, "video/mp4")},
            timeout=60,
        )
        append_resp.raise_for_status()
        segment_index += 1

    finalize_resp = requests.post(
        f"https://api.x.com/2/media/upload/{media_id}/finalize",
        headers=headers,
        timeout=30,
    )
    finalize_resp.raise_for_status()
    fin_data = finalize_resp.json().get("data", {})
    proc_info = fin_data.get("processing_info")

    # Poll until X finishes async video transcoding
    for _ in range(20):
        if not proc_info:
            break
        state = proc_info.get("state")
        if state == "succeeded":
            break
        if state == "failed":
            raise RuntimeError(f"X video processing failed: {proc_info}")
        wait_secs = int(proc_info.get("check_after_secs", 3))
        time.sleep(max(2, min(wait_secs, 10)))
        status_resp = requests.get(
            "https://api.x.com/2/media/upload",
            headers=headers,
            params={"command": "STATUS", "media_id": media_id},
            timeout=30,
        )
        status_resp.raise_for_status()
        proc_info = status_resp.json().get("data", {}).get("processing_info")

    return media_id


def post_tweet_v2(tweet_text: str, media_id: str, access_token: str) -> str:
    resp = requests.post(
        "https://api.x.com/2/tweets",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={
            "text": tweet_text,
            "media": {"media_ids": [media_id]},
        },
        timeout=30,
    )
    resp.raise_for_status()
    return str(resp.json()["data"]["id"])


def main() -> int:
    parser = argparse.ArgumentParser(description="Trending Anime AMV Clip Bot for X")
    parser.add_argument("--dry-run", action="store_true", help="Slice AMV and generate tweet without posting.")
    args = parser.parse_args()

    now_utc = datetime.now(timezone.utc)
    today_utc = now_utc.strftime("%Y-%m-%d")
    cooldown_cutoff = (now_utc - timedelta(days=ANIME_COOLDOWN_DAYS)).strftime("%Y-%m-%d")

    history = load_posted_clips()
    today_count = sum(1 for item in history if item.get("date") == today_utc)

    if not args.dry_run and today_count >= MAX_CLIPS_PER_DAY:
        print(f"Daily clip cap reached ({today_count}/{MAX_CLIPS_PER_DAY}). Skipping.")
        return 0

    posted_youtube_ids = {str(item.get("youtube_id", "")) for item in history if item.get("youtube_id")}
    recent_anilist_ids = {
        str(item.get("anilist_id", ""))
        for item in history
        if item.get("anilist_id") and (not item.get("date") or str(item.get("date")) >= cooldown_cutoff)
    }

    candidates = fetch_trending_anime(limit=40)
    eligible = [c for c in candidates if c["anilist_id"] not in recent_anilist_ids]
    print(f"Trending anime fetched: {len(candidates)} | Eligible (off cooldown): {len(eligible)}")
    if not eligible:
        print("No eligible trending anime found for AMV clips.")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        root_tmp = Path(tmp)
        cookies_file = get_yt_cookies_file(root_tmp)

        for anime in eligible[:8]:
            print(f"\nSearching AMV for trending anime: {anime['title']} (popularity: {anime['popularity']:,})")
            amv = search_best_amv(anime, posted_youtube_ids, root_tmp)
            if not amv:
                print(f"No suitable AMV found on YouTube for {anime['title']}. Trying next anime...")
                continue

            item_dir = root_tmp / f"item_{anime['anilist_id']}"
            item_dir.mkdir(parents=True, exist_ok=True)

            try:
                clip_path = download_and_slice_amv(amv["youtube_url"], item_dir, cookies_file)
                frames = extract_key_frames(clip_path, item_dir)
                if not frames:
                    print("No frames extracted, skipping.")
                    continue

                tweet_text = generate_clip_tweet(anime, frames)
                if not tweet_text:
                    print(f"Skipped by Gemini safety gate: {anime['title']}")
                    posted_youtube_ids.add(amv["youtube_id"])
                    history.append(
                        {
                            "anilist_id": anime["anilist_id"],
                            "youtube_id": amv["youtube_id"],
                            "title": anime["title"],
                            "video_title": amv["video_title"],
                            "date": "",
                            "tweet": "",
                        }
                    )
                    save_posted_clips(history)
                    continue

                print(f"AMV clip ready ({clip_path.stat().st_size:,} bytes): {anime['title']}")
                print(f"Tweet:\n{tweet_text}")

                if args.dry_run:
                    print("\n[Dry Run] Skipping X video upload and publish.")
                    return 0

                access_token = refresh_x_oauth2_tokens()
                media_id = upload_video_v2(clip_path, access_token)
                tweet_id = post_tweet_v2(tweet_text, media_id, access_token)
                print(f"\nPublished AMV clip successfully! Tweet ID: {tweet_id}")

                history.append(
                    {
                        "anilist_id": anime["anilist_id"],
                        "youtube_id": amv["youtube_id"],
                        "title": anime["title"],
                        "video_title": amv["video_title"],
                        "date": today_utc,
                        "tweet": tweet_text,
                    }
                )
                save_posted_clips(history)
                return 0
            except subprocess.CalledProcessError as exc:
                print(f"Download/slice failed for {anime['title']} ({amv['youtube_url']}): {exc}")
                continue
            except Exception as exc:
                msg = str(exc)
                if any(code in msg for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")):
                    print(f"Gemini overloaded after retries. Exiting cleanly: {exc}")
                    return 0
                print(f"Error processing {anime['title']}: {exc}")
                continue

    print("Could not process any trending AMV clip in this run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
