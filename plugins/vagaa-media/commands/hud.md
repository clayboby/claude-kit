---
name: hud
description: 打开媒体暗房监视器（终端面板 / 浏览器网页浮窗）或切底栏状态条（空=看面板 | web=一键开网页 | mini/bar/off）
disable-model-invocation: true
---

# vagaa-media 暗房监视器 (`/vagaa-media:hud`)

使用插件本地零网络热路径命令 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud"` 打开媒体暗房监视器或切换终端底栏状态条。

1. 按 `$ARGUMENTS`（去除首尾空白）直接映射到 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud"`：
   - **空参数** 或 `show`（可带 `--demo`）：执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" show --no-color`（如含 `--demo` 则原样透传）。
     - **硬性展示规矩（严禁违背）**：必须将 `vagaa-hud show`（`show --no-color`）的**完整标准输出原样放进 fenced code block**（```` ```text ... ``` ````）逐字展示给用户！**严禁**改写、删节、合并或总结成散文。可在代码块下方附最多 1 行提示（例如：`一键开网页暗房：/vagaa-media:hud web`）。
   - `web` / `open` / `panel` / `desktop`（可附带 `--demo`、`--port <N>`、`--stop`、`--status`、`--no-open`）：
     - 若含 `--stop` 或 `--status`，直接执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" web <剩余参数>`；
     - 若含 `--no-open`，执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" web <剩余参数>`，并展示命令新签发的一次性认证启动页（明确注明「一次性有效、60s 内有效」）与 1 行中文确认；
     - 否则**立刻执行** `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" web --open`（附带用户给的 `--demo`/`--port` 等参数），不要只口头给手工命令教程！
     - 若已向系统发起打开浏览器请求，向用户返回运行状态（地址与 PID）并明确提示：已向系统发起打开浏览器请求；如未自动弹出或需手动链接，请运行 `/vagaa-media:hud web --no-open` 或 `vagaa-hud web --no-open` 签发一次性启动页（不要直接展示可能已被浏览器打开的旧 `file://` 链接）；仅在 `--no-open` 或发起打开失败时，展示命令新签发的一次性认证启动页并注明「一次性有效、60s 内有效」。
   - `drawer`：先执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" drawer`，**紧接着立刻执行** `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" show --no-color`，并同样将 `vagaa-hud show` 的输出**原样放进 fenced code block 逐字展示给用户**（严禁改写总结）。
   - `off` / `mini` / `micro` / `ribbon` / `bar`：将 `micro` 映射为 `mini`、`bar` 映射为 `ribbon`，执行 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud" <mode>` 并用 1 行确认。
   - `auto on` / `auto off` / `theme dark` / `theme light` / `status` / `doctor` / `demo` / `modui`：原样透传给 `"${CLAUDE_PLUGIN_ROOT}/scripts/vagaa-hud"`。
   - `install` / `uninstall`：默认先 dry-run 展示 `statusLine` 变更，仅在用户明确带 `--apply` 时落盘。
2. 严禁打印任何凭据、密钥或原始令牌。
3. 零 token 终端直控提示（最多 1 行）：安装后可在任意终端直接执行 `vagaa-hud web` 或 `vagaa-hud off|mini|ribbon`。
