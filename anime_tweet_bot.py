#!/usr/bin/env python3
"""
Live Japanese Anime News Bot for X (Twitter) — OAuth 2.0 Edition.

Checks Japanese anime RSS feeds (Comic Natalie & Anime! Anime!), filters out
merchandise, voice-actor photobooks, stage plays, and any NSFW/hentai/ecchi
content (via both RSS keyword filtering and an AI safety/relevance gate),
extracts the official article image (og:image) and optional YouTube PV/trailer
link, writes an ultra-brief Arabic tweet (with proper English names and 2-3
hashtags), and publishes it via X API v2 using OAuth 2.0.
"""

from __future__ import annotations

import argparse
import base64
import io
import json
import mimetypes
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import feedparser
import requests
from bs4 import BeautifulSoup
from google import genai
from PIL import Image

RSS_FEEDS = [
    ("Comic Natalie", "https://natalie.mu/comic/feed/news"),
    ("Anime! Anime!", "https://animeanime.jp/rss20/index.rdf"),
]

ANIME_KEYWORDS = (
    "アニメ",
    "TVアニメ",
    "劇場版",
    "アニメ映画",
    "PV",
    "キービジュアル",
    "ティザー",
    "制作決定",
    "放送",
    "続編",
    "第2期",
    "第3期",
    "第4期",
    "最終章",
)

# Checked on RSS title + summary only (not full webpage footer text)
EXCLUDE_KEYWORDS = (
    # Merch, goods, shops, events
    "グッズ",
    "ポップアップ",
    "POPUP",
    "POP UP",
    "カフェ",
    "一番くじ",
    "AMNIBUS",
    "フィギュア",
    "アパレル",
    "コラボ",
    "プライズ",
    "ガチャ",
    "カプセルトイ",
    "ぬいぐるみ",
    "アクリルスタンド",
    "タペストリー",
    "ショップ",
    "物販",
    "くじ",
    "ラグマット",
    "ポーチ",
    "パーカー",
    "Tシャツ",
    "予約開始",
    # Voice actor photobooks, stage plays, concerts
    "写真集",
    "フォトブック",
    "舞台",
    "ミュージカル",
    "朗読劇",
    "ライブ",
    "コンサート",
    "トークイベント",
    "握手会",
)

# Strict NSFW / Hentai / 18+ keywords checked on both RSS and article body
NSFW_KEYWORDS = (
    "R18",
    "R-18",
    "18禁",
    "成人向け",
    "アダルト",
    "エロ",
    "ヘンタイ",
    "官能",
    "お色気",
    "水着",
    "グラビア",
    "セクシー",
    "ランジェリー",
    "下着",
    "ティーンズラブ",
)

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}

POSTED_FILE = Path(__file__).with_name("posted_urls.json")
NEW_REFRESH_TOKEN_FILE = Path(__file__).with_name(".new_refresh_token")
MAX_STORED_ITEMS = 300
MAX_IMAGE_BYTES = 4_800_000  # Keep safely under X's 5 MB image cap
MAX_TWEETS_PER_DAY = int(os.environ.get("MAX_TWEETS_PER_DAY", "15"))

YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:embed/|watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
MIXED_WORD_RE = re.compile(r"[\u0600-\u06FF][A-Za-z]|[A-Za-z][\u0600-\u06FF]")


def load_posted_history() -> list[dict[str, str]]:
    if not POSTED_FILE.exists():
        return []
    try:
        data = json.loads(POSTED_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        normalized: list[dict[str, str]] = []
        for entry in data:
            if isinstance(entry, str):
                normalized.append({"url": entry, "date": ""})
            elif isinstance(entry, dict) and entry.get("url"):
                normalized.append(
                    {"url": str(entry["url"]), "date": str(entry.get("date", ""))}
                )
        return normalized
    except (json.JSONDecodeError, OSError):
        return []


def save_posted_history(history: list[dict[str, str]]) -> None:
    trimmed = history[-MAX_STORED_ITEMS:]
    POSTED_FILE.write_text(
        json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def extract_youtube_url(soup: BeautifulSoup) -> str | None:
    """Extract the first official YouTube PV/trailer URL embedded or linked in the article."""
    for iframe in soup.find_all("iframe", src=True):
        match = YOUTUBE_ID_RE.search(str(iframe["src"]))
        if match:
            return f"https://youtu.be/{match.group(1)}"

    for anchor in soup.find_all("a", href=True):
        match = YOUTUBE_ID_RE.search(str(anchor["href"]))
        if match:
            return f"https://youtu.be/{match.group(1)}"

    return None


def fetch_article_details(url: str) -> tuple[str, str | None, str | None]:
    """Fetch article body snippet, primary og:image URL, and optional YouTube trailer URL."""
    resp = requests.get(url, headers=REQUEST_HEADERS, timeout=20)
    resp.raise_for_status()
    soup = BeautifulSoup(resp.text, "html.parser")

    image_url = None
    for attr_name, attr_val in (
        ("property", "og:image"),
        ("name", "twitter:image"),
        ("property", "og:image:secure_url"),
    ):
        tag = soup.find("meta", attrs={attr_name: attr_val})
        if tag and tag.get("content"):
            candidate = str(tag["content"]).strip()
            if candidate.startswith("http") and "logo" not in candidate.lower():
                image_url = candidate
                break

    youtube_url = extract_youtube_url(soup)
    paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
    body_text = " ".join(p for p in paragraphs if len(p) > 25)[:1500]
    return body_text, image_url, youtube_url


def collect_candidate_news(posted_urls: set[str]) -> list[dict[str, Any]]:
    """Collect unposted real anime news candidates (excluding merch/NSFW)."""
    candidates: list[dict[str, Any]] = []

    for source_name, feed_url in RSS_FEEDS:
        feed = feedparser.parse(feed_url)
        for entry in feed.entries[:30]:
            link = getattr(entry, "link", "").strip()
            title = getattr(entry, "title", "").strip()
            summary = getattr(entry, "summary", "").strip()
            if not link or not title or link in posted_urls:
                continue

            combined = f"{title} {summary}"
            if not any(kw in combined for kw in ANIME_KEYWORDS):
                continue
            if any(bad in combined for bad in EXCLUDE_KEYWORDS + NSFW_KEYWORDS):
                continue

            candidates.append(
                {
                    "source": source_name,
                    "title": title,
                    "summary": summary,
                    "link": link,
                }
            )

    return candidates


def download_and_prepare_image(image_url: str) -> tuple[bytes, str]:
    """Download image and ensure it is a valid JPEG/PNG under X's size limit."""
    resp = requests.get(image_url, headers=REQUEST_HEADERS, timeout=25)
    resp.raise_for_status()
    raw = resp.content

    with Image.open(io.BytesIO(raw)) as img:
        img_format = (img.format or "JPEG").upper()
        if img_format not in ("JPEG", "PNG") or len(raw) > MAX_IMAGE_BYTES:
            rgb = img.convert("RGB")
            rgb.thumbnail((1920, 1920))
            buf = io.BytesIO()
            rgb.save(buf, format="JPEG", quality=88, optimize=True)
            return buf.getvalue(), "image/jpeg"

        mime = mimetypes.types_map.get(f".{img_format.lower()}", "image/jpeg")
        return raw, mime


def generate_brief_arabic_tweet(news_item: dict[str, Any]) -> str | None:
    """
    Use Gemini API to validate safety/relevance and write an ultra-brief Arabic tweet.
    Returns None if the news item is NSFW/hentai/ecchi or not genuine anime news.
    """
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    max_chars = 165 if news_item.get("youtube_url") else 210
    prompt = f"""أنت محرر أخبار أنمي مباشر على منصة إكس (تويتر).

أولاً — الفحص الإلزامي قبل الكتابة:
إذا كان الخبر التالي يتعلق بأي من الحالات التالية، أخرج كلمة `SKIP` فقط دون أي نص آخر:
1. أي محتوى للبالغين أو هنتاي (Hentai) أو إيتشي (Ecchi) أو إيحاءات جنسية أو ملابس سباحة/جرافيا أو تصنيف R18.
2. بضائع أو منتجات أو مجسمات أو متاجر أو مقاهي تعاونية أو سحوبات.
3. ألبومات صور لمؤدي الأصوات أو حفلات غنائية أو مسرحيات حية غير مرتبطة بإعلان عمل أنمي.

ثانياً — إذا كان خبر أنمي حقيقي وآمن (مسلسل أنمي، موسم جديد، فيلم أنمي، عرض تشويقي، ملصق رسمي، موعد عرض، طاقم عمل):
اكتب تغريدة عربية واحدة **مختصرة جداً ومباشرة** (بحد أقصى {max_chars} حرفاً شامل الهاشتاقات):
- ادخل في الخبر مباشرة بأسلوب إخباري سريع (مثلاً: «رسمياً: ...» أو «الكشف عن ...» أو «إعلان ...»).
- اكتب أسماء الأنميات والاستوديوهات والأشخاص بالإنجليزية بشكل صحيح وواضح (مثل `Overlord` أو `Toei Animation`)، ولا تخلط حروفاً إنجليزية داخل كلمة عربية.
- **ممنوع منعاً باتاً كتابة أي حرف ياباني (كانجي أو هيراغانا أو كاتاكانا)** في التغريدة.
- في سطر جديد بنهاية التغريدة أضف **2 إلى 3 هاشتاقات فقط**: دائماً `#انمي` و `#اخبار_الانمي` وهاشتاق ثالث باسم العمل بالإنجليزي بدون مسافات إن وُجد.
- لا تضف روابط ولا إيموجي مبالغ فيه، وأخرج نص التغريدة النهائي فقط دون علامات تنصيص أو شرح.

المصدر: {news_item["source"]}
العنوان: {news_item["title"]}
التفاصيل: {news_item["summary"]} {news_item.get("body", "")[:700]}
"""

    response = client.models.generate_content(model=model_name, contents=prompt)
    tweet = (response.text or "").strip().strip('"').strip("'")

    if not tweet or tweet.upper().startswith("SKIP"):
        return None

    # Clean up if any Japanese char or broken Arabic+Latin mixed word slipped through
    if JAPANESE_CHAR_RE.search(tweet) or MIXED_WORD_RE.search(tweet):
        clean_prompt = (
            "أعد كتابة التغريدة التالية بتصحيح أي خطأ إملائي وإزالة أي أحرف يابانية أو تداخل حروف إنجليزية داخل كلمات عربية، "
            "واكتب أسماء الأنميات والشخصيات بالإنجليزية الصحيحة مع الحفاظ على الاختصار والهاشتاقات. "
            "أخرج التغريدة النهائية فقط:\n\n"
            f"{tweet}"
        )
        retry_resp = client.models.generate_content(model=model_name, contents=clean_prompt)
        cleaned = (retry_resp.text or "").strip().strip('"').strip("'")
        if cleaned and not cleaned.upper().startswith("SKIP"):
            tweet = cleaned

    youtube_url = news_item.get("youtube_url")
    if youtube_url:
        suffix = f"\n\nالعرض الرسمي: {youtube_url}"
        if len(tweet) + len(suffix) <= 275:
            tweet = f"{tweet}{suffix}"

    if len(tweet) > 275:
        tweet = tweet[:272].rstrip() + "..."
    return tweet


def refresh_x_oauth2_tokens() -> str:
    """Exchange X_REFRESH_TOKEN for a fresh OAuth 2.0 access token and save rotated refresh token."""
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


def upload_media_v2(image_bytes: bytes, mime_type: str, access_token: str) -> str:
    """Upload image via X API v2 media upload endpoint using OAuth 2.0 Bearer token."""
    ext = "png" if mime_type == "image/png" else "jpg"
    headers = {"Authorization": f"Bearer {access_token}"}

    direct_resp = requests.post(
        "https://api.x.com/2/media/upload",
        headers=headers,
        files={"media": (f"anime_news.{ext}", image_bytes, mime_type)},
        data={"media_category": "tweet_image"},
        timeout=30,
    )
    if direct_resp.ok:
        payload = direct_resp.json()
        media_id = payload.get("data", {}).get("id") or payload.get("media_id_string")
        if media_id:
            return str(media_id)

    # Fallback to chunked X API v2 flow (initialize -> append -> finalize)
    init_resp = requests.post(
        "https://api.x.com/2/media/upload/initialize",
        headers=headers,
        json={
            "media_type": mime_type,
            "total_bytes": len(image_bytes),
            "media_category": "tweet_image",
        },
        timeout=30,
    )
    init_resp.raise_for_status()
    media_id = str(init_resp.json()["data"]["id"])

    append_resp = requests.post(
        f"https://api.x.com/2/media/upload/{media_id}/append",
        headers=headers,
        data={"segment_index": "0"},
        files={"media": (f"anime_news.{ext}", image_bytes, mime_type)},
        timeout=30,
    )
    append_resp.raise_for_status()

    finalize_resp = requests.post(
        f"https://api.x.com/2/media/upload/{media_id}/finalize",
        headers=headers,
        timeout=30,
    )
    finalize_resp.raise_for_status()
    return media_id


def post_tweet_v2(tweet_text: str, media_id: str, access_token: str) -> str:
    """Publish tweet with attached media via X API v2 using OAuth 2.0 Bearer token."""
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
    parser = argparse.ArgumentParser(description="Live Japanese Anime News Tweet Bot")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch news, download image, and generate tweet without posting to X.",
    )
    args = parser.parse_args()

    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = load_posted_history()
    today_count = sum(1 for item in history if item.get("date") == today_utc)

    if not args.dry_run and today_count >= MAX_TWEETS_PER_DAY:
        print(f"Daily cap reached ({today_count}/{MAX_TWEETS_PER_DAY}). Skipping.")
        return 0

    posted_urls = {item["url"] for item in history}
    candidates = collect_candidate_news(posted_urls)
    if not candidates:
        print("No new anime news candidates found.")
        return 0

    selected_item: dict[str, Any] | None = None
    tweet_text: str | None = None
    skipped_any = False

    for item in candidates[:12]:
        try:
            body_text, image_url, youtube_url = fetch_article_details(item["link"])
        except requests.RequestException:
            continue
        if not image_url:
            continue
        if any(bad in body_text for bad in NSFW_KEYWORDS):
            print(f"Skipped (NSFW keyword in body): {item['link']}")
            history.append({"url": item["link"], "date": ""})
            skipped_any = True
            continue

        item["body"] = body_text
        item["image_url"] = image_url
        item["youtube_url"] = youtube_url

        candidate_tweet = generate_brief_arabic_tweet(item)
        if candidate_tweet is None:
            print(f"Skipped (filtered by safety/relevance gate): {item['link']}")
            history.append({"url": item["link"], "date": ""})
            skipped_any = True
            continue

        selected_item = item
        tweet_text = candidate_tweet
        break

    if not selected_item or not tweet_text:
        if skipped_any and not args.dry_run:
            save_posted_history(history)
        print("No eligible safe anime news found.")
        return 0

    image_bytes, mime_type = download_and_prepare_image(selected_item["image_url"])

    print(f"Source: {selected_item['source']}")
    print(f"Article: {selected_item['link']}")
    print(f"Image ({mime_type}, {len(image_bytes)} bytes): {selected_item['image_url']}")
    if selected_item.get("youtube_url"):
        print(f"Trailer: {selected_item['youtube_url']}")
    print(f"Tweet:\n{tweet_text}")

    if args.dry_run:
        print("\n[Dry Run] Skipping X upload and publish.")
        return 0

    access_token = refresh_x_oauth2_tokens()
    media_id = upload_media_v2(image_bytes, mime_type, access_token)
    tweet_id = post_tweet_v2(tweet_text, media_id, access_token)
    print(f"\nPublished successfully! Tweet ID: {tweet_id}")

    history.append({"url": selected_item["link"], "date": today_utc})
    save_posted_history(history)
    return 0


if __name__ == "__main__":
    sys.exit(main())
