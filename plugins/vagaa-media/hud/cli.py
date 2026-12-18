"""Zero-token CLI controller for vagaa-media HUD (mode, drawer, MOD_UI, desktop, install)."""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import getpass
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import time
from typing import Any, Iterator

from . import companion, creds, model, render, syncd

_HISTORICAL_HUD_LINE_RE = re.compile(
    r"^.*/vagaa-media/(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)/scripts/vagaa-hud-line\Z"
)
_TRAMPOLINE_HUD_LINE_RE = re.compile(
    r"^.*/vagaa-media/bin/vagaa-hud-line\Z"
)
_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")

_TRAMPOLINE_MAGIC = "# VAGAA_HUD_TRAMPOLINE_V2"
_LEGACY_TRAMPOLINE_MAGIC = "# Versionless stable trampoline for vagaa-media HUD"
_TRAMPOLINE_LINE_MARKERS = (_TRAMPOLINE_MAGIC, _LEGACY_TRAMPOLINE_MAGIC)
_HUD_CLI_TRAMPOLINE_MAGIC = "# VAGAA_HUD_CLI_TRAMPOLINE_V1"
_LOCAL_BIN_PERMANENT_MAGIC = "# VAGAA_HUD_LOCAL_BIN_TRAMPOLINE_V1"
_LOCAL_BIN_PERMANENT_MARKERS = (_LOCAL_BIN_PERMANENT_MAGIC, _HUD_CLI_TRAMPOLINE_MAGIC)
_MANAGED_CACHE_BIN_FILES = frozenset({"vagaa-hud", "vagaa-hud-line", "current-plugin-root", "publish.lock"})
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_LOCAL_BIN_TRAMPOLINE_SCRIPT = r"""#!/bin/sh
# VAGAA_HUD_LOCAL_BIN_TRAMPOLINE_V1
# Immutable permanent PATH trampoline for vagaa-media HUD (created once via O_EXCL, never overwritten).
set -eu
CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME:-/nonexistent}/.cache}/vagaa-media}"
TARGET="$CACHE_DIR/bin/vagaa-hud"
if [ -f "$TARGET" ] && [ ! -L "$TARGET" ] && [ -x "$TARGET" ] && [ -O "$TARGET" ]; then
  exec "$TARGET" "$@"
fi
printf '[vagaa-hud] 未找到有效的 vagaa-media 缓存入口（%s），请先在插件目录运行 scripts/vagaa-hud install --apply\n' "$TARGET" >&2
exit 127
"""

_HUD_CLI_TRAMPOLINE_SCRIPT = r"""#!/bin/sh
# VAGAA_HUD_CLI_TRAMPOLINE_V1
# Versionless stable CLI trampoline for vagaa-media HUD (stored exclusively inside private cache dir).
set -eu
SELF_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"
CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME:-/nonexistent}/.cache}/vagaa-media}"
ROOT_FILE="$SELF_DIR/current-plugin-root"
if [ ! -f "$ROOT_FILE" ] || [ -L "$ROOT_FILE" ] || [ ! -O "$ROOT_FILE" ]; then
  ROOT_FILE="$CACHE_DIR/bin/current-plugin-root"
fi
TARGET=""
if [ -f "$ROOT_FILE" ] && [ ! -L "$ROOT_FILE" ] && [ -O "$ROOT_FILE" ]; then
  IFS= read -r _pr < "$ROOT_FILE" 2>/dev/null || true
  case "$_pr" in
    /*)
      _cand="$_pr/scripts/vagaa-hud"
      if [ -f "$_cand" ] && [ ! -L "$_cand" ] && [ -x "$_cand" ] && [ -O "$_cand" ]; then
        TARGET="$_cand"
      fi
      ;;
  esac
fi
if [ -n "$TARGET" ]; then
  exec "$TARGET" "$@"
fi
printf '[vagaa-hud] 未找到有效的 vagaa-media 插件目录，请先在插件目录运行 scripts/vagaa-hud install --apply\n' >&2
exit 127
"""

_TRAMPOLINE_SCRIPT = r"""#!/bin/sh
# VAGAA_HUD_TRAMPOLINE_V2
# Versionless stable trampoline for vagaa-media HUD (auto-updated on SessionStart).
set -eu
SELF_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"
CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-$(CDPATH= cd -- "$SELF_DIR/.." && pwd -P)}"
ROOT_FILE="$SELF_DIR/current-plugin-root"
TARGET=""
if [ -f "$ROOT_FILE" ] && [ ! -L "$ROOT_FILE" ] && [ -O "$ROOT_FILE" ]; then
  IFS= read -r _pr < "$ROOT_FILE" 2>/dev/null || true
  case "$_pr" in
    /*)
      _cand="$_pr/scripts/vagaa-hud-line"
      if [ -f "$_cand" ] && [ ! -L "$_cand" ] && [ -x "$_cand" ] && [ -O "$_cand" ]; then
        TARGET="$_cand"
      fi
      ;;
  esac
fi
if [ -n "$TARGET" ]; then
  export VAGAA_HUD_CACHE_DIR="$CACHE_DIR"
  exec "$TARGET" "$@"
fi
_run_wrap_bounded() {
  _wcmd="$1"
  _wtout="${VAGAA_HUD_WRAP_TIMEOUT_S:-2}"
  case "$_wtout" in
    ''|*[!0-9]*) _wtout=2 ;;
  esac
  if [ "$_wtout" -lt 1 ]; then
    _wtout=1
  elif [ "$_wtout" -gt 5 ]; then
    _wtout=5
  fi

  _wdir="$(mktemp -d "${TMPDIR:-/tmp}/vagaa-wrap.XXXXXX" 2>/dev/null || true)"
  if [ -z "$_wdir" ]; then
    return 0
  fi
  chmod 700 "$_wdir" 2>/dev/null || true
  _wtmp="$_wdir/out"
  if ! : >"$_wtmp" 2>/dev/null; then
    rm -rf "$_wdir" 2>/dev/null || true
    return 0
  fi
  chmod 600 "$_wtmp" 2>/dev/null || true

  _wfifo=""
  _has_stdin=0
  if [ ! -t 0 ]; then
    _wfifo="$_wdir/in"
    if mkfifo -m 600 "$_wfifo" 2>/dev/null; then
      _has_stdin=1
      exec 3<&0
    else
      _wfifo=""
    fi
  fi

  _sup_sh='
    _wcmd="$1"; _wtmp="$2"; _wfifo="$3"; _has_stdin="$4"; _wdir="$5"
    _fpid=""; _cpid=""
    if [ "$_has_stdin" = "1" ]; then
      (
        exec 0<&3 3<&-
        if command -v head >/dev/null 2>&1; then
          exec head -c 65536 >"$_wfifo" 2>/dev/null
        else
          exec dd bs=65536 count=1 >"$_wfifo" 2>/dev/null
        fi
      ) >/dev/null 2>&1 &
      _fpid=$!
      printf "%s\n" "$_fpid" >"$_wdir/fpid" 2>/dev/null || true
      (
        exec 3<&-
        ulimit -f 16 2>/dev/null || true
        unset VAGAA_HUD_WRAP_CMD
        VAGAA_HUD_WRAP_DEPTH=1 exec sh -c "$_wcmd" <"$_wfifo" >"$_wtmp" 2>/dev/null
      ) >/dev/null 2>&1 &
      _cpid=$!
      printf "%s\n" "$_cpid" >"$_wdir/cpid" 2>/dev/null || true
      exec 3<&-
    else
      (
        ulimit -f 16 2>/dev/null || true
        unset VAGAA_HUD_WRAP_CMD
        VAGAA_HUD_WRAP_DEPTH=1 exec sh -c "$_wcmd" </dev/null >"$_wtmp" 2>/dev/null
      ) >/dev/null 2>&1 &
      _cpid=$!
      printf "%s\n" "$_cpid" >"$_wdir/cpid" 2>/dev/null || true
    fi
    wait "$_cpid" 2>/dev/null || true
    if [ -n "$_fpid" ]; then
      kill -TERM "$_fpid" 2>/dev/null || true
      kill -KILL "$_fpid" 2>/dev/null || true
      wait "$_fpid" 2>/dev/null || true
    fi
  '

  _self_pgid="$(ps -o pgid= -p $$ 2>/dev/null | tr -d ' ' || true)"
  _wpgid=""
  if command -v setsid >/dev/null 2>&1; then
    set +m 2>/dev/null || true
    setsid sh -c "$_sup_sh" _ "$_wcmd" "$_wtmp" "$_wfifo" "$_has_stdin" "$_wdir" </dev/null >/dev/null 2>&1 &
    _wpid=$!
    _wpgid="$_wpid"
  else
    set -m 2>/dev/null || true
    sh -c "$_sup_sh" _ "$_wcmd" "$_wtmp" "$_wfifo" "$_has_stdin" "$_wdir" </dev/null >/dev/null 2>&1 &
    _wpid=$!
    set +m 2>/dev/null || true
    _pg="$(ps -o pgid= -p "$_wpid" 2>/dev/null | tr -d ' ' || true)"
    if [ "$_pg" = "$_wpid" ] && [ "$_pg" != "$_self_pgid" ]; then
      _wpgid="$_wpid"
    elif [ -z "$_pg" ] && [ "$_wpid" != "$_self_pgid" ] && kill -0 "-$_wpid" 2>/dev/null; then
      _wpgid="$_wpid"
    fi
  fi
  if [ "$_has_stdin" = "1" ]; then
    exec 3<&-
  fi

  _collect_pids() {
    _roots="$_wpid"
    for _pf in "$_wdir/cpid" "$_wdir/fpid" "$_wdir/pids"; do
      if [ -f "$_pf" ] && [ ! -L "$_pf" ]; then
        while IFS= read -r _tp || [ -n "$_tp" ]; do
          case "$_tp" in ''|*[!0-9]*) ;; *) _roots="$_roots $_tp" ;; esac
        done <"$_pf" 2>/dev/null || true
      fi
    done
    _pids="$(ps -eo pid=,ppid= 2>/dev/null | awk -v r="$_roots" '
      BEGIN { n=split(r,a," "); for(i=1;i<=n;i++) if(a[i]+0>1) s[a[i]+0]=1 }
      { k[$2+0]=k[$2+0] " " ($1+0) }
      END {
        c=1
        while(c) { c=0; for(p in s) { m=split(k[p],b," "); for(i=1;i<=m;i++) if(b[i]!="" && !(b[i] in s)) { s[b[i]]=1; c=1 } } }
        for(p in s) if(p>1) print p
      }
    ' 2>/dev/null || printf '%s\n' $_roots)"
    if [ -n "$_pids" ]; then
      printf '%s\n' $_pids >"$_wdir/pids.tmp" 2>/dev/null && mv -f "$_wdir/pids.tmp" "$_wdir/pids" 2>/dev/null || true
    fi
  }

  _kill_all() {
    _sig="$1"
    if [ -n "$_wpgid" ]; then
      kill "-$_sig" "-$_wpgid" 2>/dev/null || true
      return 0
    fi
    _collect_pids
    for _p in $_pids; do
      case "$_p" in
        ''|*[!0-9]*) ;;
        *)
          if [ "$_p" -gt 1 ] && [ "$_p" != "$$" ] && kill -0 "$_p" 2>/dev/null; then
            kill "-$_sig" "$_p" 2>/dev/null || true
          fi
          ;;
      esac
    done
  }

  _any_alive() {
    if [ -n "$_wpgid" ]; then
      kill -0 "-$_wpgid" 2>/dev/null
      return $?
    fi
    _collect_pids
    for _p in $_pids; do
      case "$_p" in
        ''|*[!0-9]*) ;;
        *)
          if [ "$_p" -gt 1 ] && [ "$_p" != "$$" ] && kill -0 "$_p" 2>/dev/null; then
            return 0
          fi
          ;;
      esac
    done
    return 1
  }

  (
    sleep "$_wtout" </dev/null >/dev/null 2>&1 &
    _spid=$!
    trap 'kill "$_spid" 2>/dev/null || true; exit 0' TERM INT
    wait "$_spid" 2>/dev/null || true
    _kill_all TERM
    sleep 1 </dev/null >/dev/null 2>&1 &
    _spid=$!
    wait "$_spid" 2>/dev/null || true
    if _any_alive; then
      _kill_all KILL
    fi
  ) </dev/null >/dev/null 2>&1 &
  _kpid=$!

  wait "$_wpid" 2>/dev/null || true
  kill -TERM "$_kpid" 2>/dev/null || true
  wait "$_kpid" 2>/dev/null || true

  if _any_alive; then
    _kill_all TERM
    _g=0
    while [ "$_g" -lt 10 ] && _any_alive; do
      if sleep 0.1 </dev/null >/dev/null 2>&1; then
        _g=$((_g + 1))
      else
        sleep 1 </dev/null >/dev/null 2>&1 || true
        break
      fi
    done
    if _any_alive; then
      _kill_all KILL
    fi
  fi

  _wline=""
  if [ -f "$_wtmp" ] && [ ! -L "$_wtmp" ]; then
    _wline="$(head -n 1 "$_wtmp" 2>/dev/null | head -c 512 2>/dev/null || head -n 1 "$_wtmp" 2>/dev/null | dd bs=1 count=512 2>/dev/null || true)"
  fi
  rm -rf "$_wdir" 2>/dev/null || true
  printf '%s' "$_wline"
}
if [ -n "${VAGAA_HUD_WRAP_CMD:-}" ]; then
  _SAVED_WRAP_CMD="$VAGAA_HUD_WRAP_CMD"
  unset VAGAA_HUD_WRAP_CMD
  if [ "${VAGAA_HUD_WRAP_DEPTH:-0}" = "0" ]; then
    _WOUT="$(_run_wrap_bounded "$_SAVED_WRAP_CMD")"
    _WOUT="${_WOUT%%
*}"
    if [ -n "$_WOUT" ]; then
      printf '%s\n' "$_WOUT"
    fi
  fi
fi
exit 0
"""


def _plugin_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _plugin_version() -> str:
    pj = _plugin_root() / ".claude-plugin" / "plugin.json"
    raw = model.read_regular_file(pj, max_bytes=32768)
    if not raw:
        return "unknown"
    try:
        doc = json.loads(raw)
        v = doc.get("version")
        return str(v) if isinstance(v, str) and v else "unknown"
    except ValueError:
        return "unknown"


def _hud_line_script() -> Path:
    return _plugin_root() / "scripts" / "vagaa-hud-line"


def trampoline_path(cache_dir: Path | None = None) -> Path:
    cdir = cache_dir or model.default_cache_dir()
    return cdir / "bin" / "vagaa-hud-line"


def cli_trampoline_path(cache_dir: Path | None = None) -> Path:
    cdir = cache_dir or model.default_cache_dir()
    return cdir / "bin" / "vagaa-hud"


def local_bin_hud_path(local_bin_dir: Path | None = None) -> Path:
    base = local_bin_dir if local_bin_dir is not None else (Path.home() / ".local" / "bin")
    return base.expanduser() / "vagaa-hud"


def current_root_path(cache_dir: Path | None = None) -> Path:
    cdir = cache_dir or model.default_cache_dir()
    return cdir / "bin" / "current-plugin-root"


_LOCAL_BIN_CONFLICT_REASONS = frozenset(
    {
        "exists_other",
        "local_bin_is_symlink",
        "unsafe_local_bin_dir",
    }
)


def _validate_cache_dir_no_path_overlap(
    cache_dir: Path,
    *,
    local_bin_dir: Path | None = None,
) -> None:
    """Hard-block any cache directory whose root or `bin/` overlaps `~/.local/bin` or `local_bin_dir` (or `$HOME`).

    Must execute BEFORE any `ensure_secure_dir`, `mkdir`, `chmod`, or file write so shared user PATH
    directories and foreign commands can NEVER have their permissions altered or files overwritten.
    """
    raw_cdir = Path(cache_dir).expanduser()
    cdir_resolved = raw_cdir.resolve()
    cache_bin_resolved = (cdir_resolved / "bin").resolve()
    home_resolved = Path.home().resolve()

    if cdir_resolved == home_resolved:
        raise ValueError(f"拒绝将用户主目录作为缓存目录：{cache_dir}")

    protected_bins = {(Path.home() / ".local" / "bin").resolve()}
    if local_bin_dir is not None:
        protected_bins.add(Path(local_bin_dir).expanduser().resolve())

    if cache_bin_resolved in protected_bins or cdir_resolved in protected_bins:
        raise ValueError(
            f"缓存目录 {cache_dir} 与用户 PATH 目录重叠（{cache_bin_resolved}），"
            "已拒绝写入以保护已有命令与目录权限"
        )


def _check_existing_managed_file(path: Path, markers: tuple[str, ...]) -> bool:
    """Read-only O_NOFOLLOW regular-file verification that `path` belongs to vagaa-media HUD."""
    try:
        rfd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return False
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or fst.st_size > 32768:
            return False
        with os.fdopen(rfd, "r", encoding="utf-8") as fh:
            rfd = -1
            existing = fh.read(32769)
    except (OSError, UnicodeDecodeError):
        return False
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
    return bool(existing and any(m in existing for m in markers))


def _validate_cache_dir_no_foreign_commands(cache_dir: Path) -> None:
    """Refuse to take over any `--cache-dir` whose `bin/` contains non-HUD commands BEFORE any mkdir/chmod/write."""
    raw_cdir = Path(cache_dir).expanduser()
    try:
        cst = os.lstat(raw_cdir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"无法检查缓存目录 {cache_dir}（{exc}），已拒绝接管") from exc
    if stat.S_ISLNK(cst.st_mode) or not stat.S_ISDIR(cst.st_mode) or cst.st_uid != os.getuid():
        raise ValueError(f"缓存目录 {cache_dir} 不安全或非当前用户目录，已拒绝接管")

    bin_dir = raw_cdir / "bin"
    try:
        bst = os.lstat(bin_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"无法检查缓存 bin 目录 {bin_dir}（{exc}），已拒绝接管") from exc
    if stat.S_ISLNK(bst.st_mode) or not stat.S_ISDIR(bst.st_mode) or bst.st_uid != os.getuid():
        raise ValueError(f"缓存目录 {cache_dir} 的 bin 目录不安全（{bin_dir}），已拒绝接管")

    for name, markers in (
        ("vagaa-hud", _LOCAL_BIN_PERMANENT_MARKERS),
        ("vagaa-hud-line", _TRAMPOLINE_LINE_MARKERS),
    ):
        cand = bin_dir / name
        try:
            st = os.lstat(cand)
        except FileNotFoundError:
            continue
        except OSError as exc:
            raise ValueError(f"无法检查 {cand}（{exc}），已拒绝接管以保护已有命令") from exc
        if (
            stat.S_ISLNK(st.st_mode)
            or not stat.S_ISREG(st.st_mode)
            or st.st_uid != os.getuid()
            or not _check_existing_managed_file(cand, markers)
        ):
            raise ValueError(
                f"缓存目录 {cache_dir} 的 bin/{name} 已存在非 vagaa-media 插件管理的命令（{cand}），"
                "已拒绝接管以保护目录权限与已有命令"
            )

    try:
        with os.scandir(bin_dir) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                if entry.name not in _MANAGED_CACHE_BIN_FILES:
                    raise ValueError(
                        f"缓存目录 {cache_dir} 的 bin 目录包含非 vagaa-media 工具文件（{entry.name}），"
                        "已拒绝接管以保护已有目录权限与命令"
                    )
    except OSError as exc:
        raise ValueError(f"无法扫描缓存 bin 目录 {bin_dir}（{exc}），已拒绝接管") from exc


def _write_managed_cache_trampoline(
    path: Path,
    text: str,
    markers: tuple[str, ...],
    *,
    mode: int = 0o700,
) -> None:
    """Create cache trampoline exclusively via O_CREAT|O_EXCL|O_NOFOLLOW; only update if verified HUD-managed."""
    if _atomic_create_exclusive(path, text, mode=mode):
        return
    if not _check_existing_managed_file(path, markers):
        raise ValueError(f"拒绝覆盖非 vagaa-media 插件管理的命令：{path}")
    model.atomic_write_text(path, text, mode=mode)


def _format_cli_cmd(
    cache_dir: Path | None,
    custom_cache_dir: str | None,
    subcmd: str,
    *,
    demo: bool = False,
    extra_args: tuple[str, ...] = (),
) -> str:
    """Format a shell-safe `vagaa-hud ...` follow-up command preserving explicit `--cache-dir` and `--demo`."""
    parts = ["vagaa-hud"]
    if custom_cache_dir:
        raw_arg = str(cache_dir) if cache_dir is not None else str(custom_cache_dir)
        parts.extend(["--cache-dir", shlex.quote(raw_arg)])
    parts.append(subcmd)
    if demo:
        parts.append("--demo")
    for tok in extra_args:
        if tok:
            parts.append(tok)
    return " ".join(parts)


def _format_local_bin_note(reason: str, dst: Path, fallback: str) -> str:
    if reason == "exists_other":
        return f"保留了已有 {dst} 未覆盖（{reason}）；请使用兜底命令 {fallback}"
    if reason in ("local_bin_is_symlink", "unsafe_local_bin_dir"):
        return f"{dst.parent} 目录不安全或为符号链接（{reason}），未写入；请使用兜底命令 {fallback}"
    if reason.startswith(("mkdir_failed", "stat_failed", "write_failed")):
        return f"无法写入 {dst}（{reason}）；请使用兜底命令 {fallback}"
    return ""


def _is_local_bin_conflict(reason: str) -> bool:
    return (reason in _LOCAL_BIN_CONFLICT_REASONS) or reason.startswith(
        ("mkdir_failed", "stat_failed", "write_failed")
    )


def _check_existing_permanent_local_bin(dst: Path) -> bool:
    """Read-only O_NOFOLLOW regular-file verification for an existing permanent trampoline (ZERO writes)."""
    try:
        rfd = os.open(dst, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return False
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or fst.st_size > 8192:
            return False
        if (fst.st_mode & 0o100) == 0:
            return False
        with os.fdopen(rfd, "r", encoding="utf-8") as fh:
            rfd = -1
            existing = fh.read(8193)
    except (OSError, UnicodeDecodeError):
        return False
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
    return bool(existing and any(m in existing for m in _LOCAL_BIN_PERMANENT_MARKERS))


def inspect_local_bin_trampoline(
    local_bin_dir: Path | None = None,
    *,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Read-only inspection of `~/.local/bin/vagaa-hud` without creating or mutating files."""
    lbin = (local_bin_dir if local_bin_dir is not None else (Path.home() / ".local" / "bin")).expanduser()
    dst = lbin / "vagaa-hud"
    fallback = str(cli_trampoline_path(cache_dir))

    def _result(installed: bool, reason: str) -> dict[str, Any]:
        conflict = _is_local_bin_conflict(reason)
        out: dict[str, Any] = {
            "installed": installed,
            "path": str(dst),
            "reason": reason,
            "conflict": conflict,
            "fallback_path": fallback,
        }
        note = _format_local_bin_note(reason, dst, fallback)
        if note:
            out["note"] = note
        return out

    try:
        lst = os.lstat(lbin)
    except FileNotFoundError:
        return _result(False, "missing")
    except OSError as exc:
        return _result(False, f"stat_failed:{exc.errno}")
    if stat.S_ISLNK(lst.st_mode):
        return _result(False, "local_bin_is_symlink")
    if not stat.S_ISDIR(lst.st_mode) or lst.st_uid != os.getuid():
        return _result(False, "unsafe_local_bin_dir")

    try:
        st = os.lstat(dst)
    except FileNotFoundError:
        return _result(False, "missing")
    except OSError as exc:
        return _result(False, f"stat_failed:{exc.errno}")

    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        return _result(False, "exists_other")
    if _check_existing_permanent_local_bin(dst):
        return _result(True, "already_installed")
    return _result(False, "exists_other")


def _atomic_create_exclusive(path: Path, text: str, mode: int = 0o700) -> bool:
    """Create `path` atomically with O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW; returns False on FileExistsError."""
    try:
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, mode)
    except FileExistsError:
        return False
    created_dev = -1
    created_ino = -1
    try:
        fst = os.fstat(fd)
        created_dev = fst.st_dev
        created_ino = fst.st_ino
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
            os.fchmod(fh.fileno(), mode)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            cur_st = os.lstat(path)
            if cur_st.st_dev == created_dev and cur_st.st_ino == created_ino:
                os.unlink(path)
        except OSError:
            pass
        raise
    return True


def install_local_bin_trampoline(
    local_bin_dir: Path | None = None,
    *,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Install immutable one-time permanent `~/.local/bin/vagaa-hud` via O_EXCL (ZERO os.replace / ZERO overwrites).

    - If target already exists: read-only O_NOFOLLOW check for our permanent marker.
      Returns `installed=True, reason="already_installed"` when present, or
      `installed=False, conflict=True, reason="exists_other"` otherwise — NEVER writes or replaces.
    - If target does not exist: atomically creates with `O_CREAT|O_EXCL|O_WRONLY|O_NOFOLLOW`.
      Returns `installed=False, conflict=True, reason="exists_other"` immediately on concurrent `FileExistsError`.
    """
    lbin = (local_bin_dir if local_bin_dir is not None else (Path.home() / ".local" / "bin")).expanduser()
    dst = lbin / "vagaa-hud"
    fallback = str(cli_trampoline_path(cache_dir))

    def _result(installed: bool, reason: str) -> dict[str, Any]:
        conflict = _is_local_bin_conflict(reason)
        out: dict[str, Any] = {
            "installed": installed,
            "path": str(dst),
            "reason": reason,
            "conflict": conflict,
            "fallback_path": fallback,
        }
        note = _format_local_bin_note(reason, dst, fallback)
        if note:
            out["note"] = note
        return out

    try:
        if lbin.is_symlink():
            return _result(False, "local_bin_is_symlink")
        lbin.mkdir(parents=True, exist_ok=True)
        lst = os.lstat(lbin)
        if stat.S_ISLNK(lst.st_mode) or not stat.S_ISDIR(lst.st_mode) or lst.st_uid != os.getuid():
            return _result(False, "unsafe_local_bin_dir")
    except OSError as exc:
        return _result(False, f"mkdir_failed:{exc.errno}")

    try:
        st = os.lstat(dst)
    except FileNotFoundError:
        st = None
    except OSError as exc:
        return _result(False, f"stat_failed:{exc.errno}")

    # 1. Target absent: single atomic O_CREAT | O_EXCL | O_WRONLY | O_NOFOLLOW creation
    if st is None:
        try:
            created = _atomic_create_exclusive(dst, _LOCAL_BIN_TRAMPOLINE_SCRIPT, mode=0o700)
        except OSError as exc:
            return _result(False, f"write_failed:{exc}")
        if not created:
            return _result(False, "exists_other")
        return _result(True, "created")

    # 2. Target already exists: ZERO writes, ZERO os.replace, ZERO chmod!
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
        return _result(False, "exists_other")
    if _check_existing_permanent_local_bin(dst):
        return _result(True, "already_installed")
    return _result(False, "exists_other")


def _read_plugin_version_at(root: Path) -> tuple[int, int, int] | None:
    pj = root / ".claude-plugin" / "plugin.json"
    raw = model.read_regular_file(pj, max_bytes=32768)
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    v = doc.get("version") if isinstance(doc, dict) else None
    if not isinstance(v, str):
        return None
    m = _SEMVER_RE.match(v.strip())
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def validate_hud_line_target(plugin_root: Path) -> Path:
    """Validate that `<plugin_root>/scripts/vagaa-hud-line` is regular, non-symlink, user-owned & executable."""
    root = plugin_root.resolve()
    target_script = root / "scripts" / "vagaa-hud-line"
    try:
        st = os.lstat(target_script)
    except OSError as exc:
        raise ValueError(f"Missing vagaa-hud-line target: {target_script}") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise ValueError(f"Refusing non-regular vagaa-hud-line target: {target_script}")
    if st.st_uid != os.getuid():
        raise ValueError(f"Refusing foreign-owned vagaa-hud-line target: {target_script}")
    if not os.access(target_script, os.X_OK) or (st.st_mode & 0o111) == 0:
        raise ValueError(f"Refusing non-executable vagaa-hud-line target: {target_script}")
    return target_script


_LAST_LOCAL_BIN_STATUS: dict[str, Any] | None = None


def ensure_trampoline_detailed(
    cache_dir: Path | None = None,
    *,
    plugin_root: Path | None = None,
    allow_downgrade: bool = False,
    install_local_bin: bool | None = None,
    local_bin_dir: Path | None = None,
) -> dict[str, Any]:
    """Atomically install/refresh versionless 0700 trampolines & return full status including `local_bin_status`."""
    global _LAST_LOCAL_BIN_STATUS
    raw_cdir = cache_dir or model.default_cache_dir()
    _validate_cache_dir_no_path_overlap(raw_cdir, local_bin_dir=local_bin_dir)
    _validate_cache_dir_no_foreign_commands(raw_cdir)
    cdir = model.ensure_secure_dir(raw_cdir)
    root = (plugin_root or _plugin_root()).resolve()
    validate_hud_line_target(root)

    bin_dir = model.ensure_secure_dir(cdir / "bin")
    with model.publish_lock(bin_dir):
        root_file = bin_dir / "current-plugin-root"
        tramp = bin_dir / "vagaa-hud-line"
        cli_tramp = bin_dir / "vagaa-hud"
        should_update = True
        if not allow_downgrade:
            cur_raw = model.read_regular_file(root_file, max_bytes=4096)
            cur_str = (cur_raw or "").strip()
            if cur_str:
                cur_root = Path(cur_str)
                try:
                    validate_hud_line_target(cur_root)
                except ValueError:
                    cur_valid = False
                else:
                    cur_valid = True
                if cur_valid:
                    cur_ver = _read_plugin_version_at(cur_root)
                    new_ver = _read_plugin_version_at(root)
                    # M8: Refuse BOTH version downgrade AND unparseable target version when a valid root exists;
                    # skip BOTH root pointer and trampoline script update as one atomic decision!
                    if new_ver is None or (cur_ver is not None and new_ver < cur_ver):
                        should_update = False
        want_local_bin = install_local_bin is True or (
            install_local_bin is None
            and (
                local_bin_dir is not None
                or cdir.resolve() == model.default_cache_dir().expanduser().resolve()
            )
        )
        local_bin_status: dict[str, Any]
        if should_update:
            _write_managed_cache_trampoline(tramp, _TRAMPOLINE_SCRIPT, _TRAMPOLINE_LINE_MARKERS, mode=0o700)
            _write_managed_cache_trampoline(
                cli_tramp, _HUD_CLI_TRAMPOLINE_SCRIPT, _LOCAL_BIN_PERMANENT_MARKERS, mode=0o700
            )
            model.atomic_write_text(root_file, f"{root}\n", mode=0o600)
            if want_local_bin:
                local_bin_status = install_local_bin_trampoline(local_bin_dir, cache_dir=cdir)
            else:
                local_bin_status = {
                    "installed": False,
                    "path": str(local_bin_hud_path(local_bin_dir)),
                    "reason": "skipped_custom_cache",
                    "conflict": False,
                    "fallback_path": str(cli_tramp),
                }
        else:
            local_bin_status = inspect_local_bin_trampoline(local_bin_dir, cache_dir=cdir)
        _LAST_LOCAL_BIN_STATUS = local_bin_status
        return {
            "trampoline": tramp,
            "cli_trampoline": cli_tramp,
            "updated": should_update,
            "local_bin_status": local_bin_status,
        }


def ensure_trampoline(
    cache_dir: Path | None = None,
    *,
    plugin_root: Path | None = None,
    allow_downgrade: bool = False,
    install_local_bin: bool | None = None,
    local_bin_dir: Path | None = None,
) -> Path:
    """Atomically and serially install/refresh versionless 0700 trampolines (`vagaa-hud-line` & `vagaa-hud`) & root pointer.

    Validates target executability (`-x`) and refuses semver downgrades when an already-valid
    newer plugin root is registered (unless ``allow_downgrade=True``).
    Also syncs `~/.local/bin/vagaa-hud` (when unoccupied or already ours) for default cache installs.
    """
    res = ensure_trampoline_detailed(
        cache_dir,
        plugin_root=plugin_root,
        allow_downgrade=allow_downgrade,
        install_local_bin=install_local_bin,
        local_bin_dir=local_bin_dir,
    )
    return res["trampoline"]


def _settings_path(client: str) -> Path:
    if client == "claude":
        return Path.home() / ".claude" / "settings.json"
    if client == "sema":
        return Path.home() / ".sema" / "settings.json"
    raise ValueError(f"Unknown client: {client}")


def _is_verified_trampoline_file(path_str: str) -> bool:
    """Verify an arbitrary custom `--cache-dir` trampoline via owner + regular file + magic marker."""
    if not path_str or not os.path.isabs(path_str):
        return False
    p = Path(path_str)
    if p.name != "vagaa-hud-line":
        return False
    raw = model.read_regular_file(p, max_bytes=8192)
    if not raw:
        return False
    if not raw.startswith("#!/bin/sh\n"):
        return False
    return (_TRAMPOLINE_MAGIC in raw) or (_LEGACY_TRAMPOLINE_MAGIC in raw)


def _is_managed_target(path_str: str, hud_line_path: str, extra_paths: tuple[str, ...]) -> bool:
    if path_str == hud_line_path or path_str in extra_paths:
        return True
    if _HISTORICAL_HUD_LINE_RE.match(path_str):
        return True
    if _TRAMPOLINE_HUD_LINE_RE.match(path_str):
        return True
    if _is_verified_trampoline_file(path_str):
        return True
    return False


def _extract_wrapped_cmd(
    cmd: str | None,
    *,
    hud_line_path: str = "",
    extra_managed_paths: tuple[str, ...] = (),
) -> str | None:
    """Extract the underlying user command from VAGAA_HUD_WRAP_CMD, iteratively unwrapping any nested managed layers."""
    cur = cmd
    for _ in range(8):
        if not cur or not isinstance(cur, str):
            return None
        if not cur.startswith("VAGAA_HUD_WRAP_CMD="):
            return None
        try:
            toks = shlex.split(cur)
        except ValueError:
            return None
        if len(toks) != 2 or not toks[0].startswith("VAGAA_HUD_WRAP_CMD="):
            return None
        val = toks[0].split("=", 1)[1]
        if not val:
            return None
        # Check if `val` itself is a managed vagaa-hud-line / trampoline command (prevents cross-cache nesting!)
        try:
            inner_toks = shlex.split(val)
        except ValueError:
            return val
        if len(inner_toks) == 1 and _is_managed_target(inner_toks[0], hud_line_path, extra_managed_paths):
            return None
        if (
            len(inner_toks) == 2
            and inner_toks[0].startswith("VAGAA_HUD_WRAP_CMD=")
            and _is_managed_target(inner_toks[1], hud_line_path, extra_managed_paths)
        ):
            cur = val
            continue
        return val
    return None


def _meta_matches_current_command(meta_doc: dict[str, Any] | None, current_cmd: str | None) -> bool:
    """Return True ONLY when `current_cmd` strictly matches the journal's `installed_command`
    (or `previous_installed_command` solely during an uncommitted `pending` crash-recovery state)."""
    if not isinstance(meta_doc, dict) or not isinstance(current_cmd, str) or not current_cmd:
        return False
    inst = meta_doc.get("installed_command")
    if isinstance(inst, str) and inst and current_cmd == inst:
        return True
    if meta_doc.get("state") == "pending":
        prev_inst = meta_doc.get("previous_installed_command")
        if isinstance(prev_inst, str) and prev_inst and current_cmd == prev_inst:
            return True
    return False


def _is_plugin_managed_command(
    cmd: str | None,
    hud_line_path: str,
    meta_doc: dict[str, Any] | None,
    *,
    extra_managed_paths: tuple[str, ...] = (),
) -> bool:
    """Strictly verify command was generated by vagaa-media's vagaa-hud install.

    Trusts ONLY:
      1. Exact match with `meta_doc['installed_command']` (or `previous_installed_command` if pending), OR
      2. Exact resolved path of the versionless trampoline / THIS plugin's `scripts/vagaa-hud-line`, OR
      3. Historical versioned cache path `.../vagaa-media/<X.Y.Z>/scripts/vagaa-hud-line`, OR
      4. Versionless trampoline path `.../vagaa-media/bin/vagaa-hud-line` across cache-dir migrations.
    NEVER matches arbitrary sibling/external directories that merely share the filename!
    """
    if not cmd or not isinstance(cmd, str):
        return False
    if _meta_matches_current_command(meta_doc, cmd):
        return True
    try:
        toks = shlex.split(cmd)
    except ValueError:
        return False
    if len(toks) == 1 and _is_managed_target(toks[0], hud_line_path, extra_managed_paths):
        return True
    if len(toks) == 2 and toks[0].startswith("VAGAA_HUD_WRAP_CMD=") and _is_managed_target(toks[1], hud_line_path, extra_managed_paths):
        return True
    return False


def _compose_statusline_command(
    existing_cmd: str | None,
    hud_line_path: str,
    meta_doc: dict[str, Any] | None = None,
    *,
    extra_managed_paths: tuple[str, ...] = (),
) -> str:
    quoted = shlex.quote(hud_line_path)
    if not existing_cmd:
        return quoted
    if _is_plugin_managed_command(existing_cmd, hud_line_path, meta_doc, extra_managed_paths=extra_managed_paths):
        wrapped = _extract_wrapped_cmd(existing_cmd, hud_line_path=hud_line_path, extra_managed_paths=extra_managed_paths)
        if wrapped:
            return f"VAGAA_HUD_WRAP_CMD={shlex.quote(wrapped)} {quoted}"
        return quoted
    return f"VAGAA_HUD_WRAP_CMD={shlex.quote(existing_cmd)} {quoted}"


def _install_meta_path(cache_dir: Path, client: str) -> Path:
    return cache_dir / f"install-meta-{client}.json"


@contextmanager
def _settings_install_lock(settings_path: Path) -> Iterator[Path]:
    """Per-settings.json shared flock serializing install/uninstall across arbitrary --cache-dir values."""
    sp_resolved = settings_path.expanduser().resolve()
    sp_resolved.parent.mkdir(parents=True, exist_ok=True)
    lock_path = sp_resolved.parent / f".{sp_resolved.name}.vagaa-hud.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ValueError(f"Unsafe settings install lock file: {lock_path}")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield lock_path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def _load_install_meta(cache_dir: Path, client: str, settings_path: Path) -> dict[str, Any] | None:
    raw = model.read_regular_file(_install_meta_path(cache_dir, client), max_bytes=16384)
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    if doc.get("settings_path") and doc.get("settings_path") != str(settings_path.resolve()):
        return None
    return doc


def install_statusline(
    *,
    clients: list[str],
    apply: bool = False,
    settings_override: dict[str, Path] | None = None,
    cache_dir: Path | None = None,
    install_local_bin: bool | None = None,
    local_bin_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Wire versionless statusLine trampoline in CC/Sema settings.json with per-client transaction journal."""
    cdir = cache_dir or model.default_cache_dir()
    tramp = str(trampoline_path(cdir))
    legacy_line_script = str(_hud_line_script())
    extra_managed = (legacy_line_script,)
    report: list[dict[str, Any]] = []

    if apply:
        _validate_cache_dir_no_path_overlap(cdir, local_bin_dir=local_bin_dir)
        _validate_cache_dir_no_foreign_commands(cdir)
        tramp_info = ensure_trampoline_detailed(
            cdir,
            install_local_bin=install_local_bin,
            local_bin_dir=local_bin_dir,
        )
        local_bin_status = tramp_info["local_bin_status"]
        mode_file = cdir / "hud-mode.env"
        existing_mode_raw = model.read_regular_file(mode_file, max_bytes=1024)
        if not existing_mode_raw or not existing_mode_raw.strip():
            with model.publish_lock(cdir):
                model.save_mode(mode=model.DEFAULT_MODE, auto_reveal=model.DEFAULT_AUTO_REVEAL, cache_dir=cdir)
        render.write_idle_bootstrap_artifacts(cdir)
    else:
        local_bin_status = inspect_local_bin_trampoline(local_bin_dir, cache_dir=cdir)

    for cl in clients:
        sp = (settings_override or {}).get(cl) or _settings_path(cl)

        def _process_one() -> dict[str, Any]:
            exists = sp.exists()
            data: dict[str, Any] = {}
            if exists:
                data = json.loads(sp.read_text(encoding="utf-8"))
            prev_sl = data.get("statusLine")
            prev_cmd = prev_sl.get("command") if isinstance(prev_sl, dict) else None
            meta_doc = _load_install_meta(cdir, cl, sp) if exists else None
            already_managed = _is_plugin_managed_command(prev_cmd, tramp, meta_doc, extra_managed_paths=extra_managed)
            new_cmd = _compose_statusline_command(prev_cmd, tramp, meta_doc, extra_managed_paths=extra_managed)
            new_sl: dict[str, Any] = dict(prev_sl) if isinstance(prev_sl, dict) else {}
            new_sl["type"] = "command"
            new_sl["command"] = new_cmd
            new_sl.setdefault("refreshInterval", 2)
            new_sl.setdefault("padding", 1)
            entry: dict[str, Any] = {
                "client": cl,
                "path": str(sp),
                "trampoline": tramp,
                "local_bin_status": local_bin_status,
                "applied": False,
                "previous": prev_sl,
                "proposed": new_sl,
            }
            if apply:
                sp.parent.mkdir(parents=True, exist_ok=True)
                if exists and not already_managed:
                    bak = sp.with_name(f"{sp.name}.vagaa-hud.bak")
                    shutil.copy2(sp, bak)
                    entry["backup"] = str(bak)

                # M7: Write recoverable pre-commit journal BEFORE writing settings.json!
                # ONLY inherit `original_statusLine` when current `settings.json` command EXACTLY matches
                # this cache's journal (`installed_command`, or `previous_installed_command` if pending).
                # Switching back to an older cache after another cache updated the wrapped user command
                # MUST NOT inherit stale `original_statusLine` from the old cache journal!
                meta_p = _install_meta_path(cdir, cl)
                meta_matches = _meta_matches_current_command(meta_doc, prev_cmd)
                meta_has_orig = bool(
                    meta_matches
                    and meta_doc is not None
                    and "original_statusLine" in meta_doc
                    and meta_doc.get("has_original_statusLine", True) is True
                )
                if already_managed and meta_has_orig:
                    orig_sl = meta_doc["original_statusLine"]
                    has_orig = True
                elif not already_managed:
                    orig_sl = prev_sl
                    has_orig = True
                else:
                    orig_sl = None
                    has_orig = False
                journal: dict[str, Any] = {
                    "schema_version": 4,
                    "client": cl,
                    "settings_path": str(sp.resolve()),
                    "state": "pending",
                    "installed_command": new_cmd,
                    "previous_installed_command": prev_cmd if already_managed else None,
                    "original_statusLine": orig_sl,
                    "has_original_statusLine": has_orig,
                }
                model.atomic_write_text(meta_p, json.dumps(journal, ensure_ascii=False) + "\n", mode=0o600)

                data["statusLine"] = new_sl
                model.atomic_write_text(sp, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)

                journal["state"] = "committed"
                model.atomic_write_text(meta_p, json.dumps(journal, ensure_ascii=False) + "\n", mode=0o600)
                entry["applied"] = True
            return entry

        if apply:
            with _settings_install_lock(sp):
                report.append(_process_one())
        else:
            report.append(_process_one())
    return report


def uninstall_statusline(
    *,
    clients: list[str],
    apply: bool = False,
    settings_override: dict[str, Path] | None = None,
    cache_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Remove vagaa-hud-line ONLY when current command is verified plugin-managed; restore exact original object."""
    cdir = cache_dir or model.default_cache_dir()
    tramp = str(trampoline_path(cdir))
    extra_managed = (str(_hud_line_script()),)
    report: list[dict[str, Any]] = []
    for cl in clients:
        sp = (settings_override or {}).get(cl) or _settings_path(cl)

        def _process_uninstall() -> dict[str, Any]:
            if not sp.exists():
                return {"client": cl, "path": str(sp), "status": "missing", "applied": False}
            data = json.loads(sp.read_text(encoding="utf-8"))
            prev_sl = data.get("statusLine")
            prev_cmd = prev_sl.get("command") if isinstance(prev_sl, dict) else ""
            meta_doc = _load_install_meta(cdir, cl, sp)
            if not _is_plugin_managed_command(prev_cmd, tramp, meta_doc, extra_managed_paths=extra_managed):
                return {"client": cl, "path": str(sp), "status": "unchanged", "applied": False}

            restored: dict[str, Any] | None = None
            used_journal_original = False
            if (
                _meta_matches_current_command(meta_doc, prev_cmd)
                and meta_doc is not None
                and "original_statusLine" in meta_doc
                and meta_doc.get("has_original_statusLine", True) is True
            ):
                used_journal_original = True
                orig_obj = meta_doc["original_statusLine"]
                if isinstance(orig_obj, dict):
                    restored = orig_obj
            if not used_journal_original and restored is None:
                wrapped = _extract_wrapped_cmd(prev_cmd, hud_line_path=tramp, extra_managed_paths=extra_managed)
                if wrapped:
                    restored = dict(prev_sl) if isinstance(prev_sl, dict) else {"type": "command"}
                    restored["command"] = wrapped
            entry = {"client": cl, "path": str(sp), "previous": prev_sl, "restored": restored, "applied": False}
            if apply:
                if restored is not None:
                    data["statusLine"] = restored
                else:
                    data.pop("statusLine", None)
                model.atomic_write_text(sp, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)
                try:
                    os.unlink(_install_meta_path(cdir, cl))
                except OSError:
                    pass
                entry["applied"] = True
            return entry

        if apply and sp.parent.exists():
            with _settings_install_lock(sp):
                report.append(_process_uninstall())
        else:
            report.append(_process_uninstall())
    return report


def run_doctor(
    *,
    cache_dir: Path | None = None,
    config_dir: Path | None = None,
    settings_override: dict[str, Path] | None = None,
    local_bin_dir: Path | None = None,
) -> dict[str, Any]:
    """Run read-only self-diagnostics across trampoline, local_bin PATH entry, settings.json, hud-mode.env, cache & creds."""
    cdir = cache_dir or model.default_cache_dir()
    cfg_dir = config_dir or creds.default_config_dir()
    tramp = trampoline_path(cdir)
    cli_tramp = cli_trampoline_path(cdir)
    root_file = current_root_path(cdir)
    plugin_ver = _plugin_version()
    issues: list[str] = []

    tramp_ok = False
    tramp_target = ""
    if tramp.exists() and not tramp.is_symlink() and os.access(tramp, os.X_OK):
        raw_root = model.read_regular_file(root_file, max_bytes=4096)
        tramp_target = (raw_root or "").strip()
        if tramp_target:
            try:
                validate_hud_line_target(Path(tramp_target))
            except ValueError as exc:
                issues.append(f"跳板指向的 vagaa-hud-line 不可用（{exc}），请执行 vagaa-hud install --apply 修复")
            else:
                tramp_ok = True
        else:
            issues.append("跳板 current-plugin-root 缺失或指向无效目录，请执行 vagaa-hud install --apply 修复")
    else:
        issues.append("无版本跳板未安装，请执行 vagaa-hud install --apply")

    local_bin_status = inspect_local_bin_trampoline(local_bin_dir, cache_dir=cdir)
    if local_bin_status.get("conflict") and (local_bin_dir is not None or settings_override is None):
        issues.append(
            f"PATH 跳板 {local_bin_status['path']} 发生冲突（{local_bin_status['reason']}），已保留已有命令未覆盖；"
            f"请使用兜底入口 {local_bin_status['fallback_path']}"
        )

    mode_file = cdir / "hud-mode.env"
    mode_exists = mode_file.exists() and not mode_file.is_symlink()
    mode_cfg = model.load_mode(cdir)
    if not mode_exists:
        issues.append("hud-mode.env 尚未初始化（运行 vagaa-hud install --apply 可立即写入默认 ribbon 档）")
    elif mode_cfg.get("mode") == "off":
        issues.append("HUD 当前为 off 静默档，运行 vagaa-hud ribbon 可开启")

    idle_file = cdir / "statusline-idle.ansi"
    idle_ready = bool(model.read_regular_file(idle_file, max_bytes=4096))

    clients_info: dict[str, Any] = {}
    for cl in ("claude", "sema"):
        sp = (settings_override or {}).get(cl) or _settings_path(cl)
        raw_s = model.read_regular_file(sp, max_bytes=256 * 1024)
        if not raw_s:
            clients_info[cl] = {"path": str(sp), "status": "missing"}
            continue
        try:
            sdoc = json.loads(raw_s)
        except ValueError:
            clients_info[cl] = {"path": str(sp), "status": "invalid_json"}
            continue
        sl = sdoc.get("statusLine") if isinstance(sdoc, dict) else None
        cmd = sl.get("command") if isinstance(sl, dict) else None
        ref_int = sl.get("refreshInterval") if isinstance(sl, dict) else None
        if isinstance(cmd, str) and str(tramp) in cmd:
            st = "ok_trampoline"
        elif isinstance(cmd, str) and _HISTORICAL_HUD_LINE_RE.search(cmd.split()[-1] if cmd.split() else ""):
            st = "stale_versioned_path"
            issues.append(f"{cl} settings.json 仍指向带版本号旧路径，请执行 vagaa-hud install --client {cl} --apply 迁移到无版本跳板")
        else:
            st = "unwired"
        clients_info[cl] = {"path": str(sp), "status": st, "refreshInterval": ref_int}

    active_scope = model.load_active_scope_id(cdir)
    snap = model.load_snapshot(cdir)
    snap_age_s = round(time.time() - float(snap["updated_at"]), 1) if (snap and snap.get("updated_at")) else None
    health = render._snapshot_health(snap) if snap else model.HEALTH_WAITING
    syncd_alive = syncd.syncd_is_running(cdir, active_scope) if active_scope else False
    has_creds = creds.has_stored_credentials(cfg_dir)

    # Read-only check of installed CC plugin version drift (never reads credentials)
    cc_cached_versions: list[str] = []
    if settings_override is None:
        inst_p = Path.home() / ".claude" / "plugins" / "installed_plugins.json"
        raw_inst = model.read_regular_file(inst_p, max_bytes=256 * 1024)
        if raw_inst:
            try:
                idoc = json.loads(raw_inst)
                entries = (idoc.get("plugins") or {}).get("vagaa-media@claude-kit") or []
                if isinstance(entries, list):
                    for e in entries:
                        if isinstance(e, dict) and isinstance(e.get("version"), str):
                            cc_cached_versions.append(e["version"])
            except ValueError:
                pass
    if cc_cached_versions and plugin_ver != "unknown" and all(v != plugin_ver for v in cc_cached_versions):
        issues.append(
            f"本机 CC 插件缓存版本 ({', '.join(cc_cached_versions)}) 与当前版本 ({plugin_ver}) 不一致，可执行 claude plugin update vagaa-media@claude-kit"
        )

    return {
        "ok": len(issues) == 0,
        "plugin_version": plugin_ver,
        "plugin_root": str(_plugin_root()),
        "cache_dir": str(cdir),
        "trampoline": {"path": str(tramp), "ok": tramp_ok, "target_root": tramp_target},
        "cli_trampoline": {"path": str(cli_tramp), "ok": bool(cli_tramp.exists() and not cli_tramp.is_symlink() and os.access(cli_tramp, os.X_OK))},
        "local_bin_status": local_bin_status,
        "mode_env": {"exists": mode_exists, **mode_cfg},
        "idle_bootstrap_ready": idle_ready,
        "clients": clients_info,
        "active_scope": active_scope,
        "snapshot_age_s": snap_age_s,
        "health": health,
        "syncd_running": syncd_alive,
        "stored_credentials": has_creds,
        "cc_cached_versions": cc_cached_versions,
        "issues": issues,
    }


def _open_browser_app(url: str) -> tuple[bool, str]:
    """Open companion HUD in minimal browser window without EVER writing to stdout.

    Returns ``(opened, note)``.
    """
    if os.environ.get("VAGAA_HUD_NO_OPEN") == "1":
        return (False, "disabled_by_env")
    if sys.platform == "darwin":
        for browser in (
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
        ):
            if browser.exists():
                try:
                    subprocess.Popen(
                        [str(browser), f"--app={url}", "--window-size=480,760"],
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        start_new_session=True,
                    )
                    return (True, "browser_app")
                except OSError:
                    continue
        try:
            subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return (True, "macos_open")
        except OSError as exc:
            return (False, f"launch_failed:{exc}")
    opener = shutil.which("xdg-open")
    if opener:
        try:
            subprocess.Popen([opener, url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
            return (True, "xdg_open")
        except OSError as exc:
            return (False, f"launch_failed:{exc}")
    return (False, "no_browser_launcher")


def _seed_demo_scope_for_web(cdir: Path) -> None:
    sdir = model.scope_dir(cdir, "demo", create=True)
    with model.publish_lock(sdir):
        cfg = model.load_mode(cdir, scope="demo")
        if cfg["mode"] == "off":
            cfg = model.save_mode(mode="drawer", cache_dir=cdir, scope="demo")
        render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir, scope="demo", mode_cfg=cfg)


def _validate_explicit_port(port: int) -> int:
    if isinstance(port, bool) or not isinstance(port, int) or port < 1 or port > 65535:
        raise RuntimeError(f"端口无效：{port}（有效范围 1..65535）")
    return port


def _terminate_staged_process(
    proc: subprocess.Popen[bytes],
    staged_doc: dict[str, Any] | None = None,
    *,
    scope_override: str | None = None,
) -> None:
    """Cleanly shut down and reap a staged companion child process on rollback or timeout."""
    if staged_doc is not None and proc.poll() is None:
        try:
            companion._control_post(
                int(staged_doc["port"]),
                str(staged_doc["control_secret"]),
                "/api/shutdown",
                scope_override=scope_override,
                timeout_s=0.6,
            )
            proc.wait(timeout=1.0)
        except Exception:
            pass
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=0.8)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
                proc.wait(timeout=0.5)
            except OSError:
                pass
        except OSError:
            pass


def _spawn_staged_companion(
    cdir: Path,
    *,
    bind_port: int,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
) -> tuple[subprocess.Popen[bytes], dict[str, Any]] | None:
    """Spawn a detached companion with `defer_registry=True`, writing readiness metadata to a private staging file.

    Verifies via authenticated `/api/ping` that `pid == proc.pid` and `port == bind_port` (or >0 when 0)
    BEFORE returning, without touching any existing scope registry file!
    """
    cdir_abs = model.ensure_secure_dir(cdir).resolve()
    scope_tag = model.validate_scope_id(scope_override) if scope_override else "live"
    ready_file = cdir_abs / f".companion-ready-{scope_tag}-{secrets.token_hex(6)}.json"
    runner = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; "
        "from hud import companion; "
        "raise SystemExit(companion.serve_forever("
        "cache_dir=Path(sys.argv[2]), "
        "port=int(sys.argv[3]), "
        "scope_override=(sys.argv[4] or None), "
        "defer_registry=True, "
        "ready_file=Path(sys.argv[5])))"
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-B",
            "-c",
            runner,
            str(_plugin_root()),
            str(cdir_abs),
            str(bind_port),
            scope_override or "",
            str(ready_file),
        ],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        close_fds=True,
    )
    staged_doc: dict[str, Any] | None = None
    try:
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        while time.monotonic() < deadline:
            raw = model.read_regular_file(ready_file, max_bytes=4096)
            if raw:
                try:
                    cand = json.loads(raw)
                except ValueError:
                    cand = None
                if isinstance(cand, dict) and int(cand.get("pid") or 0) == proc.pid:
                    reg_port = int(cand.get("port") or 0)
                    secret = str(cand.get("control_secret") or "")
                    if reg_port > 0 and secret and (bind_port == 0 or reg_port == int(bind_port)):
                        ping_out, _code, _err = companion._control_post(
                            reg_port, secret, "/api/ping", scope_override=scope_override, timeout_s=0.6
                        )
                        if (
                            ping_out
                            and ping_out.get("ok")
                            and int(ping_out.get("pid") or 0) == proc.pid
                            and int(ping_out.get("port") or 0) == reg_port
                        ):
                            staged_doc = cand
                            return (proc, cand)
            if proc.poll() is not None:
                return None
            time.sleep(0.025)
        _terminate_staged_process(proc, staged_doc, scope_override=scope_override)
        return None
    except BaseException:
        _terminate_staged_process(proc, staged_doc, scope_override=scope_override)
        raise
    finally:
        try:
            if ready_file.exists() and not ready_file.is_symlink():
                ready_file.unlink()
        except OSError:
            pass


def _should_rollback_new_after_stop(
    stop_res: dict[str, Any],
    old_reg: dict[str, Any],
    *,
    scope_override: str | None = None,
) -> bool:
    """Decide whether a port-switch must roll back the new instance after attempting to stop the old one.

    Returns True ONLY when the old instance refused/did-not-accept shutdown and is still able to serve
    (preserving old registry). Once the old instance has ACCEPTED `/api/shutdown` (even on `shutdown_timeout`
    while waiting to clean registry) or has stopped listening (`connection_refused`), returns False so we
    NEVER double-kill both old and new instances into a zero-instance outage!
    """
    if stop_res.get("stopped") or not stop_res.get("was_running"):
        return False
    if stop_res.get("shutdown_accepted") is True:
        return False
    err_code = str(stop_res.get("error") or "")
    if err_code in ("legacy_unsupported_shutdown", "auth_failed", "scope_mismatch"):
        return True
    # Unconfirmed stop failure (e.g. request timeout before acceptance): verify whether old is still serving
    old_port = companion._validate_registry_port(old_reg.get("port"))
    old_secret = old_reg.get("control_secret")
    if old_port is None or not isinstance(old_secret, str) or not old_secret:
        return True
    _p_out, _p_code, p_err = companion._control_post(
        old_port, old_secret, "/api/ping", scope_override=scope_override, timeout_s=0.8
    )
    if p_err == "connection_refused":
        return False
    return True


def _verify_staged_alive_for_commit(
    new_proc: subprocess.Popen[bytes],
    staged_doc: dict[str, Any],
    *,
    scope_override: str | None = None,
) -> bool:
    """Bounded short retry verifying a staged daemon didn't crash; never kills a live server on one slow ping."""
    if new_proc.poll() is not None:
        return False
    new_port = int(staged_doc["port"])
    new_secret = str(staged_doc["control_secret"])
    refused_all = True
    for attempt in range(3):
        if new_proc.poll() is not None:
            return False
        recheck, _rc_code, rc_err = companion._control_post(
            new_port, new_secret, "/api/ping", scope_override=scope_override, timeout_s=0.8
        )
        if recheck and recheck.get("ok"):
            return int(recheck.get("pid") or 0) == new_proc.pid
        if rc_err != "connection_refused":
            refused_all = False
        if attempt < 2:
            time.sleep(0.08)
    if new_proc.poll() is not None:
        return False
    return not refused_all


def _finalize_staged_info(
    cdir: Path,
    staged_doc: dict[str, Any],
    *,
    scope_override: str | None = None,
) -> dict[str, Any]:
    cdir_abs = cdir.expanduser().resolve()
    lp = companion._validate_launcher_path(cdir_abs, staged_doc.get("launcher"), scope_override=scope_override)
    file_url = lp.as_uri() if lp is not None else ""
    launcher_str = str(lp) if lp is not None else str(staged_doc.get("launcher") or "")
    if not file_url:
        reinfo, _code, _err = companion.relaunch_companion_record(cdir_abs, staged_doc, scope_override=scope_override)
        if reinfo:
            file_url = str(reinfo["file_url"])
            launcher_str = str(reinfo["launcher"])
    return {
        "pid": int(staged_doc["pid"]),
        "port": int(staged_doc["port"]),
        "launcher": launcher_str,
        "file_url": file_url,
        "scope_override": scope_override,
        "reused": False,
    }


def _start_companion_daemon(
    cdir: Path,
    *,
    port: int,
    explicit_port: bool,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
) -> dict[str, Any]:
    """Start, reuse, or zero-loss port-switch a loopback companion daemon under `companion_lifecycle_lock`.

    Structural invariants:
      - 4-state discovery (`ABSENT` / `DEAD_STALE` / `ALIVE` / `UNKNOWN_BUSY`):
        * `UNKNOWN_BUSY`: NEVER spawn a new instance, NEVER fall back to random port, NEVER overwrite/delete registry.
        * `ALIVE` (same port or implicit): reuse via `/api/relaunch`; if relaunch fails, abort WITHOUT spawning a 2nd instance.
        * `ALIVE` (explicit different port): start NEW daemon with `defer_registry=True` FIRST -> verify `/api/ping` ->
          gracefully stop OLD daemon -> if stop fails, terminate NEW daemon and preserve OLD registry -> commit NEW registry!
        * `ABSENT` or `DEAD_STALE` (after safe stale cleanup): spawn new staged daemon -> commit registry.
    """
    if explicit_port:
        _validate_explicit_port(port)

    cdir_abs = model.ensure_secure_dir(cdir).resolve()
    with companion.companion_lifecycle_lock(cdir_abs, scope_override):
        insp = companion.inspect_existing_companion(cdir_abs, scope_override=scope_override)
        state = insp["state"]

        if state == companion.STATE_UNKNOWN_BUSY:
            reason = insp.get("reason") or "unknown"
            pid_hint = f"，PID {insp['pid']}" if insp.get("pid") else ""
            port_hint = f"127.0.0.1:{insp['port']}" if insp.get("port") else "未知端口"
            raise RuntimeError(
                f"检测到已有暗房监视器注册表（{port_hint}{pid_hint}）但当前状态无法确认退出（原因：{reason}），"
                "已保留原注册表且拒绝新建实例以免产生双实例；请排查或先执行 --stop"
            )

        if state == companion.STATE_ALIVE:
            old_reg = insp["registry"]
            if (not explicit_port) or int(insp["port"]) == int(port):
                if insp.get("file_url") and insp.get("launcher"):
                    return {
                        "file_url": str(insp["file_url"]),
                        "launcher": str(insp["launcher"]),
                        "port": int(insp["port"]),
                        "pid": int(insp["pid"]),
                        "scope_override": scope_override,
                        "reused": True,
                        "legacy": bool(insp.get("legacy")),
                    }
                reinfo, _re_code, re_err = companion.relaunch_companion_record(
                    cdir_abs, old_reg, scope_override=scope_override
                )
                if not reinfo:
                    raise RuntimeError(
                        f"原暗房监视器仍在运行（127.0.0.1:{insp['port']}，PID {insp['pid']}），"
                        f"但重新签发启动页失败（原因：{re_err or 'relaunch_failed'}）；已保留原注册表且拒绝新建双实例"
                    )
                return {**reinfo, "reused": True, "legacy": bool(insp.get("legacy"))}

            # Explicit port switch: NEVER stop old server before verifying the new server is bound & ready!
            if insp.get("legacy"):
                raise RuntimeError(
                    f"旧版暗房监视器（127.0.0.1:{insp['port']}，PID {insp['pid']}）不支持自动停机，"
                    "已保留原服务并中止端口切换；请手动结束旧进程后重试"
                )

            spawned = _spawn_staged_companion(
                cdir_abs, bind_port=port, scope_override=scope_override, timeout_s=timeout_s
            )
            if spawned is None:
                raise RuntimeError(
                    f"目标端口 127.0.0.1:{port} 启动新暗房监视器失败（端口可能被占用），"
                    f"已保留原暗房监视器（127.0.0.1:{insp['port']}，PID {insp['pid']}）"
                )
            new_proc, staged_doc = spawned
            try:
                stop_res = companion.stop_companion_record(cdir_abs, old_reg, scope_override=scope_override)
                if _should_rollback_new_after_stop(stop_res, old_reg, scope_override=scope_override):
                    err_code = stop_res.get("error") or "stop_failed"
                    raise RuntimeError(
                        f"无法停止原暗房监视器（127.0.0.1:{insp['port']}，PID {insp['pid']}，原因：{err_code}），"
                        "已终止新实例回滚并保留原注册表"
                    )

                if not _verify_staged_alive_for_commit(new_proc, staged_doc, scope_override=scope_override):
                    raise RuntimeError(f"新暗房监视器（127.0.0.1:{port}）在切换确认前异常退出")

                companion._write_companion_registry(cdir_abs, staged_doc, scope_override=scope_override)
                return _finalize_staged_info(cdir_abs, staged_doc, scope_override=scope_override)
            except BaseException:
                _terminate_staged_process(new_proc, staged_doc, scope_override=scope_override)
                companion._cleanup_companion_registry_if_owner(
                    cdir_abs, str(staged_doc.get("control_secret") or ""), scope_override=scope_override
                )
                raise

        if state == companion.STATE_DEAD_STALE:
            old_reg = insp.get("registry") or {}
            old_sec = str(old_reg.get("control_secret") or "")
            if old_sec:
                companion._cleanup_companion_registry_if_owner(cdir_abs, old_sec, scope_override=scope_override)

        # Only ABSENT or confirmed-dead DEAD_STALE may spawn a fresh instance or fall back to random port
        spawned = _spawn_staged_companion(
            cdir_abs, bind_port=port, scope_override=scope_override, timeout_s=timeout_s
        )
        if spawned is None and not explicit_port and port != 0:
            spawned = _spawn_staged_companion(
                cdir_abs, bind_port=0, scope_override=scope_override, timeout_s=timeout_s
            )
        if spawned is None:
            raise RuntimeError(f"暗房网页监视器未能在 127.0.0.1:{port} 启动（端口可能被占用）")
        new_proc, staged_doc = spawned
        try:
            companion._write_companion_registry(cdir_abs, staged_doc, scope_override=scope_override)
            return _finalize_staged_info(cdir_abs, staged_doc, scope_override=scope_override)
        except BaseException:
            _terminate_staged_process(new_proc, staged_doc, scope_override=scope_override)
            companion._cleanup_companion_registry_if_owner(
                cdir_abs, str(staged_doc.get("control_secret") or ""), scope_override=scope_override
            )
            raise


def _run_foreground_desktop(
    cdir: Path,
    *,
    port: int,
    explicit_port: bool,
    do_open: bool,
    scope_override: str | None = None,
    demo_flag: str = "",
    custom_cache_dir: str | None = None,
) -> int:
    """Run foreground `vagaa-hud desktop` under the EXACT same `companion_lifecycle_lock` and 4-state machine as daemon."""
    cdir_abs = model.ensure_secure_dir(cdir).resolve()
    srv: Any = None
    serve_thread: Any = None
    record: dict[str, Any] = {}
    file_url = ""
    reuse_uri = ""

    with companion.companion_lifecycle_lock(cdir_abs, scope_override):
        insp = companion.inspect_existing_companion(cdir_abs, scope_override=scope_override)
        state = insp["state"]

        if state == companion.STATE_UNKNOWN_BUSY:
            reason = insp.get("reason") or "unknown"
            print(
                f"[vagaa-hud] 检测到已有暗房监视器注册表但当前状态无法确认退出（原因：{reason}），"
                "已保留原注册表且拒绝新建实例；请排查或先执行 --stop",
                file=sys.stderr,
            )
            return 1

        if state == companion.STATE_ALIVE:
            old_reg = insp["registry"]
            if (not explicit_port) or int(insp["port"]) == int(port):
                if insp.get("file_url"):
                    reuse_uri = str(insp["file_url"])
                else:
                    reinfo, _code, re_err = companion.relaunch_companion_record(
                        cdir_abs, old_reg, scope_override=scope_override
                    )
                    if not reinfo:
                        print(
                            f"[vagaa-hud] 原暗房监视器仍在运行（127.0.0.1:{insp['port']}，PID {insp['pid']}），"
                            f"但重新签发启动页失败（原因：{re_err or 'relaunch_failed'}）；已保留原注册表",
                            file=sys.stderr,
                        )
                        return 1
                    reuse_uri = str(reinfo["file_url"])
            else:
                if insp.get("legacy"):
                    print(
                        f"[vagaa-hud] 旧版暗房监视器（127.0.0.1:{insp['port']}，PID {insp['pid']}）不支持自动停机，"
                        "已保留原服务并中止端口切换",
                        file=sys.stderr,
                    )
                    return 1
                try:
                    srv, serve_thread, record, file_url = companion.start_bound_server_ready(
                        cache_dir=cdir_abs, port=port, scope_override=scope_override
                    )
                except (OSError, RuntimeError) as exc:
                    print(
                        f"[vagaa-hud] 目标端口 127.0.0.1:{port} 启动失败（{exc}），"
                        f"已保留原暗房监视器（127.0.0.1:{insp['port']}，PID {insp['pid']}）",
                        file=sys.stderr,
                    )
                    return 1
                try:
                    stop_res = companion.stop_companion_record(cdir_abs, old_reg, scope_override=scope_override)
                    if _should_rollback_new_after_stop(stop_res, old_reg, scope_override=scope_override):
                        companion.shutdown_bound_server(srv, serve_thread)
                        err_code = stop_res.get("error") or "stop_failed"
                        print(
                            f"[vagaa-hud] 无法停止原暗房监视器（127.0.0.1:{insp['port']}，PID {insp['pid']}，原因：{err_code}），"
                            "已回滚并保留原注册表",
                            file=sys.stderr,
                        )
                        return 1
                    companion._write_companion_registry(cdir_abs, record, scope_override=scope_override)
                except (OSError, RuntimeError, ValueError) as exc:
                    companion.shutdown_bound_server(srv, serve_thread)
                    companion._cleanup_companion_registry_if_owner(
                        cdir_abs, str(record.get("control_secret") or ""), scope_override=scope_override
                    )
                    print(f"[vagaa-hud] 写入暗房监视器注册表失败（{exc}），已关闭新实例", file=sys.stderr)
                    return 1
                except BaseException:
                    companion.shutdown_bound_server(srv, serve_thread)
                    companion._cleanup_companion_registry_if_owner(
                        cdir_abs, str(record.get("control_secret") or ""), scope_override=scope_override
                    )
                    raise
        else:
            if state == companion.STATE_DEAD_STALE:
                old_sec = str((insp.get("registry") or {}).get("control_secret") or "")
                if old_sec:
                    companion._cleanup_companion_registry_if_owner(cdir_abs, old_sec, scope_override=scope_override)
            try:
                srv, serve_thread, record, file_url = companion.start_bound_server_ready(
                    cache_dir=cdir_abs, port=port, scope_override=scope_override
                )
            except OSError:
                if explicit_port or port == 0:
                    print(f"[vagaa-hud] 暗房网页监视器未能在 127.0.0.1:{port} 启动（端口可能被占用）", file=sys.stderr)
                    return 1
                try:
                    srv, serve_thread, record, file_url = companion.start_bound_server_ready(
                        cache_dir=cdir_abs, port=0, scope_override=scope_override
                    )
                except (OSError, RuntimeError) as exc:
                    print(f"[vagaa-hud] 暗房网页监视器启动失败（{exc}）", file=sys.stderr)
                    return 1
            except RuntimeError as exc:
                print(f"[vagaa-hud] {exc}", file=sys.stderr)
                return 1
            try:
                companion._write_companion_registry(cdir_abs, record, scope_override=scope_override)
            except (OSError, RuntimeError, ValueError) as exc:
                companion.shutdown_bound_server(srv, serve_thread)
                companion._cleanup_companion_registry_if_owner(
                    cdir_abs, str(record.get("control_secret") or ""), scope_override=scope_override
                )
                print(f"[vagaa-hud] 写入暗房监视器注册表失败（{exc}），已关闭新实例", file=sys.stderr)
                return 1
            except BaseException:
                companion.shutdown_bound_server(srv, serve_thread)
                companion._cleanup_companion_registry_if_owner(
                    cdir_abs, str(record.get("control_secret") or ""), scope_override=scope_override
                )
                raise

    # Lock released ONLY AFTER server is bound, live-pinged, and registry committed!
    if reuse_uri:
        launch_requested = False
        open_note = "no_open"
        if do_open:
            launch_requested, open_note = _open_browser_app(reuse_uri)
        manual_cmd = _format_cli_cmd(
            cdir,
            custom_cache_dir,
            "web",
            demo=(scope_override == "demo" or bool(demo_flag.strip())),
            extra_args=("--no-open",),
        )
        if launch_requested:
            print(
                "[vagaa-hud] 检测到已在运行的伴生浮窗，已向系统发起打开浏览器请求；"
                f"如未自动弹出或需手动链接，请运行：{manual_cmd} 签发一次性启动页"
            )
        else:
            if do_open:
                print(f"[vagaa-hud] 未能发起打开浏览器请求（{open_note}），请手动打开下方一次性启动页", file=sys.stderr)
            print(f"[vagaa-hud] 检测到已在运行的伴生浮窗，手动一次性认证启动页（仅一次性有效，60s 内有效）：{reuse_uri}")
        return 0

    print(
        f"vagaa-media 伴生暗房浮窗已就绪：127.0.0.1:{record['port']}（一次性启动页 {record['launcher']}，0600 仅本用户可读）",
        flush=True,
    )
    return companion.wait_and_cleanup_server(
        srv,
        serve_thread,
        cdir_abs,
        str(record["control_secret"]),
        scope_override=scope_override,
        on_ready=(_open_browser_app if do_open else None),
        file_url=file_url,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vagaa-hud", description="vagaa-media CLI + Desktop real-time status HUD")
    parser.add_argument("--cache-dir", default=None, help="Override HUD cache dir")
    sub = parser.add_subparsers(dest="cmd")

    for mode_name in ("off", "mini", "ribbon", "drawer"):
        sub.add_parser(mode_name, help=f"Switch HUD mode to {mode_name} (zero LLM tokens)")

    p_auto = sub.add_parser("auto", help="Toggle Auto-Reveal (hide when idle)")
    p_auto.add_argument("state", choices=("on", "off"))

    p_theme = sub.add_parser("theme", help="Switch companion theme (dark / light)")
    p_theme.add_argument("name", choices=("dark", "light"))

    p_show = sub.add_parser("show", help="Render Quiet Cinema terminal drawer snapshot")
    p_show.add_argument("--color", action="store_true", help="Force ANSI color output even on non-TTY stdout")
    p_show.add_argument("--no-color", action="store_true", help="Disable ANSI color sequences")
    p_show.add_argument("--demo", action="store_true", help="Display isolated demo scope snapshot")

    sub.add_parser("status", help="Show current HUD mode, cache freshness, and statusLine preview")

    p_doc = sub.add_parser("doctor", help="Diagnose HUD trampoline, settings.json, hud-mode.env, credentials & cache")
    p_doc.add_argument("--json", action="store_true", help="Output structured JSON")
    p_doc.add_argument("--config-dir", default=None, help="Override credentials config dir")

    p_auth = sub.add_parser("auth", help="Safely save gateway URL & token to OS Keychain / 0600 file (NEVER via argv)")
    p_auth.add_argument("--url", default="", help="Media gateway MCP URL (e.g. https://media.example.com/mcp)")
    p_auth.add_argument("--credentials-stdin", action="store_true", help="Read JSON {url, token} or 2 lines from stdin")
    p_auth.add_argument("--config-dir", default=None, help="Override credentials config dir")
    p_auth.add_argument("--no-keychain", action="store_true", help="Store token in strict 0600 file instead of OS Keychain")

    p_wake = sub.add_parser("wake", help="Wake per-scope syncd using stored credentials (zero argv secrets)")
    p_wake.add_argument("--daemon", action="store_true", help="Spawn detached syncd in background and return immediately")
    p_wake.add_argument("--self-wake", action="store_true", help="Background keepalive wake (NEVER hijacks another active scope)")
    p_wake.add_argument("--parent-pid", type=int, default=None, help="Bind syncd lifetime to host parent PID")
    p_wake.add_argument("--once", action="store_true", help="Poll once and exit")
    p_wake.add_argument("--config-dir", default=None, help="Override credentials config dir")

    p_demo = sub.add_parser("demo", help="Seed an offline multi-job + 4-shot storyboard demo snapshot (isolated demo scope)")
    p_demo.add_argument("--mode", default=None, choices=model.VALID_MODES)

    p_modui = sub.add_parser("modui", help="Emit validated Sema 1.0.174 MOD_UI JSON trees")
    p_modui.add_argument("--surface", default="both", choices=("terminal", "desktop", "both"))

    p_desk = sub.add_parser("desktop", help="Start local 127.0.0.1 companion floating HUD")
    p_desk.add_argument("--port", type=int, default=None)
    p_desk.add_argument("--open", action="store_true", help="Open browser / app window automatically")
    p_desk.add_argument("--no-open", action="store_true", help="Do not open browser window")
    p_desk.add_argument("--demo", action="store_true", help="Serve isolated demo scope without touching active-scope or global mode")
    p_desk.add_argument("--daemon", "--background", dest="daemon", action="store_true", help="Run detached in background and return immediately (<1s)")
    p_desk.add_argument("--stop", action="store_true", help="Stop background companion server")
    p_desk.add_argument("--status", action="store_true", help="Check background companion server status")
    p_desk.add_argument("--json", action="store_true", help="Output structured JSON for daemon/status/stop")

    p_web = sub.add_parser("web", help="One-click non-blocking local 127.0.0.1 darkroom web monitor (daemon + open)")
    p_web.add_argument("--port", type=int, default=None)
    p_web.add_argument("--open", action="store_true", help="Open browser window automatically (default for web)")
    p_web.add_argument("--no-open", action="store_true", help="Start background web server without launching browser")
    p_web.add_argument("--demo", action="store_true", help="Serve isolated demo scope without touching active-scope or global mode")
    p_web.add_argument("--stop", action="store_true", help="Stop background web monitor")
    p_web.add_argument("--status", action="store_true", help="Check background web monitor status")
    p_web.add_argument("--json", action="store_true", help="Output structured JSON")

    p_inst = sub.add_parser("install", help="Configure CC / Sema statusLine (dry-run unless --apply)")
    p_inst.add_argument("--client", default="both", choices=("claude", "sema", "both"))
    p_inst.add_argument("--apply", action="store_true", help="Actually write settings.json (with .bak backup)")

    p_uninst = sub.add_parser("uninstall", help="Remove vagaa-hud-line from CC / Sema settings.json")
    p_uninst.add_argument("--client", default="both", choices=("claude", "sema", "both"))
    p_uninst.add_argument("--apply", action="store_true")

    p_sync = sub.add_parser("sync", help="Poll media-mcp once or run syncd (reads token from --token-file or stdin)")
    p_sync.add_argument("--url", default=os.environ.get("MEDIA_MCP_URL", ""))
    p_sync.add_argument("--token-file", default="")
    p_sync.add_argument("--once", action="store_true")
    p_sync.add_argument("--parent-pid", type=int, default=None)

    args = parser.parse_args(argv)
    cdir = Path(args.cache_dir).expanduser() if args.cache_dir else model.default_cache_dir()

    # Hard-block any cache dir overlapping user PATH bin dirs or containing foreign commands
    # BEFORE any directory creation / chmod / file write!
    if args.cmd in ("off", "mini", "ribbon", "drawer", "auto", "theme", "demo", "wake", "desktop", "web", "install", "sync"):
        want_json = (args.cmd == "install") or bool(getattr(args, "json", False))
        try:
            _validate_cache_dir_no_path_overlap(cdir)
        except ValueError as exc:
            if want_json:
                print(json.dumps({"ok": False, "error": "cache_dir_path_overlap", "message": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"[vagaa-hud] {exc}", file=sys.stderr)
            return 2
        try:
            _validate_cache_dir_no_foreign_commands(cdir)
        except ValueError as exc:
            if want_json:
                print(json.dumps({"ok": False, "error": "cache_dir_foreign_command", "message": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"[vagaa-hud] {exc}", file=sys.stderr)
            return 2

    def _rerender_active_scope(cfg: dict[str, Any]) -> None:
        sc = model.load_active_scope_id(cdir)
        if not sc:
            render.write_idle_bootstrap_artifacts(cdir, mode_cfg=cfg)
            return
        sdir = model.scope_dir(cdir, sc, create=True)
        with model.publish_lock(sdir):
            render.write_rendered_artifacts(
                model.load_snapshot(cdir, scope=sc),
                cache_dir=cdir,
                scope=sc,
                mode_cfg=cfg,
                rerender=True,
            )

    if args.cmd in ("off", "mini", "ribbon", "drawer"):
        with model.publish_lock(cdir):
            cfg = model.save_mode(mode=args.cmd, cache_dir=cdir)
        _rerender_active_scope(cfg)
        print(f"[vagaa-hud] 档位已切换为 {cfg['mode']}（自动显隐={'开' if cfg['auto_reveal'] else '关'}，0 LLM token）")
        return 0

    if args.cmd == "auto":
        with model.publish_lock(cdir):
            cfg = model.save_mode(auto_reveal=(args.state == "on"), cache_dir=cdir)
        _rerender_active_scope(cfg)
        print(f"[vagaa-hud] 自动显隐已{'开启' if cfg['auto_reveal'] else '关闭'}（当前档位={cfg['mode']}）")
        return 0

    if args.cmd == "theme":
        with model.publish_lock(cdir):
            cfg = model.save_mode(theme=args.name, cache_dir=cdir)
        print(f"[vagaa-hud] 桌面伴生主题已切换为 {cfg['theme']}")
        return 0

    if args.cmd == "demo":
        # M6: Isolated inside scopes/demo/ — NEVER touches global hud-mode.env or real active-scope!
        sdir = model.scope_dir(cdir, "demo", create=True)
        with model.publish_lock(sdir):
            if args.mode:
                cfg = model.save_mode(mode=args.mode, cache_dir=cdir, scope="demo")
            else:
                cfg = model.load_mode(cdir, scope="demo")
                if cfg["mode"] == "off":
                    cfg = model.save_mode(mode=model.DEFAULT_MODE, cache_dir=cdir, scope="demo")
            snap = model.demo_snapshot()
            art = render.write_rendered_artifacts(snap, cache_dir=cdir, scope="demo", mode_cfg=cfg)
        show_demo_cmd = _format_cli_cmd(cdir, args.cache_dir, "show", demo=True)
        print(f"[vagaa-hud] 已写入隔离演示快照（scope=demo，不修改全局模式或真实 active-scope；用 `{show_demo_cmd}` 查看）")
        print(f"  mini   : {art['mini']}")
        print(f"  ribbon : {art['ribbon']}")
        return 0

    if args.cmd == "show" or args.cmd is None:
        use_demo = bool(getattr(args, "demo", False))
        cfg = model.load_mode(cdir, scope="demo") if use_demo else model.load_mode(cdir)
        snap = model.load_snapshot(cdir, scope="demo") if use_demo else model.load_snapshot(cdir)
        use_color = (not bool(getattr(args, "no_color", False))) and (bool(getattr(args, "color", False)) or sys.stdout.isatty())
        print(render.render_terminal_drawer(snap, mode_cfg=cfg, color=use_color))
        return 0

    if args.cmd == "status":
        cfg = model.load_mode(cdir)
        snap = model.load_snapshot(cdir)
        age = round(time.time() - snap["updated_at"], 1) if snap and snap.get("updated_at") else None
        preview = render.render_statusline(snap, mode=cfg["mode"], auto_reveal=cfg["auto_reveal"], color=True)
        print(json.dumps({"mode_cfg": cfg, "cache_dir": str(cdir), "active_scope": model.load_active_scope_id(cdir), "snapshot_age_s": age, "counts": (snap or {}).get("counts")}, ensure_ascii=False, indent=2))
        if preview:
            print(f"preview: {preview}")
        return 0

    if args.cmd == "doctor":
        cfg_dir = Path(args.config_dir).expanduser() if args.config_dir else None
        diag = run_doctor(cache_dir=cdir, config_dir=cfg_dir)
        if args.json:
            print(json.dumps(diag, ensure_ascii=False, indent=2))
        else:
            status_word = "正常" if diag["ok"] else f"发现 {len(diag['issues'])} 项问题"
            print(f"[vagaa-hud doctor] 状态：{status_word}（插件版本 {diag['plugin_version']}）")
            print(f"  跳板入口   : {diag['trampoline']['path']} ({'就绪' if diag['trampoline']['ok'] else '未就绪'})")
            lbs = diag.get("local_bin_status") or {}
            lbs_label = "就绪" if lbs.get("installed") else f"未安装 ({lbs.get('reason', 'unknown')})"
            print(f"  PATH 跳板  : {lbs.get('path', '')} ({lbs_label})")
            if lbs.get("conflict"):
                print(f"    兜底路径 : {lbs.get('fallback_path', '')}（已保留原命令未覆盖）")
            print(f"  模式配置   : mode={diag['mode_env']['mode']} auto_reveal={'1' if diag['mode_env']['auto_reveal'] else '0'} ({'已落盘' if diag['mode_env']['exists'] else '未初始化'})")
            print(f"  首帧空闲栏 : {'已生成' if diag['idle_bootstrap_ready'] else '未生成'}")
            for cl, info in diag["clients"].items():
                print(f"  {cl:<10} : {info['status']} (refreshInterval={info.get('refreshInterval')})")
            print(f"  活跃 Scope : {diag['active_scope'] or '（尚未激活）'} · syncd={'运行中' if diag['syncd_running'] else '未运行'} · health={diag['health']}")
            print(f"  本地凭据   : {'已配置' if diag['stored_credentials'] else '未配置（可运行 vagaa-hud auth）'}")
            if diag["issues"]:
                print("  建议修复：")
                for iss in diag["issues"]:
                    print(f"    - {iss}")
        return 0 if diag["ok"] else 1

    if args.cmd == "auth":
        cfg_dir = Path(args.config_dir).expanduser() if args.config_dir else None
        url = args.url.strip()
        token = ""
        try:
            if args.credentials_stdin:
                url, token, _ = creds.resolve_credentials(
                    credentials_stdin=True,
                    config_dir=cfg_dir,
                    url_override=url,
                    allow_keychain=False,
                    allow_host_settings=False,
                )
            elif not sys.stdin.isatty():
                url, token, _ = creds.resolve_credentials(
                    credentials_stdin=True,
                    config_dir=cfg_dir,
                    url_override=url,
                    allow_keychain=False,
                    allow_host_settings=False,
                )
            else:
                if not url:
                    url = input("Media gateway MCP URL (e.g. https://media.example.com/mcp): ").strip()
                token = getpass.getpass("Media gateway Bearer token (input hidden): ").strip()
        except creds.CredentialError as exc:
            print(f"[vagaa-hud auth] 凭据无效：{exc}", file=sys.stderr)
            return 2
        if not url or not token:
            print("[vagaa-hud auth] 需要有效的网关 URL 与 Bearer 令牌（请通过交互输入或 --credentials-stdin 提供，禁止命令行参数传令牌）", file=sys.stderr)
            return 2
        try:
            res = creds.save_credentials_to_keychain(
                url,
                token,
                config_dir=cfg_dir,
                use_keychain=not args.no_keychain,
            )
        except creds.CredentialError as exc:
            print(f"[vagaa-hud auth] 凭据无效：{exc}", file=sys.stderr)
            return 2
        print(f"[vagaa-hud auth] 凭据已安全保存（后端：{res['backend']}，配置目录：{res['config_dir']}）")
        return 0

    if args.cmd == "wake":
        cfg_dir = Path(args.config_dir).expanduser() if args.config_dir else None
        is_self_wake = bool(getattr(args, "self_wake", False))
        try:
            url, token, _ = creds.resolve_credentials(config_dir=cfg_dir)
        except creds.CredentialError:
            url, token = "", ""
        if not url or not token:
            if not is_self_wake or not model.load_active_scope_id(cdir):
                render.write_idle_bootstrap_artifacts(cdir, health=model.HEALTH_NO_CREDENTIALS)
            return 0
        mcp_url = creds.normalize_mcp_url(url)
        scope = model.compute_scope_id(mcp_url, token)
        if not scope:
            return 0
        activate_flag = not is_self_wake
        # H2: Atomically claim/validate active-scope BEFORE the running-daemon fast-return check!
        # - Foreground wake (activate=True): immediately switches active-scope even if an existing
        #   daemon for `scope` is still running (e.g. rapid account switch A -> B -> A).
        # - Background self-wake (activate=False): conditionally claims only when empty/same; never hijacks!
        _eff_active, claimed = model.set_active_scope(cdir, scope, activate=activate_flag)
        if not claimed:
            return 0
        model.save_scope_gateway_origin(cdir, scope, model.normalize_mcp_endpoint_to_gateway_origin(mcp_url))
        if syncd.syncd_is_running(cdir, scope):
            syncd.bump_wake_seq(cdir, scope)
            return 0
        if args.daemon:
            sdir = model.scope_dir(cdir, scope, create=True)
            with model.publish_lock(sdir):
                if syncd.syncd_is_running(cdir, scope):
                    syncd.bump_wake_seq_locked(sdir)
                    return 0
                payload = json.dumps(
                    {
                        "url": mcp_url,
                        "token": token,
                        "cache_dir": str(cdir),
                        # H2: Parent already completed foreground set_active_scope(); child daemon MUST start
                        # with conditional activate=False so a slow-starting A daemon can NEVER reclaim active-scope after B!
                        "activate": False,
                        "once": bool(args.once),
                        "parent_pid": args.parent_pid,
                    }
                ).encode("utf-8")
                runner = "import sys; sys.path.insert(0, sys.argv[1]); from hud import syncd; raise SystemExit(syncd.main_from_stdin())"
                proc = subprocess.Popen(
                    [sys.executable, "-I", "-B", "-c", runner, str(_plugin_root())],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    start_new_session=True,
                    close_fds=True,
                )
                try:
                    assert proc.stdin is not None
                    proc.stdin.write(payload)
                    proc.stdin.close()
                except OSError:
                    pass
            return 0
        return syncd.run_syncd(
            url=mcp_url,
            token=token,
            cache_dir=cdir,
            once=bool(args.once),
            activate=False,
            parent_pid=args.parent_pid,
        )

    if args.cmd == "modui":
        cfg = model.load_mode(cdir)
        snap = model.load_snapshot(cdir)
        if args.surface == "both":
            out = {
                "terminal": render.render_modui_bundle(snap, surface="terminal", mode=cfg["mode"], auto_reveal=cfg["auto_reveal"]),
                "desktop": render.render_modui_bundle(snap, surface="desktop", mode=cfg["mode"], auto_reveal=cfg["auto_reveal"]),
            }
        else:
            out = render.render_modui_bundle(snap, surface=args.surface, mode=cfg["mode"], auto_reveal=cfg["auto_reveal"])
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd in ("desktop", "web"):
        is_web = args.cmd == "web"
        scope_ovr: str | None = "demo" if args.demo else None
        demo_flag = " --demo" if args.demo else ""

        # M4: Foreground `desktop --json` is rejected with a single valid JSON error (exit 2)
        if (not is_web) and args.json and not (args.daemon or args.status or args.stop):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "desktop_foreground_json_unsupported",
                        "message": (
                            "前台 `vagaa-hud desktop` 不支持 `--json`；"
                            "请配合 `--daemon`、`--status` 或 `--stop` 使用（或改用 `vagaa-hud web --json`）。"
                        ),
                    },
                    ensure_ascii=False,
                    indent=2,
                )
            )
            return 2

        if args.stop:
            res = companion.stop_companion(cdir, scope_override=scope_ovr)
            stop_failed = bool(res.get("error")) or (bool(res.get("was_running")) and not bool(res.get("stopped")))
            if args.json:
                print(json.dumps(res, ensure_ascii=False, indent=2))
            elif stop_failed:
                err_code = res.get("error") or "stop_failed"
                if err_code == "legacy_unsupported_shutdown":
                    print(
                        f"[vagaa-hud] 旧版暗房监视器（127.0.0.1:{res.get('port')}，PID {res.get('pid')}）不支持 /api/shutdown，"
                        "已保留注册表，请手动结束该旧进程后重试。",
                        file=sys.stderr,
                    )
                else:
                    print(
                        f"[vagaa-hud] 停止暗房监视器失败（127.0.0.1:{res.get('port')}，PID {res.get('pid')}，原因：{err_code}），"
                        "已保留注册表。",
                        file=sys.stderr,
                    )
            elif res.get("stopped"):
                print(f"[vagaa-hud] 已停止暗房网页监视器（127.0.0.1:{res.get('port')}，PID {res.get('pid')}）")
            else:
                print("[vagaa-hud] 当前未检测到运行中的暗房网页监视器")
            return 1 if stop_failed else 0

        if args.status:
            insp = companion.inspect_existing_companion(cdir, scope_override=scope_ovr)
            st_state = insp["state"]
            if st_state == companion.STATE_ALIVE:
                payload: dict[str, Any] = {
                    "running": True,
                    "state": st_state,
                    "pid": int(insp.get("pid") or 0),
                    "port": int(insp.get("port") or 0),
                    "launcher": str(insp.get("launcher") or ""),
                    "scope_override": scope_ovr,
                    "legacy": bool(insp.get("legacy")),
                }
            elif st_state == companion.STATE_UNKNOWN_BUSY:
                payload = {
                    "running": False,
                    "state": st_state,
                    "unknown": True,
                    "error": str(insp.get("reason") or "unknown"),
                    "pid": int(insp.get("pid") or 0),
                    "port": int(insp.get("port") or 0),
                    "scope_override": scope_ovr,
                }
            else:
                payload = {"running": False, "state": st_state, "scope_override": scope_ovr}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            elif st_state == companion.STATE_ALIVE:
                legacy_note = "（旧版兼容模式）" if payload.get("legacy") else ""
                print(f"[vagaa-hud] 暗房网页监视器运行中{legacy_note}：http://127.0.0.1:{payload['port']}/（PID {payload['pid']}）")
            elif st_state == companion.STATE_UNKNOWN_BUSY:
                print(
                    f"[vagaa-hud] 检测到已有暗房监视器注册表（127.0.0.1:{payload['port']}，PID {payload['pid']}）"
                    f"但状态未知（原因：{payload['error']}），已保留注册表",
                    file=sys.stderr,
                )
            else:
                start_cmd = _format_cli_cmd(cdir, args.cache_dir, "web", demo=bool(args.demo))
                print(f"[vagaa-hud] 暗房网页监视器未运行（可执行 `{start_cmd}` 一键启动）")
            return 0

        if args.port is not None:
            try:
                _validate_explicit_port(args.port)
            except RuntimeError as exc:
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
                else:
                    print(f"[vagaa-hud] {exc}", file=sys.stderr)
                return 1

        eff_port = args.port if args.port is not None else (companion.DEFAULT_DEMO_PORT if args.demo else companion.DEFAULT_PORT)
        if args.demo:
            _seed_demo_scope_for_web(cdir)

        use_daemon = is_web or bool(getattr(args, "daemon", False))
        do_open = (not bool(getattr(args, "no_open", False))) if is_web else (bool(args.open) and not bool(getattr(args, "no_open", False)))

        if use_daemon:
            try:
                info = _start_companion_daemon(
                    cdir,
                    port=eff_port,
                    explicit_port=(args.port is not None),
                    scope_override=scope_ovr,
                )
            except (RuntimeError, OSError, ValueError) as exc:
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
                else:
                    print(f"[vagaa-hud] {exc}", file=sys.stderr)
                return 1
            launch_requested = False
            open_note = "no_open"
            if do_open and info.get("file_url"):
                launch_requested, open_note = _open_browser_app(str(info["file_url"]))
            reopen_cmd = _format_cli_cmd(cdir, args.cache_dir, "web", demo=bool(args.demo))
            manual_cmd = _format_cli_cmd(cdir, args.cache_dir, "web", demo=bool(args.demo), extra_args=("--no-open",))
            stop_cmd = _format_cli_cmd(cdir, args.cache_dir, "web", demo=bool(args.demo), extra_args=("--stop",))
            info["browser_launch_requested"] = bool(launch_requested)
            info["opened"] = bool(launch_requested)
            info["open_note"] = open_note
            # Never fabricate `launcher_consumed=True`: Popen only submits an OS launch request,
            # it does NOT prove the browser rendered or redeemed the one-time token!
            info["launcher_consumed"] = False
            info["reopen_command"] = reopen_cmd
            info["manual_open_command"] = manual_cmd
            info["stop_command"] = stop_cmd
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                verb = "复用已运行" if info.get("reused") else "已在后台启动"
                print(f"[vagaa-hud] 暗房网页监视器{verb}：http://127.0.0.1:{info['port']}/（PID {info['pid']}）")
                if launch_requested:
                    print(
                        "  已向系统发起打开浏览器请求；如未自动弹出或需手动链接，"
                        f"请运行：{manual_cmd} 签发一次性启动页"
                    )
                else:
                    if do_open:
                        print(f"[vagaa-hud] 未能发起打开浏览器请求（{open_note}），请手动打开下方一次性启动页", file=sys.stderr)
                    print(f"  手动一次性认证启动页（仅一次性有效，60s 内有效）：{info['file_url']}")
                    print(f"  重新签发启动页：{manual_cmd}")
                print(f"  停止服务：{stop_cmd}")
            return 0

        # Foreground desktop mode shares the exact same lifecycle flock & 4-state machine!
        return _run_foreground_desktop(
            cdir,
            port=eff_port,
            explicit_port=(args.port is not None),
            do_open=do_open,
            scope_override=scope_ovr,
            demo_flag=demo_flag,
            custom_cache_dir=args.cache_dir,
        )

    if args.cmd == "install":
        clients = ["claude", "sema"] if args.client == "both" else [args.client]
        rep = install_statusline(clients=clients, apply=args.apply, cache_dir=cdir)
        lbs = rep[0].get("local_bin_status") if rep else inspect_local_bin_trampoline(cache_dir=cdir)
        print(json.dumps({"dry_run": not args.apply, "local_bin_status": lbs, "results": rep}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "uninstall":
        clients = ["claude", "sema"] if args.client == "both" else [args.client]
        rep = uninstall_statusline(clients=clients, apply=args.apply, cache_dir=cdir)
        print(json.dumps({"dry_run": not args.apply, "results": rep}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "sync":
        url = args.url.strip()
        token = ""
        if args.token_file:
            raw_tok = model.read_regular_file(Path(args.token_file).expanduser(), max_bytes=creds.MAX_TOKEN_FILE_BYTES)
            token = creds.validate_token(raw_tok)
        elif not sys.stdin.isatty():
            raw_stdin = sys.stdin.read(creds.MAX_TOKEN_FILE_BYTES + 1)
            token = creds.validate_token(raw_stdin) if len(raw_stdin.encode("utf-8")) <= creds.MAX_TOKEN_FILE_BYTES else ""
        if not url or not token:
            print("[vagaa-hud] 需要 --url 与 --token-file（或经 stdin 传入令牌）", file=sys.stderr)
            return 2
        return syncd.run_syncd(url=url, token=token, cache_dir=cdir, once=args.once, parent_pid=args.parent_pid)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
