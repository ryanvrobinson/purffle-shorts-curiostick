"""Settings: every knob is an environment variable (usually set in .env) and most have a CLI flag.

Old variable names from PurffleShorts 1.x (SHORTS_RESOLUTION, SHORTS_FPS, SHORTS_MUSIC_VOLUME,
SHORTS_CAPTION_FONTSIZE, SHORTS_BATCH_SIZE, SHORTS_BATCH_DELAY, GOOGLE_CLIENT_SECRETS_FILE) still work.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields, replace
from pathlib import Path

DEFAULT_NICHES = [
    "Earth's strangest geological features",
    "Chicxulub and dinosaur extinction",
    "deep-ocean discoveries and mysteries",
    "geological anomalies and ancient landforms",
    "rare natural phenomena",
    "massive impacts and asteroid scars",
    "planetary mysteries and cosmic events",
]


def _env(name: str, default: str = "", *aliases: str) -> str:
    for key in (name, *aliases):
        val = os.getenv(key)
        if val is not None and val.strip() != "":
            return val.strip()
    return default


def _bool(val: str | bool) -> bool:
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in {"1", "true", "yes", "y", "on"}


def _list(val: str) -> list[str]:
    return [v.strip() for v in val.replace(";", ",").split(",") if v.strip()]


def _pronunciations(val: str) -> dict[str, str]:
    """Parse ``term=spoken form;term=...`` (semicolons only: replacement text may contain commas)."""
    out: dict[str, str] = {}
    for part in re.split(r"[;\n]+", val or ""):
        term, sep, spoken = part.partition("=")
        term, spoken = term.strip(), spoken.strip()
        if sep and term and spoken:
            out[term] = spoken
    return out


class ConfigError(ValueError):
    """A setting has a value that can't be used (reported once, before any work starts)."""


def _int(name: str, default: int, *aliases: str) -> int:
    raw = _env(name, str(default), *aliases)
    try:
        return int(float(raw))
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a whole number (default {default})") from None


def _float(name: str, default: float, *aliases: str) -> float:
    raw = _env(name, str(default), *aliases)
    try:
        return float(raw)
    except ValueError:
        raise ConfigError(f"{name}={raw!r} is not a number (default {default})") from None


# Aspect presets: 9:16 is a Short/Reel/TikTok, 16:9 a regular YouTube video, 1:1 and 4:5 feed posts.
ASPECTS = {"9:16": (1080, 1920), "16:9": (1920, 1080), "1:1": (1080, 1080), "4:5": (1080, 1350)}

# One duration contract for the CLI, Studio, MCP server, environment and quality gate.
MIN_TARGET_SECONDS = 15
MAX_TARGET_SECONDS = 170

# Hard duration contract for the 40-second Shorts format:
#   * hard maximum: 40 seconds for the rendered MP4 (measured with ffprobe, not estimated)
#   * preferred narration band: 90% of the requested target up to the 40s cap
#     (a 30s target -> 27-40s; a 40s target -> 36-40s). Under-minimum results
#     are advisory and never fail QC; nothing above the cap ever passes.
#   * narration: roughly 95-115 spoken words at ~2.6 words/second, end card inside 40s
SHORT_FORMAT_MAX_TARGET = 40          # targets at or below this use the strict window
SHORT_FORMAT_MIN_TARGET = 25          # below this, the general ±30% window applies
SHORT_FORMAT_MAX_SECONDS = 40.0       # hard maximum for the rendered MP4
SHORT_ENCODING_TOLERANCE = 0.0        # no tolerance added above the hard cap; QC cap == 40.0s
SHORT_NARRATION_WORDS = (95, 115)     # target spoken-word range for a 40s Short


def aspect_resolution(aspect: str) -> tuple[int, int] | None:
    return ASPECTS.get(aspect.strip().replace("x", ":").replace("/", ":"))


def clamp_target_seconds(value: int | float | str) -> int:
    """Clamp a requested video length to the supported range."""
    return max(MIN_TARGET_SECONDS, min(MAX_TARGET_SECONDS, int(float(value))))


def duration_window(target_seconds: int | float | str) -> tuple[int, int]:
    """Acceptable rendered duration for a target: the shared ±30% window, never impossible."""
    target = clamp_target_seconds(target_seconds)
    return (max(MIN_TARGET_SECONDS, int(target * 0.7)),
            min(MAX_TARGET_SECONDS, int(target * 1.3)))


def short_duration_bounds(target_seconds: int | float | str) -> tuple[float, float] | None:
    """Strict duration bounds for the 40-second Shorts format.

    Returns ``(min_seconds, max_seconds)`` when the target is a Short
    (``target <= SHORT_FORMAT_MAX_TARGET``), else ``None`` so the general
    ``duration_window`` applies. The hard maximum is the format cap
    (``SHORT_FORMAT_MAX_SECONDS`` plus ``SHORT_ENCODING_TOLERANCE`` = 40.0s)
    for *every* short target: a 30s target is capped at 40s, not at 30s. The
    preferred minimum is 90% of the requested target; nothing above the cap
    ever passes QC.
    """
    target = clamp_target_seconds(target_seconds)
    if SHORT_FORMAT_MIN_TARGET <= target <= SHORT_FORMAT_MAX_TARGET:
        return (target * 0.9,
                SHORT_FORMAT_MAX_SECONDS + SHORT_ENCODING_TOLERANCE)
    return None


def parse_resolution(value: str, default: tuple[int, int] = (1080, 1920)) -> tuple[int, int]:
    try:
        w, h = value.lower().replace(" ", "").split("x")
        w_i, h_i = int(w), int(h)
        # Even dimensions are required by yuv420p / libx264.
        return (w_i - w_i % 2, h_i - h_i % 2)
    except Exception:
        return default


@dataclass
class Settings:
    # --- content -------------------------------------------------------------------------
    niches: list[str] = field(default_factory=lambda: list(DEFAULT_NICHES))
    topic_sources: list[str] = field(default_factory=lambda: ["niche"])  # niche,trending,wikipedia,reddit,file
    topics_file: str = "topics.txt"
    trends_geo: str = "US"
    style: str = "auto"               # auto|facts|story|listicle|myth|quiz|motivational|news|explainer|dialogue|chat
    language: str = "en"
    target_seconds: int = 40
    channel_name: str = "PurffleStudios"
    audience: str = "curious general audience"
    rss_feeds: list[str] = field(default_factory=list)   # for TOPIC_SOURCES=rss
    also_languages: list[str] = field(default_factory=list)  # e.g. es,hi -> a translated copy of every video

    # --- LLM ------------------------------------------------------------------------------
    llm_provider: str = "auto"
    llm_model: str = ""
    llm_base_url: str = ""
    llm_api_key: str = ""
    llm_fallbacks: list[str] = field(default_factory=list)
    llm_temperature: float = 0.9
    anthropic_effort: str = ""        # low|medium|high|xhigh|max (blank = API default)
    gemini_api_key: str = ""          # GEMINI_API_KEY (or GOOGLE_API_KEY) — never logged
    llm_max_requests: int = 8         # HTTP attempts per video, retries included; 0 disables the cap
    script_review: str = "rewrite"    # off|score|rewrite — the Script Doctor's second pass
    script_quality_threshold: int = 50   # Script Doctor 2.0 acceptance target (0-100)
    learn_from_stats: bool = False    # show the LLM which of your videos got the most / fewest views
    research_verify: bool = False     # claim-based fact verification; off by default (Phase 2)
    verify_provider: str = ""         # provider used to verify claims; empty = no verification

    # --- voice ----------------------------------------------------------------------------
    tts_engine: str = "edge"          # edge|openai|elevenlabs|kokoro|coqui|system|silent
    tts_voice: str = ""               # blank = best default for the language; comma list = rotate
    tts_voice_b: str = ""             # second speaker (dialogue and chat formats); blank = automatic
    tts_rate: str = "+8%"             # edge-tts speaking rate
    tts_model: str = ""               # engine-specific model (e.g. gpt-4o-mini-tts, eleven_multilingual_v2)
    tts_instructions: str = "Energetic, curious storyteller voice for a YouTube Short. Natural pacing."
    tts_pronunciations: dict[str, str] = field(default_factory=dict)  # spoken text only; captions keep the term
    align: str = "auto"               # auto|none|faster-whisper|openai — word timing for engines without it

    # --- visuals --------------------------------------------------------------------------
    visual_sources: list[str] = field(default_factory=lambda: ["pexels", "pixabay"])
    visual_mode: str = "auto"          # auto|hybrid; hybrid alternates stock clips and AI stills
    hybrid_image_every: int = 2        # hybrid: every Nth scene is an AI image (min 2)
    media_dir: str = "media"
    image_model: str = "gpt-image-1"
    agnes_image_model: str = "agnes-image-2.5-flash"
    visual_style: str = "cinematic, dramatic lighting, highly detailed, vertical composition"
    prefer_4k: bool = False
    visual_choice: str = "stock-first"  # stock-first|ai-first|suitability|agnes-only

    # --- render ---------------------------------------------------------------------------
    resolution: tuple[int, int] = (1080, 1920)
    fps: int = 30
    video_encoder: str = "libx264"    # libx264|h264_videotoolbox|h264_nvenc|auto
    crf: int = 21
    preset: str = "veryfast"
    transition: str = "random"        # random|none|fade|slideup|...
    transition_seconds: float = 0.35
    color_grade: str = "vivid"        # none|vivid|cinematic|warm|cool|bw
    ken_burns: bool = True
    progress_bar: bool = True
    hook_overlay: bool = True
    watermark: str = ""               # blank = channel name; "none" = off
    end_cta: str = "Follow for more!"
    caption_style: str = "highlight"    # kinetic|bold|boxed|neon|clean|karaoke|minimal|highlight
    caption_position: str = "lower"  # upper|center|lower
    caption_exit: str = "auto"        # auto|none|dust|dissolve
    caption_exit_seconds: float = 0.18
    caption_reduced_effects: bool = False
    caption_font: str = ""
    caption_fontsize: int = 0         # 0 = auto
    caption_max_words: int = 6
    caption_uppercase: bool = True
    # --- premium caption design (see overlays.CaptionDesign; all optional, all backwards compatible) ---
    caption_font_family: str = ""     # inter|sans|... ; blank = follow the style (Anton for kinetic)
    caption_bold: bool = False        # draw with the bold face when the font family has one
    caption_scale: float = 1.0        # multiplies the caption font size
    caption_line_height: float = 1.18  # line box as a multiple of the font size
    caption_spacing: float = 0.01     # letter spacing as a fraction of the font size
    caption_align: str = "center"     # center|left|right
    caption_safe_margin: float = 0.08  # min. distance from the left/right/top/bottom edges
    caption_emphasis: str = "auto"    # auto|off|all — which words get the emphasis treatment
    caption_emphasis_max: int = 2     # at most this many emphasised words per caption
    caption_emphasis_color: str = ""  # blank = the style's active colour
    caption_contrast: str = "auto"    # auto|never|safe — charcoal scrim for readability over footage
    caption_transition_stagger: float = 0.35  # 0..1: how far the exit overlaps the next caption
    caption_italic: bool = False      # italic emphasis for the Lobster-style reference look
    outro_gif: str = "data/outros/curiostick-subscribe.gif"
    outro_seconds: float = 5.0
    music_dir: str = "music"
    music_file: str = "back.mp3"
    music_volume: float = 0.14
    music_ducking: bool = True
    loudness_lufs: float = -14.0

    # --- YouTube --------------------------------------------------------------------------
    upload: bool = False          # videos stay in review until explicitly uploaded
    privacy: str = "public"           # public|unlisted|private
    publish_times: list[str] = field(default_factory=list)  # e.g. 09:00,14:00,19:00 -> scheduled
    timezone: str = "Asia/Kolkata"
    daily_upload_limit: int = 6       # a pace; the API gives uploads their own bucket of 100 a day
    made_for_kids: bool = False
    synthetic_media: bool = True      # YouTube "altered or synthetic content" disclosure
    playlist_id: str = ""
    client_secrets: str = "credentials.json"
    token_file: str = "token.json"
    keep_videos: bool = False
    credit_footage: bool = True
    youtube_api_key: str = ""         # optional, only for reading view counts (learn_from_stats)
    notify_webhook: str = ""          # Discord / Slack / any URL: a message per rendered, uploaded or failed video

    # --- automation -----------------------------------------------------------------------
    batch_size: int = 1
    batch_delay: int = 60
    workers: int = 1
    output_dir: str = "output_videos"
    data_dir: str = "data"

    # --- API keys (read from the environment, never logged) --------------------------------
    openai_api_key: str = ""
    pexels_api_key: str = ""
    pixabay_api_key: str = ""
    elevenlabs_api_key: str = ""
    pollinations_api_key: str = ""
    agnes_api_key: str = ""
    # --- Cloudflare R2 (for Reels video hosting) ------------------------------------
    r2_endpoint: str = ""           # e.g. https://account.r2.cloudflarestorage.com
    r2_bucket: str = ""             # existing bucket name
    r2_access_key: str = ""         # R2 access key ID
    r2_secret_key: str = ""         # R2 secret access key

    offline: bool = False             # demo mode: no network LLM, generated visuals

    def __post_init__(self) -> None:
        if self.target_seconds:
            self.target_seconds = clamp_target_seconds(self.target_seconds)
        self.visual_mode = (self.visual_mode or "auto").strip().lower()
        if self.visual_mode not in {"auto", "hybrid"}:
            raise ConfigError(f"VISUAL_MODE={self.visual_mode!r}: choose auto or hybrid")
        self.hybrid_image_every = max(2, int(self.hybrid_image_every))

    @property
    def width(self) -> int:
        return self.resolution[0]

    @property
    def height(self) -> int:
        return self.resolution[1]

    @property
    def unit(self) -> int:
        """Reference size for text and overlays: the width of a 9:16 frame, capped on wide frames so a
        16:9 or square video gets captions sized to its height instead of its width."""
        return max(2, min(self.width, int(self.height * 0.75)))

    @property
    def vertical(self) -> bool:
        return self.height >= self.width

    @property
    def orientation(self) -> str:
        if self.height > self.width:
            return "portrait"
        return "landscape" if self.width > self.height else "square"

    @property
    def watermark_text(self) -> str:
        # Blank (or none/off) means no watermark: nothing is burned into the
        # rendered video. Only an explicitly set WATERMARK produces one.
        if not self.watermark or self.watermark.lower() in {"none", "off", "false", "0"}:
            return ""
        return self.watermark

    @property
    def out_path(self) -> Path:
        p = Path(self.output_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    @property
    def data_path(self) -> Path:
        p = Path(self.data_dir)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def with_overrides(self, **kw) -> Settings:
        valid = {f.name for f in fields(self)}
        return replace(self, **{k: v for k, v in kw.items() if k in valid and v is not None})

    @classmethod
    def from_env(cls) -> Settings:
        load_env()
        d = cls()
        aspect = _env("ASPECT")
        resolution = parse_resolution(_env("RESOLUTION", "1080x1920", "SHORTS_RESOLUTION"))
        if aspect:
            preset = aspect_resolution(aspect)
            if not preset:
                raise ConfigError(f"ASPECT={aspect!r}: choose one of {', '.join(ASPECTS)}")
            if not _env("RESOLUTION", "", "SHORTS_RESOLUTION"):
                resolution = preset
        s = cls(
            niches=_list(_env("NICHES")) or list(DEFAULT_NICHES),
            topic_sources=_list(_env("TOPIC_SOURCES", "niche")) or ["niche"],
            topics_file=_env("TOPICS_FILE", d.topics_file),
            trends_geo=_env("TRENDS_GEO", d.trends_geo),
            style=_env("SCRIPT_STYLE", d.style).lower(),
            language=_env("LANGUAGE", d.language).lower(),
            target_seconds=_int("TARGET_SECONDS", d.target_seconds),
            channel_name=_env("CHANNEL_NAME", d.channel_name),
            audience=_env("AUDIENCE", d.audience),
            rss_feeds=_list(_env("RSS_FEEDS")),
            also_languages=[v.lower() for v in _list(_env("ALSO_LANGUAGES"))],
            llm_provider=_env("LLM_PROVIDER", d.llm_provider).lower(),
            llm_model=_env(
                "LLM_MODEL", "", "NVIDIA_MODEL", "GEMINI_MODEL", "NVIDIA_NIM_MODEL", "GROQ_MODEL",
            ),
            llm_base_url=_env("LLM_BASE_URL"),
            llm_api_key=_env("LLM_API_KEY", "NVIDIA_NIM_API_KEY", "GROQ_API_KEY"),
            llm_fallbacks=[p.lower() for p in _list(_env("LLM_FALLBACKS"))],
            llm_temperature=_float("LLM_TEMPERATURE", d.llm_temperature),
            anthropic_effort=_env("ANTHROPIC_EFFORT").lower(),
            gemini_api_key=_env("GEMINI_API_KEY", "", "GOOGLE_API_KEY"),
            llm_max_requests=_int("LLM_MAX_REQUESTS", d.llm_max_requests),
            script_review=_env("SCRIPT_REVIEW", d.script_review).lower(),
            script_quality_threshold=_int("SCRIPT_QUALITY_THRESHOLD", d.script_quality_threshold),
            learn_from_stats=_bool(_env("LEARN_FROM_STATS", "false")),
            research_verify=_bool(_env("RESEARCH_VERIFY", "false")),
            verify_provider=_env("VERIFY_PROVIDER"),
            tts_engine=_env("TTS_ENGINE", d.tts_engine).lower(),
            tts_voice=_env("TTS_VOICE"),
            tts_voice_b=_env("TTS_VOICE_B"),
            tts_rate=_env("TTS_RATE", d.tts_rate),
            tts_model=_env("TTS_MODEL"),
            tts_instructions=_env("TTS_INSTRUCTIONS", d.tts_instructions),
            tts_pronunciations=_pronunciations(_env("TTS_PRONUNCIATIONS")),
            align=_env("ALIGN", d.align).lower(),
            visual_sources=[v.lower() for v in _list(_env("VISUAL_SOURCES", "pexels,pixabay"))],
            visual_mode=_env("VISUAL_MODE", d.visual_mode),
            hybrid_image_every=_int("HYBRID_IMAGE_EVERY", d.hybrid_image_every),
            media_dir=_env("MEDIA_DIR", d.media_dir),
            image_model=_env("IMAGE_MODEL", d.image_model),
            visual_style=_env("VISUAL_STYLE", d.visual_style),
            prefer_4k=_bool(_env("PREFER_4K", "false")),
            visual_choice=_env("VISUAL_CHOICE", d.visual_choice),
            resolution=resolution,
            fps=max(1, _int("FPS", d.fps, "SHORTS_FPS")),
            video_encoder=_env("VIDEO_ENCODER", d.video_encoder),
            crf=_int("CRF", d.crf),
            preset=_env("PRESET", d.preset),
            transition=_env("TRANSITION", d.transition).lower(),
            transition_seconds=max(0.0, _float("TRANSITION_SECONDS", d.transition_seconds)),
            color_grade=_env("COLOR_GRADE", d.color_grade).lower(),
            ken_burns=_bool(_env("KEN_BURNS", "true")),
            progress_bar=_bool(_env("PROGRESS_BAR", "true")),
            hook_overlay=_bool(_env("HOOK_OVERLAY", "true")),
            watermark=_env("WATERMARK"),
            end_cta=os.getenv("END_CTA", d.end_cta).strip(),  # set END_CTA= (empty) to disable
            caption_style=_env("CAPTION_STYLE", d.caption_style).lower(),
            caption_position=_env("CAPTION_POSITION", d.caption_position).lower(),
            caption_exit=_env("CAPTION_EXIT", d.caption_exit).lower(),
            caption_exit_seconds=max(0.0, min(0.5, _float("CAPTION_EXIT_SECONDS", d.caption_exit_seconds))),
            caption_reduced_effects=_bool(_env("CAPTION_REDUCED_EFFECTS", str(d.caption_reduced_effects))),
            caption_font=_env("CAPTION_FONT"),
            caption_fontsize=_int("CAPTION_FONTSIZE", 0, "SHORTS_CAPTION_FONTSIZE"),
            caption_max_words=max(1, _int("CAPTION_MAX_WORDS", d.caption_max_words)),
            caption_uppercase=_bool(_env("CAPTION_UPPERCASE", "true")),
            caption_font_family=_env("CAPTION_FONT_FAMILY").lower(),
            caption_bold=_bool(_env("CAPTION_BOLD", str(d.caption_bold))),
            caption_scale=max(0.4, min(2.5, _float("CAPTION_SCALE", d.caption_scale))),
            caption_line_height=max(0.9, min(2.0, _float("CAPTION_LINE_HEIGHT", d.caption_line_height))),
            caption_spacing=max(0.0, min(0.2, _float("CAPTION_SPACING", d.caption_spacing))),
            caption_align=_env("CAPTION_ALIGN", d.caption_align).lower(),
            caption_safe_margin=max(0.0, min(0.3, _float("CAPTION_SAFE_MARGIN", d.caption_safe_margin))),
            caption_emphasis=_env("CAPTION_EMPHASIS", d.caption_emphasis).lower(),
            caption_emphasis_max=max(0, _int("CAPTION_EMPHASIS_MAX", d.caption_emphasis_max)),
            caption_emphasis_color=_env("CAPTION_EMPHASIS_COLOR"),
            caption_contrast=_env("CAPTION_CONTRAST", d.caption_contrast).lower(),
            caption_transition_stagger=max(0.0, min(1.0, _float("CAPTION_TRANSITION_STAGGER",
                                                              d.caption_transition_stagger))),
            caption_italic=_bool(_env("CAPTION_ITALIC", str(d.caption_italic))),
            outro_gif=_env("OUTRO_GIF", d.outro_gif),
            outro_seconds=max(0.5, _float("OUTRO_SECONDS", d.outro_seconds)),
            music_dir=_env("MUSIC_DIR", d.music_dir),
            music_file=_env("MUSIC_FILE", d.music_file),
            music_volume=max(0.0, _float("MUSIC_VOLUME", d.music_volume, "SHORTS_MUSIC_VOLUME")),
            music_ducking=_bool(_env("MUSIC_DUCKING", "true")),
            loudness_lufs=_float("LOUDNESS_LUFS", d.loudness_lufs),
            upload=_bool(_env("UPLOAD", "false")),
            privacy=_env("YT_PRIVACY", d.privacy).lower(),
            publish_times=_list(_env("PUBLISH_TIMES")),
            timezone=_env("TIMEZONE", d.timezone),
            daily_upload_limit=_int("YT_DAILY_LIMIT", d.daily_upload_limit),
            made_for_kids=_bool(_env("MADE_FOR_KIDS", "false")),
            synthetic_media=_bool(_env("SYNTHETIC_MEDIA", "true")),
            playlist_id=_env("PLAYLIST_ID"),
            client_secrets=_env("GOOGLE_CLIENT_SECRETS_FILE", d.client_secrets),
            token_file=_env("YT_TOKEN_FILE", d.token_file),
            keep_videos=_bool(_env("KEEP_VIDEOS", "false")),
            credit_footage=_bool(_env("CREDIT_FOOTAGE", "true")),
            batch_size=max(1, _int("BATCH_SIZE", d.batch_size, "SHORTS_BATCH_SIZE")),
            batch_delay=max(0, _int("BATCH_DELAY", d.batch_delay, "SHORTS_BATCH_DELAY")),
            workers=max(1, _int("WORKERS", d.workers)),
            output_dir=_env("OUTPUT_DIR", d.output_dir),
            data_dir=_env("DATA_DIR", d.data_dir),
            openai_api_key=_env("OPENAI_API_KEY"),
            pexels_api_key=_env("PEXELS_API_KEY"),
            pixabay_api_key=_env("PIXABAY_API_KEY"),
            elevenlabs_api_key=_env("ELEVENLABS_API_KEY", "", "XI_API_KEY"),
            pollinations_api_key=_env("POLLINATIONS_API_KEY"),
            agnes_api_key=_env("AGNES_API_KEY"),
            r2_endpoint=_env("R2_ENDPOINT"),
            r2_bucket=_env("R2_BUCKET"),
            r2_access_key=_env("R2_ACCESS_KEY"),
            r2_secret_key=_env("R2_SECRET_KEY"),
            agnes_image_model=_env("AGNES_IMAGE_MODEL", d.agnes_image_model),
            youtube_api_key=_env("YOUTUBE_API_KEY"),
            notify_webhook=_env("NOTIFY_WEBHOOK"),
        )
        if s.script_review not in ("off", "score", "rewrite"):
            s.script_review = {"false": "off", "no": "off", "0": "off", "true": "rewrite"}.get(s.script_review, "rewrite")
        if not 0 <= s.script_quality_threshold <= 100:
            raise ConfigError("SCRIPT_QUALITY_THRESHOLD must be between 0 and 100")
        return s


def load_env(env_file: str | None = None) -> None:
    """Load .env (or a named profile file) without overriding variables already set in the shell."""
    try:
        from dotenv import find_dotenv, load_dotenv
    except ImportError:  # pragma: no cover - python-dotenv is a hard dependency
        return
    if env_file:
        load_dotenv(env_file, override=True)
        return
    # The .env in the folder you run from (or PURFFLE_HOME). Plain load_dotenv() searches upwards from the
    # package's own folder, which never reaches your folder once the package is installed with pip or uvx.
    path = find_dotenv(usecwd=True) or find_dotenv()
    if path:
        load_dotenv(path)
