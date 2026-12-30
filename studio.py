"""OutakoNews editorial slots, live AniList data and deterministic Arabic infographics."""

import base64
import hashlib
from itertools import combinations
import io
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from textwrap import wrap

import editorial
import discovery
import visibility
import requests
from PIL import Image, ImageDraw, ImageFont, features

ROOT = Path(__file__).resolve().parent
KSA = timezone(timedelta(hours=3))
API = "https://graphql.anilist.co"
GENRES = {
    "Action": "أكشن",
    "Adventure": "مغامرة",
    "Comedy": "كوميديا",
    "Drama": "دراما",
    "Fantasy": "فانتازيا",
    "Mystery": "غموض",
    "Psychological": "نفسي",
    "Romance": "رومانسي",
    "Sci-Fi": "خيال علمي",
    "Slice of Life": "حياة يومية",
    "Sports": "رياضي",
    "Supernatural": "خوارق",
    "Thriller": "إثارة",
    "Music": "موسيقى",
    "Horror": "رعب",
}
FIELDS = "id isAdult format title{english romaji} genres popularity siteUrl"
KINDS = ("calendar", "picks", "ranking")


def slot(now, history, limit):
    """Reserve space within the existing UTC cap. Return (card due, can use a news slot)."""
    local = now.astimezone(KSA)
    today = [p for p in history if p.get("date") == now.astimezone(timezone.utc).date().isoformat()]
    left = limit - len(today)
    if left <= 0:
        return None, False
    used = {p.get("category") for p in today}
    hour = local.hour if local.hour >= 3 else local.hour + 24
    calendar = "calendar" not in used and hour < 15
    evening = not used.intersection(("picks", "ranking")) and hour < 23 and limit >= 2
    if calendar and hour >= 11:
        return "calendar", False
    if evening and hour >= 19:
        return ("ranking" if local.weekday() in (2, 5) else "picks"), False
    return None, left > int(calendar) + int(evening)


def fetch(kind, now, page=1):
    if kind == "calendar":
        query = (
            "query($start:Int,$end:Int){Page(perPage:50){airingSchedules("
            "airingAt_greater:$start,airingAt_lesser:$end,sort:TIME){episode airingAt media{"
            + FIELDS
            + "}}}}"
        )
        start = int(now.timestamp())
        variables = {"start": start + 900, "end": start + 86400}
    else:
        order = (
            "status:RELEASING,sort:TRENDING_DESC"
            if kind == "ranking"
            else "status:FINISHED,episodes_lesser:15,sort:POPULARITY_DESC"
        )
        extra = " relations{edges{relationType}}" if kind == "picks" else ""
        query = (
            "{Page(page:"
            + str(page)
            + ",perPage:50){media(type:ANIME,isAdult:false,format:TV,"
            + order
            + "){"
            + FIELDS
            + " status averageScore episodes duration trending"
            + extra
            + "}}}"
        )
        variables = {}
    res = requests.post(API, json={"query": query, "variables": variables}, timeout=12)
    res.raise_for_status()
    payload = res.json()
    if payload.get("errors"):
        raise ValueError("Incomplete AniList data")
    return payload["data"]["Page"]["airingSchedules" if kind == "calendar" else "media"]


def label(media):
    title = media["title"]["english"] or media["title"]["romaji"]
    return " ".join(title.split())


def make_card(kind, now, history, config, records=None):
    local = now.astimezone(KSA)
    stamp = local.strftime("%d/%m/%Y")
    blocked = [k.casefold() for k in config.get("extra_exclude_keywords", []) if k.strip()]
    pool = []
    for item in records if records is not None else fetch(kind, now):
        m = item["media"] if kind == "calendar" else item
        if not m or m.get("isAdult") is not False or m.get("format") not in ("TV", "ONA"):
            continue
        if set(m.get("genres") or []) & {"Hentai", "Ecchi"}:
            continue
        if not any(m.get("title", {}).values()):
            continue
        name = label(m)
        if (
            len(name) > 85
            or re.search(r"[@#]|https?:|[\x00-\x1f]", name)
            or any(k in name.casefold() for k in blocked)
        ):
            continue
        if kind == "calendar":
            if not (item.get("episode") and 900 < item["airingAt"] - now.timestamp() < 86400):
                continue
        pool.append((m, item))
    rows = []
    if kind == "calendar":
        pool.sort(key=lambda x: -(x[0].get("popularity") or 0))
        previous = {key for p in history if p.get("category") == kind for key in p.get("items", [])}
        for m, item in pool:
            key = f"{m['id']}:{item['episode']}"
            if key in previous:
                continue
            t = datetime.fromtimestamp(item["airingAt"], KSA)
            when = "اليوم" if t.date() == local.date() else "غدًا"
            rows.append((key, label(m), f"{when}  •  الحلقة {item['episode']}", t.strftime("%H:%M")))
            if len(rows) == 5:
                break
        rows.sort(key=lambda row: ("غد" in row[2], row[3]))
        title, sub = "مواعيد الحلقات", "بتوقيت الرياض  •  خلال ٢٤ ساعة"
        intro = "وش بتتابع الليلة؟" if len(rows) > 1 else "موعد الحلقة القادمة"
        caption = f"{intro}\nمواعيد البث بتوقيت الرياض ليوم {stamp} وما يليه.\nقد يختلف وقت الترجمة وتوفّر الحلقات على المنصات."
    elif kind == "picks":
        past = [p for p in history if p.get("category") == kind]
        previous = {key for p in past[-5:] for key in p.get("items", [])}
        seen = set()
        eligible = []
        for m, _ in pool:
            if str(m["id"]) in previous or not 1 <= (m.get("episodes") or 0) <= 14:
                continue
            if (m.get("averageScore") or 0) < 75 or m.get("status") != "FINISHED":
                continue
            if any(e["relationType"] == "PREQUEL" for e in m["relations"]["edges"]):
                continue
            tags = [GENRES[g] for g in m["genres"] if g in GENRES]
            if not tags:
                continue
            detail = " • ".join(tags[:2])
            if m.get("duration"):
                detail += f"  |  {m['duration']} دقيقة للحلقة"
            row = (str(m["id"]), label(m), detail, str(m["episodes"]))
            eligible.append((tags[0], row))
            if len(rows) < 3 and tags[0] not in seen:
                seen.add(tags[0])
                rows.append(row)
        if len(rows) < 2:
            if records is None:
                page = 2 + len(past) % 5
                return make_card(kind, now, history, config, fetch(kind, now, page))
            print("Picks unavailable: fewer than two eligible genres")
            return None
        # After five newer cards, a previously used lineup becomes eligible
        # again. Try the same number of titles from this page only.
        used = {frozenset(p["items"]) for p in past if p.get("items")}
        if frozenset(row[0] for row in rows) in used:
            for option in combinations(eligible, len(rows)):
                ids = frozenset(row[0] for _, row in option)
                if len(ids) != len(rows) or ids in used:
                    continue
                if len({genre for genre, _ in option}) != len(rows):
                    continue
                rows = [row for _, row in option]
                print("Picks: replaced repeated lineup from existing page")
                break
            else:
                print("Picks unavailable: no unused lineup on this page")
                return None
        title, sub = "ترشيحات قصيرة", "مواسم اكتمل عرضها  •  عدد الحلقات"
        caption = "عندك وقت لموسم قصير؟ اخترنا لك أعمال بأجواء مختلفة، كل موسم منها 14 حلقة أو أقل.\n"
        short = min(rows, key=lambda row: int(row[3]))
        caption += f"لو تبدأ بـ {short[1]} عندك {short[3]} حلقة. وش اختيارك؟"
    else:
        for m, _ in pool:
            if m.get("status") == "RELEASING" and m.get("trending"):
                rows.append(
                    (
                        str(m["id"]),
                        label(m),
                        " • ".join([GENRES[g] for g in m["genres"] if g in GENRES][:3]),
                        f"{len(rows)+1:02}",
                    )
                )
            if len(rows) == 5:
                break
        if len(rows) < 3:
            return None
        title, sub = "رادار الأنمي", "الرائج بين مسلسلات الأنمي المعروضة حاليًا"
        caption = f"متصدر قائمتنا اليوم {rows[0][1]}\nترتيب مختاراتنا حسب الرواج على AniList في {stamp}، وليس حسب التقييم. أي عمل يستحق مركزًا أعلى؟"
    if not rows:
        return None
    ids = [row[0] for row in rows]
    key = hashlib.sha256((kind + ":" + ",".join(ids)).encode()).hexdigest()[:24]
    if any(p.get("card_key") == key for p in history):
        return None
    caption += "\nالمصدر AniList" if kind != "ranking" else ""
    if len(caption) > 250:
        print(f"Card unavailable: {kind} caption exceeds 250 characters")
        return None
    return dict(
        category=kind,
        title=title,
        subtitle=sub,
        stamp=stamp,
        rows=rows,
        items=ids,
        card_key=key,
        tweet=caption,
        url="https://anilist.co/search/anime#outako-" + key,
    )


def render(card):
    """Render precise data rows on our own backdrop. No external artwork requests."""
    if not features.check("raqm"):
        raise RuntimeError("Arabic layout unavailable")
    im = Image.new("RGB", (1200, 1080), "#10111b")
    art = (ROOT / "docs/cover.svg").read_text().split("base64,")[1].split('"')[0].strip()
    top = Image.open(io.BytesIO(base64.b64decode(art))).convert("RGB").resize((1200, 400))
    top = Image.blend(top, Image.new("RGB", top.size, "#10111b"), 0.22)
    im.paste(top, (0, -37))
    d = ImageDraw.Draw(im, "RGBA")
    for x in range(1200):
        d.line((x, 0, x, 363), fill=(16, 17, 27, int(240 * min(1, max(0, (x - 280) / 540)))))
    for y in range(180, 365):
        d.line((0, y, 1200, y), fill=(16, 17, 27, int(255 * (y - 180) / 184)))
    coral, white, lilac, muted = "#ff6975", "#fafaff", "#bbaaff", "#bfc0d6"

    def put(x, y, text, size, color=white, anchor="lm", width=1080):
        while size >= 18:
            f = ImageFont.truetype("DejaVuSans-Bold.ttf", size)
            if d.textlength(text, font=f) <= width:
                d.text((x, y), text, font=f, fill=color, anchor=anchor)
                return
            size -= 1
        raise ValueError("Title exceeds safe width")

    put(1144, 60, "OutakoNews   /   " + card["stamp"], 24, coral, "rm")
    put(1144, 160, card["title"], 65, white, "rm", 700)
    put(1144, 246, card["subtitle"], 30, lilac, "rm", 660)
    rows = card["rows"]
    h = min(196, 650 // len(rows))
    y = 330 + (650 - h * len(rows)) // 2
    for i, (_, name, detail, value) in enumerate(rows):
        cy = y + (h - 12) // 2
        d.rounded_rectangle(
            (48, y, 1152, y + h - 12), radius=22, fill="#1c1e2e", outline="#343647", width=2
        )
        color = (coral, lilac, "#6ae1ce")[i % 3]
        d.rounded_rectangle((49, y + 19, 56, y + h - 31), radius=3, fill=color)
        lines = wrap(name, width=45) if len(name) > 45 else [name]
        if len(lines) > 2:
            lines = [name]
        for j, line in enumerate(lines):
            put(
                84,
                cy - 19 + int((j - (len(lines) - 1) / 2) * 31),
                line,
                33 if len(lines) == 1 else 26,
                width=787,
            )
        put(84, cy + 31, detail, 23, muted, width=788)
        put(1108, cy, value, 48, color, "rm", 208)
        y += h
    put(55, 1020, "@OutakoNews", 28, coral)
    put(1144, 1020, "DATA   /   AniList", 22, muted, "rm")
    output = io.BytesIO()
    im.save(output, "JPEG", quality=92, subsampling=0)
    return output.getvalue()


START = datetime(2026, 12, 21, tzinfo=KSA)
END = START + timedelta(days=30)
GOALS = {"followers": 100, "views": 15000, "mean": 100, "best": 1000, "reposts": 30}
ACTIONS = ("likes", "retweets", "quotes", "bookmarks", "replies")


def read_state(path):
    import json

    try:
        return json.loads(path.read_text(encoding="utf8")).get("campaign", {})
    except (OSError, ValueError):
        return {}


def followers(state, token, now):
    """One owner lookup per Riyadh day using the existing live access token."""
    day = now.astimezone(KSA).date().isoformat()
    if not START <= now < END or not token or state.get("attempt") == day:
        return
    state["attempt"] = day
    try:
        r = requests.get(
            "https://api.x.com/2/users/me",
            params={"user.fields": "public_metrics,protected,withheld"},
            headers={"Authorization": "Bearer " + token},
            timeout=10,
        )
        r.raise_for_status()
        user = r.json()["data"]
        n = user["public_metrics"]["followers_count"]
        if user["username"].lower() != "outakonews" or type(n) != int or n < 0:
            raise ValueError("Invalid account data")
        state.setdefault("audience", {})[day] = n
        state["audience"] = dict(sorted(state["audience"].items())[-90:])
        state["audience_status"] = "ok"
        state["audience_at"] = now.isoformat()
        state.setdefault("visibility", {})["account"] = {
            "checked_at": now.isoformat(), **visibility.indicators(user, "protected"),
        }
    except (requests.RequestException, KeyError, ValueError, TypeError, AttributeError) as exc:
        state["audience_status"] = "unavailable"
        print("Follower lookup unavailable:", type(exc).__name__)


def summarize(entries):
    rows = [e["metrics"] for e in entries if e.get("metrics", {}).get("views") is not None]
    views = sum(m["views"] for m in rows)
    day = [e["day_one"] for e in entries if e.get("day_one") is not None]
    return {
        "published": len(entries),
        "measured": len(rows),
        "views": views if rows else None,
        "mean": round(views / len(rows), 2) if rows else None,
        "best": max((m["views"] for m in rows), default=None),
        **editorial.actions(rows),
        "day_count": len(day),
        "day_mean": round(sum(day) / len(day), 2) if day else None,
    }


WEEK_START = datetime(2026, 12, 24, tzinfo=KSA)
WEEK_END = WEEK_START + timedelta(days=7)
WEEK_GOALS = dict(followers=10, views=1500, mean=30, best=250, reposts=5, saves=5)


def growth_week(state, now):
    """Last in-week export for the post cohort, and separate daily audience endpoints."""
    if now < WEEK_START:
        return None
    last = state.get("week") or {}
    report = dict(start=WEEK_START.isoformat(), end=WEEK_END.isoformat(),
                  goals=WEEK_GOALS, closed=now >= WEEK_END)
    if now < WEEK_END:
        # The campaign ledger is keyed by ID; never sum cumulative daily snapshots.
        rows = [row for row in state["ledger"].values()
                if WEEK_START <= datetime.fromisoformat(row["posted"]) <= now]
        report.update(as_of=now.isoformat(), total=summarize(rows), window=editorial.score(rows))
    elif last.get("start") == report["start"] and last.get("as_of"):
        # Never attribute later views to the week, including during the first run after midnight.
        report.update(as_of=last["as_of"], total=last["total"], window=last["window"])
    audience = state.get("audience") or {}
    first = WEEK_START.date().isoformat()
    day = min(now.astimezone(KSA).date(), WEEK_END.date()).isoformat()
    base, current = audience.get(first), audience.get(day)
    delta = current - base if type(current) is int and type(base) is int else None
    report.update(baseline=base, audience_day=day, followers=current, net_followers=delta)
    return report


def campaign(state, news, clips, now):
    """Persist one latest snapshot per post, including clips overwritten by Windows."""
    if state.get("frozen"):
        return state
    ledger = state.setdefault("ledger", {})
    for post in news + clips:
        tid = str(post.get("tweet_id") or "")
        try:
            published = datetime.fromisoformat(post["posted_at"].replace("Z", "+00:00"))
            if not tid.isdigit() or not START <= published < END or published > now:
                continue
        except (KeyError, ValueError, AttributeError, TypeError):
            continue
        group = post.get("category") or ("amv" if post.get("type") == "amv" else "news")
        row = ledger.setdefault(tid, {"group": group, "posted": published.isoformat()})
        for field in ("style", "v5_arm", "card_copy", "news_prompt", "caption_style"):
            if post.get(field):
                row.setdefault(field, post[field])
        m = post.get("metrics") or {}
        if type(m.get("views")) != int or m["views"] < 0:
            continue
        try:
            measured = datetime.fromisoformat(m["updated_at"].replace("Z", "+00:00"))
            if not published <= measured <= min(now, END):
                continue
            discovery.capture(row, m, published, measured)
            if timedelta(hours=24) <= measured - published <= timedelta(hours=32):
                editorial.capture(row, m)
                row.setdefault("day_one", m["views"])
            if row.get("metrics") and measured <= datetime.fromisoformat(
                row["metrics"]["updated_at"].replace("Z", "+00:00")
            ):
                continue
        except (ValueError, KeyError, TypeError, AttributeError):
            continue
        row["metrics"] = {k: m[k] for k in ("views", "updated_at", "unavailable", *ACTIONS) if k in m}
    state.update(
        start=START.isoformat(),
        end=END.isoformat(),
        goals=GOALS,
        baseline_followers=0,
        frozen=now >= END,
        total=summarize(list(ledger.values())),
        groups={
            k: summarize([r for r in ledger.values() if r["group"] == k])
            for k in (*KINDS, "news", "amv")
        },
    )
    state["total"]["followers"] = next(
        iter(dict(sorted(state.get("audience", {}).items(), reverse=True)).values()), None
    )
    try:
        state["v6"] = discovery.report(state, now.astimezone(KSA))
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        print("V6 summary unavailable:", type(exc).__name__)
    try:
        state["week"] = growth_week(state, now)
    except (KeyError, TypeError, ValueError, AttributeError) as exc:
        # Keep the previous dated snapshot on failure, never block the campaign write.
        print("Weekly summary unavailable:", type(exc).__name__)
    return state
