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
import json
import logging
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

from .utils import redact

log = logging.getLogger("purffle")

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

# --------------------------------------------------------------------------------------
# YouTube channel research for the CurioStick daily engine.
#
# Discovers science / wildlife / extinct / mystery Shorts channels, verifies each
# channel has at least MIN_SUBSCRIBERS subscribers via the YouTube Data API, collects
# its last 20 Shorts, ranks them by views-per-day against the channel median, and
# writes a cacheable report to data/research/latest.json.
#
# The daily engine reads this file with ZERO research calls (phase 4); the CLI
# `purffle-shorts research` command (and curiostick-research.yml) refreshes it.
# Nothing here uploads to YouTube or renders video.
# --------------------------------------------------------------------------------------
from datetime import datetime, timezone

RESEARCH_DIR = "data/research"
LATEST_FILENAME = "latest.json"
CACHE_TTL_DAYS = 7
MIN_SUBSCRIBERS = 50_000
MAX_CHANNELS = 3
MAX_SHORTS_PER_CHANNEL = 20
MAX_SUMMARY_TOKENS = 300

DEFAULT_CHANNEL_TARGETS = ["@zackdfilms", "@ExtinctZoo"]

MIN_AGE_DAYS = 7              # skip uploads younger than a week
SHORT_MAX_SECONDS = 60        # <= 60s is a Short
LONG_FORM_MIN_SECONDS = 180   # > 180s is long-form; 61-180s is unverified and excluded
MAX_UPLOADS_PER_CHANNEL = 100
LOW_CONFIDENCE_SAMPLE = 10    # under 10 samples in a group = low confidence

# Title-pattern and posting-pattern logic borrowed (adapted) from
# mrabr381/open-vidiq (MIT License): only the signal logic is borrowed; no
# Gemini, no Streamlit, and no copying of scripts or creative assets.

# Fields pulled from a video resource, kept small and always present.
_VIDEO_STAT_FIELDS = "id,snippet(title,publishedAt,description,tags,thumbnails),statistics(viewCount,likeCount,commentCount),contentDetails(duration)"


def subscriber_ok(subscribers) -> bool:
    """True when a channel meets the 50,000 subscriber research threshold."""
    try:
        return int(subscribers) >= MIN_SUBSCRIBERS
    except (TypeError, ValueError):
        return False


def _research_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / "research" / LATEST_FILENAME


def cache_age_days(path: str | Path) -> float | None:
    """Days since the report file was last modified, or None when missing/unreadable."""
    try:
        mtime = Path(path).stat().st_mtime
    except OSError:
        return None
    return (time.time() - mtime) / 86400.0


def is_fresh(path: str | Path, ttl_days: int = CACHE_TTL_DAYS) -> bool:
    age = cache_age_days(path)
    return age is not None and age < ttl_days


def load_latest(path: str | Path) -> dict | None:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _seconds(total_seconds: float) -> float:
    return round(float(total_seconds), 1)


def _parse_duration_iso(duration: str) -> float:
    """ISO 8601 duration (PT#H#M#S) -> seconds."""
    import re as _re
    m = _re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration or "")
    if not m:
        return 0.0
    h, mi, sec = (int(g) if g else 0 for g in m.groups())
    return h * 3600 + mi * 60 + sec


def _hashtags(text: str) -> list[str]:
    return sorted({h for h in _HASHTAG.findall(text or "")})


def _token_count(text: str) -> int:
    return max(1, len(str(text).split()))


def _truncate_tokens(text: str, max_tokens: int) -> str:
    words = str(text).split()
    if len(words) <= max_tokens:
        return str(text)
    return " ".join(words[:max_tokens]).rstrip(",. -") + "…"


class Researcher:
    """Refresh data/research/latest.json from the YouTube Data API (read-only)."""

    def __init__(self, settings, yt=None):
        self.s = settings
        self.path = _research_path(settings.data_path)
        self.yt = yt  # injected service; built lazily from settings when None
        self._yt_built = False

    def _youtube(self):
        if self.yt is not None:
            return self.yt
        if self._yt_built:
            return None
        self._yt_built = True
        # Research is OAuth-only (youtube.readonly): no API key path. An
        # unattended run writes token.json from YOUTUBE_TOKEN_JSON like the
        # slot workflows do; without it the report comes back empty.
        try:
            from .youtube import NotAuthorized, service
            return service(self.s, interactive=False)
        except NotAuthorized:
            log.warning("Research: YouTube not authorized; research report will be empty.")
            return None

    def refresh(self) -> dict:
        """Build (or rebuild) the research report and persist it to latest.json."""
        now = datetime.now(timezone.utc)
        report = {
            "date": now.date().isoformat(),
            "cached_at": now.isoformat(),
            "ttl_days": CACHE_TTL_DAYS,
            "min_subscribers": MIN_SUBSCRIBERS,
            "channels": [],
        }
        yt = self._youtube()
        if yt is not None:
            try:
                targets = self._resolve_channels(yt)
                for target in targets[:MAX_CHANNELS]:
                    entry = self._research_channel(yt, target)
                    if entry is not None:
                        report["channels"].append(entry)
            except Exception as e:  # never let research break a run
                log.warning("Research refresh failed: %s", redact(e))
        else:
            log.warning("Research: no YouTube access; writing an empty report.")
        self._write(report)
        return report

    def _write(self, report: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
        log.info("Research report written to %s (%d channel(s))", self.path, len(report["channels"]))

    # ---------------------------------------------------------------- channel discovery
    def _resolve_channels(self, yt) -> list[dict]:
        """Turn each @handle into a channel with channels.list(forHandle=).

        One read-only channels.list call per handle; each channel must clear
        MIN_SUBSCRIBERS. Channels are never mixed with each other.
        """
        from googleapiclient.errors import HttpError

        found: list[dict] = []
        for handle in DEFAULT_CHANNEL_TARGETS:
            try:
                resp = yt.channels().list(
                    part="id,snippet,statistics",
                    forHandle=handle,
                ).execute()
            except HttpError as e:
                log.warning("Research channels.list(forHandle=%s) failed: %s", handle, e)
                continue
            items = resp.get("items") or []
            if not items:
                log.warning("Research: no channel found for handle %s", handle)
                continue
            resource = items[0]
            sn = resource.get("snippet") or {}
            stats = resource.get("statistics") or {}
            cid = resource.get("id")
            subscribers = _parse_number(stats.get("subscriberCount")) or 0
            if subscribers < MIN_SUBSCRIBERS:
                log.info("Research: %s (%s) has %s subscribers (below %d); skipping",
                         sn.get("title") or handle, cid, subscribers, MIN_SUBSCRIBERS)
                continue
            found.append({
                "channel": sn.get("title") or handle,
                "channel_id": cid,
                "subscribers": subscribers,
                "handle": handle,
                "url": f"https://www.youtube.com/channel/{cid}",
            })
        found.sort(key=lambda c: -c["subscribers"])
        for c in found:
            log.info("Research channel resolved: %s (%s subscribers) -> %s (%s)",
                     c["channel"], c["subscribers"], c["handle"], c["url"])
        return found

    # ---------------------------------------------------------------- one channel
    def _research_channel(self, yt, target: dict) -> dict | None:
        from googleapiclient.errors import HttpError
        cid = target["channel_id"]
        try:
            resource = yt.channels().list(
                part="id,snippet,contentDetails,statistics", id=cid,
            ).execute()
        except HttpError as e:
            log.warning("Research channels.list failed for %s: %s", cid, e)
            return None
        items = resource.get("items") or [] if isinstance(resource, dict) else []
        if not items:
            return None
        resource = items[0]
        sn = resource.get("snippet") or {}
        stats = resource.get("statistics") or {}
        subscribers = _parse_number(stats.get("subscriberCount"))
        if subscribers is None or not subscriber_ok(subscribers):
            log.info("Research: %s has %s subscribers (below %d); skipping",
                     target["channel"], subscribers, MIN_SUBSCRIBERS)
            return None
        uploads = (resource.get("contentDetails") or {}).get("relatedPlaylists", {}).get("uploads")
        if not uploads:
            return None
        video_ids = self._upload_video_ids(yt, uploads)
        if not video_ids:
            return None
        now = datetime.now(timezone.utc)
        shorts: list[dict] = []
        long_form: list[dict] = []
        for item in self._video_details(yt, video_ids):
            entry = self._build_entry(item, now)
            if entry is None:
                continue  # too young, or unverified 61-180s, or unparsable
            (shorts if entry["format"] == "short" else long_form).append(entry)
        # Never mix formats: rank Shorts and long-form against their own medians.
        shorts = self._rank_group(shorts, "short")
        long_form = self._rank_group(long_form, "long_form")
        return {
            "channel": sn.get("title") or target["channel"],
            "channel_id": cid,
            "subscribers": subscribers,
            "subscriber_ok": True,
            "url": f"https://www.youtube.com/channel/{cid}",
            "handle": target.get("handle", ""),
            "shorts": shorts,
            "long_form": long_form,
            "shorts_sample": len(shorts),
            "long_form_sample": len(long_form),
            "shorts_median": self._median([s["stats"].get("views") or 0 for s in shorts]),
            "long_form_median": self._median([s["stats"].get("views") or 0 for s in long_form]),
        }

    def _upload_video_ids(self, yt, uploads_playlist: str) -> list[str]:
        """Collect up to MAX_UPLOADS_PER_CHANNEL upload ids, newest first."""
        from googleapiclient.errors import HttpError
        ids: list[str] = []
        next_page_token = None
        while len(ids) < MAX_UPLOADS_PER_CHANNEL:
            try:
                resp = yt.playlistItems().list(
                    part="snippet", playlistId=uploads_playlist,
                    maxResults=min(50, MAX_UPLOADS_PER_CHANNEL - len(ids)),
                    pageToken=next_page_token,
                ).execute()
            except HttpError as e:
                log.warning("Research playlistItems.list failed: %s", e)
                break
            for item in resp.get("items") or []:
                vid = (item.get("snippet") or {}).get("resourceId", {}).get("videoId")
                if vid:
                    ids.append(vid)
            next_page_token = resp.get("nextPageToken")
            if not next_page_token:
                break
        return ids

    def _video_details(self, yt, video_ids: list[str]) -> list[dict]:
        """Fetch snippet/statistics/contentDetails for the ids (batched, read-only)."""
        from googleapiclient.errors import HttpError
        items: list[dict] = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            try:
                resp = yt.videos().list(
                    part="snippet,statistics,contentDetails",
                    fields=_VIDEO_STAT_FIELDS,
                    id=",".join(batch),
                ).execute()
            except HttpError as e:
                log.warning("Research videos.list failed: %s", e)
                continue
            items.extend(resp.get("items") or [])
        return items

    def _build_entry(self, item: dict, now: datetime) -> dict | None:
        """Build one report entry, or None when it must be excluded.

        Skips uploads under MIN_AGE_DAYS and the unverified 61-180s band.
        Never mixes formats: the caller separates Shorts from long-form.
        """
        sn = item.get("snippet") or {}
        st = item.get("statistics") or {}
        cd = item.get("contentDetails") or {}
        duration = _parse_duration_iso(cd.get("duration"))
        published_at = sn.get("publishedAt") or ""
        try:
            published = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            age_days = max(0.0, (now - published).total_seconds() / 86400.0)
        except ValueError:
            age_days = float("inf")
        if age_days < MIN_AGE_DAYS:
            return None
        if duration <= SHORT_MAX_SECONDS:
            fmt = "short"
        elif duration <= LONG_FORM_MIN_SECONDS:
            return None  # unverified band: excluded
        else:
            fmt = "long_form"
        vid = item.get("id", "")
        return {
            "video_id": vid,
            "title": sn.get("title") or "",
            "url": f"https://youtube.com/shorts/{vid}" if fmt == "short" else f"https://youtube.com/watch?v={vid}",
            "published_at": published_at,
            "age_days": round(age_days, 1),
            "format": fmt,
            "stats": {
                "views": _parse_number(st.get("viewCount")) or 0,
                "likes": _parse_number(st.get("likeCount")) or 0,
                "comments": _parse_number(st.get("commentCount")) or 0,
                "duration": duration,
            },
            "description": sn.get("description") or "",
            "hashtags": _hashtags(sn.get("description") or ""),
            "tags": list(sn.get("tags") or []),
            "thumbnail": (
                (sn.get("thumbnails") or {}).get("maxres") or
                (sn.get("thumbnails") or {}).get("high") or
                (sn.get("thumbnails") or {}).get("medium") or {}
            ).get("url", ""),
            "patterns": [],
            "posting_pattern": self._posting_pattern(published_at),
            "vs_group_median": 0.0,
            "sample_size": 0,
            "low_confidence": False,
        }

    def _rank_group(self, group: list[dict], fmt: str) -> list[dict]:
        """Rank one format group against its own median; tag sample confidence."""
        views = [s["stats"].get("views") or 0 for s in group]
        median = self._median(views)
        sample = len(group)
        low_confidence = sample < LOW_CONFIDENCE_SAMPLE
        for s in group:
            s["vs_group_median"] = round(s["stats"]["views"] / median, 2) if median else 0.0
            s["sample_size"] = sample
            s["low_confidence"] = low_confidence
            s["patterns"] = self._title_patterns(s["title"])
        group.sort(key=lambda s: s["stats"]["views"], reverse=True)
        return group

    @staticmethod
    def _posting_pattern(published_at: str) -> str:
        """Day-of-week and hour an upload went out (open-vidiq-style posting signal)."""
        try:
            published = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
        except ValueError:
            return ""
        return published.strftime("%A %H:%M")

    @staticmethod
    def _median(values: list[float]) -> float:
        if not values:
            return 0
        ordered = sorted(values)
        n = len(ordered)
        mid = n // 2
        return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2

    @staticmethod
    def _title_patterns(title: str) -> list[str]:
        patterns = []
        low = (title or "").lower()
        if any(w in low for w in ("why", "how", "what", "who")):
            patterns.append("question")
        if any(w in low for w in ("never", "secret", "truth", "hidden", "forgotten")):
            patterns.append("reveal")
        if "?" in title:
            patterns.append("curiosity-gap")
        if any(ch.isdigit() for ch in title):
            patterns.append("numbered")
        return patterns

    @staticmethod
    def _opening_hook(title: str, description: str) -> str:
        body = (description or "").strip()
        for sep in (". ", "! ", "? ", "\n"):
            if sep in body:
                hook = body.split(sep, 1)[0].strip()
                if len(hook) >= 6:
                    return hook
        return (title or "")[:80]

    @staticmethod
    def _curiosity_gap(title: str, description: str) -> str:
        low = f"{title} {description}".lower()
        for phrase in ("but", "however", "actually", "the truth", "nobody knows", "you won't"):
            if phrase in low:
                return phrase
        return ""


def research_summary(report: dict | None, max_words: int = 140) -> str:
    """Compact, <=140-word summary of the research report for the script prompt.

    Labeled as hypotheses (never verified fact). Returns ``""`` when there is
    nothing usable.
    """
    if not report or not report.get("channels"):
        return ""
    parts: list[str] = []
    for ch in report["channels"]:
        if not ch.get("subscriber_ok"):
            continue
        lines = [f"Hypothesis: {ch['channel']} ({ch.get('subscribers', 0):,} subs)"]
        for key, label in (("shorts", "Shorts"), ("long_form", "long-form")):
            group = ch.get(key) or []
            if not group:
                continue
            median = ch.get(f"{key}_median") or 0
            sample = ch.get(f"{key}_sample") or len(group)
            conf = "low confidence" if sample < LOW_CONFIDENCE_SAMPLE else ""
            top = group[0]
            bit = f"{label}: {sample} sample(s)"
            if conf:
                bit += f" ({conf})"
            bit += f", median ~{median:,.0f} views"
            bit += f"; top '{top['title']}' ({top['stats']['views']:,} views, {top.get('vs_group_median', 0):.1f}x median)"
            lines.append(bit)
        parts.append("; ".join(lines))
    summary = " | ".join(parts)
    return _truncate_tokens(summary, max_words)


def research_context(settings) -> tuple[str, str]:
    """(summary, log_message) for the daily engine.

    Reads the cached report with zero API calls. Returns ``("research: fallback (<reason>)",
    ...)`` when the report is missing or stale so the engine logs it and never fails.
    """
    path = _research_path(settings.data_dir)
    if not path.exists():
        return "", "research: fallback (missing report)"
    if not is_fresh(path):
        return "", "research: fallback (stale report)"
    report = load_latest(path)
    if not report:
        return "", "research: fallback (unreadable report)"
    summary = research_summary(report)
    if not summary:
        return "", "research: fallback (empty report)"
    date = report.get("date", "unknown")
    return summary, f"research: used {date}"
