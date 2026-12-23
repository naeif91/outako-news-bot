"""Read-only indicators from existing X responses. These do not test search ranking."""
from datetime import datetime, timedelta
import re


def indicators(data, field):
    value = data.get(field)
    withheld = data.get("withheld")
    countries = withheld.get("country_codes") if isinstance(withheld, dict) else None
    sa = None
    if isinstance(countries, list) and countries and all(isinstance(c, str) for c in countries):
        sa = "SA" in {c.upper() for c in countries}
    return {field: value if type(value) is bool else None, "withheld_sa": sa}


def observe_posts(audit, requested, posts, errors, now):
    # Never store response text, raw errors or identifiers other than our requested IDs.
    records = audit.setdefault("posts", {})
    for key, old in list(records.items()):
        try:
            if now - datetime.fromisoformat(old["checked_at"]) < timedelta(days=7):
                continue
        except (ValueError, KeyError, TypeError, AttributeError):
            pass
        del records[key]
    reasons = {}
    for err in errors or []:
        if not isinstance(err, dict):
            continue
        tid = str(err.get("resource_id") or err.get("value") or "")
        code = str(err.get("type") or "").rsplit("/", 1)[-1]
        reasons[tid] = code if code in {"resource-not-found", "not-authorized-for-resource"} else "api_error"
    for tid in requested:
        item = posts.get(tid)
        records[tid] = {
            "checked_at": now.isoformat(),
            "lookup": "returned" if item else reasons.get(tid, "omitted"),
            **indicators(item or {}, "possibly_sensitive"),
        }


def calendar_preview(news, blocked):
    """Build a caption from the supplied card, retaining each row’s day and time."""
    card = next((p for p in news if p.get("category") == "calendar"), None)
    if not card:
        return None
    lines = []
    header = "من مواعيد البث بتوقيت الرياض"
    footer = "قد يختلف موعد الترجمة وتوفّر الحلقة حسب المنصة.\nالمصدر AniList"
    for key, name, detail, time in card.get("rows", []):
        if (not re.fullmatch(r"\d+:\d+", key) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time)
                or not name.strip() or len(name) > 60 or re.search(r"[@#]|https?:|[\x00-\x1f]", name, re.I)
                or any(k.strip() and k.casefold() in name.casefold() for k in blocked)):
            continue
        day = detail.split()[0] if detail else ""
        if day not in {"اليوم", "غدًا"}:
            continue
        line = f"{day} {time} · {name} | الحلقة {key.split(':')[1]}"
        candidate = "\n".join([header, *lines, line, footer])
        if caption_ok(candidate, blocked):
            lines.append(line)
        if len(lines) == 3:
            break
    if lines:
        return {"for_id": card.get("tweet_id"), "date": card.get("stamp"),
                "draft": "\n".join([header, *lines, footer])}
    return None


def caption_ok(text, blocked):
    # Count non-Latin/non-Arabic symbols conservatively, without splitting titles.
    weight = sum(1 if ord(ch) <= 0x10ff else 2 for ch in text)
    return (weight <= 250 and not re.search(r"[@#]|https?:|www\.|[\x00-\x09\x0b-\x1f]", text, re.I)
            and not any(k.strip() and k.strip().casefold() in text.casefold() for k in blocked))
