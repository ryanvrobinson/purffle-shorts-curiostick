from purffle_shorts.outlier_lab import parse_outlier_csv

import json
import os
import time
from pathlib import Path
from unittest.mock import patch

from purffle_shorts.config import Settings
from purffle_shorts.outlier_lab import (
    Researcher, cache_age_days, is_fresh, load_latest, research_context,
    research_summary, subscriber_ok,
)

CSV = """video_id,title,url,channel,channel_id,format,duration_sec,published,views,likes,comments,tags,outlier_score_vs_median,score_vs_average
abc123,The octopus has three hearts but never sleeps,https://youtu.be/abc123,CurioFacts,UCx,longform,240,2026-01-01,98000,4200,120,#nature #octopus,8.4,6.1
def456,Deep ocean discoveries and mysteries,https://youtu.be/def456,OceanDaily,UCy,longform,300,2026-02-01,450000,19000,800,#deep-ocean #mystery,12.0,9.3
ghi789,A dying star measures the universe,https://youtu.be/ghi789,SpaceDaily,UCz,shorts,58,2026-03-01,12000,600,30,#space,1.2,1.1
"""

def test_parse_outlier_csv_sorted_by_score():
    res = parse_outlier_csv(CSV)
    assert not res.errors, res.errors
    assert res.skipped == 0
    assert [r["video_id"] for r in res.rows] == ["def456", "abc123", "ghi789"]
    assert res.rows[0]["outlier_score_vs_median"] == 12.0
    assert res.rows[0]["views"] == 450000
    assert res.rows[0]["channel"] == "OceanDaily"
    assert res.rows[0]["hashtags"] == ["#deep-ocean", "#mystery"]
    assert res.rows[1]["hashtags"] == ["#nature", "#octopus"]

def test_parse_outlier_csv_topics():
    res = parse_outlier_csv(CSV)
    topics = dict(res.topics)
    assert topics.get("ocean") >= 1 or topics.get("mystery") >= 1
    assert "octopus" in topics

def test_parse_missing_required_column():
    res = parse_outlier_csv("title,views\nSomething,10\n")
    assert res.errors
    assert "video_id" in res.errors[0]

def test_parse_empty():
    res = parse_outlier_csv("")
    assert res.errors
    assert res.rows == []

def test_parse_skips_rows_without_title_or_id():
    res = parse_outlier_csv("video_id,title\nabc123,\n,Deep ocean\n")
    assert res.skipped == 2
    assert res.rows == []


def test_subscriber_threshold():
    assert subscriber_ok(49_999) is False
    assert subscriber_ok(50_000) is True
    assert subscriber_ok(50_001) is True
    assert subscriber_ok(None) is False
    assert subscriber_ok("") is False


def test_report_missing_stale_fresh(tmp_path):
    p = tmp_path / "latest.json"
    assert is_fresh(p) is False            # missing
    assert load_latest(p) is None
    p.write_text('{"date": "2026-12-14"}', encoding="utf-8")
    assert is_fresh(p) is True             # fresh
    assert load_latest(p)["date"] == "2026-12-14"
    old = time.time() - 8 * 86400          # stale: 8 days ago
    os.utime(p, (old, old))
    assert is_fresh(p) is False


def test_research_summary_token_cap():
    report = {
        "channels": [
            {
                "channel": "Zack D. Films",
                "subscriber_ok": True,
                "subscribers": 2_000_000,
                "shorts": [
                    {"title": "A surprising extinct bird discovery", "stats": {"views": 120000}, "vs_group_median": 2.4},
                    {"title": "The ocean mystery nobody explains", "stats": {"views": 90000}, "vs_group_median": 1.8},
                ],
                "long_form": [],
                "shorts_sample": 2,
                "shorts_median": 100000,
            }
        ],
        "date": "2026-12-14",
    }
    summary = research_summary(report)
    assert summary
    assert len(summary.split()) <= 150  # under 150 words, labeled as hypotheses
    assert "Zack D. Films" in summary
    assert "Hypothesis" in summary


def test_research_failed_writes_empty_report(tmp_path):
    """Failed research (no authorization) writes an empty report instead of crashing."""
    from purffle_shorts.outlier_lab import Researcher
    from purffle_shorts.youtube import NotAuthorized

    class Boom:
        def __getattr__(self, name):
            raise NotAuthorized("no token")

    s = Settings(data_dir=str(tmp_path))
    report = Researcher(s, yt=Boom()).refresh()
    assert report["channels"] == []
    assert (tmp_path / "research" / "latest.json").exists()


def test_research_context_missing_and_used(tmp_path):
    s = Settings(data_dir=str(tmp_path))
    summary, msg = research_context(s)
    assert summary == ""
    assert msg == "research: fallback (missing report)"
    p = tmp_path / "research" / "latest.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text('{"channels": [], "date": "2026-12-14"}', encoding="utf-8")
    summary, msg = research_context(s)
    assert summary == ""
    assert msg == "research: fallback (empty report)"
    report = {
        "channels": [
            {
                "channel": "Zack D. Films",
                "subscriber_ok": True,
                "subscribers": 2000000,
                "shorts": [{"title": "Extinct bird found", "stats": {"views": 1000}, "vs_group_median": 2.0}],
                "long_form": [],
                "shorts_sample": 1,
                "shorts_median": 1000,
            }
        ],
        "date": "2026-12-14",
    }
    p.write_text(json.dumps(report), encoding="utf-8")
    summary, msg = research_context(s)
    assert summary
    assert msg == "research: used 2026-12-14"

def test_set_thumbnail_called_once_after_processing(tmp_path, monkeypatch):
    from purffle_shorts.thumbnail import set_thumbnail
    captured = {"set": None}

    class FakeThumbnail:
        def __init__(self):
            self.calls = []
        def set(self, **kwargs):
            captured["set"] = kwargs
            self.calls.append(kwargs)
            return self
        def execute(self):
            return {}

    class FakeVideos:
        def list(self, **kwargs):
            return self
        def execute(self):
            return {"items": [{"processingDetails": {"processingStatus": "succeeded"}}]}

    class FakeYT:
        def __init__(self):
            self._thumb = FakeThumbnail()
        def videos(self):
            return FakeVideos()
        def thumbnails(self):
            return self._thumb

    fake = FakeYT()
    monkeypatch.setattr("purffle_shorts.youtube.service",
                        lambda settings, interactive=False: fake)
    monkeypatch.setattr("purffle_shorts.thumbnail.time.sleep", lambda *a, **k: None)

    s = Settings()
    thumb = tmp_path / "thumbnail.jpg"
    thumb.write_bytes(b"\xff\xd8\xff\xe0 fake jpeg")
    ok = set_thumbnail(s, "vid123", thumb)
    assert ok is True
    assert captured["set"] is not None
    assert captured["set"]["videoId"] == "vid123"
    assert captured["set"]["media_body"] is not None
    assert len(fake.thumbnails().calls) == 1


def test_video_details_requests_only_needed_fields():
    """videos().list must request part snippet/statistics/contentDetails
    with no fields argument."""
    from purffle_shorts.outlier_lab import Researcher

    captured = {}

    class FakeVideos:
        def list(self, **kwargs):
            captured.update(kwargs)
            return self

        def execute(self):
            return {"items": []}

    class FakeYT:
        def videos(self):
            return FakeVideos()

    researcher = Researcher(Settings())
    researcher._video_details(FakeYT(), ["vid1", "vid2"])

    assert captured["part"] == "snippet,statistics,contentDetails"
    assert captured["id"] == "vid1,vid2"
    assert "fields" not in captured


def test_video_details_groups_short_and_long_form():
    """A Short (PT45S, 10d old) and a long video (PT10M, 10d old) from a
    fake videos().list response land in the short and long_form groups."""
    from purffle_shorts.outlier_lab import Researcher

    now = __import__("datetime").datetime.now(__import__("datetime").timezone.utc)
    ten_days_ago = now - __import__("datetime").timedelta(days=10)

    items = [
        {
            "id": "short1",
            "snippet": {"title": "Short video", "publishedAt": ten_days_ago.isoformat()},
            "contentDetails": {"duration": "PT45S"},
            "statistics": {"viewCount": "1000"},
        },
        {
            "id": "long1",
            "snippet": {"title": "Long video", "publishedAt": ten_days_ago.isoformat()},
            "contentDetails": {"duration": "PT10M"},
            "statistics": {"viewCount": "5000"},
        },
    ]

    class FakeVideos:
        def list(self, **kwargs):
            return self

        def execute(self):
            return {"items": items}

    class FakeYT:
        def videos(self):
            return FakeVideos()

    researcher = Researcher(Settings())
    details = researcher._video_details(FakeYT(), ["short1", "long1"])

    groups = {}
    for d in details:
        entry = researcher._build_entry(d, now)
        groups.setdefault(entry["format"], []).append(entry["video_id"])

    assert groups.get("short") == ["short1"], groups
    assert groups.get("long_form") == ["long1"], groups
