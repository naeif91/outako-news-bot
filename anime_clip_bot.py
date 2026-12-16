#!/usr/bin/env python3
"""
YouTube Trending Fresh Anime AMV Bot for X (Twitter).

Workflow:
  1. Searches YouTube directly for fresh, trending anime AMVs uploaded in the
     past 7 days (sorted by YouTube Popularity; automatic fallback to past 30 days).
  2. Filters candidates by duration (12s–138s, safely under X's 140s limit),
     minimum views, like ratio, and non-AMV title exclusions.
  3. Pulls the top 15 viewer comments via yt-dlp (--ignore-no-formats-error so
     metadata/comment extraction never fails on format checks) and asks Gemini
     to verify that commenters genuinely love the edit and to identify the anime.
  4. Downloads the full AMV intact (NO slicing) and converts it cleanly to an
     X-compatible H.264/AAC MP4 (<= 720p, faststart).
  5. Extracts 4 evenly spaced keyframes across the full AMV and uses Gemini Vision
     to write an engaging Arabic tweet (NO hashtags, NO external links — credits
     the AMV creator's channel name only to protect X video reach).
  6. Uploads the full MP4 natively via X API v2 chunked tweet_video upload and posts it.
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
from urllib.parse import quote_plus

import requests
from google import genai
from google.genai import types

BASE_DIR = Path(__file__).resolve().parent
POSTED_CLIPS_FILE = BASE_DIR / "posted_clips.json"
NEW_REFRESH_TOKEN_FILE = BASE_DIR / ".new_refresh_token"

MAX_CLIPS_PER_DAY = int(os.environ.get("MAX_CLIPS_PER_DAY", "2"))
MIN_AMV_DURATION_SECONDS = int(os.environ.get("MIN_AMV_DURATION_SECONDS", "12"))
# X standard API video limit is 140s; cap at 138s so full AMVs never fail upload
MAX_AMV_DURATION_SECONDS = int(os.environ.get("MAX_AMV_DURATION_SECONDS", "138"))
MIN_VIEWS = int(os.environ.get("MIN_AMV_VIEWS", "500"))
MIN_LIKE_RATIO = float(os.environ.get("MIN_AMV_LIKE_RATIO", "0.03"))
MIN_COMMENTS_REQUIRED = int(os.environ.get("MIN_AMV_COMMENTS", "3"))

JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
MIXED_WORD_RE = re.compile(r"[\u0600-\u06FF][A-Za-z]|[A-Za-z][\u0600-\u06FF]")
URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)

EXCLUDE_TITLE_RE = re.compile(
    r"\b("
    r"trailer|teaser|pv|preview|promo|commercial|cm|"
    r"reaction|reacts|review|explained|recap|analysis|breakdown|"
    r"episode\s*\d+|ep\s*\d+|full\s*episode|"
    r"1\s*hour|10\s*hours|hour\s*loop|extended|"
    r"ost|soundtrack|opening|ending|creditless|ncop|nced|op\s*\d+|ed\s*\d+|theme\s*song|"
    r"lyrics|karaoke|cover|piano|guitar|violin|remix\s*full|"
    r"interview|podcast|live\s*action|gameplay|walkthrough|hentai|ecchi|nsfw|r18"
    r")\b",
    re.IGNORECASE,
)

POSITIVE_AMV_RE = re.compile(r"\b(amv|edit|mmv|mad|sakuga|twixtor)\b", re.IGNORECASE)

# YouTube search filter tiers:
#   sp=CAMSAggD -> Upload date: This week + Prioritize: Popularity
#   sp=EgIIBA%3D%3D -> Upload date: This month (fallback if weekly pool is empty)
SEARCH_TIERS: list[tuple[str, str, int, list[str]]] = [
    ("this_week_popular", "CAMSAggD", 14, ["anime AMV", "anime edit AMV"]),
    ("this_month_fallback", "EgIIBA%3D%3D", 35, ["anime AMV", "anime edit 4k"]),
]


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


def discover_trending_youtube_amvs(
    sp_code: str,
    queries: list[str],
    posted_youtube_ids: set[str],
    cookies_file: Path | None,
) -> list[dict[str, Any]]:
    """Query YouTube search results filtered by recency/popularity via yt-dlp."""
    seen_ids: set[str] = set()
    candidates: list[dict[str, Any]] = []

    for q in queries:
        search_url = f"https://www.youtube.com/results?search_query={quote_plus(q)}&sp={sp_code}"
        cmd = [
            "yt-dlp",
            "--flat-playlist",
            "--dump-json",
            "--playlist-end",
            "20",
            "--no-warnings",
            "--js-runtimes",
            "node",
            "--remote-components",
            "ejs:github",
        ]
        if cookies_file:
            cmd.extend(["--cookies", str(cookies_file)])
        cmd.append(search_url)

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
            channel = str(entry.get("channel") or entry.get("uploader") or "").strip()

            if not vid_id or vid_id in posted_youtube_ids or vid_id in seen_ids:
                continue
            if not isinstance(duration, (int, float)):
                continue
            if duration < MIN_AMV_DURATION_SECONDS or duration > MAX_AMV_DURATION_SECONDS:
                continue
            if view_count < MIN_VIEWS:
                continue
            if EXCLUDE_TITLE_RE.search(vid_title):
                continue
            if not POSITIVE_AMV_RE.search(vid_title):
                continue

            seen_ids.add(vid_id)
            rank_score = view_count
            if 12 <= duration <= 75:
                rank_score = int(rank_score * 1.2)

            candidates.append(
                {
                    "youtube_id": vid_id,
                    "youtube_url": f"https://www.youtube.com/watch?v={vid_id}",
                    "video_title": vid_title,
                    "channel": channel,
                    "duration": float(duration),
                    "view_count": view_count,
                    "rank_score": rank_score,
                }
            )

    candidates.sort(key=lambda x: x["rank_score"], reverse=True)
    return candidates


def fetch_video_metadata_and_comments(
    youtube_url: str,
    cookies_file: Path | None,
) -> dict[str, Any] | None:
    """Fetch full metadata + top 15 comments for a candidate YouTube AMV."""
    cmd = [
        "yt-dlp",
        "--skip-download",
        "--ignore-no-formats-error",
        "--dump-single-json",
        "--write-comments",
        "--extractor-args",
        "youtube:max_comments=15,all,0,0",
        "--no-warnings",
        "--js-runtimes",
        "node",
        "--remote-components",
        "ejs:github",
    ]
    if cookies_file:
        cmd.extend(["--cookies", str(cookies_file)])
    cmd.append(youtube_url)

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=90,
        )
    except subprocess.TimeoutExpired:
        print("Metadata/comments fetch timed out.")
        return None

    stdout_text = proc.stdout.strip()
    if not stdout_text:
        err_preview = " | ".join(
            line.strip() for line in proc.stderr.splitlines() if line.strip()
        )[:260]
        print(f"Metadata/comments fetch failed (rc={proc.returncode}): {err_preview}")
        return None

    try:
        info = json.loads(stdout_text)
    except json.JSONDecodeError:
        err_preview = " | ".join(
            line.strip() for line in proc.stderr.splitlines() if line.strip()
        )[:260]
        print(f"Invalid metadata JSON (rc={proc.returncode}): {err_preview}")
        return None

    raw_comments = info.get("comments") or []
    comments: list[str] = []
    for c in raw_comments:
        if not isinstance(c, dict):
            continue
        text = re.sub(r"\s+", " ", str(c.get("text") or "")).strip()
        if len(text) >= 3:
            comments.append(text[:220])
        if len(comments) >= 15:
            break

    return {
        "upload_date": str(info.get("upload_date") or ""),
        "view_count": int(info.get("view_count") or 0),
        "like_count": int(info.get("like_count") or 0),
        "comment_count": int(info.get("comment_count") or len(comments)),
        "channel": str(info.get("channel") or info.get("uploader") or "").strip(),
        "description": str(info.get("description") or "")[:600],
        "duration": float(info.get("duration") or 0),
        "comments": comments,
    }


def is_fresh_upload(upload_date_str: str, max_age_days: int) -> bool:
    if not upload_date_str or len(upload_date_str) != 8 or not upload_date_str.isdigit():
        return True  # If YouTube omits upload_date, rely on sp= filter
    try:
        dt = datetime.strptime(upload_date_str, "%Y%m%d").replace(tzinfo=timezone.utc)
    except ValueError:
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(days=max_age_days)
    return dt >= cutoff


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


def evaluate_amv_comments_with_gemini(
    candidate: dict[str, Any],
    meta: dict[str, Any],
) -> dict[str, Any] | None:
    """Use Gemini to verify audience comments love the AMV and identify the anime."""
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    comments_block = "\n".join(f"- {c}" for c in meta["comments"][:15])
    prompt = f"""You are a strict anime content curator evaluating a fresh YouTube anime AMV/edit.

Inspect the video metadata and top viewer comments below and return ONLY valid JSON (no markdown fences) with these keys:
{{
  "approved": true or false,
  "anime_name_en": "Main anime title in English (or 'Mixed Anime' if multi-anime edit)",
  "anime_name_ar": "Famous Arabic title of the anime (or 'مونتاج أنمي منوّع' if multi-anime)",
  "vibe_summary": "1 concise Arabic sentence describing only the positive highlights viewers liked about this edit (omit minor negative nitpicks)",
  "reason": "short English reason for approval or rejection"
}}

Approval criteria (ALL must be true):
1. It is a genuine anime AMV / edit (not a video-game-only edit, not a movie/TV real-life edit, not a trailer, not NSFW/Ecchi/hentai).
2. The viewer comments are predominantly positive and genuinely praise the edit (e.g. fire edit, smooth transitions, great sync, peak animation, goosebumps, love this).
3. Reject if comments are mostly negative, calling it clickbait/stolen/bad quality, or mostly bot spam.

Video title: {candidate["video_title"]}
Channel: {meta["channel"] or candidate["channel"]}
Views: {meta["view_count"]:,} | Likes: {meta["like_count"]:,}
Description snippet: {meta["description"][:350]}

Top viewer comments:
{comments_block}
"""

    raw = call_gemini_with_retry(client, model_name, prompt)
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.IGNORECASE)
    try:
        parsed = json.loads(cleaned)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", cleaned, re.DOTALL)
        if match:
            try:
                parsed = json.loads(match.group(0))
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return None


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


def download_full_amv(youtube_url: str, work_dir: Path, cookies_file: Path | None) -> Path:
    """Download the complete AMV via yt-dlp with multi-client fallbacks and convert intact to X MP4."""
    raw_path = work_dir / "source.mp4"
    out_path = work_dir / "full_amv.mp4"
    fmt = "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best"

    strategies: list[tuple[str, list[str]]] = []
    if cookies_file:
        strategies.append(
            (
                "cookies+default",
                ["--cookies", str(cookies_file)],
            )
        )
        strategies.append(
            (
                "cookies+tv_safari",
                ["--cookies", str(cookies_file), "--extractor-args", "youtube:player_client=tv,web_safari"],
            )
        )
    strategies.append(
        (
            "nocookies+android_vr",
            ["--extractor-args", "youtube:player_client=android_vr,tv_embedded"],
        )
    )

    last_err = ""
    downloaded = False
    for label, extra_args in strategies:
        if raw_path.exists():
            raw_path.unlink(missing_ok=True)
        cmd = [
            "yt-dlp",
            "--no-playlist",
            "--js-runtimes",
            "node",
            "--remote-components",
            "ejs:github",
            "-f",
            fmt,
            "--merge-output-format",
            "mp4",
            "-o",
            str(raw_path),
            *extra_args,
            youtube_url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=180)
        if proc.returncode == 0 and raw_path.exists() and raw_path.stat().st_size > 0:
            print(f"Downloaded AMV via strategy: {label}")
            downloaded = True
            break
        err_lines = [ln.strip() for ln in proc.stderr.splitlines() if ln.strip()]
        err_focus = [ln for ln in err_lines if "ERROR:" in ln] or err_lines[-3:]
        last_err = " | ".join(err_focus)[:260]
        print(f"yt-dlp strategy '{label}' failed (rc={proc.returncode}): {last_err}")

    if not downloaded:
        raise ValueError(f"All yt-dlp download strategies failed: {last_err}")

    # Verify actual duration does not exceed X's 140s standard API limit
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
    duration = float(probe.stdout.strip() or "0")
    if duration > 140.0:
        raise ValueError(f"Downloaded AMV duration ({duration:.1f}s) exceeds X 140s limit.")

    # Convert full video intact (no slicing) to X-compatible H.264/AAC MP4
    ffmpeg_cmd = [
        "ffmpeg",
        "-y",
        "-i",
        str(raw_path),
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
        ffmpeg_cmd.extend(["-c:a", "aac", "-b:a", "128k"])
    else:
        ffmpeg_cmd.append("-an")

    ffmpeg_cmd.extend(["-movflags", "+faststart", str(out_path)])
    subprocess.run(ffmpeg_cmd, check=True, timeout=240)
    return out_path


def extract_key_frames(clip_path: Path, work_dir: Path) -> list[bytes]:
    """Extract 4 evenly spaced keyframes across the full AMV for Gemini Vision analysis."""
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
    dur = float(probe.stdout.strip() or "30")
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


def generate_amv_tweet(
    anime_name_en: str,
    anime_name_ar: str,
    vibe_summary: str,
    channel_name: str,
    frames: list[bytes],
) -> str | None:
    """Analyze full AMV keyframes with Gemini Vision and write a link-free Arabic tweet crediting creator name only."""
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    safe_channel = re.sub(r"[\r\n]+", " ", channel_name).strip()
    credit_line = f"المونتاج من قناة: {safe_channel}" if safe_channel else ""

    prompt = f"""أنت صاحب حساب أنمي سعودي على منصة إكس (تويتر) تتكلم باللهجة النجدية المحلية الطبيعية (نفس كلام الشباب اليومي بالرياض ونجد، بدون تصنّع ولا مبالغة).
شاهد اللقطات الأربع المرفقة من مونتاج أنمي جديد ورائج (AMV) أعجب المتابعين على يوتيوب، ثم اكتب تغريدة واحدة قصيرة وعفوية تعلّق فيها على المونتاج والأجواء الظاهرة فيه:

القواعد الصارمة:
- إذا ظهرت في اللقطات أي مشاهد غير لائقة أو إيحائية (NSFW/Ecchi)، أخرج كلمة `SKIP` فقط.
- اكتب باللهجة النجدية المحلية الطبيعية والبسيطة (بحد أقصى 175 حرفاً قبل سطر اسم القناة).
- **ممنوع التطبيل المبالغ فيه تماماً**: تجنّب الكلمات المكررة والمبالغ فيها مثل «أسطوري»، «خرافي»، «يا له من»، «يخطف الأنظار»، «تحفة فنية»، «إبداع لا يوصف». خلك واقعي وهادي بالوصف (مثل: مونتاج رايق، انتقالات مرتبة، شغل نظيف، لقطات راكبة صح، أجواء حلوة).
- لا تذكر أي ملاحظات سلبية أو انتقادات جانبية من التعليقات، ركّز على الجانب الزين في المونتاج ببساطة.
- اذكر اسم الأنمي بشكل واضح.
- اختم التغريدة بسؤال تفاعلي خفيف باللهجة النجدية (3 إلى 5 كلمات مثل «كم تعطونه من 10؟» أو «وش أكثر لقطة جازت لكم؟» أو «وش رأيكم بالشغل؟»).
- **ممنوع تماماً كتابة أي حرف ياباني** وممنوع خلط حروف إنجليزية داخل كلمة عربية.
- **لا تضف أي هاشتاقات (`#`) ولا أي روابط خارجية نهائياً** (ولا تكتب اسم القناة بنفسك، بنضيفه تلقائياً في سطر مستقل).
- أخرج نص التغريدة فقط بدون علامات تنصيص أو شرح.

معلومات المونتاج:
- الأنمي: {anime_name_ar} ({anime_name_en})
- انطباع الجمهور في التعليقات: {vibe_summary}
"""

    parts: list[Any] = [prompt]
    for frame_bytes in frames:
        parts.append(types.Part.from_bytes(data=frame_bytes, mime_type="image/jpeg"))

    body = call_gemini_with_retry(client, model_name, parts).strip().strip('"').strip("'")
    if not body or body.upper().startswith("SKIP"):
        return None

    body = re.sub(r"(?:^|\s)#[\w\u0600-\u06FF]+", "", body)
    body = URL_RE.sub("", body).strip()

    if JAPANESE_CHAR_RE.search(body) or MIXED_WORD_RE.search(body):
        clean_prompt = (
            "أعد كتابة النص التالي بإزالة أي أحرف يابانية أو تداخل حروف إنجليزية داخل كلمات عربية، "
            "وبدون أي هاشتاقات أو روابط. أخرج النص النهائي فقط:\n\n"
            f"{body}"
        )
        cleaned = call_gemini_with_retry(client, model_name, clean_prompt).strip().strip('"').strip("'")
        if cleaned and not cleaned.upper().startswith("SKIP"):
            body = URL_RE.sub("", re.sub(r"(?:^|\s)#[\w\u0600-\u06FF]+", "", cleaned)).strip()

    # Append creator name credit on a clean separate line (NO YouTube link)
    if credit_line and not JAPANESE_CHAR_RE.search(credit_line):
        max_body_len = 270 - len(credit_line) - 2
        if len(body) > max_body_len:
            body = body[: max_body_len - 3].rstrip() + "..."
        tweet = f"{body}\n\n{credit_line}"
    else:
        tweet = body[:272].rstrip() + "..." if len(body) > 275 else body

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
            files={"media": ("amv.mp4", chunk, "video/mp4")},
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

    for _ in range(30):
        if not proc_info:
            break
        state = proc_info.get("state")
        if state == "succeeded":
            break
        if state == "failed":
            raise RuntimeError(f"X video processing failed: {proc_info}")
        wait_secs = int(proc_info.get("check_after_secs", 4))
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
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    parser = argparse.ArgumentParser(description="YouTube Trending Fresh AMV Bot for X")
    parser.add_argument("--dry-run", action="store_true", help="Inspect comments, download AMV, and generate tweet without posting.")
    args = parser.parse_args()

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = load_posted_clips()
    today_count = sum(1 for item in history if item.get("date") == today_utc)

    if not args.dry_run and today_count >= MAX_CLIPS_PER_DAY:
        print(f"Daily clip cap reached ({today_count}/{MAX_CLIPS_PER_DAY}). Skipping.")
        return 0

    posted_youtube_ids = {str(item.get("youtube_id", "")) for item in history if item.get("youtube_id")}

    with tempfile.TemporaryDirectory() as tmp:
        root_tmp = Path(tmp)
        cookies_file = get_yt_cookies_file(root_tmp)

        for tier_name, sp_code, max_age_days, queries in SEARCH_TIERS:
            print(f"\n=== Searching YouTube tier: {tier_name} (max age {max_age_days}d) ===")
            candidates = discover_trending_youtube_amvs(sp_code, queries, posted_youtube_ids, cookies_file)
            print(f"Found {len(candidates)} fresh AMV candidates in {tier_name}.")

            for cand in candidates[:8]:
                vid_id = cand["youtube_id"]
                print(
                    f"\nEvaluating: '{cand['video_title']}' "
                    f"({cand['duration']:.0f}s, {cand['view_count']:,} views, {cand['youtube_url']})"
                )

                meta = fetch_video_metadata_and_comments(cand["youtube_url"], cookies_file)
                if not meta:
                    continue

                if not is_fresh_upload(meta["upload_date"], max_age_days):
                    print(f"Skipping older video (upload_date={meta['upload_date']}).")
                    continue

                views = max(1, meta["view_count"])
                likes = meta["like_count"]
                like_ratio = likes / views if likes > 0 else 0.0
                if likes > 0 and like_ratio < MIN_LIKE_RATIO:
                    print(f"Like ratio too low ({like_ratio:.2%} < {MIN_LIKE_RATIO:.0%}). Skipping.")
                    continue

                if len(meta["comments"]) < MIN_COMMENTS_REQUIRED:
                    print(f"Too few comments ({len(meta['comments'])} < {MIN_COMMENTS_REQUIRED}). Skipping.")
                    continue

                try:
                    verdict = evaluate_amv_comments_with_gemini(cand, meta)
                except Exception as exc:
                    msg = str(exc)
                    if any(code in msg for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")):
                        print(f"Gemini overloaded after retries. Exiting cleanly: {exc}")
                        return 0
                    print(f"Comment analysis failed: {exc}")
                    continue

                if not verdict or not verdict.get("approved"):
                    reason = (verdict or {}).get("reason", "not approved")
                    print(f"Rejected by comment sentiment gate: {reason}")
                    continue

                anime_en = str(verdict.get("anime_name_en") or "Anime").strip()
                anime_ar = str(verdict.get("anime_name_ar") or anime_en).strip()
                vibe_summary = str(verdict.get("vibe_summary") or "").strip()
                channel_name = meta["channel"] or cand["channel"]
                print(f"Approved by comments! Anime: {anime_en} | Reason: {verdict.get('reason', '')}")

                item_dir = root_tmp / f"vid_{vid_id}"
                item_dir.mkdir(parents=True, exist_ok=True)

                try:
                    clip_path = download_full_amv(cand["youtube_url"], item_dir, cookies_file)
                    frames = extract_key_frames(clip_path, item_dir)
                    if not frames:
                        print("No frames extracted, skipping.")
                        continue

                    tweet_text = generate_amv_tweet(anime_en, anime_ar, vibe_summary, channel_name, frames)
                    if not tweet_text:
                        print(f"Skipped by Gemini visual safety gate: {cand['video_title']}")
                        posted_youtube_ids.add(vid_id)
                        history.append(
                            {
                                "youtube_id": vid_id,
                                "title": anime_en,
                                "video_title": cand["video_title"],
                                "channel": channel_name,
                                "date": "",
                                "tweet": "",
                            }
                        )
                        save_posted_clips(history)
                        continue

                    print(f"Full AMV ready ({clip_path.stat().st_size:,} bytes)")
                    print(f"Tweet:\n{tweet_text}")

                    if args.dry_run:
                        print("\n[Dry Run] Skipping X video upload and publish.")
                        return 0

                    access_token = refresh_x_oauth2_tokens()
                    media_id = upload_video_v2(clip_path, access_token)
                    tweet_id = post_tweet_v2(tweet_text, media_id, access_token)
                    print(f"\nPublished trending YouTube AMV successfully! Tweet ID: {tweet_id}")

                    history.append(
                        {
                            "youtube_id": vid_id,
                            "title": anime_en,
                            "video_title": cand["video_title"],
                            "channel": channel_name,
                            "upload_date": meta["upload_date"],
                            "date": today_utc,
                            "tweet": tweet_text,
                        }
                    )
                    save_posted_clips(history)
                    return 0
                except (subprocess.CalledProcessError, ValueError) as exc:
                    print(f"Download/convert failed for {cand['video_title']}: {exc}")
                    continue
                except Exception as exc:
                    msg = str(exc)
                    if any(code in msg for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")):
                        print(f"Gemini overloaded after retries. Exiting cleanly: {exc}")
                        return 0
                    print(f"Error processing {cand['video_title']}: {exc}")
                    continue

    print("Could not find/process a qualifying fresh trending YouTube AMV in this run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
