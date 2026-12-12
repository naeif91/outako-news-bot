#!/usr/bin/env python3
"""
Live Japanese & Global Anime News Bot for X (Twitter) — Trends & Portal Edition.

Sources:
  1. Comic Natalie (Japanese)
  2. Anime! Anime! (Japanese)
  3. MyAnimeList News
  4. Anime News Network (News)
  + Live AniList Trending Anime Radar (GraphQL API)

Behavior:
  - Reads growth & priority settings from bot_config.json (managed via GitHub Pages Portal).
  - Pulls live trending anime from AniList to automatically prioritize viral/trending franchises.
  - Collects all unposted anime news from the last QUEUE_WINDOW_HOURS across all 4 sources.
  - Ranks unposted candidates using Gemini strictly by priority:
      0) Boosted keywords from bot_config.json & live AniList Trending anime
      1) High-rated / major popular anime (MAL top & major franchises)
      2) Renowned high-rated animation studios (MAPPA, ufotable, Madhouse, KyoAni, Wit, etc.)
      3) Other genuine anime announcements (preferring fresher items on ties)
  - Filters out NSFW/hentai/ecchi, merch/goods, photobooks, live-action, and video games,
    and avoids duplicate coverage of the same story across different sources.
  - Publishes the #1 selected item with its official image via X API v2 (OAuth 2.0).
  - Exports live dashboard data to docs/data.json for the GitHub Pages Portal.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import io
import json
import mimetypes
import os
import re
import sys
from datetime import datetime, timedelta, timezone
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
    ("MyAnimeList", "https://myanimelist.net/rss/news.xml"),
    ("Anime News Network", "https://www.animenewsnetwork.com/news/rss.xml?ann-edition=w"),
]

ANILIST_GRAPHQL_URL = "https://graphql.anilist.co"

ANIME_KEYWORDS = (
    # Japanese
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
    # English (MAL / ANN)
    "anime",
    "season",
    "trailer",
    "promo video",
    "teaser",
    "key visual",
    "film",
    "movie",
    "ova",
    "ona",
    "premiere",
    "debut",
    "casts",
    "reveals",
    "streams",
)

# Checked on RSS title + summary only (never full page footer)
EXCLUDE_KEYWORDS = (
    # Japanese merch, shops, photobooks, stage plays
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
    "写真集",
    "フォトブック",
    "舞台",
    "ミュージカル",
    "朗読劇",
    "ライブ",
    "コンサート",
    "トークイベント",
    "握手会",
    # English non-anime promos, games, live-action, merch
    "live-action",
    "stage play",
    "musical",
    "figure",
    "merch",
    "merchandise",
    "nendoroid",
    "pop-up shop",
    "collab cafe",
    "steam release",
    "ps5",
    "nintendo switch",
    "xbox",
    "smartphone game",
    "mobile game",
    "manga review",
    "blu-ray",
    "english dub cast",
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
    "hentai",
    "ecchi",
    "nsfw",
    "adult anime",
    "erotic",
    "gravure",
    "swimsuit",
)

REQUEST_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )
}

BASE_DIR = Path(__file__).resolve().parent
POSTED_FILE = BASE_DIR / "posted_urls.json"
CONFIG_FILE = BASE_DIR / "bot_config.json"
PORTAL_DATA_FILE = BASE_DIR / "docs" / "data.json"
NEW_REFRESH_TOKEN_FILE = BASE_DIR / ".new_refresh_token"
MAX_STORED_ITEMS = 400
MAX_IMAGE_BYTES = 4_800_000  # Safely under X's 5 MB image cap

DEFAULT_CONFIG: dict[str, Any] = {
    "max_tweets_per_day": int(os.environ.get("MAX_TWEETS_PER_DAY", "15")),
    "queue_window_hours": int(os.environ.get("QUEUE_WINDOW_HOURS", "72")),
    "tweet_style": "viral_hook",
    "enable_anilist_trends": True,
    "boost_keywords": [
        "One Piece",
        "Jujutsu Kaisen",
        "Solo Leveling",
        "Chainsaw Man",
        "Demon Slayer",
        "Frieren",
        "Dandadan",
        "Sakamoto Days",
        "Bleach",
        "Attack on Titan",
    ],
    "extra_exclude_keywords": [],
    "custom_hashtags": ["#انمي", "#اخبار_الانمي"],
}

YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:embed/|watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
MIXED_WORD_RE = re.compile(r"[\u0600-\u06FF][A-Za-z]|[A-Za-z][\u0600-\u06FF]")


def load_bot_config() -> dict[str, Any]:
    """Load growth/priority settings from bot_config.json with safe defaults."""
    cfg = dict(DEFAULT_CONFIG)
    if not CONFIG_FILE.exists():
        return cfg
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in (
                "max_tweets_per_day",
                "queue_window_hours",
                "tweet_style",
                "enable_anilist_trends",
                "boost_keywords",
                "extra_exclude_keywords",
                "custom_hashtags",
            ):
                if key in raw and raw[key] is not None:
                    cfg[key] = raw[key]
    except (json.JSONDecodeError, OSError):
        pass
    cfg["max_tweets_per_day"] = max(1, min(50, int(cfg.get("max_tweets_per_day", 15))))
    cfg["queue_window_hours"] = max(6, min(168, int(cfg.get("queue_window_hours", 72))))
    return cfg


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
                normalized.append({"url": entry, "date": "", "title": "", "source": "", "tweet": "", "image_hash": ""})
            elif isinstance(entry, dict) and entry.get("url"):
                normalized.append(
                    {
                        "url": str(entry["url"]),
                        "date": str(entry.get("date", "")),
                        "title": str(entry.get("title", "")),
                        "source": str(entry.get("source", "")),
                        "tweet": str(entry.get("tweet", "")),
                        "image_hash": str(entry.get("image_hash", "")),
                    }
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


def fetch_anilist_trending(limit: int = 16) -> list[dict[str, Any]]:
    """Fetch currently trending anime from AniList public GraphQL API."""
    query = """
    query ($perPage: Int) {
      Page(page: 1, perPage: $perPage) {
        media(type: ANIME, sort: TRENDING_DESC, isAdult: false) {
          id
          title {
            romaji
            english
          }
          averageScore
          popularity
          trending
          status
          siteUrl
          coverImage {
            large
          }
        }
      }
    }
    """
    try:
        resp = requests.post(
            ANILIST_GRAPHQL_URL,
            json={"query": query, "variables": {"perPage": limit}},
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            timeout=15,
        )
        resp.raise_for_status()
        media_list = resp.json().get("data", {}).get("Page", {}).get("media", [])
        results: list[dict[str, Any]] = []
        for m in media_list:
            title_obj = m.get("title") or {}
            title = title_obj.get("english") or title_obj.get("romaji") or ""
            if not title:
                continue
            results.append(
                {
                    "title": str(title),
                    "romaji": str(title_obj.get("romaji") or title),
                    "score": m.get("averageScore") or 0,
                    "popularity": m.get("popularity") or 0,
                    "trending": m.get("trending") or 0,
                    "status": str(m.get("status") or ""),
                    "cover": str((m.get("coverImage") or {}).get("large") or ""),
                    "url": str(m.get("siteUrl") or ""),
                }
            )
        return results
    except Exception as exc:
        print(f"AniList trending fetch skipped: {exc}")
        return []


def parse_entry_timestamp(entry: Any) -> datetime:
    """Extract publication timestamp in UTC, defaulting to now if unavailable."""
    for attr in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, attr, None)
        if parsed:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass
    return datetime.now(timezone.utc)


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
            if (
                candidate.startswith("http")
                and "logo" not in candidate.lower()
                and "default" not in candidate.lower()
            ):
                image_url = candidate
                break

    if not image_url:
        for img in soup.find_all("img", src=True):
            src = str(img["src"]).strip()
            if src.startswith("//"):
                src = "https:" + src
            if (
                src.startswith("http")
                and any(ext in src.lower() for ext in (".jpg", ".jpeg", ".png", ".webp"))
                and not any(bad in src.lower() for bad in ("logo", "icon", "avatar", "banner", "ad"))
            ):
                image_url = src
                break

    youtube_url = extract_youtube_url(soup)
    paragraphs = [p.get_text(" ", strip=True) for p in soup.find_all("p")]
    body_text = " ".join(p for p in paragraphs if len(p) > 25)[:1500]
    return body_text, image_url, youtube_url


def collect_candidate_queue(
    posted_urls: set[str],
    config: dict[str, Any],
    trending_anime: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Collect all unposted anime news from the last queue_window_hours across all feeds."""
    now = datetime.now(timezone.utc)
    cutoff = now - timedelta(hours=int(config["queue_window_hours"]))
    candidates: list[dict[str, Any]] = []
    seen_links: set[str] = set()

    extra_exclude = tuple(
        str(k).strip() for k in config.get("extra_exclude_keywords", []) if str(k).strip()
    )
    all_excludes = EXCLUDE_KEYWORDS + NSFW_KEYWORDS + extra_exclude

    boost_terms = [
        str(k).strip().lower() for k in config.get("boost_keywords", []) if str(k).strip()
    ]
    trending_terms = [
        t["title"].lower() for t in trending_anime if len(t.get("title", "")) >= 4
    ] + [
        t["romaji"].lower() for t in trending_anime if len(t.get("romaji", "")) >= 4
    ]

    for source_name, feed_url in RSS_FEEDS:
        try:
            feed = feedparser.parse(feed_url)
        except Exception:
            continue

        for entry in feed.entries[:30]:
            link = getattr(entry, "link", "").strip()
            title = getattr(entry, "title", "").strip()
            summary = getattr(entry, "summary", "").strip()
            if not link or not title or link in posted_urls or link in seen_links:
                continue

            pub_dt = parse_entry_timestamp(entry)
            if pub_dt < cutoff:
                continue

            combined = f"{title} {summary}"
            combined_lower = combined.lower()
            if not any(kw.lower() in combined_lower for kw in ANIME_KEYWORDS):
                continue
            if any(bad.lower() in combined_lower for bad in all_excludes):
                continue

            is_boosted = any(term in combined_lower for term in boost_terms)
            is_trending = any(term in combined_lower for term in trending_terms)
            age_minutes = max(0, int((now - pub_dt).total_seconds() // 60))
            seen_links.add(link)
            candidates.append(
                {
                    "source": source_name,
                    "title": title,
                    "summary": summary[:300],
                    "link": link,
                    "published_at": pub_dt,
                    "age_minutes": age_minutes,
                    "is_boosted": is_boosted,
                    "is_trending": is_trending,
                }
            )

    # Sort trend/boosted items and freshest first before sending top candidates to AI ranker
    candidates.sort(
        key=lambda item: (item["is_boosted"] or item["is_trending"], item["published_at"]),
        reverse=True,
    )
    return candidates


def rank_candidates_by_priority(
    candidates: list[dict[str, Any]],
    recent_posted_titles: list[str],
    config: dict[str, Any],
    trending_anime: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Use Gemini to rank candidate news strictly by:
      0) Boosted keywords from bot_config.json & live AniList Trending anime
      1) High-rated / major popular anime
      2) Renowned high-rated animation studios
      3) Other genuine anime news (fresher preferred on ties)
    """
    if not candidates:
        return []

    pool = candidates[:18]
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    lines = []
    for idx, item in enumerate(pool):
        badge = ""
        if item.get("is_boosted") or item.get("is_trending"):
            badge = " [TRENDING/BOOST]"
        lines.append(
            f"[{idx}]{badge} ({item['source']} | قبل {item['age_minutes']} دقيقة) "
            f"{item['title']} — {item['summary'][:140]}"
        )

    recent_block = (
        "\n".join(f"- {t}" for t in recent_posted_titles[-25:] if t)
        or "لا يوجد"
    )
    trending_names = ", ".join(t["title"] for t in trending_anime[:12]) or "غير متاح"
    boost_names = ", ".join(str(k) for k in config.get("boost_keywords", [])[:15]) or "لا يوجد"

    prompt = f"""أنت رئيس تحرير حساب أخبار أنمي احترافي يهدف للنمو السريع والانتشار على إكس (X).
لديك قائمة أخبار مرشحة للنشر الآن. رتب أرقام الأخبار الصالحة فقط من الأعلى أولوية إلى الأقل وفق القواعد التالية بالضبط:

1. **الأولوية القصوى (تريند وأولوية مخصصة):** أخبار الأنميات المتصدرة حالياً في التريند العالمي ({trending_names}) أو الأنميات المختارة في قائمة الأولوية ({boost_names}).
2. **الأولوية الأولى:** أخبار الأنميات ذات التقييم العالي والشعبية الكبيرة (مثل أعمال Top MyAnimeList والمواسم والأفلام المنتظرة).
3. **الأولوية الثانية:** أخبار أعمال من استوديوهات ذات تقييم وسمعة عالية (مثل MAPPA, ufotable, Madhouse, Kyoto Animation, Wit Studio, CloverWorks, Bones, A-1 Pictures, Science SARU, Production I.G, Sunrise, Trigger, Shaft, Toei Animation).
4. **الأولوية الثالثة:** باقي أخبار الأنمي الفعلية (مسلسل جديد، موسم، فيلم، عرض تشويقي، ملصق رسمي، موعد عرض).
5. **عند تساوي الأولوية:** قدّم الخبر الأحدث (الأقل دقائق).

**استبعد تماماً (لا تضع رقمه في القائمة):**
- أي محتوى للبالغين أو هنتاي (Hentai) أو إيتشي (Ecchi) أو R18 أو جرافيا/ملابس سباحة.
- البضائع والمجسمات والمتاجر والمقاهي وألبومات الصور والمسرحيات وألعاب الفيديو وأفلام التمثيل الحي (Live-Action).
- أي خبر يغطي **نفس الأنمي ونفس الحدث** لأحد الأخبار المنشورة مؤخراً أدناه، **حتى لو اختلف الاسم بين الياباني والروماجي والإنجليزي** (مثلاً `ふつうの軽音部` و `Futsuu no Keionbu` و `Girl Meets Rock!` هي كلها نفس الأنمي بالضبط).

- **ممنوع تكرار نفس الأنمي داخل القائمة المرشحة نفسها:** إذا وُجد خبران أو أكثر يغطيان نفس العمل ونفس الحدث (حتى لو اختلف العنوان بين الإنجليزية والروماجي واليابانية)، أدرج رقماً **واحداً فقط** في `ranked_ids` واستبعد الباقي.

الأخبار المنشورة مؤخراً (لتجنب تكرار نفس الخبر من مصدر آخر):
{recent_block}

الأخبار المرشحة:
{chr(10).join(lines)}

أخرج JSON فقط بهذا الشكل (مصفوفة أرقام مرتبة من الأهم للأقل، أو مصفوفة فارغة [] إن لم يوجد خبر صالح):
{{"ranked_ids": [0, 3, 1]}}
"""

    try:
        response = client.models.generate_content(model=model_name, contents=prompt)
        raw_text = (response.text or "").strip()
        match = re.search(r"\{.*\}", raw_text, re.DOTALL)
        if match:
            parsed = json.loads(match.group(0))
            ranked_ids = parsed.get("ranked_ids", [])
            ordered = [
                pool[i]
                for i in ranked_ids
                if isinstance(i, int) and 0 <= i < len(pool)
            ]
            if ordered:
                return ordered
            if isinstance(ranked_ids, list) and len(ranked_ids) == 0:
                return []
    except Exception as exc:
        print(f"Priority ranking fallback (using recency order): {exc}")

    return pool


def compute_image_dhash(image_bytes: bytes, hash_size: int = 8) -> str:
    """Compute a 64-bit perceptual difference hash (dHash) using Pillow to catch duplicate posters across sites."""
    with Image.open(io.BytesIO(image_bytes)) as img:
        gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.LANCZOS)
        pixels = list(gray.getdata())
    bits = 0
    for row in range(hash_size):
        row_start = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[row_start + col] > pixels[row_start + col + 1] else 0)
    return f"{bits:016x}"


def is_similar_image_hash(new_hash: str, existing_hashes: list[str], max_distance: int = 10) -> bool:
    """Return True if new_hash visually matches any previously posted image hash."""
    if not new_hash:
        return False
    try:
        new_int = int(new_hash, 16)
    except ValueError:
        return False
    for old_hash in existing_hashes:
        if not old_hash:
            continue
        try:
            old_int = int(old_hash, 16)
        except ValueError:
            continue
        if (new_int ^ old_int).bit_count() <= max_distance:
            return True
    return False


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


def generate_brief_arabic_tweet(
    news_item: dict[str, Any],
    config: dict[str, Any],
    recent_posted_context: list[str] | None = None,
) -> str | None:
    """
    Use Gemini API to validate safety/relevance and write an engaging, brief Arabic tweet.
    Returns None if the news item is NSFW/hentai/ecchi or not genuine anime news.
    """
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    style = str(config.get("tweet_style", "viral_hook"))
    base_hashtags = " و ".join(config.get("custom_hashtags") or ["#انمي", "#اخبار_الانمي"])

    if style == "viral_hook":
        style_rule = (
            "- ابدأ بهوك إخباري قوي وجذاب للانتباه (مثل «عاجل | ...» للأخبار الكبرى أو «رسمياً | ...» للإعلانات)، "
            "ثم اختم بسؤال تفاعلي قصير جداً (3 إلى 4 كلمات مثل «متحمسين له؟» أو «توقعاتكم للموسم؟») فقط إذا كان الخبر مهماً لرفع الردود والتفاعل."
        )
    elif style == "clean_breaking":
        style_rule = (
            "- ابدأ بصيغة إخبارية حاسمة مثل «رسمياً | ...» أو «الكشف عن | ...» مع إبراز أهم تفصيلة (موعد العرض أو الاستوديو) بدون أسئلة."
        )
    else:
        style_rule = (
            "- ادخل في الخبر مباشرة بأسلوب إخباري سريع ومختصر جداً (مثل: «رسمياً: ...» أو «الكشف عن ...»)."
        )

    max_chars = 165 if news_item.get("youtube_url") else 210
    prompt = f"""أنت محرر أخبار أنمي محترف على منصة إكس (تويتر).

أولاً — الفحص الإلزامي قبل الكتابة:
إذا كان الخبر التالي يتعلق بأي من الحالات التالية، أخرج كلمة `SKIP` فقط دون أي نص آخر:
1. أي محتوى للبالغين أو هنتاي (Hentai) أو إيتشي (Ecchi) أو إيحاءات جنسية أو ملابس سباحة/جرافيا أو تصنيف R18.
2. بضائع أو منتجات أو مجسمات أو متاجر أو مقاهي تعاونية أو ألعاب فيديو أو أفلام تمثيل حي (Live-Action).
3. ألبومات صور لمؤدي الأصوات أو حفلات غنائية أو مسرحيات.
4. إذا كان هذا الخبر مكرراً ويغطي **نفس الأنمي ونفس الإعلان** لأحد الأخبار المنشورة مؤخراً أدناه (حتى لو اختلف الاسم بين الياباني والروماجي والإنجليزي مثل `Futsuu no Keionbu` و `Girl Meets Rock!`).

الأخبار المنشورة مؤخراً (أخرج `SKIP` فوراً لو كان الخبر الحالي تكراراً لأي منها):
{chr(10).join(f"- {x}" for x in (recent_posted_context or [])[-20:]) or "لا يوجد"}

ثانياً — إذا كان خبر أنمي حقيقي وآمن (مسلسل أنمي، موسم جديد، فيلم أنمي، عرض تشويقي، ملصق رسمي، موعد عرض، طاقم عمل):
اكتب تغريدة عربية واحدة **مختصرة ومباشرة** (بحد أقصى {max_chars} حرفاً شامل الهاشتاقات):
{style_rule}
- اكتب أسماء الأنميات والاستوديوهات والأشخاص بالإنجليزية بشكل صحيح وواضح (مثل `Overlord` أو `MAPPA`)، ولا تخلط حروفاً إنجليزية داخل كلمة عربية.
- **ممنوع منعاً باتاً كتابة أي حرف ياباني (كانجي أو هيراغانا أو كاتاكانا)** في التغريدة.
- في سطر جديد بنهاية التغريدة أضف **2 إلى 3 هاشتاقات فقط**: دائماً {base_hashtags} وهاشتاق ثالث باسم العمل بالإنجليزي بدون مسافات إن وُجد.
- لا تضف روابط ولا إيموجي مبالغ فيه، وأخرج نص التغريدة النهائي فقط دون علامات تنصيص أو شرح.

المصدر: {news_item["source"]}
العنوان: {news_item["title"]}
التفاصيل: {news_item["summary"]} {news_item.get("body", "")[:700]}
"""

    response = client.models.generate_content(model=model_name, contents=prompt)
    tweet = (response.text or "").strip().strip('"').strip("'")

    if not tweet or tweet.upper().startswith("SKIP"):
        return None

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


def export_portal_data(
    history: list[dict[str, str]],
    config: dict[str, Any],
    trending_anime: list[dict[str, Any]],
    queue_items: list[dict[str, Any]],
    today_utc: str,
) -> None:
    """Export live bot telemetry, trends, queue, and history to docs/data.json for GitHub Pages."""
    PORTAL_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    today_tweets = sum(1 for item in history if item.get("date") == today_utc)
    recent_posts = [item for item in history if item.get("date")][-30:][::-1]

    queue_preview = []
    for item in queue_items[:15]:
        queue_preview.append(
            {
                "source": item.get("source", ""),
                "title": item.get("title", ""),
                "link": item.get("link", ""),
                "age_minutes": item.get("age_minutes", 0),
                "is_boosted": bool(item.get("is_boosted", False)),
                "is_trending": bool(item.get("is_trending", False)),
            }
        )

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "today_utc": today_utc,
        "today_tweets": today_tweets,
        "max_tweets_per_day": int(config["max_tweets_per_day"]),
        "queue_count": len(queue_items),
        "sources": [name for name, _ in RSS_FEEDS],
        "trending_anime": trending_anime[:16],
        "queue_preview": queue_preview,
        "recent_posts": recent_posts,
        "config": config,
    }
    PORTAL_DATA_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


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
    parser = argparse.ArgumentParser(description="Live Anime News Bot — Trends & Portal Edition")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch, rank, and generate tweet without posting to X.",
    )
    args = parser.parse_args()

    config = load_bot_config()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = load_posted_history()
    today_count = sum(1 for item in history if item.get("date") == today_utc)

    trending_anime = fetch_anilist_trending() if config.get("enable_anilist_trends", True) else []
    posted_urls = {item["url"] for item in history}
    candidates = collect_candidate_queue(posted_urls, config, trending_anime)
    print(f"AniList trending loaded: {len(trending_anime)}")
    print(f"Queue candidates found across {len(RSS_FEEDS)} sources: {len(candidates)}")

    if not args.dry_run and today_count >= int(config["max_tweets_per_day"]):
        print(f"Daily cap reached ({today_count}/{config['max_tweets_per_day']}). Skipping.")
        export_portal_data(history, config, trending_anime, candidates, today_utc)
        return 0

    if not candidates:
        print("No new anime news candidates found.")
        if not args.dry_run:
            export_portal_data(history, config, trending_anime, [], today_utc)
        return 0

    recent_context = [
        f"{item.get('title', '')} | {item.get('tweet', '').splitlines()[0] if item.get('tweet') else ''}".strip(" |")
        for item in history
        if item.get("date")
    ]
    recent_image_hashes = [item.get("image_hash", "") for item in history[-60:] if item.get("image_hash")]
    ranked = rank_candidates_by_priority(candidates, recent_context, config, trending_anime)
    print(f"Ranked eligible candidates: {len(ranked)}")

    selected_item: dict[str, Any] | None = None
    tweet_text: str | None = None
    selected_image_bytes: bytes | None = None
    selected_mime_type: str = "image/jpeg"
    selected_image_hash: str = ""
    skipped_any = False

    for item in ranked[:12]:
        try:
            body_text, image_url, youtube_url = fetch_article_details(item["link"])
        except requests.RequestException:
            continue
        if not image_url:
            continue
        if any(bad.lower() in body_text.lower() for bad in NSFW_KEYWORDS):
            print(f"Skipped (NSFW keyword in body): {item['link']}")
            history.append({"url": item["link"], "date": "", "title": item["title"], "source": item["source"], "tweet": "", "image_hash": ""})
            skipped_any = True
            continue

        try:
            img_bytes, img_mime = download_and_prepare_image(image_url)
            img_hash = compute_image_dhash(img_bytes)
        except Exception as exc:
            print(f"Skipped (image fetch failed): {item['link']} ({exc})")
            continue

        if is_similar_image_hash(img_hash, recent_image_hashes):
            print(f"Skipped (duplicate poster visual hash {img_hash}): {item['link']}")
            history.append({"url": item["link"], "date": "", "title": item["title"], "source": item["source"], "tweet": "", "image_hash": img_hash})
            skipped_any = True
            continue

        item["body"] = body_text
        item["image_url"] = image_url
        item["youtube_url"] = youtube_url

        candidate_tweet = generate_brief_arabic_tweet(item, config, recent_context)
        if candidate_tweet is None:
            print(f"Skipped (filtered by safety/relevance/duplicate gate): {item['link']}")
            history.append({"url": item["link"], "date": "", "title": item["title"], "source": item["source"], "tweet": "", "image_hash": img_hash})
            skipped_any = True
            continue

        selected_item = item
        tweet_text = candidate_tweet
        selected_image_bytes = img_bytes
        selected_mime_type = img_mime
        selected_image_hash = img_hash
        break

    if not selected_item or not tweet_text or not selected_image_bytes:
        if not args.dry_run:
            if skipped_any:
                save_posted_history(history)
            export_portal_data(history, config, trending_anime, ranked, today_utc)
        print("No eligible safe anime news found.")
        return 0

    image_bytes, mime_type = selected_image_bytes, selected_mime_type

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

    history.append(
        {
            "url": selected_item["link"],
            "date": today_utc,
            "title": selected_item["title"],
            "source": selected_item["source"],
            "tweet": tweet_text,
            "image_hash": selected_image_hash,
        }
    )
    save_posted_history(history)
    remaining_queue = [c for c in ranked if c["link"] != selected_item["link"]]
    export_portal_data(history, config, trending_anime, remaining_queue, today_utc)
    return 0


if __name__ == "__main__":
    sys.exit(main())
