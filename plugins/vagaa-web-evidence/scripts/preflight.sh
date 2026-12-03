#!/usr/bin/env bash
# SessionStart hook for vagaa-web-evidence (compatible with macOS /bin/bash 3.2).
#
# Two probes, 3s each, both safe to fail:
#   1. the router's health path, derived from the configured MCP URL;
#   2. one authenticated MCP `server/discover` call with strict JSON-RPC 2.0
#      validation.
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
  TIMEOUT_S PLUGIN_NAME LABEL _fn_list _fn _fn_rem _scrub_list _scrub_rem _scrub_n _scrub_sentinel \
  _has_claude _has_sema _has_agy _active_count \
  _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof \
  HOST_PROTOCOL URL token PROFILE esc_url esc_token esc_body probe_body \
  base health HEALTH_404_WARN discover verdict MSG_BUF PLUGIN_HOST 2>/dev/null || true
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
PLUGIN_NAME="vagaa-web-evidence"
LABEL="web-evidence router"

plugin_read_opt() {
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
set +u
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

_c_url=""; _c_tok=""; _c_prof=""
_s_url=""; _s_tok=""; _s_prof=""
_a_url=""; _a_tok=""; _a_prof=""
plugin_read_opt _c_url CLAUDE_PLUGIN_OPTION_ NOLE_MCP_URL nole_mcp_url
plugin_read_opt _c_tok CLAUDE_PLUGIN_OPTION_ NOLE_CREDENTIAL nole_credential
plugin_read_opt _c_prof CLAUDE_PLUGIN_OPTION_ PROFILE profile
plugin_read_opt _s_url SEMA_PLUGIN_OPTION_ NOLE_MCP_URL nole_mcp_url
plugin_read_opt _s_tok SEMA_PLUGIN_OPTION_ NOLE_CREDENTIAL nole_credential
plugin_read_opt _s_prof SEMA_PLUGIN_OPTION_ PROFILE profile
plugin_read_opt _a_url AGY_PLUGIN_OPTION_ NOLE_MCP_URL nole_mcp_url
plugin_read_opt _a_tok AGY_PLUGIN_OPTION_ NOLE_CREDENTIAL nole_credential
plugin_read_opt _a_prof AGY_PLUGIN_OPTION_ PROFILE profile

if ! plugin_scrub_all_opts; then
  unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof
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

# --- 1. Detect agy SessionStart JSON protocol via fail-closed 3-state stdin -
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
    unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof _has_claude _has_sema _has_agy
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
  unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof token esc_token 2>/dev/null || true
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

# --- 2. Bind unique host prefix (no cross-host credential mixing) ----------
URL=""
token=""
PROFILE=""
_active_count=$((_has_claude + _has_sema + _has_agy))

if [ "$HOST_PROTOCOL" = "agy" ]; then
  if [ "$_active_count" -gt 1 ]; then
    if [ -n "$_a_url" ] && [ -n "$_a_tok" ]; then
      URL="$_a_url"
      token="$_a_tok"
      PROFILE="$_a_prof"
    else
      unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof
      add_msg "检测到多端插件环境变量冲突（agy 未完整配置 nole_mcp_url / nole_credential），跳过自动探针 — 请仅在当前客户端补齐插件配置。"
      finish
    fi
  else
    URL="$_a_url"
    token="$_a_tok"
    PROFILE="$_a_prof"
  fi
else
  if [ "$_active_count" -gt 1 ]; then
    unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof
    add_msg "检测到多端插件环境变量冲突，跳过自动探针 — 请仅保留当前客户端的插件配置。"
    finish
  elif [ "$_has_sema" -eq 1 ]; then
    URL="$_s_url"; token="$_s_tok"; PROFILE="$_s_prof"
  elif [ "$_has_agy" -eq 1 ]; then
    URL="$_a_url"; token="$_a_tok"; PROFILE="$_a_prof"
  else
    URL="$_c_url"; token="$_c_tok"; PROFILE="$_c_prof"
  fi
fi
unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof _has_claude _has_sema _has_agy _active_count

if [ -z "$URL" ]; then
  add_msg "${LABEL}: not configured, so its tools are absent this session — tell the user once: /plugin → Installed → vagaa-web-evidence → Configure options, then /reload-plugins."
  finish
fi
if has_ctrl "$URL"; then
  add_msg "${LABEL}: configured URL contains control characters — fix nole_mcp_url."
  finish
fi
case "$URL" in
  http://*|https://*) ;;
  *)
    add_msg "${LABEL}: the configured URL is not http(s) — run /plugin and fix nole_mcp_url."
    finish
    ;;
esac
case "$URL" in
  *@*|*\?*|*#*)
    add_msg "${LABEL}: configured URL must not contain userinfo (@), query (?), or fragment (#) — fix nole_mcp_url."
    finish
    ;;
esac
if [ -z "$token" ]; then
  add_msg "${LABEL}: no credential configured, so its tools will be refused this session — tell the user once: /plugin → Installed → vagaa-web-evidence → Configure options (credential), then /reload-plugins."
  finish
fi
if has_ctrl "$token"; then
  unset -v token
  add_msg "${LABEL}: configured credential contains control characters — fix nole_credential."
  finish
fi

base="${URL%/}"
base="${base%/mcp-compact}"
base="${base%/mcp}"

# --- 3. health probe (curl -q -g --config - keeps URL out of argv) ---------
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
health="$(http_code "${base}/health")"
if [ "$health" = "404" ]; then
  health="$(http_code "${base}/healthz")"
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

# --- 4. authenticated server/discover (Bearer via stdin config + globoff) --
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

# --- 5. Strict JSON-RPC 2.0 classification ---------------------------------
verdict="$(
  run_clean_env python3 -c '
import json
import re
import sys

MAX_BODY_BYTES = 262144
SSE_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def parse_sse_events(text):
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


def classify_body(text):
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
        return "protocol"

    has_error = False
    has_result = False
    for doc in matched:
        err_present = "error" in doc
        res_present = "result" in doc
        if err_present and res_present:
            return "rpc_error"
        if err_present:
            has_error = True
        if res_present:
            has_result = True

    if has_error and has_result:
        return "rpc_error"

    first = matched[0]
    if "error" in first:
        for doc in matched:
            err = doc.get("error")
            if not isinstance(err, dict):
                return "rpc_error"
            code = err.get("code")
            msg = err.get("message")
            if (
                not isinstance(code, int)
                or isinstance(code, bool)
                or code != -32601
                or not isinstance(msg, str)
            ):
                return "rpc_error"
        return "discover_unsupported"

    if isinstance(first.get("result"), dict):
        return "ok"
    return "protocol"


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
elif code in ("401", "403"):
    print("unauthorized")
elif code == "404":
    print("notfound")
elif 200 <= int(code) < 300 and len(body.encode("utf-8")) <= MAX_BODY_BYTES:
    print(classify_body(body))
else:
    print("protocol")
' <<<"$discover"
)" || verdict="protocol"
unset -v discover

case "$verdict" in
  ok|discover_unsupported)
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
  unreachable)
    add_msg "${LABEL}: the MCP endpoint did not answer in ${TIMEOUT_S}s even though its health path did — the service may be starting or a proxy is in the way."
    ;;
  unauthorized)
    add_msg "${LABEL}: rejected the configured credential (HTTP 401/403). 直连填服务令牌,公网填网关密钥,不可互换 — with profile=lan nole_credential must be the router service token, with profile=public the gateway API key; run /plugin and update it."
    ;;
  notfound)
    add_msg "${LABEL}: no MCP endpoint at the configured URL (HTTP 404) — check that nole_mcp_url ends in /mcp-compact (one tool) or /mcp (six tools)."
    ;;
  rpc_error)
    add_msg "${LABEL}: MCP server/discover returned a JSON-RPC error — check server compatibility or endpoint path."
    ;;
  *)
    add_msg "${LABEL}: answered, but not with MCP JSON-RPC — nole_mcp_url probably points at the REST API, a proxy or the wrong path."
    ;;
esac

# --- 6. profile sanity note ------------------------------------------------
if [ "$verdict" = "ok" ] || [ "$verdict" = "discover_unsupported" ]; then
  case "$PROFILE" in
    lan|public) ;;
    "")
      add_msg "note: profile is not set. Set it to lan (direct address, router service token) or public (gateway address, gateway API key) so this check can name the right credential."
      ;;
    *)
      add_msg "note: profile is neither lan nor public — set one of those two values."
      ;;
  esac
  case "$PROFILE:$URL" in
    public:http://*)
      add_msg "note: profile is public but the URL is plain http — a gateway address should be https."
      ;;
  esac
fi

finish
