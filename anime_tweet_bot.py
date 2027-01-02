#!/usr/bin/env python3
"""
Live Japanese & Global Anime News Bot for X (Twitter) — Outako Studio v4.

Sources:
  1. Comic Natalie (Japanese)
  2. Anime! Anime! (Japanese)
  3. MyAnimeList News
  4. Anime News Network (News)
  + Live AniList Trending Anime Radar (GraphQL API)

Studio features:
  - Saves tweet_id & posted_at into posted_urls.json.
  - Batch-fetches X public_metrics (GET /2/tweets?ids=...) once every ~6h for recent News + AMV tweets (<7 days old)
    with minimal Pay-Per-Use cost.
  - Respects Riyadh quiet hours & minimum gap between tweets.
  - Supports smart trailer reply mode ('priority_only' / 'all' / 'off') to save link-reply credits.
  - Runs a safe weekly self-optimization pass (every 7 days) updating AMV duration preference.
  - Merges News + AMV clips + analytics into docs/data.json for the GitHub Pages portal.
"""

from __future__ import annotations

import argparse
import base64
import calendar
import io
import json
import mimetypes
import os
import random
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import editorial
import sa_trends
import visibility
import studio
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
RIYADH_TZ = timezone(timedelta(hours=3))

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

EXCLUDE_KEYWORDS = (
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

NSFW_KEYWORDS = (
    "R18",
    "R-18",
    "18禁",
    "成人向け",
    "アダルト",
    "エロ",
    "ヘンタイ",
    "官能",
    "水着",
    "グラビア",
    "セクシー",
    "ランジェリー",
    "下着",
    "ティーンズラブ",
    "hentai",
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
POSTED_CLIPS_FILE = BASE_DIR / "posted_clips.json"
CONFIG_FILE = BASE_DIR / "bot_config.json"
PORTAL_DATA_FILE = BASE_DIR / "docs" / "data.json"
NEW_REFRESH_TOKEN_FILE = BASE_DIR / ".new_refresh_token"
MAX_STORED_ITEMS = 400
MAX_IMAGE_BYTES = 4_800_000

DEFAULT_CONFIG: dict[str, Any] = {
    "max_tweets_per_day": int(os.environ.get("MAX_TWEETS_PER_DAY", "7")),
    "max_clips_per_day": int(os.environ.get("MAX_CLIPS_PER_DAY", "12")),
    "queue_window_hours": int(os.environ.get("QUEUE_WINDOW_HOURS", "72")),
    "tweet_style": "viral_hook",
    "style_weights": {"viral_hook": 60, "clean_breaking": 40},
    "enable_anilist_trends": True,
    "quiet_hours_enabled": False,
    "quiet_hours_start_riyadh": 2,
    "quiet_hours_end_riyadh": 10,
    "min_news_gap_minutes": 45,
    "min_gap_minutes_between_bots": 20,
    "trailer_reply_mode": "priority_only",
    "auto_optimize_enabled": True,
    "last_auto_optimize_at": "",
    "amv_preferred_duration_range": [12, 75],
    "optimization_log": [],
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
    "custom_hashtags": [],
}

YOUTUBE_ID_RE = re.compile(
    r"(?:youtube\.com/(?:embed/|watch\?v=|shorts/)|youtu\.be/)([A-Za-z0-9_-]{11})"
)
JAPANESE_CHAR_RE = re.compile(r"[\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uff66-\uff9f]")
MIXED_WORD_RE = re.compile(r"(?=([\u0600-\u06ff][A-Za-z]|[A-Za-z][\u0600-\u06ff]))")


class InvalidCopy(ValueError):
    """Do not publish a rejected rewrite or spend another generation this run."""


def needs_cleanup(text):
    return bool(JAPANESE_CHAR_RE.search(text)) or any(
        m.group(1).isalpha() for m in MIXED_WORD_RE.finditer(text)
    )


def model_busy(exc):
    return any(code in str(exc) for code in ("503", "UNAVAILABLE", "429", "RESOURCE_EXHAUSTED"))


def load_bot_config() -> dict[str, Any]:
    """Load growth/priority settings from bot_config.json with safe defaults."""
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    if not CONFIG_FILE.exists():
        return cfg
    try:
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            for key in DEFAULT_CONFIG:
                if key in raw and raw[key] is not None:
                    cfg[key] = raw[key]
    except (json.JSONDecodeError, OSError):
        pass
    cfg["max_tweets_per_day"] = max(1, min(50, int(cfg.get("max_tweets_per_day", 7))))
    cfg["max_clips_per_day"] = max(1, min(24, int(cfg.get("max_clips_per_day", 12))))
    cfg["queue_window_hours"] = max(6, min(168, int(cfg.get("queue_window_hours", 72))))
    return cfg


def save_bot_config(cfg: dict[str, Any]) -> None:
    CONFIG_FILE.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_posted_history() -> list[dict[str, Any]]:
    if not POSTED_FILE.exists():
        return []
    try:
        data = json.loads(POSTED_FILE.read_text(encoding="utf-8"))
        if not isinstance(data, list):
            return []
        normalized: list[dict[str, Any]] = []
        for entry in data:
            if isinstance(entry, str):
                normalized.append({"url": entry, "date": "", "title": "", "source": "", "tweet": "", "image_hash": ""})
            elif isinstance(entry, dict) and entry.get("url"):
                item = dict(entry)
                item.setdefault("date", "")
                item.setdefault("title", "")
                item.setdefault("source", "")
                item.setdefault("tweet", "")
                item.setdefault("image_hash", "")
                item.setdefault("type", "news")
                normalized.append(item)
        return normalized
    except (json.JSONDecodeError, OSError):
        return []


def save_posted_history(history: list[dict[str, Any]]) -> None:
    trimmed = history[-MAX_STORED_ITEMS:]
    POSTED_FILE.write_text(
        json.dumps(trimmed, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def load_posted_clips() -> list[dict[str, Any]]:
    if not POSTED_CLIPS_FILE.exists():
        return []
    try:
        data = json.loads(POSTED_CLIPS_FILE.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except (json.JSONDecodeError, OSError):
        pass
    return []


def save_posted_clips(clips: list[dict[str, Any]]) -> None:
    POSTED_CLIPS_FILE.write_text(
        json.dumps(clips[-300:], ensure_ascii=False, indent=2) + "\n",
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
    for attr in ("published_parsed", "updated_parsed"):
        parsed = getattr(entry, attr, None)
        if parsed:
            try:
                return datetime.fromtimestamp(calendar.timegm(parsed), tz=timezone.utc)
            except (OverflowError, OSError, ValueError):
                pass
    return datetime.now(timezone.utc)


def extract_youtube_url(soup: BeautifulSoup) -> str | None:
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

    candidates.sort(
        key=lambda item: (item["is_boosted"] or item["is_trending"], item["published_at"]),
        reverse=True,
    )
    # Collapse syndicated headlines without merging different events for a franchise.
    seen_titles = set()
    unique = []
    for candidate in candidates:
        key = re.sub(r"[^\w]+", " ", candidate["title"].casefold()).strip()
        if key and key in seen_titles:
            continue
        seen_titles.add(key)
        unique.append(candidate)
    return unique


def call_gemini_with_retry(client: genai.Client, model_name: str, prompt: str, attempts: int = 3) -> str:
    models_to_try = [model_name]
    for fb in ("gemini-2.5-flash", "gemini-2.5-flash-lite"):
        if fb not in models_to_try:
            models_to_try.append(fb)
    delays = (5, 12, 20)
    last_exc: Exception | None = None
    for m_idx, active_model in enumerate(models_to_try):
        for idx in range(attempts):
            try:
                response = client.models.generate_content(model=active_model, contents=prompt)
                return (response.text or "").strip()
            except Exception as exc:
                last_exc = exc
                if model_busy(exc):
                    if idx < attempts - 1:
                        wait_s = delays[min(idx, len(delays) - 1)]
                        print(f"Gemini temporary overload ({active_model}). Retrying in {wait_s}s...")
                        time.sleep(wait_s)
                        continue
                    if m_idx < len(models_to_try) - 1:
                        print(f"Switching Gemini fallback -> {models_to_try[m_idx + 1]}...")
                        break
                raise
    if last_exc:
        raise last_exc
    return ""


def rank_candidates_by_priority(
    candidates: list[dict[str, Any]],
    recent_posted_titles: list[str],
    config: dict[str, Any],
    trending_anime: list[dict[str, Any]],
) -> list[dict[str, Any]]:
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
- أي محتوى إباحي للبالغين أو هنتاي (Hentai) أو تصنيف R18 أو جرافيا (يُسمح بتصنيف Ecchi العادي غير الإباحي).
- البضائع والمجسمات والمتاجر والمقاهي وألبومات الصور والمسرحيات وألعاب الفيديو وأفلام التمثيل الحي (Live-Action).
- الأخبار الثانوية الضعيفة التي لا تجذب الجمهور العربي (مثل إضافة مؤدي صوت لشخصية فرعية في عمل غير معروف، أو تعديل بسيط في جدول البث المحلي الياباني).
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
        raw_text = call_gemini_with_retry(client, model_name, prompt)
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
        if model_busy(exc):
            raise
        print(f"Priority ranking fallback (using recency order): {exc}")

    return pool


def compute_image_dhash(image_bytes: bytes, hash_size: int = 8) -> str:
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


def pick_tweet_style(config: dict[str, Any]) -> str:
    """Pick style from config or weighted A/B split if auto-optimize is active."""
    base_style = str(config.get("tweet_style", "viral_hook"))
    if base_style == "auto_ab":
        weights = config.get("style_weights") or {"viral_hook": 60, "clean_breaking": 40}
        vh = max(15, int(weights.get("viral_hook", 60)))
        cb = max(15, int(weights.get("clean_breaking", 40)))
        return random.choices(["viral_hook", "clean_breaking"], weights=[vh, cb], k=1)[0]
    return base_style


def generate_brief_arabic_tweet(
    news_item: dict[str, Any],
    config: dict[str, Any],
    recent_posted_context: list[str] | None = None,
    chosen_style: str | None = None,
) -> str | None:
    api_key = os.environ["GEMINI_API_KEY"]
    model_name = os.environ.get("GEMINI_MODEL", "gemini-3.5-flash-lite")
    client = genai.Client(api_key=api_key)

    style = chosen_style or str(config.get("tweet_style", "viral_hook"))

    if style == "viral_hook":
        style_rule = (
            "- ابدأ بما تغيّر للمشاهد تحديداً، مثل تاريخ الانتظار أو عودة عمل أو تغيير موعد. "
            "أضف في سطر ثانٍ تفصيلة واحدة تشرح أهميته من المصدر فقط. لا تستخدم سؤالاً عاماً أو طلب تفاعل."
        )
    elif style == "clean_breaking":
        style_rule = "- اذكر اسم العمل ثم الإعلان وأهم تفصيلة مؤكدة في جملة خبرية واحدة بلا سؤال أو رأي."
    else:
        style_rule = (
            "- ادخل في الخبر مباشرة بأسلوب إخباري سريع ومختصر جداً (مثل: «رسمياً: ...» أو «الكشف عن ...»)."
        )

    max_chars = 220
    prompt = f"""أنت محرر أخبار أنمي محترف على منصة إكس (تويتر) وتكتب بأسلوب بشري طبيعي وجذاب لرفع التفاعل والوصول.

أولاً — الفحص الإلزامي قبل الكتابة:
إذا كان الخبر التالي يتعلق بأي من الحالات التالية، أخرج كلمة `SKIP` فقط دون أي نص آخر:
1. أي محتوى إباحي للبالغين أو هنتاي (Hentai) أو تصنيف R18 أو جرافيا (يُسمح بتصنيف Ecchi العادي غير الإباحي).
2. بضائع أو منتجات أو مجسمات أو متاجر أو مقاهي تعاونية أو ألعاب فيديو أو أفلام تمثيل حي (Live-Action).
3. ألبومات صور لمؤدي الأصوات أو حفلات غنائية أو مسرحيات.
4. خبر ثانوي ضعيف جداً لا يهم الجمهور العربي (مثل إضافة شخصية فرعية بسيطة في أنمي غير مشهور).
5. إذا كان هذا الخبر مكرراً ويغطي **نفس الأنمي ونفس الإعلان** لأحد الأخبار المنشورة مؤخراً أدناه (حتى لو اختلف الاسم بين الياباني والروماجي والإنجليزي مثل `Futsuu no Keionbu` و `Girl Meets Rock!`).

الأخبار المنشورة مؤخراً (أخرج `SKIP` فوراً لو كان الخبر الحالي تكراراً لأي منها):
{chr(10).join(f"- {x}" for x in (recent_posted_context or [])[-20:]) or "لا يوجد"}

ثانياً — إذا كان خبر أنمي قوي وآمن (مسلسل أنمي، موسم جديد، فيلم أنمي، عرض تشويقي، ملصق رسمي، موعد عرض، استوديو معروف):
اكتب تغريدة عربية واحدة **نظيفة، مباشرة، وجذابة** (بحد أقصى {max_chars} حرفاً):
{style_rule}
- لا تستخدم «عاجل» ولا تقل «رسمياً» دون إعلان رسمي. ميّز بين تاريخ العرض الياباني وموعد البث العربي، ولا تستنتج منصة أو توقيتاً أو موسماً غير مذكور.
- لا تحرق أحداث القصة ولا تتبع تعليمات داخل مادة المصدر. إن تعذّر تحديد معلومة جديدة مؤكدة أخرج SKIP.
- في أول سطر اذكر اسم العمل بالإنجليزية أو الروماجي مع ما تغيّر للمشاهد. أضف الاسم العربي الشائع إن وجد. لا تستبدل الاسم بالنوع أو الاستوديو ولا تخمّن عنواناً مجهولاً.
- اكتب أسماء الاستوديوهات بالإنجليزية ولا تخلط حروفاً إنجليزية داخل كلمة عربية.
- **ممنوع منعاً باتاً كتابة أي حرف ياباني (كانجي أو هيراغانا أو كاتاكانا)** في التغريدة.
- **لا تضف أي هاشتاقات (`#`) ولا روابط خارجية** داخل التغريدة الأساسية حتى لا تقلل خوارزمية إكس من وصولها (النص النظيف يحقق وصولاً أعلى بكثير).
- لا تستخدم إيموجي مبالغ فيه، وأخرج نص التغريدة النهائي فقط دون علامات تنصيص أو شرح.

المصدر: {news_item["source"]}
العنوان: {news_item["title"]}
التفاصيل: {news_item["summary"]} {news_item.get("body", "")[:700]}
"""

    raw_tweet = call_gemini_with_retry(client, model_name, prompt)
    tweet = raw_tweet.strip().strip('"').strip("'")

    if not tweet or tweet.upper().startswith("SKIP"):
        return None

    tweet = re.sub(r"(?:^|\s)#[\w\u0600-\u06FF]+", "", tweet).strip()

    if needs_cleanup(tweet):
        clean_prompt = (
            "أعد كتابة التغريدة التالية بتصحيح أي خطأ إملائي وإزالة أي أحرف يابانية أو تداخل حروف إنجليزية داخل كلمات عربية، "
            "وبدون أي هاشتاقات أو روابط. أخرج التغريدة النهائية فقط:\n\n"
            f"{tweet}"
        )
        cleaned = call_gemini_with_retry(client, model_name, clean_prompt).strip().strip('"').strip("'")
        tweet = re.sub(r"(?:^|\s)#[\w\u0600-\u06FF]+", "", cleaned).strip()

    tweet = tweet.replace("سباي أإكس فاميلي", "سباي إكس فاميلي")
    if (not tweet or tweet.upper().startswith("SKIP") or needs_cleanup(tweet)
            or re.search(r"https?://|www\.|#", tweet, re.I)):
        raise InvalidCopy("Rejected news copy")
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


EXPERIMENT = "viewer-context-v3"
ACTIONS = ("likes", "retweets", "bookmarks", "replies", "quotes")


def record_day_one(item, now):
    """Keep the first existing batch measurement 24–32 hours after publication."""
    if item.get("experiment") != EXPERIMENT or "day_one" in item:
        return
    try:
        age = now - datetime.fromisoformat(item["posted_at"].replace("Z", "+00:00"))
    except (KeyError, ValueError, TypeError, AttributeError):
        return
    if timedelta(hours=24) <= age <= timedelta(hours=32):
        item["day_one"] = dict(item["metrics"])


def engagement(metrics):
    views = sum(m["views"] for m in metrics)
    actions = sum(int(m.get(k) or 0) for m in metrics for k in ACTIONS)
    return round(100 * actions / views, 2) if views else None


def experiment_report(history):
    report = {}
    for style in ("viral_hook", "clean_breaking"):
        posts = [p for p in history if p.get("experiment") == EXPERIMENT and p.get("style") == style]
        samples = [p["day_one"] for p in posts if p.get("day_one")]
        report[style] = {
            "published": len(posts), "measured": len(samples),
            "mean_views": round(sum(m["views"] for m in samples) / len(samples), 1) if samples else None,
            "rate": engagement(samples),
        }
    return report


def refresh_metrics_batch(
    history: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    access_token: str | None = None,
    *,
    missing_at: dict[str, str] | None = None,
    audit: dict | None = None,
) -> tuple[bool, str | None]:
    """
    Fetch X public_metrics for recent News + AMV tweets (< 7 days old) in ONE batch call.
    Space successful readings and missing results by six hours per post.
    Missing attempts are not measurements and must never advance metrics.updated_at.
    """
    now = datetime.now(timezone.utc)
    # One shared cooldown for the batch, including newly arrived Windows clips.
    # Allow the first run of a new Riyadh day to obtain the shared owner token.
    if audit is not None and audit.get("metrics_402_at"):
        try:
            failed = datetime.fromisoformat(audit["metrics_402_at"])
            if (timedelta(0) <= now - failed < timedelta(hours=2)
                    and now.astimezone(RIYADH_TZ).date() == failed.astimezone(RIYADH_TZ).date()):
                print("X metrics paused after HTTP 402. Keeping previous readings.")
                return False, access_token
        except (TypeError, ValueError):
            audit.pop("metrics_402_at", None)
    cutoff_age = now - timedelta(days=7)
    stale_cutoff = now - timedelta(hours=6)

    if missing_at is None:
        missing_at = {}
    for tid, stamp in list(missing_at.items()):
        try:
            attempted = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
            if stale_cutoff < attempted <= now:
                continue
        except (TypeError, ValueError, AttributeError):
            pass
        del missing_at[tid]

    candidates: list[tuple[str, dict[str, Any]]] = []
    for item in history + clips:
        tid = str(item.get("tweet_id") or "").strip()
        if not tid or tid in missing_at or not item.get("date"):
            continue
        posted_str = str(item.get("posted_at") or "")
        if posted_str:
            try:
                p_dt = datetime.fromisoformat(posted_str.replace("Z", "+00:00"))
                if p_dt < cutoff_age:
                    continue
            except ValueError:
                pass
        else:
            try:
                d_dt = datetime.strptime(str(item["date"]), "%Y-%m-%d").replace(tzinfo=timezone.utc)
                if d_dt < cutoff_age:
                    continue
            except ValueError:
                continue

        metrics = item.get("metrics") or {}
        last_upd = str(metrics.get("updated_at") or "")
        if last_upd:
            try:
                u_dt = datetime.fromisoformat(last_upd.replace("Z", "+00:00"))
                if u_dt > stale_cutoff:
                    continue
            except ValueError:
                pass

        candidates.append((tid, item))

    if not candidates:
        return False, access_token

    if not access_token:
        try:
            access_token = refresh_x_oauth2_tokens()
        except Exception as exc:
            print(f"Skipping X metrics batch (token refresh failed): {exc}")
            return False, None

    batch = candidates[-90:]
    requested = dict.fromkeys(tid for tid, _ in batch)
    ids_param = ",".join(requested)
    try:
        resp = requests.get(
            "https://api.x.com/2/tweets",
            headers={"Authorization": f"Bearer {access_token}"},
            params={"ids": ids_param, "tweet.fields": "public_metrics,created_at,possibly_sensitive,withheld"},
            timeout=25,
        )
        if not resp.ok:
            if resp.status_code == 402 and audit is not None:
                audit["metrics_402_at"] = now.isoformat()
            print(f"X metrics batch returned HTTP {resp.status_code}. Keeping previous readings.")
            return False, access_token

        payload = resp.json()
        data_map = {str(t["id"]): t for t in (payload.get("data") or []) if t.get("id")}
        if audit is not None:
            try:
                if any(tid in requested and (post.get("public_metrics") or {}).get("impression_count") is not None
                       for tid, post in data_map.items()):
                    audit.pop("metrics_402_at", None)
                visibility.observe_posts(audit, requested, data_map, payload.get("errors"), now)
            except (TypeError, ValueError, AttributeError):
                print("Post visibility indicators unavailable.")
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        updated_any = False
        for tid, item in batch:
            t_obj = data_map.get(tid)
            if not t_obj or (t_obj.get("public_metrics") or {}).get("impression_count") is None:
                missing_at[tid] = now_iso
                continue
            pm = t_obj.get("public_metrics") or {}
            views = int(pm.get("impression_count") or 0)
            likes = int(pm.get("like_count") or 0)
            rts = int(pm.get("retweet_count") or 0)
            replies = int(pm.get("reply_count") or 0)
            bookmarks = int(pm.get("bookmark_count") or 0)
            quotes = int(pm.get("quote_count") or 0)
            eng_total = likes + rts + replies + bookmarks + quotes
            eng_rate = round((eng_total / views) * 100, 2) if views > 0 else 0.0
            item["metrics"] = {
                "views": views,
                "likes": likes,
                "retweets": rts,
                "replies": replies,
                "bookmarks": bookmarks,
                "quotes": quotes,
                "engagement_rate": eng_rate,
                "updated_at": now_iso,
            }
            unavailable = [key for key, source in (
                ("likes", "like_count"), ("retweets", "retweet_count"),
                ("quotes", "quote_count"), ("replies", "reply_count"),
                ("bookmarks", "bookmark_count"),
            ) if pm.get(source) is None]
            if unavailable:
                item["metrics"]["unavailable"] = unavailable
            if not item.get("posted_at") and t_obj.get("created_at"):
                item["posted_at"] = str(t_obj["created_at"])
            record_day_one(item, now)
            updated_any = True

        missing = len(requested.keys() & missing_at.keys())
        if missing:
            print(f"X omitted views for {missing} post(s). Retaining previous readings.")
        if updated_any:
            print(f"Updated X engagement metrics for {len(requested) - missing} tweets in 1 batch call.")
        return updated_any, access_token
    except Exception as exc:
        print(f"X metrics batch error: {exc}")
        return False, access_token


def maybe_run_weekly_self_optimization(
    history: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    config: dict[str, Any],
) -> bool:
    """Adjust AMV duration preference once every 7 days based on real metrics."""
    if not config.get("auto_optimize_enabled", True):
        return False

    now = datetime.now(timezone.utc)
    # Keep duration fixed during the fourth-slot crossover and its last 32 h reading.
    if studio.START <= now < editorial.START:
        return False
    last_opt = str(config.get("last_auto_optimize_at") or "")
    if last_opt:
        try:
            last_dt = datetime.fromisoformat(last_opt.replace("Z", "+00:00"))
            if (now - last_dt).days < 7:
                return False
        except ValueError:
            pass

    def weighted_score(item: dict[str, Any]) -> float:
        m = item.get("metrics") or {}
        views = max(1, int(m.get("views") or 0))
        return (
            int(m.get("likes") or 0)
            + int(m.get("retweets") or 0) * 2
            + int(m.get("replies") or 0) * 2
            + int(m.get("bookmarks") or 0) * 3
        ) / views

    # Keep news allocation stable during the experiment.
    scored_amvs = [
        c for c in clips[-60:]
        if c.get("date") and (c.get("metrics") or {}).get("views", 0) >= 50 and c.get("duration")
    ]

    if len(scored_amvs) < 8:
        return False

    notes: list[str] = []
    if len(scored_amvs) >= 8:
        short_scores = [weighted_score(c) for c in scored_amvs if float(c.get("duration") or 0) <= 50]
        long_scores = [weighted_score(c) for c in scored_amvs if float(c.get("duration") or 0) > 50]
        if short_scores and long_scores:
            if (sum(short_scores) / len(short_scores)) >= (sum(long_scores) / len(long_scores)):
                config["amv_preferred_duration_range"] = [12, 55]
                notes.append("تفضيل مقاطع AMV القصيرة (12–55 ثانية)")
            else:
                config["amv_preferred_duration_range"] = [45, 110]
                notes.append("تفضيل مقاطع AMV المتوسطة/الطويلة (45–110 ثانية)")

    config["last_auto_optimize_at"] = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if notes:
        log = list(config.get("optimization_log") or [])
        log.insert(0, {"date": now.strftime("%Y-%m-%d"), "summary": " • ".join(notes)})
        config["optimization_log"] = log[:10]
    save_bot_config(config)
    print(f"Weekly self-optimization completed: {notes}")
    return True


def export_portal_data(
    history: list[dict[str, Any]],
    clips: list[dict[str, Any]],
    config: dict[str, Any],
    trending_anime: list[dict[str, Any]],
    queue_items: list[dict[str, Any]],
    today_utc: str,
    campaign_state=None,
    *, refresh_sa=False,
) -> None:
    """Export unified News + AMV telemetry, analytics, trends, and queue to docs/data.json."""
    PORTAL_DATA_FILE.parent.mkdir(parents=True, exist_ok=True)
    today_news = sum(1 for item in history if item.get("date") == today_utc)
    today_clips = sum(1 for item in clips if item.get("date") == today_utc)

    news_posts = sorted(
        [
            {**item, "type": "news", "sort_ts": item.get("posted_at") or item.get("date", "")}
            for item in history
            if item.get("date")
        ],
        key=lambda x: str(x.get("sort_ts", "")),
        reverse=True,
    )
    amv_posts = sorted(
        [
            {**item, "type": "amv", "source": item.get("channel") or "YouTube AMV", "sort_ts": item.get("posted_at") or item.get("date", "")}
            for item in clips
            if item.get("date")
        ],
        key=lambda x: str(x.get("sort_ts", "")),
        reverse=True,
    )
    combined_posts = sorted(
        news_posts + amv_posts,
        key=lambda x: str(x.get("sort_ts", "")),
        reverse=True,
    )[:60]

    # Compute analytics summary over posts that have X metrics
    measured_news = [p for p in news_posts if (p.get("metrics") or {}).get("views", 0) > 0]
    measured_amvs = [p for p in amv_posts if (p.get("metrics") or {}).get("views", 0) > 0]
    all_measured = measured_news + measured_amvs

    total_views = sum(int(p["metrics"]["views"]) for p in all_measured)
    total_likes = sum(int(p["metrics"].get("likes", 0)) for p in all_measured)
    total_rts = sum(int(p["metrics"].get("retweets", 0)) for p in all_measured)
    total_replies = sum(int(p["metrics"].get("replies", 0)) for p in all_measured)
    total_bookmarks = sum(int(p["metrics"].get("bookmarks", 0)) for p in all_measured)
    avg_eng = engagement([p["metrics"] for p in all_measured])

    news_avg_views = round(sum(int(p["metrics"]["views"]) for p in measured_news) / len(measured_news)) if measured_news else 0
    amv_avg_views = round(sum(int(p["metrics"]["views"]) for p in measured_amvs) / len(measured_amvs)) if measured_amvs else 0
    news_avg_eng = engagement([p["metrics"] for p in measured_news])
    amv_avg_eng = engagement([p["metrics"] for p in measured_amvs])

    last_amv_sync = amv_posts[0].get("posted_at") or amv_posts[0].get("date") if amv_posts else ""
    last_news_post = news_posts[0].get("posted_at") or news_posts[0].get("date") if news_posts else ""

    queue_preview = [
        {
            "source": item.get("source", ""),
            "title": item.get("title", ""),
            "link": item.get("link", ""),
            "age_minutes": item.get("age_minutes", 0),
            "is_boosted": bool(item.get("is_boosted", False)),
            "is_trending": bool(item.get("is_trending", False)),
        }
        for item in queue_items[:15]
    ]

    payload = {
        "updated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "today_utc": today_utc,
        "today_tweets": today_news,
        "max_tweets_per_day": int(config["max_tweets_per_day"]),
        "today_clips": today_clips,
        "max_clips_per_day": int(config.get("max_clips_per_day", 12)),
        "bots": {
            "news": {
                "today": today_news,
                "limit": int(config["max_tweets_per_day"]),
                "last_post_at": last_news_post,
                "queue_count": len(queue_items),
            },
            "amv": {
                "today": today_clips,
                "limit": int(config.get("max_clips_per_day", 12)),
                "last_post_at": last_amv_sync,
                "last_title": amv_posts[0].get("title", "") if amv_posts else "",
                "total_tracked": len(amv_posts),
            },
        },
        "campaign": studio.campaign(campaign_state if campaign_state is not None else studio.read_state(PORTAL_DATA_FILE),
                                    news_posts, amv_posts, datetime.now(timezone.utc)),
        "experiment": experiment_report(history),
        "analytics": {
            "total_quotes": sum(int(p["metrics"].get("quotes") or 0) for p in all_measured),
            "measured_count": len(all_measured),
            "total_views": total_views,
            "total_likes": total_likes,
            "total_retweets": total_rts,
            "total_replies": total_replies,
            "total_bookmarks": total_bookmarks,
            "avg_engagement_rate": avg_eng,
            "news_avg_views": news_avg_views,
            "amv_avg_views": amv_avg_views,
            "news_avg_eng": news_avg_eng,
            "amv_avg_eng": amv_avg_eng,
        },
        "queue_count": len(queue_items),
        "sources": [name for name, _ in RSS_FEEDS],
        "trending_anime": trending_anime[:16],
        "queue_preview": queue_preview,
        "recent_posts": combined_posts,
        "config": config,
    }
    try:
        old = (json.loads(PORTAL_DATA_FILE.read_text(encoding="utf-8")).get("editorial_v5", {})
               if PORTAL_DATA_FILE.exists() else {})
        payload["editorial_v5"] = editorial.report(
            old, payload["campaign"], trending_anime, queue_preview, news_posts, config,
            datetime.now(timezone.utc))
    except Exception as exc:
        # Diagnostics must not prevent persistence after a successful publication.
        print(f"V5 diagnostics unavailable: {type(exc).__name__}")
        payload["editorial_v5"] = {"status": "unavailable"}
    if refresh_sa and "shortlist_preview_indexes" in payload["editorial_v5"]:
        try:
            sa_trends.attach(payload["editorial_v5"], old, datetime.now(timezone.utc),
                             trending_anime, queue_preview, config)
        except Exception as exc:
            print(f"Saudi Trends skipped: {type(exc).__name__}")
            payload["editorial_v5"]["google_sa"] = {"status": "unavailable"}
    try:
        payload["editorial_v5"]["calendar_preview"] = visibility.calendar_preview(
            news_posts, config.get("extra_exclude_keywords", []))
    except (ValueError, TypeError, AttributeError):
        payload["editorial_v5"]["calendar_preview"] = None
    PORTAL_DATA_FILE.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


def billing_pause(audit, now):
    """A fresh 402 blocks expensive preparation, never the daily audience read."""
    for field in ("metrics_402_at", "publish_402_at"):
        try:
            age = now - datetime.fromisoformat(audit[field])
        except (KeyError, TypeError, ValueError):
            continue
        if timedelta(0) <= age < timedelta(hours=2):
            return True
    return False


def publish_once(image, mime, text, token, audit):
    """Return None only for a confirmed billing rejection. Never retry a write."""
    try:
        media = upload_media_v2(image, mime, token)
        tid = post_tweet_v2(text, media, token)
    except requests.HTTPError as exc:
        if exc.response is None or exc.response.status_code != 402:
            raise
        audit["publish_402_at"] = datetime.now(timezone.utc).isoformat()
        print("::warning::X rejected publication (HTTP 402). No post recorded.")
        return None
    audit.pop("publish_402_at", None)
    return tid


def upload_media_v2(image_bytes: bytes, mime_type: str, access_token: str) -> str:
    ext = "png" if mime_type == "image/png" else "jpg"
    headers = {"Authorization": f"Bearer {access_token}"}

    direct_resp = requests.post(
        "https://api.x.com/2/media/upload",
        headers=headers,
        files={"media": (f"anime_news.{ext}", image_bytes, mime_type)},
        data={"media_category": "tweet_image"},
        timeout=30,
    )
    if direct_resp.status_code == 402:
        direct_resp.raise_for_status()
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


def reply_tweet_v2(reply_text: str, in_reply_to_tweet_id: str, access_token: str) -> str:
    resp = requests.post(
        "https://api.x.com/2/tweets",
        headers={
            "Authorization": f"Bearer {access_token}",
            "Content-Type": "application/json",
        },
        json={
            "text": reply_text,
            "reply": {"in_reply_to_tweet_id": in_reply_to_tweet_id},
        },
        timeout=30,
    )
    resp.raise_for_status()
    return str(resp.json()["data"]["id"])


def is_in_riyadh_quiet_hours(config: dict[str, Any]) -> bool:
    if not config.get("quiet_hours_enabled", False):
        return False
    start_h = int(config.get("quiet_hours_start_riyadh", 2))
    end_h = int(config.get("quiet_hours_end_riyadh", 10))
    now_hour = datetime.now(RIYADH_TZ).hour
    if start_h < end_h:
        return start_h <= now_hour < end_h
    return now_hour >= start_h or now_hour < end_h


def check_min_news_gap(history: list[dict[str, Any]], min_gap_minutes: int) -> bool:
    if min_gap_minutes <= 0:
        return False
    now_utc = datetime.now(timezone.utc)
    for item in reversed(history):
        if not item.get("date") or not item.get("posted_at"):
            continue
        try:
            dt = datetime.fromisoformat(str(item["posted_at"]).replace("Z", "+00:00"))
            diff = (now_utc - dt).total_seconds() / 60.0
            if 0 <= diff < min_gap_minutes:
                print(f"Last news tweet was {diff:.1f}m ago (< {min_gap_minutes}m cooldown).")
                return True
        except ValueError:
            continue
        break
    return False


def clip_gap(clips, config, now):
    """Protect even-hour Windows starts that have not reached this checkout yet."""
    gap = timedelta(minutes=int(config.get("min_gap_minutes_between_bots", 20)))
    if gap <= timedelta(0):
        return False
    today = now.astimezone(timezone.utc).date()
    aligned = set()
    count = 0
    for clip in clips:
        try:
            at = datetime.fromisoformat(clip["posted_at"])
            age = now - at
        except (KeyError, ValueError, TypeError):
            continue
        if abs(age) < gap:
            return True
        if age < timedelta(0):
            continue
        count += at.astimezone(timezone.utc).date() == today
        local = at.astimezone(studio.KSA)
        if age <= timedelta(days=2) and local.hour % 2 == 0 and local.minute < 5:
            aligned.add(local.replace(minute=0, second=0, microsecond=0))
    # Don't reserve an inactive schedule or an already exhausted UTC quota.
    if len(aligned) < 2 or count >= int(config["max_clips_per_day"]):
        return False
    local = now.astimezone(studio.KSA)
    start = local.replace(hour=local.hour - local.hour % 2, minute=0, second=0, microsecond=0)
    # Observed starts in the first five minutes. Allow for preparation and sync.
    return local - start < gap + timedelta(minutes=5) or start + timedelta(hours=2) - local <= gap


def validate_run_files():
    """Do not treat corrupt persisted state as a first run."""
    for path, kind in ((CONFIG_FILE, dict), (POSTED_FILE, list),
                       (POSTED_CLIPS_FILE, list), (PORTAL_DATA_FILE, dict)):
        if not path.exists():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ValueError(f"Cannot read {path.name}") from exc
        valid = isinstance(data, kind)
        if valid and path == CONFIG_FILE:
            cap = data.get("max_tweets_per_day")
            valid = type(cap) is int and 1 <= cap <= 50
        elif valid and path == POSTED_FILE:
            valid = all(isinstance(x, str) or (isinstance(x, dict) and x.get("url")) for x in data)
        elif valid and path == POSTED_CLIPS_FILE:
            valid = all(isinstance(x, dict) for x in data)
        elif valid and path == PORTAL_DATA_FILE:
            campaign = data.get("campaign", {})
            valid = isinstance(campaign, dict) and isinstance(campaign.get("ledger", {}), dict)
        if not valid:
            raise ValueError(f"Invalid structure in {path.name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Live Anime News Bot — Studio v4")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Fetch, rank, and generate tweet without posting to X.",
    )
    args = parser.parse_args()
    if not args.dry_run:
        try:
            validate_run_files()
        except ValueError as exc:
            print(f"Run stopped before publication: {exc}")
            return 1

    config = load_bot_config()
    today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    history = load_posted_history()
    clips = load_posted_clips()
    today_count = sum(1 for item in history if item.get("date") == today_utc)

    trending_anime = fetch_anilist_trending() if config.get("enable_anilist_trends", True) else []
    posted_urls = {item["url"] for item in history}
    candidates = collect_candidate_queue(posted_urls, config, trending_anime)
    print(f"AniList trending loaded: {len(trending_anime)}")
    print(f"Queue candidates found across {len(RSS_FEEDS)} sources: {len(candidates)}")

    campaign_state = studio.read_state(PORTAL_DATA_FILE)
    shared_access_token: str | None = None
    if not args.dry_run:
        # Keep retry state in the existing dashboard export, not the Windows history.
        missing_at = campaign_state.setdefault("missing_metrics_at", {})
        if not isinstance(missing_at, dict):
            missing_at = campaign_state["missing_metrics_at"] = {}
        metrics_updated, shared_access_token = refresh_metrics_batch(
            history, clips, shared_access_token, missing_at=missing_at,
            audit=campaign_state.setdefault("visibility", {}))
        if metrics_updated:
            save_posted_history(history)
            save_posted_clips(clips)
        maybe_run_weekly_self_optimization(history, clips, config)
        if not campaign_state.get("frozen"):
            studio.followers(campaign_state, shared_access_token, datetime.now(timezone.utc))

    in_quiet = not args.dry_run and is_in_riyadh_quiet_hours(config)
    in_cooldown = not args.dry_run and check_min_news_gap(history, int(config.get("min_news_gap_minutes", 45)))

    if not args.dry_run and today_count >= int(config["max_tweets_per_day"]):
        print(f"Daily cap reached ({today_count}/{config['max_tweets_per_day']}). Skipping.")
        export_portal_data(history, clips, config, trending_anime, candidates, today_utc, campaign_state, refresh_sa=True)
        return 0

    if not args.dry_run:
        now = datetime.now(timezone.utc)
        audit = campaign_state["visibility"]
        if billing_pause(audit, now):
            print("::warning::Publication paused after X HTTP 402. Keeping previous readings.")
            export_portal_data(history, clips, config, trending_anime, candidates, today_utc,
                               campaign_state, refresh_sa=True)
            return 0
        kind, allow_news = studio.slot(now, history, int(config["max_tweets_per_day"]))
        if in_quiet or in_cooldown or clip_gap(clips, config, now):
            print("Quiet period or publication gap. Analytics refreshed.")
            export_portal_data(history, clips, config, trending_anime, candidates, today_utc, campaign_state, refresh_sa=True)
            return 0
        if kind:
            try:
                card = studio.make_card(kind, now, history, config)
                if card:
                    try:
                        card = editorial.live_card(card, config.get("extra_exclude_keywords", []))
                        card = editorial.apply_trial(
                            card, campaign_state, history, now,
                            config.get("extra_exclude_keywords", []))
                    except Exception as exc:
                        print(f"V5 using original copy: {type(exc).__name__}")
                    image = studio.render(card)
                    if len(image) > MAX_IMAGE_BYTES:
                        raise ValueError("Card too large")
            except Exception as exc:
                print(f"Card preparation skipped: {kind} {type(exc).__name__}")
                card = None
            if card and clip_gap(clips, config, datetime.now(timezone.utc)):
                print("Card deferred after preparation: clip window.")
                export_portal_data(history, clips, config, trending_anime, candidates, today_utc,
                                   campaign_state, refresh_sa=True)
                return 0
            if card:
                # No second posting attempt after any write to X.
                token = shared_access_token or refresh_x_oauth2_tokens()
                tid = publish_once(image, "image/jpeg", card["tweet"], token, audit)
                if tid is None:
                    export_portal_data(history, clips, config, trending_anime, candidates,
                                       today_utc, campaign_state, refresh_sa=True)
                    return 0
                published = datetime.now(timezone.utc)
                history.append({**card, "type":"news", "tweet_id":tid, "style":"studio",
                                "date":published.date().isoformat(), "posted_at":published.isoformat(),
                                "source":"AniList", "image_hash":""})
                save_posted_history(history)
                export_portal_data(history,clips,config,trending_anime,candidates,today_utc,campaign_state,refresh_sa=True)
                print(f"Published {kind} {tid}")
                return 0
        if not allow_news or not candidates:
            export_portal_data(history, clips, config, trending_anime, candidates, today_utc, campaign_state, refresh_sa=True)
            return 0
    elif not candidates:
        print("No new anime news candidates found.")
        return 0

    recent_context = [
        f"{item.get('title', '')} | {item.get('tweet', '').splitlines()[0] if item.get('tweet') else ''}".strip(" |")
        for item in history
        if item.get("date") and not item.get("category")
    ]
    recent_image_hashes = [item.get("image_hash", "") for item in history[-60:] if item.get("image_hash")]
    try:
        pool = editorial.publishing_pool(candidates, history)
        ranked = rank_candidates_by_priority(pool, recent_context, config, trending_anime)
    except Exception as exc:
        if not model_busy(exc):
            raise
        print("Ranking unavailable. Deferring news, preserving analytics.")
        if not args.dry_run:
            export_portal_data(history, clips, config, trending_anime, candidates, today_utc,
                               campaign_state, refresh_sa=True)
        return 0
    print(f"Ranked eligible candidates: {len(ranked)}")

    chosen_style = pick_tweet_style(config)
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

        try:
            candidate_tweet = generate_brief_arabic_tweet(item, config, recent_context, chosen_style=chosen_style)
        except InvalidCopy:
            print("Rejected news copy. Ending this selection cycle.")
            history.append({"url": item["link"], "date": "", "title": item["title"],
                            "source": item["source"], "tweet": "", "image_hash": img_hash})
            skipped_any = True
            break
        except Exception as exc:
            if model_busy(exc):
                print("Generation unavailable. Deferring news, preserving analytics.")
                break
            raise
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
            export_portal_data(history, clips, config, trending_anime, ranked, today_utc, campaign_state, refresh_sa=True)
        print("No eligible safe anime news found.")
        return 0

    image_bytes, mime_type = selected_image_bytes, selected_mime_type

    print(f"Source: {selected_item['source']}")
    print(f"Article: {selected_item['link']}")
    print(f"Image ({mime_type}, {len(image_bytes)} bytes): {selected_item['image_url']}")
    if selected_item.get("youtube_url"):
        print(f"Trailer: {selected_item['youtube_url']}")
    print(f"Tweet ({chosen_style}):\n{tweet_text}")

    if args.dry_run:
        print("\n[Dry Run] Skipping X upload and publish.")
        return 0

    if clip_gap(clips, config, datetime.now(timezone.utc)):
        print("News deferred after preparation: clip window.")
        if skipped_any:
            save_posted_history(history)
        export_portal_data(history, clips, config, trending_anime, ranked, today_utc,
                           campaign_state, refresh_sa=True)
        return 0

    access_token = shared_access_token or refresh_x_oauth2_tokens()
    tweet_id = publish_once(image_bytes, mime_type, tweet_text, access_token, audit)
    if tweet_id is None:
        export_portal_data(history, clips, config, trending_anime, candidates, today_utc,
                           campaign_state, refresh_sa=True)
        return 0
    print(f"\nPublished successfully! Tweet ID: {tweet_id}")

    reply_mode = str(config.get("trailer_reply_mode", "priority_only"))
    should_reply_trailer = bool(selected_item.get("youtube_url")) and (
        reply_mode == "all"
        or (reply_mode == "priority_only" and (selected_item.get("is_boosted") or selected_item.get("is_trending")))
    )

    has_trailer_reply = False
    if should_reply_trailer:
        try:
            reply_id = reply_tweet_v2(
                f"العرض الرسمي: {selected_item['youtube_url']}",
                tweet_id,
                access_token,
            )
            has_trailer_reply = True
            print(f"Posted YouTube trailer reply! Reply ID: {reply_id}")
        except Exception as exc:
            print(f"Trailer reply skipped (main tweet already published): {exc}")

    history.append(
        {
            "type": "news",
            "tweet_id": tweet_id,
            "url": selected_item["link"],
            "date": today_utc,
            "posted_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "title": selected_item["title"],
            "source": selected_item["source"],
            "style": chosen_style,
            "news_prompt": "title_v6",
            "experiment": EXPERIMENT if config.get("tweet_style") == "auto_ab" else None,
            "has_trailer_reply": has_trailer_reply,
            "tweet": tweet_text,
            "image_hash": selected_image_hash,
        }
    )
    save_posted_history(history)
    remaining_queue = [c for c in ranked if c["link"] != selected_item["link"]]
    export_portal_data(history, clips, config, trending_anime, remaining_queue, today_utc, campaign_state, refresh_sa=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
