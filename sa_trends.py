"""Saudi Trending Now RSS. Read-only signal for the V5 preview, never post RSS text."""
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
import re
import unicodedata
from xml.etree import ElementTree

import requests

URL = "https://trends.google.com/trending/rss?geo=SA"
INTERVAL = timedelta(hours=1)
MAX_AGE = timedelta(hours=24)
ALIASES = {
    "One Piece": ("ون بيس", "ونبيس"),
    "Black Clover": ("بلاك كلوفر",),
    "The Apothecary Diaries": ("يوميات الصيدلانية", "يوميات صيدلانية", "kusuriya no hitorigoto"),
    "Jujutsu Kaisen": ("جوجوتسو كايسن", "جوجتسو كايسن"),
    "Demon Slayer": ("قاتل الشياطين", "kimetsu no yaiba"),
    "Attack on Titan": ("هجوم العمالقة", "shingeki no kyojin"),
    "My Hero Academia": ("اكاديمية بطلي", "boku no hero academia"),
    "Dandadan": ("دان دا دان", "داندادان", "dan da dan"),
    "Dragon Ball": ("دراغون بول", "دراجون بول"),
    "Naruto": ("ناروتو",),
    "Hunter x Hunter": ("هانتر هانتر", "القناص انمي"),
    "Solo Leveling": ("سولو ليفلينج", "سولو ليفلينغ"),
    "Spy x Family": ("سباي فاميلي", "سباي اكس فاميلي"),
    "Chainsaw Man": ("رجل المنشار", "تشينسو مان"),
    "Detective Conan": ("المحقق كونان", "case closed anime"),
    "Frieren": ("فريرن",),
    "Haikyu": ("haikyuu", "هايكيو"),
    "Blue Lock": ("بلو لوك",),
    "Blue Box": ("بلو بوكس انمي",),
    "Magic Knight Rayearth": ("ريارث",),
}


def normalize(text):
    text = unicodedata.normalize("NFKC", text).casefold()
    text = re.sub(r"[أإآٱ]", "ا", re.sub(r"[ـً-ٟ]", "", text))
    return " " + re.sub(r"[\W_]+", " ", text).strip() + " "


def catalog(trends, blocked):
    names = {name: (name, *aliases) for name, aliases in ALIASES.items()}
    for t in trends:
        labels = [t.get(k) for k in ("title", "romaji") if t.get(k)]
        if not labels:
            continue
        # Avoid ambiguous short titles. New names must be present in AniList.
        labels = [s for s in labels if 8 <= len(s) <= 85 and len(normalize(s).split()) >= 2]
        if labels and not any(normalize(n) in normalize(s) for n in ALIASES for s in labels):
            names[labels[0]] = labels
    return {name: tuple(normalize(s) for s in values) for name, values in names.items()
            if not any(k.strip() and k.casefold() in s.casefold() for k in blocked for s in values)}


def parse(raw, now, names):
    if len(raw) > 512_000 or b"<!DOCTYPE" in raw.upper():
        raise ValueError("unexpected RSS")
    channel = ElementTree.fromstring(raw).find("channel")
    if channel is None or channel.findtext("link") != URL:
        raise ValueError("wrong region or format")
    fresh = 0
    matches = {}
    items = channel.findall("item")
    for item in items:
        try:
            stamp = parsedate_to_datetime(item.findtext("pubDate") or "").astimezone(timezone.utc)
        except (ValueError, TypeError, OverflowError):
            continue
        query = normalize(item.findtext("title") or "")
        if not query.strip() or not timedelta(0) <= now - stamp < MAX_AGE:
            continue
        fresh += 1
        for name, variants in names.items():
            if any(v in query for v in variants):
                matches[name] = max(matches.get(name, ""), stamp.isoformat())
    if items and not fresh:
        raise ValueError("stale or invalid feed")
    return {"queries": fresh, "matches": matches}


def refresh(old, now, names):
    try:
        if old.get("attempt_at") and timedelta(0) <= now - datetime.fromisoformat(old["attempt_at"]) < INTERVAL:
            return old
    except (TypeError, ValueError):
        pass
    result = dict(source="Google Trends", geo="SA", attempt_at=now.isoformat())
    try:
        with requests.get(URL, timeout=(8, 12), allow_redirects=False, stream=True) as response:
            if response.status_code != 200:
                raise ValueError("unavailable")
            raw = bytearray()
            for chunk in response.iter_content(16384):
                raw.extend(chunk)
                if len(raw) > 512_000:
                    raise ValueError("too large")
        result.update(parse(raw, now, names), status="ok", success_at=now.isoformat())
    except (requests.RequestException, ValueError, ElementTree.ParseError, LookupError) as exc:
        print(f"Saudi Trends unavailable: {type(exc).__name__}")
        result.update(status="unavailable", success_at=old.get("success_at"), queries=None, matches={})
    return result


def attach(report, old, now, trends, queue, config):
    """Stable tie order. Only promote already eligible, deduplicated preview entries."""
    names = catalog(trends, config.get("extra_exclude_keywords", []))
    previous = old.get("google_sa", {})
    data = refresh(previous, now, names)
    live = {n: t for n, t in data["matches"].items()
            if n in names and timedelta(0) <= now - datetime.fromisoformat(t) < MAX_AGE}
    shortlist = report["shortlist_preview_indexes"]
    hits = [i for i in shortlist if any(v in normalize(queue[i]["title"])
                                        for n in live for v in names[n])]
    # Preserve short-lived hits for the morning report, never use history for priority.
    recent = {n: t for n, t in previous.get("seen_24h", {}).items()
              if n in names and timedelta(0) <= now - datetime.fromisoformat(t) < MAX_AGE}
    for name, stamp in live.items():
        recent[name] = max(recent.get(name, ""), stamp)
    report["google_sa"] = dict(data, matches=live, preview_indexes=hits, seen_24h=recent)
    report["shortlist_preview_indexes"] = hits + [i for i in shortlist if i not in hits]
