#!/usr/bin/env bash
# SessionStart hook for vagaa-media (compatible with macOS /bin/bash 3.2).
#
# Two probes, 3s each, both safe to fail:
#   1. the gateway's health path, derived from the configured MCP URL;
#   2. one authenticated MCP `server/discover` call (strict JSON-RPC 2.0
#      validation + optional `min_plugin_version` lower-bound upgrade check).
#
# Security & multi-host invariants:
#   - Disables inherited allexport (`set +a`), strips export attributes on
#     internal variables, unconditionally unsets ALL variables under
#     CLAUDE_PLUGIN_OPTION_ / SEMA_PLUGIN_OPTION_ / AGY_PLUGIN_OPTION_ using
#     pure Bash built-ins BEFORE spawning any child process, and scrubs every
#     non-allowlisted exported variable and exported Bash function at top level
#     (`builtin compgen -A function` + `builtin compgen -e`, zero external
#     `env` wrapper).
#   - Never trusts inherited PLUGIN_HOST; uses strict three-state fail-closed
#     stdin protocol detection (`agy` / `text` / `incomplete`), exiting with 0
#     HTTP requests on incomplete/timed-out/malformed stdin streams.
#   - Never passes URLs, stdin events, or messages via process argv; rejects
#     configured URLs containing userinfo (@), query (?), or fragment (#).
#   - Passes `-q -g --config -` to curl for both health and discover probes
#     (ignoring ~/.curlrc, disabling URL globbing, keeping URL & Bearer out of
#     process argv).
#   - Adapts stdout to `agy` SessionStart JSON protocol when stdin JSON
#     contains a non-empty string `"conversationId"` ({} when healthy,
#     injectSteps on warning).
#
# Dependencies: bash (3.2+), curl, python3.
set +a
set -euo pipefail

# --- 0. Strip inherited export flags & scrub ALL plugin options IMMEDIATELY -
# Pure Bash built-ins only; ZERO external commands or $(...) subshells here.
export -n \
  TIMEOUT_S PLUGIN_NAME LABEL SCRIPT_DIR PLUGIN_ROOT PLUGIN_JSON \
  _script_src _script_dir_raw _fn_list _fn _fn_rem _scrub_list _scrub_rem _scrub_n _scrub_sentinel \
  _has_claude _has_sema _has_agy _sema_host_hint _active_count \
  _c_url _c_tok _s_url _s_tok _a_url _a_tok \
  HOST_PROTOCOL CLIENT URL token esc_url esc_token esc_body probe_body \
  base health HEALTH_404_WARN discover verdict_line verdict \
  _rest _local_v _min_v MSG_BUF PLUGIN_HOST 2>/dev/null || true
unset -v PLUGIN_HOST 2>/dev/null || true

# Self-verifying fail-closed wipe of ALL inherited exported Bash functions
# IMMEDIATELY before any regular builtin runs. If `builtin`, `compgen`, `read`,
# or `unset` is shadowed by a parent function, the sentinel postcondition fails
# closed (`exit 0`) with ZERO child processes spawned.
_probe_fn() { :; }
_probe_fn
_fn_list="$(builtin compgen -A function)" || exit 0
case "$_fn_list" in
  *"_probe_fn"*) ;;
  *) exit 0 ;;
esac
while IFS= builtin read -r _fn; do
  case "$_fn" in
    "") continue ;;
  esac
  export -fn "${_fn?}" 2>/dev/null || true
  unset -f "${_fn?}" 2>/dev/null || true
done <<EOF
$_fn_list
EOF
_fn_rem="$(builtin compgen -A function || true)"
case "$_fn_rem" in
  "") ;;
  *) exit 0 ;;
esac
unset -v _fn_list _fn _fn_rem

TIMEOUT_S=3
PLUGIN_NAME="vagaa-media"
LABEL="media gateway"

plugin_read_opt() {
  # $1 = target var name, $2 = prefix, $3 = UPPER_KEY, $4 = lower_key
  local _dst="$1" _u="${2}${3}" _l="${2}${4}" _val=""
  set +u
  if [ -n "${!_u}" ]; then
    _val="${!_u}"
  elif [ -n "${!_l}" ]; then
    _val="${!_l}"
  fi
  set -u
  printf -v "$_dst" '%s' "$_val"
}

plugin_scrub_all_opts() {
  local _n _left=0
  set +u
  for _n in "${!CLAUDE_PLUGIN_OPTION_@}" "${!SEMA_PLUGIN_OPTION_@}" "${!AGY_PLUGIN_OPTION_@}"; do
    if [ -n "$_n" ]; then
      unset -v "$_n" || { set -u; return 1; }
    fi
  done
  for _n in "${!CLAUDE_PLUGIN_OPTION_@}" "${!SEMA_PLUGIN_OPTION_@}" "${!AGY_PLUGIN_OPTION_@}"; do
    if [ -n "$_n" ]; then
      _left=1
      break
    fi
  done
  set -u
  [ "$_left" -eq 0 ]
}

_has_claude=0
_has_sema=0
_has_agy=0
_sema_host_hint=0
set +u
if [ -n "${SEMA_PLUGIN_ROOT:-}" ] || [ -n "${SEMA_CONFIG_DIR:-}" ] || [ -n "${SEMA_PID:-}" ]; then
  _sema_host_hint=1
fi
for _n in "${!CLAUDE_PLUGIN_OPTION_@}"; do
  if [ -n "$_n" ] && [ -n "${!_n}" ]; then _has_claude=1; break; fi
done
for _n in "${!SEMA_PLUGIN_OPTION_@}"; do
  if [ -n "$_n" ] && [ -n "${!_n}" ]; then _has_sema=1; break; fi
done
for _n in "${!AGY_PLUGIN_OPTION_@}"; do
  if [ -n "$_n" ] && [ -n "${!_n}" ]; then _has_agy=1; break; fi
done
set -u
unset -v _n

_c_url=""; _c_tok=""
_s_url=""; _s_tok=""
_a_url=""; _a_tok=""
plugin_read_opt _c_url CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _c_tok CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token
plugin_read_opt _s_url SEMA_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _s_tok SEMA_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token
plugin_read_opt _a_url AGY_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _a_tok AGY_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token

if ! plugin_scrub_all_opts; then
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok
  printf '[%s] %s: failed to clear plugin environment variables — skipping probe.\n' "$PLUGIN_NAME" "$LABEL"
  exit 0
fi

# Self-verifying fail-closed strip of every exported variable outside an
# explicit non-sensitive runtime allowlist at top level (NO `local` wrapper,
# ZERO external `env` wrapper, postcondition verifies every remaining export).
export _scrub_sentinel=1
_scrub_list="$(builtin compgen -e)" || exit 0
case "$_scrub_list" in
  *"_scrub_sentinel"*) ;;
  *) exit 0 ;;
esac
while IFS= builtin read -r _scrub_n; do
  case "$_scrub_n" in
    ""|PATH|LANG|LC_ALL|TMPDIR|HTTP_PROXY|HTTPS_PROXY|NO_PROXY|ALL_PROXY|http_proxy|https_proxy|no_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|CURL_CA_BUNDLE|REQUESTS_CA_BUNDLE) ;;
    *)
      unset -v "$_scrub_n" 2>/dev/null || export -n "${_scrub_n?}" 2>/dev/null || true
      ;;
  esac
done <<EOF
$_scrub_list
EOF
case "${_scrub_sentinel+set}" in
  "") ;;
  *) exit 0 ;;
esac
export _scrub_sentinel=1
_scrub_rem="$(builtin compgen -e)" || exit 0
case "$_scrub_rem" in
  *"_scrub_sentinel"*) ;;
  *) exit 0 ;;
esac
while IFS= builtin read -r _scrub_n; do
  case "$_scrub_n" in
    ""|_scrub_sentinel|PATH|LANG|LC_ALL|TMPDIR|HTTP_PROXY|HTTPS_PROXY|NO_PROXY|ALL_PROXY|http_proxy|https_proxy|no_proxy|all_proxy|SSL_CERT_FILE|SSL_CERT_DIR|CURL_CA_BUNDLE|REQUESTS_CA_BUNDLE) ;;
    *) exit 0 ;;
  esac
done <<EOF
$_scrub_rem
EOF
unset -v _scrub_sentinel _scrub_list _scrub_rem _scrub_n
case "${_scrub_sentinel+set}" in
  "") ;;
  *) exit 0 ;;
esac

run_clean_env() {
  "$@"
}

# --- 1. Resolve plugin manifest path (ONLY after env scrub!) ---------------
_script_src="${BASH_SOURCE[0]}"
case "$_script_src" in
  */*) _script_dir_raw="${_script_src%/*}" ;;
  *) _script_dir_raw="." ;;
esac
SCRIPT_DIR="$(cd "$_script_dir_raw" && pwd -P)"
PLUGIN_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
PLUGIN_JSON="$PLUGIN_ROOT/.claude-plugin/plugin.json"
unset -v _script_src _script_dir_raw

# --- 2. Detect agy SessionStart JSON protocol via fail-closed 3-state stdin -
HOST_PROTOCOL="text"
if [ ! -t 0 ]; then
  HOST_PROTOCOL="$(
    run_clean_env python3 -c '
import json
import os
import select
import sys
import time

MAX_BYTES = 2 * 1024 * 1024
INITIAL_WAIT = 0.3
CHUNK_WAIT = 1.0
STREAM_TOTAL_WAIT = 1.5

fd = sys.stdin.fileno()
chunks = []
total = 0
eof = False
timed_out = False
io_err = False
stream_deadline = None

while True:
    if stream_deadline is None:
        timeout = INITIAL_WAIT
    else:
        remaining = stream_deadline - time.monotonic()
        if remaining <= 0:
            timed_out = True
            break
        timeout = min(CHUNK_WAIT, remaining)
    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except (OSError, ValueError):
        io_err = True
        break
    if not ready:
        timed_out = True
        break
    try:
        data = os.read(fd, 65536)
    except OSError:
        io_err = True
        break
    if not data:
        eof = True
        break
    if stream_deadline is None:
        stream_deadline = time.monotonic() + STREAM_TOTAL_WAIT
    total += len(data)
    if total > MAX_BYTES:
        print("incomplete")
        sys.exit(0)
    chunks.append(data)

raw_bytes = b"".join(chunks)
if io_err or timed_out or not eof:
    print("incomplete")
    sys.exit(0)
if not raw_bytes.strip(b" \t\r\n"):
    print("text")
    sys.exit(0)


def _reject_const(_val):
    raise ValueError("non-standard JSON constant")


try:
    doc = json.loads(raw_bytes.decode("utf-8"), parse_constant=_reject_const)
except (UnicodeDecodeError, ValueError, TypeError):
    print("incomplete")
    sys.exit(0)
if not isinstance(doc, dict):
    print("incomplete")
    sys.exit(0)
cid = doc.get("conversationId")
if isinstance(cid, str) and cid.strip():
    print("agy")
else:
    print("text")
' 2>/dev/null
  )" || HOST_PROTOCOL="incomplete"
fi
case "$HOST_PROTOCOL" in
  agy|text) ;;
  *)
    unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy
    exit 0
    ;;
esac

MSG_BUF=""
add_msg() {
  local _line="[${PLUGIN_NAME}] $1"
  if [ -z "$MSG_BUF" ]; then
    MSG_BUF="$_line"
  else
    MSG_BUF="${MSG_BUF}"$'\n'"${_line}"
  fi
}

finish() {
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok token esc_token 2>/dev/null || true
  if [ "$HOST_PROTOCOL" = "agy" ]; then
    if [ -z "$MSG_BUF" ]; then
      printf '{}\n'
    else
      printf '%s' "$MSG_BUF" | run_clean_env python3 -c '
import json, sys
msg = sys.stdin.read()
print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}, ensure_ascii=False))
'
    fi
  else
    if [ -n "$MSG_BUF" ]; then
      printf '%s\n' "$MSG_BUF"
    fi
  fi
  exit 0
}

has_ctrl() {
  local LC_ALL=C
  case "$1" in
    *[[:cntrl:]]*) return 0 ;;
    *) return 1 ;;
  esac
}

# --- 3. Bind unique host prefix (no cross-host credential mixing) ----------
CLIENT="claude"
URL=""
token=""
_active_count=$((_has_claude + _has_sema + _has_agy))

if [ "$HOST_PROTOCOL" = "agy" ]; then
  CLIENT="agy"
  if [ "$_active_count" -gt 1 ]; then
    if [ -n "$_a_url" ] && [ -n "$_a_tok" ]; then
      URL="$_a_url"
      token="$_a_tok"
    else
      unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok
      add_msg "检测到多端插件环境变量冲突（agy 未完整配置 media_mcp_url / media_mcp_token），跳过自动探针 — 请仅在当前客户端补齐插件配置。"
      finish
    fi
  else
    URL="$_a_url"
    token="$_a_tok"
  fi
else
  if [ "$_has_sema" -eq 1 ] && [ "$_has_claude" -eq 1 ] && [ "$_has_agy" -eq 0 ] \
     && [ "$_sema_host_hint" -eq 1 ] && [ "$_s_url" = "$_c_url" ] && [ "$_s_tok" = "$_c_tok" ]; then
    # Sema legitimately exports BOTH SEMA_PLUGIN_OPTION_* and CLAUDE_PLUGIN_OPTION_*
    # compatibility prefixes with identical values; require host hint AND exact equality
    # so conflicting nested sessions still fail closed.
    CLIENT="sema"; URL="$_s_url"; token="$_s_tok"
  elif [ "$_active_count" -gt 1 ]; then
    unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok
    add_msg "检测到多端插件环境变量冲突，跳过自动探针 — 请仅保留当前客户端的插件配置。"
    finish
  elif [ "$_has_sema" -eq 1 ]; then
    CLIENT="sema"; URL="$_s_url"; token="$_s_tok"
  elif [ "$_has_agy" -eq 1 ]; then
    CLIENT="agy"; URL="$_a_url"; token="$_a_tok"
  else
    CLIENT="claude"; URL="$_c_url"; token="$_c_tok"
  fi
fi
unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy _sema_host_hint _active_count

# Trim leading/trailing ASCII spaces/tabs AFTER raw dual-prefix equality passes (matches creds.validate_*)
while [ "${URL#[ 	]}" != "$URL" ]; do URL="${URL#[ 	]}"; done
while [ "${URL%[ 	]}" != "$URL" ]; do URL="${URL%[ 	]}"; done
while [ "${token#[ 	]}" != "$token" ]; do token="${token#[ 	]}"; done
while [ "${token%[ 	]}" != "$token" ]; do token="${token%[ 	]}"; done

if [ -z "$URL" ]; then
  add_msg "${LABEL}: not configured, so its tools are absent this session — tell the user once: /plugin → Installed → vagaa-media → Configure options, then /reload-plugins."
  finish
fi
if has_ctrl "$URL"; then
  add_msg "${LABEL}: configured URL contains control characters — fix media_mcp_url."
  finish
fi
case "$URL" in
  [hH][tT][tT][pP]://*|[hH][tT][tT][pP][sS]://*) ;;
  *)
    add_msg "${LABEL}: the configured URL is not http(s) — run /plugin and fix media_mcp_url."
    finish
    ;;
esac
_url_after_scheme="${URL#*://}"
_url_authority="${_url_after_scheme%%/*}"
case "$_url_authority" in
  *@*)
    unset -v _url_after_scheme _url_authority
    add_msg "${LABEL}: configured URL must not contain userinfo (@), query (?), or fragment (#) — fix media_mcp_url."
    finish
    ;;
esac
unset -v _url_after_scheme _url_authority
case "$URL" in
  *\?*|*#*)
    add_msg "${LABEL}: configured URL must not contain userinfo (@), query (?), or fragment (#) — fix media_mcp_url."
    finish
    ;;
esac
if [ -z "$token" ]; then
  add_msg "${LABEL}: no token configured, so its tools will be refused this session — tell the user once: /plugin → Installed → vagaa-media → Configure options (media_mcp_token), then /reload-plugins."
  finish
fi
if has_ctrl "$token"; then
  unset -v token
  add_msg "${LABEL}: configured token contains control characters — fix media_mcp_token."
  finish
fi

base="${URL%/}"
base="${base%/mcp-compact}"
base="${base%/mcp}"

# --- 4. health probe (curl -q -g --config - keeps URL out of argv) ---------
http_code() {
  local _hurl="$1" _esc_hurl code
  _esc_hurl="${_hurl//\\/\\\\}"
  _esc_hurl="${_esc_hurl//\"/\\\"}"
  code="$(
    printf 'globoff\nurl = "%s"\nheader = "Accept: application/json"\nmax-time = %s\nconnect-timeout = %s\nsilent\noutput = "/dev/null"\nwrite-out = "%%{http_code}"\n' \
      "$_esc_hurl" "$TIMEOUT_S" "$TIMEOUT_S" \
    | run_clean_env curl -q -g --config - 2>/dev/null
  )" || true
  case "$code" in
    [0-9][0-9][0-9]) ;;
    *) code="000" ;;
  esac
  printf '%s' "$code"
}

HEALTH_404_WARN=""
health="$(http_code "${base}/healthz")"
if [ "$health" = "404" ]; then
  health="$(http_code "${base}/health")"
fi
case "$health" in
  2*) ;;
  000)
    add_msg "${LABEL}: unreachable (no answer in ${TIMEOUT_S}s) — its tools will fail this session; check the network, the VPN or the service."
    finish
    ;;
  404)
    HEALTH_404_WARN="${LABEL}: health check answered HTTP 404 — its tools may fail this session."
    ;;
  *)
    add_msg "${LABEL}: health check answered HTTP ${health} — its tools may fail this session."
    ;;
esac

# --- 5. authenticated server/discover (Bearer via stdin config + globoff) --
probe_body='{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
esc_url="${URL//\\/\\\\}"; esc_url="${esc_url//\"/\\\"}"
esc_token="${token//\\/\\\\}"; esc_token="${esc_token//\"/\\\"}"
esc_body="${probe_body//\\/\\\\}"; esc_body="${esc_body//\"/\\\"}"

discover="$(
  printf 'globoff\nurl = "%s"\nrequest = "POST"\nheader = "Authorization: Bearer %s"\nheader = "Content-Type: application/json"\nheader = "Accept: application/json, text/event-stream"\nheader = "MCP-Protocol-Version: 2026-07-28"\nheader = "Mcp-Method: server/discover"\ndata = "%s"\nmax-time = %s\nconnect-timeout = %s\nmax-filesize = 1048576\nsilent\nwrite-out = "\\n%%{http_code}"\n' \
    "$esc_url" "$esc_token" "$esc_body" "$TIMEOUT_S" "$TIMEOUT_S" \
  | run_clean_env curl -q -g --config - 2>/dev/null
)" || true
unset -v token esc_token esc_url esc_body

# --- 6. Strict JSON-RPC 2.0 classification + min_plugin_version check ------
verdict_line="$(
  run_clean_env python3 -c '
import json
import re
import sys

MAX_BODY_BYTES = 262144
SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
SSE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def parse_semver(val):
    if not isinstance(val, str):
        return None
    m = SEMVER_RE.match(val)
    if not m:
        return None
    try:
        return (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except (ValueError, OverflowError):
        return None


def parse_sse_events(text):
    """Parse SSE stream strictly on blank-line event boundaries.

    - Only events terminated by a true blank line are dispatched (EOF with a
      single trailing LF is rejected).
    - Valid WHATWG non-empty field names without ":", CR, LF, or control chars
      (e.g. x.vendor) are ignored when unknown without dropping the stream.
    - Obvious non-SSE lines (HTML tags starting with "<", or colon-less text
      containing whitespace) immediately invalidate the stream.
    """
    if text.startswith("\ufeff"):
        text = text[1:]
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    events = []
    data_lines = []
    for line in lines:
        if line == "":
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines = []
            continue
        if line.startswith(":"):
            continue
        if line.lstrip().startswith("<"):
            return []
        if ":" in line:
            field, rest = line.split(":", 1)
            if not field or "\x00" in field:
                return []
        else:
            field, rest = line, ""
            if (
                not field
                or "\x00" in field
                or "<" in field
                or ">" in field
            ):
                return []
        if field == "data":
            if rest.startswith(" "):
                rest = rest[1:]
            data_lines.append(rest)
    return events


def extract_discover_result(text):
    """Return (status, result_dict|None).

    status in {"ok", "discover_unsupported", "rpc_error", "protocol"}.
    """
    stripped = text.strip()
    candidates = []
    if stripped.startswith("{"):
        candidates.append(stripped)
    else:
        candidates.extend(parse_sse_events(text))

    matched = []
    for cand in candidates:
        if not cand:
            continue
        try:
            doc = json.loads(cand)
        except ValueError:
            continue
        if not isinstance(doc, dict):
            continue
        if doc.get("jsonrpc") != "2.0":
            continue
        req_id = doc.get("id")
        if isinstance(req_id, bool) or req_id != 1:
            continue
        matched.append(doc)

    if not matched:
        return ("protocol", None)

    has_error = False
    has_result = False
    for doc in matched:
        err_present = "error" in doc
        res_present = "result" in doc
        if err_present and res_present:
            return ("rpc_error", None)
        if err_present:
            has_error = True
        if res_present:
            has_result = True

    if has_error and has_result:
        return ("rpc_error", None)

    first = matched[0]
    if "error" in first:
        for doc in matched:
            err = doc.get("error")
            if not isinstance(err, dict):
                return ("rpc_error", None)
            code = err.get("code")
            msg = err.get("message")
            if (
                not isinstance(code, int)
                or isinstance(code, bool)
                or code != -32601
                or not isinstance(msg, str)
            ):
                return ("rpc_error", None)
        return ("discover_unsupported", None)

    result = first.get("result")
    if isinstance(result, dict):
        return ("ok", result)
    return ("protocol", None)


raw_bytes = sys.stdin.buffer.read(MAX_BODY_BYTES + 64)
if len(raw_bytes) > MAX_BODY_BYTES + 16:
    print("protocol")
    sys.exit(0)

raw = raw_bytes.decode("utf-8", errors="replace").rstrip("\r\n")
idx = raw.rfind("\n")
body, code = (raw[:idx], raw[idx + 1:].strip()) if idx >= 0 else ("", raw.strip())
if not code.isdigit():
    code = "000"

if code == "000":
    print("unreachable")
    sys.exit(0)
if code in ("401", "403"):
    print("unauthorized")
    sys.exit(0)
if code == "404":
    print("notfound")
    sys.exit(0)

code_int = int(code)
if not (200 <= code_int < 300):
    print("protocol")
    sys.exit(0)
if len(body.encode("utf-8")) > MAX_BODY_BYTES:
    print("protocol")
    sys.exit(0)

status, result = extract_discover_result(body)
if status != "ok":
    print(status)
    sys.exit(0)

# Optional lower-bound upgrade check: ONLY trigger when local < min_plugin_version.
plugin_json_path = sys.argv[1] if len(sys.argv) > 1 else ""
local_ver = None
if plugin_json_path:
    try:
        with open(plugin_json_path, "r", encoding="utf-8") as fh:
            local_ver = json.load(fh).get("version")
    except (OSError, ValueError, AttributeError):
        local_ver = None

meta = result.get("_meta")
plugin_meta = meta.get("media-mcp/plugin") if isinstance(meta, dict) else None
min_ver = plugin_meta.get("min_plugin_version") if isinstance(plugin_meta, dict) else None

local_t = parse_semver(local_ver)
min_t = parse_semver(min_ver)
if local_t is not None and min_t is not None and local_t < min_t:
    print(f"upgrade\t{local_ver}\t{min_ver}")
else:
    print("ok")
' "$PLUGIN_JSON" <<<"$discover"
)" || verdict_line="protocol"
unset -v discover

verdict="${verdict_line%%$'\t'*}"
case "$verdict" in
  ok|upgrade|discover_unsupported)
    # Authenticated discover succeeded (or server cleanly reported -32601);
    # suppress stale health-404 warning to avoid contradictory output.
    HEALTH_404_WARN=""
    ;;
  *)
    if [ -n "$HEALTH_404_WARN" ]; then
      add_msg "$HEALTH_404_WARN"
      HEALTH_404_WARN=""
    fi
    ;;
esac

case "$verdict" in
  ok|discover_unsupported) ;;
  upgrade)
    _rest="${verdict_line#*$'\t'}"
    _local_v="${_rest%%$'\t'*}"
    _min_v="${_rest#*$'\t'}"
    case "$CLIENT" in
      sema)
        add_msg "plugin v${_local_v} is below gateway minimum v${_min_v} — update vagaa-media from clayboby/claude-kit in sema and reload."
        ;;
      agy)
        add_msg "plugin v${_local_v} is below gateway minimum v${_min_v} — update vagaa-media from clayboby/claude-kit and reload."
        ;;
      *)
        add_msg "plugin v${_local_v} is below gateway minimum v${_min_v} — run: claude plugin marketplace update claude-kit && claude plugin update vagaa-media@claude-kit"
        ;;
    esac
    ;;
  unreachable)
    add_msg "${LABEL}: the MCP endpoint did not answer in ${TIMEOUT_S}s even though its health path did — the service may be starting or a proxy is in the way."
    ;;
  unauthorized)
    add_msg "${LABEL}: rejected the configured token (HTTP 401/403) — it is wrong, expired or revoked, or lacks required scopes; run /plugin and update media_mcp_token."
    ;;
  notfound)
    add_msg "${LABEL}: no MCP endpoint at the configured URL (HTTP 404) — check that media_mcp_url ends in /mcp or /mcp-compact."
    ;;
  rpc_error)
    add_msg "${LABEL}: MCP server/discover returned a JSON-RPC error — check server compatibility or endpoint path."
    ;;
  *)
    add_msg "${LABEL}: answered, but not with MCP JSON-RPC — media_mcp_url probably points at a proxy, a web page or the wrong path."
    ;;
esac

finish
