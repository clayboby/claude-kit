---
name: music-and-sfx
description: MUST load BEFORE making BGM, SFX/ambience, vocal songs/covers (YuE2), beat cuts, or loudness mix (music_submit, beat_grid, beat_cut, video_audio_level). 触发：配乐、BGM、音效、写歌、唱出来、翻唱、卡点、混音。旁白(tts)或写代码不加载。
verified_against: media-mcp 0.9.75 (2026-12-19)
shared_facts: ../_shared/cluster-facts.md
shared_facts_sha256: 55298ca902924da9b94d954aad5bcb7abb922b07be838a0dd51fdf323cdbd460
when_to_use: 背景音乐、音效、有人声歌曲/翻唱、节拍卡点或混音拉平时加载；人声旁白(tts)或写代码不加载。
---
# Music, Songs, SFX & Mixing (YuE2 + ACE-Step + Stable Audio 3, GB10 Nodes)
Facts (limits, error codes): `../_shared/cluster-facts.md`. Spoken narration (`tts`) & alignment belong to `media-production`; multi-shot assembly belongs to `storyboard-longform`. Provenance: `../_shared/provenance.md`.

## 0. Engine Hard Routing (decide first)
- **Anything sung** (new song with lyrics/vocals → `music_submit(mode="song")`; re-singing an existing song → `mode="cover"`): ALWAYS YuE2 (§5). ACE never makes vocal songs.
- **Instrumental BGM / background cue** (no vocals): ACE-Step `preset="bgm-draft"` → `preset="bgm-final"` (§1). NEVER pass `lyrics`, `instrumental=false`, or vocal words to `bgm-*` (rejected with `invalid_argument`).
- **Sound effect / ambience (音效):** Stable Audio 3 `preset="sfx"` (§2).
- Respect the brief's exact sound boundaries (no unrequested score or forced silence); verify audio directly, never from an image score.

## 1. Instrumental BGM (ACE-Step)
- `music_submit(prompt=<style/instrument/mood tags>, preset="bgm-draft", seconds=30, seed=<int>, bpm=<int>, key="A minor")` → `job_wait(job_id, timeout_s=55)` until `done` → `music_fetch(job_id)` → deliver `asset_id` (`as-…`) + exact `url` and stop (do not re-fetch or inspect locally).
- Lottery on `bgm-draft` (`seeds=[...]`, ≤ 8), then re-submit the winning **same prompt + seed + bpm + key** on `preset="bgm-final"` (60–300 s, FLAC). Never lottery on `bgm-final`.

## 2. SFX & Ambience (Stable Audio 3)
- `music_submit(prompt=<sound description, not music>, preset="sfx", seconds=4, seed=<int>)` (1–60 s, FLAC; no `lyrics`/`bpm`/`key`). Multi-seed lottery is fine; sample-exact loops require editor cross-fade.

## 3. Multi-Shot Loudness & Mixing (`video_audio_level`)
- H3 multi-shot clips have 10–28 dB cut jumps and ~50 ms gaps. Finish with `video_audio_level(source=<run_id|asset>)` (`target_lufs=-20`, 0.15 s `edge_fade_s`, no bed by default).
- Mix ONE full-film score via `music=<asset>` (`music_db=-14`, trimmed with 0.3 s in / 1.5 s out, never looped — do not prompt music per director segment).
- Optional room tone: generate neutral `sfx` (30–60 s, "constant, no events") and pass `ambience=<asset>` at `bed_db=-6` or lower; avoid `bed_from_shot` (spreads bad shot-1 texture). Reports `cut_holes` and `mix_true_peak_dbtp` (≤ −2 dBTP).
- Subtitle burn-in and delivery loudness mastering (−14 LUFS / −1.5 dBTP) are **not exposed as MCP tools** — hand over clips and text honestly.

## 4. Queueing & Beat-Synced Cuts
- Music models run on GB10 nodes only (`music_status` shows `queue_position`). Cloud preset `fun-music` is paid/unkeyed (no lottery, never retry `backend_rejected`).
- `beat_grid(audio=<asset|job|url>, bpm_hint?, fps=24, beats_per_shot=[1,2,4,8])` gives BPM, beat times, `cut_frames`, and nearest H3 `17n+5` frame counts (make music first, then video).
- `beat_cut(clips=[...], audio, beats_per_shot=[4], plan_only=true)` previews shot plan and `seconds` vs `music_seconds` (cannot exceed music); then run ONCE with `plan_only=false` (identical calls within 1 h replay).

## 5. Songs & Covers (YuE2-3B)
- No voice cloning or vocal separation ("in X's voice" is unsupported); covers re-sing the melody in a new style.
| call | when | key parameters |
|---|---|---|
| `music_submit(mode="song", prompt=<style line>, lyrics=<[Verse]/[Chorus]...>, seed=<int>)` | new vocal song | `prompt` one line (language, genre, vocal, tempo, instruments); `lyrics` REQUIRED in `[Verse]`/`[Chorus]`/`[Bridge]`/`[Outro]` blocks (no `instrumental`/`bpm`/`key`); `quant="int8"|"bf16"`, `cot="full"|"melody"|"off"`; omit `seconds` unless asked (capped by token `max_seconds`) |
| `vagaa-upload` / `asset_upload` | user's audio file | `vagaa-media >= 0.5.6`: `vagaa-upload`; no CLI: `asset_upload(url=...)` or small-file `asset_upload(data_base64=..., filename=...)` (mp3/wav/m4a/flac ≤30 MiB, ≤240 s) → `as-…` |
| `music_submit(mode="cover", source=<asset_id>, prompt=<style line>, lyrics=<blocks>)` | re-sing existing song | `cot="melody"|"full"`, `denoise=true` for phone recordings; match original syllable rhythm |
- Wait with `job_wait(job_id, timeout_s=55)` → deliver `asset_id` + `music_fetch(job_id)` FLAC URL (−14 LUFS normalised; `asset_get` has `params.loudness`/`abc`/`source_asset_id`; let the user judge vocal accuracy by ear).
