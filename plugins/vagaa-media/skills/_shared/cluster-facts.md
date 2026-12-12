# Cluster facts (single source for the five media skills)

Referenced by every `SKILL.md` under `skills/*` as `../_shared/cluster-facts.md`; sha256 stamped via `python3 tools/skills_build.py --write`.

> **Live truth & safety:** Query **`presets_list(brief=true)`** for ready presets/voices/models/limits (`presets_list(brief=false)` for full schemas, unavailable cloud entries, or `storyboard` limits) and **`capabilities()`** for token permissions. **Private assets (`private: true`, unknown `null`, or user-declared private photos) MUST NEVER call cloud presets/tools or `private=false` — refuse cloud before any tool call and offer local presets (`private=true`). Public (`private: false`) edits proceed normally.**

## 1. Live discovery & topology
- **`presets_list(brief=true)`** / **`presets_list(brief=false)`**: `brief=true` returns ready presets, `tts_voices`, `models`, `effective_max_seconds`, `presets_list(brief=true).image_guide`, `prompt_rewrite.supported`; `brief=false` adds full schemas, per-entry `available` (no top-level `cloud` block), and `storyboard` limits. **`creative_params`** is the UI form schema (agents use `presets_list`). **`capabilities()`** lists `principal`, `available`, `hidden[{tool, code, why, needs_scope, how_to_get_it}]`.
- **`comfy-pro` (RTX PRO 6000)**: first choice for local `image_submit`, `image_edit`, local H3 `video_submit`, compatible Director / `video_upscale`. Shares GPU with `Qwen4-35B-A3B`, which rewrites the prompts of PRO 6000 jobs; other text/vision tasks use `presets_list.models`.
- **GB10 ComfyUI nodes** (active names/order from live `presets_list` / `capabilities`): Every local `image_submit` preset and the qi21 edit presets fall back to the active GB10 nodes listed by `presets_list` after the PRO 6000; `music_submit` and `image_upscale` run on the GB10 nodes only, plus r2v/v2v Director, character chains, `workflow_submit`. The old `comfy` image node was retired in 0.9.28: no job goes there.
- **TTS**: Qwen3-TTS on lane `lane-tts-rt` (local voices: `default`, `calm`, `news`, `story-female`, `story-male`, `energetic`; female: `default`, `calm`, `story-female`).
- **Embeddings**: `assets_search` semantic ranking shares the gate with `embed_batch_*`; falls back to keywords with `notes` when busy.

## 2. Image selection rules (`presets_list(brief=true).image_guide`)
**Two overrides come before the routes, for a NEW picture** (editing stays `image_edit`):
1. User names model ("Qwen"/千问 → `qi21-*`, `qi21-text` with words; "Krea" → `krea-*`).
2. User explicitly asks for fast/draft → `krea-fast` (unless exact words).

**Route first, first match wins:** a real-looking PHOTO that must carry exact words → **two steps**: `krea-default` (`aspect_ratio="2:3"`) without text, then `image_edit` (`qi21-edit`) adds quoted words; typography IS the picture → `qi21-text`; changing existing pictures → `image_edit` (`qi21-edit`, `qi21-edit-quality`, `qi21-turbo-edit`); many named elements/counts → `qi21-t2i` (`qi21-scene` wide 3:2 / non-photoreal grand fantasy); transparent PNG → `qi21-rgba`; everything else without exact text → `krea-*`. **Posters and covers are portrait 2:3** (`aspect_ratio="2:3"`).

| preset | role (live tiers in `presets_list`) |
|---|---|
| `krea-default` / `krea-169` | quality default without exact text; photo poster step 1 |
| `krea-fast` | only when explicitly asked for fast/draft |
| `qi21-text` / `qi21-t2i` / `qi21-scene` / `qi21-rgba` / `qi21-quality` | Qwen 2.1 routes + `qi21-t2i-fine`, `qi21-text-fine`, `qi21-scene-fine`, `qi21-turbo`, `qi21-turbo-text` |
| `qi21-edit` / `qi21-edit-quality` / `qi21-turbo-edit` | `image_edit` (1–10 refs; photo text step 2; cutout) |

- Every qi21 `image_submit` preset runs **cfg 1** (`negative_prompt` ignored). **Every qi21 `image_submit` preset but `qi21-rgba` rewrites by default** (`rewrite="off"` skips; `qi21-rgba` never rewrites). Read `sent_prompt`/`caller_prompt`/`rewrite_status`/`was_rewritten`.

## 3. Video, music, waiting & errors
- **Video**: `draft` → `video_review(source=job_id, prompt=...)` (with `audio_check`) → same-seed `fast`/`daily`/`quality` (no lottery on `quality`/cloud). `seconds` clamps to `effective_max_seconds` (`clamped_to`/`seconds_clamped`). Local T2V has no `image_url` (use `first_frame` or `director_run` `fl2v`). `director_run` `refine="latent_upscale"` keeps ratio (each side ≤ 1472, area ≤ 1344×768).
- **Music** (GB10 only): `bgm-draft`/`bgm-final` instrumental only (no `lyrics`); vocals → `mode="song"` (`song`) / `mode="cover"` (`cover`); `sfx` for effects.
- **Waiting & states**: Waiting: `job_wait(job_id, timeout_s=55)` right after submit. `*_fetch` returns temporary `url` (~1 h) and authenticated `asset_url`; drafts expire in 7 d unless starred. States: `queued_local` → `queued` → `running` → `completed` | `failed` | `lost`; `submission_unknown`/`cancel_pending`/`cancel_unconfirmed` require admin `job_recover` (check `jobs_list`, never blindly resubmit). Cancel via `job_cancel(job_id)` (read `cancelled`/`cancelling`/`stopped_now`).
- **Errors**: Standard errors are `<code>: <detail>` with code ∈ backend_unreachable, backend_timeout, backend_rejected (do not retry missing cloud key), backend_error, storage_error, invalid_preset, invalid_argument, queue_full, job_not_found, forbidden, limit_exceeded, unsupported_target, unsupported_references, unsupported_language, rewrite_failed, prompt_not_found, prompt_not_usable, prompt_binding_mismatch, idempotency_in_progress, idempotency_failed, profile_not_found, deletion_pending.
