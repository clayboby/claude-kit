#!/usr/bin/env bash
# Silent, fail-open HUD event projector & per-scope syncd waker (macOS /bin/bash 3.2 safe).
#
# Security & isolation invariants:
#   - Scrubs exported Bash functions and ALL *_PLUGIN_OPTION_* env vars via pure
#     Bash built-ins before spawning any child process.
#   - Checks HUD enabled state BEFORE spawning Python or launching syncd.
#   - Invokes EVERY Python process in isolated mode (`python3 -I`) loading ONLY
#     from the resolved trusted PLUGIN_ROOT.
#   - Passes credentials strictly over an anonymous kernel pipe (`builtin printf ... |`),
#     NEVER via Bash heredocs, NEVER in argv, NEVER on disk.
#   - Strictly separates PostToolUse (writes ONLY into its own `scopes/<scope>/`,
#     NEVER changes `active-scope` and NEVER launches/claims another account's HUD)
#     from SessionStart / PreToolUse (explicitly activates `SCOPE_ID` and wakes its own syncd).
set +a
set -euo pipefail

export -n \
  _fn_list _fn _fn_rem _scrub_list _scrub_rem _scrub_n _scrub_sentinel \
  _has_claude _has_sema _has_agy _sema_host_hint _active_count \
  _c_url _c_tok _s_url _s_tok _a_url _a_tok \
  URL token SCRIPT_DIR PLUGIN_ROOT CACHE_DIR MODE_FILE HUD_MODE SCOPE_ID EVENT_KIND 2>/dev/null || true
unset -v PLUGIN_HOST 2>/dev/null || true

_probe_fn() { :; }
_probe_fn
_fn_list="$(builtin compgen -A function)" || exit 0
case "$_fn_list" in
  *"_probe_fn"*) ;;
  *) exit 0 ;;
esac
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

plugin_read_opt() {
  local _dst="$1" _u="${2}${3}" _l="${2}${4}" _val=""
  set +u
  if [ -n "${!_u}" ]; then _val="${!_u}"
  elif [ -n "${!_l}" ]; then _val="${!_l}"
  fi
  set -u
  printf -v "$_dst" '%s' "$_val"
}

plugin_scrub_all_opts() {
  local _n _left=0
  set +u
  for _n in "${!CLAUDE_PLUGIN_OPTION_@}" "${!SEMA_PLUGIN_OPTION_@}" "${!AGY_PLUGIN_OPTION_@}"; do
    if [ -n "$_n" ]; then unset -v "$_n" || { set -u; return 1; }; fi
  done
  for _n in "${!CLAUDE_PLUGIN_OPTION_@}" "${!SEMA_PLUGIN_OPTION_@}" "${!AGY_PLUGIN_OPTION_@}"; do
    if [ -n "$_n" ]; then _left=1; break; fi
  done
  set -u
  [ "$_left" -eq 0 ]
}

_has_claude=0; _has_sema=0; _has_agy=0; _sema_host_hint=0
set +u
if [ -n "${SEMA_PLUGIN_ROOT:-}" ] || [ -n "${SEMA_CONFIG_DIR:-}" ] || [ -n "${SEMA_PID:-}" ]; then
  _sema_host_hint=1
fi
for _n in "${!CLAUDE_PLUGIN_OPTION_@}"; do if [ -n "$_n" ] && [ -n "${!_n}" ]; then _has_claude=1; break; fi; done
for _n in "${!SEMA_PLUGIN_OPTION_@}"; do if [ -n "$_n" ] && [ -n "${!_n}" ]; then _has_sema=1; break; fi; done
for _n in "${!AGY_PLUGIN_OPTION_@}"; do if [ -n "$_n" ] && [ -n "${!_n}" ]; then _has_agy=1; break; fi; done
set -u
unset -v _n

_c_url=""; _c_tok=""; _s_url=""; _s_tok=""; _a_url=""; _a_tok=""
plugin_read_opt _c_url CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _c_tok CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token
plugin_read_opt _s_url SEMA_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _s_tok SEMA_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token
plugin_read_opt _a_url AGY_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _a_tok AGY_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token

if ! plugin_scrub_all_opts; then
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok
  exit 0
fi

export _scrub_sentinel=1
_scrub_list="$(builtin compgen -e)" || exit 0
case "$_scrub_list" in *"_scrub_sentinel"*) ;; *) exit 0 ;; esac
while IFS= builtin read -r _scrub_n; do
  case "$_scrub_n" in
    ""|PATH|HOME|XDG_CACHE_HOME|VAGAA_HUD_CACHE_DIR|VAGAA_HUD_HOST_PID|CLAUDE_CODE_PID|SEMA_PID|LANG|LC_ALL|TMPDIR|HTTP_PROXY|HTTPS_PROXY|NO_PROXY|ALL_PROXY|http_proxy|https_proxy|no_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|CURL_CA_BUNDLE|REQUESTS_CA_BUNDLE) ;;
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

# Explicit CLI mode arg: `post` (PostToolUse — NEVER activates or steals active-scope,
# even on empty/oversized/malformed stdin!) vs `wake` (SessionStart / PreToolUse).
EXPLICIT_EVENT="${1:-}"

CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME:-/nonexistent}/.cache}/vagaa-media}"

# M8: Decouple trampoline self-heal from HUD_MODE=off so upgrading plugin versions
# always refreshes current-plugin-root (with semver downgrade guard) even while HUD is muted.
if [ "$EXPLICIT_EVENT" = "wake" ] && { { [ -f "$CACHE_DIR/.vagaa-hud-meta/bin/vagaa-hud-line" ] && [ ! -L "$CACHE_DIR/.vagaa-hud-meta/bin/vagaa-hud-line" ]; } || { [ -f "$CACHE_DIR/bin/vagaa-hud-line" ] && [ ! -L "$CACHE_DIR/bin/vagaa-hud-line" ]; }; }; then
  python3 -I -B -c '
import sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
from hud import cli
cli.ensure_trampoline(Path(sys.argv[2]), plugin_root=Path(sys.argv[1]))
' "$PLUGIN_ROOT" "$CACHE_DIR" 2>/dev/null || true
fi

# Opt-in check: unified default HUD_MODE=ribbon (only explicit HUD_MODE=off disables!)
MODE_FILE="$CACHE_DIR/hud-mode.env"
HUD_MODE="ribbon"
if [ -f "$MODE_FILE" ] && [ ! -L "$MODE_FILE" ]; then
  while IFS='=' builtin read -r _mk _mv; do
    if [ "$_mk" = "HUD_MODE" ]; then
      case "$_mv" in
        off|mini|ribbon|drawer) HUD_MODE="$_mv" ;;
      esac
      break
    fi
  done < "$MODE_FILE" 2>/dev/null || true
fi
unset -v _mk _mv
if [ "$HUD_MODE" = "off" ]; then
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy
  exit 0
fi

URL=""; token=""
_active_count=$((_has_claude + _has_sema + _has_agy))
if [ "$_has_sema" -eq 1 ] && [ "$_has_claude" -eq 1 ] && [ "$_has_agy" -eq 0 ] \
   && [ "$_sema_host_hint" -eq 1 ] && [ "$_s_url" = "$_c_url" ] && [ "$_s_tok" = "$_c_tok" ]; then
  URL="$_s_url"; token="$_s_tok"
elif [ "$_active_count" -eq 1 ]; then
  if [ "$_has_sema" -eq 1 ]; then URL="$_s_url"; token="$_s_tok"
  elif [ "$_has_agy" -eq 1 ]; then URL="$_a_url"; token="$_a_tok"
  else URL="$_c_url"; token="$_c_tok"
  fi
fi
unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy _sema_host_hint _active_count

# Normalize URL & token identically to creds.validate_gateway_url / creds.validate_token
# AFTER raw dual-prefix equality passes (using NUL delimiter so embedded newlines can NEVER split fields).
SCOPE_ID=""
CLEAN_URL=""
if [ -n "$URL" ]; then
  _norm_out="$(
    builtin printf '%s\0%s' "$URL" "$token" \
    | python3 -I -B -c '
import sys
sys.path.insert(0, sys.argv[1])
from hud import creds, model
raw = sys.stdin.buffer.read(65536)
parts = raw.split(b"\x00")
if len(parts) != 2:
    sys.exit(0)
try:
    raw_u = parts[0].decode("utf-8")
    raw_t = parts[1].decode("utf-8")
    clean_u = creds.validate_gateway_url(raw_u)
except Exception:
    sys.exit(0)
clean_t = creds.validate_token(raw_t)
if not clean_u or not clean_t:
    sys.exit(0)
print(clean_u)
print(model.compute_scope_id(clean_u, clean_t))
' "$PLUGIN_ROOT" 2>/dev/null || true
  )"
  CLEAN_URL="$(builtin printf '%s\n' "$_norm_out" | sed -n '1p')"
  SCOPE_ID="$(builtin printf '%s\n' "$_norm_out" | sed -n '2p')"
  unset -v _norm_out
fi
if [ -z "$SCOPE_ID" ] || [ -z "$CLEAN_URL" ]; then
  unset -v URL token CLEAN_URL SCOPE_ID
  exit 0
fi
URL="$CLEAN_URL"
unset -v CLEAN_URL

# 1. PostToolUse ONLY projects into its own scope dir and NEVER switches active-scope!
EVENT_KIND="post"
if [ "$EXPLICIT_EVENT" = "post" ]; then
  if [ ! -t 0 ]; then
    VAGAA_HUD_GATEWAY_URL="$URL" python3 -I -B -c '
import json, os, sys
sys.path.insert(0, sys.argv[1])
from hud import model, syncd
gw_url = os.environ.pop("VAGAA_HUD_GATEWAY_URL", "")
raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
if not raw or len(raw) > 2 * 1024 * 1024:
    sys.exit(0)
try:
    doc = json.loads(raw.decode("utf-8"))
except (UnicodeDecodeError, ValueError):
    sys.exit(0)
if isinstance(doc, dict) and "tool_response" in doc:
    syncd.ingest_tool_event(doc, scope=sys.argv[2], gateway_origin=model.normalize_mcp_endpoint_to_gateway_origin(gw_url))
' "$PLUGIN_ROOT" "$SCOPE_ID" 2>/dev/null || true
  fi
elif [ "$EXPLICIT_EVENT" = "wake" ]; then
  EVENT_KIND="foreground"
elif [ ! -t 0 ]; then
  # Legacy fallback when called directly without arg: fail-safe to `post` on parse failure
  EVENT_KIND="$(
    VAGAA_HUD_GATEWAY_URL="$URL" python3 -I -B -c '
import json, os, sys
sys.path.insert(0, sys.argv[1])
from hud import model, syncd
gw_url = os.environ.pop("VAGAA_HUD_GATEWAY_URL", "")
raw = sys.stdin.buffer.read(2 * 1024 * 1024 + 1)
if not raw or len(raw) > 2 * 1024 * 1024:
    print("post")
    sys.exit(0)
try:
    doc = json.loads(raw.decode("utf-8"))
except (UnicodeDecodeError, ValueError):
    print("post")
    sys.exit(0)
if isinstance(doc, dict) and (doc.get("hook_event_name") == "PostToolUse" or "tool_response" in doc):
    syncd.ingest_tool_event(doc, scope=sys.argv[2], gateway_origin=model.normalize_mcp_endpoint_to_gateway_origin(gw_url))
    print("post")
elif isinstance(doc, dict) and doc.get("hook_event_name") in ("SessionStart", "PreToolUse"):
    print("foreground")
else:
    print("post")
' "$PLUGIN_ROOT" "$SCOPE_ID" 2>/dev/null || printf 'post'
  )"
fi

# 2. Only foreground lifecycle events (SessionStart / PreToolUse) activate SCOPE_ID and
# launch/wake its own per-scope syncd (zero interference with other scopes!).
# URL and token were already validated by creds.validate_* above; pass NUL-delimited to Python
# so mixed-case schemes and proxy paths with `@` stay 100% consistent with PostToolUse.
if [ "$EVENT_KIND" = "foreground" ] && [ -n "$URL" ] && [ -n "$token" ]; then
  builtin printf '%s\0%s' "$URL" "$token" \
  | python3 -I -B -c '
import json, os, subprocess, sys

def _resolve_stable_host_pid(raw_ppid):
    # 1. Explicit stable host PID passed by host runtime takes top precedence
    for env_k in ("VAGAA_HUD_HOST_PID", "CLAUDE_CODE_PID", "SEMA_PID"):
        v = (os.environ.get(env_k) or "").strip()
        if v.isdigit() and int(v) > 1:
            return int(v)
    # 2. Walk up from PPID skipping short-lived `sh/bash/zsh -c` hook wrappers;
    # if no non-shell host PID can be verified, return None so syncd uses its bounded lease!
    if not (raw_ppid.isdigit() and int(raw_ppid) > 1):
        return None
    cur = int(raw_ppid)
    shells = {"sh", "bash", "zsh", "dash", "ksh", "-sh", "-bash", "-zsh"}
    for _ in range(4):
        if cur <= 1:
            return None
        try:
            r = subprocess.run(
                ["ps", "-p", str(cur), "-o", "ppid=,comm=,args="],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=1.0,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if r.returncode != 0 or not r.stdout.strip():
            return None
        parts = r.stdout.strip().split(None, 2)
        if len(parts) < 2 or not parts[0].isdigit():
            return None
        nxt = int(parts[0])
        comm = os.path.basename(parts[1]).lower()
        args = parts[2] if len(parts) > 2 else ""
        if comm in shells:
            # Transient subshell (e.g. `bash -c ...` or hook wrapper): keep climbing
            if " -c " in f" {args} " or "hud-wake.sh" in args:
                cur = nxt
                continue
            # Even an interactive shell is not guaranteed to be the hook host; climb if parent > 1, else bound by lease
            return None
        return cur
    return None

plugin_root = sys.argv[1]
raw_ppid = sys.argv[2] if len(sys.argv) > 2 else ""
parent_pid = _resolve_stable_host_pid(raw_ppid)
raw_pair = sys.stdin.buffer.read(65536).split(b"\x00")
if len(raw_pair) != 2:
    sys.exit(0)
try:
    raw_url = raw_pair[0].decode("utf-8")
    raw_tok = raw_pair[1].decode("utf-8")
except UnicodeDecodeError:
    sys.exit(0)
if not raw_url or not raw_tok:
    sys.exit(0)
sys.path.insert(0, plugin_root)
from hud import creds, model, syncd
try:
    url = creds.validate_gateway_url(raw_url)
except Exception:
    sys.exit(0)
tok = creds.validate_token(raw_tok)
if not url or not tok:
    sys.exit(0)
cdir = model.ensure_secure_dir(model.default_cache_dir())
scope = model.compute_scope_id(url, tok)
if not scope:
    sys.exit(0)
model.set_active_scope(cdir, scope, activate=True)
model.save_scope_gateway_origin(cdir, scope, model.normalize_mcp_endpoint_to_gateway_origin(url))
if syncd.syncd_is_running(cdir, scope):
    syncd.bump_wake_seq(cdir, scope)
    sys.exit(0)
sdir = model.scope_dir(cdir, scope, create=True)
with model.publish_lock(sdir):
    if syncd.syncd_is_running(cdir, scope):
        syncd.bump_wake_seq_locked(sdir)
        sys.exit(0)
    payload = json.dumps({"url": url, "token": tok, "cache_dir": str(cdir), "activate": False, "parent_pid": parent_pid}).encode("utf-8")
    runner = "import sys; sys.path.insert(0, sys.argv[1]); from hud import syncd; raise SystemExit(syncd.main_from_stdin())"
    proc = subprocess.Popen(
        [sys.executable, "-I", "-B", "-c", runner, plugin_root],
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    try:
        proc.stdin.write(payload)
        proc.stdin.close()
    except OSError:
        pass
' "$PLUGIN_ROOT" "${PPID:-}" 2>/dev/null || true
fi

unset -v URL token SCOPE_ID EVENT_KIND
exit 0
