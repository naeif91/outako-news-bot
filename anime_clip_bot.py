#!/usr/bin/env python3
"""
Trending Anime 12-Second Clip Bot for X (Twitter).

Workflow:
  1. Fetches currently trending anime (all genres, SFW only) from AniList GraphQL API
     that have an official YouTube trailer/PV.
  2. Picks the top unposted trending anime (tracked in posted_clips.json).
  3. Downloads and slices a crisp 12-second highlight clip (H.264/AAC MP4) via yt-dlp + ffmpeg.
  4. Extracts 4 key frames from the 12-second clip and sends them to Gemini Vision
     to analyze the visual scenes and write an engaging, natural Arabic tweet (link-free, hashtag-free).
  5. Uploads the 12-second MP4 natively via X API v2 chunked tweet_video upload and posts it.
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
from datetime import datetime, timezone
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
CLIP_START_SECONDS = int(os.environ.get("CLIP_START_SECONDS", "15"))

JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
MIXED_WORD_RE = re.compile(r"[\u0600-\u06FF][A-Za-z]|[A-Za-z][\u0600-\u06FF]")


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


def fetch_trending_anime_with_trailers(limit: int = 30) -> list[dict[str, Any]]:
    """Fetch trending SFW anime across all genres from AniList that have official YouTube trailers."""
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
          description(asHtml: false)
          studios(isMain: true) {
            nodes {
              name
            }
          }
          trailer {
            id
            site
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
        trailer = m.get("trailer") or {}
        if trailer.get("site") != "youtube" or not trailer.get("id"):
            continue
        genres = [str(g) for g in (m.get("genres") or [])]
        if any(g.lower() in ("hentai", "ecchi") for g in genres):
            continue
        title_obj = m.get("title") or {}
        title = str(title_obj.get("english") or title_obj.get("romaji") or "").strip()
        if not title:
            continue
        studios = [n.get("name", "") for n in (m.get("studios") or {}).get("nodes", []) if n.get("name")]
        desc = re.sub(r"<[^>]+>", " ", str(m.get("description") or "")).strip()
        candidates.append(
            {
                "anilist_id": str(m["id"]),
                "title": title,
                "romaji": str(title_obj.get("romaji") or title),
                "genres": genres,
                "score": m.get("averageScore") or 0,
                "studio": studios[0] if studios else "",
                "description": desc[:500],
                "youtube_id": str(trailer["id"]),
                "youtube_url": f"https://www.youtube.com/watch?v={trailer['id']}",
            }
        )
    return candidates


def download_and_slice_clip(youtube_url: str, work_dir: Path) -> Path:
    """Download YouTube trailer via yt-dlp and slice a crisp 12-second H.264/AAC MP4 via ffmpeg."""
    raw_path = work_dir / "source.mp4"
    clip_path = work_dir / "clip_12s.mp4"

    cmd = [
        "yt-dlp",
        "--no-playlist",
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

    # Optional YouTube cookies from GitHub Secret (YT_COOKIES) if YouTube challenges runner IP
    yt_cookies = os.environ.get("YT_COOKIES", "").strip()
    if yt_cookies:
        cookies_file = work_dir / "cookies.txt"
        cookies_file.write_text(yt_cookies, encoding="utf-8")
        cmd.extend(["--cookies", str(cookies_file)])

    cmd.append(youtube_url)
    subprocess.run(cmd, check=True, timeout=180)

    # Probe duration so start offset stays within video bounds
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
    start_sec = CLIP_START_SECONDS if duration > (CLIP_START_SECONDS + CLIP_DURATION_SECONDS + 2) else max(0.0, (duration - CLIP_DURATION_SECONDS) / 2.0)

    # Re-encode to X-compatible H.264 + AAC MP4 (faststart, yuv420p, <= 720p)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-ss",
            f"{start_sec:.2f}",
            "-i",
            str(raw_path),
            "-t",
            str(CLIP_DURATION_SECONDS),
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
            "-c:a",
            "aac",
            "-b:a",
            "128k",
            "-movflags",
            "+faststart",
            str(clip_path),
        ],
        check=True,
        timeout=120,
    )
    return clip_path


def extract_key_frames(clip_path: Path, work_dir: Path) -> list[bytes]:
    """Extract 4 visual keyframes from the 12-second clip for Gemini Vision analysis."""
    frames: list[bytes] = []
    timestamps = (2, 5, 8, 11)
    for idx, ts in enumerate(timestamps):
        out_jpg = work_dir / f"frame_{idx}.jpg"
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-ss",
                str(ts),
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
    """Analyze the 12-second clip frames with Gemini Vision and write an engaging Arabic tweet."""
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    prompt = f"""أنت صانع محتوى أنمي محترف على منصة إكس (تويتر).
شاهد اللقطات الأربع المرفقة من مقطع فيديو مدته 12 ثانية لأنمي متصدر حالياً في التريند العالمي، ثم اكتب تغريدة عربية واحدة قصيرة وجذابة تعبّر عن الأجواء أو المشهد الظاهر في المقطع (مثل جودة التحريك، الإخراج، المشاعر، الأكشن، أو الكوميديا):

القواعد الصارمة:
- إذا ظهرت في اللقطات أي مشاهد غير لائقة أو إيحائية (NSFW/Ecchi)، أخرج كلمة `SKIP` فقط.
- اكتب بأسلوب بشري طبيعي وحماسي يجذب محبي الأنمي للتفاعل والرد (بحد أقصى 200 حرف).
- اذكر اسم الأنمي بشكل واضح (وباسمه العربي المشهور مع الإنجليزي إن وُجد)، ويمكنك ذكر الاستوديو إذا كان مميزاً.
- اختم بسؤال تفاعلي خفيف وقصير (3 إلى 5 كلمات مثل «شرايكم في التحريك؟» أو «من يتابعه هالموسم؟»).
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
    parser = argparse.ArgumentParser(description="Trending Anime 12s Video Clip Bot for X")
    parser.add_argument("--dry-run", action="store_true", help="Slice and generate tweet without posting.")
    args = parser.parse_args()

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = load_posted_clips()
    today_count = sum(1 for item in history if item.get("date") == today_utc)

    if not args.dry_run and today_count >= MAX_CLIPS_PER_DAY:
        print(f"Daily clip cap reached ({today_count}/{MAX_CLIPS_PER_DAY}). Skipping.")
        return 0

    posted_ids = {str(item.get("youtube_id", "")) for item in history} | {
        str(item.get("anilist_id", "")) for item in history
    }

    candidates = fetch_trending_anime_with_trailers(limit=30)
    eligible = [
        c for c in candidates if c["youtube_id"] not in posted_ids and c["anilist_id"] not in posted_ids
    ]
    print(f"Trending anime with trailers: {len(candidates)} | Unposted: {len(eligible)}")
    if not eligible:
        print("No new trending anime clips to post.")
        return 0

    with tempfile.TemporaryDirectory() as tmp:
        work_dir = Path(tmp)
        for anime in eligible[:5]:
            print(f"Trying trending anime: {anime['title']} ({anime['youtube_url']})")
            try:
                clip_path = download_and_slice_clip(anime["youtube_url"], work_dir)
                frames = extract_key_frames(clip_path, work_dir)
                if not frames:
                    print("No frames extracted, skipping.")
                    continue
                tweet_text = generate_clip_tweet(anime, frames)
                if not tweet_text:
                    print(f"Skipped by Gemini safety gate: {anime['title']}")
                    history.append(
                        {
                            "anilist_id": anime["anilist_id"],
                            "youtube_id": anime["youtube_id"],
                            "title": anime["title"],
                            "date": "",
                            "tweet": "",
                        }
                    )
                    save_posted_clips(history)
                    continue

                print(f"Clip ready ({clip_path.stat().st_size} bytes): {anime['title']}")
                print(f"Tweet:\n{tweet_text}")

                if args.dry_run:
                    print("\n[Dry Run] Skipping X video upload and publish.")
                    return 0

                access_token = refresh_x_oauth2_tokens()
                media_id = upload_video_v2(clip_path, access_token)
                tweet_id = post_tweet_v2(tweet_text, media_id, access_token)
                print(f"\nPublished video clip successfully! Tweet ID: {tweet_id}")

                history.append(
                    {
                        "anilist_id": anime["anilist_id"],
                        "youtube_id": anime["youtube_id"],
                        "title": anime["title"],
                        "date": today_utc,
                        "tweet": tweet_text,
                    }
                )
                save_posted_clips(history)
                return 0
            except subprocess.CalledProcessError as exc:
                print(f"Download/slice failed for {anime['title']}: {exc}")
                continue
            except Exception as exc:
                msg = str(exc)
                if any(code in msg for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED")):
                    print(f"Gemini overloaded after retries. Exiting cleanly: {exc}")
                    return 0
                print(f"Error processing {anime['title']}: {exc}")
                continue

    print("Could not process any trending clip in this run.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
