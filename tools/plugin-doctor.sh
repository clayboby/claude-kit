#!/usr/bin/env bash
# plugin-doctor.sh — read-only Claude Code plugin scope & marketplace doctor.
#
# Strictly read-only and zero-credential: reads ONLY
#   <config-dir>/plugins/installed_plugins.json
#   <config-dir>/plugins/known_marketplaces.json
# via O_NOFOLLOW | O_NONBLOCK directory-relative file descriptors with a 4 MiB
# regular-file cap. Never follows symlinks, never blocks on FIFOs, never opens
# .credentials.json, settings.json, keychain, or plugin option env vars, and
# strips userinfo/query/fragment from marketplace URLs before printing.
#
# Usage:
#   tools/plugin-doctor.sh [--config-dir <dir>] [--json]
#
# Exit codes:
#   0  clean (no shadowing multi-scope version conflicts)
#   1  one or more shadowing version conflicts detected
#   2  usage error, unsafe file/symlink, or malformed plugin state JSON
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

Reads ONLY plugins/installed_plugins.json and plugins/known_marketplaces.json
using O_NOFOLLOW + O_NONBLOCK with a 4 MiB regular-file limit.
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
import errno
import json
import os
import stat
import sys
from urllib.parse import urlsplit

MAX_FILE_BYTES = 4 * 1024 * 1024
O_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
O_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
O_NONBLOCK = getattr(os, "O_NONBLOCK", 0)

config_dir_str = sys.argv[1]
json_out = sys.argv[2] == "1"


def fail(msg: str) -> None:
    print(f"!! {msg}", file=sys.stderr)
    raise SystemExit(2)


def open_dir_nofollow(path_or_name: str, label: str, *, dir_fd: int | None = None) -> int | None:
    flags = os.O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC
    try:
        if dir_fd is None:
            fd = os.open(path_or_name, flags)
        else:
            fd = os.open(path_or_name, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            fail(f"refusing symlink directory for {label}")
        if exc.errno == errno.ENOTDIR:
            try:
                lst = os.lstat(path_or_name, dir_fd=dir_fd) if dir_fd is not None else os.lstat(path_or_name)
                if stat.S_ISLNK(lst.st_mode):
                    fail(f"refusing symlink directory for {label}")
            except OSError:
                pass
        fail(f"failed opening directory {label}: {exc}")
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        os.close(fd)
        fail(f"expected directory for {label}")
    return fd


def load_optional_json_at(dir_fd: int, filename: str, label: str):
    flags = os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC
    try:
        fd = os.open(filename, flags, dir_fd=dir_fd)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            fail(f"refusing symlink for {label}")
        fail(f"failed opening {label}: {exc}")

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            fail(f"refusing non-regular file for {label}")
        if st.st_size > MAX_FILE_BYTES:
            fail(f"{label} exceeds {MAX_FILE_BYTES} byte limit")

        chunks = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_FILE_BYTES:
                fail(f"{label} exceeds {MAX_FILE_BYTES} byte limit")
            chunks.append(chunk)
    except OSError as exc:
        fail(f"failed reading {label}: {exc}")
    finally:
        os.close(fd)

    try:
        return json.loads(b"".join(chunks).decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        fail(f"malformed JSON in {label}: {exc}")


def sanitize_source_ref(ref: str) -> str:
    """Strip userinfo, query, and fragment from URL-like marketplace sources."""
    s = ref.strip()
    if "://" in s:
        try:
            parts = urlsplit(s)
        except ValueError:
            return "[redacted-url]"
        scheme = parts.scheme.lower()
        host = parts.hostname
        if not scheme or not host:
            return "[redacted-url]"
        host_fmt = f"[{host}]" if ":" in host else host
        try:
            port = parts.port
        except ValueError:
            return "[redacted-url]"
        netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
        return f"{scheme}://{netloc}{parts.path}"

    # Handle SCP-style git URLs (e.g. user:token@host:org/repo.git?x=1)
    if "@" in s and ":" in s.split("@", 1)[1]:
        after_at = s.split("@", 1)[1]
        after_at = after_at.split("?", 1)[0].split("#", 1)[0]
        return after_at

    if "?" in s or "#" in s:
        return s.split("?", 1)[0].split("#", 1)[0]
    return s


installed_raw = None
marketplaces_raw = None

cfg_fd = open_dir_nofollow(config_dir_str, "config_dir")
if cfg_fd is not None:
    try:
        plugins_fd = open_dir_nofollow("plugins", "plugins", dir_fd=cfg_fd)
        if plugins_fd is not None:
            try:
                installed_raw = load_optional_json_at(
                    plugins_fd, "installed_plugins.json", "installed_plugins.json"
                )
                marketplaces_raw = load_optional_json_at(
                    plugins_fd, "known_marketplaces.json", "known_marketplaces.json"
                )
            finally:
                os.close(plugins_fd)
    finally:
        os.close(cfg_fd)

# Strictly validate installed_plugins.json structure
plugins_map = {}
if installed_raw is not None:
    if not isinstance(installed_raw, dict):
        fail("installed_plugins.json: top-level JSON must be an object")
    if "version" in installed_raw:
        if not isinstance(installed_raw.get("plugins"), dict):
            fail("installed_plugins.json: 'plugins' must be an object")
        plugins_map = installed_raw["plugins"]
    elif "plugins" in installed_raw and isinstance(installed_raw["plugins"], dict):
        plugins_map = installed_raw["plugins"]
    else:
        plugins_map = installed_raw

plugins_report = []
conflicts_report = []

for plugin_id in sorted(plugins_map.keys()):
    raw_entries = plugins_map[plugin_id]
    if isinstance(raw_entries, dict):
        entries = [raw_entries]
    elif isinstance(raw_entries, list):
        if not all(isinstance(e, dict) for e in raw_entries):
            fail(f"installed_plugins.json: entries for {plugin_id!r} must be objects")
        entries = raw_entries
    else:
        fail(f"installed_plugins.json: value for {plugin_id!r} must be a list or object")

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

    # Conflict only when entries actually shadow each other:
    #   1) user scope has multiple distinct versions, OR
    #   2) user scope exists and a project/local/other entry has a different version, OR
    #   3) multiple entries share the same project_path with distinct versions.
    # Different projectPath entries with no user scope do NOT shadow each other.
    user_entries = [s for s in scopes if s["scope"] == "user"]
    user_versions = {s["version"] for s in user_entries}
    non_user_entries = [s for s in scopes if s["scope"] != "user"]

    by_project: dict[str | None, list[dict]] = {}
    for s in non_user_entries:
        by_project.setdefault(s["project_path"], []).append(s)

    is_conflict = False
    conflict_targets: list[tuple[str, str | None]] = []

    if len(user_versions) > 1:
        is_conflict = True

    for proj_path, grp in sorted(by_project.items(), key=lambda kv: (kv[0] is None, kv[0] or "")):
        grp_versions = {s["version"] for s in grp}
        shadows_user = bool(user_versions) and any(v not in user_versions for v in grp_versions)
        intra_project_conflict = len(grp) > 1 and len(grp_versions) > 1
        if shadows_user or intra_project_conflict:
            is_conflict = True
            for s in grp:
                if shadows_user and s["version"] in user_versions and not intra_project_conflict:
                    continue
                target = (s["scope"], s["project_path"])
                if target not in conflict_targets:
                    conflict_targets.append(target)

    cleanup_commands = []
    cleanup_actions = []
    if is_conflict:
        if conflict_targets:
            for sc, proj_path in conflict_targets:
                base_cmd = f"claude plugin uninstall {plugin_id} --scope {sc}"
                if proj_path:
                    hint = f"在 {proj_path} 目录下执行 {base_cmd}"
                else:
                    hint = base_cmd
                cleanup_commands.append(hint)
                cleanup_actions.append(
                    {
                        "scope": sc,
                        "project_path": proj_path,
                        "command": base_cmd,
                        "hint": hint,
                    }
                )
        else:
            base_cmd = f"claude plugin uninstall {plugin_id} --scope user"
            cleanup_commands.append(base_cmd)
            cleanup_actions.append(
                {
                    "scope": "user",
                    "project_path": None,
                    "command": base_cmd,
                    "hint": base_cmd,
                }
            )

    item = {
        "plugin": plugin_id,
        "scopes": scopes,
        "conflict": is_conflict,
        "cleanup_commands": cleanup_commands,
        "cleanup_actions": cleanup_actions,
    }
    plugins_report.append(item)
    if is_conflict:
        conflicts_report.append(
            {
                "plugin": plugin_id,
                "scopes": scopes,
                "cleanup_commands": cleanup_commands,
                "cleanup_actions": cleanup_actions,
            }
        )

marketplaces_report = []
if marketplaces_raw is not None:
    if not isinstance(marketplaces_raw, dict):
        fail("known_marketplaces.json: top-level JSON must be an object")
    for mname in sorted(marketplaces_raw.keys()):
        entry = marketplaces_raw[mname]
        if not isinstance(entry, dict):
            fail(f"known_marketplaces.json: entry {mname!r} must be an object")
        src = entry.get("source")
        source_type = "unknown"
        source_ref = None
        if isinstance(src, dict):
            if isinstance(src.get("source"), str):
                source_type = sanitize_source_ref(src["source"])
            for key in ("repo", "path", "url"):
                if isinstance(src.get(key), str):
                    source_ref = sanitize_source_ref(src[key])
                    break
        elif isinstance(src, str):
            source_type = sanitize_source_ref(src)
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
    "config_dir": config_dir_str,
    "plugins": plugins_report,
    "conflicts": conflicts_report,
    "marketplaces": marketplaces_report,
}

if json_out:
    print(json.dumps(result, ensure_ascii=False, indent=2))
else:
    print(f"Plugin Doctor (read-only): {config_dir_str}")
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
