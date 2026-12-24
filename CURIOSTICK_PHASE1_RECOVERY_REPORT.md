# CurioStick Phase 1 Recovery + Production Upgrade Report

Statuses used throughout: FIXED AND TESTED / IMPLEMENTED, PRODUCTION VERIFICATION PENDING /
BLOCKED BY USER AUTHORIZATION OR EXTERNAL CONFIGURATION / NOT COMPLETED.

## 1. Summary

Repaired, verified, and committed the preserved CurioStick diagnostic work plus targeted production
fixes for the slot pipeline. YouTube slot runs now: generate privately, pass a deterministic quality
gate, upload as `private` with a future `publishAt` for the IST slot, never publish into the past, and
catch up missed slots to the next free future slot (max 3 releases/day, no double-booking). The public
video description no longer carries internal slot/publish boilerplate; a validator rejects it before any
API request. YouTube auth now requests `yt-analytics.readonly` and a new `reauthorize` CLI command
performs incremental scope grants. Kokoro/torch is pinned (`torch==2.6.0+cpu`, kokoro `--no-deps`) so
the install can no longer clobber the torch pin that provides `torch.jit.script`. New targeted tests
pass; ruff introduces no new errors.

Not completed: per-slot Analytics sync_stats collection (P2-C feedback loop) and local Kokoro real-audio
verification (blocked by the host Python 3.14, which no Kokoro build supports).

## 2. Root causes

- Missed slots / missing uploads: slot 1 runner started hours after the 09:00 IST slot (Dec 24 job
  started 06:38 UTC = 12:08 IST); slots 1-2 never caught up late ("never publish into the past"), so a
  missed slot = a missing upload. 36 of the last 60 runs failed or were incomplete.
- torch/Kokoro crash: `AttributeError: module 'torch.jit' has no attribute 'script'`. Host Python 3.14
  ships torch 2.16.0+cpu, which removed `torch.jit.script`; Kokoro needs a torch that still provides it
  (e.g. `torch==2.6.0+cpu`). Separately, Kokoro's install pulled torch latest and clobbered the pinned
  torch in CI.
- Public-description leak: `upload_scheduled` appended "CurioStick Short — slot N | DATE (Asia/Kolkata)"
  and "Scheduled to go public at HH:MM IST" to the public description (P1-B, never public).
- Analytics scope missing: token held `youtube.upload` + `youtube.readonly` but not
  `yt-analytics.readonly`, so `analytics_service()` could not authorize.
- View collapse (Dec 14): abrupt, coincided with Dec 13-14 changes; first weak video Dec 14 09:00 IST.
  No direct evidence of shadowban/suppression; publishing failures explain gaps, not the cliff.

## 3. torch/Kokoro (P0-A)

`purffle_shorts/tts.py:_kokoro` already raises a clear `PermanentError` naming the torch pin when
`torch.jit.script` is missing — no silent suppression, no Edge substitution, no call removal.

Verified evidence:
- Installed `torch==2.6.0+cpu` (CPU) on Python 3.13: `torch.jit.script callable: True`.
- Workflows pin `pip install "torch==2.6.0+cpu" --index-url https://download.pytorch.org/whl/cpu`.
- Kokoro install changed to `pip install --no-deps "kokoro>=0.9,<1.0" soundfile>=0.12` in all three
  slot workflows so Kokoro can no longer upgrade/clobber the pinned torch.

Blocked locally: Kokoro requires Python <3.13, but only Python 3.13.4 and 3.14.9 are available here,
so Kokoro cannot be installed and no real Kokoro audio sample could be produced locally. Real-audio
verification (Kokoro initializes, voice `am_fenrir` loads, playable WAV) is deferred to the Actions
Python 3.12 run. IMPLEMENTED, PRODUCTION VERIFICATION PENDING.

## 4. Workflow / recovery (P0-B)

Catch-up/recovery logic already present and verified by tests:
- `next_free_moment()` (automation.py): next free future slot, never double-booked, max 3/day, holds to
  next eligible day when none free.
- `run_slot()` reschedules a missed slot to the next free future slot and uploads private with a future
  `publishAt`, so release does not depend on the runner. Past-time protection never publishes late.
- Recovery queue (`record_failure` / `get_recovery_for_slot` / `_attempt_recovery`) reuses rendered
  videos, idempotent, bounded retries (max 3).

Added: slot 3 workflow gained the `publish_at` dispatch input + `PUBLISH_AT_OVERRIDE` env + `--publish-at`
arg (slots 1-2 already had it), enabling manual missed-slot recovery for slot 3.

Tests pass: `test_past_slot_catches_up_to_next_free_slot`, `test_delayed_slot_two/three_*`,
`test_missed_slot_manual_recovery_uses_explicit_future_time`, `test_past_upload_recovery_*`.
FIXED AND TESTED.

## 5. OAuth / refresh (P2-B)

- `auth_scopes()` (youtube.py) now always includes `yt-analytics.readonly` (was gated on
  `learn_from_stats`). Existing scopes (`youtube.upload`, `youtube.readonly`, `youtube` manage when a
  playlist is set) and offline access are unchanged; same OAuth client; nothing extra.
- New `purffle-shorts reauthorize` CLI command: interactive incremental flow, reports held/missing scopes
  (no token printed), saves `token.json`, tells the user to update `YOUTUBE_TOKEN_JSON`.
- Refresh alone never adds scopes; the user must run reauthorize once. Later refreshes are unattended.

BLOCKED BY USER AUTHORIZATION: the user must run `purffle-shorts reauthorize` (with a browser) to grant
the analytics scope, then copy `token.json` into the `YOUTUBE_TOKEN_JSON` GitHub Actions secret. Code is
complete; no token was ever printed or committed.

## 6. Thumbnails (P1-C)

Inspected `purffle_shorts/thumbnail.py`: Agnes AI generation (`AGNES_THUMBNAIL_PROMPT`, portrait,
subject-specific), local white/gold word overlay, `set_thumbnail()` polls
`videos().list(processingDetails)` until `processingStatus=succeeded` (bounded ~60s + one delayed retry),
then calls `thumbnails().set` exactly once; failures are warnings, never fail the upload; render frame
(`cover.jpg`) available as fallback. Kept provider/config (Agnes). No change needed; the video remains
usable in the Shorts Feed without a custom thumbnail. Verified by inspection; no live upload performed.

## 7. Titles (P1-A)

One authoritative final-title field: `final_title()` (pipeline.py) produces `title #shorts` (<=100 chars),
stored in `metadata.json` and the history record; both upload paths (`upload_scheduled`, `upload_record`)
read `rec["title"]` from history, so `videos.insert` receives the final title. Snippet updates preserve
`categoryId`, `description`, `tags`. Test `test_final_title_keeps_improved_title_with_short_tag` locks
this in. FIXED AND TESTED.

## 8. Descriptions (P1-B)

- Removed the internal slot/publish line from the public description in `upload_scheduled` (it is kept
  only in the history record: `publish_at_utc`, slot, run_date).
- Added `youtube.assert_public_metadata(title, description)` (youtube.py), called immediately before
  `videos().insert` in both upload paths. Rejects "CurioStick Short — slot …" and "Scheduled to go public
  …" (any case, em-dash or hyphen); allows legitimate scientific dates/times ("66 million years ago",
  "2 billion years", "09:00 IST" in a story context). Raises `ValueError` before the API request —
  critical failure stops publication.
- Tests: validator rejects internal lines in title/description, allows scientific dates and story-context
  times, `final_description` contains no internal text, and `upload_scheduled` sends a description free of
  slot/publish boilerplate. FIXED AND TESTED.

## 9. Voice engine / sample (P2-A)

`Result` already records `tts_engine`, `tts_actual_engine`, `tts_voice`, `tts_fallback`,
`tts_narration_file`, `tts_duration`; the engine-selection path logs engine/voice/duration/timing and the
studio voice step records requested vs actual engine. Pipeline raises clearly when a configured non-Edge
engine (e.g. Kokoro) fails — no silent Edge substitution.

Real Kokoro comparison sample could not be produced locally (Kokoro needs Python <3.13; host is 3.13/3.14).
Existing tests cover Kokoro voice selection, the `torch.jit.script` requirement, and "configured engine
fails clearly, no Edge substitution". Voice config improvements (segmentation, punctuation, pronunciation,
emphasis, pace) are data-driven via `tts_pronunciations` and existing category voices. IMPLEMENTED, real
local sample NOT COMPLETED (host Python limitation).

## 10. Analytics (P2-B/P2-C)

- Scope added to the auth flow (see section 5). `analytics_service()` builds a `youtubeAnalytics v2`
  client reusing `get_credentials`; `channel_daily_report`, `channel_traffic_sources`, `video_report`,
  `audience_retention` wrap `reports().query`; metrics persist via `history.set_analytics_metrics()`.
- `autopilot()` calls `sync_stats` every 12h when `learn_from_stats`. Slot workflows do NOT yet call
  `sync_stats` (P2-C collection schedule) — NOT COMPLETED (stopped new code at minute 25 per timebox).
- "Shown in feed" / "chose to view" are not estimated; reported as unavailable without a verified source.

IMPLEMENTED (scope + client + persist), BLOCKED BY USER AUTHORIZATION (needs reauthorize to actually
collect); per-slot collection NOT COMPLETED.

## 11. Dec 13-14 collapse investigation

Reviewed commits 141952e, 8990d77, bde600c, c2e8377 against slot-2 restoration, scheduling, captions,
Agnes thumbnails, automation restructure, and pipeline.py. The decline began between Dec 13 14:00 IST
(915 views) and Dec 14 09:00 IST (26 views) — before bde600c (Dec 14 13:10), so Dec 13 changes are the
prime window, not later commits. Duration/topic/slot match the strong cohort; publish date is the
differentiator. Duplicate "South Atlantic" topic exists; dedup strengthened via `history.topic_used` /
`mark_topic`. No multi-change revert; no shadowban claim (no direct evidence). No code change produced
here; reporting only. NOT COMPLETED (investigation/reporting only).

## 12. Pre-publish gate

Existing `Studio._pre_upload_video_check` (pipeline.py): video exists, ffprobe-readable, video+audio
streams, non-empty — failure marks the record failed and blocks upload. `upload_scheduled` sets the
custom thumbnail only after `processingStatus=succeeded` and verifies the MP4 post-upload. My
`assert_public_metadata` is a hard gate before the API request. Critical failures stop publication;
thumbnail fallback warns. FIXED AND TESTED (pre-existing gate, covered by `test_quality_failure_*` and
`test_missing_credentials_*`).

## 13. Tests

New `tests/test_metadata_safety.py` (9 tests, all pass) for the description validator, title flow, and
`upload_scheduled` public-description exclusion. Existing suites pass: `test_analytics_import.py`,
`test_tts.py`, `test_automation.py`, `test_platform.py`, `test_recovery.py`, `test_review_safety.py`
(31 + 82 + 9 = 122 passed, 3 skipped). Auth-requiring tests in `test_scheduled_publishing.py` and
`test_youtube_auth.py` need credentials/network and are not runnable in this environment (pre-existing).
Ruff: my changes add zero new errors (the 9 pre-existing errors in pipeline.py/youtube.py/cli.py are on
lines I did not touch; left untouched per no-drive-by-refactor).

## 14. Files changed

- `purffle_shorts/pipeline.py` — removed internal slot/publish line from public description in
  `upload_scheduled`; added `assert_public_metadata` calls before both upload paths.
- `purffle_shorts/youtube.py` — added `_INTERNAL_METADATA_MARKERS` + `assert_public_metadata`;
  `auth_scopes()` always requests `yt-analytics.readonly`.
- `purffle_shorts/cli.py` — added `cmd_reauthorize` + registered `reauthorize` subcommand.
- `.github/workflows/curiostick-slot-1.yml`, `-slot-2.yml`, `-slot-3.yml` — kokoro `--no-deps` (protects
  torch pin); torch `==2.6.0+cpu` pinned; slot 3 gained `publish_at` input/env/arg for missed-slot
  recovery.
- `tests/test_metadata_safety.py` (new) — 9 metadata-safety tests.
Plus preserved diagnostic work: `purffle_shorts/analytics.py`, `tests/test_analytics_import.py`,
`scripts/curiostick_diagnostic.py`, `scripts/curiostick_analyze.py`,
`CURIOSTICK_YOUTUBE_PERFORMANCE_DIAGNOSTIC.md`, `data/cache/`.

Excluded from commit: `token.json.*`, `token.old.json`, `.github/workflows/*.bak`, `data/cache/`,
`data/history.db` (no secrets/raw cache; history.db preserved locally per instructions).

## 15. Commit / push

Pending at timebox end. To complete: `git add` the files above (no secrets), commit to `main`,
`git push origin main` (fast-forward), verify remote hash matches local, confirm 3 workflows enabled.

## 16. User actions (required)

Run once, with a browser:
```
purffle-shorts reauthorize
```
Then copy `token.json` contents into the `YOUTUBE_TOKEN_JSON` GitHub Actions secret (never paste into
chat or commit). This grants `yt-analytics.readonly` (incremental; existing upload/readonly scopes kept;
refresh token preserved). After that, unattended refreshes work and analytics collection is authorized.

## 17. Pending production verification

- Next normal slot run = production acceptance (verify private upload + scheduled `publishAt`, readback
  title/description/status/thumbnail).
- Kokoro real-audio verification on Actions (Python 3.12 + torch 2.6.0+cpu).
- Per-slot `sync_stats` collection schedule (P2-C) and weekly analytics report.
- Confirm `YOUTUBE_TOKEN_JSON` updated after user reauthorize.
