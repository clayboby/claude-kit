#!/usr/bin/env bash
# UserPromptExpansion hook for vagaa-media HUD slash commands (macOS /bin/bash 3.2 safe).
#
# Intercepts `/vagaa-media:hud ...` and `/vagaa-media:media-hud ...` BEFORE model
# invocation so HUD panel rendering (`show`), mode toggles (`off|mini|ribbon|drawer`),
# `web`, `status`, `doctor`, `demo`, `install`, and `uninstall` execute locally with
# ZERO LLM requests and ZERO tokens, displaying multi-line output directly on screen
# via `{"decision":"block","reason":<output>}`.
#
# Non-matching prompts exit 0 with empty stdout (pass-through).
set +a
set -euo pipefail

export -n \
  _fn_list _fn _fn_rem _scrub_list _scrub_rem _scrub_n _scrub_sentinel \
  _script_src _script_dir_raw SCRIPT_DIR PLUGIN_ROOT 2>/dev/null || true

# Self-verifying fail-closed wipe of inherited exported Bash functions.
_probe_fn() { :; }
_probe_fn
_fn_list="$(builtin compgen -A function)" || exit 0
case "$_fn_list" in *"_probe_fn"*) ;; *) exit 0 ;; esac
while IFS= builtin read -r _fn; do
  case "$_fn" in "") continue ;; esac
  export -fn "${_fn?}" 2>/dev/null || true
  unset -f "${_fn?}" 2>/dev/null || true
done <<EOF
$_fn_list
EOF
_fn_rem="$(builtin compgen -A function || true)"
case "$_fn_rem" in "") ;; *) exit 0 ;; esac
unset -v _fn_list _fn _fn_rem

# Scrub ALL plugin option secrets immediately before spawning Python.
set +u
for _n in "${!CLAUDE_PLUGIN_OPTION_@}" "${!SEMA_PLUGIN_OPTION_@}" "${!AGY_PLUGIN_OPTION_@}"; do
  if [ -n "$_n" ]; then unset -v "$_n" 2>/dev/null || exit 0; fi
done
set -u
unset -v _n

# Strip every exported variable outside a narrow non-sensitive runtime allowlist.
export _scrub_sentinel=1
_scrub_list="$(builtin compgen -e)" || exit 0
case "$_scrub_list" in *"_scrub_sentinel"*) ;; *) exit 0 ;; esac
while IFS= builtin read -r _scrub_n; do
  case "$_scrub_n" in
    ""|PATH|HOME|XDG_CACHE_HOME|XDG_CONFIG_HOME|XDG_RUNTIME_DIR|DISPLAY|WAYLAND_DISPLAY|DBUS_SESSION_BUS_ADDRESS|BROWSER|VAGAA_HUD_CACHE_DIR|VAGAA_MEDIA_CONFIG_DIR|VAGAA_HUD_NO_OPEN|SEMA_CONFIG_DIR|CLAUDE_CONFIG_DIR|LANG|LC_ALL|TMPDIR|TERM) ;;
    *) unset -v "$_scrub_n" 2>/dev/null || export -n "${_scrub_n?}" 2>/dev/null || true ;;
  esac
done <<EOF
$_scrub_list
EOF
unset -v _scrub_sentinel _scrub_list _scrub_n

_script_src="${BASH_SOURCE[0]}"
case "$_script_src" in */*) _script_dir_raw="${_script_src%/*}" ;; *) _script_dir_raw="." ;; esac
SCRIPT_DIR="$(cd "$_script_dir_raw" && pwd -P)"
PLUGIN_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
unset -v _script_src _script_dir_raw

if [ -t 0 ]; then
  exit 0
fi

python3 -I -B -c '
import json
import os
import shlex
import subprocess
import sys
from pathlib import Path

MAX_STDIN_BYTES = 2 * 1024 * 1024
ALLOWED_CMDS = frozenset({"vagaa-media:hud", "vagaa-media:media-hud"})
ALLOWED_SLASH_PREFIXES = frozenset({"/vagaa-media:hud", "/vagaa-media:media-hud"})

raw = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
if not raw or len(raw) > MAX_STDIN_BYTES:
    sys.exit(0)
try:
    doc = json.loads(raw.decode("utf-8"))
except (UnicodeDecodeError, ValueError):
    sys.exit(0)
if not isinstance(doc, dict):
    sys.exit(0)

# Match ONLY vagaa-media HUD slash commands (never intercept unrelated prompts/commands).
exp_type = doc.get("expansion_type")
cmd_name = (doc.get("command_name") or "").strip().lstrip("/")
raw_args = ""
matched = False

if exp_type == "slash_command" and cmd_name in ALLOWED_CMDS:
    matched = True
    ca = doc.get("command_args")
    raw_args = ca if isinstance(ca, str) else ""
elif not exp_type:
    raw_prompt = doc.get("prompt")
    if isinstance(raw_prompt, str):
        prompt_text = raw_prompt.strip()
        if prompt_text and "\n" not in prompt_text and "\r" not in prompt_text:
            parts = prompt_text.split(None, 1)
            if parts and parts[0] in ALLOWED_SLASH_PREFIXES:
                matched = True
                raw_args = parts[1] if len(parts) > 1 else ""

if not matched:
    sys.exit(0)

plugin_root = Path(sys.argv[1])
hud_bin = str(plugin_root / "scripts" / "vagaa-hud")

def _block(reason: str) -> None:
    text = reason.rstrip("\n") or "[vagaa-hud] OK"
    print(json.dumps({"decision": "block", "reason": text}, ensure_ascii=False))
    sys.exit(0)

def _run_hud(argv: list[str], timeout_s: float = 8.0) -> tuple[int, str, str]:
    try:
        res = subprocess.run(
            [hud_bin, *argv],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
        return (res.returncode, res.stdout or "", res.stderr or "")
    except subprocess.TimeoutExpired:
        return (124, "", "[vagaa-hud] 本地命令执行超时")
    except OSError as exc:
        return (1, "", f"[vagaa-hud] 无法启动本地脚本：{exc}")

# Take only first line of command_args (guards against trailing multiline paste in print-mode)
arg_line = raw_args.splitlines()[0].strip() if raw_args.strip() else ""
try:
    tokens = shlex.split(arg_line) if arg_line else []
except ValueError:
    _block("[vagaa-hud] 参数引号不匹配。\n用法：/vagaa-media:hud [show|web|drawer|mini|bar|off|auto on|off|theme dark|light|status|doctor|demo|install|uninstall]")

# Extract optional leading `--cache-dir <path>`
global_flags: list[str] = []
rest: list[str] = []
i = 0
while i < len(tokens):
    if tokens[i] == "--cache-dir" and i + 1 < len(tokens):
        global_flags.extend(["--cache-dir", tokens[i + 1]])
        i += 2
        continue
    if tokens[i].startswith("--cache-dir="):
        global_flags.append(tokens[i])
        i += 1
        continue
    rest.append(tokens[i])
    i += 1

sub = rest[0].lower() if rest else "show"
sub_args = rest[1:]

if sub in ("show", "--demo", "--no-color", "--color"):
    eff_args = ([sub] + sub_args) if sub.startswith("--") else list(sub_args)
    safe: list[str] = []
    want_color = False
    for a in eff_args:
        if a == "--demo":
            safe.append("--demo")
        elif a == "--color":
            want_color = True
            safe.append("--color")
        elif a == "--no-color":
            want_color = False
        else:
            _block(f"[vagaa-hud] 不支持的 show 参数：{a}\n用法：/vagaa-media:hud [show] [--demo]")
    if not want_color:
        safe.append("--no-color")
    rc, out, err = _run_hud([*global_flags, "show", *safe])
    body = out.rstrip("\n") or err.rstrip("\n") or "[vagaa-hud] 无面板输出"
    if rc == 0:
        body = body + "\n一键开网页暗房：/vagaa-media:hud web"
    _block(body)

if sub == "drawer":
    rc1, out1, err1 = _run_hud([*global_flags, "drawer"])
    rc2, out2, err2 = _run_hud([*global_flags, "show", "--no-color"])
    parts = [p for p in (out1.strip() or err1.strip(), out2.rstrip("\n") or err2.rstrip("\n")) if p]
    _block("\n".join(parts))

if sub in ("off", "mini", "micro", "ribbon", "bar"):
    mapped = {"micro": "mini", "bar": "ribbon"}.get(sub, sub)
    rc, out, err = _run_hud([*global_flags, mapped])
    _block((out or err).strip())

if sub in ("auto", "theme", "status", "doctor", "demo", "modui"):
    rc, out, err = _run_hud([*global_flags, sub, *sub_args])
    _block((out or err).strip())

if sub in ("web", "open", "panel", "desktop"):
    safe_web: list[str] = []
    has_ctrl = False
    j = 0
    while j < len(sub_args):
        a = sub_args[j]
        if a in ("--demo", "--stop", "--status", "--no-open", "--open", "--json"):
            safe_web.append(a)
            if a in ("--stop", "--status", "--no-open"):
                has_ctrl = True
            j += 1
        elif a == "--port" and j + 1 < len(sub_args) and sub_args[j + 1].isdigit():
            safe_web.extend(["--port", sub_args[j + 1]])
            j += 2
        else:
            _block(f"[vagaa-hud] 不支持的 web 参数：{a}\n用法：/vagaa-media:hud web [--demo] [--port N] [--no-open|--status|--stop]")
    if not has_ctrl and "--open" not in safe_web:
        safe_web.append("--open")
    rc, out, err = _run_hud([*global_flags, "web", *safe_web], timeout_s=9.0)
    combined = "\n".join(p for p in (out.strip(), err.strip()) if p)
    _block(combined or "[vagaa-hud] web 命令已完成")

if sub in ("install", "uninstall"):
    safe_inst: list[str] = []
    j = 0
    while j < len(sub_args):
        a = sub_args[j]
        if a == "--apply":
            safe_inst.append("--apply")
            j += 1
        elif a == "--client" and j + 1 < len(sub_args) and sub_args[j + 1] in ("auto", "claude", "sema", "both"):
            safe_inst.extend(["--client", sub_args[j + 1]])
            j += 2
        else:
            _block(f"[vagaa-hud] 不支持的 {sub} 参数：{a}\n用法：/vagaa-media:hud {sub} [--client auto|claude|sema|both] [--apply]")
    rc, out, err = _run_hud([*global_flags, sub, *safe_inst])
    combined = "\n".join(p for p in (out.strip(), err.strip()) if p)
    _block(combined or f"[vagaa-hud] {sub} 完成")

_block(
    "[vagaa-hud] 用法（零模型请求、零 token 本地执行）：\n"
    "  /vagaa-media:hud              查看终端暗房面板（或带 --demo）\n"
    "  /vagaa-media:hud web          一键启动本地浏览器暗房监视器（--status / --stop / --no-open）\n"
    "  /vagaa-media:hud mini|bar|drawer|off  切换终端底栏状态条\n"
    "  /vagaa-media:hud doctor       自检配置与状态条接线\n"
    "  /vagaa-media:hud install [--apply]    安装底栏状态条（尊重 SEMA_CONFIG_DIR / CLAUDE_CONFIG_DIR）"
)
' "$PLUGIN_ROOT" || true

exit 0
