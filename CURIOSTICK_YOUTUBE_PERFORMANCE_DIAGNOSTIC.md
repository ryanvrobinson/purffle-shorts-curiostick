# CurioStick YouTube Performance Diagnostic

Channel: CurioStickFacts (@curiostickfacts) — UCjN3WfiKnTPclyaJPGTIpug
Report window: Asia/Kolkata (IST). Data collected 2026-12-24 ~12:47 IST.
Repo: ryanvrobinson/purffle-shorts-curiostick, branch main, C:\Users\Robinson\CurioStick-Local
Analyzer edited: purffle_shorts/analytics.py (+ tests/test_analytics_import.py). No generation, upload, or workflow code was changed. Nothing was committed or pushed.

## 1. Executive summary

Shorts viewership collapsed around 2026-12-13/14 IST: Dec 1-13 videos earned 891-1,166 views each (41-98 views/day); Dec 14-24 videos earned 0-26 (0.0-3.4 views/day) — roughly a 100x drop in views per day. The channel is small (17 subscribers), and the collapse coincides with Dec 13-14 changes (Slot 2 long-form-to-Shorts revert, new caption preset, new slot cron times, automation restructure); correlation is not causation.

Publishing is also unhealthy: 36 of the 60 most recent workflow runs failed or are incomplete (missed slots, a Kokoro/torch generation error, Instagram recovery errors); several slots produced no upload.

Engagement and retention data are unavailable: the token holds youtube.upload + youtube.readonly but lacks yt-analytics.readonly. Data API snapshot values are real and current.

## 2. Analyzer status and repairs

Entry point: purffle_shorts/analytics.py (`purffle-shorts stats` → sync_stats; `plan` → insights). sync_stats calls videos().list(part="statistics") and writes views/likes/comments to the videos table; analytics_metrics stores engagement metrics.

Why data was missing: LEARN_FROM_STATS defaults false with no YOUTUBE_API_KEY locally, slot workflows never invoke sync_stats, no Studio CSV export exists in the repo, and no YouTube Analytics API client existed — so 0 of 53 uploaded videos have views, analytics_metrics has 0 rows, and no channel-by-day/traffic/retention data was ever collected.

Fix (analytics.py only; 7 tests pass, ruff clean): analytics_service(settings) builds a youtubeAnalytics v2 client reusing youtube.get_credentials and token.json with extra_scopes=[youtube.readonly, yt-analytics.readonly]; channel_daily_report, channel_traffic_sources, video_report, audience_retention wrap reports().query; per-video results persist via the existing history.set_analytics_metrics (no schema change). At runtime it raises youtube.NotAuthorized with a re-auth hint (scope requires interactive `purffle-shorts auth`, out of scope here).

Required scopes: Data API read = youtube.readonly (held). Analytics = yt-analytics.readonly (NOT held). Upload = youtube.upload (held).

## 3. Data coverage and limits

Metric | Source | Status
--- | --- | ---
Channel ID, title, subscriber count | Data API channels.list(mine=true) | OK — UCjN3WfiKnTPclyaJPGTIpug = CurioStickFacts, 17 subscribers
Latest 50 uploads (ID, title, publishedAt) | Data API playlistItems.list(uploads) | OK — 50 videos, one page
Video details: snippet, contentDetails, statistics, status, processingDetails | Data API videos.list (all 50 IDs, one call) | OK — all public, processingState=succeeded, no failures
Last-48h view counts | Data API videos.list snapshot | OK — labeled snapshot, not analytics
Channel by day (last 90 days): views, engagedViews, averageViewDuration, averageViewPercentage, likes, comments, shares, subscribersGained | YouTube Analytics reports().query | UNAVAILABLE — token lacks yt-analytics.readonly
Analytics by video (same metrics) | YouTube Analytics | UNAVAILABLE — same scope; plus per-video calls would exceed the 30-call budget
Channel traffic sources (latest 28 vs previous 28 days) | YouTube Analytics | UNAVAILABLE — same scope
Per-video traffic sources + audience retention (5 worst, 3 best of latest 20 Shorts) | YouTube Analytics | UNAVAILABLE — same scope
"Shown in feed" / "chose to view" | YouTube Studio CSV | UNAVAILABLE — no Studio CSV export in repo; never estimated

"Shown in feed" and "chose to view" are marked unavailable per instructions. Missing recent analytics days are never read as zero; they are reported as no-data-yet.

API calls used: channels.list 1, playlistItems.list 1, videos.list 1 (all 50 IDs in one call), YouTube Analytics 0 HTTP (blocked client-side by missing scope, 0 quota consumed). gh calls: 4 (run list ×1, run view --log-failed ×3).

## 4. 28-day vs 28-day comparison

Analytics API data is unavailable (scope), so no channel-level 28/28-day comparison exists. Proxy from Data API snapshots: early cohort (Dec 1-13): 8 of 50 videos, 891-1,166 views, 41-98 views/day. Late cohort (Dec 14-24): 42 of 50 videos, 0-26 views, ~1-3 views/day. Views-per-day (views ÷ days since publish, the fair cross-age metric) still falls ~100x; the Nov (2.7) vs Dec (3.5) monthly median looks flat only because it mixes both cohorts — within Dec the step-down at Dec 14 is visible day by day (last strong: Dec 13 14:00, 915 views/~83 vpd; first weak: Dec 14 09:00, 26 views).

## 5. Underperforming videos (latest 20 Shorts)

Flags: views <10 / <50 / <100, low like rate vs channel median (1.13%), low views-per-day vs channel median (3.4). "% viewed" cannot be assessed (Analytics API unavailable).

Published IST | Duration | Views | Like rate | Flags | Title
--- | --- | --- | --- | --- | ---
2026-12-24 09:00 | 40s | 0 | - | views<10 | The Tiny Glass Beads That Fell After Chicxulub #shorts
2026-12-22 19:00 | 27s | 3 | low | views<10, low_like_rate | Fire Rainbows: The Ice Clouds That Burn #shorts
2026-12-22 14:00 | 39s | 1 | - | views<10 | The Tiny Glass Layer That Ended the Dinosaurs #shorts
2026-12-22 09:00 | 36s | 5 | low | views<10, low_like_rate | The Cosmic Pull Nobody Can Explain #shorts
2026-12-21 09:00 | 35s | 11 | low | views<50, low_like_rate | The Tiny Layer That Marked the End #shorts
2026-12-19 19:00 | 28s | 2 | low | views<10, low_like_rate, low_views_per_day | The Brinicle: The Icy Finger of Death #shorts
2026-12-19 14:00 | 31s | 3 | low | views<10, low_like_rate, low_views_per_day | The South Atlantic's Two-Billion-Year Impact Scar #shorts
2026-12-19 09:00 | 36s | 6 | low | views<10, low_like_rate | Ice Worms That Live on Frozen Methane #shorts
2026-12-18 19:00 | 29s | 2 | low | views<10, low_like_rate, low_views_per_day | Nobody Can Agree What Built These Mystery Mounds PART-2#shorts #facts #space #science
2026-12-18 14:00 | 24s | 4 | low | views<10, low_like_rate, low_views_per_day | The "Fire Rainbow" Isn't a Rainbow at Al #shorts #facts #marinemystery
2026-12-18 09:00 | 31s | 13 | - | views<50 | Why This Underwater Lake Is Called the Jacuzzi of Death #shorts #facts
2026-12-17 19:00 | 36s | 20 | views<50 | The Cosmic Bullseye in Germany #shorts
2026-12-16 19:00 | 29s | 3 | - | views<10, low_views_per_day | The Eye of the Sahara Is Not a Crater #shorts
2026-12-16 14:00 | 30s | 7 | - | views<10, low_views_per_day | The Deep-Sea Lake That Kills Anything That Touches It #shorts
2026-12-16 09:00 | 33s | 12 | - | views<50 | The Giant Crater That Built a Mining City #shorts
2026-12-15 19:00 | 33s | 4 | low | views<10, low_like_rate, low_views_per_day | Nobody Touched These Rocks... Yet They Moved Across the Desert #Geolog…
2026-12-15 14:00 | 32s | 2 | low | views<10, low_like_rate, low_views_per_day | The Deep-Sea Crab That Never Turns Its Back On Danger… #DeepSea #Oce…
2026-12-15 09:00 | 30s | 17 | low | views<50, low_like_rate | The Dying Star That Disappears Every Year… #Astronomy
2026-12-14 19:00 | 31s | 26 | - | views<50 | Why Does This Cloud Stretch 600 Miles? #shorts
2026-12-14 14:00 | 37s | 16 | - | views<50 | Why Does This Moon Never Stop Erupting? #shorts

All 20 are under 50 views; 17 are under 10 (Dec 24 09:00 has 0 views at 3.8 hours old — a snapshot, not final). Durations (24-40s) and slot times match the successful cohort.

Successful vs unsuccessful: strong examples — "This German Town Sits Inside an Asteroid Crater ☄️ #shorts" (Dec 13 09:00, 1,099 views, 98.5 vpd), "Why Is This Town Inside a Crater? … #shorts" (Dec 13 14:00, 915 views), "Earth's Scar From a Cosmic Tsunami #shorts" (Dec 3, 1,166 views). Same niches, duration, and slots; roughly 40-100x more views. Publish date, not topic or length, is the differentiator.

## 6. Decline timeline

- Dec 1-13: healthy cohort, 891-1,166 views per video (41-98 views/day).
- Dec 13 — commits 141952e (Slot 2 reverted long-form→Shorts, format change) and 8990d77 (Slot 2 cron moved to 14:00 IST).
- Dec 14 09:00 IST: first weak video (26 views) — drop already visible.
- Dec 14 13:10 IST — commit bde600c: new highlight caption preset (Anton 96 static lower-third), Agnes thumbnails, new slot crons (09:00/14:00/19:00 IST), automation restructured (auth→render→QC→scheduled upload).
- Dec 15-24: views 0-26 per video; several slots failed outright (§7).
- Dec 18 — commit c2e8377: pipeline.py cut by 181 lines ("scope upgrade/engine…").

The decline began abruptly between Dec 13 14:00 IST (915 views) and Dec 14 09:00 IST (26 views) — sudden, not gradual — and hit the crater/geology niche hardest (nearly the only topic published); no topic escaped.

## 7. Publishing / technical findings

gh run list (60 runs): 36 failed/incomplete. Logs opened for the 3 most recent failures across slots 1-3:

| Run | Date (IST) | Slot | Failure classification | Evidence |
|-----|------------|------|------------------------|----------|
| 51528170291 | Dec 24 | 1 | reporting delay / missed slot | "Slot 1 publish time 2026-12-24T09:00:00+05:30 is in the past; missed slot, not publishing late" — job started 06:38 UTC (12:08 IST), after the 09:00 IST slot; no video generated, no upload |
| 51333265356 | Dec 23 | 2 | generation + missed slot | AttributeError: module 'torch.jit' has no attribute 'script' (Kokoro/torch incompatibility at generation); then missed-slot exit |
| 51125371612 | Dec 22 | 3 | generation + Instagram recovery | Same torch.jit error; "Instagram Reels recovery failed … No persisted Instagram container or source MP4 exists" |

Additional DB evidence (data/history.db slot_uploads): Dec 17 slots 1-2 recorded "missed"; Dec 16-18 slot 3 Instagram status "failed". Slots 1-2 never catch up late ("never publish into the past"), so a missed slot = a missing upload.

Classification of problems found: generation (torch/Kokoro crash), scheduling (runner starts hours after cron → missed slots → no upload), reporting delay (48h-old videos correctly show 0-3 views in the snapshot), low distribution (views collapsed even when uploads succeeded). No upload rejections, no processing failures, no privacy/visibility violations: all 50 fetched videos are public with processingState=succeeded.

The "Attention Engine" (topic intelligence, Script Doctor, hook, story, visuals, captions, CTA, editing, feedback) is not a literal repo component — no such symbol exists. What the slot workflow invokes:

- .github/workflows/curiostick-slot-*.yml → `python -m purffle_shorts daily --slot N --date D --publish` (cli.py:566 → SlotAutomation, automation.py:506 run_slot).
- run_slot → studio.make(upload=False) (automation.py:765) → Studio.make (pipeline.py:486): topic via history.claim_idea (topics.py pick_topic), script with Script Doctor review (script.py: score/review/breakdown, validate_opening_hook), voice/TTS, render, captions/overlays (overlays.py), end CTA (config end_cta).
- Quality gate (automation.py:817), then upload_scheduled (pipeline.py:933 → youtube.upload, youtube.py:295) as private video with future publishAt for the IST slot.
- Feedback: analytics.insights (analytics.py:169) only when LEARN_FROM_STATS — off locally; research context (data/research/latest.json) is logged but advisory.

The pipeline pieces resembling an "Attention Engine" run on every slot run, but nothing by that name exists, and its outputs are not enforced.

## 8. Ranked hypotheses

Hypothesis 1 — Distribution / publishing failure (failed and missed slots). Evidence for: 36/60 runs failed; Dec 17 slots 1-2 missed; Dec 22-24 all failing; several slots produced zero uploads. Against: views collapsed while uploads still succeeded (Dec 14-21 videos are public). Confidence: medium.

Hypothesis 2 — Hook / swipe-away collapse. For: abrupt cliff shape; low recent like rates. Against: no retention data available. Confidence: low. Data needed: audience retention curves.

Hypothesis 3 — Topic saturation / repetition. Evidence for: duplicate title "The South Atlantic's Two-Billion-Year Impact Scar #shorts" published twice. Against: the strongest videos are the same topics. Confidence: low-medium.

Hypothesis 4 — Visual/production quality (new caption preset and Agnes thumbnails, Dec 13-14). For: timing overlaps the cliff (bde600c, overlays.py). Against: no comparative engagement data. Confidence: low.

Hypothesis 5 — Upload / visibility problem. Against: all 50 videos public, processing succeeded, no rejections. Confidence: high (rejected as primary cause).

Hypothesis 6 — Reporting delay only. For: hours-old videos correctly show 0-3 views. Against: does not explain the cliff for days-old videos. Confidence: high (real but minor).

Hypothesis 7 — Shadowban / suppression / penalty. No direct evidence; not claimed.

## 9. Recommended actions

1. Re-authorize YouTube (`purffle-shorts auth`) so the token gains yt-analytics.readonly, then run the repaired analyzer (analytics.channel_daily_report / video_report / audience_retention) to get retention and traffic-source data — this is the single most decision-critical missing evidence.
2. Fix the failing slot pipeline: pin the torch/Kokoro versions (torch.jit.script AttributeError), and fix the runner start delay so jobs complete before their IST slot (slots 1-2 never catch up late, so every missed slot is a missing upload).
3. De-duplicate topics: enforce history.topic_used before scheduling; the duplicate "South Atlantic" upload should not be repeated.
4. Test the Dec 13-14 changes as a group: revert the new caption preset/thumbnail path on one slot for a few days and compare views-per-day against the cohort (A/B, not a channel-wide change).
5. Do not interpret the 0-3 view counts on hours-old videos as failure — they are a snapshot; re-check at 48-72h.
6. Do not change upload/visibility logic: nothing there is broken.

## 10. What NOT to change

- Generation, rendering, upload, scheduling, publishing code or workflows (out of scope for this task and currently not the proven cause of the view cliff).
- OAuth scopes or credentials beyond the one needed re-auth for yt-analytics.readonly.
- AI Brain Studio, OpenMontage, LumReels — not involved.
- Re-uploading or editing existing video metadata (forbidden; also would not address distribution).

## 11. Missing evidence and next steps

- YouTube Analytics (engagedViews, averageViewDuration, averageViewPercentage, shares, subscribersGained, traffic sources, audience retention, "shown in feed"/"chose to view") — blocked by missing scope; re-auth then re-run the analyzer.
- Per-video analytics for the 5 worst and 3 best Shorts — requires the scope plus ~11 more API calls (within the 30-call budget once unblocked).
- Full slot success/failure timeline aligned to publish dates, to test hypothesis 1 precisely.
- Retention curves at 0-30s for strong vs weak videos, to test hypotheses 2 and 4.

Files created/edited: purffle_shorts/analytics.py (added YouTube Analytics API v2 client), tests/test_analytics_import.py (7 mocked tests), scripts/curiostick_diagnostic.py (collection), scripts/curiostick_analyze.py (analysis), raw JSON cached under data/cache/, this report. Nothing committed or pushed.
