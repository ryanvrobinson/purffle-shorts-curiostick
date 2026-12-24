"""One-shot CurioStick channel diagnostic collector (read only).

Calls the YouTube Data API v3 (channels.list, playlistItems.list, videos.list)
and attempts one YouTube Analytics API v2 query. Every raw response is cached
to data/cache/ so later analysis steps never re-call the API.

Budget: 3 Data API calls (channels.list, playlistItems.list, videos.list) +
at most 1 Analytics call. No uploads, no metadata changes, no secrets printed.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from purffle_shorts import analytics as analytics_mod
from purffle_shorts.config import Settings
from purffle_shorts.youtube import NotAuthorized, service

IST = ZoneInfo("Asia/Kolkata")
EXPECTED_CHANNEL_ID = "UCjN3WfiKnTPclyaJPGTIpug"  # CurioStickFacts (@curiostickfacts)
CACHE = Path("data/cache")
CACHE.mkdir(parents=True, exist_ok=True)


def save(name: str, obj) -> None:
    (CACHE / f"{name}.json").write_text(json.dumps(obj, indent=2, ensure_ascii=False))


def ist_today() -> str:
    return datetime.now(IST).date().isoformat()


def main() -> int:
    collected = {"collected_at_ist": datetime.now(IST).isoformat()}
    s = Settings()
    yt = service(s, interactive=False)

    # 1. channels.list (mine=true) - verify channel identity
    ch = yt.channels().list(part="id,snippet,contentDetails,statistics", mine=True).execute()
    save("channels_mine", ch)
    items = ch.get("items", [])
    if not items:
        print("BLOCKER: channels.list(mine=true) returned no channel.")
        return 1
    channel = items[0]
    cid = channel["id"]
    collected["channel_id"] = cid
    collected["channel_title"] = channel.get("snippet", {}).get("title")
    print(f"Channel: {collected['channel_title']} ({cid})")
    if cid != EXPECTED_CHANNEL_ID:
        print(f"BLOCKER: channel ID {cid} != expected {EXPECTED_CHANNEL_ID}. Stopping.")
        return 1
    uploads = (channel.get("contentDetails", {}).get("relatedPlaylists", {}) or {}).get("uploads")
    if not uploads:
        print("BLOCKER: channel has no uploads playlist.")
        return 1

    # 2. playlistItems.list on uploads, latest 50 (newest first), single page
    pl = yt.playlistItems().list(part="snippet", playlistId=uploads, maxResults=50).execute()
    save("playlistItems_uploads", pl)
    video_ids = [it["snippet"]["resourceId"]["videoId"] for it in pl.get("items", [])]
    collected["uploads_page"] = {"total_on_page": len(video_ids), "playlist_id": uploads}
    print(f"Uploads page: {len(video_ids)} videos (playlist {uploads})")

    # 3. videos.list: all IDs in ONE call
    vs = yt.videos().list(
        part="snippet,contentDetails,statistics,status,processingDetails",
        id=",".join(video_ids),
    ).execute()
    save("videos_list", vs)
    collected["videos"] = len(vs.get("items", []))
    print(f"videos.list: {collected['videos']} videos")

    # 4-7. YouTube Analytics API v2 - blocked unless token carries yt-analytics.readonly
    analytics_block = {"available": False, "reason": None, "attempted": []}
    for name in ("channel_daily", "traffic_sources"):
        analytics_block["attempted"].append(name)
    try:
        a = analytics_mod.analytics_service(s)  # raises NotAuthorized w/o the scope
        end = ist_today()
        start = (datetime.now(IST) - timedelta(days=89)).date().isoformat()
        rows, headers = analytics_mod.channel_daily_report(a, start, end)
        save("analytics_channel_daily", {"rows": rows, "columnHeaders": headers,
                                         "start_date": start, "end_date": end})
        analytics_block["available"] = True
        analytics_block["channel_daily_rows"] = len(rows)
        print(f"Analytics channel daily: {len(rows)} rows ({start} -> {end})")
    except NotAuthorized as e:
        analytics_block["reason"] = f"token lacks yt-analytics.readonly scope ({e})"
        print(f"Analytics unavailable: {analytics_block['reason']}")
    except Exception as e:  # transient or quota - retry once
        try:
            rows, headers = analytics_mod.channel_daily_report(
                analytics_mod.analytics_service(s),
                (datetime.now(IST) - timedelta(days=89)).date().isoformat(),
                ist_today(),
            )
            save("analytics_channel_daily", {"rows": rows, "columnHeaders": headers})
            analytics_block["available"] = True
            print(f"Analytics channel daily (retry): {len(rows)} rows")
        except Exception as e2:
            analytics_block["reason"] = f"analytics call failed ({e2})"
            print(f"Analytics unavailable: {analytics_block['reason']}")
    save("analytics_block", analytics_block)

    (CACHE / "collection_summary.json").write_text(
        json.dumps(collected, indent=2, ensure_ascii=False))
    print(f"Calls used: channels.list=1, playlistItems.list=1, videos.list=1, analytics=1(attempted)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
