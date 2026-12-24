"""Outako V6 diagnostics from existing snapshots only."""
from collections import defaultdict
from datetime import datetime, timedelta

import editorial


def capture(row, metrics, published, measured):
    """Keep the latest observed reading within two hours, never extrapolate."""
    age = (measured - published).total_seconds()
    if (0 <= age <= 7200 and age > row.get("early", {}).get("age_seconds", -1)
            and "views" not in (metrics.get("unavailable") or ())):
        row["early"] = dict(age_seconds=age, views=metrics["views"],
                            updated_at=metrics["updated_at"])


def summarize(rows):
    result = editorial.score(rows)
    early = [r["early"]["views"] for r in rows if "early" in r]
    result.update(early_count=len(early),
                  early_mean=round(sum(early) / len(early), 2) if early else None)
    views = sum(r["first_window"]["views"] for r in rows if "first_window" in r)
    for key in ("saves", "reposts"):
        result[key + "_per_100"] = (
            round(100 * result[key] / views, 2)
            if views and result[key] is not None else None)
    return result


def report(state, local):
    # Recompute gaps when a delayed Windows sync fills an earlier slot.
    timeline = sorted((datetime.fromisoformat(r["posted"]), tid, r)
                      for tid, r in state["ledger"].items())
    previous = None
    gaps = {}
    cohorts = defaultdict(list)
    for stamp, tid, row in timeline:
        kind = row["group"]
        cohorts[kind].append(row)
        if previous is not None:
            gap = (stamp - previous).total_seconds()
            gaps[tid] = gap
            bucket = "under_60m" if gap < 3600 else "60_to_119m" if gap < 7200 else "120m_plus"
            cohorts[kind + "/" + bucket].append(row)
        previous = stamp
        if kind == "news":
            # Prompt assignment, not a claim that the generated name is correct.
            arm = row.get("news_prompt", "legacy")
            cohorts[f"news/{arm}/{row.get('style', 'unknown')}"].append(row)
    audience = state.get("audience", {})
    today = audience.get(local.date().isoformat())
    prior = audience.get((local.date() - timedelta(days=1)).isoformat())
    return dict(as_of=local.isoformat(), gap_seconds=gaps,
                net_followers_day=today - prior if None not in (today, prior) else None,
                groups={key: summarize(rows) for key, rows in cohorts.items()})
