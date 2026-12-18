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
import shlex
import shutil
import socket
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
_HUD_CLI_TRAMPOLINE_MAGIC = "# VAGAA_HUD_CLI_TRAMPOLINE_V1"
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_HUD_CLI_TRAMPOLINE_SCRIPT = r"""#!/bin/sh
# VAGAA_HUD_CLI_TRAMPOLINE_V1
# Versionless stable CLI trampoline for vagaa-media HUD (auto-updated on install/SessionStart).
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
        "occupied_foreign_command",
        "occupied_foreign_or_symlink",
        "local_bin_is_symlink",
        "unsafe_local_bin_dir",
    }
)


def _format_local_bin_note(reason: str, dst: Path, fallback: str) -> str:
    if reason in ("occupied_foreign_command", "occupied_foreign_or_symlink", "exists_other"):
        return f"保留了已有 {dst} 未覆盖（{reason}）；请使用兜底命令 {fallback}"
    if reason in ("local_bin_is_symlink", "unsafe_local_bin_dir"):
        return f"{dst.parent} 目录不安全或为符号链接（{reason}），未写入；请使用兜底命令 {fallback}"
    if reason.startswith(("mkdir_failed", "stat_failed", "lock_failed", "write_failed")):
        return f"无法写入 {dst}（{reason}）；请使用兜底命令 {fallback}"
    return ""


def _is_local_bin_conflict(reason: str) -> bool:
    return (reason in _LOCAL_BIN_CONFLICT_REASONS) or reason.startswith(
        ("mkdir_failed", "stat_failed", "lock_failed", "write_failed")
    )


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
        return _result(False, "occupied_foreign_or_symlink")
    existing = model.read_regular_file(dst, max_bytes=8192)
    if not existing or _HUD_CLI_TRAMPOLINE_MAGIC not in existing:
        return _result(False, "occupied_foreign_command")
    if not os.access(dst, os.X_OK):
        return _result(False, "not_executable")
    return _result(True, "ok")


def _atomic_create_exclusive(path: Path, text: str, mode: int = 0o700) -> bool:
    """Create `path` atomically with O_CREAT|O_EXCL; returns False on FileExistsError without overwriting."""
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


def _atomic_replace_if_same_inode(
    path: Path,
    text: str,
    *,
    expected_dev: int,
    expected_ino: int,
    mode: int = 0o700,
) -> bool:
    """Atomically replace an existing plugin-owned regular file ONLY if `(st_dev, st_ino)` still matches."""
    parent = path.parent
    tmp = parent / f".{path.name}.tmp.{os.getpid()}.{time.monotonic_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
            os.fchmod(fh.fileno(), mode)
        try:
            cur_st = os.lstat(path)
        except OSError:
            os.unlink(tmp)
            return False
        if (
            stat.S_ISLNK(cur_st.st_mode)
            or not stat.S_ISREG(cur_st.st_mode)
            or cur_st.st_uid != os.getuid()
            or cur_st.st_dev != expected_dev
            or cur_st.st_ino != expected_ino
        ):
            os.unlink(tmp)
            return False
        os.replace(tmp, path)
        return True
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


@contextmanager
def _local_bin_lock(lbin: Path) -> Iterator[Path]:
    """Per-directory flock in `~/.local/bin` serializing trampoline updates without changing dir permissions."""
    lock_path = lbin / ".vagaa-hud.lock"
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ValueError(f"Unsafe local bin lock file: {lock_path}")
        os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield lock_path
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def install_local_bin_trampoline(
    local_bin_dir: Path | None = None,
    *,
    cache_dir: Path | None = None,
) -> dict[str, Any]:
    """Install/update `~/.local/bin/vagaa-hud` with atomic O_EXCL first-create & protected inode-checked updates."""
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
        with _local_bin_lock(lbin):
            try:
                st = os.lstat(dst)
            except FileNotFoundError:
                st = None
            except OSError as exc:
                return _result(False, f"stat_failed:{exc.errno}")

            # 1. First-time install: strictly atomic O_CREAT | O_EXCL — NEVER overwrites a concurrent external command!
            if st is None:
                try:
                    created = _atomic_create_exclusive(dst, _HUD_CLI_TRAMPOLINE_SCRIPT, mode=0o700)
                except OSError as exc:
                    return _result(False, f"write_failed:{exc}")
                if not created:
                    return _result(False, "exists_other")
                return _result(True, "created")

            # 2. Existing entry: refuse any symlink, non-regular file, or foreign owner
            if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
                return _result(False, "occupied_foreign_or_symlink")

            # Verify magic marker on the EXACT same inode via O_NOFOLLOW + fstat
            try:
                rfd = os.open(dst, os.O_RDONLY | _O_NOFOLLOW)
            except OSError as exc:
                return _result(False, f"stat_failed:{exc.errno}")
            try:
                fst = os.fstat(rfd)
                if (
                    not stat.S_ISREG(fst.st_mode)
                    or fst.st_uid != os.getuid()
                    or fst.st_dev != st.st_dev
                    or fst.st_ino != st.st_ino
                ):
                    return _result(False, "exists_other")
                if fst.st_size > 8192:
                    return _result(False, "occupied_foreign_command")
                with os.fdopen(rfd, "r", encoding="utf-8") as fh:
                    rfd = -1
                    existing = fh.read(8193)
            except (OSError, UnicodeDecodeError):
                return _result(False, "occupied_foreign_command")
            finally:
                if rfd >= 0:
                    try:
                        os.close(rfd)
                    except OSError:
                        pass

            if not existing or _HUD_CLI_TRAMPOLINE_MAGIC not in existing:
                return _result(False, "occupied_foreign_command")

            # Already identical content: no replacement needed
            if existing == _HUD_CLI_TRAMPOLINE_SCRIPT and stat.S_IMODE(fst.st_mode) == 0o700:
                return _result(True, "up_to_date")

            try:
                replaced = _atomic_replace_if_same_inode(
                    dst,
                    _HUD_CLI_TRAMPOLINE_SCRIPT,
                    expected_dev=fst.st_dev,
                    expected_ino=fst.st_ino,
                    mode=0o700,
                )
            except (OSError, ValueError) as exc:
                return _result(False, f"write_failed:{exc}")
            if not replaced:
                return _result(False, "exists_other")
            return _result(True, "updated")
    except (OSError, ValueError) as exc:
        err_no = getattr(exc, "errno", None)
        return _result(False, f"lock_failed:{err_no if err_no is not None else exc}")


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
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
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
            model.atomic_write_text(root_file, f"{root}\n", mode=0o600)
            model.atomic_write_text(tramp, _TRAMPOLINE_SCRIPT, mode=0o700)
            model.atomic_write_text(cli_tramp, _HUD_CLI_TRAMPOLINE_SCRIPT, mode=0o700)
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


def _probe_loopback_port_free(port: int) -> bool:
    """Short-lived bind probe on 127.0.0.1:<port> without SO_REUSEPORT to verify port availability."""
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("127.0.0.1", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def _start_companion_daemon(
    cdir: Path,
    *,
    port: int,
    explicit_port: bool,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
) -> dict[str, Any]:
    """Start (or reuse) a detached loopback companion daemon under per-scope lifecycle flock."""
    if explicit_port:
        _validate_explicit_port(port)

    runner = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; "
        "from hud import companion; "
        "raise SystemExit(companion.serve_forever("
        "cache_dir=Path(sys.argv[2]), "
        "port=int(sys.argv[3]), "
        "scope_override=(sys.argv[4] or None)))"
    )

    def _spawn_once(bind_port: int) -> dict[str, Any] | None:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-B",
                "-c",
                runner,
                str(_plugin_root()),
                str(cdir),
                str(bind_port),
                scope_override or "",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        while time.monotonic() < deadline:
            _, reg = companion._read_registry_doc(cdir, scope_override=scope_override)
            if reg and int(reg.get("pid") or 0) == proc.pid:
                reg_port = int(reg.get("port") or 0)
                if reg_port > 0 and (bind_port == 0 or reg_port == int(bind_port)):
                    ping = companion.ping_companion(cdir, scope_override=scope_override)
                    if ping and int(ping.get("pid") or 0) == proc.pid and int(ping.get("port") or 0) == reg_port:
                        raw_lp = Path(str(reg.get("launcher") or ""))
                        file_url = raw_lp.resolve().as_uri() if raw_lp.is_file() and not raw_lp.is_symlink() else ""
                        if not file_url:
                            reinfo = companion.try_relaunch_existing_info(cdir, scope_override=scope_override)
                            if (
                                reinfo
                                and int(reinfo.get("pid") or 0) == proc.pid
                                and int(reinfo.get("port") or 0) == reg_port
                            ):
                                file_url = str(reinfo["file_url"])
                                raw_lp = Path(str(reinfo["launcher"]))
                        return {
                            "pid": proc.pid,
                            "port": reg_port,
                            "launcher": str(raw_lp),
                            "file_url": file_url,
                            "scope_override": scope_override,
                            "reused": False,
                        }
            if proc.poll() is not None:
                return None
            time.sleep(0.025)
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
        return None

    with companion.companion_lifecycle_lock(cdir, scope_override):
        existing = companion.try_relaunch_existing_info(cdir, scope_override=scope_override)
        if existing:
            if (not explicit_port) or int(existing["port"]) == int(port):
                return {**existing, "reused": True}
            # Explicit port switch: verify new port is free BEFORE touching the healthy running instance!
            if not _probe_loopback_port_free(port):
                raise RuntimeError(
                    f"目标端口 127.0.0.1:{port} 已被占用，已保留原暗房监视器（127.0.0.1:{existing['port']}，PID {existing['pid']}）"
                )
            stop_res = companion.stop_companion(cdir, scope_override=scope_override, _locked=True)
            if stop_res.get("error") or (stop_res.get("was_running") and not stop_res.get("stopped")):
                err_code = stop_res.get("error") or "stop_failed"
                raise RuntimeError(
                    f"无法停止原暗房监视器（127.0.0.1:{existing['port']}，PID {existing['pid']}，原因：{err_code}），已中止切换端口以免产生双实例"
                )
        elif explicit_port:
            if not _probe_loopback_port_free(port):
                raise RuntimeError(f"目标端口 127.0.0.1:{port} 已被占用")

        info = _spawn_once(port)
        if info is None and not explicit_port and port != 0:
            # Re-check under lock in case another process (e.g. foreground desktop) just registered on this scope
            existing_after = companion.try_relaunch_existing_info(cdir, scope_override=scope_override)
            if existing_after:
                return {**existing_after, "reused": True}
            info = _spawn_once(0)
        if info is None:
            raise RuntimeError(f"暗房网页监视器未能在 127.0.0.1:{port} 启动（端口可能被占用）")
        return info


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
        print("[vagaa-hud] 已写入隔离演示快照（scope=demo，不修改全局模式或真实 active-scope；用 `vagaa-hud show --demo` 查看）")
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
        model.save_scope_gateway_origin(cdir, scope, mcp_url)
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
            st = companion.ping_companion(cdir, scope_override=scope_ovr)
            payload = st if st else {"running": False, "scope_override": scope_ovr}
            if args.json:
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            elif st:
                print(f"[vagaa-hud] 暗房网页监视器运行中：http://127.0.0.1:{st['port']}/（PID {st['pid']}）")
            else:
                print(f"[vagaa-hud] 暗房网页监视器未运行（可执行 `vagaa-hud web{demo_flag}` 一键启动）")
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
            except RuntimeError as exc:
                if args.json:
                    print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False, indent=2))
                else:
                    print(f"[vagaa-hud] {exc}", file=sys.stderr)
                return 1
            opened = False
            open_note = "no_open"
            if do_open and info.get("file_url"):
                opened, open_note = _open_browser_app(str(info["file_url"]))
            info["opened"] = opened
            info["open_note"] = open_note
            info["launcher_consumed"] = bool(opened)
            info["reopen_command"] = f"vagaa-hud web{demo_flag}"
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                verb = "复用已运行" if info.get("reused") else "已在后台启动"
                print(f"[vagaa-hud] 暗房网页监视器{verb}：http://127.0.0.1:{info['port']}/（PID {info['pid']}）")
                if opened:
                    print(f"  浏览器已自动打开；如需重新打开，请再次执行：vagaa-hud web{demo_flag}")
                else:
                    if do_open:
                        print(f"[vagaa-hud] 未能自动打开浏览器（{open_note}），请手动打开下方一次性启动页", file=sys.stderr)
                    print(f"  手动一次性认证启动页（仅一次性有效，60s 内有效）：{info['file_url']}")
                    print(f"  重新签发启动页：vagaa-hud web{demo_flag}")
                print(f"  停止服务：vagaa-hud web{demo_flag} --stop")
            return 0

        # Foreground desktop mode (100% backwards compatible)
        existing_uri = companion.try_relaunch_existing(cdir, scope_override=scope_ovr)
        if existing_uri:
            opened = False
            open_note = "no_open"
            if do_open:
                opened, open_note = _open_browser_app(existing_uri)
            if opened:
                print(f"[vagaa-hud] 检测到已在运行的伴生浮窗，已自动在浏览器打开（如需重新打开请再执行 vagaa-hud web{demo_flag}）")
            else:
                if do_open:
                    print(f"[vagaa-hud] 未能自动打开浏览器（{open_note}），请手动打开下方一次性启动页", file=sys.stderr)
                print(f"[vagaa-hud] 检测到已在运行的伴生浮窗，手动一次性认证启动页（仅一次性有效，60s 内有效）：{existing_uri}")
            return 0
        return companion.serve_forever(
            cache_dir=cdir,
            port=eff_port,
            on_ready=(_open_browser_app if do_open else None),
            scope_override=scope_ovr,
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
