from purffle_shorts.outlier_lab import parse_outlier_csv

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
