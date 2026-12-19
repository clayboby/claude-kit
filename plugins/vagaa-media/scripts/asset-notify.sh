#!/usr/bin/env bash
# PostToolUse hook for the media *_fetch and tts tools (macOS /bin/bash 3.2 safe).
#
# Emits the stable asset-library URLs of whatever was just fetched or synthesized
# as hookSpecificOutput.additionalContext — a PostToolUse hook's plain stdout
# does NOT reach the model, only that field does.
#
# Trust boundary:
#   - Disables inherited allexport (`set +a`), strips export attributes on
#     internal variables, unconditionally unsets ALL variables under
#     CLAUDE_PLUGIN_OPTION_ / SEMA_PLUGIN_OPTION_ / AGY_PLUGIN_OPTION_ using
#     pure Bash built-ins BEFORE spawning python3, and scrubs every
#     non-allowlisted exported variable and exported Bash function at top level
#     (`builtin compgen -A function` + `builtin compgen -e`, zero external
#     `env` wrapper) before passing only the scrubbed `GATEWAY_ORIGIN`.
#   - Never trusts inherited PLUGIN_HOST; requires exactly one active prefix.
#   - Strips path, query, and fragment in pure Bash and rejects any userinfo
#     ('@') before passing only scheme://host[:port] via GATEWAY_ORIGIN.
#   - Caps stdin at 2 MiB before JSON parsing.
#   - Enforces a second-layer tool_name whitelist (7 tools on approved server
#     prefixes only, \Z-anchored) inside the script, matching hooks/hooks.json.
#   - Treats structuredContent as authoritative whenever the key is present
#     (including null/list/non-dict or isError=true — never falls back to
#     content[].text).
#   - Only relays URLs matching the exact gateway origin and strict path
#     ^/assets/[A-Za-z0-9_-]{6,64}\Z (no trailing segments, query/fragment
#     including bare '?' or '#', userinfo, port :0, or control chars); rejects
#     incomplete/pending TTS; preserves storyboard_fetch shots[] and
#     director/workflow artifacts[]; caps at 5 URLs and 1 KB total (continuing
#     past oversized candidates).
#
# Dependencies: bash (3.2+), python3.
set +a
set -euo pipefail

# --- 0. Strip inherited export flags & scrub ALL plugin options IMMEDIATELY -
export -n \
  _has_claude _has_sema _has_agy _sema_host_hint _active_count _fn_list _fn _fn_rem _scrub_list _scrub_rem _scrub_n _scrub_sentinel \
  _c_url _s_url _a_url _scheme_raw _scheme _rest _auth \
  RAW_URL CLEAN_ORIGIN GATEWAY_ORIGIN PLUGIN_HOST token 2>/dev/null || true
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

has_ctrl() {
  local LC_ALL=C
  case "$1" in
    *[[:cntrl:]]*) return 0 ;;
    *) return 1 ;;
  esac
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

# Require unambiguous host prefix (allow sema's standard dual SEMA_* + CLAUDE_* export
# ONLY when sema host hint is present AND URL/token match identically; fail closed on conflict).
RAW_URL=""
_active_count=$((_has_claude + _has_sema + _has_agy))
if [ "$_has_sema" -eq 1 ] && [ "$_has_claude" -eq 1 ] && [ "$_has_agy" -eq 0 ] \
   && [ "$_sema_host_hint" -eq 1 ] && [ "$_s_url" = "$_c_url" ] && [ "$_s_tok" = "$_c_tok" ]; then
  RAW_URL="$_s_url"
elif [ "$_active_count" -ne 1 ]; then
  unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy _sema_host_hint _active_count
  exit 0
elif [ "$_has_sema" -eq 1 ]; then
  RAW_URL="$_s_url"
elif [ "$_has_agy" -eq 1 ]; then
  RAW_URL="$_a_url"
else
  RAW_URL="$_c_url"
fi
unset -v _c_url _c_tok _s_url _s_tok _a_url _a_tok _has_claude _has_sema _has_agy _sema_host_hint _active_count

if [ -z "$RAW_URL" ] || has_ctrl "$RAW_URL"; then
  unset -v RAW_URL
  exit 0
fi

# Trim leading/trailing ASCII spaces and strip to pure scheme://host[:port]
# in pure Bash so userinfo/path/query/fragment NEVER enter python3 env.
while [ "${RAW_URL# }" != "$RAW_URL" ]; do RAW_URL="${RAW_URL# }"; done
while [ "${RAW_URL% }" != "$RAW_URL" ]; do RAW_URL="${RAW_URL% }"; done

_scheme_raw="${RAW_URL%%://*}"
if [ "$_scheme_raw" = "$RAW_URL" ]; then
  unset -v RAW_URL _scheme_raw
  exit 0
fi
_rest="${RAW_URL#*://}"
case "$_scheme_raw" in
  [Hh][Tt][Tt][Pp]) _scheme="http" ;;
  [Hh][Tt][Tt][Pp][Ss]) _scheme="https" ;;
  *)
    unset -v RAW_URL _scheme_raw _rest
    exit 0
    ;;
esac

_auth="${_rest%%/*}"
_auth="${_auth%%\?*}"
_auth="${_auth%%#*}"
case "$_auth" in
  ""|*@*)
    unset -v RAW_URL _scheme_raw _scheme _rest _auth
    exit 0
    ;;
esac

CLEAN_ORIGIN="${_scheme}://${_auth}"
unset -v RAW_URL _scheme_raw _scheme _rest _auth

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

GATEWAY_ORIGIN="$CLEAN_ORIGIN" python3 -c '
import json
import os
import re
import sys
from urllib.parse import urlsplit

MAX_STDIN_BYTES = 2 * 1024 * 1024
MAX_URLS = 5
MAX_TOTAL_BYTES = 1024
ASSET_PATH = re.compile(r"^/assets/[A-Za-z0-9_-]{6,64}\Z")
ALLOWED_TOOL_RE = re.compile(
    r"^mcp__(plugin_vagaa-media_media|media)__(video_fetch|image_fetch|music_fetch|storyboard_fetch|director_fetch|workflow_fetch|tts)\Z"
)
CONTROL = re.compile(r"[\x00-\x1f\x7f]")
DEFAULT_PORTS = {"http": "80", "https": "443"}


def origin(url):
    """Scheme + host + explicit port, or None when the URL is unusable."""
    if not isinstance(url, str) or CONTROL.search(url):
        return None
    try:
        parts = urlsplit(url.strip())
    except ValueError:
        return None
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return None
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port_num = parts.port
    except ValueError:
        return None
    if port_num is not None:
        if port_num <= 0 or port_num > 65535:
            return None
        port = str(port_num)
    else:
        port = DEFAULT_PORTS[scheme]
    return scheme + "://" + host + ":" + port


def parse_json_object(text):
    """Parse a JSON string only when the entire string is a JSON object."""
    if not isinstance(text, str):
        return None
    s = text.strip()
    if not s.startswith("{"):
        return None
    try:
        obj = json.loads(s)
    except (ValueError, TypeError):
        return None
    return obj if isinstance(obj, dict) else None


def unwrap_mcp_results(tool_response):
    """Unwrap only known MCP tool_response shapes; never recurse into arbitrary fields.

    Whenever the structuredContent key is present, it is authoritative:
      - only a dict with isError is not True is unwrapped;
      - null, list, non-dict, or isError == True returns [] immediately;
      - content[].text is NEVER unwrapped as a fallback when structuredContent exists.
    """
    results = []
    if isinstance(tool_response, dict):
        if tool_response.get("isError") is True:
            return results
        if "structuredContent" in tool_response:
            structured = tool_response["structuredContent"]
            if isinstance(structured, dict) and structured.get("isError") is not True:
                return [structured]
            return []
        content = tool_response.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    obj = parse_json_object(block.get("text"))
                    if obj is not None and obj.get("isError") is not True:
                        results.append(obj)
            return results
        results.append(tool_response)
    elif isinstance(tool_response, list):
        for item in tool_response:
            if not isinstance(item, dict) or item.get("isError") is True:
                continue
            if "structuredContent" in item:
                structured = item["structuredContent"]
                if isinstance(structured, dict) and structured.get("isError") is not True:
                    results.append(structured)
                continue
            if item.get("type") == "text" and isinstance(item.get("text"), str):
                obj = parse_json_object(item.get("text"))
                if obj is not None and obj.get("isError") is not True:
                    results.append(obj)
            else:
                results.append(item)
    return results


def parse_allowed_tool(tool_name):
    if not isinstance(tool_name, str) or not tool_name:
        return None
    m = ALLOWED_TOOL_RE.match(tool_name)
    if not m:
        return None
    return m.group(2)


def _clean_candidate_url(val):
    """Return ASCII-space-trimmed URL, rejecting any control characters (including trailing \\n)."""
    if not isinstance(val, str) or CONTROL.search(val):
        return None
    trimmed = val.strip(" ")
    return trimmed if trimmed else None


def extract_asset_urls(doc, tool_short):
    """Extract documented top-level artifact asset_url fields for the 7 allowed tools."""
    out = []
    if doc.get("isError") is True:
        return out
    if tool_short == "tts":
        status = doc.get("status")
        if status is not None and (not isinstance(status, str) or status.strip().lower() != "completed"):
            return out
        if doc.get("done") is False or doc.get("asset_pending") is True:
            return out
        val = _clean_candidate_url(doc.get("asset_url"))
        if val:
            out.append(val)
        return out

    val = _clean_candidate_url(doc.get("asset_url"))
    if val:
        out.append(val)
    list_keys = ()
    if tool_short == "storyboard_fetch":
        list_keys = ("shots",)
    elif tool_short in ("director_fetch", "workflow_fetch"):
        list_keys = ("artifacts",)
    for list_key in list_keys:
        entries = doc.get(list_key)
        if isinstance(entries, list):
            for entry in entries:
                if isinstance(entry, dict):
                    ev = _clean_candidate_url(entry.get("asset_url"))
                    if ev:
                        out.append(ev)
    return out


trusted = origin(os.environ.get("GATEWAY_ORIGIN", ""))
if trusted is None:
    sys.exit(0)

raw_bytes = sys.stdin.buffer.read(MAX_STDIN_BYTES + 1)
if not raw_bytes or len(raw_bytes) > MAX_STDIN_BYTES:
    sys.exit(0)

try:
    payload = json.loads(raw_bytes.decode("utf-8"))
except (UnicodeDecodeError, ValueError, TypeError):
    sys.exit(0)
if not isinstance(payload, dict):
    sys.exit(0)

tool_short = parse_allowed_tool(payload.get("tool_name"))
if tool_short is None:
    sys.exit(0)

candidates = []
for doc in unwrap_mcp_results(payload.get("tool_response")):
    candidates.extend(extract_asset_urls(doc, tool_short))

accepted = []
seen = set()
budget = MAX_TOTAL_BYTES
for url in candidates:
    if len(accepted) >= MAX_URLS or url in seen:
        continue
    if origin(url) != trusted:
        continue
    if "?" in url or "#" in url:
        continue
    try:
        parts = urlsplit(url)
    except ValueError:
        continue
    if parts.query or parts.fragment:
        continue
    if not ASSET_PATH.match(parts.path):
        continue
    line = "作品记录（需鉴权；浏览器请用 fetch 的 url）:" + url
    cost = len(line.encode("utf-8")) + 1
    if cost > budget:
        continue
    budget -= cost
    seen.add(url)
    accepted.append(line)

if not accepted:
    sys.exit(0)

print(json.dumps({
    "hookSpecificOutput": {
        "hookEventName": "PostToolUse",
        "additionalContext": "\n".join(accepted),
    }
}, ensure_ascii=False))
' || true

exit 0
