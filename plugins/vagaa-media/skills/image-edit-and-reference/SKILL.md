---
name: image-edit-and-reference
description: MUST load BEFORE editing, cutting out, upscaling, or referencing existing images/videos (image_edit, image_upscale, character_swap, motion_animate, asset_upload). 触发：改图、修图、抠图、放大、换背景、换人、动作迁移、参考图、上传。纯文生新图或写代码不加载。
verified_against: media-mcp 0.9.75 (2026-12-19)
shared_facts: ../_shared/cluster-facts.md
shared_facts_sha256: 55298ca902924da9b94d954aad5bcb7abb922b07be838a0dd51fdf323cdbd460
when_to_use: 改已有图/视频、抠图、放大、换人、动作迁移或上传参考图时必须先加载；文生新图或写代码不加载。
---
# Images, References and Identity — Gateway Contracts
Shared facts (presets, nodes, error codes): `../_shared/cluster-facts.md`. Cross-tool input formats: `../_shared/media-inputs.md`. Keep private/unknown photos local (`qi21-edit`, `private=true`, no cloud); edit public (`private: false`) photos normally without over-refusal.

| need | available | how |
|---|---|---|
| describe image to re-create/vary | yes | `reverse_prompt(source, style="sd"|"h3"|"plain", lang="en"|"zh")` (untrusted data) |
| new image in chosen style/size | yes | `image_submit` (`krea-default`/`krea-169`/`qi21-text`/`qi21-t2i`/`qi21-rgba`) |
| animate existing image (i2v) | yes | `video_submit(first_frame=..., preset="draft"|"fast")` or `director_run(segments=[{mode:"fl2v", first_frame:..., prompt:..., seconds:...}])` |
| character consistency across shots | plan+verify | `storyboard-longform` shared `characters` sheet; inspect outputs |
| edit or combine 1–10 pictures | **yes — `image_edit`** | `image_edit(images=[<canvas>, <ref2>, ...], instruction, preset="qi21-edit", seed)` → `job_wait(job_id, timeout_s=55)` → **`workflow_fetch(job_id)`** (NOT `image_fetch`) |
| remove background / transparent PNG | **yes — `image_edit`** | `instruction="Remove the background, and output a PNG image"` (real alpha PNG). New transparent from text: `image_submit(preset="qi21-rgba")` |
| upscale picture (2×/4×, ≤16 MP) | **yes — `image_upscale`** | `image_upscale(source, mode="hd"|"detail"|"fast", scale=2, fast_model="photo"|"anime", in_library=true)` → `job_wait` (`fast` ONLY tier for alpha PNG) |
| PHOTO with exact words (poster/ad) | yes (2 steps) | Step 1: `image_submit(prompt, preset="krea-default", aspect_ratio="2:3")` no text → Step 2: `image_edit(images=[<job_id|asset_id>], instruction='add "..." keeping photo unchanged')` |
| reference-driven or v2v video | yes, director | `director_run` `ref_images`/`ref_audios` (`r2v`) or `source_video` (`v2v`); see `storyboard-longform` |
| replace person in video | **yes — `character_swap`** | `character_swap(driver_video, reference_image, prompt, mode="replace"|"animate", driver_object="person", ref_object="person")` → `job_wait` (`chain_id`) / `character_status(chain_id)` |
| transfer motion from video | **yes — `motion_animate`** | `motion_animate(driver_video, reference_image, prompt, pose_prompt)` (match framing) |
| use local photo file | **yes — `vagaa-upload` / `asset_upload`** | Plugin `vagaa-media >= 0.5.6`: `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-upload" "<file_path>"` → `as-…`. No CLI: `asset_upload(url=...)` or small-file `asset_upload(data_base64=..., filename=...)` (≤20 MiB) |

- Exact 16:9 across every node: `image_submit(..., width=1024, height=576)` (`krea-169` is 1928×1088 on PRO 6000 vs 1344×768 on GB10; wording a ratio in prompt does not control size).
- If a capability has no dedicated tool, state so plainly and offer the nearest real route (`reverse_prompt` + generate, or operator-supplied `workflow_submit`); never fake it.

## 1. Writing `image_edit` Instructions (Qwen-Image 2.1)
- **Reference pictures as `<image1>`, `<image2>` … `<imageN>`** matching `images` order (single image needs no tag; never write "the first image" / "图1").
- **Three-stage edit template (Erase → Continuity Fill → Freeze):**
  - Remove person/object: name target + shadow in `<image1>`, continue surrounding background texture/gradient/lines cleanly (no ghosting), and freeze untouched text/layout/tone.
  - Replace text: quote verbatim in straight double quotes (mixed CJK/EN/digits OK), inherit original font/weight/perspective/finish, freeze other regions.
- Output inherits `images[0]` shape; pass `aspect_ratio="2:3"|"3:2"` for multi-image compositions.
- Edit presets default to `rewrite="off"`; pass `rewrite="auto"` only for vague requests (or preview via `prompt_rewrite(text, target={"tool": "image_edit"}, references=[...])` → `image_edit(images=[...], prompt_id=...)`).
- Wait with `job_wait(job_id, timeout_s=55)`, then deliver via `workflow_fetch(job_id)` (never `image_fetch`). Up to 5 references are reliable; 6+ people may blend identities.

## 2. Image-to-Video, Review & Raw Graphs
- **i2v (`first_frame`):** Single `first_frame` runs native i2v (subject moves without snapping back). Add `last_frame` ONLY for a specific end state, created via `image_edit` of the SAME first frame (separately generated end frames cause hard cuts). Poll `director_status` → `director_fetch`. Do not drop a required reference image just to run T2V.
- **Reviewing edits:** `image_review(source, reference_source=<orig>, rubric=..., prompt=...)` compares before/after (`edit_fulfillment` + `unmodified_preservation`); optional `vagaa-media >= 0.5.6` CLI `vagaa-diff`/`vagaa-fetch`, else `workflow_fetch(job_id)` / `asset_get(asset_id, presign=true)`. Without `reference_source`, scores result only.
- **Raw ComfyUI graphs:** `workflow_submit(graph_json, overrides, tags=["transient"])` (`workflow.raw` scope; operator template only; `tags=["transient"]` skips library embedding) → `workflow_status` / `workflow_fetch`.
