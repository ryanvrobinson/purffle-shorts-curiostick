import pytest

from purffle_shorts import analytics
from purffle_shorts.config import Settings
from purffle_shorts.history import History
from purffle_shorts.youtube import NotAuthorized

HEADER = (
    "Video ID,Views,Likes,Subscribers gained,Stayed to watch (%),Average view duration,"
    "Average percentage viewed (%),Topic category,Video duration\n"
)


def test_import_csv_retention_metrics_and_relative_baselines(tmp_path):
    history = History(tmp_path / "history.db")
    rows = [
        "video-a,1200,80,5,62.5%,0:00:24,82.0%,Earth mysteries,0:00:30",
        "video-b,900,60,3,51%,0:00:20,70%,Earth mysteries,0:00:28",
        "video-c,2400,190,9,75%,0:00:31,95%,Earth mysteries,0:00:32",
        ",100,4,0,50%,0:00:10,40%,,0:00:15",
    ]
    path = tmp_path / "studio.csv"
    path.write_text(HEADER + "\n".join(rows), encoding="utf-8")

    result = analytics.import_csv(path, history)

    assert (result.imported, result.skipped) == (3, 1)
    imported = {row["youtube_id"]: row for row in history.analytics_metrics()}
    assert imported["video-a"]["average_view_duration"] == 24
    assert imported["video-a"]["average_percentage_viewed"] == 82
    assert imported["video-a"]["stayed_to_watch"] == 62.5
    assert imported["video-a"]["subscribers_gained"] == 5
    insights = analytics.insights(history)
    assert "Channel's own historical retention baseline" in insights
    assert "82.0%" in insights
    assert "Earth mysteries" in insights
    assert "not a target" in insights


def test_import_csv_updates_only_metrics_present_in_export(tmp_path):
    history = History(tmp_path / "history.db")
    full = tmp_path / "full.csv"
    full.write_text(HEADER + "video-a,1200,80,5,62.5%,0:00:24,82%,Earth,0:00:30\n", encoding="utf-8")
    analytics.import_csv(full, history)

    partial = tmp_path / "partial.csv"
    partial.write_text("Video ID,Average view duration\nvideo-a,0:00:27\n", encoding="utf-8")
    analytics.import_csv(partial, history)

    row = history.analytics_metrics()[0]
    assert row["average_view_duration"] == 27
    assert row["views"] == 1200
    assert row["average_percentage_viewed"] == 82


def test_import_csv_requires_video_ids_and_does_not_partially_import(tmp_path):
    history = History(tmp_path / "history.db")
    no_ids = tmp_path / "no-ids.csv"
    no_ids.write_text("Title,Views\nExample,100\n", encoding="utf-8")
    with pytest.raises(ValueError, match="Video ID"):
        analytics.import_csv(no_ids, history)

    invalid = tmp_path / "invalid.csv"
    invalid.write_text("Video ID,Views\nvalid-id,100\nbad-id,not-a-number\n", encoding="utf-8")
    with pytest.raises(ValueError, match="invalid.csv:3: views"):
        analytics.import_csv(invalid, history)
    assert history.analytics_metrics() == []


# ------------------------------------------------------------------ YouTube Analytics API v2 (mocked)


def _install_fake_analytics(monkeypatch, rows, headers, raise_on=None):
    calls = []

    def fake_build(*a, **k):
        assert k.get("cache_discovery") is False

        class Query:
            def execute(self):
                if raise_on is not None:
                    raise raise_on
                return {"rows": rows, "columnHeaders": headers}

        class Reports:
            def query(self, **params):
                calls.append(params)
                return Query()

        return type("A", (), {"reports": Reports})()

    monkeypatch.setattr("googleapiclient.discovery.build", fake_build)
    monkeypatch.setattr("purffle_shorts.youtube.get_credentials",
                        lambda *a, **k: object())
    return calls


def test_analytics_service_requests_analytics_scope(monkeypatch):
    seen = {}

    def fake_get_creds(settings, interactive=False, extra_scopes=None):
        seen["scopes"] = list(extra_scopes or [])
        return object()

    _install_fake_analytics(monkeypatch, [], [])
    monkeypatch.setattr("purffle_shorts.youtube.get_credentials", fake_get_creds)
    analytics.analytics_service(Settings())
    assert "https://www.googleapis.com/auth/yt-analytics.readonly" in seen["scopes"]
    assert "https://www.googleapis.com/auth/youtube.readonly" in seen["scopes"]


def test_channel_daily_report_forwards_date_range_and_metrics(monkeypatch):
    calls = _install_fake_analytics(
        monkeypatch,
        [["2026-11-25", 1200, 700, 240, 65.0, 90, 40, 8, 5]],
        [{"name": "day"}, {"name": "views"}, {"name": "engagedViews"},
         {"name": "averageViewDuration"}, {"name": "averageViewPercentage"},
         {"name": "likes"}, {"name": "comments"}, {"name": "shares"},
         {"name": "subscribersGained"}],
    )
    rows, headers = analytics.channel_daily_report(
        analytics.analytics_service(Settings()), "2026-11-25", "2026-12-23",
    )
    assert rows == [["2026-11-25", 1200, 700, 240, 65.0, 90, 40, 8, 5]]
    assert headers[0]["name"] == "day"
    call = calls[0]
    assert call["ids"] == "channel==MINE"
    assert call["dimensions"] == "day"
    assert call["startDate"] == "2026-11-25"
    assert call["endDate"] == "2026-12-23"
    assert call["sort"] == "day"
    for metric in ("views", "engagedViews", "averageViewDuration", "averageViewPercentage",
                   "likes", "comments", "shares", "subscribersGained"):
        assert metric in call["metrics"]


def test_traffic_sources_video_report_and_retention(monkeypatch):
    calls = _install_fake_analytics(monkeypatch, [], [])
    service = analytics.analytics_service(Settings())
    analytics.channel_traffic_sources(service, "2026-11-25", "2026-12-23")
    analytics.video_report(service, "VIDEO_ID", "2026-11-25", "2026-12-23")
    analytics.audience_retention(service, "VIDEO_ID", "2026-11-25", "2026-12-23")
    assert calls[0]["dimensions"] == "insightTrafficSourceType"
    assert calls[1]["filters"] == "video==VIDEO_ID"
    assert calls[1]["dimensions"] == "day"
    assert calls[2]["filters"] == "video==VIDEO_ID"
    assert calls[2]["dimensions"] == "elapsedVideoTimeRatio"


def test_analytics_service_propagates_not_authorized(monkeypatch):
    monkeypatch.setattr("purffle_shorts.youtube.get_credentials",
                        lambda *a, **k: (_ for _ in ()).throw(
                            NotAuthorized("token lacks required scopes (yt-analytics.readonly)")))
    monkeypatch.setattr("googleapiclient.discovery.build",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("build must not be called")))
    with pytest.raises(NotAuthorized, match="yt-analytics.readonly"):
        analytics.analytics_service(Settings())
