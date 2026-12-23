"""V5. Pure local editorial analysis. No clients, tokens or publication calls."""
import re
from collections import Counter
from datetime import datetime, timedelta, timezone

import visibility

LIVE_CARDS = True
LIVE_DEDUP = True
KSA = timezone(timedelta(hours=3))
START = datetime(2027, 1, 6, 12, tzinfo=KSA)
STOP = datetime(2027, 1, 18, tzinfo=KSA)
TRIAL = True  # Roll back to the original copy without losing observations.
ACTIONS = ("likes", "replies", "retweets", "quotes", "bookmarks")


def capture(row, metrics):
    """Called only on a validated 24–32 h reading. Never mix ages."""
    if "first_window" in row or "day_one" in row:
        return
    missing = metrics.get("unavailable") or []
    row["first_window"] = {
        k: metrics[k] for k in ("views", "updated_at", *ACTIONS)
        if k not in missing and metrics.get(k) is not None
    }


def actions(samples):
    """Use a common denominator for complete records, never impute missing actions."""
    def known(sample, key):
        return sample.get(key) is not None and key not in (sample.get("unavailable") or ())

    def total(key):
        if samples and all(known(s, key) for s in samples):
            return sum(s[key] for s in samples)
        return None

    complete = [s for s in samples if all(known(s, k) for k in ACTIONS)]
    denominator = sum(s["views"] for s in complete)
    events = sum(s[k] for s in complete for k in ACTIONS)
    return dict(saves=total("bookmarks"), reposts=total("retweets"),
                rate_count=len(complete),
                rate=round(100 * events / denominator, 2) if denominator else None)


def score(rows):
    samples = [r["first_window"] for r in rows if "first_window" in r]
    views = sum(s["views"] for s in samples)
    return dict(published=len(rows), day_count=len(samples),
                day_mean=round(views / len(samples), 2) if samples else None,
                **actions(samples))


def eligible(state, now):
    if not TRIAL or not START <= now < STOP or state.get("frozen"):
        return False
    # Fixed pre-test cohort, excluding posts too young at the start.
    baseline = [r for r in state.get("ledger", {}).values()
                if r["group"] == "picks" and
                datetime.fromisoformat(r["posted"]) <= START - timedelta(hours=32)]
    measured = sum("first_window" in r for r in baseline)
    return measured >= 8 and measured >= .8 * len(baseline)


def opening(rows, weekend):
    shortest = min(int(row[3]) for row in rows)
    longest = max(int(row[3]) for row in rows)
    extent = f"{shortest} إلى {longest} حلقة" if shortest != longest else f"{shortest} حلقة لكل موسم"
    hook = "وش بتتابع هالويكند؟" if weekend else "ودّك بموسم قصير بعد الدوام؟"
    return f"{hook} اخترنا لك مواسم من أجواء مختلفة، {extent}."


def apply_trial(card, state, history, now, blocked=()):
    """Change only the first line of an otherwise eligible picks card."""
    if card.get("category") != "picks" or not eligible(state, now):
        return card
    _, sep, rest = card["tweet"].partition("\n")
    if not sep:
        return card
    local = now.astimezone(KSA)
    variant = opening(card["rows"], local.weekday() in (3, 4, 5)) + sep + rest
    if not visibility.caption_ok(variant, blocked):
        return card
    # Alternate across eligible posts, based only on committed posts.
    previous = {p["tweet_id"] for p in history if p.get("v5_arm") and p.get("tweet_id")}
    arm = "saudi" if len(previous) % 2 == 0 else "original"
    return dict(card, tweet=variant if arm == "saudi" else card["tweet"], v5_arm=arm)


def radar(old, trends, now):
    """Keep at most one observation per UTC hour, using only existing AniList results."""
    recent = [s for s in old if 0 <= (now - datetime.fromisoformat(s["at"])).total_seconds() <= 28800]
    current = {t["url"]: (rank, t["trending"]) for rank, t in enumerate(trends, 1)
               if t.get("url") and isinstance(t.get("trending"), int)}
    if not current:
        return dict(status="unavailable", samples=recent, rising=[])
    baseline = min(recent, key=lambda s: abs((now - datetime.fromisoformat(s["at"])).total_seconds()
                                             - 21600), default=None)
    rising = []
    comparable = 0
    if baseline and now - datetime.fromisoformat(baseline["at"]) >= timedelta(hours=5):
        for url, (rank, value) in current.items():
            if url not in baseline["values"]:
                continue
            comparable += 1
            old_rank, before = baseline["values"][url]
            if value > before and old_rank > rank:
                rising.append(dict(url=url, gain=old_rank-rank, delta=value-before, rank=rank))
    stamp = now.isoformat()
    recent = [s for s in recent if s["at"][:13] != stamp[:13]]
    recent.append(dict(at=stamp, values=current))
    return dict(status="ready" if comparable else "collecting", samples=recent[-9:],
                baseline=baseline["at"] if comparable else None, compared=comparable,
                rising=sorted(rising, key=lambda r: -r["gain"])[:5])


# Topic counts only. Never download, store or publish Reddit text or usernames.
TOPICS = {
    "short": r"قصير|short|1[023] (?:حلقة|ep)",
    "light": r"خفيف|تغير جو|comfort|wholesome",
    "mystery": r"غموض|ذكاء|mystery|mind game",
    "memory": r"سبيستون|طفول|nostalgia|childhood",
}


def topics(approved_titles):
    return dict(Counter(k for title in approved_titles for k, pattern in TOPICS.items()
                        if re.search(pattern, title, re.I)))


MEMORY = (
    "لو رجعت من المدرسة ولقيت سبيستون شغّالة، وش الكوكب اللي تنتظره؟",
    "وش شارة الأنمي اللي للحين تحفظها من أول نغمة؟",
    "لو تقدر ترجع تشوف أنمي من طفولتك لأول مرة، وش تختار؟",
    "أي شخصية كنت تقلّدها وأنت صغير؟",
    "وش الأنمي اللي كنت تلحق عليه قبل لا تبدأ تحل واجباتك؟",
    "وش أول أنمي تابعته من البداية للنهاية؟",
)


def memory(now, config):
    text = MEMORY[(now.astimezone(KSA).date().toordinal() // 7) % len(MEMORY)]
    if not any(k.strip() and k.casefold() in text.casefold()
               for k in config.get("extra_exclude_keywords", [])):
        return text


def event(title):
    # Conservative shadow detector. Keep all numbers, especially season/episode.
    if not title.isascii():
        return None  # Don't collapse distinct titles by stripping non-Latin characters.
    # Normalize the two observed RSS season-announcement formats.
    production = re.fullmatch(
        r"'(.+)' (first|second|third|fourth) season in production"
        r"|(.+) anime gets ([1-9][0-9]*)(?:st|nd|rd|th) season", title.casefold())
    if production:
        japanese, ordinal, english, number = production.groups()
        name = japanese or english
        canonical = {"kikansha no mahou wa tokubetsu desu": "a returner's magic should be special",
                     "tensei shitara ken deshita": "reincarnated as a sword"}.get(name, name)
        season = number or str(("first", "second", "third", "fourth").index(ordinal) + 1)
        return (season,), frozenset({"production"}), frozenset({canonical}), frozenset({"season"})
    words = re.findall(r"[a-z]+|\d+", title.casefold())
    aliases = {"teaser": "trailer", "pv": "trailer", "promo": "trailer",
               "premieres": "premiere", "debut": "premiere", "premier": "premiere",
               "cour": "part", "second": "2", "third": "3", "first": "1"}
    ignored = {"the", "a", "an", "of", "for", "new", "anime", "s", "reveals",
               "unveils", "gets", "releases", "announces", "official", "video", "tv", "nd", "rd", "th", "st"}
    keys = frozenset(aliases.get(w, w) for w in words if w not in ignored)
    signals = keys & {"trailer", "premiere", "visual", "cast", "delay", "theme", "date"}
    numbers = frozenset(w for w in keys if w.isdigit())
    identity = keys - signals - numbers - {"season", "part", "songs", "song", "main", "supporting"}
    # Compare the announced title, not the source manga's name.
    # Keep word order and all numbers, allowing compound names to vary in spacing.
    if not signals and "anime" in words:
        match = re.fullmatch(
            r"(?:.+ manga gets |new )?(.+?) (?:announced for|in) (20[0-9]{2})",
            " ".join(words),
        )
        if match:
            name, year = match.groups()
            name = " ".join(w for w in name.split() if w != "anime")
            compact = name.replace(" ", "")
            if len(compact) >= 10 and len(name.split()) >= 2:
                return (year,), frozenset({"announcement"}), frozenset({compact}), frozenset()
    if len(keys) >= 4 and signals and identity:
        return numbers, signals, identity, keys & {"season", "part"}


def same_event(a, b):
    if not a or not b or a[:2] != b[:2] or a[3] != b[3]:
        return False
    if a == b:
        return True
    # A headline can add further details like artists' names.
    common = a[2] & b[2]
    return len(a[1]) >= 2 and len(common) >= 3 and common in (a[2], b[2])


def duplicates(queue, news):
    seen = {event(p["title"]) for p in news[:40] if p.get("title") and not p.get("category")}
    flagged = []
    for i, item in enumerate(queue):
        key = event(item.get("title", ""))
        if key and any(same_event(key, old) for old in seen):
            flagged.append(i)
        seen.add(key)
    return flagged


def strict_duplicates(queue, news):
    """Only full season-production or dated announcement matches, never fuzzy similarity."""
    if not LIVE_DEDUP:
        return []
    def key(item):
        title = item.get("title")
        parsed = event(title) if isinstance(title, str) else None
        if parsed and parsed[1] in ({"production"}, {"announcement"}):
            return parsed
        return None

    published = [p for p in news if p.get("tweet_id") and not p.get("category")]
    seen = {key(p) for p in published[:40]}
    flagged = []
    for index, item in enumerate(queue):
        k = key(item)
        if k is None:
            continue
        if k in seen:
            flagged.append(index)
        seen.add(k)
    return flagged


def publishing_pool(queue, history):
    # Work inside the existing ranking budget; do not mark suppressed links as posted.
    pool = queue[:18]
    skip = set(strict_duplicates(pool, reversed(history)))
    if skip:
        print(f"Duplicate announcements withheld from ranking: {len(skip)}")
    return [item for i, item in enumerate(pool) if i not in skip]


def report(old, state, trends, queue, news, config, now):
    rows = list(state.get("ledger", {}).values())
    cohorts = {key: [r for r in rows if r["group"] == key]
               for key in ("calendar", "ranking", "picks", "news", "amv")}
    for field, labels in (("v5_arm", ("saudi", "original")), ("style", ("viral_hook", "clean_breaking"))):
        for label in labels:
            cohorts[label] = [r for r in rows if r.get(field) == label]
    for kind, version in (("calendar", "calendar_named"), ("picks", "picks_time")):
        cohorts[version] = [r for r in cohorts[kind] if r.get("card_copy") == version]
        cohorts[kind + "_standard"] = [r for r in cohorts[kind] if not r.get("card_copy")]
    flagged = duplicates(queue, news)
    signals = radar(old.get("radar", {}).get("samples", []), trends, now)
    gains = {r["url"]: r["gain"] for r in signals["rising"]}
    names = {t["title"].casefold(): gains[t["url"]] for t in trends
             if t.get("url") in gains and len(t.get("title", "")) >= 5}
    def gain(i):
        headline = queue[i]["title"].casefold()
        return max((v for name, v in names.items() if name in headline), default=0)
    shortlist = sorted((i for i in range(len(queue)) if i not in flagged), key=gain, reverse=True)
    return dict(as_of=now.isoformat(), radar=signals,
                reddit={"status": "approval_required"}, memory_preview=memory(now, config),
                watchtime_preview=watchtime_preview(news, config.get("extra_exclude_keywords", [])),
                strict_duplicate_indexes=strict_duplicates(queue, news),
                duplicate_preview_indexes=flagged, shortlist_preview_indexes=shortlist,
                rss_topics=topics(item["title"] for item in queue),
                picks_trial=eligible(state, now), windows={k: score(v) for k, v in cohorts.items()})


def watchtime_preview(news, blocked):
    """Use only the episode count and duration from the same approved card row."""
    card = next((item for item in news if item.get("category") == "picks"), None)
    if not card:
        return None
    suggestions = []
    for row in card.get("rows", []):
        if not isinstance(row, (list, tuple)) or len(row) != 4:
            continue
        _, name, detail, episodes = row
        duration = re.search(r"\|\s*([1-9][0-9]{0,2}) دقيقة للحلقة$", str(detail))
        if (not duration or not re.fullmatch(r"[1-9]|1[0-4]", str(episodes))
                or not isinstance(name, str) or not name.strip()
                or re.search(r"[@#]|https?:|[\x00-\x1f]", name, re.I)):
            continue
        minutes = int(duration[1]) * int(episodes)
        h, m = divmod(minutes, 60)
        suggestions.append((minutes, f"{name} — {h}:{m:02d}"))
    if len(suggestions) < 2:
        return None
    draft = ("كم تحتاج عشان تخلّص موسم؟ 🍿\n" +
             "\n".join(line for _, line in sorted(suggestions)) +
             "\nالمدة التقريبية بالساعات والدقائق حسب AniList")
    if visibility.caption_ok(draft, blocked):
        return {"for_id": card.get("tweet_id"), "draft": draft}


def live_card(card, blocked):
    """Use just the current approved card. Never republish text from a prior export."""
    if not LIVE_CARDS:
        return card
    kind = card.get("category")
    if kind == "calendar":
        result = visibility.calendar_preview([card], blocked)
        version = "calendar_named"
    elif kind == "picks":
        result = watchtime_preview([card], blocked)
        version = "picks_time"
    else:
        return card
    if not result:
        return card
    return dict(card, tweet=result["draft"], card_copy=version)
