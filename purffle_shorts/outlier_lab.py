"""Optional Outlier Lab research import for CurioStick Studio.

Reads the "Saved outliers -> Export CSV" produced by spiritpaper/outlier-lab
(see its docs/reference/metrics.md CSV columns). Pure standard library, read
only, and fully isolated from the production pipeline:

  * no auto-publishing, no changes to render/upload
  * no extension code copied
  * text is returned raw and escaped by the UI, never executed
  * size and row caps, validated required columns

Importing and drafting only happen when the user explicitly clicks.
"""
from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field

MAX_BYTES = 5 * 1024 * 1024   # 5 MB cap on the pasted CSV text
MAX_ROWS = 2000               # row cap

# Columns emitted by Outlier Lab's "Saved outliers -> Export CSV" (metrics.md).
REQUIRED_COLUMNS = ("video_id", "title")
TEXT_COLUMNS = (
    "video_id", "title", "url", "channel", "channel_id", "format", "published",
    "saved", "tags", "notes", "found_via_keyword", "found_via_path",
)
NUMERIC_COLUMNS = (
    "views", "likes", "comments", "duration_sec", "age_days", "channel_subs",
    "channel_total_views", "channel_video_count", "channel_median_views",
    "channel_avg_views", "outlier_score_vs_median", "score_vs_average",
    "channel_percentile",
)
# description is NOT part of the Outlier Lab export; hashtags are derived from
# title/tags only when they actually appear.
_WORD = re.compile(r"[a-zA-Z]{4,}")
_HASHTAG = re.compile(r"#[\w-]+")


@dataclass
class ImportResult:
    rows: list[dict] = field(default_factory=list)
    skipped: int = 0
    errors: list[str] = field(default_factory=list)
    topics: list[tuple[str, int]] = field(default_factory=list)


def _clean_text(value) -> str:
    if value is None:
        return ""
    text = str(value).replace("\x00", "").strip()
    return text


def _parse_number(value):
    if value is None or str(value).strip() == "":
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except ValueError:
        return None


def parse_outlier_csv(text: str) -> ImportResult:
    """Validate and parse an Outlier Lab Export CSV, returned sorted by score."""
    result = ImportResult()
    if not text or not text.strip():
        result.errors.append("Paste the Outlier Lab Export CSV content to import.")
        return result
    if len(text.encode("utf-8", "ignore")) > MAX_BYTES:
        result.errors.append(f"CSV is over the {MAX_BYTES // 1024 // 1024} MB import cap.")
        return result
    try:
        reader = csv.DictReader(io.StringIO(text))
    except csv.Error as exc:
        result.errors.append(f"Could not parse the CSV: {exc}")
        return result
    if not reader.fieldnames:
        result.errors.append("The CSV has no header row.")
        return result
    headers = [h.strip() for h in reader.fieldnames]
    missing = [c for c in REQUIRED_COLUMNS if c not in headers]
    if missing:
        result.errors.append(
            "Missing required column(s): " + ", ".join(missing) +
            " — export the 'Saved outliers' CSV from Outlier Lab."
        )
    present = set(headers)
    topic_counts: dict[str, int] = {}
    for i, row in enumerate(reader):
        if i >= MAX_ROWS:
            result.skipped += 1
            continue
        video_id = _clean_text(row.get("video_id"))
        title = _clean_text(row.get("title"))
        if not video_id or not title:
            result.skipped += 1
            continue
        out: dict = {"video_id": video_id, "title": title}
        for col in TEXT_COLUMNS:
            if col in present:
                out[col] = _clean_text(row.get(col))
        for col in NUMERIC_COLUMNS:
            if col in present:
                out[col] = _parse_number(row.get(col))
        # Derived only from what the export actually contains — never invented.
        tags = out.get("tags") or ""
        out["hashtags"] = sorted({h for h in _HASHTAG.findall(title + " " + tags)})
        for w in _WORD.findall(title.lower()):
            topic_counts[w] = topic_counts.get(w, 0) + 1
        result.rows.append(out)
    result.rows.sort(key=lambda r: (r.get("outlier_score_vs_median") or 0), reverse=True)
    result.topics = sorted(topic_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:12]
    return result


def draft_from_row(llm, row: dict, kind: str) -> str:
    """Draft one original idea / hook / script from an imported outlier row.

    ``kind`` is one of ``idea``, ``hook``, ``script``. Called only when the
    user clicks; nothing is published or queued here.
    """
    if kind not in ("idea", "hook", "script"):
        raise ValueError("kind must be idea, hook or script")
    title = row.get("title") or ""
    channel = row.get("channel") or ""
    tags = row.get("tags") or ""
    score = row.get("outlier_score_vs_median")
    score_txt = f"{score:.1f}x" if isinstance(score, (int, float)) else "n/a"
    system = (
        "You write original CurioStick Shorts concepts (Earth, space and nature "
        "mysteries) inspired by an outlier video. Never copy the outlier's title, "
        "script, channel or characters. Photorealistic documentary tone, no "
        "copyrighted characters or IP. Reply with plain text only, no markdown "
        "headers, no bullets longer than one line."
    )
    if kind == "idea":
        user = (
            f"Outlier video: {title}\nChannel: {channel}\nOutlier score: {score_txt}\nTags: {tags}\n\n"
            "Propose ONE original video idea for CurioStick modelled on the *structure* "
            "(not the topic) of this outlier. Give: a working title (under 60 chars), "
            "a one-line angle, and why it fits Earth/space/nature mysteries. Max 60 words."
        )
    elif kind == "hook":
        user = (
            f"Outlier video: {title}\nChannel: {channel}\nOutlier score: {score_txt}\nTags: {tags}\n\n"
            "Write a 30-second Shorts hook (opening lines) for an original CurioStick "
            "video inspired by this outlier's structure. Bold first line, curiosity gap, "
            "no clickbait, mobile readable. Max 55 words."
        )
    else:  # script
        user = (
            f"Outlier video: {title}\nChannel: {channel}\nOutlier score: {score_txt}\nTags: {tags}\n\n"
            "Write a short CurioStick Short script (~90-115 words, about 40s) for an "
            "original video inspired by this outlier's structure: hook, one body beat, "
            "payoff, and a one-line CTA. Photorealistic documentary tone, no copyrighted "
            "characters. Max 120 words."
        )
    schema = {"type": "object", "properties": {"draft": {"type": "string"}},
              "required": ["draft"], "additionalProperties": False}
    result = llm.complete_json(system, user, schema, max_tokens=700)
    return str(result.get("draft") or "")
