---
name: media-hud
description: 媒体暗房监视器（推荐改用极短命令 /vagaa-media:hud；空=看面板 | web=一键开网页 | mini/bar/drawer/off）
disable-model-invocation: true
---

# vagaa-media Status HUD（兼容入口，推荐使用 `/vagaa-media:hud`）

使用本地 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud"` 零网络热路径控制暗房监视器与终端底栏：

1. 按 `$ARGUMENTS` 直接映射到 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud"`：
   - **空参数** 或 `show`（可带 `--demo`）→ 执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" show --no-color`。**硬性规定**：必须将 `vagaa-hud show` 的完整输出**原样放进 fenced code block 逐字展示**，严禁改写或总结成散文。
   - `web` / `open` / `panel` / `desktop`（可带 `--demo`、`--stop`、`--status`、`--port`、`--no-open`）→ 若含 `--stop`/`--status`/`--no-open` 直接执行 `web <参数>`，否则立刻执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" web --open`（不再只口头给教程）。已向系统发起打开浏览器请求时报告运行状态，并提示如未自动弹出或需手动链接请运行 `vagaa-hud web --no-open` 签发一次性启动页（不直接展示旧 `file://` 链接）；仅在 `--no-open` 或发起打开失败时展示新签发的一次性认证启动页并注明「一次性有效、60s 内有效」。
   - `drawer` → 执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" drawer` 后立刻追加执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" show --no-color` 并用 fenced code block 原样展示。
   - `off` / `mini` / `micro` / `ribbon` / `bar` → 映射 `micro`→`mini`、`bar`→`ribbon`，切换底栏档位并用 1 行确认。
   - `auto on|off` / `theme dark|light` / `status` / `doctor` / `demo` / `modui` → 原样透传。
   - `install` / `uninstall` → 默认先 dry-run 展示变更，明确带 `--apply` 才落盘。
2. 严禁打印任何凭据或原始令牌。
3. 可顺带提示用户更短命令 `/vagaa-media:hud`（空=终端面板、`web`=开网页），或在任意终端零 token 直跑 `vagaa-hud`。
