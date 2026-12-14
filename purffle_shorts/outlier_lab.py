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
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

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

DEFAULT_CHANNEL_TARGETS = ["Zack D. Films", "Extinct Zoo"]

# Fields pulled from a video resource, kept small and always present.
_VIDEO_STAT_FIELDS = "id,snippet(title,publishedAt,description,tags,thumbnails),statistics(viewCount,likeCount,commentCount),contentDetails(duration)"


def subscriber_ok(subscribers) -> bool:
    """True when a channel meets the 50,000 subscriber research threshold."""
    try:
        return int(subscribers) >= MIN_SUBSCRIBERS
    except (TypeError, ValueError):
        return False


def _research_path(data_dir: str | Path) -> Path:
    return Path(data_dir) / RESEARCH_DIR / LATEST_FILENAME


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
        self.path = _research_path(settings.data_dir)
        self.yt = yt  # injected service; built lazily from settings when None
        self._yt_built = False

    def _youtube(self):
        if self.yt is not None:
            return self.yt
        if self._yt_built:
            return None
        self._yt_built = True
        api_key = getattr(self.s, "youtube_api_key", "") or ""
        if api_key:
            from googleapiclient.discovery import build
            try:
                return build("youtube", "v3", developerKey=api_key, cache_discovery=False)
            except Exception as e:  # pragma: no cover - network / env
                log.warning("Research: YouTube Data API key could not build a service: %s", e)
                return None
        try:
            from .youtube import service, NotAuthorized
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
        """Turn named targets into channel ids, using search.list at most once."""
        found: list[dict] = []
        seen: set[str] = set()
        from googleapiclient.errors import HttpError

        # Try the named targets directly when they look like handles / channel ids first,
        # otherwise spend the single search.list call to discover them.
        search_needed = [t for t in DEFAULT_CHANNEL_TARGETS if not t.startswith("UC")]
        if search_needed:
            try:
                resp = yt.search().list(
                    part="id,snippet", type="channel", q=" | ".join(search_needed),
                    maxResults=10,
                ).execute()
                for item in resp.get("items") or []:
                    sn = item.get("snippet") or {}
                    cid = (item.get("id") or {}).get("channelId")
                    name = sn.get("title") or ""
                    if cid and cid not in seen and self._name_matches(name, search_needed):
                        seen.add(cid)
                        found.append({"channel": name, "channel_id": cid})
            except HttpError as e:
                log.warning("Research channel discovery failed: %s", e)

        # Fallback channel ids for the two named targets when discovery found nothing.
        # These are placeholders that channels.list will confirm or reject.
        for name in DEFAULT_CHANNEL_TARGETS:
            if len(found) >= MAX_CHANNELS:
                break
            # Cannot resolve a name to an id without search; skip rather than invent.
        return found

    @staticmethod
    def _name_matches(channel_title: str, targets: list[str]) -> bool:
        title = (channel_title or "").lower()
        return any(t.lower() in title for t in targets)

    # ---------------------------------------------------------------- one channel
    def _research_channel(self, yt, target: dict) -> dict | None:
        from googleapiclient.errors import HttpError
        cid = target["channel_id"]
        try:
            ch = yt.channels().list(part="id,snippet,contentDetails,statistics", id=cid).execute()
        except HttpError as e:
            log.warning("Research channels.list failed for %s: %s", cid, e)
            return None
        items = ch.get("items") or []
        if not items:
            return None
        resource = items[0]
        sn = resource.get("snippet") or {}
        stats = resource.get("statistics") or {}
        subscribers = _parse_number(stats.get("subscriberCount"))
        if subscribers is None or not subscriber_ok(subscribers):
            log.info("Research: %s has %s subscribers (below %d); skipping", target["channel"], subscribers, MIN_SUBSCRIBERS)
            return None
        uploads = (resource.get("contentDetails") or {}).get("relatedPlaylists", {}).get("uploads")
        shorts = self._channel_shorts(yt, uploads) if uploads else []
        ranked = self._rank_shorts(shorts)
        return {
            "channel": sn.get("title") or target["channel"],
            "channel_id": cid,
            "subscribers": subscribers,
            "subscriber_ok": True,
            "url": f"https://www.youtube.com/channel/{cid}",
            "median_views": self._median([s["stats"].get("views") or 0 for s in ranked]),
            "shorts": ranked,
        }

    def _channel_shorts(self, yt, uploads_playlist: str) -> list[dict]:
        from googleapiclient.errors import HttpError
        video_ids: list[str] = []
        try:
            resp = yt.playlistItems().list(
                part="snippet", playlistId=uploads_playlist, maxResults=50,
            ).execute()
            for item in resp.get("items") or []:
                vid = (item.get("snippet") or {}).get("resourceId", {}).get("videoId")
                if vid:
                    video_ids.append(vid)
        except HttpError as e:
            log.warning("Research playlistItems.list failed: %s", e)
            return []
        if not video_ids:
            return []
        shorts: list[dict] = []
        for i in range(0, len(video_ids), 50):
            batch = video_ids[i:i + 50]
            try:
                resp = yt.videos().list(part=_VIDEO_STAT_FIELDS, id=",".join(batch)).execute()
            except HttpError as e:
                log.warning("Research videos.list failed: %s", e)
                continue
            for item in resp.get("items") or []:
                sn = item.get("snippet") or {}
                st = item.get("statistics") or {}
                cd = item.get("contentDetails") or {}
                duration = _parse_duration_iso(cd.get("duration"))
                if duration > 60:
                    continue  # not a Short
                shorts.append({
                    "video_id": item["id"],
                    "title": sn.get("title") or "",
                    "url": f"https://youtube.com/shorts/{item['id']}",
                    "published_at": sn.get("publishedAt") or "",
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
                    "opening_hook": "",
                    "narration": "unavailable",
                    "thumbnail_notes": "",
                    "patterns": [],
                    "curiosity_gap": "",
                })
        return shorts

    @staticmethod
    def _median(values: list[float]) -> float:
        if not values:
            return 0
        ordered = sorted(values)
        n = len(ordered)
        mid = n // 2
        return ordered[mid] if n % 2 else (ordered[mid - 1] + ordered[mid]) / 2

    def _rank_shorts(self, shorts: list[dict]) -> list[dict]:
        now = datetime.now(timezone.utc)
        for s in shorts:
            age_days = 1.0
            if s["published_at"]:
                try:
                    published = datetime.fromisoformat(s["published_at"].replace("Z", "+00:00"))
                    age_days = max(1.0, (now - published).total_seconds() / 86400.0)
                except ValueError:
                    pass
            s["views_per_day"] = round((s["stats"].get("views") or 0) / age_days, 2)
        median = self._median([s["views_per_day"] for s in shorts])
        for s in shorts:
            s["vs_channel_median"] = round(s["views_per_day"] / median, 2) if median else 0.0
        shorts.sort(key=lambda s: s["views_per_day"], reverse=True)
        shorts = shorts[:MAX_SHORTS_PER_CHANNEL]
        for s in shorts:
            s["patterns"] = self._title_patterns(s["title"])
            s["opening_hook"] = self._opening_hook(s["title"], s["description"])
            s["curiosity_gap"] = self._curiosity_gap(s["title"], s["description"])
        return shorts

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


def research_summary(report: dict | None, max_tokens: int = MAX_SUMMARY_TOKENS) -> str:
    """Compact, <=300-token summary of the research report for the script prompt.

    Returns ``""`` when there is nothing usable.
    """
    if not report or not report.get("channels"):
        return ""
    parts: list[str] = []
    for ch in report["channels"]:
        if not ch.get("subscriber_ok"):
            continue
        line = f"{ch['channel']} ({ch.get('subscribers', 0):,} subs; median {ch.get('median_views', 0):,.0f} views)"
        tops = []
        for s in ch.get("shorts", [])[:3]:
            tops.append(
                f"'{s['title']}' (~{s.get('views_per_day', 0):,.0f} views/day, "
                f"{s.get('vs_channel_median', 0):.1f}x median)"
            )
        if tops:
            line += "; top Shorts: " + "; ".join(tops)
        parts.append(line)
    summary = " | ".join(parts)
    return _truncate_tokens(summary, max_tokens)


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
