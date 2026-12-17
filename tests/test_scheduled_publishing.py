"""Tests for the three-slot scheduled YouTube publishing pipeline.

YouTube API calls are mocked: no real upload ever happens in these tests.
"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock
from zoneinfo import ZoneInfo

import pytest

from purffle_shorts import youtube as Y
from purffle_shorts.automation import (
    SLOT_LABELS,
    SLOT_TIMES,
    SlotAutomation,
    SlotRunResult,
    slot_key,
    slot_publish_moments,
)
from purffle_shorts.config import ConfigError, Settings
from purffle_shorts.history import History
from purffle_shorts.instagram import InstagramError
from purffle_shorts.pipeline import Result
from purffle_shorts.quality import QualityCheck, QualityReport

IST = ZoneInfo("Asia/Kolkata")


def future_run_date() -> str:
    return (datetime.now(IST).date() + timedelta(days=2)).isoformat()


def test_all_three_ist_slots_convert_to_the_right_utc_times():
    """9:00 / 14:00 / 19:00 IST -> 03:30 / 08:30 / 13:30 UTC."""
    moments = slot_publish_moments("2026-10-31")
    assert moments[1] == datetime(2026, 10, 31, 9, 0, tzinfo=IST)
    assert moments[2] == datetime(2026, 10, 31, 14, 0, tzinfo=IST)
    assert moments[3] == datetime(2026, 10, 31, 19, 0, tzinfo=IST)
    assert Y.to_rfc3339(moments[1]) == "2026-10-31T03:30:00Z"
    assert Y.to_rfc3339(moments[2]) == "2026-10-31T08:30:00Z"
    assert Y.to_rfc3339(moments[3]) == "2026-10-31T13:30:00Z"


def test_slot_labels_and_times():
    assert SLOT_TIMES == {1: "09:00", 2: "14:00", 3: "19:00"}
    assert SLOT_LABELS == {1: "9:00 AM IST", 2: "2:00 PM IST", 3: "7:00 PM IST"}


def test_slot_key_format():
    assert slot_key("2026-10-31", 2) == "2026-10-31-slot-2"
    assert slot_key("2026-10-31", 1) != slot_key("2026-11-01", 1)


# ------------------------------------------------------------------ ledger (persistent history)

def test_ledger_persists_across_history_instances(tmp_path):
    db = tmp_path / "history.db"
    h1 = History(db)
    key = "2026-10-31-slot-1"
    assert h1.is_slot_done(key) is False
    h1.record_slot(key, "2026-10-31", 1, "2026-10-31T03:30:00Z",
                   "scheduled", youtube_id="vid1", title="T #shorts")

    h2 = History(db)  # new instance, same file = persistent across runs
    assert h2.is_slot_done(key) is True
    row = h2.get_slot(key)
    assert row["youtube_id"] == "vid1"
    assert row["status"] == "scheduled"
    assert row["publish_at_utc"] == "2026-10-31T03:30:00Z"


def test_ledger_record_slot_updates_in_place(tmp_path):
    h = History(tmp_path / "history.db")
    key = "2026-10-31-slot-3"
    h.record_slot(key, "2026-10-31", 3, "2026-10-31T13:30:00Z", "failed",
                  error="quality gate failed")
    h.record_slot(key, "2026-10-31", 3, "2026-10-31T13:30:00Z", "scheduled",
                  youtube_id="vid3", title="T #shorts")
    row = h.get_slot(key)
    assert row["status"] == "scheduled"
    assert row["youtube_id"] == "vid3"
    assert row["error"] is None


def test_slot_done_requires_scheduled_status(tmp_path):
    """Only a successfully scheduled slot blocks re-publication; failed/queued stays retriable
    and never wipes previously recorded history for other slots."""
    h = History(tmp_path / "history.db")
    key = "2026-10-31-slot-2"
    assert h.is_slot_done(key) is False
    h.record_slot(key, "2026-10-31", 2, "2026-10-31T08:30:00Z", "failed",
                  error="LLM provider failed")
    assert h.is_slot_done(key) is False  # failed -> not done, slot can be retried
    h.record_slot(key, "2026-10-31", 2, "2026-10-31T08:30:00Z", "queued",
                  error="quota reached")
    assert h.is_slot_done(key) is False  # queued -> not done, not blindly retried
    h.record_slot(key, "2026-10-31", 2, "2026-10-31T08:30:00Z", "scheduled",
                  youtube_id="vid2", title="T #shorts")
    assert h.is_slot_done(key) is True
    # A different slot on the same date is unaffected.
    other = "2026-10-31-slot-1"
    assert h.is_slot_done(other) is False


def test_slot_instagram_state_survives_history_reopen(tmp_path):
    db = tmp_path / "history.db"
    key = "2026-11-30-slot-1"
    history = History(db)
    history.record_slot(
        key, "2026-11-30", 1, "2026-11-30T03:30:00Z",
        "scheduled", youtube_id="yt-id", video_id=17,
    )
    state = {"status": "processing", "container_id": "container-id", "video_url": "https://cdn.test/reel.mp4"}
    history.save_slot_instagram_state(key, state)

    reopened = History(db)

    assert reopened.get_slot(key)["video_id"] == 17
    assert reopened.get_slot_instagram_state(key) == state


def test_slot_history_merge_preserves_newer_instagram_state_from_old_remote_db(tmp_path):
    from scripts.merge_slot_history import merge

    local_path = tmp_path / "local.db"
    history = History(local_path)
    key = "2026-11-30-slot-2"
    history.record_slot(key, "2026-11-30", 2, "2026-11-30T08:30:00Z",
                        "scheduled", youtube_id="yt-id", video_id=22)
    state = {"status": "ready", "container_id": "container-id"}
    history.save_slot_instagram_state(key, state)

    remote_path = tmp_path / "old-remote.db"
    with sqlite3.connect(remote_path) as remote:
        remote.execute(
            """CREATE TABLE slot_uploads (
                key TEXT PRIMARY KEY, run_date TEXT NOT NULL, slot INTEGER NOT NULL,
                publish_at_utc TEXT NOT NULL, youtube_id TEXT, title TEXT, status TEXT NOT NULL,
                created_at TEXT NOT NULL, updated_at TEXT, error TEXT
            )"""
        )
        remote.execute(
            "INSERT INTO slot_uploads VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, "2026-11-30", 2, "2026-11-30T08:30:00Z", "yt-id", "old",
             "scheduled", "2000-01-01T00:00:00+00:00", "2000-01-01T00:00:00+00:00", None),
        )

    assert merge(str(remote_path), str(local_path)) == 1
    current = History(local_path)
    assert current.get_slot_instagram_state(key) == state
    assert current.get_slot(key)["video_id"] == 22
    assert current.get_slot(key)["instagram_status"] == "not_requested"


# ------------------------------------------------------------------ fake pipeline pieces used below

class FakeStudio:
    """Stand-in for Studio: renders nothing, just returns a rendered Result."""

    def __init__(self, tmp_path: Path, history: History):
        self.tmp_path = tmp_path
        self.history = history
        self.calls = 0
        self.upload_calls = []
        self.fail_upload = None

    def make(self, *a, **k):
        self.calls += 1
        folder = self.tmp_path / f"out/video{self.calls}"
        folder.mkdir(parents=True)
        video = folder / "short.mp4"
        video.write_bytes(b"fake-video-bytes")
        (folder / "metadata.json").write_text(json.dumps({
            "title": "Test Title #shorts",
            "description": "A test description.",
            "tags": ["test", "shorts"],
            "category_id": "27",
            "language": "en",
        }), encoding="utf-8")
        rid = self.history.add_video(
            subject="x", source="niche", topic="t", style="facts", language="en",
            title="Test Title #shorts", description="A test description.", tags=["test"],
            folder=str(folder), video_path=str(video), duration=45.0,
            llm="fake", voice="silent:fake", status="rendered")
        return Result(True, "Test Title #shorts", folder, video, "rendered",
                      record_id=rid, seconds=1.0)

    def upload_scheduled(self, rid, publish_at, result=None, slot=None, run_date=None):
        from purffle_shorts.history import now_iso
        self.upload_calls.append((rid, publish_at, slot, run_date))
        if self.fail_upload is not None:
            raise self.fail_upload
        self.history.update_video(rid, status="scheduled", youtube_id="vid-slot-1",
                                  uploaded_at=now_iso(),
                                  publish_at=Y.to_rfc3339(publish_at))
        return "scheduled"


class FakeGate:
    """Stand-in for QualityGate with a programmable report."""

    def __init__(self, passed: bool = True, message: str = "all good"):
        self.passed = passed
        self.message = message

    def check(self, result):
        check = QualityCheck("gate", self.passed, self.message,
                             details={"method": "automated"})
        return QualityReport(passed=self.passed, checks=[check],
                             video_path=result.video or Path("x.mp4"))


def test_private_upload_with_future_publish_at(tmp_path, monkeypatch):
    """The scheduled upload body is private with publishAt in UTC for the IST slot."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    run_date = future_run_date()
    expected_publish_at = Y.to_rfc3339(slot_publish_moments(run_date)[1])
    auto = SlotAutomation(settings, slot=1, run_date=run_date,
                          dry_run=False, studio=studio, history=history)
    # Patch the quality gate so the fake video "passes" without ffmpeg.
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    result = auto.run_slot()

    assert result.ok is True
    assert result.uploaded is True
    assert result.youtube_id == "vid-slot-1"
    assert result.publish_at_utc == expected_publish_at
    assert result.dry_run is False
    assert len(studio.upload_calls) == 1
    rid, publish_at, slot, run_date = studio.upload_calls[0]
    assert slot == 1 and run_date == auto.run_date
    assert Y.to_rfc3339(publish_at) == expected_publish_at
    # The slot is durably recorded with its YouTube id.
    assert history.is_slot_done(slot_key(run_date, 1)) is True


def test_build_body_scheduled_is_private_with_future_publish_at():
    """Direct coverage: upload metadata is private + future publishAt (no public upload)."""
    body = Y.build_body(
        Settings(privacy="public", synthetic_media=True),
        "Octopus facts #shorts", "A description.", ["octopus", "science"], "27", "en",
        datetime(2026, 11, 1, 3, 30, tzinfo=timezone.utc),
    )
    assert body["status"]["privacyStatus"] == "private"
    assert body["status"]["publishAt"] == "2026-11-01T03:30:00Z"
    assert body["status"]["containsSyntheticMedia"] is True


def test_duplicate_slot_is_not_uploaded_twice(tmp_path, monkeypatch):
    """Idempotency: a completed slot is skipped on the next run (no re-upload)."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)

    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=2, run_date=future_run_date(),
                          dry_run=False, studio=studio, history=history)

    r1 = auto.run_slot()
    assert r1.uploaded is True
    assert r1.youtube_id == "vid-slot-1"

    r2 = auto.run_slot()  # same date + slot -> already done
    assert r2.skipped is True
    assert r2.ok is True
    assert r2.youtube_id == "vid-slot-1"
    assert len(studio.upload_calls) == 1  # no re-upload


def test_slot_publishes_instagram_for_the_same_scheduled_video(tmp_path, monkeypatch):
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate", lambda _settings: FakeGate())
    calls = []

    def publish_instagram(settings, result, *, publish_at, state_key, state_store):
        calls.append(
            (settings, result, {
                "publish_at": publish_at,
                "state_key": state_key,
                "state_store": state_store,
            })
        )
        return True

    monkeypatch.setattr("purffle_shorts.instagram.publish_reel", publish_instagram)
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"))
    run_date = future_run_date()
    automation = SlotAutomation(
        settings,
        slot=1,
        run_date=run_date,
        dry_run=False,
        studio=studio,
        history=history,
        publish_instagram=True,
    )

    result = automation.run_slot()

    assert result.ok and result.uploaded and result.instagram_published
    assert result.instagram_error == ""
    assert len(studio.upload_calls) == 1
    assert len(calls) == 1
    assert calls[0][1] is result.video_result
    assert calls[0][2]["state_key"] == slot_key(run_date, 1)
    assert calls[0][2]["state_store"] is history
    assert calls[0][2]["publish_at"] == slot_publish_moments(run_date)[1]
    assert history.get_slot(slot_key(run_date, 1))["video_id"] == result.video_result.record_id


def test_instagram_failure_recovers_without_reuploading_youtube(tmp_path, monkeypatch):
    from purffle_shorts.instagram import InstagramError

    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate", lambda _settings: FakeGate())
    calls = {"publish": 0, "resume": 0}

    def fail_instagram(_settings, _result, *, publish_at, state_key, state_store):
        calls["publish"] += 1
        state_store.save_slot_instagram_state(
            state_key,
            {"status": "processing", "container_id": "container-id", "video_url": "https://cdn.test/reel.mp4"},
        )
        raise InstagramError("processing timed out")

    def resume_instagram(_settings, *, state_key, state_store, publish_at):
        calls["resume"] += 1
        return True

    monkeypatch.setattr("purffle_shorts.instagram.publish_reel", fail_instagram)
    monkeypatch.setattr("purffle_shorts.instagram.resume_reel", resume_instagram)
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"))
    run_date = future_run_date()
    automation = SlotAutomation(
        settings, slot=2, run_date=run_date, studio=studio, history=history, publish_instagram=True
    )

    first = automation.run_slot()
    assert first.ok and first.uploaded
    assert first.instagram_error == "processing timed out"
    assert first.instagram_published is False

    retry = automation.run_slot()
    assert retry.ok and retry.skipped and retry.instagram_published
    assert retry.instagram_error == ""
    assert calls == {"publish": 1, "resume": 1}
    assert len(studio.upload_calls) == 1


def test_instagram_failure_keeps_youtube_scheduled_and_retry_does_not_reupload(
    tmp_path, monkeypatch
):
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate", lambda _settings: FakeGate())
    publish_calls = 0

    def publish_instagram(_settings, _result, *, publish_at, state_key, state_store):
        nonlocal publish_calls
        publish_calls += 1
        if publish_calls == 1:
            raise InstagramError("Instagram service unavailable")
        return True

    monkeypatch.setattr("purffle_shorts.instagram.publish_reel", publish_instagram)
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"))
    run_date = future_run_date()
    first = SlotAutomation(
        settings,
        slot=2,
        run_date=run_date,
        studio=studio,
        history=history,
        publish_instagram=True,
    ).run_slot()

    assert first.ok and first.uploaded
    assert first.instagram_error == "Instagram service unavailable"
    assert history.is_slot_done(slot_key(run_date, 2))
    state = history.get_slot(slot_key(run_date, 2))
    assert state["generation_status"] == "succeeded"
    assert state["render_status"] == "succeeded"
    assert state["youtube_upload_status"] == "succeeded"
    assert state["youtube_schedule_status"] == "scheduled"
    assert state["instagram_status"] == "failed"

    retry = SlotAutomation(
        settings,
        slot=2,
        run_date=run_date,
        studio=studio,
        history=history,
        publish_instagram=True,
    ).run_slot()

    assert retry.ok and retry.skipped and retry.instagram_published
    assert len(studio.upload_calls) == 1
    assert publish_calls == 2


def test_instagram_retry_uses_the_youtube_slot_catch_up_time(tmp_path, monkeypatch):
    history = History(tmp_path / "history.db")
    run_date = future_run_date()
    key = slot_key(run_date, 1)
    target = slot_publish_moments(run_date)[1] + timedelta(days=1)
    history.record_slot(key, run_date, 1, Y.to_rfc3339(target), "scheduled", youtube_id="yt-id")
    history.save_slot_instagram_state(key, {"status": "ready", "container_id": "container-id"})
    studio = FakeStudio(tmp_path, history)
    calls = []
    def resume_instagram(_settings, *, state_key, state_store, publish_at):
        calls.append(publish_at)
        return True

    monkeypatch.setattr("purffle_shorts.instagram.resume_reel", resume_instagram)
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"))
    automation = SlotAutomation(
        settings, slot=1, run_date=run_date, studio=studio, history=history, publish_instagram=True
    )

    result = automation.run_slot()

    assert result.ok and result.skipped and result.instagram_published
    assert calls == [target]
    assert result.publish_at_utc == Y.to_rfc3339(target)


def test_dry_run_never_publishes(tmp_path, monkeypatch):
    """Manual dry run: generation and QC run, but YouTube is never called."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    calls = []
    monkeypatch.setattr(Y, "upload", lambda settings, video, body: calls.append(body) or {"id": "v"})
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=1, run_date=future_run_date(),
                          dry_run=True, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is True
    assert result.dry_run is True
    assert result.uploaded is False
    assert calls == []  # nothing uploaded


def test_past_slot_is_missed_without_shifting_to_an_unrelated_slot(tmp_path, monkeypatch):
    """Slots 1 and 2 require an explicit future target after the nominal time passes."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    calls = []
    monkeypatch.setattr(Y, "upload", lambda settings, video, body: calls.append(body) or {"id": "v"})
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    yesterday = "2026-10-30"  # guaranteed in the past regardless of when this runs
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=1, run_date=yesterday,
                          dry_run=False, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is False
    assert result.skipped is True
    assert "missed slot" in result.error
    assert studio.calls == 0
    assert studio.upload_calls == []
    assert calls == []  # upload_scheduled is faked; no direct Y.upload call
    row = history.get_slot(slot_key(yesterday, 1))
    assert row["status"] == "missed"
    assert row["publish_at_utc"] == "2026-10-30T03:30:00Z"


def test_missed_slot_manual_recovery_uses_explicit_future_time(tmp_path, monkeypatch):
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda _settings: FakeGate())
    run_date = "2026-10-30"
    key = slot_key(run_date, 1)
    nominal = slot_publish_moments(run_date)[1]
    history.record_slot(key, run_date, 1, Y.to_rfc3339(nominal), "missed", error="publish time passed")
    history.record_failure(run_date, 1, key, None, "schedule", "missed slot", rendered=False)
    override = (datetime.now(IST) + timedelta(days=1)).replace(second=0, microsecond=0)

    result = SlotAutomation(
        Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data")),
        slot=1, run_date=run_date, studio=studio, history=history,
        publish_at_override=override.isoformat(),
    ).run_slot()

    assert result.ok and result.uploaded
    assert result.publish_at_utc == Y.to_rfc3339(override)
    assert len(studio.upload_calls) == 1
    state = history.get_slot(key)
    assert state["status"] == "scheduled"
    assert state["youtube_schedule_status"] == "scheduled"


def test_past_upload_recovery_requires_manual_future_target(tmp_path):
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    run_date = "2026-10-30"
    key = slot_key(run_date, 1)
    nominal = slot_publish_moments(run_date)[1]
    history.record_slot(key, run_date, 1, Y.to_rfc3339(nominal), "failed", error="upload failed")
    history.record_failure(run_date, 1, key, "topic", "upload", "upload failed", rendered=True)

    result = SlotAutomation(
        Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data")),
        slot=1, run_date=run_date, studio=studio, history=history,
    ).run_slot()

    assert result.ok is False and result.skipped
    assert "--publish-at" in result.error
    assert studio.calls == 0
    assert studio.upload_calls == []
    assert history.get_slot(key)["status"] == "missed"


def test_publish_at_override_requires_explicit_offset_and_future_time(tmp_path):
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"))
    for override in ("2027-01-01T10:00:00", (datetime.now(IST) + timedelta(minutes=1)).isoformat()):
        automation = SlotAutomation(settings, slot=1, publish_at_override=override)
        with pytest.raises(ConfigError, match="--publish-at"):
            automation.run_slot()


def test_past_slot_dry_run_works_after_slot_time(tmp_path, monkeypatch):
    """Manual dry-run after the nominal slot time: generates + QC, never schedules."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    calls = []
    monkeypatch.setattr(Y, "upload", lambda settings, video, body: calls.append(body) or {"id": "v"})
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    yesterday = "2026-10-30"
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=1, run_date=yesterday,
                          dry_run=True, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is True
    assert result.dry_run is True
    assert result.uploaded is False
    assert calls == []  # nothing scheduled into the past
    # A dry run never publishes, so the slot is not marked done.
    assert history.is_slot_done(slot_key(yesterday, 1)) is False


def test_past_slot_run_slot_records_missed_never_success(tmp_path):
    """_run_slot with a past publish time records a missed slot, never success,
    never publishes into the past (defense-in-depth when called directly)."""
    history = History(tmp_path / "history.db")
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=1, run_date="2026-10-30",
                          dry_run=False, history=history)

    IST = ZoneInfo("Asia/Kolkata")
    past = datetime(2026, 10, 30, 9, 0, tzinfo=IST)   # nominal slot time
    now = datetime(2026, 10, 30, 10, 0, tzinfo=IST)   # after the slot passed

    result = auto._run_slot(past, Y.to_rfc3339(past), now)

    assert result.ok is False
    assert result.skipped is True
    assert "past" in result.skip_reason.lower()
    assert "is in the past" in result.error
    assert "not publishing late" in result.error
    row = history.get_slot(slot_key("2026-10-30", 1))
    assert row["status"] == "missed"
    assert row["error"] == "publish time passed"
    # A missed slot queues bounded recovery that requires an explicit new time.
    recs = history.pending_recoveries(limit=10)
    recovery = next(r for r in recs if r["key"] == slot_key("2026-10-30", 1))
    assert recovery["stage"] == "schedule"
    assert recovery["rendered"] == 0


def test_quality_failure_blocks_upload_and_saves_details(tmp_path, monkeypatch):
    """A failed quality check prevents upload and records which check failed."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    calls = []
    monkeypatch.setattr(Y, "upload", lambda settings, video, body: calls.append(body) or {"id": "v"})
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate(passed=False, message="aspect_ratio: wrong shape"))

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    run_date = future_run_date()
    auto = SlotAutomation(settings, slot=3, run_date=run_date,
                          dry_run=False, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is False
    assert result.uploaded is False
    assert calls == []  # upload never attempted
    assert "aspect_ratio" in result.error
    failure_file = tmp_path / "data" / "failures" / f"{run_date}-slot-3.json"
    assert failure_file.exists()
    payload = json.loads(failure_file.read_text(encoding="utf-8"))
    assert payload["slot"] == 3
    assert payload["report"]["passed"] is False


def test_missing_credentials_are_recorded_not_crashed(tmp_path, monkeypatch):
    """Unattended run with no YouTube authorization fails the slot cleanly."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate", FakeGate)

    def boom_upload(*a, **k):
        raise Y.NotAuthorized("token missing")
    monkeypatch.setattr(Y, "upload", boom_upload)

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=1, run_date=future_run_date(),
                          dry_run=False, studio=studio, history=history)
    studio.fail_upload = Y.NotAuthorized("token missing")
    result = auto.run_slot()

    assert result.ok is False
    assert "YouTube upload failed" in result.error
    state = history.get_slot(result.key)
    assert state["generation_status"] == "succeeded"
    assert state["render_status"] == "succeeded"
    assert state["youtube_upload_status"] == "failed"
    assert state["youtube_schedule_status"] == "failed"


def test_slot_result_round_trip():
    r = SlotRunResult(ok=True, slot=1, run_date="2026-10-31", key="2026-10-31-slot-1",
                      publish_at_utc="2026-10-31T03:30:00Z",
                      publish_at_ist="2026-10-31T09:00:00+05:30",
                      uploaded=True, youtube_id="vid1")
    assert r.youtube_id == "vid1"


def test_history_merge_keeps_series_progress(tmp_path):
    from scripts.merge_slot_history import merge

    local_path = tmp_path / "local.db"
    history = History(local_path)
    history.add_series("s1", "Series One", total_episodes=3)
    history.add_series_episode("s1", 1, "part one", slot=1, run_date="2026-12-15")
    history.add_series_episode("s1", 2, "part two", slot=2, run_date="2026-12-15")
    history.mark_episode_status("s1", 1, "published", youtube_id="yt1")

    remote_path = tmp_path / "remote.db"
    with sqlite3.connect(remote_path) as remote:
        remote.executescript("""
            CREATE TABLE series (
                series_id TEXT PRIMARY KEY, title TEXT NOT NULL, description TEXT,
                total_episodes INTEGER NOT NULL DEFAULT 3, status TEXT NOT NULL DEFAULT 'planned',
                created_at TEXT NOT NULL);
            CREATE TABLE series_episodes (
                id INTEGER PRIMARY KEY AUTOINCREMENT, series_id TEXT NOT NULL,
                episode_number INTEGER NOT NULL, headline TEXT, slot INTEGER,
                run_date TEXT, status TEXT NOT NULL DEFAULT 'pending', youtube_id TEXT,
                recovery_status TEXT, created_at TEXT NOT NULL,
                UNIQUE(series_id, episode_number));
        """)
        remote.execute("INSERT INTO series VALUES (?, ?, ?, ?, ?, ?)",
                       ("s1", "Series One", "desc", 3, "planned", "2026-12-14T00:00:00+00:00"))
        remote.execute("INSERT INTO series_episodes "
                       "(series_id, episode_number, headline, slot, run_date, status, youtube_id, recovery_status, created_at) "
                       "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                       ("s1", 2, "part two", 2, "2026-12-15", "published", "yt2", None,
                        "2026-12-20T00:00:00+00:00"))

    merged = merge(str(remote_path), str(local_path))
    assert merged >= 2

    current = History(local_path)
    series = current.get_series("s1")
    assert series["status"] == "planned"  # remote row older than local add_series row
    eps = {e["episode_number"]: e for e in current.series_episodes("s1")}
    assert eps[1]["youtube_id"] == "yt1"        # local newer row kept (freshness rule)
    assert eps[2]["youtube_id"] == "yt2"        # remote update applied
    assert eps[2]["status"] == "published"

# ------------------------------------------------------------------ upload retry behavior at the YouTube layer

def test_youtube_upload_retries_transient_errors(monkeypatch, tmp_path):
    """youtube.upload retries on 5xx and connection errors (exponential backoff)."""
    from googleapiclient.errors import HttpError

    video = tmp_path / "v.mp4"
    video.write_bytes(b"fake")
    calls = {"n": 0}

    class FakeRequest:
        def next_chunk(self):
            calls["n"] += 1
            if calls["n"] == 1:
                raise HttpError(Mock(status=503), b"unavailable")
            return None, {"id": "vid-retry"}

    class FakeVideos:
        def insert(self, **k):
            return FakeRequest()

    class FakeYT:
        def videos(self):
            return FakeVideos()

    monkeypatch.setattr(Y, "service", lambda settings, interactive=False: FakeYT())
    monkeypatch.setattr(Y.time, "sleep", lambda *a: None)  # skip real backoff sleeps
    import googleapiclient.http as gh
    monkeypatch.setattr(gh, "MediaFileUpload", lambda *a, **k: "media")

    resp = Y.upload(Settings(), video, {"snippet": {}, "status": {}})
    assert resp["id"] == "vid-retry"
    assert calls["n"] == 2  # first attempt failed, second succeeded


# ------------------------------------------------------------------ workflow files

EXPECTED_WORKFLOWS = {
    ".github/workflows/curiostick-slot-1.yml": {
        "slot": "1", "cron": "30 0 * * *",
        "publish_utc": "03:30", "publish_ist": "09:00 AM",
    },
    ".github/workflows/curiostick-slot-2.yml": {
        "slot": "2", "cron": "30 8 * * *",
        "publish_utc": "08:30", "publish_ist": "2:00 PM",
    },
    ".github/workflows/curiostick-slot-3.yml": {
        "slot": "3", "cron": "30 13 * * *",
        "publish_utc": "13:30", "publish_ist": "7:00 PM",
    },
}


def test_workflow_files_select_the_correct_slots():
    """Each workflow file runs once daily at its UTC cron for one IST slot."""
    for path, exp in EXPECTED_WORKFLOWS.items():
        text = Path(path).read_text(encoding="utf-8")
        assert f"cron: '{exp['cron']}'" in text, path
        assert f'SLOT: "{exp["slot"]}"' in text, path
        assert "workflow_dispatch:" in text, path          # manual testing
        assert "cancel-in-progress: false" in text, path   # no overlapping same-slot runs
        assert "contents: write" in text, path             # history DB can be committed back
        assert "actions/upload-artifact@v4" in text, path          # failure reports as artifacts
        assert "$GITHUB_STEP_SUMMARY" in text, path                 # readable run summary
        if exp["slot"] in ("1", "2"):
            assert "manual runs publish by default" in text
            assert "default: true" in text
            assert 'ALIGN: "faster-whisper"' in text
            assert 'pip install -e ".[dev,whisper]"' in text
        else:
            assert 'default: false' in text
        assert '${{ github.event_name }}" = "schedule"' in text, path  # scheduled runs pass --publish
        assert 'LLM_PROVIDER: "nvidia"' in text, path
        assert 'NVIDIA_MODEL: "nvidia/nemotron-3.5-super-vl-120b-a12b"' in text, path
        assert '${{ secrets.NVIDIA_API_KEY }}' in text, path
        assert 'LLM_TEMPERATURE: "0.6"' in text, path
        assert 'GEMINI_API_KEY' not in text, path
        assert 'NVIDIA_NIM_API_KEY' not in text, path
        assert 'NVIDIA_NIM_MODEL' not in text, path
        assert 'VISUAL_SOURCES: "agnes,pixabay"' in text, path
        assert 'AGNES_IMAGE_MODEL: "agnes-image-2.5-flash"' in text, path
        assert 'TTS_ENGINE: "edge"' in text, path
        assert 'YT_PRIVACY: "private"' in text, path
        assert 'KEEP_VIDEOS: "true"' in text, path
        assert 'WATERMARK: "CurioStick"' in text, path
        assert 'TARGET_SECONDS: "30"' in text, path
        assert "INSTAGRAM_ENABLED: ${{ vars.INSTAGRAM_ENABLED || 'false' }}" in text, path
        assert "INSTAGRAM_VIDEO_HOST: ${{ vars.INSTAGRAM_VIDEO_HOST || 'cloudinary' }}" in text, path
        assert "INSTAGRAM_EXPECTED_USERNAME:" in text, path
        assert "${{ secrets.CLOUDINARY_API_SECRET }}" in text, path
        assert 'description: "Publish this slot to Instagram Reels (default: disabled)"' in text, path
        assert "RUN_DATE_OVERRIDE: ${{ inputs.date }}" in text, path
        assert "set the original date when retrying a prior run" in text, path


def test_slot_workflows_are_valid_yaml():
    """All three action manifests remain parseable after adding optional Instagram support."""
    import yaml

    for path in EXPECTED_WORKFLOWS:
        with open(path, encoding="utf-8") as fh:
            assert isinstance(yaml.safe_load(fh), dict), path


def test_workflow_cron_matches_ist_publish_time():
    """Sanity check on the UTC cron -> IST publication-time mapping."""
    for path, exp in EXPECTED_WORKFLOWS.items():
        text = Path(path).read_text(encoding="utf-8")
        assert exp["publish_utc"] in text or exp["cron"].split()[1] in text, path


def test_daily_parser_slot_flags(tmp_path, monkeypatch):
    """CLI: --slot/--date/--publish parse correctly."""
    from purffle_shorts.cli import build_parser, build_settings
    monkeypatch.chdir(tmp_path)
    args = build_parser().parse_args(["daily", "--slot", "2", "--date", "2026-10-31",
                                      "--publish", "--instagram", "--publish-at",
                                      "2026-11-02T14:00:00+05:30", "--verbose"])
    assert args.slot == 2
    assert args.date == "2026-10-31"
    assert args.publish is True
    assert args.instagram is True
    assert args.publish_at == "2026-11-02T14:00:00+05:30"
    s = build_settings(args)
    assert s.timezone == "Asia/Kolkata"


def test_instagram_failure_does_not_fail_successful_youtube_slot_cli(monkeypatch, capsys):
    from types import SimpleNamespace

    from purffle_shorts import automation
    from purffle_shorts.cli import cmd_daily

    result = SlotRunResult(
        ok=True, slot=1, run_date="2026-10-31", key="2026-10-31-slot-1",
        uploaded=True, youtube_id="yt-id", instagram_error="Meta service unavailable",
    )
    monkeypatch.setattr(
        automation, "SlotAutomation",
        lambda *_args, **_kwargs: SimpleNamespace(run_slot=lambda: result),
    )
    args = SimpleNamespace(
        slot=1, date="2026-10-31", publish=True, skip_quality=False,
        instagram=True, publish_at=None,
    )

    assert cmd_daily(args, Settings()) == 0
    output = capsys.readouterr().out
    assert "Scheduled on YouTube" in output
    assert "Instagram Reels error: Meta service unavailable" in output


def test_invalid_slot_is_rejected():
    with pytest.raises(ConfigError):
        SlotAutomation(Settings(), slot=9)


# ------------------------------------------------------------------ slot 2 and slot 3 hit their own IST targets

def test_slot_two_schedules_at_14_00_ist(tmp_path, monkeypatch):
    """Slot 2 must never resolve to slot 1's 09:00 or slot 3's 19:00 target."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    run_date = future_run_date()
    expected = Y.to_rfc3339(slot_publish_moments(run_date)[2])  # 14:00 IST -> 08:30 UTC
    auto = SlotAutomation(settings, slot=2, run_date=run_date,
                          dry_run=False, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is True
    assert result.uploaded is True
    assert result.publish_at_utc == expected
    published = datetime.fromisoformat(result.publish_at_utc.replace("Z", "+00:00"))
    assert published.hour == 8 and published.minute == 30   # 08:30 UTC = 14:00 IST
    assert result.publish_at_ist.endswith("T14:00:00+05:30")
    assert len(studio.upload_calls) == 1
    assert studio.upload_calls[0][2] == 2                   # slot carried to the upload


def test_slot_three_schedules_at_19_00_ist(tmp_path, monkeypatch):
    """Slot 3 must never resolve to slot 1's 09:00 or slot 2's 14:00 target."""
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    run_date = future_run_date()
    expected = Y.to_rfc3339(slot_publish_moments(run_date)[3])  # 19:00 IST -> 13:30 UTC
    auto = SlotAutomation(settings, slot=3, run_date=run_date,
                          dry_run=False, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is True
    assert result.uploaded is True
    assert result.publish_at_utc == expected
    published = datetime.fromisoformat(result.publish_at_utc.replace("Z", "+00:00"))
    assert published.hour == 13 and published.minute == 30    # 13:30 UTC = 19:00 IST
    assert result.publish_at_ist.endswith("T19:00:00+05:30")
    assert studio.upload_calls[0][2] == 3


def test_slot_moments_advance_with_run_date():
    """Date rollover: each slot keeps its time of day on the next calendar day."""
    today = slot_publish_moments("2026-10-31")
    tomorrow = slot_publish_moments("2026-11-01")
    for slot in (1, 2, 3):
        assert tomorrow[slot] == today[slot] + timedelta(days=1)
        assert tomorrow[slot].utcoffset() == today[slot].utcoffset()


# ------------------------------------------------------------------ delayed execution never schedules into the past

def test_delayed_slot_two_is_marked_missed_without_catch_up(tmp_path, monkeypatch):
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    yesterday = "2026-10-30"  # guaranteed in the past
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=2, run_date=yesterday,
                          dry_run=False, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is False
    assert result.skipped is True
    assert "missed slot" in result.error
    assert studio.calls == 0
    assert studio.upload_calls == []
    row = history.get_slot(slot_key(yesterday, 2))
    assert row["status"] == "missed"


def test_delayed_slot_three_catches_up_at_a_future_moment(tmp_path, monkeypatch):
    history = History(tmp_path / "history.db")
    studio = FakeStudio(tmp_path, history)
    monkeypatch.setattr("purffle_shorts.automation.QualityGate",
                        lambda settings: FakeGate())

    yesterday = "2026-10-30"
    settings = Settings(output_dir=str(tmp_path / "out"), data_dir=str(tmp_path / "data"),
                        upload=False, timezone="Asia/Kolkata")
    auto = SlotAutomation(settings, slot=3, run_date=yesterday,
                          dry_run=False, studio=studio, history=history)
    result = auto.run_slot()

    assert result.ok is True
    assert result.uploaded is True
    published = datetime.fromisoformat(result.publish_at_utc.replace("Z", "+00:00"))
    assert published > datetime.now(timezone.utc)
    row = history.get_slot(slot_key(yesterday, 3))
    assert row["status"] == "scheduled"
