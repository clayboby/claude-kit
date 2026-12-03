# claude-kit

Claude Code plugins and skills maintained by clayboby, published as a plugin marketplace.

## 一键安装 / One-click install

### Claude Code (CC)

**Recommended (single-step CLI install + interactive `/plugin` config):**

```bash
claude plugin install vagaa-media --marketplace clayboby/claude-kit
claude plugin list          # shows version + enabled
```

Or inside Claude Code (any project):

```
/plugin marketplace add clayboby/claude-kit
/plugin install vagaa-media@claude-kit
```

Installing a single plugin on its own (`vagaa-media` or `vagaa-web-evidence`) opens its options dialog straight away: ↑/↓ moves between rows, type or paste into the highlighted row, then choose **Save configuration**. **Do not install the `vagaa-dgx` bundle unless you specifically want manual multi-plugin setup**: Claude Code does not prompt for options when installing a bundle — both child plugins arrive *unconfigured* and silent (checked with Claude Code 2.1.280). If you ever installed `vagaa-dgx`, run `/plugin` → **Installed** → each plugin → **Configure options**, then `/reload-plugins`. Do not press Enter on `/plugin` → **Errors** (`Plugin option "…" isn't set`): its "resolve" action uninstalls the plugin instead of opening its options.

**Non-interactive / automated configuration (controlled `stdin` pipe only):**

Feed a JSON object (`{"media_mcp_url":"https://media.example.com/mcp","media_mcp_token":"..."}`) through a controlled `stdin` pipe from your clipboard or secret manager — **never** pass tokens in `--config` argv (visible to `ps` and shell history) and **never** type real tokens in interactive multi-line shell heredocs (`<<'EOF' ...`, which still get saved into `~/.zsh_history` / `~/.bash_history`):

```bash
# macOS clipboard example (Linux: xclip -o or wl-paste; scripts: pipe directly from parent process stdin)
pbpaste | claude plugin configure vagaa-media@claude-kit --values-stdin
```

(`media.example.com` is a reserved example domain; replace with your own gateway URL.)

Then start Claude Code and check: `/mcp` lists `media` as connected, and asking "list the media tools you have" returns
video / image / music / tts / storyboard / director tools. The session-start hook checks reachability, strict JSON-RPC 2.0 `server/discover` authentication, and optional `min_plugin_version` compatibility, staying silent when healthy (or outputting `{}` under `agy`).

### sema

sema 与 Claude Code 共用 GitHub 上的同一个插件市场 `clayboby/claude-kit`（插件名同为 `vagaa-media@claude-kit`、`vagaa-web-evidence@claude-kit`、`vagaa-dgx@claude-kit`；插件配置环境变量前缀在离线测试中见 `SEMA_PLUGIN_OPTION_*`）。
具体的 sema CLI / 交互式添加市场与安装命令在本仓现有文档与 `tests/` 中均未记录（**未核**），请以本机 sema 的插件管理命令为准从 `clayboby/claude-kit` 安装并配置同名 `userConfig` 选项。

### Update

#### Claude Code (CC)

Terminal CLI:

```bash
claude plugin marketplace update claude-kit      # refresh the catalog
claude plugin update vagaa-media@claude-kit      # e.g. 0.4.7 -> 0.4.8; restart Claude Code to apply
```

Or inside Claude Code:

```
/plugin marketplace update claude-kit
/plugin update vagaa-media
/reload-plugins
```

#### sema

从同一插件市场 `clayboby/claude-kit` 刷新市场目录并更新 `vagaa-media`（具体 sema 更新 / 重载命令本仓未记录，**未核**；更新后重启或重载 sema 使新版本与技能副本生效）。

Skills carry a `verified_against: media-mcp <version>` stamp and `plugins/vagaa-media/skills/EXPORTED-FROM` records the exact export source. Check live tool availability via `capabilities` / `presets_list`. The session-start hook checks reachability and strict JSON-RPC 2.0 `server/discover` authentication, and only emits a one-line upgrade hint when the installed plugin version is strictly below the gateway's `min_plugin_version` (older gateways without `_meta`, patch releases, or differing `skills_rev` stay silent).

#### Troubleshooting dual-scope (`user` vs `project`) shadowing

If `claude plugin update` appears not to take effect, an older `project`-scope install may be shadowing your `user`-scope plugin. Run the read-only diagnostic tool (reads only `installed_plugins.json` and `known_marketplaces.json`, never touches credentials or `settings.json`):

```bash
bash tools/plugin-doctor.sh          # add --json for machine-readable output
```

If it flags a shadowing conflict, run the printed cleanup command in the listed `project` directory, e.g. `cd <project-path> && claude plugin uninstall vagaa-media@claude-kit --scope project`.

Each plugin reads its connection endpoint and credentials from `userConfig` at install time. Packaged
skills include facts from the deployment they were verified against; check the live service before reusing them. Credentials are
declared `sensitive`, so Claude Code keeps them in the OS keychain (or `~/.claude/.credentials.json`)
rather than in any settings file you might commit.

| Plugin | Install | What it gives Claude Code |
|---|---|---|
| [`vagaa-media`](plugins/vagaa-media) | `claude plugin install vagaa-media --marketplace clayboby/claude-kit` | An MCP server for a media gateway (video, images, music, speech, translation, asset library), the skill that teaches the production workflow, a session-start reachability/auth/min-version check, and a hook that puts the stable asset link back into the conversation |
| [`vagaa-web-evidence`](plugins/vagaa-web-evidence) | `claude plugin install vagaa-web-evidence --marketplace clayboby/claude-kit` | An MCP server for a free-first web-evidence router, the skill that rations it to one call per turn, and the same session-start check |
| [`vagaa-dgx`](plugins/vagaa-dgx) | *(Advanced bundle — manual config)* | Legacy bundle (`dependencies` on the two above). CC does not auto-prompt for options on bundle install — regular users should install `vagaa-media` and `vagaa-web-evidence` individually |

## Compatibility matrix

| | |
|---|---|
| Verified with Claude Code | **2.1.212** (real plugin loading and production MCP calls; minimum supported version not established). Install and configure flow re-checked from a clean config directory with **2.1.280** (2026-09-24) |
| Verified against | **media-mcp**: 以 [`plugins/vagaa-media/skills/EXPORTED-FROM`](plugins/vagaa-media/skills/EXPORTED-FROM) 为准（可用工具与个数以 `capabilities` / `presets_list` 的实时结果为准）；**Nólë v1.10.2+dgx.20260828.24** (`vagaa-web-evidence`) |
| Platforms | **macOS, Linux.** Windows only through WSL or Git Bash — the hooks are bash scripts |
| Runtime dependencies | `bash`, `curl`, `python3`; no packages, no network access beyond your own gateways |

## Configuration

Claude Code prompts for these when a plugin is installed on its own (not through the `vagaa-dgx`
bundle, see above); `/plugin` → **Installed** → the plugin → **Configure options** sets or edits them
later. Every value stays on your machine.

### vagaa-media

| Key | Required | Example | What it is |
|---|---|---|---|
| `media_mcp_url` | yes | `https://media.example.com/mcp` | Streamable-HTTP MCP endpoint of your media gateway. Also the only origin the asset-link hook will relay a URL from |
| `media_mcp_token` | yes, sensitive | — | Bearer token for the gateway |

*(Legacy compatibility note: `plugin.json` retains an optional `surface` field with default `standard` so upgrades from older installs preserve existing configuration; you do not need to set or change it.)*

### vagaa-web-evidence

| Key | Required | Example | What it is |
|---|---|---|---|
| `nole_mcp_url` | yes | `https://search.example.com/mcp-compact` | Streamable-HTTP MCP endpoint. `/mcp-compact` gives one tool; `/mcp` gives six |
| `nole_credential` | yes, sensitive | — | 直连填服务令牌,公网填网关密钥,不可互换 — with `profile=lan` the router's own service token, with `profile=public` the gateway API key issued to this client (one key per client, so each can be revoked on its own). Different secrets; neither works at the other address |
| `profile` | yes | `public` | `lan` or `public`. Picks the wording of the session-start check and nothing else |

Each URL becomes its MCP server's `url`, and each credential becomes that server's
`Authorization: Bearer …` header. Nothing else is sent anywhere.

## Local development

```bash
claude --plugin-dir ./plugins/vagaa-media          # load a plugin without installing it
claude plugin validate ./plugins/vagaa-media --strict
claude plugin validate . --strict                  # the marketplace manifest
/bin/bash tests/run-offline-tests.sh               # hook behaviour under macOS Bash 3.2; contacts nothing but 127.0.0.1
/bin/bash tools/plugin-doctor.sh                   # read-only dual-scope & marketplace check
```

`tests/run-offline-tests.sh` starts a stub gateway on `127.0.0.1:8792` and exercises the asset-link
allowlist, the anchored hook matcher and every branch of the session-start check. No real endpoint
is ever contacted.

## Skills that live elsewhere on purpose

- Midscene automation skills (browser / android / ios / desktop, vitest-midscene-e2e): install from Midscene's own marketplace.
- `find-skills`: install from skills.sh.
- Company-internal skills (agent fleet, config-center, council review): private repositories.

## License

MIT.
