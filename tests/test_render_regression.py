from __future__ import annotations

import pytest
from PIL import Image, ImageChops, ImageOps, ImageStat
from pathlib import Path

from purffle_shorts import ffmpeg, overlays, render
from purffle_shorts.media import MediaItem
from purffle_shorts.timing import Chunk, Word

from .conftest import needs_ffmpeg

TOTAL = 6.0
COLORS = ("red", "green", "blue")


@pytest.fixture
def scene_parts(tmp_path):
    source_dir = tmp_path / "source"
    source_dir.mkdir()
    for index, color in enumerate(COLORS):
        ffmpeg.run(
            ["-f", "lavfi", "-i", f"color=c={color}:s=320x240:r=24:d=2",
             "-pix_fmt", "yuv420p", str(source_dir / f"source{index}.mp4")],
            label=f"source {index}",
        )
    voice = source_dir / "voice.wav"
    ffmpeg.run(["-f", "lavfi", "-i", "sine=f=440:d=6:r=48000", str(voice)], label="voice")
    media = [
        MediaItem("local", f"source{index}", "video", path=source_dir / f"source{index}.mp4")
        for index in range(len(COLORS))
    ]
    return media, voice


def _chunks():
    return [
        Chunk([Word("NARRATION", 0.5, 1.2), Word("SYNC", 1.2, 1.8)], 0.5, 1.8),
        Chunk([Word("SECOND", 2.2, 3.0), Word("CAPTION", 3.0, 3.6)], 2.2, 3.6),
        Chunk([Word("FINAL", 4.0, 4.8), Word("WORDS", 4.8, 5.4)], 4.0, 5.4),
    ]


@needs_ffmpeg
def test_render_video_keeps_scene_timing_av_sync_and_overlays(settings, tmp_path, scene_parts):
    s = _settings(settings, tmp_path)
    video = _render(s, tmp_path, scene_parts, with_captions=True, name="full")
    info = ffmpeg.probe(video)
    assert (info["width"], info["height"]) == (360, 640)
    assert info["has_video"] and info["has_audio"]
    assert info["duration"] == pytest.approx(TOTAL, abs=0.15)

    pcm = tmp_path / "audio.f32le"
    ffmpeg.run(["-i", str(video), "-vn", "-f", "f32le", "-ac", "1", "-ar", "48000", str(pcm)], label="pcm")
    assert pcm.stat().st_size == pytest.approx(TOTAL * 48000 * 4, rel=0.03)

    frames = {}
    for at in (0.5, 2.5, 4.5):
        frames[at] = Image.open(_frame(video, at, tmp_path / f"scene-{at}.png")).convert("RGB")
    assert frames[0.5].getpixel((10, 300))[0] > 150
    assert frames[2.5].getpixel((10, 300))[1] > 60
    assert frames[4.5].getpixel((10, 300))[2] > 60

    cta_frame = Image.open(_frame(video, 4.2, tmp_path / "cta.png")).convert("RGB")
    cta_yellow = _count(cta_frame, (150, 200, 211, 221), lambda p: p[0] > 180 and p[1] > 200 and p[2] < 80)
    assert cta_yellow > 200

def _settings(settings, tmp_path):
    return settings.with_overrides(resolution=(360, 640), fps=24, transition="none", color_grade="none",
                                   music_volume=0.0, progress_bar=True, hook_overlay=True,
                                   end_cta="Follow for more!", watermark="@curiostick")


@needs_ffmpeg
def test_captions_change_only_the_caption_band(settings, tmp_path, scene_parts):
    s = _settings(settings, tmp_path).with_overrides(end_cta="")
    with_caps = _render(s, tmp_path, scene_parts, with_captions=True, name="caps")
    without_caps = _render(s, tmp_path, scene_parts, with_captions=False, name="nocaps")
    band_height = int(s.height * 0.30) // 2 * 2
    band_top = int(s.height * overlays.CENTER_Y[s.caption_position] - band_height / 2)
    for at in (0.8, 2.5):
        a = Image.open(_frame(with_caps, at, tmp_path / f"caps-{at}.png")).convert("RGB")
        b = Image.open(_frame(without_caps, at, tmp_path / f"nocaps-{at}.png")).convert("RGB")
        diff = ImageChops.difference(a, b)
        band = diff.crop((0, band_top, s.width, band_top + band_height))
        pixels = band.load()
        changed_pixels = sum(
            1 for y in range(band.height) for x in range(band.width)
            if max(pixels[x, y]) > 40
        )
        diff_pixels = diff.load()
        outside_changes = sum(
            1 for y in range(s.height) if y < band_top or y >= band_top + band_height
            for x in range(s.width) if max(diff_pixels[x, y]) > 40
        )
        assert changed_pixels > 500
        assert outside_changes == 0


def _frame(video, at, dest):
    return render.extract_frame(video, at, dest)


def _count(im, box, predicate):
    return sum(1 for y in range(box[1], box[3])
               for x in range(box[0], box[2])
               if predicate(im.getpixel((x, y))))

def _render(settings, tmp_path, scene_parts, *, with_captions, name):
    items, voice = scene_parts
    work = tmp_path / f"work_{name}"
    work.mkdir()
    chunks = _chunks() if with_captions else []
    plan = overlays.build_overlays(settings, chunks, TOTAL, "AMAZING DISCOVERY", work)
    out = tmp_path / f"{name}.mp4"
    return render.render_video(settings, items, [2.0, 2.0, 2.0], voice, TOTAL, plan, out, work)


@needs_ffmpeg
def test_supplied_subscribe_gif_is_appended_once_as_the_final_visual(settings, tmp_path, scene_parts):
    source = Path(__file__).parents[1] / "data" / "outros" / "curiostick-subscribe-longform.mp4"
    assert source.is_file()
    s = _settings(settings, tmp_path).with_overrides(outro_gif=str(source), end_cta="")
    video = _render(s, tmp_path, scene_parts, with_captions=True, name="with-outro")

    expected_outro = render.outro_duration(s)
    assert expected_outro == pytest.approx(5.85, abs=0.1)
    info = ffmpeg.probe(video)
    assert info["has_video"] and info["has_audio"]
    assert info["duration"] == pytest.approx(TOTAL + expected_outro, abs=0.15)

    actual = Image.open(_frame(video, TOTAL + 0.2, tmp_path / "outro-first.png")).convert("RGB")
    with Image.open(source) as gif:
        gif.seek(0)
        first_frame = gif.convert("RGBA")
        contained = ImageOps.contain(first_frame, (s.width, s.height), Image.Resampling.LANCZOS)
    expected = Image.new("RGBA", (s.width, s.height), (0, 0, 0, 255))
    expected.alpha_composite(contained, ((s.width - contained.width) // 2, (s.height - contained.height) // 2))
    difference = ImageChops.difference(actual, expected.convert("RGB"))
    assert max(ImageStat.Stat(difference).mean) < 18


@needs_ffmpeg
def test_ffmpeg_error_carries_stderr_hint_and_discards_partial_output(tmp_path):
    out = tmp_path / "bad.mp4"
    with pytest.raises(ffmpeg.FFmpegError) as exc:
        ffmpeg.run(["-f", "lavfi", "-i", "color=c=red:s=64x64:r=24:d=1",
                    "-f", "lavfi", "-i", "color=c=blue:s=64x64:r=24:d=1",
                    "-filter_complex", "[0:v][1:v]overlay=enable='gte(t,1):lte(t,2)'[v]",
                    "-map", "[v]", "-t", "1", str(out)], label="bad filter")
    assert "filter graph syntax error" in str(exc.value)
    assert exc.value.stderr
    assert not out.exists()
