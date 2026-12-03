#!/usr/bin/env bash
# SessionStart hook for vagaa-web-evidence (compatible with macOS /bin/bash 3.2).
#
# Two probes, 3s each, both safe to fail:
#   1. the router's health path, derived from the configured MCP URL;
#   2. one authenticated MCP `server/discover` call with strict JSON-RPC 2.0
#      validation.
#
# Security & multi-host invariants:
#   - Locks a single host option prefix (CLAUDE_PLUGIN_OPTION_,
#     SEMA_PLUGIN_OPTION_, or AGY_PLUGIN_OPTION_); refuses credentialed probes
#     on ambiguous multi-prefix nested sessions.
#   - Rejects URLs or credentials containing control characters.
#   - Unconditionally unsets ALL variables under all three prefixes BEFORE
#     spawning any child process (including the first curl or python3).
#   - Passes `-q` as curl's first flag and sends Bearer only via curl stdin.
#   - Adapts stdout to `agy` SessionStart JSON protocol when stdin JSON
#     contains `"conversationId"` ({} when healthy, injectSteps on warning).
#
# Dependencies: bash (3.2+), curl, python3.
set -euo pipefail

TIMEOUT_S=3
PLUGIN_NAME="vagaa-web-evidence"
LABEL="web-evidence router"

# --- 0. Bounded non-blocking stdin read (pure bash, zero child processes) --
STDIN_DATA=""
if [ ! -t 0 ]; then
  IFS= read -r -t 1 -n 65536 -d "" STDIN_DATA || true
fi

# --- 1. Snapshot candidate prefixes & scrub ALL plugin options IMMEDIATELY -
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

_explicit_host="${PLUGIN_HOST:-}"

if ! plugin_scrub_all_opts; then
  unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof
  printf '[%s] %s: failed to clear plugin environment variables — skipping probe.\n' "$PLUGIN_NAME" "$LABEL"
  exit 0
fi

# --- 2. Detect agy SessionStart JSON protocol (after env scrub!) -----------
HOST_PROTOCOL="text"
case "$STDIN_DATA" in
  *conversationId*)
    if python3 -c 'import json, sys; d = json.loads(sys.argv[1]); sys.exit(0 if isinstance(d, dict) and "conversationId" in d else 1)' "$STDIN_DATA" 2>/dev/null; then
      HOST_PROTOCOL="agy"
      _explicit_host="agy"
    fi
    ;;
esac
unset -v STDIN_DATA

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
      python3 -c 'import json, sys; print(json.dumps({"injectSteps": [{"systemMessage": {"systemMessage": sys.argv[1]}}]}, ensure_ascii=False))' "$MSG_BUF"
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
URL=""
token=""
PROFILE=""
_active_count=$((_has_claude + _has_sema + _has_agy))

case "$_explicit_host" in
  claude)
    URL="$_c_url"; token="$_c_tok"; PROFILE="$_c_prof"
    ;;
  sema)
    URL="$_s_url"; token="$_s_tok"; PROFILE="$_s_prof"
    ;;
  agy)
    URL="$_a_url"; token="$_a_tok"; PROFILE="$_a_prof"
    ;;
  *)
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
    ;;
esac
unset -v _c_url _c_tok _c_prof _s_url _s_tok _s_prof _a_url _a_tok _a_prof _has_claude _has_sema _has_agy _active_count _explicit_host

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

# --- 4. health probe (curl -q ignores ~/.curlrc) ---------------------------
http_code() {
  local code
  code="$(curl -q -s -o /dev/null -w '%{http_code}' \
    --max-time "$TIMEOUT_S" --connect-timeout "$TIMEOUT_S" \
    -H 'Accept: application/json' "$1" 2>/dev/null)" || true
  case "$code" in
    [0-9][0-9][0-9]) ;;
    *) code="000" ;;
  esac
  printf '%s' "$code"
}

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
  *)
    add_msg "${LABEL}: health check answered HTTP ${health} — its tools may fail this session."
    ;;
esac

# --- 5. authenticated server/discover (Bearer via stdin config only) -------
probe_body='{"jsonrpc":"2.0","id":1,"method":"server/discover","params":{"_meta":{"io.modelcontextprotocol/protocolVersion":"2026-07-28","io.modelcontextprotocol/clientCapabilities":{}}}}'
esc_url="${URL//\\/\\\\}"; esc_url="${esc_url//\"/\\\"}"
esc_token="${token//\\/\\\\}"; esc_token="${esc_token//\"/\\\"}"
esc_body="${probe_body//\\/\\\\}"; esc_body="${esc_body//\"/\\\"}"

discover="$(
  printf 'url = "%s"\nrequest = "POST"\nheader = "Authorization: Bearer %s"\nheader = "Content-Type: application/json"\nheader = "Accept: application/json, text/event-stream"\nheader = "MCP-Protocol-Version: 2026-07-28"\nheader = "Mcp-Method: server/discover"\ndata = "%s"\nmax-time = %s\nconnect-timeout = %s\nmax-filesize = 1048576\nsilent\nwrite-out = "\\n%%{http_code}"\n' \
    "$esc_url" "$esc_token" "$esc_body" "$TIMEOUT_S" "$TIMEOUT_S" \
  | curl -q --config - 2>/dev/null
)" || true
unset -v token esc_token esc_url esc_body

# --- 6. Strict JSON-RPC 2.0 classification ---------------------------------
verdict="$(
  python3 -c '
import json
import sys

MAX_BODY_BYTES = 262144


def parse_sse_events(text):
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    events = []
    data_lines = []
    saw_field = False
    for line in normalized.split("\n"):
        if line == "":
            if data_lines:
                events.append("\n".join(data_lines))
                data_lines = []
            continue
        if line.startswith(":"):
            saw_field = True
            continue
        if ":" in line:
            field, rest = line.split(":", 1)
        else:
            field, rest = line, ""
        if field not in ("event", "data", "id", "retry"):
            return []
        saw_field = True
        if field == "data":
            if rest.startswith(" "):
                rest = rest[1:]
            data_lines.append(rest)
    if data_lines:
        events.append("\n".join(data_lines))
    return events if saw_field else []


def classify_body(text):
    stripped = text.strip()
    candidates = []
    if stripped.startswith("{"):
        candidates.append(stripped)
    else:
        candidates.extend(parse_sse_events(text))

    saw_rpc_error = False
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
        if "error" in doc:
            saw_rpc_error = True
            continue
        if isinstance(doc.get("result"), dict):
            return "ok"
    return "rpc_error" if saw_rpc_error else "protocol"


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
  ok) ;;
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

# --- 7. profile sanity note ------------------------------------------------
if [ "$verdict" = "ok" ]; then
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
