"""The production line: topic -> script -> review -> voice -> footage -> captions -> render -> upload.

``Studio.draft`` stops after the script (so it can be read and edited first); ``Studio.make`` runs the
whole line, optionally followed by translated copies that reuse the same footage."""

from __future__ import annotations

import concurrent.futures
import json
import logging
import os
import re
import shutil
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

from . import analytics, ffmpeg, notify, research, topics, tts, youtube
from .config import Settings, duration_window, short_duration_bounds
from .history import History, now_iso
from .llm import LLM, LLMConfigError, LLMNotConfigured
from .media import AI_SOURCES, MediaItem, Visuals
from .outlier_lab import research_context
from .overlays import ChatMessage, build_overlays
from .quality import QualityGate
from .render import extract_frame, outro_duration, render_video

log = logging.getLogger("purffle")


def verify_mp4(video_path: Path, label: str = "") -> bool:
    """Verify that an MP4 file exists, has video stream, and is non-empty.

    Returns True when the file passes all checks; logs detailed errors otherwise.
    """
    if not video_path or not video_path.exists():
        log.error("%sVideo not found: %s", label, video_path)
        return False
    try:
        info = ffmpeg.probe(video_path)
    except Exception as e:
        log.error("%sFFprobe failed for %s: %s", label, video_path, e)
        return False
    if not info.get("has_video"):
        log.error("%sVideo has no video stream (only audio)", label)
        return False
    if not info.get("has_audio"):
        log.warning("%sVideo has no audio stream (video-only)", label)
    if video_path.stat().st_size == 0:
        log.error("%sVideo is empty (0 bytes)", label)
        return False
    log.info("%sVideo verified: %s %dx%d %ss", label, video_path.name,
             info.get("width", "?"), info.get("height", "?"),
             round(info.get("duration", 0), 2))
    return True
from .script import (
    CARD_STYLES,
    DEFAULT_CAST,
    MULTI_SPEAKER,
    SCRIPT_SCHEMA,
    Script,
    ScriptQualityError,
    load_script,
    review_script,
    translate_script,
    validate_opening_hook,
    write_script,
)
from .timing import caption_chunks, scene_timeline, srt, tokenize
from .topics import Topic, pick_topic
from .utils import redact, slugify, truncate_words

log = logging.getLogger("purffle")

END_PAD = 0.6          # seconds of breathing room after the last word
REUSABLE_SOURCES = {"generated", "local", "openai-images", "ai", "dalle", "gpt-image", "pollinations", "agnes"}

# Rough share of the work done when each stage starts (for progress bars).
STAGES = {"topic": 2, "script": 8, "review": 20, "voice": 32, "footage": 45, "captions": 62, "render": 72,
          "check": 92, "upload": 95, "translate": 97, "done": 100}

ProgressFn = Callable[[str, int, str], None]


@dataclass
class Result:
    ok: bool
    title: str = ""
    folder: Path | None = None
    video: Path | None = None
    status: str = ""
    youtube_id: str | None = None
    publish_at: str | None = None
    seconds: float = 0.0
    error: str = ""
    record_id: int | None = None
    score: int | None = None
    language: str = ""
    variants: list[Result] = field(default_factory=list)


def quota_day_start() -> str:
    """YouTube's daily quota resets at midnight Pacific time."""
    from zoneinfo import ZoneInfo
    pt = datetime.now(ZoneInfo("America/Los_Angeles"))
    start = pt.replace(hour=0, minute=0, second=0, microsecond=0)
    return start.astimezone(timezone.utc).isoformat(timespec="seconds")


def seconds_until_quota_reset() -> float:
    from zoneinfo import ZoneInfo
    pt = datetime.now(ZoneInfo("America/Los_Angeles"))
    nxt = (pt.replace(hour=0, minute=0, second=0, microsecond=0)).timestamp() + 86400
    return max(60.0, nxt - pt.timestamp() + 120)


def final_title(script: Script, settings: Settings | None = None) -> str:
    t = script.title
    if settings is not None and not settings.vertical:
        return truncate_words(t, 100)  # a 16:9 video is not a Short
    # Shorts titles stay at or under 60 characters: a truthful curiosity gap,
    # never padded for length.
    suffix = " #shorts"
    if len(t) + len(suffix) > 60:
        t = t[: 60 - len(suffix)].rstrip(" -:,;.\"'")
    return f"{t}{suffix}"


# Markers that must never appear in a public video description (internal
# production metadata, never viewer-facing).
_INTERNAL_DESCRIPTION_MARKERS = (
    "slot", "scheduled", "publish at", "publish at", "history.db", "verification",
    "verification_status", "claim", "metadata", "research_json", "review_json",
    "curiosistick short — slot", "curiosistick short slot", "quality gate",
    "script doctor", "approved",
)
# Generic calls to action and filler that add nothing for the viewer.
_GENERIC_DESCRIPTION_FILLER = (
    "subscribe for more", "follow for more", "did you know", "like and subscribe",
    "stay tuned", "hit the bell", "turn on notifications", "drop a comment",
)


def description_problems(description: str) -> list[str]:
    """Return human-readable problems with a public description, or [] when clean.

    Checks: no internal metadata, no generic filler, a specific comment question,
    and 3-5 relevant hashtags.
    """
    problems: list[str] = []
    low = (description or "").lower()
    if not low:
        return ["description is empty"]
    for marker in _INTERNAL_DESCRIPTION_MARKERS:
        if marker in low:
            problems.append(f"contains internal metadata marker {marker!r}")
    for filler in _GENERIC_DESCRIPTION_FILLER:
        if filler in low:
            problems.append(f"contains generic filler {filler!r}")
    if "?" not in low:
        problems.append("no comment question for viewers")
    hashtags = re.findall(r"#\w+", description)
    if not (3 <= len(hashtags) <= 5):
        problems.append(f"{len(hashtags)} hashtags, need 3-5")
    return problems


def _strip_metadata(text: str) -> str:
    """Remove internal-metadata runs and generic filler from a description draft."""
    for marker in _INTERNAL_DESCRIPTION_MARKERS + _GENERIC_DESCRIPTION_FILLER:
        text = re.sub(re.escape(marker), "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text).strip(" \t\n.,:;-")
    return text


def _description_body(script: Script) -> str:
    """Surprising first line, 1-2 sentences teasing the payoff, one comment question."""
    text = _strip_metadata(script.description or "")
    if not text:
        text = script.hook_text.strip().strip('"') or script.title
    sentences = [s.strip() for s in re.split(r"(?<=[.!?])\s+", text) if s.strip()]
    first = sentences[0] if sentences else script.title
    teaser = " ".join(sentences[1:3])
    question = next((s for s in sentences if s.endswith("?")),
                    f"What do you think about {script.topic}?")
    parts = [first]
    if teaser:
        parts.append(teaser)
    if question not in " ".join(parts):
        parts.append(question)
    return " ".join(parts)


def _template_description(script: Script, credits: set[str]) -> str:
    """Deterministic fallback when the LLM description cannot be validated."""
    tag_list = [t for t in script.hashtags[:5]]
    while len(tag_list) < 3:
        tag_list.append("#discovery" if "#discovery" not in tag_list else "#facts")
    tags = " ".join(tag_list)
    parts = [
        script.hook_text.strip().strip('"') or script.title,
        f"The full story on {script.topic}. What do you think?",
        "Subscribe for the next discovery.",
        tags,
    ]
    if credits:
        parts.insert(2, "Footage: " + ", ".join(sorted(credits)))
    return "\n\n".join(p for p in parts if p)


def _regenerate_description(llm, script: Script, credits: set[str]) -> str | None:
    """One LLM attempt to rewrite the description in the required viewer-facing format."""
    from .script import SCRIPT_SCHEMA

    system = ("You write YouTube Shorts descriptions. Reply with a single JSON object "
              "and nothing else.")
    user = f"""Rewrite this video's description in exactly this order and nothing else:
1. one surprising first line naming the subject
2. one or two sentences teasing the payoff
3. one specific comment question ending with a question mark
4. the line "Subscribe for the next discovery."
5. 3-5 relevant hashtags

Never include internal metadata (slot numbers, publish times, verification state,
research notes, quality scores) or generic filler ("subscribe for more", "did you know",
"follow for more").

Video: {script.topic}
Hook: {script.hook_text}
Current description: {script.description or '(none)'}
Footage credits: {', '.join(sorted(credits)) or 'none'}

Return JSON: {{\"description\": \"...\"}}."""
    try:
        data = llm.complete_json(system, user, {"type": "object",
                                                "properties": {"description": {"type": "string"}},
                                                "required": ["description"],
                                                "additionalProperties": False},
                                 max_tokens=1200)
    except Exception as e:  # LLM failure -> template fallback
        log.warning("Description regeneration failed: %s", redact(e))
        return None
    return str(data.get("description") or "").strip()


def final_description(script: Script, credits: set[str], settings: Settings,
                      llm=None) -> str:
    """Public video description in the CurioStick viewer-facing format.

    Surprising first line; 1-2 sentences teasing the payoff; one specific comment
    question; "Subscribe for the next discovery."; 3-5 relevant hashtags;
    "Part X of N" when the script is one episode of a series. Never internal
    metadata. One LLM regeneration then a template fallback when validation fails.
    """
    parts = [_description_body(script)]
    if settings.credit_footage and credits:
        parts.append("Footage: " + ", ".join(sorted(credits)))
    parts.append("Subscribe for the next discovery.")
    tags = script.hashtags if settings.vertical else [h for h in script.hashtags if h.lower() != "#shorts"]
    if tags:
        parts.append(" ".join(tags[:5]))
    if script.series_part:
        parts.append(script.series_part)
    description = "\n\n".join(p for p in parts if p)
    problems = description_problems(description)
    if problems and llm is not None:
        log.warning("Description failed validation: %s; regenerating", "; ".join(problems))
        regenerated = _regenerate_description(llm, script, credits)
        if regenerated and not description_problems(regenerated):
            description = regenerated
        else:
            description = _template_description(script, credits)
            log.info("Description fell back to the template")
    return description


def _unique_folder(root: Path, name: str) -> Path:
    folder = root / name
    n = 2
    while folder.exists():
        folder = root / f"{name}-{n}"
        n += 1
    return folder


def _media_for(timeline, media_map: dict[int, MediaItem]) -> list[MediaItem]:
    """Reuse the original video's footage for a translated copy (its scenes may merge differently)."""
    keys = sorted(media_map)
    out = []
    for st in timeline:
        k = max([k for k in keys if k <= st.index], default=keys[0])
        out.append(media_map[k])
    return out


class Studio:
    def __init__(self, settings: Settings, progress: ProgressFn | None = None):
        self.s = settings
        self.history = History(settings.data_path / "history.db")
        self._llm: LLM | None = None
        self.progress = progress
        self._stats_synced = 0.0
        self._warned_no_llm = False
        self._refused_on = ""  # the quota day on which YouTube itself refused an upload

    def _step(self, stage: str, message: str = "") -> None:
        if self.progress:
            try:
                self.progress(stage, STAGES.get(stage, 0), message)
            except Exception:  # a progress display must never break a video
                log.debug("progress callback failed", exc_info=True)

    @property
    def llm(self) -> LLM | None:
        if self.s.offline:
            return None
        if self._llm is None:
            self._llm = LLM(self.s)
            log.info("LLM: %s%s", self._llm.label,
                     f" (fallbacks: {', '.join(str(p) for p in self._llm.providers[1:])})"
                     if len(self._llm.providers) > 1 else "")
        return self._llm

    def _llm_or_none(self) -> LLM | None:
        """The LLM when one is configured, else None (write a basic script offline instead of failing).

        A genuinely misconfigured provider (unknown name, custom without a URL, a named provider with no
        key) still raises so the user can fix it; only "nothing is configured at all" degrades gracefully."""
        try:
            return self.llm
        except LLMNotConfigured as e:
            if not self._warned_no_llm:
                self._warned_no_llm = True
                log.warning("No LLM is configured — writing a basic script offline. For AI scripts set one LLM "
                            "key in .env (or run Ollama). Details: %s", e)
            return None

    # ------------------------------------------------------------------ voice with fallbacks
    def _speak(self, script: Script, work: Path, s: Settings) -> tts.Speech:
        engines = [s.tts_engine]
        if s.tts_engine != "edge":
            engines.append("edge")
        else:
            engines.append("system")
        if s.offline:
            engines += ["system", "silent"]
        lines = [(sc.speaker, sc.narration) for sc in script.scenes] if (
            script.multi_speaker or script.style in MULTI_SPEAKER) else None
        last: Exception | None = None
        for eng in dict.fromkeys(engines):
            try:
                # On fallback to Edge, drop any Kokoro voice (TTS_VOICE / TTS_VOICE_B)
                # so Edge picks its own default instead of speaking a Kokoro name it
                # cannot render.
                cfg = s if eng == s.tts_engine else replace(
                    s, tts_engine=eng, tts_voice="", tts_voice_b="", tts_rate=s.tts_rate
                )
                if lines:
                    speech = tts.synthesize_lines(lines, work / "voice", cfg)
                else:
                    speech = tts.synthesize(script.narration, work, cfg)
            except Exception as e:
                last = e
                log.warning("Voice engine '%s' failed: %s", eng, redact(e))
                continue
            # Never hand FFmpeg missing, empty, or undecodable narration: a bad
            # audio file is treated as an engine failure and the next engine is tried.
            if not self._valid_speech(speech, eng):
                try:
                    speech.audio.unlink(missing_ok=True)
                except OSError:
                    pass
                continue
            log.info("Voice: using engine %s%s", eng,
                     f" (fell back from {s.tts_engine})" if eng != s.tts_engine else "")
            return speech
        raise RuntimeError(f"All voice engines failed: {last}")

    def _valid_speech(self, speech: tts.Speech, engine: str) -> bool:
        """True only when ``speech`` carries usable narration audio.

        Checks the file exists, is nonempty, and ffmpeg can decode it with a
        positive duration. Invalid audio is deleted so a partial/corrupt file is
        never mistaken for good narration and passed to the renderer.
        """
        audio = speech.audio
        try:
            if not audio.exists() or audio.stat().st_size == 0:
                log.warning("Voice engine '%s' produced no audio file", engine)
                return False
            duration = ffmpeg.duration(audio)
            if duration <= 0:
                log.warning("Voice engine '%s' produced undecodable or zero-length audio", engine)
                return False
        except Exception as e:  # ffmpeg missing or probe failure: treat as bad audio
            log.warning("Voice engine '%s' audio could not be validated: %s", engine, redact(e))
            return False
        return True

    # ------------------------------------------------------------------ script only
    def draft(self, topic: str | None = None, *, source: str | None = None, style: str | None = None,
              url: str | None = None, document: str | Path | None = None) -> tuple[Script, Topic, str]:
        """Pick a topic, write the script and let the Script Doctor improve it. Nothing is rendered."""
        s = self.s
        self._step("topic")
        if url:
            pick = topics.from_url(url)
        elif document:
            pick = topics.from_document(document)
        else:
            pick = pick_topic(s, self.history, explicit=topic, source=source)
        if topic and (url or document):
            pick.subject = f"{topic} (source: {pick.subject})"
        log.info("Topic [%s]: %s", pick.source, pick.subject)
        try:
            self._step("script", pick.subject)
            insights = analytics.insights(self.history) if s.learn_from_stats else ""
            llm = self._llm_or_none()
            script_started = time.perf_counter()
            # Research summary (zero API calls: read from the cached report). Never
            # fails a run over research; logs which report was used or why it fell back.
            research_summary, research_log = research_context(s)
            log.info(research_log)
            context = pick.context
            if research_summary:
                context = (context + "\n\n" + research_summary) if context else research_summary
            script = write_script(llm, pick.subject, s, source=pick.source, avoid=self.history.recent_titles(),
                                  context=context, style=style or pick.style or None, insights=insights)
            script_took = time.perf_counter() - script_started
            log.info("Initial script generation: %.2fs", script_took)

            # In score-only production mode, hook quality is advisory: never discard
            # an otherwise renderable script because a hook rewrite did not satisfy QC.
            if llm is not None:
                hook_issue = validate_opening_hook(script)
                if hook_issue and s.script_review == "rewrite":
                    log.warning("Initial script hook failed: %s", hook_issue)
                    script = self._rewrite_hook_only(llm, script, s, hook_issue)
                    hook_issue = validate_opening_hook(script)
                if hook_issue:
                    log.warning("Initial hook QC advisory; continuing to render: %s", hook_issue)

            if llm is not None and s.script_review != "off":
                self._step("review", "Script Doctor")
                review_started = time.perf_counter()
                script = review_script(llm, script, s)
                review_took = time.perf_counter() - review_started
                log.info("Script Doctor: %.2fs", review_took)
                # Revalidate hook after rewrite. In score-only mode this is advisory,
                # not a reason to stop the production run.
                hook_issue = validate_opening_hook(script)
                if hook_issue and s.script_review == "rewrite":
                    log.warning("Post-Doctor script hook failed: %s", hook_issue)
                    script = self._rewrite_hook_only(llm, script, s, hook_issue)
                    hook_issue = validate_opening_hook(script)
                if hook_issue:
                    log.warning("Post-Doctor hook QC advisory; continuing to render: %s", hook_issue)

            if llm is not None and s.research_verify and llm.requests_left <= 0:
                log.warning("Fact verification skipped: LLM request budget spent this video")
            if llm is not None and s.research_verify and llm.requests_left > 0:
                self._step("research", "fact verification")
                claims = research.extract_claims_from_script(script, s.language)
                report = research.verify_script_claims(claims, pick, llm)
                script.verification_report = report.to_dict()
                log.info("Fact verification: %d claims, %s", len(report.claims), report.status)
                # Unsupported claims are rewritten and verified again. Unresolved claims
                # are never silently relabeled as verified.
                if report.status == research.NEEDS_HUMAN_REVIEW:
                    unresolved = [c for c in report.claims if c.status == research.NEEDS_HUMAN_REVIEW]
                    if unresolved:
                        repaired = self._rewrite_unverified_claims(
                            llm, script, unresolved, s, pick)
                        if repaired is not None:
                            script = repaired
                            claims = research.extract_claims_from_script(script, s.language)
                            report = research.verify_script_claims(claims, pick, llm)
                            script.verification_report = report.to_dict()
                            log.info(
                                "Fact verification after claim rewrite: %d claims, %s",
                                len(report.claims), report.status,
                            )
                # In rewrite/strict mode unresolved claims or extraction failures block
                # production. In score-only production mode, preserve the report and
                # warnings but still render a reviewable draft; it is explicitly marked
                # unverified in metadata.
                if s.script_review == "rewrite":
                    if report.status == research.NEEDS_HUMAN_REVIEW or report.llm_extraction_failed:
                        raise RuntimeError(
                            "Fact verification unresolved: claims need human review before rendering. "
                            f"Checked by {report.checked_by}; "
                            f"{'LLM claim extraction failed; ' if report.llm_extraction_failed else ''}"
                            f"{len(report.claims)} claim(s) unresolved."
                        )
                else:
                    if report.status == research.NEEDS_HUMAN_REVIEW or report.llm_extraction_failed:
                        detail = (
                            f"Fact verification unresolved: {len(report.claims)} claim(s) need review; "
                            f"checked by {report.checked_by}; extraction_failed={report.llm_extraction_failed}."
                        )
                        log.warning("%s Continuing with an unverified draft for human review.", detail)
        except BaseException:
            if pick.idea_id:
                self.history.release_idea(pick.idea_id)
            raise
        return script, pick, llm.label if llm else "offline"

    # ------------------------------------------------------------------ hook-only targeted rewrite
    def _rewrite_hook_only(self, llm, script: Script, settings, hook_issue: str) -> Script:
        """Targeted rewrite that fixes only the opening hook.

        Preserves all verified factual content, target duration, scene count,
        and scene structure. Only the first scene's narration is changed.
        """
        from .script import build_prompt, normalize

        first = script.scenes[0]
        system, user = build_prompt(
            script.topic, script.style, settings, [],
            context="",
            insights=(
                f"REWRITE ONLY THE OPENING HOOK. Problem: {hook_issue}. "
                f"Current opening: '{first.narration}'. "
                "Replace ONLY the first scene's narration with a specific, "
                "scroll-stopping opening that names the subject immediately. "
                "Do not use greetings, 'Did you know?', or throat-clearing. "
                "Keep all other scenes, facts, search queries, image prompts, "
                "and structure exactly as-is. Return the complete script JSON."
            ),
        )
        data = llm.complete_json(system, user, SCRIPT_SCHEMA, max_tokens=8000)
        rewritten = normalize(data, script.topic, script.style, script.language)
        # Preserve everything except the fixed opening narration
        for i, scene in enumerate(rewritten.scenes):
            if i == 0:
                continue  # new opening from the rewrite
            if i < len(script.scenes):
                scene.narration = script.scenes[i].narration
                scene.search_query = script.scenes[i].search_query
                scene.image_prompt = script.scenes[i].image_prompt
                scene.visual_description = script.scenes[i].visual_description
                scene.visual_source = script.scenes[i].visual_source
                scene.attribution = script.scenes[i].attribution
        return rewritten

    # ------------------------------------------------------------------ unverified-claim repair
    def _rewrite_unverified_claims(self, llm, script: Script, unresolved: list,
                                   settings: Settings, pick) -> Script | None:
        """Rewrite only the scenes whose claims lack source support.

        Verified scenes and every other story element are preserved verbatim;
        only the narration of flagged scenes is replaced with wording that can
        be backed by the gathered sources (unsupported specificity is dropped,
        never invented). Returns None when no trustworthy rewrite is available,
        so the caller keeps blocking instead of rendering unresolved claims.
        """
        from .script import SCRIPT_SCHEMA, build_prompt, normalize

        scene_indices = sorted(
            {c.scene_index for c in unresolved if c.scene_index is not None})
        if not scene_indices:
            return None
        scenes = script.scenes
        valid_scenes = len(scenes)
        # Claims can carry scene indices that point past the last scene (for
        # example after a mismatched LLM claim re-extraction). Rewriting
        # scenes[i] with such an index would crash with IndexError and, worse,
        # could rewrite the wrong scene. Drop invalid indices and keep the
        # rest: an unverified claim on a missing scene is reported in the
        # verification record, never silently discarded.
        dropped = [i for i in scene_indices if i < 0 or i >= valid_scenes]
        if dropped:
            log.warning(
                "Unverified-claim rewrite: %d claim(s) reference scene(s) outside the "
                "script (%d scene(s)); those claims stay unresolved instead of being rewritten",
                len(dropped), valid_scenes)
        scene_indices = [i for i in scene_indices if 0 <= i < valid_scenes]
        if not scene_indices:
            return None
        flagged = "\n".join(f"  Scene {i + 1}: {scenes[i].narration}" for i in scene_indices)
        # List the source titles and URLs so the LLM can ground its rewrite
        # in actual, citable material instead of inventing claims.
        source_lines = []
        for ref in (pick.source_references or []):
            title = ref.get("title", "")
            url = ref.get("url", "")
            if title or url:
                source_lines.append(f"  - {title}: {url}")
        source_block = "\n".join(source_lines)
        system, user = build_prompt(
            script.topic, script.style, settings, [],
            context=pick.context or "",
            insights=(
                "REWRITE ONLY THE SCENES LISTED BELOW. Every other scene, the hook, "
                "the sources, scene order and length must stay unchanged.\n"
                + flagged
                + "\n\nAvailable sources (ground your claims in these only):\n"
                + source_block
                + "\n\nReplace each listed narration with wording whose factual claims "
                "are supported by the cited background sources: drop unsupported "
                "statistics, names, dates and certainty; keep what the sources confirm. "
                "Where a source confirms a claim, phrase it as source-grounded "
                "(for example 'according to ...' or 'research suggests'). Where no "
                "source supports a claim, drop that claim entirely -- never keep an "
                "unsupported scientific or factual claim as an established fact. "
                "Do not invent facts, studies or quotes. Return the complete script JSON."
            ),
        )
        try:
            data = llm.complete_json(system, user, SCRIPT_SCHEMA, max_tokens=8000)
        except Exception as e:
            log.warning("Unverified-claim rewrite failed: %s", redact(e))
            return None
        if not isinstance(data, dict):
            return None
        try:
            rewritten = normalize(data, script.topic, script.style, script.language)
        except ValueError as e:
            log.warning("Unverified-claim rewrite could not be normalized: %s", e)
            return None
        if len(rewritten.scenes) != len(scenes):
            log.warning("Unverified-claim rewrite changed the scene count; keeping the draft")
            return None
        # Adopt only the flagged scenes' narration; everything else is preserved.
        for i in scene_indices:
            if i < len(rewritten.scenes):
                scenes[i].narration = rewritten.scenes[i].narration
        return script

    # ------------------------------------------------------------------ one video
    def make(self, topic: str | None = None, *, source: str | None = None, upload: bool | None = None,
             style: str | None = None, script_file: str | Path | None = None, script: Script | None = None,
             url: str | None = None, document: str | Path | None = None,
             languages: list[str] | None = None) -> Result:
        t0 = time.time()
        s = self.s
        upload = s.upload if upload is None else upload
        languages = s.also_languages if languages is None else languages
        state: dict = {}
        pick: Topic | None = None
        # Reset the per-video LLM request budget so each video starts at zero
        # attempts (autopilot reuses one Studio across many videos).
        if self._llm is not None:
            self._llm.requests_made = 0
        try:
            if script is not None or script_file:
                if script is None:
                    script = load_script(script_file, s)
                pick, writer = Topic(script.topic, "script"), ("script file" if script_file else "editor")
                log.info("Script from %s (%d scenes): %s", script_file or "editor", len(script.scenes), script.title)
            else:
                script, pick, writer = self.draft(topic, source=source, style=style, url=url, document=document)
            return self.produce(script, pick, writer, upload=upload, t0=t0, languages=languages, state=state)
        except (youtube.NotAuthorized, LLMConfigError, KeyboardInterrupt):
            raise  # setup problems stop the run instead of failing every video the same way
        except Exception as e:
            if pick is not None and pick.idea_id and not state.get("record_id"):
                self.history.release_idea(pick.idea_id)
            log.error("Video failed: %s", redact(e), exc_info=log.isEnabledFor(logging.DEBUG))
            notify.send(s, "failed", title=getattr(script, "title", "") or (pick.subject if pick else ""),
                        detail=redact(e))
            return Result(False, folder=state.get("folder"), status="failed", error=redact(e),
                          seconds=time.time() - t0)

    def produce(self, script: Script, pick: Topic, writer: str, *, upload: bool, t0: float | None = None,
                languages: list[str] | None = None, media_map: dict[int, MediaItem] | None = None,
                credits: set[str] | None = None, parent_id: int | None = None, settings: Settings | None = None,
                state: dict | None = None) -> Result:
        t0 = t0 or time.time()
        state = state if state is not None else {}
        s = settings or self.s
        if script.language and script.language != s.language:
            s = replace(s, language=script.language, tts_voice="", tts_voice_b="")

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        name = f"{stamp}_{slugify(script.title)}" + (f"-{s.language}" if parent_id else "")
        folder = _unique_folder(s.out_path, name).resolve()  # absolute: history outlives cwd
        state["folder"] = folder
        work = folder / "work"
        work.mkdir(parents=True, exist_ok=True)
        (folder / "script.json").write_text(json.dumps(script.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
        try:
            self._step("voice", f"{s.tts_engine} voice")
            voice_started = time.perf_counter()
            speech = self._speak(script, work, s)
            voice_took = time.perf_counter() - voice_started
            total = round(speech.duration + END_PAD, 3)
            # voice_took is wall-clock synthesis time (retries/network included);
            # speech.duration is the actual audio length. total = audio + pad is the
            # single authoritative render duration used by the timeline, captions and FFmpeg.
            log.info(
                "TTS: audio %.1fs + %.1fs pad = %.1fs total (synthesis took %.2fs wall)",
                speech.duration, END_PAD, total, voice_took,
            )

            # Pre-render duration guard: if the spoken audio already exceeds the
            # QC maximum, attempt a meaning-preserving script reduction before
            # rendering anything. This catches overlong scripts early instead of
            # rendering a too-long video that QC will reject.
            # Use short_duration_bounds for Short-format targets so the pre-render
            # guard accounts for the 40s hard cap, leaving 2s buffer for video overhead
            # (stock media, captions, transitions, overlays) so the quality gate's
            # hard 40s cap is not routinely bypassed.
            max_dur = float(short_duration_bounds(s.target_seconds)[1]) - 2.0
            # Hard maximum for the 40-second Shorts format: the rendered video must
            # never exceed the cap (40.0s), with no tolerance added above it.
            short = short_duration_bounds(s.target_seconds)
            if total > max_dur:
                log.warning(
                    "Narration too long (%.1fs incl. pad; max %.1fs), attempting script reduction",
                    total, max_dur,
                )
                for _reduce_attempt in range(3):
                    if s.llm_provider is None or s.llm_provider == "off":
                        break
                    try:
                        llm = self._llm_or_none()
                        if llm is None:
                            break
                        script = review_script(
                            llm, script, replace(s, script_review="rewrite",
                                                 script_quality_threshold=s.script_quality_threshold),
                        )
                        speech = self._speak(script, work, s)
                        total = round(speech.duration + END_PAD, 3)
                        if total <= max_dur:
                            log.info(
                                "Script reduced to %.1fs (incl. pad); within limits",
                                total,
                            )
                            break
                    except ScriptQualityError as e:
                        log.warning("Script reduction failed: %s", e)
                        break
                else:
                    # Loop exhausted without achieving target duration
                    log.warning("Script reduction exhausted after 3 attempts")

                if total > max_dur:
                    raise RuntimeError(
                        f"Script narration ({speech.duration:.1f}s + {END_PAD}s pad = {total:.1f}s) "
                        f"exceeds the {max_dur}s maximum for a {s.target_seconds}s target. "
                        f"Reduce script length or increase TARGET_SECONDS."
                    )
            chat = script.style == "chat"
            timeline = scene_timeline([sc.narration for sc in script.scenes], speech.words, total, s.language,
                                      starts=speech.line_starts, min_len=4.5 if chat else 1.2)
            T = s.transition_seconds if s.transition != "none" else 0.0

            self._step("footage", f"{len(timeline)} scenes")
            selection: list[dict] = [{} for _ in timeline]
            if media_map:
                media = _media_for(timeline, media_map)
                credits = set(credits or ())
            else:
                media_started = time.perf_counter()
                jobs = [(script.scenes[st.index].search_query, script.scenes[st.index].image_prompt,
                         st.duration + T, script.scenes[st.index].narration) for st in timeline]
                visuals = Visuals(s, self.history.used_media())
                media = visuals.for_scenes(jobs, script.topic, work / "media")
                credits = visuals.credits
                selection = [visuals.reports.get(i, {}) for i in range(len(media))]
                videos = sum(m.kind == "video" for m in media)
                generated = sum(m.kind == "image" and m.source in AI_SOURCES for m in media)
                photos = sum(m.kind == "image" and m.source not in AI_SOURCES for m in media)
                fallbacks = sum(m.kind == "generated" for m in media)
                media_took = time.perf_counter() - media_started
                log.info("Visuals: %d video, %d generated image%s, %d stock photo%s, %d fallback background%s "
                         "(mode: %s; sources: %s; %.2fs)",
                         videos, generated, "" if generated == 1 else "s",
                         photos, "" if photos == 1 else "s",
                         fallbacks, "" if fallbacks == 1 else "s",
                         s.visual_mode, ", ".join(s.visual_sources), media_took)
                missing = [m for m in media if m.kind == "generated"]
                if missing:
                    log.warning("%d of %d scenes have no real visual — those scenes use an animated gradient. "
                                "Add a free Pexels/Pixabay key, an image provider, or clips in MEDIA_DIR.",
                                len(missing), len(media))
            by_scene = {st.index: m for st, m in zip(timeline, media)}

            self._step("captions")
            chunks = caption_chunks(speech.words, s.caption_max_words, total=total)
            labels = ({"A": script.speaker_name("A"), "B": script.speaker_name("B")}
                      if script.style == "dialogue" and script.multi_speaker else None)
            messages = ([ChatMessage(sc.speaker, sc.narration, st) for sc, st in zip(script.scenes, speech.line_starts)]
                        if chat and speech.line_starts else None)
            card, card_until, on_screen = None, 0.0, chunks
            if script.style in CARD_STYLES:
                # The post card shows the title while it is read; captions start with the story.
                n0 = len(tokenize(script.scenes[0].narration, s.language))
                if 0 < n0 < len(speech.words):
                    card_until = min(speech.words[n0 - 1].end + 0.35, total * 0.6)
                    community, user = (script.cast + DEFAULT_CAST["reddit"][len(script.cast):])[:2]
                    card = (community, user, script.scenes[0].narration)
                    on_screen = caption_chunks(speech.words[n0:], s.caption_max_words, total=total)
            plan = build_overlays(s, on_screen, total, script.hook_text, work, labels=labels, chat=messages,
                                  contact=script.speaker_name("A"), card=card, card_until=card_until)

            self._step("render", f"{s.width}x{s.height}")
            video = folder / ("short.mp4" if s.vertical else "video.mp4")
            render_started = time.perf_counter()
            render_video(s, media, [st.duration for st in timeline], speech.audio, total, plan, video, work)
            render_took = time.perf_counter() - render_started
            log.info("Render: %.2fs", render_took)

            self._step("check")
            info = ffmpeg.probe(video)
            expected_duration = total + outro_duration(s)
            if (info["width"], info["height"]) != s.resolution or abs(info["duration"] - expected_duration) > 0.5:
                raise RuntimeError(f"Render check failed: got {info['width']}x{info['height']} "
                                   f"{info['duration']:.2f}s, expected {s.width}x{s.height} "
                                   f"{expected_duration:.2f}s")
            if not info["has_audio"]:
                raise RuntimeError("Render check failed: the rendered video has no audio track")
            # Report how the narration length compares with the requested target so a drift is visible
            # instead of silent (the single timeline makes this the real duration of the video).
            deviation = round(info["duration"] - s.target_seconds, 2)
            if s.target_seconds and abs(deviation) > max(3.0, s.target_seconds * 0.25):
                log.warning("Narration is %.1fs, about %.0f%% off the requested %ds target. Adjust the "
                            "script length (TARGET_SECONDS or the scene count) if this matters.",
                            info["duration"], abs(deviation) / s.target_seconds * 100, s.target_seconds)

            extract_frame(video, min(1.2, total / 3), folder / "cover.jpg")
            (folder / "captions.srt").write_text(srt(chunks), encoding="utf-8")

            title = final_title(script, s)
            description = final_description(script, credits, s, llm=self._llm_or_none())
            research_warnings = [
                "AI-generated factual claims have not been independently verified; check each claim against the cited source."
            ]
            if not pick.source_references:
                research_warnings.append("No external source URL is recorded; verify claims manually before publication.")
            research = {
                "source": pick.source,
                "references": pick.source_references,
                "notes": pick.context[:6000],
                "verification_status": "needs_human_review",
                "warnings": research_warnings,
            }
            script_review = {
                "retention_score": script.score,
                "issues": list(script.review),
                "factual_verification": "not_performed",
                "warnings": research_warnings,
            }
            if script.verification_report:
                script_review["factual_verification"] = script.verification_report.get("status", "not_performed")
                script_review["claims"] = script.verification_report.get("claims", [])
            meta = {
                "title": title, "description": description, "tags": script.tags,
                "category_id": script.category_id, "language": s.language,
                "topic": script.topic, "source": pick.source, "style": script.style,
                "duration": round(info["duration"], 2), "resolution": f"{s.width}x{s.height}",
                "requested_duration": s.target_seconds, "actual_duration": round(info["duration"], 2),
                "duration_deviation": deviation, "assembled_duration": round(timeline[-1].end, 2),
                "llm": writer, "score": script.score, "review": script.review, "cast": script.cast,
                "research": research, "review_results": script_review, "approval_status": "pending",
                "voice": f"{speech.engine}:{speech.voice}", "timing": speech.timing,
                "visuals": [{"source": m.source, "id": m.id, "kind": m.kind, "query": m.query,
                             "credit": m.credit, "license": m.license, "source_url": m.source_url,
                             "attribution": m.attribution_line} for m in media],
                "visual_mode": s.visual_mode,
                "visual_choice": s.visual_choice,
                "visual_selection": selection,
                "verification_report": script.verification_report,
                "parent_id": parent_id, "created_at": now_iso(),
            }
            # Custom thumbnail: Agnes documentary still + locally drawn white/gold words.
            # Non-fatal: a missing thumbnail never blocks the video.
            try:
                from .thumbnail import generate_thumbnail
                thumb = generate_thumbnail(s, script, folder / "thumbnail.jpg")
                if thumb:
                    meta["thumbnail_path"] = str(thumb)
            except Exception as e:  # pragma: no cover - thumbnail must never fail a run
                log.warning("Thumbnail generation skipped: %s", redact(e))
            (folder / "metadata.json").write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")

            # Save attribution/credits file alongside the video.
            credits_lines = []
            for m in media:
                if m.attribution_line:
                    credits_lines.append(f"{m.query}: {m.attribution_line}")
            if credits_lines:
                (folder / "credits.txt").write_text("\n".join(credits_lines) + "\n", encoding="utf-8")

            qc_report = QualityGate(s.with_overrides(upload=upload)).check(Result(
                ok=True, video=video, folder=folder, status="rendered"))
            for adv in qc_report.heuristic_advisories:
                log.info("QC advisory (%s): %s", adv.name, adv.message)
            if not qc_report.passed:
                raise RuntimeError(
                    f"Quality gate failed: {qc_report.summary}. "
                    f"Video cannot progress to publishing with unresolved automated failures.")

            rid = self.history.add_video(
                subject=pick.subject, source=pick.source, topic=script.topic, style=script.style,
                language=s.language, title=title, description=description, tags=script.tags,
                folder=str(folder), video_path=str(video), duration=info["duration"],
                llm=meta["llm"], voice=meta["voice"], status="rendered", score=script.score, parent_id=parent_id,
                approval_status="pending", research_json=json.dumps(research, ensure_ascii=False),
                review_json=json.dumps(script_review, ensure_ascii=False))
            state["record_id"] = rid
            if not media_map:
                self.history.mark_media([m.key for m in media if m.source not in REUSABLE_SOURCES])
            if pick.key and not parent_id:
                self.history.mark_topic(pick.key)
            if pick.idea_id and not parent_id:
                self.history.link_idea(pick.idea_id, rid)

            took = time.time() - t0
            log.info("Rendered %s (%.1fs video) in %.0fs total -> %s", title, info["duration"], took, video)
            result = Result(True, title, folder, video, "rendered", seconds=took, record_id=rid,
                            score=script.score, language=s.language)
            if upload:
                # Prevent duplicate publishing: check YouTube for an existing upload
                # of this slot's video before uploading again.
                self._step("upload")
                self._check_duplicate_upload(s, title, video)
                self.upload_record(rid, result)
            else:
                notify.send(s, "rendered", title=title, detail=str(video))

            for lang in [x for x in dict.fromkeys(languages or []) if x != s.language]:
                self._step("translate", lang)
                result.variants.append(self._translation(script, pick, writer, lang, s, by_scene, credits,
                                                         rid, upload))
            self._step("done", title)
            return result
        finally:
            if not os.getenv("KEEP_WORK"):
                shutil.rmtree(work, ignore_errors=True)

    def _check_duplicate_upload(self, settings, title: str, video: Path) -> None:
        """Before uploading, check YouTube for an existing video matching this slot.

        Never uploads the same slot twice. Preserves existing video IDs and
        successful upload state.
        """
        try:
            yt = youtube.service(settings, interactive=False)
            marker = f"{title} #shorts"
            existing = youtube.find_existing_video(yt, marker)
            if existing:
                log.warning(
                    "Duplicate upload prevented: video %s already on YouTube for %s",
                    existing, title,
                )
                raise RuntimeError(
                    f"Refusing to re-upload: {title} already exists on YouTube (video {existing})."
                )
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(
                f"Unable to verify that this video is not already on YouTube; refusing to upload: {e}"
            ) from e

    def _translation(self, script: Script, pick: Topic, writer: str, lang: str, s: Settings,
                     by_scene: dict[int, MediaItem], credits: set[str], parent_id: int, upload: bool) -> Result:
        t0 = time.time()
        try:
            if self.llm is None:
                raise RuntimeError("translations need an LLM (not available in demo mode)")
            translated = translate_script(self.llm, script, lang)
            translated.score, translated.review = script.score, script.review
            log.info("Translated to %s: %s", lang, translated.title)
            return self.produce(translated, pick, writer, upload=upload, t0=t0, media_map=by_scene, credits=credits,
                                parent_id=parent_id, settings=replace(s, language=lang, tts_voice="", tts_voice_b=""))
        except youtube.NotAuthorized:
            raise
        except Exception as e:  # including LLMConfigError: the original video is already made
            log.error("Translation to %s failed: %s", lang, redact(e))
            return Result(False, status="failed", error=redact(e), language=lang, seconds=time.time() - t0)

    # ------------------------------------------------------------------ uploading
    def quota_left(self) -> int:
        day = quota_day_start()
        if self._refused_on == day:  # YouTube said no today: nothing more goes up until the reset
            return 0
        return self.s.daily_upload_limit - self.history.uploads_since(day)

    def _pre_upload_video_check(self, rid: int, rec: dict) -> bool:
        """Validate the rendered video before any upload is attempted.

        Returns True when the video is usable (exists, ffprobe-readable, has
        video and audio streams). When it is not, the record is marked failed
        with a clear, actionable error and False is returned so no upload is
        attempted and the run is never mistaken for a successful publication.
        """
        video_path = Path(rec["video_path"]) if rec.get("video_path") else None
        if not rec or not video_path or not video_path.exists():
            log.error("Video #%s has no file to upload", rid)
            return False
        try:
            info = ffmpeg.probe(video_path)
        except Exception as e:
            log.error("Video #%s is not a usable video file: %s", rid, e)
            self.history.update_video(rid, status="failed", error=f"invalid video file: {e}")
            return False
        if not info.get("has_video"):
            log.error("Video #%s has no video stream", rid)
            self.history.update_video(rid, status="failed", error="rendered video has no video stream")
            return False
        if not info.get("has_audio"):
            log.error("Video #%s has no audio stream", rid)
            self.history.update_video(rid, status="failed", error="rendered video has no audio stream")
            return False
        return True

    def upload_record(self, rid: int, result: Result | None = None) -> str:
        rec = self.history.get(rid)
        if not rec:
            log.error("Video #%s has no file to upload", rid)
            return "missing"
        if rec.get("youtube_id") or rec.get("status") in ("uploaded", "scheduled"):
            log.warning("Video #%s already has a YouTube upload; refusing to create a duplicate", rid)
            return "already-uploaded"
        if not self._pre_upload_video_check(rid, rec):
            return "missing"
        if rec.get("approval_status") != "approved" or not rec.get("approved_at"):
            log.warning("Video #%s has not been explicitly approved; refusing to upload", rid)
            return "approval-required"
        if self.quota_left() <= 0:
            log.warning("Daily upload limit (%d) reached — video #%d queued for tomorrow", self.s.daily_upload_limit, rid)
            self.history.update_video(rid, status="queued")
            if result:
                result.status = "queued"
            notify.send(self.s, "queued", title=rec["title"], detail="daily upload limit reached")
            return "queued"
        folder = Path(rec["folder"])
        meta = json.loads((folder / "metadata.json").read_text()) if (folder / "metadata.json").exists() else {}
        publish = youtube.next_publish_slot(self.s, self.history.scheduled_times())
        body = youtube.build_body(self.s, rec["title"], rec["description"] or "",
                                  json.loads(rec["tags"] or "[]"), meta.get("category_id", "27"),
                                  meta.get("language", self.s.language), publish)
        try:
            resp = youtube.upload(self.s, Path(rec["video_path"]), body)
        except youtube.QuotaExceeded:
            log.warning("YouTube refused the upload (quota or upload limit) — video #%d queued until midnight Pacific",
                        rid)
            self._refused_on = quota_day_start()
            self.history.update_video(rid, status="queued")
            if result:
                result.status = "queued"
            notify.send(self.s, "queued", title=rec["title"], detail="YouTube's upload limit reached")
            return "queued"
        except youtube.NotAuthorized:
            raise
        except Exception as e:
            log.error("Upload of #%d failed: %s", rid, e)
            self.history.update_video(rid, status="failed", error=str(e)[:500])
            if result:
                result.status, result.error = "upload-failed", str(e)
            notify.send(self.s, "failed", title=rec["title"], detail=f"upload failed: {redact(e)}")
            return "failed"
        vid = resp.get("id")
        status = "scheduled" if publish else "uploaded"
        publish_iso = youtube.to_rfc3339(publish) if publish else None
        fields = dict(status=status, youtube_id=vid, uploaded_at=now_iso(), publish_at=publish_iso, error=None)
        # Preserve the rendered MP4 when KEEP_VIDEOS is true; only delete when explicitly disabled.
        if not self.s.keep_videos:
            Path(rec["video_path"]).unlink(missing_ok=True)
            fields["video_path"] = None
        else:
            # Verify the MP4 still exists and is valid after YouTube upload
            verify_mp4(Path(rec["video_path"]), "post-upload ")
        self.history.update_video(rid, **fields)
        when = f", goes public {publish.strftime('%a %d %b %H:%M %Z')}" if publish else ""
        log.info("%s: https://youtube.com/shorts/%s%s", status.capitalize(), vid, when)
        notify.send(self.s, status, title=rec["title"], url=f"https://youtube.com/shorts/{vid}",
                    detail=f"public {publish.strftime('%a %d %b %H:%M %Z')}" if publish else "")
        if result:
            result.status, result.youtube_id, result.publish_at = status, vid, publish_iso
        return status

    # ------------------------------------------------------------------ scheduled (non-interactive) upload
    def upload_scheduled(self, rid: int, publish_at: datetime, result: Result | None = None,
                         slot: int | None = None, run_date: str | None = None) -> str:
        """Upload video ``rid`` as a private YouTube video scheduled to go public at ``publish_at``.

        This is the dedicated non-interactive publishing path: no ``PUBLISH`` prompt, no
        public upload. ``privacyStatus`` is ``private`` and ``publishAt`` is a future
        timestamp for the assigned IST slot. Quality approval must already have happened
        (the caller runs the quality gate first).

        Returns one of: ``scheduled``, ``queued``, ``already-uploaded``, ``missing``, ``failed``.
        """
        from . import youtube as YT

        rec = self.history.get(rid)
        if not rec:
            log.error("Video #%s has no file to upload", rid)
            return "missing"
        if rec.get("youtube_id") or rec.get("status") in ("uploaded", "scheduled"):
            log.warning("Video #%s already has a YouTube upload; refusing to create a duplicate", rid)
            return "already-uploaded"
        if not self._pre_upload_video_check(rid, rec):
            return "missing"
        if self.quota_left() <= 0:
            log.warning("Daily upload limit (%d) reached — video #%d not scheduled",
                        self.s.daily_upload_limit, rid)
            self.history.update_video(rid, status="queued")
            if result:
                result.status = "queued"
            notify.send(self.s, "queued", title=rec["title"], detail="daily upload limit reached")
            return "queued"

        # Cross-runner idempotency: without a successful search, do not upload because
        # another runner may already have scheduled this slot. New videos carry a tag
        # marker; older videos still carry the old description line — both are
        # recognised so nothing is ever uploaded twice.
        if slot is not None and run_date is not None:
            yt = YT.service(self.s, interactive=False)
            tag_marker = f"curiosistick-slot-{slot}-{run_date}"
            old_marker = f"CurioStick Short slot {slot} {run_date}"
            found = YT.find_existing_video(yt, tag_marker) or YT.find_existing_video(yt, old_marker)
            if found:
                log.warning("Slot %s on %s already has YouTube video %s; not re-uploading",
                            slot, run_date, found)
                self.history.update_video(
                    rid, status="scheduled", youtube_id=found,
                    uploaded_at=now_iso(), publish_at=YT.to_rfc3339(publish_at))
                if result:
                    result.status, result.youtube_id, result.publish_at = (
                        "scheduled", found, YT.to_rfc3339(publish_at))
                return "already-uploaded"

        folder = Path(rec["folder"])
        meta = json.loads((folder / "metadata.json").read_text()) if (folder / "metadata.json").exists() else {}
        description = rec["description"] or ""
        # The slot line was removed from public descriptions; duplicate detection
        # now runs on history.db plus the tag marker below (old description markers
        # are still recognised above).
        tags = json.loads(rec["tags"] or "[]")
        if slot is not None and run_date is not None:
            marker_tag = f"curiosistick-slot-{slot}-{run_date}"
            tags = [t for t in tags if t != marker_tag] + [marker_tag]
        body = YT.build_body(self.s, rec["title"], description,
                             tags, meta.get("category_id", "27"),
                             meta.get("language", self.s.language), publish_at)
        try:
            resp = YT.upload(self.s, Path(rec["video_path"]), body)
        except YT.QuotaExceeded:
            log.warning("YouTube refused the upload (quota/upload limit) — video #%d queued until midnight Pacific", rid)
            self._refused_on = quota_day_start()
            self.history.update_video(rid, status="queued")
            if result:
                result.status = "queued"
            notify.send(self.s, "queued", title=rec["title"], detail="YouTube's upload limit reached")
            return "queued"
        except YT.NotAuthorized:
            raise
        except Exception as e:
            log.error("Scheduled upload of #%d failed: %s", rid, e)
            self.history.update_video(rid, status="failed", error=str(e)[:500])
            if result:
                result.status, result.error = "upload-failed", str(e)
            notify.send(self.s, "failed", title=rec["title"], detail=f"scheduled upload failed: {redact(e)}")
            return "failed"

        vid = resp.get("id")
        # Custom thumbnail once the video has finished processing (Shorts requirement).
        try:
            from .thumbnail import set_thumbnail
            thumb = Path(rec["folder"]) / "thumbnail.jpg" if rec.get("folder") else None
            if thumb and thumb.exists():
                set_thumbnail(self.s, vid, thumb)
        except Exception as e:  # pragma: no cover - thumbnail must never fail an upload
            log.warning("Thumbnail set skipped: %s", redact(e))
        publish_iso = YT.to_rfc3339(publish_at)
        fields = dict(status="scheduled", youtube_id=vid, uploaded_at=now_iso(), publish_at=publish_iso)
        # Preserve the rendered MP4 when KEEP_VIDEOS is true; only delete when explicitly disabled.
        if not self.s.keep_videos:
            Path(rec["video_path"]).unlink(missing_ok=True)
            fields["video_path"] = None
        else:
            # Verify the MP4 still exists and is valid after YouTube upload
            verify_mp4(Path(rec["video_path"]), "post-upload ")
        self.history.update_video(rid, **fields)
        log.info("Scheduled: https://youtube.com/shorts/%s, public %s", vid,
                 publish_at.strftime("%a %d %b %H:%M %Z"))
        notify.send(self.s, "scheduled", title=rec["title"],
                    url=f"https://youtube.com/shorts/{vid}",
                    detail=f"public {publish_at.strftime('%a %d %b %H:%M %Z')}")
        if result:
            result.status, result.youtube_id, result.publish_at = "scheduled", vid, publish_iso
        return "scheduled"

    def flush_queue(self, include_rendered: bool = False) -> int:
        statuses = ("queued", "rendered") if include_rendered else ("queued",)
        done = 0
        for rec in self.history.pending_uploads(statuses):
            if self.quota_left() <= 0:
                break
            if self.upload_record(rec["id"]) in ("uploaded", "scheduled"):
                done += 1
        return done

    def delete(self, rid: int) -> bool:
        """Remove a video from the library and delete its folder (never touches YouTube)."""
        rec = self.history.get(rid)
        if not rec:
            return False
        folder = Path(rec["folder"]) if rec.get("folder") else None
        if folder and folder.is_dir() and folder.resolve().is_relative_to(self.s.out_path.resolve()):
            shutil.rmtree(folder, ignore_errors=True)
        self.history.delete_video(rid)
        return True

    # ------------------------------------------------------------------ autopilot
    def autopilot(self, *, count: int | None = None, once: bool = False, upload: bool | None = None,
                  topic: str | None = None, source: str | None = None) -> int:
        s = self.s
        upload = s.upload if upload is None else upload
        produced, batch, empty_batches = 0, 0, 0
        mode = "upload" if upload else "no-upload"
        _ = self._llm_or_none()  # fail fast on real LLM problems; fall back to offline scripts otherwise
        log.info("Autopilot started (%s, batch %d, workers %d%s)", mode, s.batch_size, s.workers,
                 f", target {count}" if count else "")
        try:
            while True:
                batch += 1
                if s.learn_from_stats and time.time() - self._stats_synced > 12 * 3600:
                    analytics.sync_stats(s, self.history)
                    self._stats_synced = time.time()
                if upload:
                    self.flush_queue()
                    if self.quota_left() <= 0 and self.history.pending_uploads():
                        wait = seconds_until_quota_reset()
                        log.info("Upload limit reached and videos are queued; sleeping %.1fh until quota resets",
                                 wait / 3600)
                        time.sleep(wait)
                        continue
                n = s.batch_size if count is None else min(s.batch_size, count - produced)
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(s.workers, n)) as ex:
                    futs = [ex.submit(self.make, topic, source=source, upload=upload) for _ in range(n)]
                    results = [f.result() for f in futs]
                ok = sum(r.ok for r in results)
                produced += ok
                log.info("Batch %d: %d/%d succeeded (total %d)", batch, ok, n, produced)
                empty_batches = empty_batches + 1 if ok == 0 else 0
                if once or (count is not None and produced >= count):
                    break
                if empty_batches >= 3:
                    log.error("Three batches in a row produced nothing — stopping. Check the log above.")
                    break
                if s.batch_delay:
                    log.info("Next batch in %ds", s.batch_delay)
                    time.sleep(s.batch_delay)
        except KeyboardInterrupt:
            log.info("Stopped by user.")
        return produced
