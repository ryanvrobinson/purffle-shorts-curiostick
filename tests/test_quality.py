"""Tests for the quality gate module."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from purffle_shorts.config import ASPECTS, Settings
from purffle_shorts.quality import QualityCheck, QualityGate


class TestQualityGate:
    """Tests for the QualityGate class."""

    @pytest.fixture
    def settings(self, tmp_path):
        font = "C:/Windows/Fonts/arialbd.ttf"
        return Settings(
            output_dir=str(tmp_path / "out"),
            data_dir=str(tmp_path / "data"),
            caption_font=font,
            upload=False,
            offline=True,
            tts_engine="silent",
        )

    @pytest.fixture
    def gate(self, settings):
        return QualityGate(settings)

    @pytest.fixture
    def mock_video(self, tmp_path):
        """Create a mock video file for testing."""
        video_path = tmp_path / "test.mp4"
        video_path.write_bytes(b"fake video content")
        return video_path

    @pytest.fixture
    def mock_folder(self, tmp_path):
        """Create a mock folder with metadata and captions."""
        folder = tmp_path / "test_video"
        folder.mkdir()

        import json
        meta = {
            "title": "Test Video #shorts",
            "duration": 30.0,
            "resolution": "1080x1920",
            "created_at": "2024-01-15T10:00:00+00:00",
            "tags": ["test", "shorts"]
        }
        (folder / "metadata.json").write_text(json.dumps(meta), encoding="utf-8")

        srt_content = """1
00:00:00,000 --> 00:00:05,000
Test caption

2
00:00:05,000 --> 00:00:10,000
Another caption
"""
        (folder / "captions.srt").write_text(srt_content, encoding="utf-8")

        return folder

    def test_check_file_exists_pass(self, gate, mock_video):
        """Test file exists check passes for valid file."""
        check = gate._check_file_exists(mock_video)
        assert check.passed is True
        assert "bytes" in check.message

    def test_script_and_visual_mapping_checks(self, gate, tmp_path):
        import json

        folder = tmp_path / "story"
        folder.mkdir()
        (folder / "script.json").write_text(json.dumps({
            "topic": "Chicxulub",
            "title": "The crater that ended the dinosaurs",
            "scenes": [{
                "narration": "A buried crater points to the impact.",
                "search_query": "Chicxulub crater",
                "image_prompt": "A realistic aerial view of the Chicxulub crater region.",
            }],
        }), encoding="utf-8")
        (folder / "metadata.json").write_text(json.dumps({
            "visuals": [{"source": "pixabay", "kind": "video", "query": "Chicxulub crater"}],
        }), encoding="utf-8")

        assert gate._check_script_complete(folder).passed
        assert gate._check_scene_visual_mapping(folder).passed

        (folder / "metadata.json").write_text(json.dumps({"visuals": []}), encoding="utf-8")
        mapping = gate._check_scene_visual_mapping(folder)
        assert not mapping.passed and "one selected visual" in mapping.message

        (folder / "script.json").write_text(json.dumps({
            "scenes": [{"narration": "Did you know octopuses have three hearts?",
                        "search_query": "octopus hearts", "image_prompt": "octopus"}],
        }), encoding="utf-8")
        hook = gate._check_hook(folder)
        assert not hook.passed and "generic" in hook.message

    def test_chat_visual_mapping_uses_the_rendered_phone_interface(self, gate, tmp_path):
        import json

        folder = tmp_path / "chat"
        folder.mkdir()
        (folder / "script.json").write_text(json.dumps({
            "style": "chat",
            "scenes": [{"narration": "A message arrives.", "image_prompt": "phone screen"}] * 10,
        }), encoding="utf-8")
        (folder / "metadata.json").write_text(json.dumps({"visuals": []}), encoding="utf-8")

        check = gate._check_scene_visual_mapping(folder)
        assert check.passed and "Chat interface" in check.message

    @patch("purffle_shorts.quality.subprocess.run")
    def test_audio_quality_rejects_silence_and_accepts_audible_signal(self, mock_run, gate, mock_video):
        mock_run.return_value = SimpleNamespace(returncode=0, stderr="max_volume: -inf dB")
        silent = gate._check_audio_audible(mock_video)
        assert not silent.passed and "inaudible" in silent.message

        mock_run.return_value = SimpleNamespace(returncode=0, stderr="max_volume: -18.4 dB")
        audible = gate._check_audio_audible(mock_video)
        assert audible.passed and "signal detected" in audible.message

    def test_render_only_advisories_do_not_weaken_publish_gate(self, settings, mock_video, mock_folder, monkeypatch):
        check_names = (
            "_check_file_exists", "_check_ffprobe_readable", "_check_streams", "_check_aspect_ratio",
            "_check_duration", "_check_audio_present", "_check_black_frames", "_check_captions_exist",
            "_check_caption_sync", "_check_caption_overflow", "_check_metadata", "_check_script_complete",
            "_check_hook", "_check_scene_visual_mapping", "_check_research_verification", "_check_attribution",
            "_check_render_status",
        )

        def fake_checks(gate):
            for name in check_names:
                monkeypatch.setattr(
                    gate, name,
                    lambda *_args, check_name=name: QualityCheck(check_name, True),
                )
            monkeypatch.setattr(
                gate, "_check_audio_audible",
                lambda *_args: QualityCheck("audio_audible", False, "silent"),
            )
            monkeypatch.setattr(
                gate, "_check_visuals_present",
                lambda *_args: QualityCheck("visuals_present", False, "generated visuals"),
            )

        result = SimpleNamespace(video=mock_video, folder=mock_folder, status="rendered")
        preview_gate = QualityGate(settings.with_overrides(upload=False))
        fake_checks(preview_gate)
        preview = preview_gate.check(result)
        assert preview.passed
        assert {check.name for check in preview.heuristic_advisories} == {"audio_audible", "visuals_present"}
        assert "Automated checks passed; advisory" in preview.summary

        publish_gate = QualityGate(settings.with_overrides(upload=True))
        fake_checks(publish_gate)
        publish = publish_gate.check(result)
        assert not publish.passed
        assert {check.name for check in publish.automated_failures} == {"audio_audible", "visuals_present"}

    def test_check_file_exists_fail_missing(self, gate, mock_folder):
        """Test file exists check fails for missing file."""
        missing_path = mock_folder / "missing.mp4"
        check = gate._check_file_exists(missing_path)
        assert check.passed is False
        assert "does not exist" in check.message

    def test_check_file_exists_fail_empty(self, gate, tmp_path, mock_folder):
        """Test file exists check fails for empty file."""
        empty_path = tmp_path / "empty.mp4"
        empty_path.write_bytes(b"")
        check = gate._check_file_exists(empty_path)
        assert check.passed is False
        assert "empty" in check.message

    @patch("purffle_shorts.ffmpeg.probe")
    def test_check_ffprobe_readable_pass(self, mock_probe, gate, mock_video, mock_folder):
        """Test ffprobe readable check passes."""
        mock_probe.return_value = {
            "width": 1080, "height": 1920, "duration": 30.0,
            "has_video": True, "has_audio": True
        }
        check = gate._check_ffprobe_readable(mock_video)
        assert check.passed is True
        assert "FFprobe readable" in check.message

    @patch("purffle_shorts.ffmpeg.probe")
    def test_check_ffprobe_readable_fail(self, mock_probe, gate, mock_video, mock_folder):
        """Test ffprobe readable check fails."""
        mock_probe.side_effect = Exception("FFprobe error")
        check = gate._check_ffprobe_readable(mock_video)
        assert check.passed is False
        assert "FFprobe failed" in check.message

    @pytest.mark.parametrize("aspect,resolution", list(ASPECTS.items()))
    @patch("purffle_shorts.ffmpeg.probe")
    def test_aspect_ratio_accepts_every_supported_output_shape(self, mock_probe, settings, aspect, resolution):
        """The gate must not hardcode 9:16; the requested output shape is the contract."""
        mock_probe.return_value = {"width": resolution[0], "height": resolution[1]}
        gate = QualityGate(settings.with_overrides(resolution=resolution))
        check = gate._check_aspect_ratio(Path("video.mp4"))
        assert check.passed is True, check.message
        assert aspect in check.message

    @patch("purffle_shorts.ffmpeg.probe")
    def test_aspect_ratio_rejects_a_different_supported_shape(self, mock_probe, gate):
        """A 9:16 project must reject a 16:9 render even though 16:9 is itself supported."""
        mock_probe.return_value = {"width": 1920, "height": 1080}
        check = gate._check_aspect_ratio(Path("video.mp4"))
        assert check.passed is False
        assert "9:16" in check.message

    @patch("purffle_shorts.ffmpeg.probe")
    def test_aspect_ratio_tolerates_scaled_output(self, mock_probe, gate):
        """A 9:16 render at 360x640 is the same shape as 1080x1920."""
        mock_probe.return_value = {"width": 360, "height": 640}
        check = gate._check_aspect_ratio(Path("video.mp4"))
        assert check.passed is True

    @patch("purffle_shorts.ffmpeg.probe")
    def test_duration_uses_the_strict_short_window(self, mock_probe, gate):
        """Target 40s uses the Short window: hard max is 40.0s, no tolerance above it."""
        gate = QualityGate(gate.settings.with_overrides(target_seconds=40))
        mock_probe.return_value = {"duration": 30.0}
        check = gate._check_duration(Path("video.mp4"))
        assert check.passed is True  # under preferred minimum 36s, advisory only
        mock_probe.return_value = {"duration": 35.7}
        assert gate._check_duration(Path("video.mp4")).passed is True  # under 36s, advisory only
        mock_probe.return_value = {"duration": 39.9}
        assert gate._check_duration(Path("video.mp4")).passed is True  # just under the cap
        mock_probe.return_value = {"duration": 40.0}
        assert gate._check_duration(Path("video.mp4")).passed is True  # exactly at the cap
        mock_probe.return_value = {"duration": 40.1}
        assert gate._check_duration(Path("video.mp4")).passed is False  # exceeds hard maximum

    @patch("purffle_shorts.ffmpeg.probe")
    def test_short_cap_is_40_seconds_even_for_a_30_second_target(self, mock_probe, gate):
        """Production runs TARGET_SECONDS=30, but the QC hard cap stays 40s:
        30.0, 32.1, 35.7 and 39.9 all pass; anything over 40.0 fails."""
        gate = QualityGate(gate.settings.with_overrides(target_seconds=30))
        for duration in (30.0, 32.1, 35.7, 39.9, 40.0):
            mock_probe.return_value = {"duration": duration}
            assert gate._check_duration(Path("video.mp4")).passed is True, duration
        mock_probe.return_value = {"duration": 40.1}
        assert gate._check_duration(Path("video.mp4")).passed is False
        mock_probe.return_value = {"duration": 45.0}
        assert gate._check_duration(Path("video.mp4")).passed is False

    def test_all_three_workflow_slots_share_one_duration_configuration(self):
        """Every CurioStick slot loads the same TARGET_SECONDS, and the QC hard
        cap each slot enforces is the 40s format maximum -- not the target itself."""
        import re

        from purffle_shorts.config import short_duration_bounds
        targets = {}
        tests_root = Path(__file__).resolve().parent.parent
        for slot in (1, 2, 3):
            path = tests_root / f".github/workflows/curiostick-slot-{slot}.yml"
            match = re.search(
                r'^\s*TARGET_SECONDS: "(\d+)"\s*$',
                path.read_text(encoding="utf-8"), re.MULTILINE,
            )
            assert match is not None, f"slot {slot} does not set TARGET_SECONDS"
            targets[slot] = int(match.group(1))
        assert len(set(targets.values())) == 1, targets
        target = targets[1]
        _, maximum = short_duration_bounds(target)
        assert maximum == 40.0  # the hard cap is the 40s format maximum for all three slots

    @patch("purffle_shorts.ffmpeg.probe")
    def test_duration_window_is_never_impossible(self, mock_probe, settings):
        """A short request is clamped so the quality window has a valid minimum and maximum."""
        gate = QualityGate(settings.with_overrides(target_seconds=10))
        assert gate.settings.target_seconds == 15
        mock_probe.return_value = {"duration": 15.0}
        check = gate._check_duration(Path("video.mp4"))
        assert check.passed is True
        assert "15-19s" in check.message

    @patch("purffle_shorts.ffmpeg.probe")
    def test_duration_uses_the_shared_target_window(self, mock_probe, gate):
        """Targets above the Short range use the general +/-30% window."""
        gate = QualityGate(gate.settings.with_overrides(target_seconds=60))
        mock_probe.return_value = {"duration": 78.0}
        assert gate._check_duration(Path("video.mp4")).passed is True  # 60 + 30%
        mock_probe.return_value = {"duration": 79.0}
        assert gate._check_duration(Path("video.mp4")).passed is False
