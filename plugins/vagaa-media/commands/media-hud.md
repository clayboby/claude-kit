---
name: media-hud
description: Control the vagaa-media CLI + Desktop status HUD (off|mini|ribbon|drawer|auto|show|desktop|install)
disable-model-invocation: true
---

# vagaa-media Status HUD

Use the plugin's local `vagaa-hud` helper (zero-network hot path, no extra polling inside the model loop) to inspect or toggle the real-time media status HUD.

1. Map `$ARGUMENTS` directly to `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud"`:
   - `off` / `mini` / `ribbon` / `drawer` → switch HUD mode (`off` clears the statusLine to 0 lines).
   - `auto on` / `auto off` → toggle Auto-Reveal (hide HUD automatically when idle).
   - `theme dark` / `theme light` → toggle companion darkroom vs. silver-halide light theme.
   - `show` (or empty `$ARGUMENTS`) → print the Quiet Cinema terminal drawer snapshot.
   - `desktop` → tell the user how to launch the local `127.0.0.1` floating HUD (`"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" desktop --open`), or check `status`.
   - `install` / `uninstall` → run dry-run first and show the proposed `statusLine` diff before applying with `--apply`.
   - `modui` → dump validated Sema `MOD_UI` 8-element JSON trees (`terminal` / `desktop`).
2. Keep the reply concise (≤ 6 lines) and never print credentials or raw tokens.
3. For zero-token instant toggles outside the conversation, remind the user they can also run `vagaa-hud off|mini|ribbon|drawer` directly in any terminal.
