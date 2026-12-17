#!/usr/bin/env bash
# sync-media-skills.sh — sync exported media skills into plugins/vagaa-media/skills/
# and bump vagaa-media's patch version (three-way) only when normalized content changed.
#
# Usage:
#   tools/sync-media-skills.sh <media-repo-worktree> [--version X] [--check]
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
usage: tools/sync-media-skills.sh <media-repo-worktree> [--version X] [--check]
EOF
  exit 2
}

MEDIA_REPO=""
VERSION=""
HAS_VERSION=0
CHECK_ONLY=0

while [ $# -gt 0 ]; do
  case "$1" in
    --check)
      CHECK_ONLY=1
      shift
      ;;
    --version)
      [ $# -ge 2 ] || usage
      [ -n "$2" ] || usage
      [ "${2#-}" = "$2" ] || usage
      [ "$HAS_VERSION" -eq 0 ] || usage
      VERSION="$2"
      HAS_VERSION=1
      shift 2
      ;;
    --version=*)
      [ "$HAS_VERSION" -eq 0 ] || usage
      VERSION="${1#--version=}"
      [ -n "$VERSION" ] || usage
      [ "${VERSION#-}" = "$VERSION" ] || usage
      HAS_VERSION=1
      shift
      ;;
    -*)
      usage
      ;;
    *)
      if [ -z "$MEDIA_REPO" ]; then
        MEDIA_REPO="$1"
        shift
      else
        usage
      fi
      ;;
  esac
done

[ -n "$MEDIA_REPO" ] || usage

REPO_ROOT=$(cd "$(dirname "$0")/.." && pwd -P)
SKILLS_DIR="$REPO_ROOT/plugins/vagaa-media/skills"
PLUGIN_JSON="$REPO_ROOT/plugins/vagaa-media/.claude-plugin/plugin.json"
MARKETPLACE_JSON="$REPO_ROOT/.claude-plugin/marketplace.json"
README_MD="$REPO_ROOT/plugins/vagaa-media/README.md"
CHECK_VERSIONS="$REPO_ROOT/tests/check_versions.py"
EXPORT_SCRIPT="$MEDIA_REPO/tools/export-skills.sh"

if [ ! -d "$MEDIA_REPO" ]; then
  echo "!! media repository worktree not found: $MEDIA_REPO" >&2
  exit 2
fi
if [ ! -f "$EXPORT_SCRIPT" ] || [ ! -x "$EXPORT_SCRIPT" ]; then
  echo "!! export script missing or not executable: $EXPORT_SCRIPT" >&2
  exit 2
fi

# Static consistency gate: verify vagaa-media hooks/hooks.json (and asset-notify.sh)
# 7-tool PostToolUse allowlist aligns with media-mcp's asset-producer tool list.
python3 - "$REPO_ROOT" "$MEDIA_REPO" <<'PY'
from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
media_repo = Path(sys.argv[2])

hooks_path = repo_root / "plugins/vagaa-media/hooks/hooks.json"
notify_path = repo_root / "plugins/vagaa-media/scripts/asset-notify.sh"

sys.path.insert(0, str(repo_root / "plugins/vagaa-media"))
try:
    from hud import model as _hud_model
    expected_notify_tools = set(_hud_model.ASSET_NOTIFY_HOOK_TOOLS)
    expected_hud_post_tools = set(_hud_model.HUD_POST_HOOK_TOOLS)
except Exception as exc:
    print(f"!! failed loading canonical hook tool sets from hud/model.py: {exc}", file=sys.stderr)
    raise SystemExit(2)

try:
    hooks_doc = json.loads(hooks_path.read_text(encoding="utf-8"))
    post_groups = hooks_doc["hooks"]["PostToolUse"]
except (OSError, ValueError, KeyError, TypeError) as exc:
    print(f"!! failed reading PostToolUse from hooks.json: {exc}", file=sys.stderr)
    raise SystemExit(2)

if not isinstance(post_groups, list) or len(post_groups) != 2 or not all(isinstance(g, dict) for g in post_groups):
    print(
        f"!! hooks.json PostToolUse must contain exactly 2 matcher groups, got {type(post_groups).__name__} len={len(post_groups) if isinstance(post_groups, list) else 'n/a'}",
        file=sys.stderr,
    )
    raise SystemExit(2)

post_group = post_groups[0]
matcher = post_group.get("matcher")
if not isinstance(matcher, str):
    print("!! hooks.json PostToolUse[0] missing string matcher", file=sys.stderr)
    raise SystemExit(2)

post_hooks = post_group.get("hooks")
if not isinstance(post_hooks, list) or len(post_hooks) != 1:
    print(
        f"!! hooks.json PostToolUse[0].hooks must be a non-empty list with exactly 1 command (got {len(post_hooks) if isinstance(post_hooks, list) else 'n/a'})",
        file=sys.stderr,
    )
    raise SystemExit(2)

EXPECTED_NOTIFY_CMD_RE = re.compile(
    r'^bash[ ]+"\$\{CLAUDE_PLUGIN_ROOT\}/scripts/asset-notify\.sh"\Z'
)
EXPECTED_HUD_POST_CMD_RE = re.compile(
    r'^bash[ ]+"\$\{CLAUDE_PLUGIN_ROOT\}/scripts/hud-wake\.sh"[ ]+post\Z'
)


def _invokes_asset_notify(h: object) -> bool:
    if not isinstance(h, dict) or h.get("type") != "command":
        return False
    if "args" in h:
        return False
    cmd = h.get("command")
    if not isinstance(cmd, str):
        return False
    return bool(EXPECTED_NOTIFY_CMD_RE.match(cmd))


def _invokes_hud_wake_post(h: object) -> bool:
    if not isinstance(h, dict) or h.get("type") != "command":
        return False
    if "args" in h:
        return False
    cmd = h.get("command")
    if not isinstance(cmd, str):
        return False
    return bool(EXPECTED_HUD_POST_CMD_RE.match(cmd))


if not _invokes_asset_notify(post_hooks[0]):
    print(
        '!! hooks.json PostToolUse[0].hooks must exclusively invoke bash "${CLAUDE_PLUGIN_ROOT}/scripts/asset-notify.sh"',
        file=sys.stderr,
    )
    raise SystemExit(2)

hud_group = post_groups[1]
hud_matcher = hud_group.get("matcher")
hm = (
    re.match(r"^\^mcp__\(plugin_vagaa-media_media\|media\)__\(([a-z0-9_|]+)\)\$\Z", hud_matcher)
    if isinstance(hud_matcher, str)
    else None
)
if not hm:
    print(f"!! hooks.json PostToolUse[1] has invalid matcher format: {hud_matcher!r}", file=sys.stderr)
    raise SystemExit(2)
hud_tools_list = hm.group(1).split("|")
if len(hud_tools_list) != len(set(hud_tools_list)):
    print("!! hooks.json PostToolUse[1] matcher contains duplicate tool names", file=sys.stderr)
    raise SystemExit(2)
hud_tools = set(hud_tools_list)
if hud_tools != expected_hud_post_tools:
    missing_h = sorted(expected_hud_post_tools - hud_tools)
    extra_h = sorted(hud_tools - expected_hud_post_tools)
    print(
        f"!! hooks.json PostToolUse[1] tool set mismatch vs shared HUD_POST_HOOK_TOOLS: "
        f"missing={missing_h} extra={extra_h}",
        file=sys.stderr,
    )
    raise SystemExit(2)
hud_hooks = hud_group.get("hooks")
if not isinstance(hud_hooks, list) or len(hud_hooks) != 1 or not _invokes_hud_wake_post(hud_hooks[0]):
    print(
        '!! hooks.json PostToolUse[1].hooks must contain exactly 1 command invoking bash "${CLAUDE_PLUGIN_ROOT}/scripts/hud-wake.sh" post',
        file=sys.stderr,
    )
    raise SystemExit(2)

m = re.match(r"^\^mcp__\(plugin_vagaa-media_media\|media\)__\(([a-z0-9_|]+)\)\$\Z", matcher)
if not m:
    print(f"!! unexpected PostToolUse matcher format in hooks.json: {matcher!r}", file=sys.stderr)
    raise SystemExit(2)
hooks_tools_list = m.group(1).split("|")
if len(hooks_tools_list) != len(set(hooks_tools_list)):
    print("!! hooks.json PostToolUse[0] matcher contains duplicate tool names", file=sys.stderr)
    raise SystemExit(2)
hooks_tools = set(hooks_tools_list)
if hooks_tools != expected_notify_tools:
    missing_n = sorted(expected_notify_tools - hooks_tools)
    extra_n = sorted(hooks_tools - expected_notify_tools)
    print(
        f"!! hooks.json PostToolUse[0] tool set mismatch vs shared ASSET_NOTIFY_HOOK_TOOLS: "
        f"missing={missing_n} extra={extra_n}",
        file=sys.stderr,
    )
    raise SystemExit(2)

if not notify_path.is_file():
    print(f"!! asset-notify.sh missing: {notify_path}", file=sys.stderr)
    raise SystemExit(2)

notify_text = notify_path.read_text(encoding="utf-8")
py_blocks = re.findall(
    r"(?m)^[ \t]*(?!#)[^\n]*\bpython3\s+-c\s+'(.*?)'",
    notify_text,
    flags=re.DOTALL,
)
notify_pattern_str = None
def _iter_module_scope(mod: ast.Module):
    """Yield every AST node evaluated in module scope (including def/class decorators,
    defaults, annotations, and class bases, while excluding def/class local bodies)."""
    stack: list[ast.AST] = list(reversed(mod.body))
    while stack:
        node = stack.pop()
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            eval_exprs: list[ast.AST] = []
            eval_exprs.extend(node.decorator_list)
            if node.returns is not None:
                eval_exprs.append(node.returns)
            for d in node.args.defaults:
                if d is not None:
                    eval_exprs.append(d)
            for d in node.args.kw_defaults:
                if d is not None:
                    eval_exprs.append(d)
            for a in (
                list(node.args.posonlyargs)
                + list(node.args.args)
                + ([node.args.vararg] if node.args.vararg is not None else [])
                + list(node.args.kwonlyargs)
                + ([node.args.kwarg] if node.args.kwarg is not None else [])
            ):
                if a.annotation is not None:
                    eval_exprs.append(a.annotation)
            for expr in reversed(eval_exprs):
                stack.append(expr)
            continue
        if isinstance(node, ast.Lambda):
            for d in node.args.defaults:
                if d is not None:
                    stack.append(d)
            for d in node.args.kw_defaults:
                if d is not None:
                    stack.append(d)
            continue
        if isinstance(node, ast.ClassDef):
            eval_exprs = list(node.decorator_list) + list(node.bases) + list(node.keywords)
            for expr in reversed(eval_exprs):
                stack.append(expr)
            continue
        for child in reversed(list(ast.iter_child_nodes(node))):
            stack.append(child)


def _has_global_binding(tree: ast.AST, name: str) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Global) and name in node.names:
            return True
    return False


if len(py_blocks) == 1:
    try:
        notify_tree = ast.parse(py_blocks[0], filename=str(notify_path))
    except SyntaxError as exc:
        print(f"!! failed parsing embedded python in asset-notify.sh: {exc}", file=sys.stderr)
        raise SystemExit(2)
    if _has_global_binding(notify_tree, "ALLOWED_TOOL_RE"):
        print("!! global rebinding of ALLOWED_TOOL_RE forbidden in asset-notify.sh", file=sys.stderr)
        raise SystemExit(2)
    re_assign_count = 0
    re_used = False
    for node in _iter_module_scope(notify_tree):
        if isinstance(node, (ast.AugAssign, ast.Delete, ast.NamedExpr)):
            targets = node.targets if isinstance(node, ast.Delete) else [node.target]
            if any(isinstance(n, ast.Name) and n.id == "ALLOWED_TOOL_RE" for t in targets for n in ast.walk(t)):
                print("!! mutation/deletion of ALLOWED_TOOL_RE forbidden in asset-notify.sh", file=sys.stderr)
                raise SystemExit(2)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == "ALLOWED_TOOL_RE" or alias.name == "*":
                    print("!! import rebinding of ALLOWED_TOOL_RE forbidden in asset-notify.sh", file=sys.stderr)
                    raise SystemExit(2)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            if getattr(node, "name", None) == "ALLOWED_TOOL_RE":
                print("!! redefinition of ALLOWED_TOOL_RE forbidden in asset-notify.sh", file=sys.stderr)
                raise SystemExit(2)
    for node in ast.walk(notify_tree):
        if isinstance(node, ast.Call):
            if (
                isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "ALLOWED_TOOL_RE"
                and node.func.attr == "match"
            ):
                re_used = True
    for stmt in notify_tree.body:
        if isinstance(stmt, ast.Assign):
            hits = any(isinstance(n, ast.Name) and n.id == "ALLOWED_TOOL_RE" for tgt in stmt.targets for n in ast.walk(tgt))
            if hits:
                re_assign_count += 1
                if (
                    len(stmt.targets) == 1
                    and isinstance(stmt.targets[0], ast.Name)
                    and isinstance(stmt.value, ast.Call)
                    and isinstance(stmt.value.func, ast.Attribute)
                    and isinstance(stmt.value.func.value, ast.Name)
                    and stmt.value.func.value.id == "re"
                    and stmt.value.func.attr == "compile"
                    and len(stmt.value.args) == 1
                    and not stmt.value.keywords
                    and isinstance(stmt.value.args[0], ast.Constant)
                    and isinstance(stmt.value.args[0].value, str)
                ):
                    notify_pattern_str = stmt.value.args[0].value
        elif isinstance(stmt, ast.AnnAssign):
            if any(isinstance(n, ast.Name) and n.id == "ALLOWED_TOOL_RE" for n in ast.walk(stmt.target)):
                re_assign_count += 1
    # Also detect any nested module-scope re-assignment to ALLOWED_TOOL_RE
    total_assigns = sum(
        1
        for node in _iter_module_scope(notify_tree)
        if (
            isinstance(node, ast.Assign)
            and any(isinstance(n, ast.Name) and n.id == "ALLOWED_TOOL_RE" for t in node.targets for n in ast.walk(t))
        )
        or (
            isinstance(node, ast.AnnAssign)
            and any(isinstance(n, ast.Name) and n.id == "ALLOWED_TOOL_RE" for n in ast.walk(node.target))
        )
    )
    if re_assign_count != 1 or total_assigns != 1 or not re_used:
        notify_pattern_str = None

nm = (
    re.match(
        r"^\^mcp__\(plugin_vagaa-media_media\|media\)__\(([a-z0-9_|]+)\)(?:\$|\\Z)\Z",
        notify_pattern_str,
    )
    if isinstance(notify_pattern_str, str)
    else None
)
if not nm:
    print("!! asset-notify.sh missing internal tool whitelist regex (ALLOWED_TOOL_RE = re.compile(...))", file=sys.stderr)
    raise SystemExit(2)
notify_tools = set(nm.group(1).split("|"))
if notify_tools != hooks_tools:
    print(
        f"!! asset-notify.sh internal whitelist does not match hooks/hooks.json: "
        f"hooks={sorted(hooks_tools)} script={sorted(notify_tools)}",
        file=sys.stderr,
    )
    raise SystemExit(2)

# Offline reachability smoke check: prove asset-notify.sh actually reaches its
# Python filter and enforces the whitelist for EVERY declared tool across BOTH
# approved server prefixes, while suppressing non-whitelisted tools on both.
_smoke_env = {
    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:18789/mcp",
}
_smoke_url = "http://127.0.0.1:18789/assets/smoke123456"
_smoke_prefixes = ("mcp__media__", "mcp__plugin_vagaa-media_media__")
for _prefix in _smoke_prefixes:
    for _tool in sorted(hooks_tools):
        _smoke_pos_in = json.dumps(
            {
                "tool_name": f"{_prefix}{_tool}",
                "tool_response": {"structuredContent": {"status": "completed", "asset_url": _smoke_url}},
            }
        )
        try:
            _smoke_pos = subprocess.run(
                ["bash", str(notify_path)],
                input=_smoke_pos_in,
                capture_output=True,
                text=True,
                env=_smoke_env,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"!! asset-notify.sh runtime smoke check failed to execute: {exc}", file=sys.stderr)
            raise SystemExit(2)
        _smoke_pos_ok = False
        if _smoke_pos.returncode == 0 and _smoke_pos.stdout.strip():
            try:
                _smoke_doc = json.loads(_smoke_pos.stdout)
                _hook_out = _smoke_doc.get("hookSpecificOutput") if isinstance(_smoke_doc, dict) else None
                _smoke_ctx = _hook_out.get("additionalContext", "") if isinstance(_hook_out, dict) else ""
                _smoke_pos_ok = isinstance(_smoke_ctx, str) and _smoke_url in _smoke_ctx
            except ValueError:
                _smoke_pos_ok = False
        if not _smoke_pos_ok:
            print(
                f"!! asset-notify.sh runtime smoke check failed: whitelisted tool '{_prefix}{_tool}' did not emit expected asset_url",
                file=sys.stderr,
            )
            raise SystemExit(2)

    _smoke_neg_in = json.dumps(
        {
            "tool_name": f"{_prefix}non_producer_smoke_probe",
            "tool_response": {"structuredContent": {"status": "completed", "asset_url": _smoke_url}},
        }
    )
    try:
        _smoke_neg = subprocess.run(
            ["bash", str(notify_path)],
            input=_smoke_neg_in,
            capture_output=True,
            text=True,
            env=_smoke_env,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"!! asset-notify.sh runtime smoke check failed to execute: {exc}", file=sys.stderr)
        raise SystemExit(2)
    if _smoke_neg.returncode != 0 or _smoke_neg.stdout.strip():
        print(
            f"!! asset-notify.sh runtime smoke check failed: non-whitelisted tool '{_prefix}non_producer_smoke_probe' was not suppressed",
            file=sys.stderr,
        )
        raise SystemExit(2)

meta_py = media_repo / "media_mcp/_skills_meta.py"
brief_json = media_repo / "media_mcp/descriptions/brief_zh.json"
media_pkg = media_repo / "media_mcp"

source_tools = None
source_label = None

if meta_py.is_file():
    source_label = "media_mcp/_skills_meta.py"
    try:
        tree = ast.parse(meta_py.read_text(encoding="utf-8"), filename=str(meta_py))
    except (OSError, SyntaxError) as exc:
        print(f"!! failed parsing {source_label}: {exc}", file=sys.stderr)
        raise SystemExit(2)

    def _extract_immutable_str_tuple(val_node: ast.AST) -> set[str]:
        if not isinstance(val_node, ast.Tuple):
            print(
                f"!! ASSET_PRODUCER_TOOLS must be an immutable tuple literal in {source_label} "
                f"(got {type(val_node).__name__})",
                file=sys.stderr,
            )
            raise SystemExit(2)
        items: list[str] = []
        for elt in val_node.elts:
            if not (isinstance(elt, ast.Constant) and isinstance(elt.value, str)):
                print(
                    f"!! ASSET_PRODUCER_TOOLS must contain only string literals in {source_label}",
                    file=sys.stderr,
                )
                raise SystemExit(2)
            items.append(elt.value)
        return set(items)

    if _has_global_binding(tree, "ASSET_PRODUCER_TOOLS"):
        print(f"!! global rebinding of ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
        raise SystemExit(2)

    top_level_nodes = set(tree.body)
    assign_count = 0
    allowed_store_node = None
    for node in _iter_module_scope(tree):
        if isinstance(node, ast.AugAssign):
            if any(isinstance(n, ast.Name) and n.id == "ASSET_PRODUCER_TOOLS" for n in ast.walk(node.target)):
                print(f"!! augmented assignment to ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
                raise SystemExit(2)
        elif isinstance(node, ast.Delete):
            if any(isinstance(n, ast.Name) and n.id == "ASSET_PRODUCER_TOOLS" for t in node.targets for n in ast.walk(t)):
                print(f"!! deletion of ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
                raise SystemExit(2)
        elif isinstance(node, ast.NamedExpr):
            if isinstance(node.target, ast.Name) and node.target.id == "ASSET_PRODUCER_TOOLS":
                print(f"!! walrus assignment to ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
                raise SystemExit(2)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if bound == "ASSET_PRODUCER_TOOLS" or alias.name == "*":
                    print(f"!! import binding of ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
                    raise SystemExit(2)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.ExceptHandler)):
            if getattr(node, "name", None) == "ASSET_PRODUCER_TOOLS":
                print(f"!! redefinition of ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
                raise SystemExit(2)
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute) and any(
                isinstance(n, ast.Name) and n.id == "ASSET_PRODUCER_TOOLS" for n in ast.walk(node.func.value)
            ):
                print(
                    f"!! attribute call on ASSET_PRODUCER_TOOLS (.{node.func.attr}) forbidden in {source_label}",
                    file=sys.stderr,
                )
                raise SystemExit(2)
        elif isinstance(node, ast.Subscript) and isinstance(node.ctx, (ast.Store, ast.Del)):
            if any(isinstance(n, ast.Name) and n.id == "ASSET_PRODUCER_TOOLS" for n in ast.walk(node.value)):
                print(f"!! subscript mutation on ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
                raise SystemExit(2)
        elif isinstance(node, ast.Assign):
            hits = any(
                isinstance(n, ast.Name) and n.id == "ASSET_PRODUCER_TOOLS"
                for tgt in node.targets
                for n in ast.walk(tgt)
            )
            if hits:
                assign_count += 1
                if node not in top_level_nodes or len(node.targets) != 1 or not isinstance(node.targets[0], ast.Name):
                    print(f"!! ASSET_PRODUCER_TOOLS must be a single top-level tuple literal assignment in {source_label}", file=sys.stderr)
                    raise SystemExit(2)
                allowed_store_node = node.targets[0]
                source_tools = _extract_immutable_str_tuple(node.value)
        elif isinstance(node, ast.AnnAssign):
            hits = any(isinstance(n, ast.Name) and n.id == "ASSET_PRODUCER_TOOLS" for n in ast.walk(node.target))
            if hits:
                assign_count += 1
                if node not in top_level_nodes or not isinstance(node.target, ast.Name) or node.value is None:
                    print(f"!! ASSET_PRODUCER_TOOLS must be a single top-level tuple literal assignment in {source_label}", file=sys.stderr)
                    raise SystemExit(2)
                allowed_store_node = node.target
                source_tools = _extract_immutable_str_tuple(node.value)

    if assign_count != 1 or source_tools is None:
        print(
            f"!! ASSET_PRODUCER_TOOLS must be assigned exactly once in {source_label} (found {assign_count})",
            file=sys.stderr,
        )
        raise SystemExit(2)

    extra_stores = [
        n
        for n in _iter_module_scope(tree)
        if isinstance(n, ast.Name)
        and n.id == "ASSET_PRODUCER_TOOLS"
        and isinstance(n.ctx, (ast.Store, ast.Del))
        and n is not allowed_store_node
    ]
    if extra_stores:
        print(f"!! extra binding/rebinding of ASSET_PRODUCER_TOOLS forbidden in {source_label}", file=sys.stderr)
        raise SystemExit(2)
elif brief_json.is_file():
    source_label = "media_mcp/descriptions/brief_zh.json"
    try:
        brief_doc = json.loads(brief_json.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"!! failed reading {source_label}: {exc}", file=sys.stderr)
        raise SystemExit(2)
    if not isinstance(brief_doc, dict):
        print(f"!! invalid JSON object in {source_label}", file=sys.stderr)
        raise SystemExit(2)
    non_producer_tools = {
        "embed_batch_fetch",
        "asset_get",
        "assets_search",
        "asset_upload",
        "asset_again",
        "asset_delete",
        "asset_feedback_get",
        "asset_rate",
        "asset_set_in_library",
        "asset_tag",
        "assets_presence",
    }
    negated_asset_re = re.compile(
        r"(?:不返回|不产出|不会返回|不提供|不含|不包含|无|没有)"
        r"(?:[\s`\"'‘’“”]|任何|稳定|作品库|有效|新|的|或|与|及|、|/){0,12}"
        r"(?:asset_url|/assets/)"
        r"(?:(?:[\s`\"'‘’“”]|或|与|及|、|/){1,6}(?:asset_url|/assets/))?"
        r"|(?:does\s+not|doesn't|do\s+not|don't|not|never|without|no)\s+"
        r"(?:(?:return|produce|emit|include|contain)\s+)?"
        r"(?:(?:any|an?|the|stable)\s+)?"
        r"`?(?:asset_url|/assets/)`?"
        r"(?:\s*(?:or|and|/)\s*`?(?:asset_url|/assets/)`?)?",
        re.IGNORECASE,
    )

    non_asset_fallback_re = re.compile(
        r"(?:不返回|不产出|不会返回|不会产出|不提供|不含|不包含|无|没有)"
        r"(?:[\s`\"'‘’“”]|任何|稳定|作品库|有效|新|媒体|的|或|与|及|、|/){0,12}"
        r"(?:asset_url|/assets/|作品|资产|素材|成片|音频|图像)"
        r"|(?:does\s+not|doesn't|do\s+not|don't|not|never|without|no)\s+"
        r"(?:(?:return|produce|emit|include|contain)\s+)?"
        r"(?:(?:any|an?|the|stable|media)\s+)?"
        r"(?:`?(?:asset_url|/assets/)`?|assets?|outputs?|artifacts?)",
        re.IGNORECASE,
    )
    def _describes_asset_output(desc: object) -> bool:
        if not isinstance(desc, str):
            return False
        cleaned = negated_asset_re.sub("", desc)
        return "asset_url" in cleaned or "/assets/" in cleaned

    def _explicitly_non_asset(desc: object) -> bool:
        if not isinstance(desc, str) or _describes_asset_output(desc):
            return False
        return bool(negated_asset_re.search(desc) or non_asset_fallback_re.search(desc))

    has_asset_markers = any(_describes_asset_output(v) for v in brief_doc.values())
    if has_asset_markers:
        source_tools = {
            k
            for k, v in brief_doc.items()
            if k not in non_producer_tools and _describes_asset_output(v)
        }
    else:
        source_tools = {
            k
            for k, v in brief_doc.items()
            if (k.endswith("_fetch") or k == "tts")
            and k not in non_producer_tools
            and not _explicitly_non_asset(v)
        }
elif media_pkg.is_dir():
    print(
        "!! media_mcp/ directory present but neither media_mcp/_skills_meta.py nor media_mcp/descriptions/brief_zh.json found",
        file=sys.stderr,
    )
    raise SystemExit(2)

if source_tools is not None and source_tools != hooks_tools:
    missing = sorted(source_tools - hooks_tools)
    extra = sorted(hooks_tools - source_tools)
    print(
        f"!! asset-producer tool whitelist mismatch between {source_label} and hooks/hooks.json: "
        f"missing_in_hooks={missing} extra_in_hooks={extra}",
        file=sys.stderr,
    )
    raise SystemExit(2)
PY

TMP_PARENT=$(mktemp -d "${TMPDIR:-/tmp}/sync-media-skills.XXXXXX")
WRITES_STARTED=0
COMPLETED_OK=0
ROLLED_BACK_REPORTED=0
SKILLS_DIR_CLEAN_AT_START=0

do_rollback() {
  if [ "$ROLLED_BACK_REPORTED" -eq 1 ]; then
    return 0
  fi
  ROLLED_BACK_REPORTED=1
  set +e
  if [ "$SKILLS_DIR_CLEAN_AT_START" -ne 1 ]; then
    echo "!! partial change left in place (the skills directory was dirty before this run)" >&2
    echo "ROLLED_BACK no"
    return 0
  fi
  local ok=1
  if ! git -C "$REPO_ROOT" clean -fd -q -- plugins/vagaa-media/skills; then
    ok=0
  fi
  if ! git -C "$REPO_ROOT" checkout -q HEAD -- plugins/vagaa-media/skills; then
    ok=0
  fi
  if [ -f "$TMP_PARENT/orig/plugin.json" ]; then
    cat "$TMP_PARENT/orig/plugin.json" > "$PLUGIN_JSON" || ok=0
  fi
  if [ -f "$TMP_PARENT/orig/marketplace.json" ]; then
    cat "$TMP_PARENT/orig/marketplace.json" > "$MARKETPLACE_JSON" || ok=0
  fi
  if [ -f "$TMP_PARENT/orig/README.md" ]; then
    cat "$TMP_PARENT/orig/README.md" > "$README_MD" || ok=0
  fi
  local leftover
  leftover=$(git -C "$REPO_ROOT" status --porcelain --untracked-files=all -- plugins/vagaa-media/skills 2>/dev/null || echo "git-error")
  if [ "$ok" -eq 1 ] && [ -z "$leftover" ]; then
    echo "ROLLED_BACK yes"
  else
    echo "ROLLED_BACK no"
  fi
}

# shellcheck disable=SC2329
cleanup() {
  if [ "$WRITES_STARTED" -eq 1 ] && [ "$COMPLETED_OK" -eq 0 ]; then
    do_rollback || true
  fi
  rm -rf "$TMP_PARENT"
}
trap cleanup EXIT

NEW_DIR="$TMP_PARENT/skills-new"
EXPORT_LOG="$TMP_PARENT/export.log"

VERSION_ARGS=()
if [ "$HAS_VERSION" -eq 1 ]; then
  VERSION_ARGS=(--version "$VERSION")
fi

if ! "$EXPORT_SCRIPT" "$NEW_DIR" ${VERSION_ARGS[@]+"${VERSION_ARGS[@]}"} >"$EXPORT_LOG" 2>&1; then
  cat "$EXPORT_LOG" >&2
  exit 2
fi

if [ ! -d "$NEW_DIR" ]; then
  echo "!! export script succeeded but did not create directory: $NEW_DIR" >&2
  exit 2
fi

DIFF_FILE="$TMP_PARENT/diff.txt"

python3 - "$NEW_DIR" "$SKILLS_DIR" "$DIFF_FILE" <<'PY'
from __future__ import annotations

import hashlib
import os
import sys
from pathlib import Path

new_root = Path(sys.argv[1])
old_root = Path(sys.argv[2])
diff_out = Path(sys.argv[3])


def scan_tree(root: Path) -> dict[str, bytes]:
    entries: dict[str, bytes] = {}
    if not root.exists():
        return entries
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        filenames.sort()
        for fname in filenames:
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            if rel == "EXPORTED-FROM":
                continue
            if full.is_symlink():
                digest = hashlib.sha256(b"symlink:" + os.readlink(full).encode("utf-8", "surrogateescape")).digest()
            else:
                h = hashlib.sha256()
                with full.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                digest = h.digest()
            entries[rel] = digest
    return entries


new_map = scan_tree(new_root)
old_map = scan_tree(old_root)

changes: list[str] = []
for rel in sorted(set(new_map) | set(old_map)):
    in_new = rel in new_map
    in_old = rel in old_map
    if in_new and not in_old:
        changes.append(f"A {rel}")
    elif in_old and not in_new:
        changes.append(f"D {rel}")
    elif new_map[rel] != old_map[rel]:
        changes.append(f"M {rel}")

diff_out.write_text("\n".join(changes) + ("\n" if changes else ""), encoding="utf-8")
PY

CHANGE_COUNT=$(wc -l < "$DIFF_FILE" | tr -d ' ')

if [ "$CHANGE_COUNT" -gt 0 ] && [ "$CHECK_ONLY" -eq 1 ]; then
  echo "SKILLS_CONTENT changed $CHANGE_COUNT files"
  head -n 40 "$DIFF_FILE"
  if [ "$CHANGE_COUNT" -gt 40 ]; then
    echo "… +$((CHANGE_COUNT - 40)) more"
  fi
  exit 1
fi

# Validate three-way consistency, inspect HEAD state, and precompute staged edits in temp dir BEFORE any repo write.
BUMP_PLAN="$TMP_PARENT/bump-plan.txt"
ORIG_DIR="$TMP_PARENT/orig"
STAGED_DIR="$TMP_PARENT/staged"
mkdir -p "$ORIG_DIR" "$STAGED_DIR"

python3 - "$REPO_ROOT" "$BUMP_PLAN" "$ORIG_DIR" "$STAGED_DIR" "$CHANGE_COUNT" <<'PY'
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

repo_root = Path(sys.argv[1])
plan_path = Path(sys.argv[2])
orig_dir = Path(sys.argv[3])
staged_dir = Path(sys.argv[4])
change_count = int(sys.argv[5])

SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
README_VER_RE = re.compile(
    r"^\|\s*Plugin version\s*\|\s*\*\*([0-9]+\.[0-9]+\.[0-9]+)\*\*\s*\|$",
    re.MULTILINE,
)
JSON_TOKEN_RE = re.compile(
    r'"(?:\\.|[^"\\])*"|\s+|[{}\[\]:,]|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?|true|false|null'
)


def parse_semver(ver: object) -> tuple[int, int, int] | None:
    if not isinstance(ver, str):
        return None
    m = SEMVER_RE.match(ver)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def fail(msg: str) -> None:
    print(f"!! {msg}", file=sys.stderr)
    raise SystemExit(2)


def tokenize_json(text: str) -> list[tuple[str, int, int]]:
    tokens: list[tuple[str, int, int]] = []
    pos = 0
    for m in JSON_TOKEN_RE.finditer(text):
        if m.start() != pos:
            raise ValueError(f"unexpected JSON token at offset {pos}")
        pos = m.end()
        tok = m.group(0)
        if not tok.isspace():
            tokens.append((tok, m.start(), m.end()))
    if pos != len(text):
        raise ValueError(f"trailing unparsed JSON at offset {pos}")
    return tokens


def find_top_level_version_span(text: str) -> tuple[int, int]:
    tokens = tokenize_json(text)
    depth = 0
    i = 0
    while i < len(tokens):
        tok, _, _ = tokens[i]
        if tok == "{":
            depth += 1
        elif tok == "}":
            depth -= 1
        elif tok == "[":
            depth += 1
        elif tok == "]":
            depth -= 1
        elif (
            depth == 1
            and tok.startswith('"')
            and json.loads(tok) == "version"
            and i + 2 < len(tokens)
            and tokens[i + 1][0] == ":"
            and tokens[i + 2][0].startswith('"')
        ):
            return tokens[i + 2][1], tokens[i + 2][2]
        i += 1
    raise ValueError("top-level 'version' string not found")


def find_marketplace_plugin_version_span(text: str, target_name: str) -> tuple[int, int]:
    tokens = tokenize_json(text)
    depth = 0
    in_plugins_array = False
    plugins_array_depth = -1
    cur_obj_name: str | None = None
    cur_obj_ver_span: tuple[int, int] | None = None
    i = 0
    while i < len(tokens):
        tok, _, _ = tokens[i]
        if tok == "{":
            depth += 1
            if in_plugins_array and depth == plugins_array_depth + 1:
                cur_obj_name = None
                cur_obj_ver_span = None
        elif tok == "}":
            if in_plugins_array and depth == plugins_array_depth + 1:
                if cur_obj_name == target_name:
                    if cur_obj_ver_span is None:
                        raise ValueError(f"plugin {target_name!r} has no 'version' string")
                    return cur_obj_ver_span
            depth -= 1
        elif tok == "[":
            depth += 1
            if (
                not in_plugins_array
                and depth == 2
                and i >= 2
                and tokens[i - 1][0] == ":"
                and tokens[i - 2][0].startswith('"')
                and json.loads(tokens[i - 2][0]) == "plugins"
            ):
                in_plugins_array = True
                plugins_array_depth = depth
        elif tok == "]":
            if in_plugins_array and depth == plugins_array_depth:
                in_plugins_array = False
                plugins_array_depth = -1
            depth -= 1
        elif (
            in_plugins_array
            and depth == plugins_array_depth + 1
            and tok.startswith('"')
            and i + 2 < len(tokens)
            and tokens[i + 1][0] == ":"
            and tokens[i + 2][0].startswith('"')
        ):
            key = json.loads(tok)
            if key == "name":
                cur_obj_name = json.loads(tokens[i + 2][0])
            elif key == "version":
                cur_obj_ver_span = (tokens[i + 2][1], tokens[i + 2][2])
        i += 1
    raise ValueError(f"plugin {target_name!r} version span not found in marketplace.json")


def render_single_line_span_update(text: str, span: tuple[int, int], new_literal: str, label: str) -> str:
    updated = text[: span[0]] + new_literal + text[span[1] :]
    old_lines = text.splitlines()
    new_lines = updated.splitlines()
    if len(old_lines) != len(new_lines):
        raise ValueError(f"{label}: line count changed during single-value update")
    changed = sum(1 for a, b in zip(old_lines, new_lines) if a != b)
    if changed != 1:
        raise ValueError(f"{label}: expected 1 changed line, got {changed}")
    json.loads(updated)
    return updated


pj_path = repo_root / "plugins/vagaa-media/.claude-plugin/plugin.json"
mp_path = repo_root / ".claude-plugin/marketplace.json"
rm_path = repo_root / "plugins/vagaa-media/README.md"

try:
    pj_text = pj_path.read_text(encoding="utf-8")
    mp_text = mp_path.read_text(encoding="utf-8")
    rm_text = rm_path.read_text(encoding="utf-8")
    pj_doc = json.loads(pj_text)
    mp_doc = json.loads(mp_text)
except (OSError, ValueError) as exc:
    fail(f"failed reading version metadata: {exc}")

pj_ver = pj_doc.get("version") if isinstance(pj_doc, dict) else None
plugins = mp_doc.get("plugins") if isinstance(mp_doc, dict) else None
if not isinstance(plugins, list):
    fail("marketplace.json: 'plugins' must be a list")

vagaa_entries = [p for p in plugins if isinstance(p, dict) and p.get("name") == "vagaa-media"]
if len(vagaa_entries) != 1:
    fail(f"marketplace.json: expected 1 'vagaa-media' entry, found {len(vagaa_entries)}")
mp_ver = vagaa_entries[0].get("version")

rm_matches = README_VER_RE.findall(rm_text)
if len(rm_matches) != 1:
    fail(f"plugins/vagaa-media/README.md: expected 1 Plugin version row, found {len(rm_matches)}")
rm_ver = rm_matches[0]

if not (pj_ver == mp_ver == rm_ver):
    fail(f"three-way version mismatch: plugin.json={pj_ver!r} marketplace.json={mp_ver!r} README.md={rm_ver!r}")

cur_tuple = parse_semver(pj_ver)
if cur_tuple is None:
    fail(f"non-semver vagaa-media version: {pj_ver!r}")

head_res = subprocess.run(
    ["git", "-C", str(repo_root), "show", "HEAD:plugins/vagaa-media/.claude-plugin/plugin.json"],
    capture_output=True,
    text=True,
    timeout=10,
)
if head_res.returncode != 0:
    fail(f"failed reading HEAD baseline plugin.json: {head_res.stderr.strip()}")

try:
    base_ver = json.loads(head_res.stdout).get("version")
except ValueError as exc:
    fail(f"invalid HEAD baseline plugin.json: {exc}")

base_tuple = parse_semver(base_ver)
if base_tuple is None:
    fail(f"non-semver HEAD baseline version: {base_ver!r}")

if cur_tuple < base_tuple:
    fail(f"working tree version {pj_ver} is behind HEAD baseline {base_ver}")

# Check whether skills directory is clean at start (for safe rollback) and whether normalized content differs from HEAD.
st_res = subprocess.run(
    ["git", "-C", str(repo_root), "status", "--porcelain", "--untracked-files=all", "--", "plugins/vagaa-media/skills"],
    capture_output=True,
    text=True,
    timeout=10,
)
if st_res.returncode != 0:
    fail(f"git status failed: {st_res.stderr.strip()}")
skills_dir_clean = "1" if not st_res.stdout.strip() else "0"

diff_res = subprocess.run(
    ["git", "-C", str(repo_root), "diff", "-z", "--name-only", "HEAD", "--", "plugins/vagaa-media/skills"],
    capture_output=True,
    timeout=10,
)
if diff_res.returncode != 0:
    fail(f"git diff HEAD failed: {diff_res.stderr.decode('utf-8', 'replace').strip()}")
untracked_res = subprocess.run(
    ["git", "-C", str(repo_root), "ls-files", "-z", "--others", "--exclude-standard", "--", "plugins/vagaa-media/skills"],
    capture_output=True,
    timeout=10,
)
if untracked_res.returncode != 0:
    fail(f"git ls-files failed: {untracked_res.stderr.decode('utf-8', 'replace').strip()}")

changed_vs_head = {
    p for p in (diff_res.stdout.decode("utf-8", "surrogateescape").split("\0") + untracked_res.stdout.decode("utf-8", "surrogateescape").split("\0"))
    if p and p != "plugins/vagaa-media/skills/EXPORTED-FROM"
}
skills_content_dirty_vs_head = "1" if changed_vs_head else "0"

if cur_tuple > base_tuple:
    new_ver = pj_ver
    status = "already"
elif change_count == 0 and skills_content_dirty_vs_head == "0":
    new_ver = pj_ver
    status = "none"
else:
    new_ver = f"{cur_tuple[0]}.{cur_tuple[1]}.{cur_tuple[2] + 1}"
    if parse_semver(new_ver) is None:
        fail(f"bumped patch version {new_ver!r} exceeds semver bounds")
    status = "bumped"

# Save original metadata bytes and precompute + validate staged version edits before any repo write.
(orig_dir / "plugin.json").write_text(pj_text, encoding="utf-8")
(orig_dir / "marketplace.json").write_text(mp_text, encoding="utf-8")
(orig_dir / "README.md").write_text(rm_text, encoding="utf-8")

if status == "bumped":
    try:
        new_literal = json.dumps(new_ver)
        pj_span = find_top_level_version_span(pj_text)
        if json.loads(pj_text[pj_span[0] : pj_span[1]]) != pj_ver:
            raise ValueError("plugin.json version token mismatch")
        pj_updated = render_single_line_span_update(pj_text, pj_span, new_literal, "plugin.json")

        mp_span = find_marketplace_plugin_version_span(mp_text, "vagaa-media")
        if json.loads(mp_text[mp_span[0] : mp_span[1]]) != pj_ver:
            raise ValueError("marketplace.json vagaa-media version token mismatch")
        mp_updated = render_single_line_span_update(mp_text, mp_span, new_literal, "marketplace.json")

        rm_updated, n = re.subn(
            r"^(\|\s*Plugin version\s*\|\s*\*\*)([0-9]+\.[0-9]+\.[0-9]+)(\*\*\s*\|)$",
            rf"\g<1>{new_ver}\g<3>",
            rm_text,
            flags=re.MULTILINE,
        )
        if n != 1 or README_VER_RE.findall(rm_updated) != [new_ver]:
            raise ValueError(f"README.md: expected 1 Plugin version replacement, got {n}")
        if len(rm_text.splitlines()) != len(rm_updated.splitlines()):
            raise ValueError("README.md: line count changed during version update")
        if sum(1 for a, b in zip(rm_text.splitlines(), rm_updated.splitlines()) if a != b) != 1:
            raise ValueError("README.md: expected 1 changed line")
    except ValueError as exc:
        fail(f"failed precomputing version updates: {exc}")

    (staged_dir / "plugin.json").write_text(pj_updated, encoding="utf-8")
    (staged_dir / "marketplace.json").write_text(mp_updated, encoding="utf-8")
    (staged_dir / "README.md").write_text(rm_updated, encoding="utf-8")

plan_path.write_text(
    f"{status}\n{pj_ver}\n{new_ver}\n{skills_dir_clean}\n{skills_content_dirty_vs_head}\n",
    encoding="utf-8",
)
PY

{
  IFS= read -r BUMP_STATUS
  IFS= read -r OLD_VER
  IFS= read -r NEW_VER
  IFS= read -r SKILLS_DIR_CLEAN_AT_START
  IFS= read -r SKILLS_CONTENT_DIRTY_VS_HEAD
} < "$BUMP_PLAN"

apply_staged_versions() {
  if [ "$BUMP_STATUS" = "bumped" ]; then
    cat "$STAGED_DIR/plugin.json" > "$PLUGIN_JSON"
    cat "$STAGED_DIR/marketplace.json" > "$MARKETPLACE_JSON"
    cat "$STAGED_DIR/README.md" > "$README_MD"
  fi
}

run_check_versions() {
  local base_ref="${KIT_BASE_REF:-HEAD}"
  local check_out
  # Preserve stderr warnings (e.g. missing KIT_BASE_REF) instead of swallowing them.
  if ! check_out=$(KIT_BASE_REF="$base_ref" python3 "$CHECK_VERSIONS" all "$REPO_ROOT" "$base_ref"); then
    [ -n "$check_out" ] && printf '%s\n' "$check_out" >&2
    return 1
  fi
  return 0
}

if [ "$CHANGE_COUNT" -eq 0 ]; then
  if [ "$SKILLS_CONTENT_DIRTY_VS_HEAD" -eq 1 ] && [ "$BUMP_STATUS" = "bumped" ]; then
    if [ "$CHECK_ONLY" -eq 1 ]; then
      echo "SKILLS_CONTENT unchanged (resumed: version bump was missing)"
      exit 1
    fi
    WRITES_STARTED=1
    if [ -f "$NEW_DIR/EXPORTED-FROM" ]; then
      if ! cp "$NEW_DIR/EXPORTED-FROM" "$SKILLS_DIR/EXPORTED-FROM"; then
        echo "!! failed updating EXPORTED-FROM on resumed sync" >&2
        do_rollback
        exit 2
      fi
    fi
    if ! apply_staged_versions; then
      echo "!! failed writing staged version files" >&2
      do_rollback
      exit 2
    fi
    if ! run_check_versions; then
      do_rollback
      exit 2
    fi
    COMPLETED_OK=1
    echo "SKILLS_CONTENT unchanged (resumed: version bump was missing)"
    echo "VERSION_BUMP $OLD_VER -> $NEW_VER"
    exit 0
  fi
  echo "SKILLS_CONTENT unchanged"
  echo "VERSION_BUMP none"
  exit 0
fi

WRITES_STARTED=1

if ! mkdir -p "$SKILLS_DIR" || ! rsync -a --delete --checksum "$NEW_DIR/" "$SKILLS_DIR/"; then
  echo "!! failed syncing skills directory" >&2
  do_rollback
  exit 2
fi

if ! apply_staged_versions; then
  echo "!! failed writing staged version files" >&2
  do_rollback
  exit 2
fi

if ! run_check_versions; then
  do_rollback
  exit 2
fi

COMPLETED_OK=1

EXPORTED_FROM_LINE="(none)"
if [ -f "$NEW_DIR/EXPORTED-FROM" ]; then
  EXPORTED_FROM_LINE=$(tr -d '\r\n' < "$NEW_DIR/EXPORTED-FROM")
fi

echo "SKILLS_CONTENT changed $CHANGE_COUNT files"
if [ "$BUMP_STATUS" = "bumped" ]; then
  echo "VERSION_BUMP $OLD_VER -> $NEW_VER"
else
  echo "VERSION_BUMP already $NEW_VER"
fi
echo "EXPORTED-FROM: $EXPORTED_FROM_LINE"
echo "NEXT: review git diff, run tests/run-offline-tests.sh, commit"
exit 0
