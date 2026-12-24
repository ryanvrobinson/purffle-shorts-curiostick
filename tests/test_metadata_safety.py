"""Public metadata must never carry internal slot/publish boilerplate.

Covers P1-B: the internal "CurioStick Short — slot N | DATE (Asia/Kolkata)"
and "Scheduled to go public at HH:MM IST" lines are history-bookkeeping only
and must be rejected by a deterministic validator before any YouTube API
request. Legitimate scientific dates, measurements and times are allowed.
"""
from __future__ import annotations

from datetime import datetime
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from purffle_shorts import youtube as Y
from purffle_shorts.config import Settings
from purffle_shorts.history import History
from purffle_shorts.pipeline import Studio, final_description, final_title
from purffle_shorts.script import Script
from purffle_shorts.youtube import assert_public_metadata


def _script(title: str = "The Tiny Glass Beads That Fell After Chicxulub",
            description: str = "A story summary about tektites and the impact event.",
            hashtags=None) -> Script:
    hashtags = hashtags or ["#shorts", "#science"]
    return Script(title=title, description=description, hashtags=hashtags,
                  scenes=[], topic="impactites", style="facts", language="en",
                  hook_text="Did you know tektites are glass from asteroid impacts?")


def test_validator_rejects_internal_slot_line_in_title():
    with pytest.raises(ValueError, match="must not be public"):
        assert_public_metadata("CurioStick Short — slot 3 | 2026-12-23 (Asia/Kolkata)", "A story summary.")


def test_validator_rejects_internal_slot_line_in_description():
    with pytest.raises(ValueError, match="must not be public"):
        assert_public_metadata("Tektites #shorts",
                               "A story summary.\n\nCurioStick Short — slot 3 | 2026-12-23 (Asia/Kolkata)")


def test_validator_rejects_scheduled_to_go_public_line():
    with pytest.raises(ValueError, match="must not be public"):
        assert_public_metadata("Tektites #shorts",
                               "A story summary.\n\nScheduled to go public at 09:00 IST.")


def test_validator_allows_legitimate_scientific_dates_and_times():
    # Scientific dates/measurements/times must never be falsely rejected.
    assert_public_metadata(
        "The Chicxulub Impact 66 Million Years Ago #shorts",
        "Tektites formed 66 million years ago when the asteroid struck. "
        "The crater is 150 kilometres across and the event lasted hours.",
    )
    assert_public_metadata(
        "The South Atlantic's Two-Billion-Year Impact Scar #shorts",
        "A two-billion-year-old impact structure buried under the South Atlantic.",
    )
    assert_public_metadata(
        "Fire Rainbows #shorts",
        "Circumhorizontal arcs appear when the sun is higher than 58 degrees.",
    )


def test_validator_allows_slot_time_when_used_in_story_context():
    # "09:00 IST" inside a genuine story sentence is legitimate, not the boilerplate.
    assert_public_metadata(
        "The Midnight Sun #shorts",
        "At 09:00 IST the observatory began recording the aurora.",
    )


def test_final_title_keeps_improved_title_with_short_tag():
    s = _script()
    title = final_title(s, None)
    assert title == "The Tiny Glass Beads That Fell After Chicxulub #shorts"
    assert len(title) <= 100


def test_final_title_truncates_when_tag_would_exceed_100_chars():
    long_title = "A" * 95
    s = _script(title=long_title)
    title = final_title(s, None)
    assert len(title) <= 100


def test_final_description_has_no_internal_slot_or_publish_text():
    from purffle_shorts.config import Settings
    s = _script()
    credits = set()
    description = final_description(s, credits, Settings())
    assert "CurioStick Short — slot" not in description
    assert "Scheduled to go public" not in description
    assert "Asia/Kolkata" not in description
    assert "A story summary about tektites" in description
    assert "#shorts" in description


def test_upload_scheduled_description_excludes_internal_bookkeeping(monkeypatch, tmp_path):
    """upload_scheduled must not append the slot/publish line to the public description."""
    rec = {
        "id": 1, "youtube_id": None, "status": "rendered",
        "title": "Tektites #shorts",
        "description": "A story summary about tektites.",
        "tags": ["science"],
        "folder": str(tmp_path / "folder"),
        "video_path": str(tmp_path / "folder" / "short.mp4"),
        "duration": 30.0, "llm": "fake", "voice": "kokoro:am_fenrir",
        "approval_status": "approved", "approved_at": "2026-12-25T00:00:00+00:00",
    }
    (tmp_path / "folder").mkdir()
    (tmp_path / "folder" / "short.mp4").write_bytes(b"fake-video")
    (tmp_path / "folder" / "metadata.json").write_text("{}")

    settings = Settings(privacy="private", synthetic_media=True)
    studio = Studio(settings)
    studio.history = History(tmp_path / "history.db")
    studio.history.add_video(**rec)
    # The description test doesn't exercise ffprobe; bypass the video checks.
    monkeypatch.setattr(studio, "_pre_upload_video_check", lambda rid, r: True)
    monkeypatch.setattr("purffle_shorts.pipeline.verify_mp4", lambda path, label="": True)

    bodies = []

    def fake_upload(settings, video, body):
        bodies.append(body)
        return {"id": "vid-1"}

    monkeypatch.setattr(Y, "service", lambda settings, interactive=False: Mock())
    monkeypatch.setattr(Y, "upload", fake_upload)
    monkeypatch.setattr(Y, "find_existing_video", lambda yt, marker: None)
    # Bypass the processing-status poll: pretend processing succeeded.
    monkeypatch.setattr("purffle_shorts.thumbnail.set_thumbnail", lambda s, vid, thumb: True)

    publish_at = datetime(2026, 12, 25, 9, 0, tzinfo=ZoneInfo("Asia/Kolkata"))
    status = studio.upload_scheduled(1, publish_at, slot=3, run_date="2026-12-25")
    assert status == "scheduled"
    body = bodies[0]
    description = body["snippet"]["description"]
    assert "CurioStick Short — slot" not in description
    assert "Scheduled to go public" not in description
    assert "Asia/Kolkata" not in description
    assert "A story summary about tektites." in description
