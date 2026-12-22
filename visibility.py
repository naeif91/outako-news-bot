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
    """Draft only. Name and time from the same approved row, no extra lookup."""
    card = next((p for p in news if p.get("category") == "calendar"), None)
    if not card:
        return None
    for key, name, detail, time in card.get("rows", []):
        if (not re.fullmatch(r"\d+:\d+", key) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", time)
                or not name.strip() or len(name) > 60 or re.search(r"[@#]|https?:|[\x00-\x1f]", name, re.I)
                or any(k.strip() and k.casefold() in name.casefold() for k in blocked)):
            continue
        day = detail.split()[0] if detail else ""
        if day not in {"اليوم", "غدًا"}:
            continue
        copy = (f"{name} | الحلقة {key.split(':')[1]}\n"
                f"{day} الساعة {time} بتوقيت الرياض.\n"
                "قد يختلف موعد الترجمة وتوفّر الحلقة حسب المنصة.\nالمصدر AniList")
        return {"for_id": card.get("tweet_id"), "date": card.get("stamp"), "draft": copy}
    return None
