#!/usr/bin/env bash
# SessionStart hook for vagaa-media (compatible with macOS /bin/bash 3.2).
#
# Two probes, 3s each, both safe to fail:
#   1. the gateway's health path, derived from the configured MCP URL;
#   2. one authenticated MCP `server/discover` call (strict JSON-RPC 2.0
#      validation + optional `min_plugin_version` lower-bound upgrade check).
#
# Security & multi-host invariants:
#   - Locks a single host option prefix (CLAUDE_PLUGIN_OPTION_,
#     SEMA_PLUGIN_OPTION_, or AGY_PLUGIN_OPTION_); refuses credentialed probes
#     on ambiguous multi-prefix nested sessions.
#   - Rejects URLs or tokens containing control characters.
#   - Unconditionally unsets ALL variables under all three prefixes BEFORE
#     spawning any child process (including the first curl or python3).
#   - Passes `-q` as curl's first flag and sends Bearer only via curl stdin.
#   - Adapts stdout to `agy` SessionStart JSON protocol when stdin JSON
#     contains `"conversationId"` ({} when healthy, injectSteps on warning).
#
# Dependencies: bash (3.2+), curl, python3.
set -euo pipefail

TIMEOUT_S=3
PLUGIN_NAME="vagaa-media"
LABEL="media gateway"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd -P)"
PLUGIN_ROOT="$(cd "$SCRIPT_DIR/.." && pwd -P)"
PLUGIN_JSON="$PLUGIN_ROOT/.claude-plugin/plugin.json"

# --- 0. Bounded non-blocking stdin read (pure bash, zero child processes) --
STDIN_DATA=""
if [ ! -t 0 ]; then
  IFS= read -r -t 1 -n 65536 -d "" STDIN_DATA || true
fi

# --- 1. Snapshot candidate prefixes & scrub ALL plugin options IMMEDIATELY -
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

_c_url=""; _c_tok=""
_s_url=""; _s_tok=""
_a_url=""; _a_tok=""
plugin_read_opt _c_url CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _c_tok CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token
plugin_read_opt _s_url SEMA_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _s_tok SEMA_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token
plugin_read_opt _a_url AGY_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _a_tok AGY_PLUGIN_OPTION_ MEDIA_MCP_TOKEN media_mcp_token

_explicit_host="${PLUGIN_HOST:-}"

if ! plugin_scrub_all_opts; then
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok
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
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok token esc_token 2>/dev/null || true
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
CLIENT="claude"
URL=""
token=""
_active_count=$((_has_claude + _has_sema + _has_agy))

case "$_explicit_host" in
  claude)
    CLIENT="claude"; URL="$_c_url"; token="$_c_tok"
    ;;
  sema)
    CLIENT="sema"; URL="$_s_url"; token="$_s_tok"
    ;;
  agy)
    CLIENT="agy"; URL="$_a_url"; token="$_a_tok"
    ;;
  *)
    if [ "$_active_count" -gt 1 ]; then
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
    ;;
esac
unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy _active_count _explicit_host

if [ -z "$URL" ]; then
  add_msg "${LABEL}: not configured, so its tools are absent this session — tell the user once: /plugin → Installed → vagaa-media → Configure options, then /reload-plugins."
  finish
fi
if has_ctrl "$URL"; then
  add_msg "${LABEL}: configured URL contains control characters — fix media_mcp_url."
  finish
fi
case "$URL" in
  http://*|https://*) ;;
  *)
    add_msg "${LABEL}: the configured URL is not http(s) — run /plugin and fix media_mcp_url."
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

# --- 6. Strict JSON-RPC 2.0 classification + min_plugin_version check ------
verdict_line="$(
  python3 -c '
import json
import re
import sys

MAX_BODY_BYTES = 262144
SEMVER_RE = re.compile(r"^([0-9]+)\.([0-9]+)\.([0-9]+)$")


def parse_semver(val):
    if not isinstance(val, str):
        return None
    m = SEMVER_RE.match(val)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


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


def extract_discover_result(text):
    """Return ("ok", result_dict) | ("rpc_error", None) | ("protocol", None)."""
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
        result = doc.get("result")
        if isinstance(result, dict):
            return ("ok", result)
    return ("rpc_error" if saw_rpc_error else "protocol", None)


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
  ok) ;;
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
