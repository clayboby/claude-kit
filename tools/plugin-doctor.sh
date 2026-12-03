#!/usr/bin/env bash
# plugin-doctor.sh — read-only Claude Code plugin scope & marketplace doctor.
#
# Strictly read-only and zero-credential: reads ONLY
#   <config-dir>/plugins/installed_plugins.json
#   <config-dir>/plugins/known_marketplaces.json
# Never opens .credentials.json, settings.json, keychain, or plugin option env vars.
#
# Usage:
#   tools/plugin-doctor.sh [--config-dir <dir>] [--json]
#
# Exit codes:
#   0  clean (no multi-scope version conflicts)
#   1  one or more multi-scope version conflicts detected
#   2  usage error or malformed plugin state JSON
set -euo pipefail

usage() {
  cat >&2 <<'EOF'
usage: tools/plugin-doctor.sh [--config-dir <dir>] [--json]
EOF
  exit 2
}

CONFIG_DIR="${CLAUDE_CONFIG_DIR:-${HOME:-}/.claude}"
JSON_OUT=0

while [ $# -gt 0 ]; do
  case "$1" in
    --config-dir)
      [ $# -ge 2 ] || usage
      [ -n "$2" ] || usage
      CONFIG_DIR="$2"
      shift 2
      ;;
    --config-dir=*)
      CONFIG_DIR="${1#--config-dir=}"
      [ -n "$CONFIG_DIR" ] || usage
      shift
      ;;
    --json)
      JSON_OUT=1
      shift
      ;;
    -h|--help)
      cat <<'EOF'
plugin-doctor.sh — read-only multi-scope plugin & marketplace diagnostics.

Options:
  --config-dir <dir>  Claude Code config directory (default: ${CLAUDE_CONFIG_DIR:-$HOME/.claude})
  --json              Emit machine-readable JSON output
  -h, --help          Show this help

Reads ONLY plugins/installed_plugins.json and plugins/known_marketplaces.json.
Never touches .credentials.json, settings.json, or any secrets.
EOF
      exit 0
      ;;
    *)
      usage
      ;;
  esac
done

python3 - "$CONFIG_DIR" "$JSON_OUT" <<'PY'
import json
import sys
from pathlib import Path

config_dir = Path(sys.argv[1])
json_out = sys.argv[2] == "1"

installed_path = config_dir / "plugins" / "installed_plugins.json"
marketplaces_path = config_dir / "plugins" / "known_marketplaces.json"


def load_optional_json(path: Path, label: str):
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"!! failed reading {label}: {exc}", file=sys.stderr)
        raise SystemExit(2)


installed_raw = load_optional_json(installed_path, "installed_plugins.json")
marketplaces_raw = load_optional_json(marketplaces_path, "known_marketplaces.json")

# Parse installed_plugins.json (supports v2 {"version": 2, "plugins": {id: [...]}} or flat dict)
plugins_map = {}
if isinstance(installed_raw, dict):
    if isinstance(installed_raw.get("plugins"), dict):
        plugins_map = installed_raw["plugins"]
    elif "version" not in installed_raw:
        plugins_map = installed_raw

plugins_report = []
conflicts_report = []

for plugin_id in sorted(plugins_map.keys()):
    raw_entries = plugins_map[plugin_id]
    if isinstance(raw_entries, dict):
        entries = [raw_entries]
    elif isinstance(raw_entries, list):
        entries = [e for e in raw_entries if isinstance(e, dict)]
    else:
        entries = []

    scopes = []
    for entry in entries:
        scope_name = entry.get("scope") if isinstance(entry.get("scope"), str) else "unknown"
        version = entry.get("version") if isinstance(entry.get("version"), str) else "unknown"
        enabled = entry.get("enabled") if isinstance(entry.get("enabled"), bool) else None
        project_path = entry.get("projectPath") if isinstance(entry.get("projectPath"), str) else None
        last_updated = entry.get("lastUpdated") if isinstance(entry.get("lastUpdated"), str) else None
        scopes.append(
            {
                "scope": scope_name,
                "version": version,
                "enabled": enabled,
                "project_path": project_path,
                "last_updated": last_updated,
            }
        )

    distinct_versions = {s["version"] for s in scopes}
    distinct_scopes = {s["scope"] for s in scopes}
    is_conflict = len(scopes) > 1 and len(distinct_versions) > 1

    cleanup_commands = []
    if is_conflict:
        # In Claude Code, project/local scopes shadow user scope.
        shadow_scopes = [sc for sc in ("project", "local") if sc in distinct_scopes]
        if shadow_scopes:
            for sc in shadow_scopes:
                cleanup_commands.append(f"claude plugin uninstall {plugin_id} --scope {sc}")
        else:
            for sc in sorted(distinct_scopes):
                cleanup_commands.append(f"claude plugin uninstall {plugin_id} --scope {sc}")

    item = {
        "plugin": plugin_id,
        "scopes": scopes,
        "conflict": is_conflict,
        "cleanup_commands": cleanup_commands,
    }
    plugins_report.append(item)
    if is_conflict:
        conflicts_report.append(
            {
                "plugin": plugin_id,
                "scopes": scopes,
                "cleanup_commands": cleanup_commands,
            }
        )

marketplaces_report = []
if isinstance(marketplaces_raw, dict):
    for mname in sorted(marketplaces_raw.keys()):
        entry = marketplaces_raw[mname]
        if not isinstance(entry, dict):
            continue
        src = entry.get("source")
        source_type = "unknown"
        source_ref = None
        if isinstance(src, dict):
            if isinstance(src.get("source"), str):
                source_type = src["source"]
            for key in ("repo", "path", "url"):
                if isinstance(src.get(key), str):
                    source_ref = src[key]
                    break
        elif isinstance(src, str):
            source_type = src
        last_updated = entry.get("lastUpdated") if isinstance(entry.get("lastUpdated"), str) else None
        marketplaces_report.append(
            {
                "name": mname,
                "source_type": source_type,
                "source_ref": source_ref,
                "last_updated": last_updated,
            }
        )

result = {
    "config_dir": str(config_dir),
    "plugins": plugins_report,
    "conflicts": conflicts_report,
    "marketplaces": marketplaces_report,
}

if json_out:
    print(json.dumps(result, ensure_ascii=False, indent=2))
else:
    print(f"Plugin Doctor (read-only): {config_dir}")
    print()
    print("Installed plugins:")
    if not plugins_report:
        print("  (none)")
    for item in plugins_report:
        flag = "  [CONFLICT: multi-scope version shadowing]" if item["conflict"] else ""
        print(f"  - {item['plugin']}{flag}")
        for sc in item["scopes"]:
            en = "enabled" if sc["enabled"] is True else ("disabled" if sc["enabled"] is False else "installed")
            extra = f" project={sc['project_path']}" if sc["project_path"] else ""
            print(f"      scope={sc['scope']} version={sc['version']} status={en}{extra}")
        for cmd in item["cleanup_commands"]:
            print(f"      fix: {cmd}")
    print()
    print("Known marketplaces:")
    if not marketplaces_report:
        print("  (none)")
    for m in marketplaces_report:
        ref = f" ({m['source_ref']})" if m["source_ref"] else ""
        upd = m["last_updated"] or "unknown"
        print(f"  - {m['name']}: type={m['source_type']}{ref} lastUpdated={upd}")
    print()
    if conflicts_report:
        print(f"SUMMARY: {len(conflicts_report)} dual-scope version conflict(s) detected.")
    else:
        print("SUMMARY: clean (no dual-scope version conflicts detected).")

raise SystemExit(1 if conflicts_report else 0)
PY
