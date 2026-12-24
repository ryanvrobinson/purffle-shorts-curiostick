"""Step 3 analysis: read cached YouTube data, compute the view-drop diagnosis.
Reads data/cache/*.json (never re-calls the API), writes data/cache/analysis.json.
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from zoneinfo import ZoneInfo

IST = ZoneInfo("Asia/Kolkata")
CACHE = Path("data/cache")
_summary = json.loads((CACHE / "collection_summary.json").read_text())
NOW = datetime.fromisoformat(_summary["collected_at_ist"])


def parse_iso(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def duration_seconds(iso: str) -> float:
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not m:
        return 0.0
    h, mi, sec = (int(g) if g else 0 for g in m.groups())
    return h * 3600 + mi * 60 + sec


def main() -> None:
    videos = json.loads((CACHE / "videos_list.json").read_text()).get("items", [])
    ch = json.loads((CACHE / "channels_mine.json").read_text()).get("items", [{}])[0]
    stats = ch.get("statistics", {})

    rows = []
    for v in videos:
        sn = v.get("snippet", {}) or {}
        cd = v.get("contentDetails", {}) or {}
        st = v.get("statistics", {}) or {}
        status = v.get("status", {}) or {}
        pd = v.get("processingDetails", {}) or {}
        published = parse_iso(sn.get("publishedAt", ""))
        rows.append({
            "id": v["id"],
            "title": sn.get("title", ""),
            "published_at": sn.get("publishedAt", ""),
            "published_ist": published.astimezone(IST).isoformat(),
            "duration_sec": duration_seconds(cd.get("duration", "")),
            "duration": cd.get("duration", ""),
            "views": int(st.get("viewCount") or 0),
            "likes": int(st.get("likeCount") or 0),
            "comments": int(st.get("commentCount") or 0),
            "privacy": status.get("privacyStatus"),
            "publish_at": status.get("publishAt"),
            "processing_state": pd.get("processingStatus"),
            "processing_failure": pd.get("failureReason"),
            "age_days": max(0.0, (NOW - published).total_seconds() / 86400),
            "is_short": duration_seconds(cd.get("duration", "")) <= 60,
            "views_per_day": (int(st.get("viewCount") or 0)) / max((NOW - published).total_seconds() / 86400, 1/24),
        })

    rows.sort(key=lambda r: r["published_at"], reverse=True)
    shorts = [r for r in rows if r["is_short"]]
    latest20 = shorts[:20]

    ch_median_views = median([r["views"] for r in shorts]) if shorts else 0
    ch_median_vpd = median([r["views_per_day"] for r in shorts]) if shorts else 0
    ch_median_like_rate = median([(r["likes"] / r["views"]) if r["views"] else 0 for r in shorts]) if shorts else 0

    flags = []
    for r in latest20:
        f = []
        if r["views"] < 10:
            f.append("views<10")
        elif r["views"] < 50:
            f.append("views<50")
        elif r["views"] < 100:
            f.append("views<100")
        like_rate = (r["likes"] / r["views"]) if r["views"] else 0
        if r["views"] > 0 and like_rate < 0.5 * ch_median_like_rate and ch_median_like_rate > 0:
            f.append("low_like_rate")
        if r["age_days"] > 2 and r["views_per_day"] < 0.3 * ch_median_vpd and ch_median_vpd > 0:
            f.append("low_views_per_day")
        r["flags"] = f
        r["like_rate"] = round(like_rate, 4)
        flags.append({k: r[k] for k in ("id", "title", "published_ist", "duration_sec", "views", "like_rate", "views_per_day", "flags")})

    # Decline: views-per-day by publish month
    by_month = {}
    for r in shorts:
        key = r["published_at"][:7]
        by_month.setdefault(key, []).append(r["views_per_day"])
    decline = {k: round(median(v), 1) for k, v in sorted(by_month.items())}

    # Success contrast: top shorts by views per day vs bottom
    spd = sorted(shorts, key=lambda r: r["views_per_day"], reverse=True)
    top5 = spd[:5]
    bottom5 = spd[-5:]

    analysis = {
        "collection_time_ist": NOW.isoformat(),
        "channel": ch.get("snippet", {}).get("title"),
        "channel_subscribers": stats.get("subscriberCount"),
        "total_videos_fetched": len(rows),
        "shorts_fetched": len(shorts),
        "channel_median": {
            "views": ch_median_views,
            "views_per_day": round(ch_median_vpd, 2),
            "median_like_rate": round(ch_median_like_rate, 4),
        },
        "latest_20_shorts": flags,
        "decline_views_per_day_by_month": decline,
        "top5_by_views_per_day": [{"id": r["id"], "title": r["title"], "published_ist": r["published_ist"], "views": r["views"], "vpd": round(r["views_per_day"], 1)} for r in top5],
        "bottom5_by_views_per_day": [{"id": r["id"], "title": r["title"], "published_ist": r["published_ist"], "views": r["views"], "vpd": round(r["views_per_day"], 1)} for r in bottom5],
        "last_48h_snapshot": [{"id": r["id"], "title": r["title"], "published_ist": r["published_ist"], "views": r["views"], "age_hours": round(r["age_days"] * 24, 1)} for r in shorts if r["age_days"] <= 2],
        "processing_issues": [{"id": r["id"], "title": r["title"], "state": r["processing_state"], "failure": r["processing_failure"], "privacy": r["privacy"], "publish_at": r["publish_at"]} for r in rows if r["processing_state"] or r["privacy"] != "public"],
    }
    (CACHE / "analysis.json").write_text(json.dumps(analysis, indent=2, ensure_ascii=False))

    print(f"Channel: {analysis['channel']} subs={analysis['channel_subscribers']}")
    print(f"Fetched {analysis['total_videos_fetched']} videos, {analysis['shorts_fetched']} Shorts")
    print(f"Channel median: views={ch_median_views:,}, vpd={ch_median_vpd:.1f}, like rate={ch_median_like_rate:.4f}")
    print("\nLatest 20 Shorts (flags):")
    for f in flags:
        print(f"  {f['published_ist'][:16]} {f['duration_sec']:5.0f}s {f['views']:>6,} views {f['flags']}  {f['title'][:70]}")
    print("\nDecline (median views/day by publish month):")
    for k, v in decline.items():
        print(f"  {k}: {v}")
    print("\nLast-48h snapshot:")
    for r in analysis["last_48h_snapshot"]:
        print(f"  {r['published_ist'][:16]} {r['views']:>6,} views ({r['age_hours']}h old)  {r['title'][:60]}")
    print("\nProcessing/visibility issues:")
    for r in analysis["processing_issues"]:
        print(f"  {r['id']} {r['state']} {r['privacy']} {r['failure']}  {r['title'][:60]}")


if __name__ == "__main__":
    main()
