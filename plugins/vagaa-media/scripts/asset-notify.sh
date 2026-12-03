#!/usr/bin/env bash
# PostToolUse hook for the media *_fetch and tts tools (macOS /bin/bash 3.2 safe).
#
# Emits the stable asset-library URLs of whatever was just fetched or synthesized
# as hookSpecificOutput.additionalContext — a PostToolUse hook's plain stdout
# does NOT reach the model, only that field does.
#
# Trust boundary:
#   - Locks a single host option prefix (CLAUDE_PLUGIN_OPTION_,
#     SEMA_PLUGIN_OPTION_, or AGY_PLUGIN_OPTION_); refuses on ambiguity.
#   - Unconditionally unsets ALL variables under all three prefixes BEFORE
#     starting python3, passing only a single non-sensitive GATEWAY_ORIGIN.
#   - Caps stdin at 2 MiB before JSON parsing.
#   - Enforces a second-layer tool_name whitelist (7 tools on approved server
#     prefixes only) inside the script, matching hooks/hooks.json.
#   - Only relays URLs matching the exact gateway origin and strict path
#     ^/assets/[A-Za-z0-9_-]{6,64}$ (no trailing segments, query, fragment,
#     userinfo, or control chars); rejects isError and incomplete/pending TTS;
#     preserves storyboard_fetch shots[] and director/workflow artifacts[];
#     caps at 5 URLs and 1 KB total.
#
# Dependencies: bash (3.2+), python3.
set -euo pipefail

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

_c_url=""; _s_url=""; _a_url=""
plugin_read_opt _c_url CLAUDE_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _s_url SEMA_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
plugin_read_opt _a_url AGY_PLUGIN_OPTION_ MEDIA_MCP_URL media_mcp_url
_explicit_host="${PLUGIN_HOST:-}"

if ! plugin_scrub_all_opts; then
  exit 0
fi

RAW_URL=""
_active_count=$((_has_claude + _has_sema + _has_agy))
case "$_explicit_host" in
  claude) RAW_URL="$_c_url" ;;
  sema) RAW_URL="$_s_url" ;;
  agy) RAW_URL="$_a_url" ;;
  *)
    if [ "$_active_count" -ne 1 ]; then
      exit 0
    elif [ "$_has_sema" -eq 1 ]; then
      RAW_URL="$_s_url"
    elif [ "$_has_agy" -eq 1 ]; then
      RAW_URL="$_a_url"
    else
      RAW_URL="$_c_url"
    fi
    ;;
esac
unset -v _c_url _s_url _a_url _has_claude _has_sema _has_agy _active_count _explicit_host

if [ -z "$RAW_URL" ] || has_ctrl "$RAW_URL"; then
  exit 0
fi

GATEWAY_ORIGIN="$RAW_URL" python3 -c '
import json
import os
import re
import sys
from urllib.parse import urlsplit

MAX_STDIN_BYTES = 2 * 1024 * 1024
MAX_URLS = 5
MAX_TOTAL_BYTES = 1024
ASSET_PATH = re.compile(r"^/assets/[A-Za-z0-9_-]{6,64}$")
ALLOWED_TOOL_RE = re.compile(
    r"^mcp__(plugin_vagaa-media_media|media)__(video_fetch|image_fetch|music_fetch|storyboard_fetch|director_fetch|workflow_fetch|tts)$"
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
    if parts.username or parts.password:
        return None
    host = (parts.hostname or "").lower()
    if not host:
        return None
    try:
        port = str(parts.port) if parts.port else DEFAULT_PORTS[scheme]
    except ValueError:
        return None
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
    """Unwrap only known MCP tool_response shapes; never recurse into arbitrary fields."""
    results = []
    if isinstance(tool_response, dict):
        if tool_response.get("isError") is True:
            return results
        unwrapped_wrapper = False
        structured = tool_response.get("structuredContent")
        if isinstance(structured, dict):
            unwrapped_wrapper = True
            if structured.get("isError") is not True:
                results.append(structured)
        content = tool_response.get("content")
        if isinstance(content, list):
            unwrapped_wrapper = True
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    obj = parse_json_object(block.get("text"))
                    if obj is not None and obj.get("isError") is not True:
                        results.append(obj)
        if not unwrapped_wrapper:
            results.append(tool_response)
    elif isinstance(tool_response, list):
        for item in tool_response:
            if not isinstance(item, dict) or item.get("isError") is True:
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
        val = doc.get("asset_url")
        if isinstance(val, str) and val.strip():
            out.append(val.strip())
        return out

    val = doc.get("asset_url")
    if isinstance(val, str) and val.strip():
        out.append(val.strip())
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
                    ev = entry.get("asset_url")
                    if isinstance(ev, str) and ev.strip():
                        out.append(ev.strip())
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
        break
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
