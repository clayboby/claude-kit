# Director Character Table, `storyboard_direct`, Gates & Packs

Load when using `director_run` `characters` (`@alias`), `ref_images`/`ref_audios`, `storyboard_direct`, `director_accept`, or `director_pack_*`.

## 1. Character table (`director_run`)
```
director_run(
  characters={"小明": {"image": "as-…", "voice": "as-…"}, "阿花": "as-…"}, language="Chinese",
  segments=[{"prompt": "@小明 hands @阿花 a lantern.\n小明: 来,刚烤好的!\n旁白: 夜市刚刚醒来。", "seconds": 5}]
)
```
- `@alias` → `<Picture N>` and attaches that character's image/voice to THAT segment (`r2v`; spoken lines drop `@`).
- `alias: 台词` → `<Picture N> says in the voice of <Audio M>: <d>[Chinese] 台词</d>`; `旁白: …` / `Narrator: …` → off-screen VO with closed lips. Cannot combine with `first_frame`/`last_frame`/`source_video`.
- Explicit `ref_images` (≤ 9) / `ref_audios` (≤ 3) belong on each segment and are cited as `<Picture N>` / `<Audio N>`.

## 2. Hard budgets & limits
- VRAM ceiling: `frames × width × height ≤ 851 × 1344 × 768`. Mandarin dialogue: ≤ 26 chars / 5 s segment. Prefer 1 visible change per continued segment.
- Seconds (0.2–15 s, ≤ 24 segments) snap UP to `17k+5` frames (5 s → 124). `v2v` uses source length (≤ 362 frames / ~15 s).

## 3. Compiling plans, seam gate & packs
- `storyboard_direct(plan_id, seed=..., refine=..., review="gate")` compiles `storyboard_plan` (`ref_image_url` = `as-…`/job/URL, never `asset_url`) into ONE director run → `director_status` / `director_fetch`.
- `director_accept(run_id)` checks joins (fails if jump > 3× median diff) and returns `retry.seed` to redraw whole run.
- Packs: `director_pack_export(run_id)` (zip), `director_pack_import(pack_url|pack_asset)` (`pack_id`), `director_pack_run(pack_id, seed=..., refine=...)`.
