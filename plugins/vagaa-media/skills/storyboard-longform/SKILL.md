---
name: storyboard-longform
description: MUST load BEFORE multi-shot/long video (>15s)—plan & confirm new briefs via storyboard_plan, or render/resume approved plan_id/run_id. 触发：分镜、镜头表、长视频、短片、宣传片、MV、剧本、开拍、续拍。单镜或写代码不加载。
verified_against: media-mcp 0.9.75 (2026-12-19)
shared_facts: ../_shared/cluster-facts.md
shared_facts_sha256: 55298ca902924da9b94d954aad5bcb7abb922b07be838a0dd51fdf323cdbd460
when_to_use: 多镜头短片、分镜规划确认、按镜修改或导演开拍/续拍时必须先加载；单镜或写代码不加载。
---
> **Plan & Confirm Before First Render:** For any new multi-shot / >15 s brief (or substantial script revision), call `storyboard_plan` and get user confirmation on the shot table, duration, cast, and set sheet BEFORE calling `storyboard_run`, `storyboard_direct`, or multi-segment `director_run`. Once a `plan_id` is approved (and unchanged)—or when resuming an existing `run_id`—proceed directly with that `plan_id` or `resume_run_id` without regenerating a new plan.

# Long Videos: Storyboard (`storyboard_*`) & Director (`director_run`)
Facts (limits, timings, error codes): `../_shared/cluster-facts.md`. Single-clip prompts: `video-prompting`. References/edits: `image-edit-and-reference`. Provenance: `../_shared/provenance.md`.
- **Duration limits:** Do not hand-chain `video_submit`. `director_run` checks token `max_seconds` (`capabilities().principal.limits`) against the TOTAL of all segments (scales down with `clamped_to` / `segments_clamped`), whereas `storyboard_run` checks it per shot.
- **Waiting:** Use `storyboard_wait(run_id)` (≤ 55 s/call, ≤ 3 waits/turn, never `sleep`); end with `run_id` + `eta_s` if still running.

## 1. Brief & Plan (`storyboard_plan`)
- For a planning-only brief, call `storyboard_plan` in this turn, verify multiple shots sum to the intended runtime, return the `plan_id` and shot table (action, seconds, total duration, cast, set), ask for user approval, and stop before rendering.
- Put 5 producer lines at the top of notes before technique: (1) one-line plot, (2) genre/tone, (3) viewer emotion start/middle/end, (4) references (noting verified constraints), (5) don'ts.
- `storyboard_plan(text, style?, characters?, target_seconds?, shot_seconds=5, language?)` → `plan_id`, `plan`, `shot_prompts`. Accepts prose/novel chapter (≤ 60k chars), shot script, ready JSON storyboard (skips LLM), or one-line brief + `target_seconds`.
- **Cast & Set sheet:** Pass `characters={name: {"appearance": ...}}` with identical names per shot. **Set sheet** (`style` is not a set): write location, surface, and light verbatim into EVERY shot in the same scene (e.g. "on the same warm light-oak tabletop beside the sunny kitchen window, soft morning light") — omitting the surface causes background drift across shots.
- Inspect `plan.shots[*]` and `shot_prompts` (0.6.0 does not route storyboard prompts through `prompt_rewrite`). Fit dialogue (~3 words/s, 1 s margin), set `transition: "continue"` only for true same-place continuation, save via `storyboard_plan_update(plan_id, plan)`, re-read with `storyboard_plan_get(plan_id)`. Report `未登记说话人` / `漏登记说话人` warnings plainly to the user.

## 2. Run, Review, Resume & Deliver
- `storyboard_run(plan_id, preset="fast", seed=<fixed>, continuity="fl2v"|"cut", review_threshold=3.5, max_retries=2)` → `run_id` (Tela `general_video` `T8`/`L8`/`R8`/`B25F-T` with 4 default guards; legacy `guide` retired). Poll `storyboard_wait(run_id)` (`storyboard_status(run_id)` one-shot). Use `cut` for montage; reserve `quality` (`B25F-T` zero-LoRA) for an approved `fast` plan.
- Review per-shot `review_overall`, `seam_ssim`, `below_threshold`, `notes`; fix weak shots with `storyboard_plan_update`, then resume via `storyboard_run(resume_run_id=<run>)` alone (reuses unchanged completed shots; at most one resume). On `submission_unknown` / `cancel_pending` / `cancel_unconfirmed`, resolve with admin `job_recover` before resuming. Stop a film with `job_cancel(job_id=<run-…>)` (read `cancelled`, never parse `error`). Per-shot inspection: `jobs_list(service="shot")`, `video_review(source=job_id)`, `asset_get(asset_id)`.
- Deliver: `storyboard_fetch(run_id)` → temporary `url`, per-shot clips, `asset_id` / `asset_url`, `report`. Trimming/reordering/subtitles have no MCP tool — hand over clips honestly.

## 3. Director Timeline (`director_run`)
- Renders a multi-segment plan in one job with 22-frame motion+audio continuity (`r2v`/`v2v` run on GB10 nodes only):
  `director_run(segments=[{"prompt": "...", "seconds": 5}, ...], style="...", width=832, height=480, seed=<int>, continuity=True, idempotency_key="<plan_id>")` → `director_status(run_id)` → `director_fetch(run_id)`.
- `style` is prefixed to every segment (keep weather/light/set-sheet inside each segment prompt — `style` is not a set). One timeline kind per plan: `t2v` may mix with `fl2v` OR `r2v`, never `fl2v`+`r2v`, and `v2v` (`source_video`) is always alone; `ref_videos` is unsupported. Single clips go through `video_submit` (`draft`/`fast`/`daily`/`quality`).
- **First-frame i2v:** A segment with only `first_frame` runs native i2v; add `last_frame` only for a target end state (made via `image_edit` of the same frame).
- **Character table / `storyboard_direct` / packs:** When using `characters` (`@alias`, `alias: 台词`, `旁白:`), `ref_images`/`ref_audios`, `storyboard_direct`, `director_accept`, or `director_pack_*`, **MUST read `../_shared/director-guide.md`** first.

## 4. Which Final to Make & Post Passes
- **Truly continuous shots (one action, one scene) must render their final at native size (`width=1344, height=768`, no `refine`)**: refine modes re-sample per segment and turn real seams into a 1-frame jump (`reference/c03-short-20260915`). Cut-style storyboards are not seams.
- **Which final to make** (pick by whether the shots are truly continuous; user overrides: 原生尺寸出 / 放大出 / 二采出):
  - Continuous single-scene seams → native `1344×768`, no `refine` (same-camera multi-character dialogue keeps continuity on; for cross-camera shot-reverse-shot, split into independent 5 s shots rather than forcing a hard cut inside one chained timeline).
  - Cut-style / separate-framing storyboard → `refine="upscale"` with `continuity=False` (leaving continuity pinned blended the cut at 5 s into a visible ghost).
  - Single segment → `refine="latent_upscale"` (fastest, matches draft) or `refine="upscale"` (sharper); showcase → 20-step native.
- Fast preview upscale: `video_upscale(source)` (SPAN 2×, joins untouched). Multi-shot loudness leveling/mixing: `video_audio_level(source=<run_id|asset>)` (full mixing & `music=`/`ambience=` rules in `music-and-sfx`).
