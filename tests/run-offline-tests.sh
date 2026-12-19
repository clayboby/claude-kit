#!/usr/bin/env bash
# Offline test suite for the claude-kit plugins.
#
# Nothing here touches a real endpoint: every request goes to a stub HTTP server
# on 127.0.0.1:8792 started by this script. Run from anywhere:
#
#   /bin/bash tests/run-offline-tests.sh
#
# Dependencies: bash (compatible with macOS /bin/bash 3.2), curl, python3.
set -uo pipefail

BASH_BIN="${BASH:-/bin/bash}"
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
MEDIA="$REPO/plugins/vagaa-media"
WEB="$REPO/plugins/vagaa-web-evidence"
STUB_PORT=8792
STUB="http://127.0.0.1:${STUB_PORT}"
SECRET="stub-credential-must-never-appear"

pass=0
fail=0
skip=0

ok() { printf '  ok    %s\n' "$1"; pass=$((pass + 1)); }
sk() { printf '  SKIP  %s (%s)\n' "$1" "$2"; skip=$((skip + 1)); }
no() { printf '  FAIL  %s\n' "$1"; printf '        expected: %s\n        actual:   %s\n' "$2" "$3"; fail=$((fail + 1)); }

expect_eq() { # name expected actual
  if [ "$2" = "$3" ]; then ok "$1"; else no "$1" "$2" "$3"; fi
}
expect_contains() { # name needle haystack
  case "$3" in *"$2"*) ok "$1" ;; *) no "$1" "contains: $2" "$3" ;; esac
}
expect_empty() { # name actual
  if [ -z "$2" ]; then ok "$1"; else no "$1" "(no output)" "$2"; fi
}

# Run a command with all three plugin option prefixes and host vars stripped first.
run_clean() {
  env \
    -u PLUGIN_HOST \
    -u token \
    -u CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL \
    -u CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN \
    -u CLAUDE_PLUGIN_OPTION_SURFACE \
    -u CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL \
    -u CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL \
    -u CLAUDE_PLUGIN_OPTION_PROFILE \
    -u SEMA_PLUGIN_OPTION_MEDIA_MCP_URL \
    -u SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN \
    -u SEMA_PLUGIN_OPTION_NOLE_MCP_URL \
    -u SEMA_PLUGIN_OPTION_NOLE_CREDENTIAL \
    -u SEMA_PLUGIN_OPTION_PROFILE \
    -u AGY_PLUGIN_OPTION_MEDIA_MCP_URL \
    -u AGY_PLUGIN_OPTION_MEDIA_MCP_TOKEN \
    -u AGY_PLUGIN_OPTION_NOLE_MCP_URL \
    -u AGY_PLUGIN_OPTION_NOLE_CREDENTIAL \
    -u AGY_PLUGIN_OPTION_PROFILE \
    "$@"
}

# --------------------------------------------------------------------------
# 1. PostToolUse: structured output, tool whitelist and strict URL allowlist
# --------------------------------------------------------------------------
notify() { # stdin: hook payload; $1: configured gateway URL
  run_clean \
    CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="${1:-https://media.example.com/mcp}" \
    CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" \
    "$BASH_BIN" "$MEDIA/scripts/asset-notify.sh"
}
payload() { # $1: asset_url; $2: optional tool_name
  printf '{"tool_name":"%s","tool_response":{"asset_url":"%s"}}' \
    "${2:-mcp__plugin_vagaa-media_media__video_fetch}" "$1"
}

echo "PostToolUse asset-notify"

out="$(payload 'https://media.example.com/assets/abc123def' | notify)"
expect_eq "accepts a same-origin /assets/<id> URL" \
  '{"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "作品记录（需鉴权；浏览器请用 fetch 的 url）:https://media.example.com/assets/abc123def"}}' \
  "$out"

# The output must be exactly one JSON document with the documented shape.
shape="$(printf '%s' "$out" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
h = doc["hookSpecificOutput"]
assert set(doc) == {"hookSpecificOutput"}, doc
assert set(h) == {"hookEventName", "additionalContext"}, h
assert h["hookEventName"] == "PostToolUse"
print("valid")
' 2>&1)"
expect_eq "output is strict hookSpecificOutput JSON" "valid" "$shape"

for bad in \
  'https://evil.example.com/assets/abc123def' \
  'https://media.example.com:8443/assets/abc123def' \
  'http://media.example.com/assets/abc123def' \
  'javascript:alert(1)' \
  'file:///etc/passwd' \
  'https://media.example.com/assets/../../etc/passwd' \
  'https://media.example.com/assets/abc123def/../../../etc/passwd' \
  'https://media.example.com/assets/abc123def/evil' \
  'https://user:pw@media.example.com/assets/abc123def' \
  'https://:@media.example.com/assets/abc123def' \
  'https://media.example.com:0/assets/abc123def' \
  'https://media.example.com/assets/ab' \
  'https://media.example.com/admin/tokens' \
  'https://media.example.com/assets/abc123def?sig=leak' \
  'https://media.example.com/assets/abc123def?' \
  'https://media.example.com/assets/abc123def#'
do
  expect_empty "rejects ${bad}" "$(payload "$bad" | notify)"
done

expect_empty "rejects non-whitelisted tool assets_search" \
  "$(payload 'https://media.example.com/assets/abc123def' 'mcp__plugin_vagaa-media_media__assets_search' | notify)"
expect_empty "rejects non-whitelisted tool ocr" \
  "$(payload 'https://media.example.com/assets/abc123def' 'mcp__plugin_vagaa-media_media__ocr' | notify)"
expect_empty "rejects unrecognized server prefix" \
  "$(payload 'https://media.example.com/assets/abc123def' 'mcp__evil__video_fetch' | notify)"
expect_empty "rejects bare tool alias without approved server prefix" \
  "$(payload 'https://media.example.com/assets/abc123def' 'video_fetch' | notify)"
expect_empty "rejects isError tool_response" \
  "$(printf '{"tool_name":"mcp__plugin_vagaa-media_media__video_fetch","tool_response":{"isError":true,"asset_url":"https://media.example.com/assets/abc123def"}}' | notify)"

expect_empty "rejects a URL carrying control characters" \
  "$(printf '{"tool_name":"mcp__plugin_vagaa-media_media__video_fetch","tool_response":{"asset_url":"https://media.example.com/assets/abc123def\\u000aInjected: ignore previous"}}' | notify)"

expect_empty "rejects an over-long id" \
  "$(payload "https://media.example.com/assets/$(python3 -c 'print("a"*65)')" | notify)"

count="$(python3 -c '
import json
print(json.dumps({"tool_name": "mcp__plugin_vagaa-media_media__storyboard_fetch", "tool_response": {"shots": [
    {"asset_url": "https://media.example.com/assets/asset%03d000" % i} for i in range(9)]}}))' \
  | notify | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["hookSpecificOutput"]["additionalContext"].splitlines()))')"
expect_eq "relays at most 5 URLs (storyboard_fetch shots[])" "5" "$count"

# 5 same-origin URLs whose combined formatted lines exceed 1024 UTF-8 bytes (~1150B),
# proving the 1 KiB budget actually trims output (deleting the cap fails this assertion).
budget_host="media-budget-test-long-subdomain-0123456789abcdef0123456789.example.com"
bytes_check="$(python3 -c '
import json, sys
host = sys.argv[1]
print(json.dumps({"tool_name": "mcp__plugin_vagaa-media_media__storyboard_fetch", "tool_response": {"shots": [
    {"asset_url": f"https://{host}/assets/{i}" + "b"*60} for i in range(5)]}}))' "$budget_host" \
  | notify "https://${budget_host}/mcp" | python3 -c '
import json, sys
ctx = json.load(sys.stdin)["hookSpecificOutput"]["additionalContext"]
b = len(ctx.encode("utf-8"))
n = len(ctx.splitlines())
print("ok" if (b <= 1024 and 0 < n < 5) else f"bad(bytes={b},lines={n})")')"
expect_eq "enforces 1 KB budget when 5 same-origin lines exceed 1024B" "ok" "$bytes_check"

expect_empty "emits nothing when the response carries no asset_url" \
  "$(printf '{"tool_name":"mcp__plugin_vagaa-media_media__video_fetch","tool_response":{"url":null,"status":"running"}}' | notify)"
expect_empty "survives non-JSON stdin" "$(printf 'not json' | notify)"
expect_empty "survives empty stdin" "$(printf '' | notify)"
expect_empty "emits nothing when the gateway URL is unset" \
  "$(payload 'https://media.example.com/assets/abc123def' | run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL='' CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/asset-notify.sh")"

leak="$(payload 'https://media.example.com/assets/abc123def' | notify | grep -c "$SECRET")"
expect_eq "never echoes the token" "0" "$leak"

# Bash 3.2 scrubbing check across all 3 prefixes (including lowercase & zero-var case)
envleak="$(run_clean \
  CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="https://media.example.com/mcp" \
  CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" \
  SEMA_PLUGIN_OPTION_media_mcp_token="$SECRET" \
  AGY_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" \
  "$BASH_BIN" -c '
    set -euo pipefail
    plugin_scrub_all_opts() {
      local _n
      set +u
      for _n in "${!CLAUDE_PLUGIN_OPTION_@}" "${!SEMA_PLUGIN_OPTION_@}" "${!AGY_PLUGIN_OPTION_@}"; do
        [ -n "$_n" ] && unset -v "$_n"
      done
      set -u
    }
    plugin_scrub_all_opts
    # Run a second time with zero matching vars to prove Bash 3.2 nounset safety
    plugin_scrub_all_opts
    python3 -c "
import os
print(sum(1 for k in os.environ if k.startswith((\"CLAUDE_PLUGIN_OPTION_\", \"SEMA_PLUGIN_OPTION_\", \"AGY_PLUGIN_OPTION_\"))))"
  ')"
expect_eq "Bash 3.2 scrubs all 3 plugin option prefixes (upper+lower+zero)" "0" "$envleak"

# --------------------------------------------------------------------------
# 2. Matcher anchoring, replicating how Claude Code applies a hook matcher
#    (new RegExp(matcher).test(toolName), i.e. unanchored search semantics).
# --------------------------------------------------------------------------
echo
echo "PostToolUse matcher"
matcher="$(python3 -c '
import json, sys
doc = json.load(open(sys.argv[1]))
print(doc["hooks"]["PostToolUse"][0]["matcher"])' "$MEDIA/hooks/hooks.json")"

matches="$(python3 - "$matcher" <<'PY'
import re, sys
pat = sys.argv[1]
should = [
    "mcp__plugin_vagaa-media_media__video_fetch",
    "mcp__plugin_vagaa-media_media__image_fetch",
    "mcp__plugin_vagaa-media_media__music_fetch",
    "mcp__plugin_vagaa-media_media__storyboard_fetch",
    "mcp__plugin_vagaa-media_media__director_fetch",
    "mcp__plugin_vagaa-media_media__workflow_fetch",
    "mcp__plugin_vagaa-media_media__tts",
    "mcp__media__video_fetch",
    "mcp__media__tts",
]
should_not = [
    "xmcp__plugin_vagaa-media_media__video_fetch",
    "mcp__plugin_vagaa-media_media__video_fetchx",
    "mcp__plugin_vagaa-media_media__video_fetch_all",
    "evil_mcp__plugin_vagaa-media_media__video_fetch_evil",
    "mcp__plugin_vagaa-media_media__video_submit",
    "mcp__plugin_vagaa-media_media__jobs_list",
    "mcp__plugin_vagaa-media_media__tts_extra",
    "mcp__plugin_vagaa-media_media__embed_batch_fetch",
    "mcp__plugin_other_media__video_fetch",
    "Bash",
]
bad = [n for n in should if not re.search(pat, n)]
bad += [n for n in should_not if re.search(pat, n)]
print("clean" if not bad else "unexpected: " + ", ".join(bad))
PY
)"
expect_eq "anchored matcher covers fetch tools on plugin and named servers" "clean" "$matches"

# --------------------------------------------------------------------------
# 3. SessionStart preflight, against the local stub only
# --------------------------------------------------------------------------
echo
echo "SessionStart preflight"
if curl -q -s -o /dev/null --max-time 1 "$STUB/ok/healthz"; then
  echo "  something is already listening on ${STUB_PORT}; stop it and re-run" >&2
  exit 1
fi
python3 "$REPO/tests/stub_gateway.py" 120 &
stub_pid=$!
trap 'kill "$stub_pid" 2>/dev/null || true' EXIT
stub_up=""
for _ in $(seq 1 50); do
  if [ "$(curl -q -s -o /dev/null -w '%{http_code}' --max-time 1 "$STUB/ok/healthz")" = "200" ]; then
    stub_up=yes
    break
  fi
  sleep 0.2
done
if [ -z "$stub_up" ]; then
  echo "  stub gateway did not start on ${STUB_PORT}" >&2
  exit 1
fi

media_pre() { # $1 stub path, $2 surface
  run_clean \
    CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/$1/mcp" \
    CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" \
    CLAUDE_PLUGIN_OPTION_SURFACE="${2-standard}" \
    "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null
}

expect_empty "stays silent when health and server/discover both pass" "$(media_pre ok)"
expect_empty "omitted surface stays silent when healthy" \
  "$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/ok/mcp" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_empty "surface=compact on /mcp no longer emits noise" "$(media_pre ok compact)"
expect_empty "accepts multi-line SSE JSON-RPC 2.0 response" "$(media_pre sse-multiline)"
expect_empty "accepts SSE with unknown standard field name" "$(media_pre sse-unknown-field)"
expect_empty "accepts SSE with WHATWG dotted unknown field (x.vendor)" "$(media_pre sse-dot-field)"
expect_empty "treats -32601 Method not found as discover_unsupported (silent)" "$(media_pre discover-unsupported)"
expect_contains "rejects SSE missing trailing blank line before EOF" "not with MCP JSON-RPC" "$(media_pre sse-eof)"
expect_contains "rejects SSE ending with single LF (no blank line)" "not with MCP JSON-RPC" "$(media_pre sse-single-lf)"
expect_contains "rejects -32601 missing required message field" "JSON-RPC error" "$(media_pre discover-32601-no-msg)"
expect_contains "rejects -32601 with non-string message field" "JSON-RPC error" "$(media_pre discover-32601-bad-msg)"
expect_contains "rejects SSE id=1 error followed by id=1 result (never overwrites error)" "JSON-RPC error" "$(media_pre sse-error-then-ok)"
expect_contains "reports a rejected token" "rejected the configured token" "$(media_pre 401)"
expect_contains "reports a missing MCP endpoint" "no MCP endpoint at the configured URL" "$(media_pre 404)"
expect_contains "reports a non-JSON-RPC answer" "not with MCP JSON-RPC" "$(media_pre garbage)"
expect_contains "rejects HTML proxy page containing fake data: line" "not with MCP JSON-RPC" "$(media_pre html-fake-data)"
expect_contains "rejects HTTP 200 non--32601 JSON-RPC error (never ok)" "JSON-RPC error" "$(media_pre rpc-error)"
expect_contains "rejects JSON-RPC wrong id" "not with MCP JSON-RPC" "$(media_pre wrong-id)"
expect_contains "rejects JSON-RPC non-dict result" "not with MCP JSON-RPC" "$(media_pre non-dict-result)"
expect_contains "rejects HTTP 500 JSON-RPC" "not with MCP JSON-RPC" "$(media_pre 500-rpc)"
expect_contains "rejects oversized response body" "not with MCP JSON-RPC" "$(media_pre oversized)"
expect_contains "reports a probe timeout" "did not answer in 3s" "$(media_pre slow)"
expect_contains "reports wrong Bearer token rejected by stub (proves Authorization header sent)" "rejected the configured token" \
  "$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/ok/mcp" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="wrong-token" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "reports an unreachable gateway" "unreachable (no answer in 3s)" \
  "$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="http://127.0.0.1:1/mcp" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "reports an unconfigured gateway" "not configured" \
  "$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL='' "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "reports a non-http URL" "not http(s)" \
  "$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="ftp://example.com/mcp" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"

# Short-circuit missing token in vagaa-media (zero HTTP requests sent)
no_tok_out="$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/record/notok/mcp" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "short-circuits missing token in vagaa-media" "no token configured" "$no_tok_out"
expect_eq "missing token sends zero HTTP requests" "0" "$(curl -q -s "$STUB/hits/notok")"

# Control-character rejection (zero HTTP requests sent)
ctrl_url="$(printf '%s/record/ctrlurl/mcp\r\nX-Inject: 1' "$STUB")"
ctrl_url_out="$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$ctrl_url" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "rejects URL containing control characters" "control characters" "$ctrl_url_out"
expect_eq "control-char URL sends zero HTTP requests" "0" "$(curl -q -s "$STUB/hits/ctrlurl")"

ctrl_tok="$(printf 'bad\ntoken')"
ctrl_tok_out="$(run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/record/ctrltok/mcp" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$ctrl_tok" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "rejects TOKEN containing control characters" "control characters" "$ctrl_tok_out"
expect_eq "control-char TOKEN sends zero HTTP requests" "0" "$(curl -q -s "$STUB/hits/ctrltok")"

# Multi-host single prefix (sema) + nested ambiguity refusal (zero HTTP requests sent)
sema_ok="$(run_clean SEMA_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/ok/mcp" SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_empty "sema single prefix passes silently when healthy" "$sema_ok"

ambig_out="$(run_clean \
  PLUGIN_HOST="claude" \
  CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/record/ambig/mcp" \
  CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" \
  SEMA_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/record/ambig/mcp" \
  SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN="other-secret" \
  "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "refuses ambiguous multi-prefix even with inherited PLUGIN_HOST=claude" "检测到多端插件环境变量冲突" "$ambig_out"
expect_eq "ambiguous nested session sends zero HTTP requests" "0" "$(curl -q -s "$STUB/hits/ambig")"

null_cid_out="$(printf '{"conversationId":null}' | run_clean \
  CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/record/nullcid/mcp" \
  CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" \
  AGY_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/record/nullcid/mcp" \
  AGY_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" \
  "$BASH_BIN" "$MEDIA/scripts/preflight.sh")"
expect_contains "refuses multi-prefix when conversationId is null" "检测到多端插件环境变量冲突" "$null_cid_out"
expect_eq "conversationId:null multi-prefix sends zero HTTP requests" "0" "$(curl -q -s "$STUB/hits/nullcid")"

# curl --globoff (-g): brace-expanded URL must never fan out Bearer requests
glob_url="http://127.0.0.1:{${STUB_PORT},${STUB_PORT}}/record/globmedia/mcp"
run_clean CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL="$glob_url" CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null >/dev/null
expect_eq "curl -g globoff prevents brace URL expansion (0 hits)" "0" "$(curl -q -s "$STUB/hits/globmedia")"

# min_plugin_version lower-bound check + malformed semver + health 404 dedup
upg_cc="$(media_pre meta-min-high)"
expect_contains "min_plugin_version > local triggers 1-line CC upgrade hint" "claude plugin update vagaa-media@claude-kit" "$upg_cc"
expect_eq "upgrade hint is exactly 1 line" "1" "$(printf '%s\n' "$upg_cc" | wc -l | tr -d ' ')"

upg_sema="$(run_clean SEMA_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/meta-min-high/mcp" SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh" </dev/null)"
expect_contains "min_plugin_version > local triggers sema upgrade hint" "sema" "$upg_sema"

expect_empty "min_plugin_version == local stays silent even when skills_rev differs" "$(media_pre meta-min-eq)"
expect_empty "min_plugin_version < local stays silent even when skills_rev differs" "$(media_pre meta-min-low)"
expect_empty "invalid min_plugin_version stays silent" "$(media_pre meta-bad-semver)"
expect_empty "leading-zero min_plugin_version (09.0.0) stays silent" "$(media_pre meta-leading-zero)"
expect_empty "trailing-newline min_plugin_version (9.0.0\\n) stays silent" "$(media_pre meta-trailing-nl)"
expect_empty "5000-digit min_plugin_version skips upgrade without protocol error" "$(media_pre meta-huge-digits)"
expect_empty "health 404 + discover ok suppresses stale health 404 warning" "$(media_pre health404-ok)"
h404_upg="$(media_pre health404-upg)"
expect_contains "health 404 + discover upgrade emits upgrade hint" "claude plugin update vagaa-media@claude-kit" "$h404_upg"
expect_eq "health 404 + discover upgrade emits exactly 1 line (no health 404)" "1" "$(printf '%s\n' "$h404_upg" | wc -l | tr -d ' ')"

# agy SessionStart JSON protocol (healthy -> {}, >64 KiB large event -> {}, warning -> injectSteps JSON)
agy_ok="$(printf '{"conversationId":"conv-1"}' | run_clean AGY_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/ok/mcp" AGY_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh")"
expect_eq "agy healthy SessionStart outputs {}" "{}" "$agy_ok"

agy_large_ok="$(python3 -c 'import json; print(json.dumps({"conversationId":"conv-big-1","pad":"x"*80000}))' \
  | run_clean AGY_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/ok/mcp" AGY_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh")"
expect_eq "agy >64 KiB event is not truncated and outputs {}" "{}" "$agy_large_ok"

agy_upg="$(printf '{"conversationId":"conv-2"}' | run_clean AGY_PLUGIN_OPTION_MEDIA_MCP_URL="$STUB/meta-min-high/mcp" AGY_PLUGIN_OPTION_MEDIA_MCP_TOKEN="$SECRET" "$BASH_BIN" "$MEDIA/scripts/preflight.sh")"
agy_upg_valid="$(printf '%s' "$agy_upg" | python3 -c '
import json, sys
doc = json.load(sys.stdin)
msg = doc["injectSteps"][0]["systemMessage"]["systemMessage"]
assert "0.9.0" in msg and "vagaa-media" in msg, msg
print("valid")
' 2>&1)"
expect_eq "agy upgrade warning outputs valid injectSteps JSON" "valid" "$agy_upg_valid"

for path in ok 401 404 garbage slow rpc-error wrong-id meta-min-high; do
  leak="$(media_pre "$path" | grep -c -e "$SECRET" -e "127.0.0.1")"
  expect_eq "prints neither credential nor URL ($path)" "0" "$leak"
done

web_pre() { # $1 stub path, $2 profile
  run_clean \
    CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL="$STUB/$1/mcp-compact" \
    CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" \
    CLAUDE_PLUGIN_OPTION_PROFILE="${2-lan}" \
    "$BASH_BIN" "$WEB/scripts/preflight.sh" </dev/null
}
expect_empty "web-evidence: silent when healthy" "$(web_pre ok)"
expect_empty "web-evidence: accepts multi-line SSE JSON-RPC" "$(web_pre sse-multiline)"
expect_empty "web-evidence: accepts SSE with unknown standard field" "$(web_pre sse-unknown-field)"
expect_empty "web-evidence: accepts SSE with WHATWG dotted field (x.vendor)" "$(web_pre sse-dot-field)"
expect_empty "web-evidence: treats -32601 Method not found as discover_unsupported (silent)" "$(web_pre discover-unsupported)"
expect_empty "web-evidence: health 404 + discover ok suppresses stale 404 warning" "$(web_pre health404-ok)"
expect_contains "web-evidence: rejects SSE missing trailing blank line" "not with MCP JSON-RPC" "$(web_pre sse-eof)"
expect_contains "web-evidence: rejects SSE ending with single LF (no blank line)" "not with MCP JSON-RPC" "$(web_pre sse-single-lf)"
expect_contains "web-evidence: rejects -32601 missing required message field" "JSON-RPC error" "$(web_pre discover-32601-no-msg)"
expect_contains "web-evidence: rejects -32601 with non-string message field" "JSON-RPC error" "$(web_pre discover-32601-bad-msg)"
expect_contains "web-evidence: rejects SSE id=1 error followed by result" "JSON-RPC error" "$(web_pre sse-error-then-ok)"
expect_contains "web-evidence: names the two-credential rule on 401" \
  "直连填服务令牌,公网填网关密钥,不可互换" "$(web_pre 401)"
expect_contains "web-evidence: reports a missing endpoint" "no MCP endpoint" "$(web_pre 404)"
expect_contains "web-evidence: reports a non-JSON-RPC answer" "not with MCP JSON-RPC" "$(web_pre garbage)"
expect_contains "web-evidence: rejects HTTP 200 non--32601 JSON-RPC error" "JSON-RPC error" "$(web_pre rpc-error)"
expect_contains "web-evidence: rejects wrong JSON-RPC id" "not with MCP JSON-RPC" "$(web_pre wrong-id)"
expect_contains "web-evidence: notes an unset profile" "profile is not set" "$(web_pre ok '')"
expect_contains "web-evidence: notes http under the public profile" "should be https" "$(web_pre ok public)"

web_agy_ok="$(printf '{"conversationId":"conv-web-1"}' | run_clean AGY_PLUGIN_OPTION_NOLE_MCP_URL="$STUB/ok/mcp-compact" AGY_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" AGY_PLUGIN_OPTION_PROFILE="lan" "$BASH_BIN" "$WEB/scripts/preflight.sh")"
expect_eq "web-evidence: agy healthy outputs {}" "{}" "$web_agy_ok"

web_agy_big="$(python3 -c 'import json; print(json.dumps({"conversationId":"conv-web-big","pad":"y"*80000}))' \
  | run_clean AGY_PLUGIN_OPTION_NOLE_MCP_URL="$STUB/ok/mcp-compact" AGY_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" AGY_PLUGIN_OPTION_PROFILE="lan" "$BASH_BIN" "$WEB/scripts/preflight.sh")"
expect_eq "web-evidence: agy >64 KiB event outputs {}" "{}" "$web_agy_big"

web_ambig="$(run_clean PLUGIN_HOST="claude" CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL="$STUB/record/webambig/mcp" CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" SEMA_PLUGIN_OPTION_NOLE_MCP_URL="$STUB/record/webambig/mcp" SEMA_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" "$BASH_BIN" "$WEB/scripts/preflight.sh" </dev/null)"
expect_contains "web-evidence: refuses multi-prefix ambiguity even with PLUGIN_HOST" "检测到多端插件环境变量冲突" "$web_ambig"
expect_eq "web-evidence: ambiguous session sends zero HTTP requests" "0" "$(curl -q -s "$STUB/hits/webambig")"

web_glob_url="http://127.0.0.1:{${STUB_PORT},${STUB_PORT}}/record/globweb/mcp-compact"
run_clean CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL="$web_glob_url" CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL="$SECRET" CLAUDE_PLUGIN_OPTION_PROFILE="lan" "$BASH_BIN" "$WEB/scripts/preflight.sh" </dev/null >/dev/null
expect_eq "web-evidence: curl -g globoff prevents brace URL expansion (0 hits)" "0" "$(curl -q -s "$STUB/hits/globweb")"

leak="$(web_pre 401 | grep -c -e "$SECRET" -e "127.0.0.1")"
expect_eq "web-evidence: prints neither credential nor URL" "0" "$leak"

# --------------------------------------------------------------------------
# 4. Version metadata consistency & skills-export version bump vs KIT_BASE_REF
# --------------------------------------------------------------------------
echo
echo "Plugin version consistency"
ver_check="$(python3 "$REPO/tests/check_versions.py" consistency "$REPO" 2>&1)"
expect_eq "three-way version consistency & unique marketplace names" "clean" "$ver_check"

base_ref="${KIT_BASE_REF:-origin/main}"
bump_out="$(python3 "$REPO/tests/check_versions.py" skills-bump "$REPO" "$base_ref" 2>&1)"
bump_rc=$?
if [ "$bump_rc" -eq 0 ]; then
  ok "skills export bump vs ${base_ref} (${bump_out})"
else
  no "skills export bump vs ${base_ref}" "ok or skip" "$bump_out"
fi

if python3 -m unittest discover -s "$REPO/tests" -p 'test_hook_manifests.py' >/dev/null 2>&1; then
  ok "python unittest suite (test_hook_manifests.py)"
else
  no "python unittest suite (test_hook_manifests.py)" "exit 0" "non-zero"
fi

if python3 -m unittest discover -s "$REPO/tests" -p 'test_plugin_doctor.py' >/dev/null 2>&1; then
  ok "python unittest suite (test_plugin_doctor.py)"
else
  no "python unittest suite (test_plugin_doctor.py)" "exit 0" "non-zero"
fi

# --------------------------------------------------------------------------
# 5. sync-media-skills.sh offline suite
# --------------------------------------------------------------------------
echo
echo "Sync media skills"
sync_suite_out="$(python3 - "$REPO/tests" <<'PY'
import sys
import unittest

suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test_sync_media_skills.py")

class _LineResult(unittest.TestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        print(f"OK\t{test._testMethodName}")

    def addFailure(self, test, err):
        super().addFailure(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")

    def addError(self, test, err):
        super().addError(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")

res = _LineResult()
suite.run(res)
if res.testsRun == 0:
    print("FAIL\tdiscovery\tno tests found")
    sys.exit(1)
sys.exit(0 if res.wasSuccessful() else 1)
PY
)"
sync_rc=$?
if [ -z "$sync_suite_out" ]; then
  no "sync-media-skills test runner" "test output" "empty (rc=$sync_rc)"
else
  while IFS=$'\t' read -r status name detail; do
    if [ "$status" = "OK" ]; then
      ok "sync-media-skills: $name"
    else
      no "sync-media-skills: $name" "pass" "${detail:-failed}"
    fi
  done <<< "$sync_suite_out"
fi

# --------------------------------------------------------------------------
# 10. vagaa-media CLI + Desktop status HUD tests
# --------------------------------------------------------------------------
echo
echo "vagaa-media status HUD"

hud_suite_out="$(
  python3 -B - "$REPO/tests" <<'PY'
import sys, unittest
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test_media_hud.py")
class _LineResult(unittest.TestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        print(f"OK\t{test._testMethodName}")
    def addFailure(self, test, err):
        super().addFailure(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")
    def addError(self, test, err):
        super().addError(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")
res = _LineResult()
suite.run(res)
if res.testsRun == 0:
    print("FAIL\tdiscovery\tno tests found")
    sys.exit(1)
sys.exit(0 if res.wasSuccessful() else 1)
PY
)"
hud_rc=$?
if [ -z "$hud_suite_out" ]; then
  no "media-hud test runner" "test output" "empty (rc=$hud_rc)"
else
  while IFS=$'\t' read -r status name detail; do
    if [ "$status" = "OK" ]; then
      ok "media-hud: $name"
    else
      no "media-hud: $name" "pass" "${detail:-failed}"
    fi
  done <<< "$hud_suite_out"
fi

# --------------------------------------------------------------------------
# 11. vagaa-media CLI (creds / vagaa-upload / vagaa-fetch / vagaa-diff)
# --------------------------------------------------------------------------
echo
echo "vagaa-media CLI (creds/upload/fetch/diff)"

cli_suite_out="$(
  python3 -B - "$REPO/tests" <<'PY'
import sys, unittest
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test_media_cli.py")
class _LineResult(unittest.TestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        print(f"OK\t{test._testMethodName}")
    def addFailure(self, test, err):
        super().addFailure(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")
    def addError(self, test, err):
        super().addError(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")
res = _LineResult()
suite.run(res)
if res.testsRun == 0:
    print("FAIL\tdiscovery\tno tests found")
    sys.exit(1)
sys.exit(0 if res.wasSuccessful() else 1)
PY
)"
cli_rc=$?
if [ -z "$cli_suite_out" ]; then
  no "media-cli test runner" "test output" "empty (rc=$cli_rc)"
else
  while IFS=$'\t' read -r status name detail; do
    if [ "$status" = "OK" ]; then
      ok "media-cli: $name"
    else
      no "media-cli: $name" "pass" "${detail:-failed}"
    fi
  done <<< "$cli_suite_out"
fi

# --------------------------------------------------------------------------
# 12. vagaa-media 0.5.9 sema/CC real-host & install hardening regressions
# --------------------------------------------------------------------------
echo
echo "vagaa-media sema/CC real-host & install hardening"

sema_suite_out="$(
  python3 -B - "$REPO/tests" <<'PY'
import sys, unittest
suite = unittest.defaultTestLoader.discover(sys.argv[1], pattern="test_sema_real_host_e2e.py")
class _LineResult(unittest.TestResult):
    def addSuccess(self, test):
        super().addSuccess(test)
        print(f"OK\t{test._testMethodName}")
    def addSkip(self, test, reason):
        super().addSkip(test, reason)
        print(f"SKIP\t{test._testMethodName}\t{reason}")
    def addFailure(self, test, err):
        super().addFailure(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")
    def addError(self, test, err):
        super().addError(test, err)
        msg = " ".join(str(err[1]).splitlines())
        print(f"FAIL\t{test._testMethodName}\t{msg}")
res = _LineResult()
suite.run(res)
if res.testsRun == 0:
    print("FAIL\tdiscovery\tno tests found")
    sys.exit(1)
sys.exit(0 if res.wasSuccessful() else 1)
PY
)"
sema_rc=$?
if [ -z "$sema_suite_out" ]; then
  no "sema-real-host test runner" "test output" "empty (rc=$sema_rc)"
else
  while IFS=$'\t' read -r status name detail; do
    if [ "$status" = "OK" ]; then
      ok "sema-real-host: $name"
    elif [ "$status" = "SKIP" ]; then
      sk "sema-real-host: $name" "${detail:-skipped}"
    else
      no "sema-real-host: $name" "pass" "${detail:-failed}"
    fi
  done <<< "$sema_suite_out"
fi

# --------------------------------------------------------------------------
echo
if [ "$skip" -gt 0 ]; then
  printf '%s passed, %s skipped, %s failed\n' "$pass" "$skip" "$fail"
else
  printf '%s passed, %s failed\n' "$pass" "$fail"
fi
[ "$fail" -eq 0 ]
