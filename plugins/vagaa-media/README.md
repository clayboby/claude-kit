# vagaa-media

Claude Code plugin for a self-hosted **media gateway**: generate video, images, music, speech and
translations, keep every result in an asset library, gate them on a vision review, and assemble long
video through a storyboard pipeline.

The connection endpoint and token are `userConfig` values you fill in at install time. Packaged skills
include facts from their verified deployment; the token is `sensitive`, so Claude Code stores it in your OS keychain (or
`~/.claude/.credentials.json`) rather than in a settings file you might commit.

## Compatibility matrix

| | |
|---|---|
| Plugin version | **0.5.9** |
| Verified with Claude Code | **2.1.212** (`userConfig`, exec-form hooks, skill loading and production MCP calls with hyphen-preserving tool names; minimum supported version not established) |
| Verified against | 以 [`skills/EXPORTED-FROM`](skills/EXPORTED-FROM) 为准（各技能 front matter 的 `verified_against` 随导出同步） |
| Platforms | **macOS, Linux.** Windows only through WSL or Git Bash — the hooks are bash scripts |
| Runtime dependencies | `bash`, `curl`, `python3` (no packages) |
| Tool surface | Standard surface (`/mcp`); 可用工具与个数以 `capabilities` / `presets_list` 的实时结果为准 |

刷新技能副本请运行仓库根的 `tools/sync-media-skills.sh <媒体仓工作树> [--version X]`（仅内容真变时同步并三处升 patch）；加 `--check` 只检查不改文件，退出码 `1` 表示源比副本新、`0` 表示内容一致。

## What you get

| Component | What it does |
|---|---|
| MCP server `media` | `video_*`, `image_*`, `music_*`, `workflow_*`, `director_*`, `tts`, `translate`, `image_review`, `video_review`, `reverse_prompt`, `assets_*` / `asset_*`, `storyboard_*`, `presets_list`, `capabilities`, `jobs_list` 等 — 实际可用工具与个数以 `capabilities` / `presets_list` 的实时结果为准 |
| Skill `media-production` | The loop: search the library first, draft cheaply, review with the vision model, render the final on the same seed; speech, translation, the asset library and job recovery |
| Skill `video-prompting` | Write, rewrite (`prompt_rewrite`), diagnose or A/B a single-clip video prompt — dialogue, on-screen text, references; produces text or a `prompt_id`, never generates by itself |
| Skill `storyboard-longform` | Multi-shot films: plan, continuity, resume, assembly (`storyboard_*`) |
| Skill `image-edit-and-reference` | References, identity, edits — and which of those are exposed today |
| Skill `music-and-sfx` | BGM, SFX, levels |
| `skills/_shared/cluster-facts.md` | The one facts file the five skills point to (nodes, timings, presets, voices, limits, error codes); each skill carries its sha256 |
| Command `/vagaa-media:hud` | Real-time darkroom monitor (verbatim terminal panel / one-click `web` browser window / `mini`·`bar`·`off` status bar). User-invoked only |
| Command `/vagaa-media:media-status` | Recent jobs, what is in flight, what is completed but not fetched. User-invoked only |
| Hook `SessionStart` | Health probe plus one authenticated `server/discover`, so a bad token, a bad URL and a down service are told apart before you waste a turn |
| Hook `PostToolUse` | After a media fetch or `tts` call, relays the stable `/assets/<id>` (`asset_url`) into the conversation |

## Install

### Claude Code (CC)

Recommended single-step CLI install (followed by interactive `/plugin` → **Installed** → *Vagaa Media* → **Configure options**):

```bash
claude plugin install vagaa-media --marketplace clayboby/claude-kit
```

Or inside Claude Code:

```
/plugin marketplace add clayboby/claude-kit
/plugin install vagaa-media@claude-kit
```

For non-interactive setup, pipe JSON (`{"media_mcp_url":"https://media.example.com/mcp","media_mcp_token":"..."}`) via controlled `stdin` (e.g. `pbpaste | claude plugin configure vagaa-media@claude-kit --values-stdin`, or directly from a script's stdin pipe). **Never** pass tokens in `--config` argv (exposed in `ps` and shell history) and **never** type real tokens into interactive multi-line shell heredocs (`<<'EOF' ...`, saved in shell history).

### sema

与 CC 共用同一个 GitHub 插件市场 `clayboby/claude-kit`（插件名 `vagaa-media@claude-kit`）；具体 sema 安装命令本仓未记录（**未核**）。

## Configuration

| Key | Type | Example | Notes |
|---|---|---|---|
| `media_mcp_url` | string, required | `https://media.example.com/mcp` | Streamable-HTTP MCP endpoint. Also the only origin the asset-link hook will relay a URL from |
| `media_mcp_token` | string, required, **sensitive** | — | Bearer token. Prefer a short-lived token scoped to the capabilities you actually use |

*(Legacy compatibility note: `plugin.json` keeps an optional `surface` field with default `standard` to preserve configuration across upgrades; it is not needed for normal setup and does not emit preflight warnings.)*

The URL becomes the MCP server's `url` and the token its `Authorization: Bearer …` header. Nothing
else is sent. Tools appear as `mcp__plugin_vagaa-media_media__<tool>`.

## Hook behaviour

**`SessionStart` → `scripts/preflight.sh`.** Compatible with macOS `/bin/bash` 3.2 and multi-host option prefixes (`CLAUDE_PLUGIN_OPTION_`, `SEMA_PLUGIN_OPTION_`, `AGY_PLUGIN_OPTION_`). Locks a single active host prefix (refuses credentialed probes on ambiguous multi-prefix nested sessions), rejects URLs/tokens containing control characters, short-circuits missing tokens before making network calls, and unconditionally unsets **all** variables under all three prefixes **before** launching any child process (`curl` or `python3`). All `curl` calls pass `-q` (ignoring `~/.curlrc`) and send Bearer only via stdin config. Derives the health path (`…/healthz`, falling back to `…/health`) with a 3-second timeout, then makes one authenticated MCP `server/discover` call with strict JSON-RPC 2.0 validation (requiring HTTP `2xx`, `jsonrpc == "2.0"`, `id == 1`, dict `result`, no `"error"` key, properly framed SSE, and bounded response size — HTTP 200 JSON-RPC errors are reported rather than treated as healthy). When the gateway reports `result._meta["media-mcp/plugin"].min_plugin_version` and the local plugin version is strictly lower (`X.Y.Z` semver), emits one client-specific upgrade hint; older gateways without `_meta`, patch updates, and differing `skills_rev` stay silent. Under `agy` (`stdin` JSON containing `"conversationId"`), emits `{}` when healthy and `{"injectSteps":[{"systemMessage":{"systemMessage":"..."}}]}` on warnings; CC and `sema` stay 0-byte silent when healthy and emit 1-line plain text on warnings.

**`PostToolUse` → `scripts/asset-notify.sh`,** matcher anchored to
`^mcp__(plugin_vagaa-media_media|media)__(video_fetch|image_fetch|music_fetch|storyboard_fetch|director_fetch|workflow_fetch|tts)$` (and enforced a second time inside the script itself, rejecting any non-whitelisted tool, bare alias, or unrecognized server prefix). Reads bounded `stdin` (`<= 2 MiB`), scrubs all three `*_PLUGIN_OPTION_*` prefixes before starting `python3`, and relays a URL only when it is `http`/`https`, has no userinfo, query
or fragment, shares the **exact** origin (scheme, host and port) of the configured gateway, and has
a path strictly matching `^/assets/[A-Za-z0-9_-]{6,64}$` (no arbitrary trailing segments). Any control
character, `isError: true`, or incomplete/pending TTS response is rejected; `storyboard_fetch` `shots[]` and `director_fetch`/`workflow_fetch` `artifacts[]` are preserved. At most 5 URLs and 1 KB reach the conversation, as one strict JSON
document:

```json
{"hookSpecificOutput":{"hookEventName":"PostToolUse","additionalContext":"作品记录（需鉴权；浏览器请用 fetch 的 url）:https://…/assets/<id>"}}
```

That field is the only PostToolUse output a model actually reads — a hook's plain stdout does not
reach it. The transcript keeps the **stable** library record URL, which still requires authorization and remains subject to asset retention. Give the user the fetch response's temporary `url` unchanged for browser access, and preserve approved drafts with a star or collection.

## Connection troubleshooting

The session-start probe uses `curl`; MCP connections use Claude Code's runtime. A successful probe does not prove that the runtime can use the same network route. Check `/mcp` and make a real `presets_list` call. If your network uses an HTTP proxy, configure `HTTPS_PROXY` and `HTTP_PROXY` in the launch environment or `settings.json` → `env`, as described in [Claude Code network configuration](https://code.claude.com/docs/en/corporate-proxy). Keep TLS verification enabled and use the original gateway URL.

### Using custom or local LLM models

When pointing Claude Code or `sema` at a custom / self-hosted model ID (whose context window is not in the built-in Anthropic table), the default skill-listing budget may silently trim plugin skill descriptions down to bare names. Add the host's budget setting in `settings.json` → `env` so all five `vagaa-media` skill descriptions and triggers reach the model:

- **Claude Code**: `"SLASH_COMMAND_TOOL_CHAR_BUDGET": "64000"`
- **sema**: `"MODEL_CONTEXT_WINDOW": "262144"` (or match your deployed model's context window)

## Update

### Claude Code (CC)

Inside Claude Code:

```
/plugin marketplace update claude-kit
/plugin update vagaa-media
```

Or from a terminal:

```bash
claude plugin marketplace update claude-kit
claude plugin update vagaa-media@claude-kit
```

Then `/reload-plugins`, or restart Claude Code. A plugin updated mid-session keeps serving the old
hooks and MCP connection until it is reloaded. Your configured URL and token survive an update.

### sema

```bash
sema plugin marketplace update claude-kit
sema plugin update vagaa-media@claude-kit
```

Then restart sema to apply the updated version.

## Live Status HUD (CLI + Desktop)

`vagaa-media` includes a zero-dependency, non-obstructive real-time status HUD (`Quiet Cinema Telemetry` darkroom theme with Silver-Halide light toggle + Auto-Reveal):

- **Zero extra LLM tokens & `<15 ms` hot path**: the CLI `statusLine` script (`scripts/vagaa-hud-line`) only reads pre-rendered atomic local cache files in `~/.cache/vagaa-media/` (`0700`/`0600`) via a versionless trampoline (`~/.cache/vagaa-media/bin/vagaa-hud-line`), evaluates freshness from persisted absolute timestamps, never blocks on network calls, and exits silently when `off` or idle (under Auto-Reveal).
- **Safe credential storage & self-wake**: `vagaa-hud auth` saves gateway credentials into an OS Keychain entry isolated per `--config-dir` (macOS `security -i` / Linux `secret-tool`, never passing tokens in argv) or a strict `0600` regular file (`--no-keychain`), binding `endpoint.json` strictly to the chosen backend. When hooks are absent (e.g. Sema), `vagaa-hud-line` performs an atomically locked, throttled background `--self-wake` that only activates when no other account owns `active-scope`.
- **Bounded daemon lifetime**: the per-scope syncer (`hud/syncd.py`) receives credentials only via stdin pipe into memory and exits cleanly when its verified host process exits, when idle/offline reaches its 30-minute bounded lease, when another account takes foreground focus, or when HUD is turned `off`.
- **Works across CLI + Desktop**:
  - **Claude Code CLI & Sema CLI**: native `settings.json -> statusLine` (safely wraps your existing `statusLine` with recursion protection and short timeout), progressive idle self-discovery (`○ media 就绪 · /vagaa-media:hud`), and zero-version PATH trampoline `~/.local/bin/vagaa-hud` installed by `vagaa-hud install --apply`.
  - **One-Click Darkroom Web Monitor (`/vagaa-media:hud web` / `vagaa-hud web`)**: non-blocking background `127.0.0.1` floating darkroom window (`<1s` return, `vagaa-hud web --stop` to stop cleanly) with real-time SSE updates, full task cards on first open, 4-shot storyboard rail (`review_overall` + `seam_ssim`), media library `/admin` quick link, and a live Sema `MOD_UI` 8-element tree inspector ready for native mounting.

```bash
# In-session slash commands (handled locally by UserPromptExpansion hook = 0 LLM tokens;
# if hooks are disabled, falls back to in-session prompt execution which consumes tokens)
/vagaa-media:hud              # Verbatim terminal darkroom panel (0 tokens via hook)
/vagaa-media:hud web          # One-click non-blocking browser darkroom window
/vagaa-media:hud mini|bar|off # Switch terminal bottom status bar

# Wire into detected Claude Code / Sema statusLine (respects CLAUDE_CONFIG_DIR / SEMA_CONFIG_DIR;
# default --client auto only modifies clients whose config directory already exists; dry-run by default)
./plugins/vagaa-media/scripts/vagaa-hud install
./plugins/vagaa-media/scripts/vagaa-hud install --apply

# After install --apply, run `vagaa-hud` directly in any terminal (always 0 LLM tokens):
vagaa-hud demo && vagaa-hud show --demo
vagaa-hud web                 # Non-blocking background web monitor (+ --demo / --status / --stop)
vagaa-hud web --stop
vagaa-hud off|mini|ribbon|drawer
vagaa-hud auto on|off
vagaa-hud doctor

# Save credentials safely via stdin pipe or interactive prompt (NEVER --token argv)
vagaa-hud auth --url https://media.example.com/mcp
# Or strict 0600 file backend instead of OS Keychain:
vagaa-hud auth --no-keychain --credentials-stdin
```

## Develop

```bash
claude --plugin-dir ./plugins/vagaa-media
claude plugin validate ./plugins/vagaa-media --strict
bash tests/run-offline-tests.sh          # from the repository root; contacts nothing but 127.0.0.1
```

## License

MIT.
