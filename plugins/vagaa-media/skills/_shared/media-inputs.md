# Media Inputs, Delivery Links & Idempotency

Read when passing assets across tools, renewing links, tagging/hiding, or retrying with `idempotency_key`.

| Tool / purpose | Accepted input & delivery contract |
|---|---|
| `image_review`, `video_review`, `reverse_prompt` | `source`: `as-…`, `job_id`, or allowlisted URL (never `job_id=` or unsigned `asset_url`) |
| `video_submit` image | Local T2V rejects `image_url`; use `first_frame` (`draft`/`fast`) or `director_run` `fl2v` |
| `director_run` media | `first_frame`/`last_frame` (`fl2v`), `ref_images`/`ref_audios` (`r2v`), `source_video` (`v2v`); `ref_videos` unsupported |
| `storyboard_plan_update` → `storyboard_direct` | `ref_image_url` (`as-…` avoids expiry); no `ref_audio_url` |
| `director_pack_import` | `pack_asset` (`as-…`) or allowlisted `pack_url` |
| `asset_upload` (`assets.upload`) | `data_base64` or allowlisted `url` → private `as-…` (image ≤ 20 MiB; audio ≤ 30 MiB / 240 s; deduplicates with `deduplicated: true`) |
| Browser link vs stable | Deliver `*_fetch`'s temporary `url` (or `asset_get(asset_id, presign=true)` → `presigned_url`, ~1 h). Keep `asset_id`/`job_id`/`asset_url` (needs auth). Re-fetch to renew |

- Tagging: `asset_tag(asset_id, add=[...], remove=[...])` (NOT `tags=`). Hiding: `asset_set_in_library(asset_id, in_library=false)`.
- `idempotency_key`: replays identical args (`idempotent_replay: true`), rejects changed args (`idempotency_conflict`). Star/collect keepers (drafts expire in 7 d).
