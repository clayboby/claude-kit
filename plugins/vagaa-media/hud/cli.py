"""Zero-token CLI controller for vagaa-media HUD (mode, drawer, MOD_UI, desktop, install)."""
from __future__ import annotations

import argparse
from contextlib import ExitStack, contextmanager
import fcntl
import getpass
import hashlib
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
    r"^.*/vagaa-media/(?:\.vagaa-hud-meta/)?bin/vagaa-hud-line\Z"
)
_SEMVER_RE = re.compile(r"^(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\Z")

_TRAMPOLINE_MAGIC = "# VAGAA_HUD_TRAMPOLINE_V2"
_LEGACY_TRAMPOLINE_MAGIC = "# Versionless stable trampoline for vagaa-media HUD"
_HUD_CLI_TRAMPOLINE_MAGIC = "# VAGAA_HUD_CLI_TRAMPOLINE_V2"
_LOCAL_BIN_PERMANENT_MAGIC = "# VAGAA_HUD_LOCAL_BIN_TRAMPOLINE_V1"
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)

_LOCAL_BIN_TRAMPOLINE_SCRIPT = r"""#!/bin/sh
# VAGAA_HUD_LOCAL_BIN_TRAMPOLINE_V1
# Immutable permanent PATH trampoline for vagaa-media HUD (created once via O_EXCL, never overwritten).
set -eu
CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME:-/nonexistent}/.cache}/vagaa-media}"
for TARGET in "$CACHE_DIR/.vagaa-hud-meta/bin/vagaa-hud" "$CACHE_DIR/bin/vagaa-hud"; do
  if [ -f "$TARGET" ] && [ ! -L "$TARGET" ] && [ -x "$TARGET" ] && [ -O "$TARGET" ]; then
    exec "$TARGET" "$@"
  fi
done
printf '[vagaa-hud] 未找到有效的 vagaa-media 缓存入口（%s），请先在插件目录运行 scripts/vagaa-hud install --apply\n' "$CACHE_DIR/.vagaa-hud-meta/bin/vagaa-hud" >&2
exit 127
"""

_HUD_CLI_TRAMPOLINE_SCRIPT = r"""#!/bin/sh
# VAGAA_HUD_CLI_TRAMPOLINE_V2
# Immutable stable CLI trampoline for vagaa-media HUD (created once via O_EXCL; reads ../.vagaa-hud-meta/current-plugin-root).
set -eu
case "$0" in */*) _sd="${0%/*}" ;; *) _sd="." ;; esac
SELF_CACHE="$(CDPATH= cd -- "$_sd/.." && pwd -P)"
case "$SELF_CACHE" in */.vagaa-hud-meta) SELF_CACHE="${SELF_CACHE%/.vagaa-hud-meta}"; [ -n "$SELF_CACHE" ] || SELF_CACHE="/" ;; esac
ROOT_FILE="$SELF_CACHE/.vagaa-hud-meta/current-plugin-root"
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
# Versionless stable trampoline for vagaa-media HUD (immutable O_EXCL; reads ../.vagaa-hud-meta/current-plugin-root).
set -eu
case "$0" in */*) _sd="${0%/*}" ;; *) _sd="." ;; esac
SELF_CACHE="$(CDPATH= cd -- "$_sd/.." && pwd -P)"
case "$SELF_CACHE" in */.vagaa-hud-meta) SELF_CACHE="${SELF_CACHE%/.vagaa-hud-meta}"; [ -n "$SELF_CACHE" ] || SELF_CACHE="/" ;; esac
CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-$SELF_CACHE}"
ROOT_FILE="$SELF_CACHE/.vagaa-hud-meta/current-plugin-root"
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


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# Exact full-content SHA-256 digests of known unmodified official trampoline templates
# (current V2 + historical published releases). Any user-modified or foreign file is rejected.
_KNOWN_LOCAL_BIN_SHA256 = frozenset(
    {
        _sha256_text(_LOCAL_BIN_TRAMPOLINE_SCRIPT),
        _sha256_text(_HUD_CLI_TRAMPOLINE_SCRIPT),
        "0695ad44b3bb78e119834f204cf74605475e923aac2bf665fac903e589779f33",
        "615117a0c76ac221e7906db724afa3589565d6982e02d1c71f08a04915dc5266",
        "6aac802f9b4c73f3900d4ff51a0f3c855d827af7c0d0d33e644c9a18136757d6",
        "74430ad78020b7177bad3eea44a6d04db1d89ede87df814ba3b607d636f9ba43",
    }
)
_KNOWN_CACHE_CLI_TRAMPOLINE_SHA256 = frozenset(
    {
        _sha256_text(_HUD_CLI_TRAMPOLINE_SCRIPT),
        "615117a0c76ac221e7906db724afa3589565d6982e02d1c71f08a04915dc5266",
        "74430ad78020b7177bad3eea44a6d04db1d89ede87df814ba3b607d636f9ba43",
        "6aac802f9b4c73f3900d4ff51a0f3c855d827af7c0d0d33e644c9a18136757d6",
    }
)
_KNOWN_LINE_TRAMPOLINE_SHA256 = frozenset(
    {
        _sha256_text(_TRAMPOLINE_SCRIPT),
        "3c5748a2afb01a574ceb90190e1b5f0ea649a5d52c975f26f3b8c616329d3352",
        "370399ca4bb6eb97725f30bebcb23f6657ab45ce2fe573a06c763c9c4fa51ad7",
        "c34849c5ac8b8d8070a86b2294c9317007b61e3e048c640418eed21ab0d21ec3",
        "9c97f821032ab0e9e42a4e39a18f0bd424dcd83fa3e8395ea836ce23069456f0",
        "349a4621a394f7ff87b62515c9b050537e9b376efbfa34eed27edc9915546363",
        "35385152256d5a6f9d3954aed5cc8467abb2a13b9936eac60f2bbf05a82a89f4",
        "1a8e47bffdbb6c0cecfb9b349e3efaa14811cca024e153649185893550282ef2",
    }
)
_META_CLI_TRAMPOLINE_SHA256 = frozenset({_sha256_text(_HUD_CLI_TRAMPOLINE_SCRIPT)})
_META_LINE_TRAMPOLINE_SHA256 = frozenset({_sha256_text(_TRAMPOLINE_SCRIPT)})
_META_DIR_NAME = ".vagaa-hud-meta"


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


def meta_dir_path(cache_dir: Path | None = None) -> Path:
    cdir = cache_dir or model.default_cache_dir()
    return cdir / _META_DIR_NAME


def meta_bin_dir_path(cache_dir: Path | None = None) -> Path:
    return meta_dir_path(cache_dir) / "bin"


def trampoline_path(cache_dir: Path | None = None) -> Path:
    return meta_bin_dir_path(cache_dir) / "vagaa-hud-line"


def cli_trampoline_path(cache_dir: Path | None = None) -> Path:
    return meta_bin_dir_path(cache_dir) / "vagaa-hud"


def local_bin_hud_path(local_bin_dir: Path | None = None) -> Path:
    base = local_bin_dir if local_bin_dir is not None else (Path.home() / ".local" / "bin")
    return base.expanduser() / "vagaa-hud"


def current_root_path(cache_dir: Path | None = None) -> Path:
    return meta_dir_path(cache_dir) / "current-plugin-root"


_LOCAL_BIN_CONFLICT_REASONS = frozenset(
    {
        "exists_other",
        "local_bin_is_symlink",
        "unsafe_local_bin_dir",
    }
)


def _validate_cache_dir_root_safe(
    cache_dir: Path,
    *,
    local_bin_dir: Path | None = None,
) -> None:
    """Hard-block any cache directory whose root itself is `$HOME` or `~/.local/bin` (or `local_bin_dir`)."""
    raw_cdir = Path(cache_dir).expanduser()
    cdir_resolved = raw_cdir.resolve()
    home_resolved = Path.home().resolve()

    if cdir_resolved == home_resolved:
        raise ValueError(f"拒绝将用户主目录作为缓存目录：{cache_dir}")

    protected_bins = {(Path.home() / ".local" / "bin").resolve()}
    if local_bin_dir is not None:
        protected_bins.add(Path(local_bin_dir).expanduser().resolve())

    if cdir_resolved in protected_bins:
        raise ValueError(
            f"缓存目录 {cache_dir} 与用户 PATH 目录重叠（{cdir_resolved}），"
            "已拒绝写入以保护已有命令与目录权限"
        )


def _validate_cache_dir_no_path_overlap(
    cache_dir: Path,
    *,
    local_bin_dir: Path | None = None,
) -> None:
    """Hard-block any cache directory whose root, `bin/`, or `.vagaa-hud-meta/bin/` overlaps `~/.local/bin` (or `$HOME`).

    Must execute BEFORE any `ensure_secure_dir`, `mkdir`, `chmod`, or file write so shared user PATH
    directories and foreign commands can NEVER have their permissions altered or files overwritten.
    """
    _validate_cache_dir_root_safe(cache_dir, local_bin_dir=local_bin_dir)
    raw_cdir = Path(cache_dir).expanduser()
    cdir_resolved = raw_cdir.resolve()
    protected_bins = {(Path.home() / ".local" / "bin").resolve()}
    if local_bin_dir is not None:
        protected_bins.add(Path(local_bin_dir).expanduser().resolve())

    for sub in ("bin", f"{_META_DIR_NAME}/bin"):
        sub_resolved = (cdir_resolved / sub).resolve()
        if sub_resolved in protected_bins:
            raise ValueError(
                f"缓存目录 {cache_dir} 与用户 PATH 目录重叠（{sub_resolved}），"
                "已拒绝写入以保护已有命令与目录权限"
            )


def _check_existing_trampoline_sha256(
    path: Path,
    allowed_digests: frozenset[str],
    *,
    require_exec: bool = False,
) -> bool:
    """Read-only O_NOFOLLOW verification that `path`'s FULL SHA-256 matches an unmodified official template."""
    try:
        rfd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return False
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or fst.st_size > 32768:
            return False
        if require_exec and (fst.st_mode & 0o100) == 0:
            return False
        with os.fdopen(rfd, "rb") as fh:
            rfd = -1
            raw = fh.read(32769)
    except OSError:
        return False
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
    if not raw or len(raw) > 32768:
        return False
    return hashlib.sha256(raw).hexdigest() in allowed_digests


def _read_single_abs_path_line(path: Path) -> str | None:
    """Read-only O_NOFOLLOW check that `path` is a small user-owned file containing one absolute path line."""
    try:
        rfd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid() or fst.st_size <= 0 or fst.st_size > 4096:
            return None
        with os.fdopen(rfd, "rb") as fh:
            rfd = -1
            raw = fh.read(4097)
    except OSError:
        return None
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass
    if len(raw) > 4096 or b"\x00" in raw:
        return None
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    lines = text.splitlines()
    if len(lines) != 1:
        return None
    line = lines[0].strip()
    if not line or not line.startswith("/"):
        return None
    return line


def _is_empty_owned_lock_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode) and st.st_uid == os.getuid() and st.st_size == 0


def _validate_cache_dir_no_foreign_commands(cache_dir: Path) -> None:
    """Refuse to take over any `--cache-dir` containing non-HUD or user-modified commands BEFORE any mkdir/chmod/write."""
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
        bst = None
    except OSError as exc:
        raise ValueError(f"无法检查缓存 bin 目录 {bin_dir}（{exc}），已拒绝接管") from exc

    if bst is not None:
        if stat.S_ISLNK(bst.st_mode) or not stat.S_ISDIR(bst.st_mode) or bst.st_uid != os.getuid():
            raise ValueError(f"缓存目录 {cache_dir} 的 bin 目录不安全（{bin_dir}），已拒绝接管")

        has_verified_line = False
        for name, allowed in (
            ("vagaa-hud", _KNOWN_CACHE_CLI_TRAMPOLINE_SHA256),
            ("vagaa-hud-line", _KNOWN_LINE_TRAMPOLINE_SHA256),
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
                or not _check_existing_trampoline_sha256(cand, allowed, require_exec=True)
            ):
                raise ValueError(
                    f"缓存目录 {cache_dir} 的 bin/{name} 已存在非 vagaa-media 官方模板命令或已被用户修改（{cand}），"
                    "已拒绝接管以保护目录权限与已有命令"
                )
            if name == "vagaa-hud-line":
                has_verified_line = True

        try:
            with os.scandir(bin_dir) as it:
                for entry in it:
                    if entry.name.startswith("."):
                        continue
                    if entry.name in ("vagaa-hud", "vagaa-hud-line"):
                        continue
                    if entry.name == "publish.lock" and _is_empty_owned_lock_file(bin_dir / entry.name):
                        continue
                    # Pre-R4 installs may still contain a legacy `bin/current-plugin-root` alongside a
                    # verified official `bin/vagaa-hud-line`. Allow as long as it is a regular single
                    # absolute path line even after the old plugin directory has been deleted
                    # (and NEVER write to or modify `bin/current-plugin-root`).
                    if entry.name == "current-plugin-root" and has_verified_line:
                        if _read_single_abs_path_line(bin_dir / entry.name) is not None:
                            continue
                    raise ValueError(
                        f"缓存目录 {cache_dir} 的 bin 目录包含非 vagaa-media 工具文件（{entry.name}），"
                        "已拒绝接管以保护已有目录权限与命令"
                    )
        except OSError as exc:
            raise ValueError(f"无法扫描缓存 bin 目录 {bin_dir}（{exc}），已拒绝接管") from exc

    meta_dir = raw_cdir / _META_DIR_NAME
    try:
        mst = os.lstat(meta_dir)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"无法检查缓存元数据目录 {meta_dir}（{exc}），已拒绝接管") from exc
    if stat.S_ISLNK(mst.st_mode) or not stat.S_ISDIR(mst.st_mode) or mst.st_uid != os.getuid():
        raise ValueError(f"缓存目录 {cache_dir} 的 {_META_DIR_NAME} 目录不安全（{meta_dir}），已拒绝接管")
    try:
        with os.scandir(meta_dir) as it:
            for entry in it:
                if entry.name.startswith("."):
                    continue
                if entry.name == "publish.lock" and _is_empty_owned_lock_file(meta_dir / entry.name):
                    continue
                if entry.name == "current-plugin-root" and _read_single_abs_path_line(meta_dir / entry.name) is not None:
                    continue
                if entry.name == "locks":
                    locks_dir = meta_dir / "locks"
                    try:
                        lkst = os.lstat(locks_dir)
                    except OSError as exc:
                        raise ValueError(f"无法检查缓存锁目录 {locks_dir}（{exc}），已拒绝接管") from exc
                    if stat.S_ISLNK(lkst.st_mode) or not stat.S_ISDIR(lkst.st_mode) or lkst.st_uid != os.getuid():
                        raise ValueError(f"缓存目录 {cache_dir} 的 {_META_DIR_NAME}/locks 目录不安全（{locks_dir}），已拒绝接管")
                    with os.scandir(locks_dir) as lkit:
                        for lk_entry in lkit:
                            if lk_entry.name.startswith("."):
                                continue
                            if lk_entry.name.startswith("settings-") and lk_entry.name.endswith(".lock") and _is_empty_owned_lock_file(locks_dir / lk_entry.name):
                                continue
                            raise ValueError(
                                f"缓存目录 {cache_dir} 的 {_META_DIR_NAME}/locks 目录包含非受管文件（{lk_entry.name}），"
                                "已拒绝接管以保护已有文件"
                            )
                    continue
                if entry.name == "bin":
                    meta_bin = meta_dir / "bin"
                    try:
                        mbst = os.lstat(meta_bin)
                    except OSError as exc:
                        raise ValueError(f"无法检查缓存元数据 bin 目录 {meta_bin}（{exc}），已拒绝接管") from exc
                    if stat.S_ISLNK(mbst.st_mode) or not stat.S_ISDIR(mbst.st_mode) or mbst.st_uid != os.getuid():
                        raise ValueError(
                            f"缓存目录 {cache_dir} 的 {_META_DIR_NAME}/bin 目录不安全（{meta_bin}），已拒绝接管"
                        )
                    with os.scandir(meta_bin) as mbit:
                        for mb_entry in mbit:
                            if mb_entry.name.startswith("."):
                                continue
                            allowed = {
                                "vagaa-hud": _META_CLI_TRAMPOLINE_SHA256,
                                "vagaa-hud-line": _META_LINE_TRAMPOLINE_SHA256,
                            }.get(mb_entry.name)
                            if allowed is None:
                                raise ValueError(
                                    f"缓存目录 {cache_dir} 的 {_META_DIR_NAME}/bin 目录包含非受管文件（{mb_entry.name}），"
                                    "已拒绝接管以保护已有文件"
                                )
                            cand = meta_bin / mb_entry.name
                            cst2 = os.lstat(cand)
                            if (
                                stat.S_ISLNK(cst2.st_mode)
                                or not stat.S_ISREG(cst2.st_mode)
                                or cst2.st_uid != os.getuid()
                                or not _check_existing_trampoline_sha256(cand, allowed, require_exec=True)
                            ):
                                raise ValueError(
                                    f"缓存目录 {cache_dir} 的 {_META_DIR_NAME}/bin/{mb_entry.name} 已存在非 vagaa-media 官方模板命令或已被用户修改（{cand}），"
                                    "已拒绝接管以保护已有文件"
                                )
                    continue
                raise ValueError(
                    f"缓存目录 {cache_dir} 的 {_META_DIR_NAME} 目录包含非受管文件（{entry.name}），"
                    "已拒绝接管以保护已有文件"
                )
    except OSError as exc:
        raise ValueError(f"无法扫描缓存元数据目录 {meta_dir}（{exc}），已拒绝接管") from exc


def _ensure_immutable_cache_trampoline(
    path: Path,
    text: str,
    allowed_digests: frozenset[str],
    *,
    mode: int = 0o700,
) -> bool:
    """Create cache trampoline atomically via temp+fsync+os.link; NEVER overwrite or `os.replace` any existing file.

    - Absent target: atomic `_atomic_create_exclusive` (ZERO overwrites, ZERO truncated files on crash).
    - Existing target matching an unmodified official template SHA-256 in `allowed_digests`: ZERO writes / ZERO `os.replace`.
    - Any user-modified or foreign file (digest not in `allowed_digests`): raises ValueError without modifying it.
    """
    if _atomic_create_exclusive(path, text, mode=mode):
        return True
    if _check_existing_trampoline_sha256(path, allowed_digests, require_exec=True):
        return False
    raise ValueError(f"拒绝覆盖非 vagaa-media 官方模板命令或已修改脚本：{path}")


def _format_cli_cmd(
    cache_dir: Path | None,
    custom_cache_dir: str | None,
    subcmd: str,
    *,
    demo: bool = False,
    extra_args: tuple[str, ...] = (),
) -> str:
    """Format a shell-safe `vagaa-hud ...` follow-up command preserving resolved canonical `--cache-dir` and `--demo`."""
    parts = ["vagaa-hud"]
    if custom_cache_dir:
        raw_path = cache_dir if cache_dir is not None else Path(custom_cache_dir)
        norm_arg = str(Path(raw_path).expanduser().resolve())
        parts.extend(["--cache-dir", shlex.quote(norm_arg)])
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
    """Read-only O_NOFOLLOW full-SHA-256 verification for an existing permanent trampoline (ZERO writes)."""
    return _check_existing_trampoline_sha256(dst, _KNOWN_LOCAL_BIN_SHA256, require_exec=True)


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
    """Atomically create `path` via same-dir O_EXCL hidden temp + fsync + `os.link` (never overwrites or truncates)."""
    tmp = path.parent / f".{path.name}.excl.{os.getpid()}.{time.monotonic_ns()}.{secrets.token_hex(4)}"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY | _O_NOFOLLOW, mode)
    try:
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fd = -1
                fh.write(text)
                fh.flush()
                os.fsync(fh.fileno())
                os.fchmod(fh.fileno(), mode)
        finally:
            if fd >= 0:
                try:
                    os.close(fd)
                except OSError:
                    pass
        try:
            os.link(tmp, path)
        except FileExistsError:
            return False
        return True
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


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

    meta_dir = model.ensure_secure_dir(cdir / _META_DIR_NAME)
    legacy_bin_dir = cdir / "bin"
    with model.publish_lock(meta_dir):
        root_file = meta_dir / "current-plugin-root"
        tramp = meta_dir / "bin" / "vagaa-hud-line"
        cli_tramp = meta_dir / "bin" / "vagaa-hud"
        legacy_tramp = legacy_bin_dir / "vagaa-hud-line"
        legacy_cli_tramp = legacy_bin_dir / "vagaa-hud"
        should_update = True
        if not allow_downgrade:
            cur_raw = model.read_regular_file(root_file, max_bytes=4096)
            cur_str = (cur_raw or "").strip()
            if not cur_str and _check_existing_trampoline_sha256(legacy_tramp, _KNOWN_LINE_TRAMPOLINE_SHA256, require_exec=True):
                cur_str = _read_single_abs_path_line(legacy_bin_dir / "current-plugin-root") or ""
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
                    # skip BOTH root pointer and trampoline creation/update as one atomic decision!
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
            # Step 1: Atomically publish & read-back verify `.vagaa-hud-meta/current-plugin-root` BEFORE any trampoline!
            model.atomic_write_text(root_file, f"{root}\n", mode=0o600)
            verified_root = _read_single_abs_path_line(root_file)
            if verified_root != str(root):
                raise OSError(f"读回验证 {root_file} 失败（期望 {root}，实际 {verified_root!r}）")
            # Step 2: Publish immutable managed trampolines via exclusive `os.link` (ZERO `os.replace` on any trampoline).
            model.ensure_secure_dir(meta_dir / "bin")
            _ensure_immutable_cache_trampoline(tramp, _TRAMPOLINE_SCRIPT, _META_LINE_TRAMPOLINE_SHA256, mode=0o700)
            _ensure_immutable_cache_trampoline(cli_tramp, _HUD_CLI_TRAMPOLINE_SCRIPT, _META_CLI_TRAMPOLINE_SHA256, mode=0o700)
            # Compat create-if-absent in `bin/` (pure `os.link`, ZERO `os.replace` — existing legacy files stay untouched!).
            model.ensure_secure_dir(legacy_bin_dir)
            _ensure_immutable_cache_trampoline(
                legacy_cli_tramp, _HUD_CLI_TRAMPOLINE_SCRIPT, _KNOWN_CACHE_CLI_TRAMPOLINE_SHA256, mode=0o700
            )
            _ensure_immutable_cache_trampoline(
                legacy_tramp, _TRAMPOLINE_SCRIPT, _KNOWN_LINE_TRAMPOLINE_SHA256, mode=0o700
            )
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


class SettingsWriteError(ValueError):
    """Structured, human-readable error for settings.json validation failures (symlink, JSONC, permissions)."""

    def __init__(self, code: str, path: Path, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.path = path


def _client_config_dir(client: str) -> Path:
    if client == "claude":
        override = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        return Path(override).expanduser() if override else (Path.home() / ".claude")
    if client == "sema":
        override = os.environ.get("SEMA_CONFIG_DIR", "").strip()
        return Path(override).expanduser() if override else (Path.home() / ".sema")
    raise ValueError(f"Unknown client: {client}")


def _settings_path(client: str) -> Path:
    return _client_config_dir(client) / "settings.json"


def _resolve_install_clients(client_arg: str) -> tuple[list[str], bool]:
    """Return `(clients, skip_missing_clients)`.

    - `auto` (default): inspect both clients, only touch those whose config dir or settings.json already exists.
    - `both`: same non-intrusive guard unless explicitly created (never pollutes ~/.claude on sema-only hosts).
    - `claude` / `sema`: explicitly requested single client (allowed to initialize settings.json if absent).
    """
    if client_arg in ("claude", "sema"):
        return ([client_arg], False)
    if client_arg in ("auto", "both"):
        return (["claude", "sema"], True)
    raise ValueError(f"Unknown client option: {client_arg}")


_MAX_SETTINGS_BYTES = 2 * 1024 * 1024
_MAX_INSTALL_META_BYTES = _MAX_SETTINGS_BYTES + 65536


def _canonical_settings_target(settings_path: Path) -> str:
    """Canonicalize parent directory aliases without resolving a symlink leaf."""
    expanded = settings_path.expanduser()
    parent_real = os.path.realpath(str(expanded.parent))
    return str(Path(parent_real) / expanded.name)


def _settings_path_key(settings_path: Path) -> str:
    return hashlib.sha256(_canonical_settings_target(settings_path).encode("utf-8")).hexdigest()[:16]


def _user_settings_lock_dir() -> Path:
    """Per-user settings flock root independent of mutable VAGAA_HUD_CACHE_DIR / XDG_CACHE_HOME."""
    cache_parent = Path.home() / ".cache"
    cache_parent.mkdir(parents=True, exist_ok=True)
    return model.ensure_secure_dir(cache_parent / "vagaa-hud-locks")


_UNSET = object()


def _read_current_bytes_nofollow(sp: Path, *, max_bytes: int = _MAX_SETTINGS_BYTES) -> bytes | None:
    """Read raw bytes of regular file `sp` via O_NOFOLLOW without following symlinks.

    Returns `None` ONLY on `FileNotFoundError`. Raises `SettingsWriteError` on symlink,
    non-regular file, foreign owner, size overflow, or I/O failure so errors are never
    mistaken for a missing file.
    """
    try:
        fd = os.open(sp, os.O_RDONLY | _O_NOFOLLOW)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SettingsWriteError("read_failed", sp, f"无法读取文件 {sp}（{exc}）") from exc
    try:
        fst = os.fstat(fd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid():
            raise SettingsWriteError("unsafe_settings", sp, f"文件 {sp} 不是当前用户拥有的常规文件，已中止事务。")
        if fst.st_size > max_bytes:
            raise SettingsWriteError("file_too_large", sp, f"文件 {sp} 超过上限（{fst.st_size} > {max_bytes} bytes），已中止事务。")
        with os.fdopen(fd, "rb") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except SettingsWriteError:
        raise
    except OSError as exc:
        raise SettingsWriteError("read_failed", sp, f"读取文件 {sp} 失败（{exc}）") from exc
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(data) > max_bytes:
        raise SettingsWriteError("file_too_large", sp, f"文件 {sp} 超过上限（{max_bytes} bytes），已中止事务。")
    return data


def _atomic_write_user_settings(
    path: Path,
    text: str | bytes,
    *,
    mode: int,
    expected_bytes: Any = _UNSET,
) -> None:
    """Atomically write user settings.json preserving existing parent dir permissions and file mode.

    When `expected_bytes` is provided:
      - `None` (creating a brand-new file): publishes exclusively via `os.link` + `unlink` so a
        concurrently created file can NEVER be overwritten;
      - `bytes` (updating an existing file): re-verifies current bytes immediately AFTER temp-file
        `fsync` + `chmod` and immediately BEFORE `os.replace`, minimizing the compare-before-replace window.
    """
    raw = text if isinstance(text, (bytes, bytearray)) else text.encode("utf-8")
    if len(raw) > _MAX_SETTINGS_BYTES:
        raise SettingsWriteError(
            "file_too_large",
            path,
            f"写入后的配置文件 {path} 将超过 2 MiB 安全上限（{len(raw)} bytes），已拒绝修改且未留副作用。",
        )
    if path.is_symlink():
        raise SettingsWriteError(
            "symlink_settings",
            path,
            f"配置文件 {path} 是符号链接（常见于 dotfiles 仓库），已拒绝自动改写以防覆盖链接本身。",
        )
    if not path.parent.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.vagaa-tmp-{os.getpid()}-{secrets.token_hex(4)}"
    fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fd = -1
            fh.write(raw)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode & 0o777)
        if expected_bytes is None:
            try:
                os.link(tmp_path, path)
            except FileExistsError as exc:
                raise SettingsWriteError(
                    "concurrent_modification",
                    path,
                    f"配置文件 {path} 在写入前被外部进程新建，已中止提交以防覆盖。",
                ) from exc
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        else:
            if expected_bytes is not _UNSET:
                if _read_current_bytes_nofollow(path) != expected_bytes:
                    raise SettingsWriteError(
                        "concurrent_modification",
                        path,
                        f"配置文件 {path} 在写盘提交前被外部进程修改，已中止提交以防覆盖用户更改。",
                    )
            os.replace(tmp_path, path)
    except Exception:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _validate_and_read_settings_raw(sp: Path) -> tuple[bool, dict[str, Any], int, bytes]:
    """Pre-validate `settings.json` on raw bytes BEFORE creating any backup or lock file.

    Returns `(exists, data_dict, preserved_file_mode, raw_bytes)`.
    Checks `os.fstat(rfd)` and raw byte length before UTF-8 decoding so CRLF files
    cannot bypass `_MAX_SETTINGS_BYTES` and rollback reuses the exact verified snapshot.
    """
    try:
        st = os.lstat(sp)
    except FileNotFoundError:
        return (False, {}, 0o600, b"")
    except OSError as exc:
        raise SettingsWriteError("stat_failed", sp, f"无法读取配置文件状态：{sp}（{exc}）") from exc

    if stat.S_ISLNK(st.st_mode):
        raise SettingsWriteError(
            "settings_symlink",
            sp,
            f"Refusing to overwrite symlink: 配置文件 {sp} 是符号链接（疑似由 dotfiles 管理），"
            "已拒绝修改且未生成备份/锁文件；请在源文件手工配置 statusLine 或先解除软链后重试。",
        )
    if not stat.S_ISREG(st.st_mode):
        raise SettingsWriteError("unsafe_settings", sp, f"配置文件 {sp} 不是常规文件，已拒绝修改。")
    if st.st_uid != os.getuid():
        raise SettingsWriteError("unsafe_settings", sp, f"配置文件 {sp} 不属于当前用户，已拒绝修改。")

    orig_mode = stat.S_IMODE(st.st_mode) or 0o600
    try:
        rfd = os.open(sp, os.O_RDONLY | _O_NOFOLLOW)
    except OSError as exc:
        raise SettingsWriteError("read_failed", sp, f"无法打开配置文件 {sp}（{exc}）") from exc
    try:
        fst = os.fstat(rfd)
        if not stat.S_ISREG(fst.st_mode) or fst.st_uid != os.getuid():
            raise SettingsWriteError("unsafe_settings", sp, f"配置文件 {sp} 状态异常，已拒绝修改。")
        if fst.st_size > _MAX_SETTINGS_BYTES:
            raise SettingsWriteError("file_too_large", sp, f"配置文件 {sp} 超过 2 MiB 安全上限（{fst.st_size} bytes），已拒绝修改。")
        orig_mode = stat.S_IMODE(fst.st_mode) or 0o600
        with os.fdopen(rfd, "rb") as fh:
            rfd = -1
            raw_bytes = fh.read(_MAX_SETTINGS_BYTES + 1)
    except SettingsWriteError:
        raise
    except OSError as exc:
        raise SettingsWriteError("read_failed", sp, f"配置文件 {sp} 读取失败（{exc}）") from exc
    finally:
        if rfd >= 0:
            try:
                os.close(rfd)
            except OSError:
                pass

    if len(raw_bytes) > _MAX_SETTINGS_BYTES:
        raise SettingsWriteError("file_too_large", sp, f"配置文件 {sp} 超过 2 MiB 安全上限，已拒绝修改。")
    try:
        raw = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise SettingsWriteError("read_failed", sp, f"配置文件 {sp} 非有效 UTF-8 编码（{exc}）") from exc
    if not raw.strip():
        return (True, {}, orig_mode, raw_bytes)
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SettingsWriteError(
            "invalid_json",
            sp,
            f"配置文件 {sp} 不是标准 JSON（第 {exc.lineno} 行第 {exc.colno} 列：{exc.msg}；可能含注释或尾逗号 JSONC）。"
            "为避免破坏原文件格式，已拒绝修改且未生成备份/锁文件；请先转为标准 JSON 或手工添加 statusLine。",
        ) from exc
    if not isinstance(data, dict):
        raise SettingsWriteError("invalid_json", sp, f"配置文件 {sp} 顶层必须是 JSON 对象（{{...}}），已拒绝修改。")
    return (True, data, orig_mode, raw_bytes)


def _validate_and_read_settings(sp: Path) -> tuple[bool, dict[str, Any], int]:
    exists, data, orig_mode, _raw_bytes = _validate_and_read_settings_raw(sp)
    return (exists, data, orig_mode)


def _is_verified_trampoline_file(path_str: str) -> bool:
    """Verify an arbitrary custom `--cache-dir` trampoline via owner + regular file + full template SHA-256."""
    if not path_str or not os.path.isabs(path_str):
        return False
    p = Path(path_str)
    if p.name != "vagaa-hud-line":
        return False
    return _check_existing_trampoline_sha256(p, _KNOWN_LINE_TRAMPOLINE_SHA256, require_exec=False)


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


def _install_meta_path(cache_dir: Path, client: str, settings_path: Path | None = None) -> Path:
    if settings_path is not None:
        return cache_dir / f"install-meta-{client}-{_settings_path_key(settings_path)}.json"
    return cache_dir / f"install-meta-{client}.json"


@contextmanager
def _settings_install_lock(settings_path: Path, cache_dir: Path | None = None) -> Iterator[Path]:
    """Per-settings.json shared flock stored under per-user ~/.cache/vagaa-hud-locks/ (independent of HUD cache env, never pollutes settings/dotfiles dirs)."""
    _ = cache_dir  # Deliberately independent of mutable VAGAA_HUD_CACHE_DIR / XDG_CACHE_HOME.
    locks_dir = _user_settings_lock_dir()
    key = _settings_path_key(settings_path)
    lock_path = locks_dir / f"settings-{key}.lock"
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


def _load_install_meta_with_path(cache_dir: Path, client: str, settings_path: Path) -> tuple[dict[str, Any] | None, Path | None]:
    canon = _canonical_settings_target(settings_path)
    resolved = str(settings_path.resolve())
    scoped_path = _install_meta_path(cache_dir, client, settings_path)
    legacy_path = _install_meta_path(cache_dir, client, None)
    for cand, is_legacy in ((scoped_path, False), (legacy_path, True)):
        raw_bytes = _read_current_bytes_nofollow(cand, max_bytes=_MAX_INSTALL_META_BYTES)
        if raw_bytes is None:
            continue
        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            continue
        if not isinstance(doc, dict):
            continue
        recorded = doc.get("settings_path")
        rec_client = doc.get("client")
        if is_legacy:
            # Legacy single-file journal MUST carry a verified non-empty settings_path AND matching client
            # before automatic adoption/migration/deletion.
            if not isinstance(recorded, str) or not recorded.strip():
                continue
            if recorded not in (canon, resolved):
                continue
            if rec_client != client:
                continue
        else:
            if recorded and recorded not in (canon, resolved):
                continue
            if rec_client and rec_client != client:
                continue
        return (doc, cand)
    return (None, None)


def _load_install_meta(cache_dir: Path, client: str, settings_path: Path) -> dict[str, Any] | None:
    doc, _ = _load_install_meta_with_path(cache_dir, client, settings_path)
    return doc


def _build_proposed_statusline(
    data: dict[str, Any],
    *,
    tramp: str,
    meta_doc: dict[str, Any] | None,
    extra_managed: tuple[str, ...],
) -> tuple[Any, str | None, bool, str, dict[str, Any]]:
    prev_sl = data.get("statusLine")
    prev_cmd = prev_sl.get("command") if isinstance(prev_sl, dict) else None
    already_managed = _is_plugin_managed_command(prev_cmd, tramp, meta_doc, extra_managed_paths=extra_managed)
    new_cmd = _compose_statusline_command(prev_cmd, tramp, meta_doc, extra_managed_paths=extra_managed)
    new_sl: dict[str, Any] = dict(prev_sl) if isinstance(prev_sl, dict) else {}
    new_sl["type"] = "command"
    new_sl["command"] = new_cmd
    new_sl.setdefault("refreshInterval", 2)
    new_sl.setdefault("padding", 1)
    return (prev_sl, prev_cmd, already_managed, new_cmd, new_sl)


def _build_install_journal(
    *,
    client: str,
    settings_path: Path,
    prev_sl: Any,
    prev_cmd: str | None,
    already_managed: bool,
    new_cmd: str,
    meta_doc: dict[str, Any] | None,
) -> tuple[dict[str, Any], str, str]:
    """Construct the exact install journal and both serialized pending/committed payloads (including trailing LF).

    Raises `SettingsWriteError('journal_too_large', ...)` if either state exceeds `_MAX_INSTALL_META_BYTES`.
    """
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
        "client": client,
        "settings_path": _canonical_settings_target(settings_path),
        "state": "pending",
        "installed_command": new_cmd,
        "previous_installed_command": prev_cmd if already_managed else None,
        "original_statusLine": orig_sl,
        "has_original_statusLine": has_orig,
    }
    pending_text = json.dumps(journal, ensure_ascii=False) + "\n"
    journal_committed = dict(journal, state="committed")
    committed_text = json.dumps(journal_committed, ensure_ascii=False) + "\n"
    max_len = max(len(pending_text.encode("utf-8")), len(committed_text.encode("utf-8")))
    if max_len > _MAX_INSTALL_META_BYTES:
        raise SettingsWriteError(
            "journal_too_large",
            settings_path,
            f"恢复日志将超过安全上限（{max_len} bytes > {_MAX_INSTALL_META_BYTES} bytes），已拒绝修改以保证可完整卸载恢复。",
        )
    return (journal, pending_text, committed_text)


def install_statusline(
    *,
    clients: list[str],
    apply: bool = False,
    settings_override: dict[str, Path] | None = None,
    cache_dir: Path | None = None,
    install_local_bin: bool | None = None,
    local_bin_dir: Path | None = None,
    skip_missing_clients: bool = False,
) -> list[dict[str, Any]]:
    """Wire versionless statusLine trampoline in CC/Sema settings.json with per-target transaction journal."""
    cdir = cache_dir or model.default_cache_dir()
    tramp = str(trampoline_path(cdir))
    legacy_line_script = str(_hud_line_script())
    extra_managed = (legacy_line_script,)
    report: list[dict[str, Any]] = []

    # Pre-check ALL target settings paths (freezing canonical target Path once for dedup, locking,
    # reading, journaling, and atomic write so a re-pointed parent symlink can never drift onto another dir).
    targets: list[tuple[str, Path, bool]] = []
    seen_canon: dict[str, str] = {}
    for cl in clients:
        explicit_override = bool(settings_override and cl in settings_override)
        raw_sp = (settings_override or {}).get(cl) or _settings_path(cl)
        if skip_missing_clients and not explicit_override:
            if not raw_sp.exists() and not raw_sp.is_symlink() and not raw_sp.parent.exists():
                targets.append((cl, raw_sp, True))
                continue
        canon_str = _canonical_settings_target(raw_sp)
        if canon_str in seen_canon:
            raise SettingsWriteError(
                "duplicate_target",
                raw_sp,
                f"客户端 {seen_canon[canon_str]} 与 {cl} 指向同一配置文件 {canon_str}，请显式指定 --client {cl} 或 --client {seen_canon[canon_str]} 以避免恢复日志串味。",
            )
        seen_canon[canon_str] = cl
        sp = Path(canon_str)
        exists_pre, data_pre, _ = _validate_and_read_settings(sp)
        meta_pre = _load_install_meta(cdir, cl, sp) if exists_pre else None
        prev_sl_pre, prev_cmd_pre, already_pre, new_cmd_pre, new_sl_pre = _build_proposed_statusline(
            data_pre, tramp=tramp, meta_doc=meta_pre, extra_managed=extra_managed
        )
        proposed_pre = dict(data_pre)
        proposed_pre["statusLine"] = new_sl_pre
        serialized_pre = (json.dumps(proposed_pre, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(serialized_pre) > _MAX_SETTINGS_BYTES:
            raise SettingsWriteError(
                "file_too_large",
                sp,
                f"安装后的配置文件 {sp} 将超过 2 MiB 安全上限（{len(serialized_pre)} bytes），已拒绝修改且未生成备份或日志。",
            )
        _build_install_journal(
            client=cl,
            settings_path=sp,
            prev_sl=prev_sl_pre,
            prev_cmd=prev_cmd_pre,
            already_managed=already_pre,
            new_cmd=new_cmd_pre,
            meta_doc=meta_pre,
        )
        targets.append((cl, sp, False))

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

    def _process_one_for(cl: str, sp: Path) -> dict[str, Any]:
        exists, data, orig_mode = _validate_and_read_settings(sp)
        meta_doc, matched_meta_p = _load_install_meta_with_path(cdir, cl, sp) if exists else (None, None)
        prev_sl, prev_cmd, already_managed, new_cmd, new_sl = _build_proposed_statusline(
            data, tramp=tramp, meta_doc=meta_doc, extra_managed=extra_managed
        )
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
            data["statusLine"] = new_sl
            new_text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
            if len(new_text.encode("utf-8")) > _MAX_SETTINGS_BYTES:
                raise SettingsWriteError(
                    "file_too_large",
                    sp,
                    f"安装后的配置文件 {sp} 将超过 2 MiB 安全上限，已拒绝修改且未生成备份或日志。",
                )
            _journal, pending_text, committed_text = _build_install_journal(
                client=cl,
                settings_path=sp,
                prev_sl=prev_sl,
                prev_cmd=prev_cmd,
                already_managed=already_managed,
                new_cmd=new_cmd,
                meta_doc=meta_doc,
            )
            if not sp.parent.exists():
                sp.parent.mkdir(parents=True, exist_ok=True)
            if exists and not already_managed:
                bak = sp.with_name(f"{sp.name}.vagaa-hud.bak")
                shutil.copy2(sp, bak)
                entry["backup"] = str(bak)

            meta_p = _install_meta_path(cdir, cl, sp)
            model.atomic_write_text(meta_p, pending_text, mode=0o600)
            _atomic_write_user_settings(sp, new_text, mode=orig_mode)
            model.atomic_write_text(meta_p, committed_text, mode=0o600)
            if matched_meta_p is not None and matched_meta_p != meta_p:
                try:
                    os.unlink(matched_meta_p)
                except OSError:
                    pass
            entry["applied"] = True
        return entry

    if apply:
        # Acquire ALL non-skipped target locks in deterministic canonical-path order BEFORE re-validating
        # and mutating so multi-client install is atomic with respect to both multi-client uninstall and
        # 2nd-client write failures (rolling back earlier clients if a later client fails).
        with ExitStack() as stack:
            lock_targets = sorted(
                [(_canonical_settings_target(sp), sp) for _cl, sp, skipped in targets if not skipped],
                key=lambda item: item[0],
            )
            for _canon, sp in lock_targets:
                stack.enter_context(_settings_install_lock(sp, cache_dir=cdir))
            # Phase 1: Re-read & plan ALL non-skipped targets under lock before mutating ANY file
            install_plans: list[tuple[str, Path, bool, bytes, int, str, str, str, Path, Path | None, bytes | None, dict[str, Any]]] = []
            for cl, sp, skipped in targets:
                if skipped:
                    report.append(
                        {
                            "client": cl,
                            "path": str(sp),
                            "trampoline": tramp,
                            "local_bin_status": local_bin_status,
                            "status": "skipped_not_installed",
                            "applied": False,
                        }
                    )
                    continue
                exists_lk, data_lk, orig_mode_lk, orig_bytes_lk = _validate_and_read_settings_raw(sp)
                meta_lk, matched_meta_lk = _load_install_meta_with_path(cdir, cl, sp) if exists_lk else (None, None)
                prev_sl_lk, prev_cmd_lk, already_lk, new_cmd_lk, new_sl_lk = _build_proposed_statusline(
                    data_lk, tramp=tramp, meta_doc=meta_lk, extra_managed=extra_managed
                )
                prop_lk = dict(data_lk)
                prop_lk["statusLine"] = new_sl_lk
                new_text_lk = json.dumps(prop_lk, ensure_ascii=False, indent=2) + "\n"
                if len(new_text_lk.encode("utf-8")) > _MAX_SETTINGS_BYTES:
                    raise SettingsWriteError("file_too_large", sp, f"安装后的配置文件 {sp} 将超过 2 MiB 安全上限，已拒绝修改。")
                _j, pending_lk, committed_lk = _build_install_journal(
                    client=cl,
                    settings_path=sp,
                    prev_sl=prev_sl_lk,
                    prev_cmd=prev_cmd_lk,
                    already_managed=already_lk,
                    new_cmd=new_cmd_lk,
                    meta_doc=meta_lk,
                )
                meta_p_lk = _install_meta_path(cdir, cl, sp)
                prev_meta_bytes_lk = _read_current_bytes_nofollow(meta_p_lk, max_bytes=_MAX_INSTALL_META_BYTES)
                entry_lk: dict[str, Any] = {
                    "client": cl,
                    "path": str(sp),
                    "trampoline": tramp,
                    "local_bin_status": local_bin_status,
                    "applied": False,
                    "previous": prev_sl_lk,
                    "proposed": new_sl_lk,
                }
                report.append(entry_lk)
                install_plans.append(
                    (
                        cl, sp, exists_lk, orig_bytes_lk, orig_mode_lk,
                        new_text_lk, pending_lk, committed_lk,
                        meta_p_lk, matched_meta_lk, prev_meta_bytes_lk, entry_lk,
                    )
                )

            # Phase 2: Commit all targets with staged transaction tracking & full reverse rollback (incl. failing client!)
            tx_id = secrets.token_hex(6)
            # Each entry tracks: [cl, sp, exists_before, orig_bytes, orig_mode, new_bytes, meta_p, prev_meta_bytes, meta_touched, settings_written]
            tx_records: list[dict[str, Any]] = []
            failed_inst_sp: Path | None = None
            try:
                for (
                    cl, sp, exists_lk, orig_bytes_lk, orig_mode_lk,
                    new_text_lk, pending_lk, committed_lk,
                    meta_p_lk, _matched_meta_lk, prev_meta_bytes_lk, entry_lk,
                ) in install_plans:
                    failed_inst_sp = sp
                    expected_before: bytes | None = orig_bytes_lk if exists_lk else None
                    cur_now = _read_current_bytes_nofollow(sp)
                    if cur_now != expected_before:
                        raise SettingsWriteError(
                            "concurrent_modification",
                            sp,
                            f"配置文件 {sp} 在安装准备后被外部进程修改，已中止安装以防覆盖用户更改。",
                        )
                    if not sp.parent.exists():
                        sp.parent.mkdir(parents=True, exist_ok=True)
                    if exists_lk and not _is_plugin_managed_command(
                        entry_lk["previous"].get("command") if isinstance(entry_lk["previous"], dict) else None,
                        tramp,
                        None,
                        extra_managed_paths=extra_managed,
                    ):
                        bak = sp.with_name(f"{sp.name}.vagaa-hud.bak")
                        shutil.copy2(sp, bak)
                        entry_lk["backup"] = str(bak)
                    new_bytes_lk = new_text_lk.encode("utf-8")
                    rec: dict[str, Any] = {
                        "cl": cl,
                        "sp": sp,
                        "ex": exists_lk,
                        "orig_bytes": orig_bytes_lk,
                        "orig_mode": orig_mode_lk,
                        "new_bytes": new_bytes_lk,
                        "meta_p": meta_p_lk,
                        "prev_meta_bytes": prev_meta_bytes_lk,
                        "meta_touched": False,
                        "settings_written": False,
                    }
                    tx_records.append(rec)
                    model.atomic_write_text(meta_p_lk, pending_lk, mode=0o600)
                    rec["meta_touched"] = True
                    _atomic_write_user_settings(sp, new_text_lk, mode=orig_mode_lk, expected_bytes=expected_before)
                    rec["settings_written"] = True
                    model.atomic_write_text(meta_p_lk, committed_lk, mode=0o600)
            except Exception as inst_exc:
                rb_errors: list[str] = []
                for rec in reversed(tx_records):
                    cl_rb = rec["cl"]
                    sp_rb = rec["sp"]
                    ex_rb = rec["ex"]
                    orig_rb = rec["orig_bytes"]
                    mode_rb = rec["orig_mode"]
                    wr_rb = rec["new_bytes"]
                    mp_rb = rec["meta_p"]
                    prev_mp_rb = rec["prev_meta_bytes"]
                    settings_rb_ok = True
                    if rec["settings_written"]:
                        try:
                            if ex_rb:
                                _atomic_write_user_settings(sp_rb, orig_rb, mode=mode_rb, expected_bytes=wr_rb)
                            else:
                                if _read_current_bytes_nofollow(sp_rb) != wr_rb:
                                    raise SettingsWriteError("concurrent_modification", sp_rb, "写入后已被外部进程修改")
                                os.unlink(sp_rb)
                        except Exception as rb_exc:
                            settings_rb_ok = False
                            rec_note = ""
                            if ex_rb:
                                try:
                                    rp = cdir / f"install-recovery-{cl_rb}-{_settings_path_key(sp_rb)}-{tx_id}.json"
                                    model.atomic_write_text(rp, orig_rb.decode("utf-8"), mode=0o600)
                                    rec_note = f"（安装前原文件快照已保存至 {rp}）"
                                except Exception as snap_exc:
                                    rec_note = f"（未能保存恢复快照：{snap_exc}）"
                            rb_errors.append(f"{sp_rb}: 配置回滚失败（{rb_exc}，已保留恢复日志 {mp_rb}）{rec_note}")
                    # Revert/remove journal ONLY when settings rollback succeeded (or settings was never written);
                    # if settings remains installed after rollback failure, keep the matching pending journal so
                    # a subsequent uninstall can still restore original_statusLine!
                    if rec["meta_touched"] and settings_rb_ok:
                        try:
                            if prev_mp_rb is not None:
                                model.atomic_write_text(mp_rb, prev_mp_rb.decode("utf-8"), mode=0o600)
                            else:
                                try:
                                    os.unlink(mp_rb)
                                except FileNotFoundError:
                                    pass
                        except Exception as meta_rb_exc:
                            rb_errors.append(f"{mp_rb}: 日志回滚失败（{meta_rb_exc}）")
                if rb_errors:
                    raise SettingsWriteError(
                        "rollback_failed",
                        failed_inst_sp or install_plans[0][1],
                        f"安装写入 {failed_inst_sp} 失败（{inst_exc}），且先前已写目标回滚失败：" + "；".join(rb_errors),
                    ) from inst_exc
                raise
            # Clean up migrated legacy journals ONLY after all installs succeeded
            for (
                _cl, _sp, _ex, _ob, _om, _nt, _pt, _ct,
                meta_p_lk, matched_meta_lk, _pm, entry_lk,
            ) in install_plans:
                if matched_meta_lk is not None and matched_meta_lk != meta_p_lk:
                    try:
                        os.unlink(matched_meta_lk)
                    except OSError:
                        pass
                entry_lk["applied"] = True
    else:
        for cl, sp, skipped in targets:
            if skipped:
                report.append(
                    {
                        "client": cl,
                        "path": str(sp),
                        "trampoline": tramp,
                        "local_bin_status": local_bin_status,
                        "status": "skipped_not_installed",
                        "applied": False,
                    }
                )
                continue
            report.append(_process_one_for(cl, sp))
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

    # Freeze canonical target Path ONCE for dedup, sorting, locking, reading, journaling, and writing
    # so a re-pointed parent symlink can never drift onto an unrelated directory.
    target_paths: list[tuple[str, Path, str]] = []
    seen_canon: dict[str, str] = {}
    for cl in clients:
        raw_sp = (settings_override or {}).get(cl) or _settings_path(cl)
        canon_sp = _canonical_settings_target(raw_sp)
        if canon_sp in seen_canon:
            raise SettingsWriteError(
                "duplicate_target",
                raw_sp,
                f"客户端 {seen_canon[canon_sp]} 与 {cl} 指向同一配置文件 {canon_sp}，请显式指定 --client {cl} 或 --client {seen_canon[canon_sp]} 后卸载。",
            )
        seen_canon[canon_sp] = cl
        sp = Path(canon_sp)
        if sp.exists() or sp.is_symlink():
            _validate_and_read_settings(sp)
        target_paths.append((cl, sp, canon_sp))

    def _plan_all() -> tuple[list[dict[str, Any]], list[tuple[str, Path, str, int, bytes, Path | None, dict[str, Any]]]]:
        entries: list[dict[str, Any]] = []
        commits: list[tuple[str, Path, str, int, bytes, Path | None, dict[str, Any]]] = []
        for cl, sp, _canon in target_paths:
            if not sp.exists() and not sp.is_symlink():
                entries.append({"client": cl, "path": str(sp), "status": "missing", "applied": False})
                continue
            _exists, data, orig_mode, orig_bytes = _validate_and_read_settings_raw(sp)
            prev_sl = data.get("statusLine")
            prev_cmd = prev_sl.get("command") if isinstance(prev_sl, dict) else ""
            meta_doc, matched_meta_p = _load_install_meta_with_path(cdir, cl, sp)
            if not _is_plugin_managed_command(prev_cmd, tramp, meta_doc, extra_managed_paths=extra_managed):
                entries.append({"client": cl, "path": str(sp), "status": "unchanged", "applied": False})
                continue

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
            new_data = dict(data)
            if restored is not None:
                new_data["statusLine"] = restored
            else:
                new_data.pop("statusLine", None)
            out_text = json.dumps(new_data, ensure_ascii=False, indent=2) + "\n"
            out_bytes = out_text.encode("utf-8")
            if len(out_bytes) > _MAX_SETTINGS_BYTES:
                raise SettingsWriteError(
                    "file_too_large",
                    sp,
                    f"卸载恢复后的配置文件 {sp} 将超过 2 MiB 安全上限（{len(out_bytes)} bytes），已拒绝修改且未影响其他客户端。",
                )
            entry = {"client": cl, "path": str(sp), "previous": prev_sl, "restored": restored, "applied": False}
            entries.append(entry)
            commits.append((cl, sp, out_text, orig_mode, orig_bytes, matched_meta_p, entry))
        return (entries, commits)

    if not apply:
        entries, _ = _plan_all()
        return entries

    # Guard cache_dir root safety BEFORE writing any pre-uninstall recovery snapshot into cache_dir!
    _validate_cache_dir_root_safe(cdir)

    # Acquire locks for ALL deduplicated canonical targets (including currently absent paths, since locks
    # live in ~/.cache/vagaa-hud-locks/ and never create client config dirs) so a concurrently created
    # target cannot race during multi-client uninstall.
    with ExitStack() as stack:
        lock_targets = sorted(
            [(canon_sp, sp) for _cl, sp, canon_sp in target_paths],
            key=lambda item: item[0],
        )
        for _canon, sp in lock_targets:
            stack.enter_context(_settings_install_lock(sp, cache_dir=cdir))
        entries, commits = _plan_all()
        # Persist unique per-transaction pre-uninstall recovery snapshots BEFORE the first settings.json
        # replacement so retries NEVER overwrite or delete prior unresolved recovery snapshots!
        tx_id = secrets.token_hex(6)
        pre_snapshots: dict[Path, Path] = {}
        created_now: list[Path] = []
        try:
            for cl, sp, _out_text, _orig_mode, orig_bytes, _meta_p, _entry in commits:
                rec_path = cdir / f"uninstall-recovery-{cl}-{_settings_path_key(sp)}-{tx_id}.json"
                model.atomic_write_text(rec_path, orig_bytes.decode("utf-8"), mode=0o600)
                pre_snapshots[sp] = rec_path
                created_now.append(rec_path)
        except Exception:
            for orphan_p in reversed(created_now):
                try:
                    os.unlink(orphan_p)
                except OSError:
                    pass
            raise
        written: list[tuple[str, Path, bytes, int, bytes]] = []
        failed_sp: Path | None = None
        try:
            for cl, sp, out_text, orig_mode, orig_bytes, _meta_p, _entry in commits:
                failed_sp = sp
                out_bytes = out_text.encode("utf-8")
                _atomic_write_user_settings(sp, out_text, mode=orig_mode, expected_bytes=orig_bytes)
                written.append((cl, sp, orig_bytes, orig_mode, out_bytes))
        except Exception as primary_exc:
            rollback_failures: list[str] = []
            rb_ok_paths: set[Path] = set()
            for cl_rb, sp_rb, orig_rb, mode_rb, wr_rb in reversed(written):
                rec_path = pre_snapshots.get(sp_rb)
                try:
                    _atomic_write_user_settings(sp_rb, orig_rb, mode=mode_rb, expected_bytes=wr_rb)
                    rb_ok_paths.add(sp_rb)
                except Exception as rb_exc:
                    recovery_note = f"（卸载前原文件快照已持久保存至 {rec_path}）" if (rec_path and rec_path.exists()) else "（未能保留快照）"
                    rollback_failures.append(f"{sp_rb}: 回滚失败（{rb_exc}）{recovery_note}")
            # Clean up ONLY this transaction's snapshots for untouched or cleanly rolled-back targets;
            # NEVER delete snapshots for targets whose rollback failed (or snapshots from prior runs)!
            for sp_snap, rec_p in pre_snapshots.items():
                if sp_snap in rb_ok_paths or all(w[1] != sp_snap for w in written):
                    try:
                        os.unlink(rec_p)
                    except OSError:
                        pass
            if rollback_failures:
                raise SettingsWriteError(
                    "rollback_failed",
                    failed_sp or target_paths[0][1],
                    f"卸载写入 {failed_sp} 失败（{primary_exc}），且以下先前已写目标回滚失败："
                    + "；".join(rollback_failures),
                ) from primary_exc
            raise
        # Delete matched journals & ONLY this transaction's snapshots AFTER ALL target writes succeeded!
        for _cl, sp, _out_text, _orig_mode, _orig_bytes, matched_meta_p, entry in commits:
            if matched_meta_p is not None:
                try:
                    os.unlink(matched_meta_p)
                except OSError:
                    pass
            rec_p = pre_snapshots.get(sp)
            if rec_p is not None:
                try:
                    os.unlink(rec_p)
                except OSError:
                    pass
            entry["applied"] = True
        return entries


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

    # Read-only check of installed CC/Sema plugin version drift (never reads credentials)
    cc_cached_versions: list[str] = []
    if settings_override is None:
        inst_p = _client_config_dir("claude") / "plugins" / "installed_plugins.json"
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


class CompanionPortConflictError(RuntimeError):
    """Raised when an ALIVE companion already runs on a different port than explicitly requested."""

    def __init__(
        self,
        *,
        running_port: int,
        requested_port: int,
        running_pid: int,
        stop_command: str,
    ) -> None:
        self.running_port = int(running_port)
        self.requested_port = int(requested_port)
        self.running_pid = int(running_pid)
        self.stop_command = stop_command
        msg = (
            f"暗房监视器已在 127.0.0.1:{self.running_port} 运行；"
            f"如需换用端口 {self.requested_port}，请先运行 `{self.stop_command}` 再启动"
        )
        super().__init__(msg)

    def to_json_payload(self) -> dict[str, Any]:
        return {
            "ok": False,
            "error": "port_in_use_by_existing",
            "running_port": self.running_port,
            "requested_port": self.requested_port,
            "running_pid": self.running_pid,
            "stop_command": self.stop_command,
            "message": str(self),
        }


def _terminate_companion_process(
    proc: subprocess.Popen[bytes],
    reg_doc: dict[str, Any] | None = None,
    *,
    scope_override: str | None = None,
) -> None:
    """Cleanly shut down and reap a spawned companion child process on timeout or interruption."""
    if reg_doc is not None and proc.poll() is None:
        try:
            companion._control_post(
                int(reg_doc["port"]),
                str(reg_doc["control_secret"]),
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


def _finalize_companion_info(
    cdir: Path,
    reg_doc: dict[str, Any],
    *,
    scope_override: str | None = None,
) -> dict[str, Any]:
    cdir_abs = cdir.expanduser().resolve()
    lp = companion._validate_launcher_path(cdir_abs, reg_doc.get("launcher"), scope_override=scope_override)
    file_url = lp.as_uri() if lp is not None else ""
    launcher_str = str(lp) if lp is not None else str(reg_doc.get("launcher") or "")
    if not file_url:
        reinfo, _code, _err = companion.relaunch_companion_record(cdir_abs, reg_doc, scope_override=scope_override)
        if reinfo:
            file_url = str(reinfo["file_url"])
            launcher_str = str(reinfo["launcher"])
    return {
        "pid": int(reg_doc["pid"]),
        "port": int(reg_doc["port"]),
        "launcher": launcher_str,
        "file_url": file_url,
        "scope_override": scope_override,
        "reused": False,
    }


def _spawn_companion_process(
    cdir: Path,
    *,
    bind_port: int,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
    hold_lock_fd: int | None = None,
) -> dict[str, Any] | None:
    """Spawn a detached companion daemon inheriting the lifecycle lock FD until its registry is committed.

    Polls the scope registry + authenticated `/api/ping` confirming `pid == proc.pid` and `port == reg['port']`
    (matching `bind_port` when non-zero). Terminates the child and cleans up its owned registry on timeout/error.
    """
    cdir_abs = model.ensure_secure_dir(cdir).resolve()
    runner = (
        "import sys; sys.path.insert(0, sys.argv[1]); "
        "from pathlib import Path; "
        "from hud import companion; "
        "hold_fd = int(sys.argv[6]) if len(sys.argv) > 6 and sys.argv[5] == '--hold-lock-fd' else None; "
        "raise SystemExit(companion.serve_forever("
        "cache_dir=Path(sys.argv[2]), "
        "port=int(sys.argv[3]), "
        "scope_override=(sys.argv[4] or None), "
        "hold_lock_fd=hold_fd))"
    )
    cmd = [
        sys.executable,
        "-I",
        "-B",
        "-c",
        runner,
        str(_plugin_root()),
        str(cdir_abs),
        str(bind_port),
        scope_override or "",
    ]
    pass_fds: tuple[int, ...] = ()
    dup_lock_fd: int | None = None
    if isinstance(hold_lock_fd, int) and not isinstance(hold_lock_fd, bool) and hold_lock_fd >= 0:
        pass_fd = hold_lock_fd
        if pass_fd <= 2:
            dup_lock_fd = fcntl.fcntl(pass_fd, fcntl.F_DUPFD_CLOEXEC, 3)
            pass_fd = dup_lock_fd
        cmd.extend(["--hold-lock-fd", str(pass_fd)])
        pass_fds = (pass_fd,)
    try:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
            pass_fds=pass_fds,
        )
    finally:
        if dup_lock_fd is not None:
            try:
                os.close(dup_lock_fd)
            except OSError:
                pass
    owned_reg: dict[str, Any] | None = None

    def _cleanup_owned() -> None:
        nonlocal owned_reg
        if owned_reg is None:
            st_cur, _rc, doc_cur = companion._read_registry_state(cdir_abs, scope_override=scope_override)
            if st_cur == "valid" and doc_cur is not None and doc_cur.get("pid") == proc.pid:
                owned_reg = doc_cur
        _terminate_companion_process(proc, owned_reg, scope_override=scope_override)
        if owned_reg is not None:
            companion._cleanup_companion_registry_if_owner(
                cdir_abs, str(owned_reg.get("control_secret") or ""), scope_override=scope_override
            )

    try:
        deadline = time.monotonic() + max(1.0, float(timeout_s))
        while time.monotonic() < deadline:
            reg_state, _rc, cand = companion._read_registry_state(cdir_abs, scope_override=scope_override)
            if reg_state == "valid" and cand is not None and cand.get("pid") == proc.pid:
                owned_reg = cand
                reg_port = int(cand["port"])
                secret = str(cand["control_secret"])
                if reg_port > 0 and secret and (bind_port == 0 or reg_port == int(bind_port)):
                    ping_out, _code, _err = companion._control_post(
                        reg_port, secret, "/api/ping", scope_override=scope_override, timeout_s=0.6
                    )
                    if (
                        ping_out
                        and ping_out.get("ok") is True
                        and ping_out.get("pid") == proc.pid
                        and not isinstance(ping_out.get("pid"), bool)
                        and ping_out.get("port") == reg_port
                        and not isinstance(ping_out.get("port"), bool)
                    ):
                        return _finalize_companion_info(cdir_abs, cand, scope_override=scope_override)
            if proc.poll() is not None:
                _cleanup_owned()
                return None
            time.sleep(0.025)
        _cleanup_owned()
        return None
    except BaseException:
        _cleanup_owned()
        raise


def _start_companion_daemon(
    cdir: Path,
    *,
    port: int,
    explicit_port: bool,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
    custom_cache_dir: str | None = None,
) -> dict[str, Any]:
    """Start or reuse a loopback companion daemon under `companion_lifecycle_lock`.

    Structural invariants:
      - 4-state discovery (`ABSENT` / `DEAD_STALE` / `ALIVE` / `UNKNOWN_BUSY`):
        * `UNKNOWN_BUSY`: NEVER spawn a new instance, NEVER fall back to random port, NEVER overwrite/delete registry.
        * `ALIVE` (same port or implicit): reuse via `/api/relaunch`; if relaunch fails, abort WITHOUT spawning a 2nd instance.
        * `ALIVE` (explicit different port): fail-closed with `CompanionPortConflictError` pointing to `stop_command`,
          leaving the existing instance and registry 100% untouched.
        * `ABSENT` or `DEAD_STALE` (after safe stale cleanup): spawn child daemon (which writes its own registry)
          and verify `/api/ping` before releasing `companion_lifecycle_lock`.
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

            # Fail-closed when user explicitly requests a different port while an instance is already ALIVE.
            stop_cmd = _format_cli_cmd(
                cdir_abs,
                custom_cache_dir,
                "web",
                demo=(scope_override == "demo"),
                extra_args=("--stop",),
            )
            raise CompanionPortConflictError(
                running_port=int(insp["port"]),
                requested_port=int(port),
                running_pid=int(insp["pid"]),
                stop_command=stop_cmd,
            )

        if state == companion.STATE_DEAD_STALE:
            old_reg = insp.get("registry") or {}
            old_sec = str(old_reg.get("control_secret") or "")
            if old_sec:
                companion._cleanup_companion_registry_if_owner(cdir_abs, old_sec, scope_override=scope_override)

        # Only ABSENT or confirmed-dead DEAD_STALE may spawn a fresh instance or fall back to random port.
        # Pass the held lifecycle lock FD to the child so even if this CLI parent is killed before
        # registration completes, the child continues holding the exact same flock until registry commit!
        lock_fd = companion.current_lifecycle_lock_fd(cdir_abs, scope_override)
        info = _spawn_companion_process(
            cdir_abs,
            bind_port=port,
            scope_override=scope_override,
            timeout_s=timeout_s,
            hold_lock_fd=lock_fd,
        )
        if info is None and not explicit_port and port != 0:
            info = _spawn_companion_process(
                cdir_abs,
                bind_port=0,
                scope_override=scope_override,
                timeout_s=timeout_s,
                hold_lock_fd=lock_fd,
            )
        if info is None:
            raise RuntimeError(f"暗房网页监视器未能在 127.0.0.1:{port} 启动（端口可能被占用）")
        return info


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
                stop_cmd = _format_cli_cmd(
                    cdir_abs,
                    custom_cache_dir,
                    "web",
                    demo=(scope_override == "demo" or bool(demo_flag.strip())),
                    extra_args=("--stop",),
                )
                err = CompanionPortConflictError(
                    running_port=int(insp["port"]),
                    requested_port=int(port),
                    running_pid=int(insp["pid"]),
                    stop_command=stop_cmd,
                )
                print(f"[vagaa-hud] {err}", file=sys.stderr)
                return 1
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
    p_inst.add_argument("--client", default="auto", choices=("auto", "claude", "sema", "both"))
    p_inst.add_argument("--apply", action="store_true", help="Actually write settings.json (with .bak backup)")

    p_uninst = sub.add_parser("uninstall", help="Remove vagaa-hud-line from CC / Sema settings.json")
    p_uninst.add_argument("--client", default="auto", choices=("auto", "claude", "sema", "both"))
    p_uninst.add_argument("--apply", action="store_true")

    p_sync = sub.add_parser("sync", help="Poll media-mcp once or run syncd (reads token from --token-file or stdin)")
    p_sync.add_argument("--url", default=os.environ.get("MEDIA_MCP_URL", ""))
    p_sync.add_argument("--token-file", default="")
    p_sync.add_argument("--once", action="store_true")
    p_sync.add_argument("--parent-pid", type=int, default=None)

    args = parser.parse_args(argv)
    cdir = Path(args.cache_dir).expanduser() if args.cache_dir else model.default_cache_dir()

    # Hard-block any cache dir overlapping user PATH bin dirs BEFORE any directory creation / chmod / write;
    # run trampoline foreign-command validation ONLY on commands that write cache trampolines (`install --apply`)
    # so unrelated trampoline issues NEVER block `web/desktop --stop|--status`, `show`, or `doctor`!
    if args.cmd in ("off", "mini", "ribbon", "drawer", "auto", "theme", "demo", "wake", "desktop", "web", "install", "uninstall", "sync"):
        want_json = (args.cmd in ("install", "uninstall")) or bool(getattr(args, "json", False))
        is_root_only_guard = (args.cmd == "uninstall") or (
            args.cmd in ("desktop", "web") and (
                bool(getattr(args, "stop", False)) or bool(getattr(args, "status", False))
            )
        )
        try:
            if is_root_only_guard:
                _validate_cache_dir_root_safe(cdir)
            else:
                _validate_cache_dir_no_path_overlap(cdir)
        except ValueError as exc:
            if want_json:
                print(json.dumps({"ok": False, "error": "cache_dir_path_overlap", "message": str(exc)}, ensure_ascii=False, indent=2))
            else:
                print(f"[vagaa-hud] {exc}", file=sys.stderr)
            return 2
        if args.cmd == "install" and bool(getattr(args, "apply", False)):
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
        if use_demo and snap is None:
            snap = model.demo_snapshot()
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
                    custom_cache_dir=args.cache_dir,
                )
            except CompanionPortConflictError as exc:
                if args.json:
                    print(json.dumps(exc.to_json_payload(), ensure_ascii=False, indent=2))
                else:
                    print(f"[vagaa-hud] {exc}", file=sys.stderr)
                return 1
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
        clients, skip_missing = _resolve_install_clients(args.client)
        try:
            rep = install_statusline(clients=clients, apply=args.apply, cache_dir=cdir, skip_missing_clients=skip_missing)
        except SettingsWriteError as exc:
            print(f"[vagaa-hud install] {exc}", file=sys.stderr)
            return 1
        except (ValueError, OSError) as exc:
            print(f"[vagaa-hud install] 安装失败：{exc}", file=sys.stderr)
            return 1
        lbs = rep[0].get("local_bin_status") if rep else inspect_local_bin_trampoline(cache_dir=cdir)
        print(json.dumps({"dry_run": not args.apply, "local_bin_status": lbs, "results": rep}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "uninstall":
        clients, _ = _resolve_install_clients(args.client)
        try:
            rep = uninstall_statusline(clients=clients, apply=args.apply, cache_dir=cdir)
        except SettingsWriteError as exc:
            print(f"[vagaa-hud uninstall] {exc}", file=sys.stderr)
            return 1
        except (ValueError, OSError) as exc:
            print(f"[vagaa-hud uninstall] 卸载失败：{exc}", file=sys.stderr)
            return 1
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
