"""Custom Shorts thumbnails.

Generation: one Agnes AI call (photorealistic documentary, one clear subject, dark
background, high contrast) producing a 1080x1920 image, then 2-4 bold white/gold
words drawn locally over it.

Publishing: after a successful scheduled upload, ``set_thumbnail`` polls
``videos().list(processingDetails)`` until processing succeeds (a Shorts
requirement) and then calls ``thumbnails().set`` exactly once. Any failure is a
warning only -- the video stays scheduled.
"""
from __future__ import annotations

import logging
import time
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from . import ffmpeg
from .config import Settings
from .media import agnes_image
from .overlays import _rgba, resolve_font

log = logging.getLogger("purffle")

AGNES_THUMBNAIL_PROMPT = (
    "Photorealistic documentary still, one clear subject, dark background, "
    "high contrast, cinematic lighting, vertical 9:16 composition, "
    "no text, no letters, no watermark"
)
THUMBNAIL_NAME = "thumbnail.jpg"


def thumbnail_prompt(script) -> str:
    subject = getattr(script, "topic", "") or "documentary"
    return f"{AGNES_THUMBNAIL_PROMPT}. Subject: {subject}"


def generate_thumbnail(settings: Settings, script, dest: Path) -> Path | None:
    """Generate a thumbnail with Agnes and draw bold white/gold words locally.

    Returns the destination path on success, None when Agnes is unavailable or
    generation fails (caller treats a missing thumbnail as non-fatal).
    """
    key = getattr(settings, "agnes_api_key", "") or ""
    if not key:
        log.warning("Thumbnail: AGNES_API_KEY not set; skipping thumbnail.")
        return None
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        agnes_image(
            thumbnail_prompt(script), dest, key,
            model=getattr(settings, "agnes_image_model", "agnes-image-2.5-flash"),
            orientation="portrait",
        )
    except Exception as e:  # Agnes failure must never fail the video
        log.warning("Thumbnail: Agnes generation failed: %s", e)
        return None
    _draw_words(settings, script, dest)
    return dest


def _draw_words(settings: Settings, script, dest: Path) -> None:
    """Draw 2-4 bold white/gold words over the thumbnail, lower-centred."""
    words = []
    for source in (getattr(script, "hook_text", ""), getattr(script, "title", "")):
        words = [w for w in str(source).split() if w][:4]
        if words:
            break
    if not words:
        return
    try:
        with Image.open(dest).convert("RGBA") as img:
            W, H = img.size
            font_path, _ = resolve_font(settings, "anton", bold=True)
            size = max(40, min(W // 6, H // 8))
            font = ImageFont.truetype(str(font_path), size) if font_path else ImageFont.load_default(size=size)
            text = " ".join(words).upper()
            d = ImageDraw.Draw(img)
            bbox = d.textbbox((0, 0), text, font=font, stroke_width=max(2, size // 24))
            tw, th = bbox[2] - bbox[0], bbox[3] - bbox[1]
            x = (W - tw) // 2
            y = int(H * 0.72) - th // 2
            pad = max(8, size // 6)
            # charcoal backing for readability over footage
            d.rounded_rectangle((x - pad, y - pad, x + tw + pad, y + th + pad),
                                radius=max(4, size // 4), fill=(11, 12, 17, 210))
            # first word white, remaining gold (1-2 key words in gold)
            d.text((x, y), words[0].upper(), font=font, fill=(255, 255, 255, 255),
                   stroke_width=max(2, size // 24), stroke_fill=(0, 0, 0, 255))
            if len(words) > 1:
                rest = " ".join(words[1:])
                r_bbox = d.textbbox((0, 0), rest, font=font, stroke_width=max(2, size // 24))
                rw = r_bbox[2] - r_bbox[0]
                d.text((x + tw + (font.getlength(" ") if font_path else size * 0.5), y),
                       rest, font=font, fill=(255, 210, 26, 255),
                       stroke_width=max(2, size // 24), stroke_fill=(0, 0, 0, 255))
            img = img.convert("RGB")
            img.save(dest, quality=90)
    except Exception as e:
        log.warning("Thumbnail: could not draw words on %s: %s", dest, e)


def set_thumbnail(settings: Settings, video_id: str, thumbnail: Path) -> bool:
    """Set a video's custom thumbnail after processing has succeeded.

    Polls processingDetails (bounded), then calls thumbnails().set exactly once.
    Returns True on success; any failure is logged as a warning and returns False
    so the video stays scheduled without a custom thumbnail.
    """
    from googleapiclient.errors import HttpError
    from googleapiclient.http import MediaFileUpload
    from .youtube import NotAuthorized, service

    try:
        yt = service(settings, interactive=False)
    except NotAuthorized:
        log.warning("Thumbnail: YouTube not authorized; %s keeps its auto thumbnail.", video_id)
        return False

    def _processing_state():
        try:
            resp = yt.videos().list(part="processingDetails,status", id=video_id).execute()
        except HttpError as e:
            log.warning("Thumbnail: processing poll failed for %s: %s", video_id, e)
            return None
        items = resp.get("items") or []
        if not items:
            return None
        return items[0]

    # Bounded wait for processing to finish (Shorts requirement).
    state = None
    for _ in range(12):  # up to ~60s
        state = _processing_state()
        if state is None:
            return False
        status = (state.get("processingDetails") or {}).get("processingStatus")
        if status == "succeeded":
            break
        if status in ("failed", "terminated"):
            log.warning("Thumbnail: video %s processing %s; no custom thumbnail.", video_id, status)
            return False
        time.sleep(5)
    else:
        # One delayed bounded retry before giving up.
        time.sleep(30)
        state = _processing_state()
        if state is None:
            return False
        if (state.get("processingDetails") or {}).get("processingStatus") != "succeeded":
            log.warning("Thumbnail: video %s still processing; stays scheduled.", video_id)
            return False

    try:
        request = yt.thumbnails().set(
            videoId=video_id, media_body=MediaFileUpload(str(thumbnail)))
        request.execute()
        log.info("Thumbnail set for %s", video_id)
        return True
    except HttpError as e:
        log.warning("Thumbnail: thumbnails.set failed for %s (%s); video stays scheduled.", video_id, e)
        return False
