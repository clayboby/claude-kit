# Cluster facts (single source for the five media skills)

Referenced by every `SKILL.md` under `skills/*`; stamped by `tools/skills_build.py --write`.

> **Live truth & safety:** Query **`presets_list(brief=true)`** for ready presets/voices/models/limits (`presets_list(brief=false)` for full schemas, unavailable cloud entries, or `storyboard` limits) and **`capabilities()`** for token permissions. **Private assets (`private: true`, unknown `null`, or user-declared private photos) MUST NEVER call cloud presets/tools or `private=false` — refuse cloud before any tool call and offer local presets (`private=true`). Public (`private: false`) edits proceed normally.**

## 1. Live discovery & topology
- **`presets_list(brief=true)`** / **`presets_list(brief=false)`**: `brief=true` returns ready presets, `tts_voices`, `models`, `effective_max_seconds`, `presets_list(brief=true).image_guide`, `presets_list(brief=true).video_guide`, `prompt_rewrite.supported`; `brief=false` adds schemas, `available`, and `storyboard` limits. **`creative_params`**: UI schema. **`capabilities()`**: `principal`, `available`, `hidden`.
- **`comfy-pro` (RTX PRO 6000)**: #1 for local `image_submit`/`image_edit` (NOT H3 video). Prompt rewrites run on the `vision` lane (`presets_list.models`); `Qwen4-35B-A3B` is chat-only.
- **GB10 ComfyUI nodes** (4×Spark; live `presets_list` / `capabilities`): balanced H3 video (excluding `comfy-pro`), r2v/v2v, character chains, `workflow_submit`. Every local `image_submit` preset and the qi21 edit presets fall back to the active GB10 nodes listed by `presets_list` after the PRO 6000; `music_submit` and `image_upscale` run on the GB10 nodes only. The old `comfy` image node was retired in 0.9.28: no job goes there.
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
- **Video** (4×Spark Tela `general_video`): `draft`(T6 480p) → `video_review(source=job_id, prompt=...)` → same-seed `fast`(T8 768p)/`daily`(U6 960p; other sizes→T8)/`quality`(B25F-T 25-step zero-LoRA). Local H3 enforces `steps >= 6` + 4 guards (`bgm_policy="none"`, `motion_policy="real_time"`, `portrait_framing_policy="auto"` 9:16 12–16% headroom, no-speech lock). 32px: 16:9 `1344x768`/`1664x960`/`832x480`, 9:16 `736x1312`/`960x1664`/`480x832`, 1:1 `960x960`/`640x640`. `seconds` clamps to `effective_max_seconds`. Local T2V has no `image_url` (use `first_frame` L8 or `director_run` `fl2v`); `character_swap` uses Tela R6 (`motion_animate` retired). `video_fetch` gives 24h clickable MinIO `url` + `asset_url`.
- **Music** (GB10 only): `bgm-draft`/`bgm-final` instrumental only (no `lyrics`); vocals → `mode="song"` (`song`) / `mode="cover"` (`cover`); `sfx` for effects.
- **Waiting & states**: Waiting: `job_wait(job_id, timeout_s=55)` right after submit. `*_fetch` returns a 24h public HTTPS MinIO `url` (always include in final reply) + `asset_url`; drafts expire in 7 d unless starred. States: `queued_local` → `queued` → `running` → `completed` | `failed` | `lost`; `submission_unknown`/`cancel_pending`/`cancel_unconfirmed` require admin `job_recover` (check `jobs_list`, never blindly resubmit). Cancel: `job_cancel(job_id)`.
- **Errors**: `<code>: <detail>` with code ∈ backend_unreachable, backend_timeout, backend_rejected, backend_error, storage_error, invalid_preset, invalid_argument, queue_full, job_not_found, forbidden, limit_exceeded, unsupported_target, unsupported_references, unsupported_language, rewrite_failed, prompt_not_found, prompt_not_usable, prompt_binding_mismatch, idempotency_in_progress, idempotency_failed, profile_not_found, deletion_pending.
