---
name: video-prompting
description: MUST load BEFORE writing, rewriting, A/B comparing, or diagnosing MiniMax-H3 video prompts (dialogue, screen text, audio_check, prompt_rewrite). 触发：视频提示词、画面文字、台词、运镜、换 seed、鬼影/黑边/爆音。直接出片或写代码不加载。
verified_against: media-mcp 0.9.71 (2026-12-18)
shared_facts: ../_shared/cluster-facts.md
shared_facts_sha256: c158c700baeffe0f0a10055125f2fbe371a9c1c4bed6138a6771479a1a70f015
when_to_use: 写/改视频提示词、排画面字与台词、A/B 对比或诊断坏片原因时加载；直接生成或写代码不加载。
---
# Writing Video Prompts for MiniMax-H3 (Single Clip)
This skill produces PROMPT TEXT or a `prompt_id`. It never generates by itself — stop after handing over the text/id; `media-production` owns submitting/reviewing/finals. Facts: `../_shared/cluster-facts.md`. Multi-shot planning/continuity: `storyboard-longform`. Provenance: `../_shared/provenance.md`.

## 1. H3 Prompt Grammar
```
integrated_multimodal_description: <one English paragraph: shot size + camera move, subject (age, clothes, expression), action beat by beat, setting, light, colour; cut = "the camera cuts to ...">
overall_soundscape: <1-4 sentences of requested diegetic sound, or N/A>
non_diegetic_music: <1-3 sentences of background score, or N/A>
```
- **Audio fidelity:** Respect the brief's exact sound list — no dialogue, no music, and complete silence are distinct constraints. Source music heard in-scene belongs in `integrated_multimodal_description`. In multi-segment `director_run` plans, set `non_diegetic_music: N/A` on every segment and mix ONE track afterwards with `video_audio_level(music=...)`.
- **Dialogue vs screen text:** Spoken lines go inside `<d>[Language] ...</d>` verbatim (no quotes, no translation), speaker outside: `(S1) The vendor says warmly: <d>[Chinese] 来,刚烤好的,趁热吃</d>`, `(S2) She whispers: <d>[English] Don't look back.</d>`. Off-screen VO: `<name> says in an off-screen voiceover: <d>[...] ...</d>` with visible lips closed. **English double quotes are ONLY for visible on-screen text** (`a neon sign reads "OPEN 24H"`) — quoted dialogue burns in as subtitles.
- **Control tags:** Base tags `<d>`, `<scenetrans>`, `<cutoff>`; reference mode adds `<Picture N>`, `<Audio N>`, `<Video N>`. Description in English; dialogue keeps its native language.

## 2. `prompt_rewrite` & `prompt_get`
- `video_submit(sound=, score=)` and `prompt_rewrite(sound=, score=)` share the same binding check — reuse a `prompt_id` only with matching sound/score settings (else prompt_binding_mismatch).
- Call shape: `prompt_rewrite(text=<brief>, target={"tool": "video_submit", "preset": "draft"}, mode="t2v", seconds=5, language_policy={"description_language": "en"}, protected_content={"dialogue": [...], "screen_text": [...]}, profile_version=None, on_failure="error", force=false)` (`profile_version="1.0.1"` adds a faithfulness judge for strict place/mood briefs).
- **Coverage (check `presets_list` → `prompt_rewrite.supported`):** T2V `draft` 5 s zh/en dialogue (and `image_submit`/`image_edit`). Other modes/presets/languages return `unsupported_target` / `unsupported_references` / `unsupported_language` — write those by hand with §1 and state so plainly.
- Deterministic first: valid H3 grammar returns `status: unchanged` (0 LLM calls); partial structure returns `partial_structure` unless `force=true`. Protected spans are checked verbatim (failure → `rewrite_failed`; `on_failure="raw"` → `fallback_raw`). Read `prompt_get(prompt_id)` for snapshot/jobs. Hand-written `rewrite="off"` submits create no `prompt_id`. Bound `draft` `prompt_id` reuses unchanged on `fast`/`daily`/`quality` (5 s).

## 3. Diagnosing Bad Clips (with `video_review`)
| symptom | usual cause | fix |
|---|---|---|
| dialogue burned in as subtitles | dialogue in quotes or word "subtitle" | move line into `<d>[Language] ...</d>`, remove quotes |
| wrong language spoken | wrong `[Language]` tag or translated line | match language tag and copy verbatim |
| character/clothes drift | vague subject description | one explicit subject sentence (age, build, clothes, colour) |
| action skipped or only at last second | two actions in one clause or only 1st beat written | write EVERY beat in playback order, one beat per sentence |
| closing beat blows up (grabs prop, loud thump, grin) | hand action in final continued segment | make the closing beat hand-free (posture, breath, eyes, faint closed-mouth smile; props untouched) |
| black bars left and right | seed-bound framing (`reference/c02-styles-20260915`) | keep the prompt, change the seed (negative wording has no effect) |
| audio clips at 0 dB / uneven shot volume | stacked loud sources in soundscape | limit to 1–2 quiet diegetic sources; inspect `video_review` `audio_check` (`mean_volume_db`/`max_volume_db`/clipping/drift) and finish with `video_audio_level` |
| ghosting / double edges on high-frequency motion textures | chaotic fine motion (waves/spray/rocks) + fast camera | lock/slow camera ("static tripod"/"slow smooth dolly"), broader swells/soft mist, test 2nd seed at `draft` |
| causal event breaks across cuts | `continuity=false` samples each cut independently | keep cause+effect in ONE segment, or use `fl2v` with `first_frame` + same-source `image_edit` `last_frame` |

## 4. A/B Testing & Handoff to `director_run`
- A/B honestly: same preset, `seconds`, and `seed`, reviewed against the SAME original brief via `video_review(source=job_id, prompt=<brief>)`.
- Multi-segment / media-driven prompts go to `director_run` (`storyboard-longform` §3; `../_shared/director-guide.md` for `@alias` character expansion): put medium/palette/lens once in `style` and describe only the new beat per continued segment; poll `director_status(run_id)` → `director_fetch(run_id)`.

## 5. Commercial Framing, 360° & V2V Hard Rules (Phase 2/3 Verified)
- **Vertical presenter / talking-head clips:** Explicitly lock quantitative framing ("medium waist-up shot on a static tripod, 10%–18% headroom above the head, product held below chin") — vague framing on tight portraits clips foreheads; check framing in `video_review` and re-seed if headroom is clipped.
- **360° product rotations (`fl2v`):** Never write `printed details` in positive prompts (triggers hallucinated back-face gibberish); explicitly lock clean blank/unprinted back surfaces unless exact surface copy is anchored.
- **Reference audio & V2V:** For general `ref_audios`, pass pure audio files (never pass a video container such as `.mp4`/`.mov`); for Real-to-2D V2V (`V4`), extract pure 32 kHz PCM `.wav` audio only (never `.mp4`/`.mp3`/`.flac`). For commercial multi-step sampling rules, keep effective sampling steps ≥ 6 (never rely on 4-step drafts for final delivery).
