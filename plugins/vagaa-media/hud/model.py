"""Pure state projection, strict allowlist, explicit progress math, and per-scope atomic cache I/O.

Structural invariants:
- Per-scope directory isolation (`<cache>/scopes/<scope_id>/`): each gateway/account
  owns its own lock, snapshot, redaction watermark, and pre-rendered ANSI files.
- Redaction watermark (`redacted-floor.json`) persists max redacted timestamp per
  job_id independently of display/pagination caps.
- O_NOFOLLOW + fstat uid/type verification on every lock and file read.
- Zero external dependencies (Python 3 stdlib only); zero prompts/tokens on disk.
"""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import time
from typing import Any, Iterator
from urllib.parse import urlsplit

SCHEMA_VERSION = 1
DEFAULT_MODE = "ribbon"
DEFAULT_AUTO_REVEAL = False
VALID_MODES = ("off", "mini", "ribbon", "drawer")
HEALTH_READY = "ready"
HEALTH_NO_CREDENTIALS = "no_credentials"
HEALTH_AUTH_FAILED = "auth_failed"
HEALTH_FORBIDDEN = "forbidden"
HEALTH_OFFLINE = "offline"
HEALTH_WAITING = "waiting"
HEALTH_ERROR_STATES = frozenset({
    HEALTH_NO_CREDENTIALS,
    HEALTH_AUTH_FAILED,
    HEALTH_FORBIDDEN,
    HEALTH_OFFLINE,
})
VALID_HEALTH_STATES = frozenset({
    HEALTH_READY,
    HEALTH_NO_CREDENTIALS,
    HEALTH_AUTH_FAILED,
    HEALTH_FORBIDDEN,
    HEALTH_OFFLINE,
    HEALTH_WAITING,
})

# Shared canonical hook tool sets (single source of truth for sync-media-skills.sh and tests)
ASSET_NOTIFY_HOOK_TOOLS: tuple[str, ...] = (
    "video_fetch",
    "image_fetch",
    "music_fetch",
    "storyboard_fetch",
    "director_fetch",
    "workflow_fetch",
    "tts",
)
HUD_PRE_HOOK_TOOLS: tuple[str, ...] = (
    "video_submit",
    "image_submit",
    "image_edit",
    "image_upscale",
    "video_upscale",
    "video_interpolate",
    "character_swap",
    "motion_animate",
    "music_submit",
    "storyboard_run",
    "director_run",
    "workflow_submit",
    "asset_upload",
    "asset_again",
    "job_wait",
    "jobs_list",
    "image_status",
    "video_status",
    "storyboard_status",
    "director_status",
    "workflow_status",
)
HUD_POST_HOOK_TOOLS: tuple[str, ...] = (
    "video_submit",
    "image_submit",
    "image_edit",
    "image_upscale",
    "video_upscale",
    "video_interpolate",
    "character_swap",
    "motion_animate",
    "music_submit",
    "storyboard_run",
    "director_run",
    "workflow_submit",
    "asset_upload",
    "asset_again",
    "job_wait",
    "jobs_list",
    "job_cancel",
    "image_status",
    "video_status",
    "storyboard_status",
    "director_status",
    "workflow_status",
    "video_fetch",
    "image_fetch",
    "music_fetch",
    "storyboard_fetch",
    "director_fetch",
    "workflow_fetch",
    "tts",
)
MODE_ALIASES = {
    "off": "off",
    "hide": "off",
    "none": "off",
    "mini": "mini",
    "micro": "mini",
    "pill": "mini",
    "whisper": "mini",
    "min": "mini",
    "ribbon": "ribbon",
    "bar": "ribbon",
    "drawer": "drawer",
    "open": "drawer",
    "inspector": "drawer",
    "full": "drawer",
}

ACTIVE_STATUSES = frozenset({"running", "queued", "queued_local"})
RUNNING_STATUSES = frozenset({"running"})
QUEUED_STATUSES = frozenset({"queued", "queued_local"})
DONE_STATUSES = frozenset({"completed", "done"})
FAILED_STATUSES = frozenset({"failed", "lost", "cancelled", "canceled", "error"})

MAX_ITEMS = 12
MAX_SHOTS = 8
MAX_SNAPSHOT_BYTES = 64 * 1024
MAX_FLOOR_ENTRIES = 512
STALE_AFTER_S = 15.0
EXPIRE_AFTER_S = 60.0
COMPLETED_STICKY_S = 300.0
UPLOAD_RECEIPT_TTL_S = 300.0

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)|\x1b[@-Z\\-_]")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_SPACE_RE = re.compile(r"\s+")
_SAFE_ID_RE = re.compile(r"^[A-Za-z0-9._:@/-]{1,80}\Z")
_SAFE_SCOPE_RE = re.compile(r"^[a-z0-9_-]{1,24}\Z")
_SENSITIVE_URL_RE = re.compile(r"https?://\S+", re.I)
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def default_cache_dir() -> Path:
    override = os.environ.get("VAGAA_HUD_CACHE_DIR", "").strip()
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CACHE_HOME", "").strip()
    if xdg:
        return Path(xdg).expanduser() / "vagaa-media"
    return Path.home() / ".cache" / "vagaa-media"


def validate_scope_id(scope: Any) -> str:
    if not isinstance(scope, str):
        return ""
    s = scope.strip().lower()
    return s if _SAFE_SCOPE_RE.match(s) else ""


def validate_gateway_origin(raw_origin: Any) -> str:
    """Validate a normalized non-secret http(s) gateway base URL WITHOUT stripping any path segment.

    Use this on persistence and read paths so legitimate reverse-proxy prefixes ending in `/mcp`
    (e.g. `https://gw.example/team/mcp` normalized from `.../team/mcp/mcp`) are preserved verbatim.
    """
    if not isinstance(raw_origin, str):
        return ""
    cleaned = raw_origin.strip()
    if not cleaned or _CTRL_RE.search(cleaned):
        return ""
    if "?" in cleaned or "#" in cleaned:
        return ""
    try:
        parts = urlsplit(cleaned)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return ""
    if "@" in parts.netloc or parts.username is not None or parts.password is not None:
        return ""
    if parts.query or parts.fragment:
        return ""
    host = (parts.hostname or "").strip().lower()
    if not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    if port is not None and (port <= 0 or port > 65535):
        return ""
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    netloc = f"{host_fmt}:{port}" if port is not None else host_fmt
    path = parts.path.rstrip("/")
    return f"{scheme}://{netloc}{path}"


def normalize_mcp_endpoint_to_gateway_origin(raw_url: Any) -> str:
    """Convert a raw MCP endpoint URL to its gateway base origin by stripping ONE trailing `/mcp` or `/mcp-compact`."""
    validated = validate_gateway_origin(raw_url)
    if not validated:
        return ""
    parts = urlsplit(validated)
    path = parts.path.rstrip("/")
    if path == "/mcp-compact" or path.endswith("/mcp-compact"):
        path = path[: -len("/mcp-compact")]
    elif path == "/mcp" or path.endswith("/mcp"):
        path = path[: -len("/mcp")]
    path = path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc}{path}"


def sanitize_gateway_base_url(raw_url: Any) -> str:
    """Backwards-compatible alias for `normalize_mcp_endpoint_to_gateway_origin` (raw MCP endpoint -> base origin)."""
    return normalize_mcp_endpoint_to_gateway_origin(raw_url)


def save_scope_gateway_origin(cache_dir: Path | None, scope: str, gateway_origin: str) -> str:
    """Persist validated non-sensitive `gateway_origin` bound to `scope` (NEVER strips `/mcp` again)."""
    sc = validate_scope_id(scope)
    origin = validate_gateway_origin(gateway_origin)
    if not sc or sc == "demo" or not origin:
        return ""
    sdir = scope_dir(cache_dir, sc, create=True)
    meta_path = sdir / "scope-meta.json"
    existing_raw = read_regular_file(meta_path, max_bytes=4096)
    if existing_raw:
        try:
            existing_doc = json.loads(existing_raw)
            if isinstance(existing_doc, dict) and existing_doc.get("scope") == sc and existing_doc.get("gateway_origin") == origin:
                return origin
        except ValueError:
            pass
    doc = {"schema_version": SCHEMA_VERSION, "scope": sc, "gateway_origin": origin}
    atomic_write_text(meta_path, json.dumps(doc, ensure_ascii=False, separators=(",", ":")) + "\n", mode=0o600)
    return origin


def load_scope_gateway_origin(cache_dir: Path | None, scope: str) -> str:
    """Read validated non-sensitive `gateway_origin` bound to `scope` (preserves full proxy prefix)."""
    sc = validate_scope_id(scope)
    if not sc or sc == "demo":
        return ""
    sdir = scope_dir(cache_dir, sc, create=False)
    raw = read_regular_file(sdir / "scope-meta.json", max_bytes=4096)
    if not raw:
        return ""
    try:
        doc = json.loads(raw)
    except ValueError:
        return ""
    if not isinstance(doc, dict) or doc.get("scope") != sc:
        return ""
    return validate_gateway_origin(doc.get("gateway_origin"))


def compute_scope_id(url: str, token: str = "") -> str:
    """Compute a non-secret 12-hex scope identifier isolating scheme+host+port+path and token."""
    endpoint = ""
    try:
        p = urlsplit(url.strip())
        if p.scheme and p.hostname:
            port = p.port or (443 if p.scheme.lower() == "https" else 80)
            norm_path = p.path.rstrip("/") or "/"
            endpoint = f"{p.scheme.lower()}://{p.hostname.lower()}:{port}{norm_path}"
    except ValueError:
        endpoint = ""
    if not endpoint:
        return ""
    tok_digest = hashlib.sha256(token.encode("utf-8")).hexdigest()[:16] if token else "anon"
    return hashlib.sha256(f"{endpoint}|{tok_digest}".encode("utf-8")).hexdigest()[:12]


def ensure_secure_dir(path: Path) -> Path:
    """Create directory with 0700 permissions; refuse symlinks and foreign-owned dirs."""
    resolved = path.expanduser()
    if resolved.is_symlink():
        raise ValueError(f"Refusing symlink cache path: {resolved}")
    if resolved.parent.exists() and resolved.parent.is_symlink():
        pst = os.lstat(resolved.parent)
        if pst.st_uid != os.getuid():
            raise ValueError(f"Refusing foreign symlink parent: {resolved.parent}")
    resolved.mkdir(parents=True, exist_ok=True, mode=0o700)
    st = os.lstat(resolved)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        raise ValueError(f"Cache path is not a directory: {resolved}")
    if st.st_uid != os.getuid():
        raise ValueError(f"Cache directory not owned by current user: {resolved}")
    os.chmod(resolved, 0o700)
    return resolved


def scope_dir(cache_dir: Path | None, scope: str, *, create: bool = True) -> Path:
    """Return isolated `<cache>/scopes/<scope>` directory (strictly validated scope name)."""
    sc = validate_scope_id(scope)
    if not sc:
        raise ValueError(f"Invalid scope id: {scope!r}")
    root = ensure_secure_dir(cache_dir or default_cache_dir()) if create else (cache_dir or default_cache_dir())
    scopes_root = root / "scopes"
    if create:
        ensure_secure_dir(scopes_root)
        return ensure_secure_dir(scopes_root / sc)
    return scopes_root / sc


def open_lock_fd(path: Path) -> int:
    """Open a lock file with O_NOFOLLOW and verify regular file ownership via fstat."""
    ensure_secure_dir(path.parent)
    fd = os.open(path, os.O_RDWR | os.O_CREAT | _O_NOFOLLOW, 0o600)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            raise ValueError(f"Unsafe lock file: {path}")
        os.fchmod(fd, 0o600)
        return fd
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def publish_lock(target_dir: Path | None = None) -> Iterator[Path]:
    """Serialize snapshot/artifact read-merge-write within `target_dir`."""
    cdir = ensure_secure_dir(target_dir or default_cache_dir())
    fd = open_lock_fd(cdir / "publish.lock")
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield cdir
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(fd)


def atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """Write regular file atomically via same-dir temp file + fsync + os.replace."""
    parent = ensure_secure_dir(path.parent)
    try:
        st = os.lstat(path)
        if stat.S_ISLNK(st.st_mode):
            raise ValueError(f"Refusing to overwrite symlink: {path}")
    except FileNotFoundError:
        pass
    tmp = parent / f".{path.name}.tmp.{os.getpid()}.{time.monotonic_ns()}"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | _O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_regular_file(path: Path, max_bytes: int = MAX_SNAPSHOT_BYTES) -> str | None:
    """Read a regular non-symlink file owned by current user using O_NOFOLLOW + fstat."""
    try:
        fd = os.open(path, os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid():
            return None
        if st.st_size > max_bytes:
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            data = fh.read(max_bytes + 1)
    except (OSError, UnicodeDecodeError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    if len(data.encode("utf-8")) > max_bytes:
        return None
    return data


def sanitize_text(val: Any, max_len: int = 48) -> str:
    if not isinstance(val, str):
        return ""
    s = _ANSI_RE.sub("", val)
    s = _CTRL_RE.sub(" ", s)
    s = _SPACE_RE.sub(" ", s).strip()
    if len(s) > max_len:
        s = s[: max(1, max_len - 1)].rstrip() + "…"
    return s


def sanitize_error(val: Any, max_len: int = 60) -> str:
    s = sanitize_text(val, max_len=max_len * 2)
    if not s:
        return ""
    s = _SENSITIVE_URL_RE.sub("<url>", s)
    if len(s) > max_len:
        s = s[: max_len - 1].rstrip() + "…"
    return s


def sanitize_id(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    s = val.strip()
    if not s or not _SAFE_ID_RE.match(s):
        return ""
    return s


def short_id(raw_id: str, service: str = "") -> str:
    s = sanitize_id(raw_id)
    if not s:
        return "—"
    prefix_map = {
        "video": "V",
        "image": "I",
        "music": "M",
        "storyboard": "SB",
        "director": "D",
        "workflow": "W",
        "tts": "T",
        "shot": "S",
    }
    pfx = prefix_map.get(service, "")
    tail = s.split("-")[-1] if "-" in s else s
    if len(tail) <= 4 and tail.isalnum():
        return f"{pfx}{tail}" if pfx and not tail.upper().startswith(pfx) else tail.upper()
    if len(s) <= 8:
        return s
    return f"{pfx}{tail[-4:]}" if pfx else s[-6:]


def normalize_progress(
    value: Any,
    *,
    unit: str = "fraction",
    total: Any = None,
) -> int | None:
    """Explicitly convert progress to integer [0..100] or None (indeterminate)."""
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0.0:
        return None

    if unit == "fraction":
        pct = num * 100.0
    elif unit == "percent":
        pct = num
    elif unit == "ratio":
        if total is None or isinstance(total, bool):
            return None
        try:
            den = float(total)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(den) or den <= 0.0:
            return None
        pct = (num / den) * 100.0
    else:
        return None

    if not math.isfinite(pct):
        return None
    return max(0, min(100, int(round(pct))))


def normalize_eta(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        num = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(num) or num < 0.0 or num > 86400.0:
        return None
    return int(round(num))


def normalize_status(raw: Any) -> str:
    if not isinstance(raw, str):
        return "unknown"
    s = raw.strip().lower()
    if s in ("running", "in_progress", "processing"):
        return "running"
    if s == "queued_local":
        return "queued_local"
    if s in ("queued", "pending", "submitted"):
        return "queued"
    if s in ("completed", "done", "succeeded", "ok"):
        return "completed"
    if s in ("failed", "error"):
        return "failed"
    if s in ("lost",):
        return "lost"
    if s in ("cancelled", "canceled"):
        return "cancelled"
    return "unknown"


def normalize_private(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, int):
        return raw != 0
    if isinstance(raw, str):
        return raw.strip().lower() in ("1", "true", "yes", "private", "local", "strict")
    return False


def _positive_finite_ts(val: Any) -> float | None:
    if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)) and float(val) > 0.0:
        return round(float(val), 3)
    return None


def _earliest_observed_ts(*vals: Any) -> float | None:
    cands = [v for v in (_positive_finite_ts(x) for x in vals) if v is not None]
    return min(cands) if cands else None


def redacted_row(
    jid: str,
    service: str,
    status: str,
    updated_ts: float,
    *,
    observed_at: float | None = None,
) -> dict[str, Any]:
    row: dict[str, Any] = {
        "id": jid,
        "short_id": short_id(jid, service),
        "service": service,
        "preset": "",
        "status": status,
        "progress": None,
        "eta_s": None,
        "private": True,
        "redacted": True,
        "node": "",
        "asset_id": "",
        "has_artifact": False,
        "error_short": "",
        "updated_at": updated_ts,
        "shots": [],
    }
    obs_clean = _positive_finite_ts(observed_at)
    if obs_clean is not None:
        row["observed_at"] = obs_clean
    return row


def _infer_service_from_id(jid: str) -> str:
    if jid.startswith(("run-", "storyboard-", "sb-")):
        return "storyboard"
    if jid.startswith(("director-", "dir-")):
        return "director"
    if jid.startswith(("workflow-", "wf-", "chain-")):
        return "workflow"
    if jid.startswith(("image-", "img-")):
        return "image"
    if jid.startswith(("video-", "vid-")):
        return "video"
    if jid.startswith(("music-", "mus-")):
        return "music"
    if jid.startswith("shot-"):
        return "shot"
    if jid.startswith("tts-"):
        return "tts"
    return "media"


def project_job_row(raw: dict[str, Any], *, progress_unit: str = "fraction") -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    jid = sanitize_id(raw.get("job_id") or raw.get("run_id") or raw.get("id"))
    if not jid:
        return None

    redacted = raw.get("redacted") is True
    service = sanitize_text(raw.get("service") or _infer_service_from_id(jid), 16).lower() or "media"
    status = normalize_status(raw.get("status") or raw.get("state"))
    is_private = normalize_private(raw.get("private")) or redacted

    try:
        updated_ts = float(raw.get("updated_at") or raw.get("created_at") or 0.0)
        if not math.isfinite(updated_ts):
            updated_ts = 0.0
    except (TypeError, ValueError):
        updated_ts = 0.0

    observed_ts = 0.0
    try:
        raw_obs = raw.get("observed_at")
        if isinstance(raw_obs, (int, float)) and not isinstance(raw_obs, bool) and math.isfinite(float(raw_obs)) and float(raw_obs) > 0:
            observed_ts = float(raw_obs)
    except (TypeError, ValueError):
        observed_ts = 0.0

    if redacted:
        return redacted_row(jid, service, status, updated_ts)

    raw_prog = raw.get("progress")
    shots_done = None
    shots_total = None
    eta_s = normalize_eta(raw.get("eta_s"))
    if isinstance(raw_prog, dict):
        shots_done = raw_prog.get("done")
        shots_total = raw_prog.get("total")
        progress = normalize_progress(shots_done, unit="ratio", total=shots_total)
        if eta_s is None:
            eta_s = normalize_eta(raw_prog.get("eta_s"))
    else:
        progress = normalize_progress(raw_prog, unit=progress_unit)

    node = sanitize_text(raw.get("node") or raw.get("backend") or "", 20)
    if "://" in node:
        node = ""
    preset = sanitize_text(raw.get("preset") or "", 24)
    asset_id = sanitize_id(raw.get("asset_id"))
    has_artifact = bool(raw.get("has_artifact") or asset_id or raw.get("minio_key"))
    error_short = sanitize_error(raw.get("error")) if status in FAILED_STATUSES else ""

    shots: list[dict[str, Any]] = []
    if isinstance(raw.get("shots"), list):
        sorted_shots = sorted(
            [s for s in raw["shots"] if isinstance(s, dict)],
            key=lambda x: int(x.get("idx", 0)) if isinstance(x.get("idx"), int) and not isinstance(x.get("idx"), bool) else 0,
        )
        for s in sorted_shots[:MAX_SHOTS]:
            rv = s.get("review_overall")
            rv_num = round(float(rv), 1) if isinstance(rv, (int, float)) and not isinstance(rv, bool) and math.isfinite(float(rv)) else None
            ss = s.get("seam_ssim")
            ss_num = round(float(ss), 3) if isinstance(ss, (int, float)) and not isinstance(ss, bool) and math.isfinite(float(ss)) else None
            idx_v = s.get("idx")
            idx_int = int(idx_v) if isinstance(idx_v, int) and not isinstance(idx_v, bool) else len(shots) + 1
            shots.append(
                {
                    "idx": idx_int,
                    "status": normalize_status(s.get("status")),
                    "job_id": sanitize_id(s.get("job_id")),
                    "review_overall": rv_num,
                    "seam_ssim": ss_num,
                    "has_artifact": bool(s.get("has_artifact")),
                }
            )

    item: dict[str, Any] = {
        "id": jid,
        "short_id": short_id(jid, service),
        "service": service,
        "preset": preset,
        "status": status,
        "progress": progress,
        "eta_s": eta_s,
        "private": is_private,
        "redacted": False,
        "node": node,
        "asset_id": asset_id,
        "has_artifact": has_artifact,
        "error_short": error_short,
        "updated_at": updated_ts,
        "shots": shots,
    }
    if observed_ts > 0.0:
        item["observed_at"] = round(observed_ts, 3)
    if (
        isinstance(shots_done, int)
        and not isinstance(shots_done, bool)
        and isinstance(shots_total, int)
        and not isinstance(shots_total, bool)
        and shots_total > 0
    ):
        item["shots_done"] = shots_done
        item["shots_total"] = shots_total
    return item


MAX_TRACKED_ACTIVE = 256
MAX_OBSERVED_TERMINAL_ENTRIES = 512


def load_observed_terminal(sdir: Path) -> dict[str, float]:
    """Read per-scope persisted first-observed timestamps `{job_id: observed_at}` for timestamp-less terminal jobs."""
    raw = read_regular_file(sdir / "observed-terminal.json", max_bytes=256 * 1024)
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(doc, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in doc.items():
        sk = sanitize_id(k)
        if sk and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) > 0:
            out[sk] = round(float(v), 3)
    return out


def save_observed_terminal(sdir: Path, observed: dict[str, float]) -> None:
    """Persist per-scope first-observed terminal timestamps (0600, atomic, bounded)."""
    items = [
        (sanitize_id(k), round(float(v), 3))
        for k, v in observed.items()
        if sanitize_id(k) and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)) and float(v) > 0
    ]
    if len(items) > MAX_OBSERVED_TERMINAL_ENTRIES:
        items.sort(key=lambda kv: kv[1], reverse=True)
        items = items[:MAX_OBSERVED_TERMINAL_ENTRIES]
    clean = {k: v for k, v in items}
    atomic_write_text(
        sdir / "observed-terminal.json",
        json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n",
        mode=0o600,
    )


def apply_observed_terminal(
    rows: list[dict[str, Any]],
    observed: dict[str, float],
    *,
    now: float,
) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Bind immutable first-observed `observed_at` onto timestamp-less terminal rows across window evictions."""
    updated_obs = dict(observed)
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        rid = item.get("id")
        st = item.get("status")
        if rid and (st in DONE_STATUSES or st in FAILED_STATUSES):
            upd = float(item.get("updated_at") or 0.0)
            if rid in updated_obs:
                persisted = updated_obs[rid]
                if upd <= 0.0:
                    item["observed_at"] = persisted
            elif upd <= 0.0:
                raw_obs = float(item.get("observed_at") or 0.0)
                first_obs = round(raw_obs if raw_obs > 0.0 else float(now), 3)
                updated_obs[rid] = first_obs
                item["observed_at"] = first_obs
        out.append(item)
    return (out, updated_obs)


def load_tracked_active(sdir: Path) -> dict[str, dict[str, Any]]:
    """Load per-scope unconfirmed active job tracking set (decoupled from MAX_ITEMS display cap)."""
    raw = read_regular_file(sdir / "tracked-active.json", max_bytes=256 * 1024)
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(doc, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    for k, v in doc.items():
        sk = sanitize_id(k)
        if not sk or not isinstance(v, dict):
            continue
        item = dict(v)
        item["id"] = sk
        if item.get("status") not in ACTIVE_STATUSES:
            continue
        out[sk] = item
    return out


def save_tracked_active(sdir: Path, tracked: dict[str, dict[str, Any]]) -> None:
    """Persist per-scope unconfirmed active job tracking set (0600, atomic)."""
    clean: dict[str, dict[str, Any]] = {}
    items = [
        (sanitize_id(k), v)
        for k, v in tracked.items()
        if isinstance(v, dict) and sanitize_id(k) and v.get("status") in ACTIVE_STATUSES
    ]
    if len(items) > MAX_TRACKED_ACTIVE:
        items.sort(key=lambda kv: float(kv[1].get("updated_at") or kv[1].get("observed_at") or 0.0), reverse=True)
        items = items[:MAX_TRACKED_ACTIVE]
    for sk, v in items:
        clean[sk] = v
    atomic_write_text(
        sdir / "tracked-active.json",
        json.dumps(clean, ensure_ascii=False, separators=(",", ":")) + "\n",
        mode=0o600,
    )


def load_redacted_floor(sdir: Path) -> dict[str, float]:
    """Read per-scope monotonic redaction timestamp watermarks `{job_id: max_ts}`."""
    raw = read_regular_file(sdir / "redacted-floor.json", max_bytes=1024 * 1024)
    if not raw:
        return {}
    try:
        doc = json.loads(raw)
    except ValueError:
        return {}
    if not isinstance(doc, dict):
        return {}
    out: dict[str, float] = {}
    for k, v in doc.items():
        sk = sanitize_id(k)
        if sk and isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v)):
            out[sk] = float(v)
    return out


def save_redacted_floor(sdir: Path, floor: dict[str, float]) -> None:
    """Persist redaction watermarks without silently evicting active protections."""
    atomic_write_text(
        sdir / "redacted-floor.json",
        json.dumps(floor, ensure_ascii=False, separators=(",", ":")) + "\n",
        mode=0o600,
    )


def apply_redacted_floor(rows: list[dict[str, Any]], floor: dict[str, float]) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """Update monotonic redaction watermarks and strip any non-redacted row <= watermark."""
    updated_floor = dict(floor)
    for r in rows:
        rid = r.get("id")
        if rid and r.get("redacted") is True:
            ts = float(r.get("updated_at") or 0.0)
            prev_ts = updated_floor.get(rid, -1.0)
            updated_floor[rid] = max(prev_ts, ts)

    out: list[dict[str, Any]] = []
    for r in rows:
        rid = r.get("id")
        if not rid:
            continue
        if rid in updated_floor:
            ts = float(r.get("updated_at") or 0.0)
            wm = updated_floor[rid]
            if r.get("redacted") is True or ts <= wm:
                out.append(
                    redacted_row(
                        rid,
                        r.get("service", "media"),
                        r.get("status", "unknown"),
                        max(ts, wm),
                        observed_at=_positive_finite_ts(r.get("observed_at")),
                    )
                )
                continue
        out.append(r)
    return (out, updated_floor)


def project_upload_receipt(raw: dict[str, Any], *, now: float | None = None) -> dict[str, Any] | None:
    """Project a sanitized, secret-free short-lived asset_upload receipt (no job_id required)."""
    if not isinstance(raw, dict):
        return None
    asset_id = sanitize_id(raw.get("asset_id"))
    if not asset_id:
        return None
    ts = time.time() if now is None else float(now)
    raw_ts = raw.get("updated_at")
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and math.isfinite(float(raw_ts)) and float(raw_ts) > 0:
        ts = float(raw_ts)
    fname_raw = raw.get("filename") or ""
    fname = sanitize_text(os.path.basename(str(fname_raw)), 32) if isinstance(fname_raw, str) and fname_raw.strip() else ""
    mime = sanitize_text(raw.get("mime") or "", 32)
    w = raw.get("width")
    h = raw.get("height")
    sz = raw.get("size_bytes")
    return {
        "kind": "asset_upload",
        "asset_id": asset_id,
        "filename": fname,
        "mime": mime,
        "width": int(w) if isinstance(w, int) and not isinstance(w, bool) and w > 0 else None,
        "height": int(h) if isinstance(h, int) and not isinstance(h, bool) and h > 0 else None,
        "size_bytes": int(sz) if isinstance(sz, int) and not isinstance(sz, bool) and sz >= 0 else None,
        "private": normalize_private(raw.get("private")),
        "deduplicated": bool(raw.get("deduplicated", False)),
        "updated_at": round(ts, 3),
    }


def build_snapshot(
    rows: list[dict[str, Any]],
    *,
    source: str = "poll",
    scope: str = "",
    gateway_origin: str = "",
    generation: int = 1,
    seq: int = 1,
    now: float | None = None,
    last_sync_at: float | None = None,
    stale_after_s: float = STALE_AFTER_S,
    expire_after_s: float = EXPIRE_AFTER_S,
    gateway_ok: bool = True,
    health: str = HEALTH_READY,
    receipt: dict[str, Any] | None = None,
    redacted_floor: dict[str, float] | None = None,
    observed_terminal: dict[str, float] | None = None,
) -> dict[str, Any]:
    """Deduplicate, enforce monotonic redaction watermarks & terminal stickiness, sort & count."""
    ts = time.time() if now is None else float(now)
    enforced_rows, _ = apply_redacted_floor(rows, redacted_floor or {})

    owned_shot_jobs: set[str] = set()
    for r in enforced_rows:
        for sh in r.get("shots") or []:
            sj = sh.get("job_id")
            if sj:
                owned_shot_jobs.add(sj)

    by_id: dict[str, dict[str, Any]] = {}
    for r in enforced_rows:
        rid = r.get("id")
        if not rid:
            continue
        if rid in owned_shot_jobs and not (r.get("shots")):
            continue
        prev = by_id.get(rid)
        if prev is None:
            by_id[rid] = dict(r)
        else:
            if r.get("redacted") is True:
                kept_obs = _earliest_observed_ts(prev.get("observed_at"), r.get("observed_at"))
                by_id[rid] = redacted_row(
                    rid,
                    r.get("service", prev.get("service", "media")),
                    r.get("status", prev.get("status", "unknown")),
                    max(float(prev.get("updated_at") or 0.0), float(r.get("updated_at") or 0.0)),
                    observed_at=kept_obs,
                )
                continue
            if prev.get("redacted") is True:
                if float(r.get("updated_at") or 0.0) > float(prev.get("updated_at") or 0.0):
                    nxt = dict(r)
                    kept_obs = _earliest_observed_ts(prev.get("observed_at"), r.get("observed_at"))
                    if kept_obs is not None:
                        nxt["observed_at"] = kept_obs
                    by_id[rid] = nxt
                else:
                    kept_obs = _earliest_observed_ts(prev.get("observed_at"), r.get("observed_at"))
                    if kept_obs is not None:
                        prev["observed_at"] = kept_obs
                continue
            prev_term = prev["status"] in DONE_STATUSES or prev["status"] in FAILED_STATUSES
            cur_term = r["status"] in DONE_STATUSES or r["status"] in FAILED_STATUSES
            if prev_term and not cur_term:
                continue
            if cur_term or float(r.get("updated_at") or 0.0) >= float(prev.get("updated_at") or 0.0):
                merged = dict(prev)
                merged.update({k: v for k, v in r.items() if v not in ("", None, []) or k in ("status", "private", "redacted")})
                if r.get("shots"):
                    merged["shots"] = r["shots"]
                kept_obs = _earliest_observed_ts(prev.get("observed_at"), r.get("observed_at"))
                if kept_obs is not None:
                    merged["observed_at"] = kept_obs
                by_id[rid] = merged

    # M4: Bind immutable first-observed `observed_at` AFTER final redaction & deduplication so
    # repeated timestamp-less redacted/failed jobs NEVER lose `observed_at` or refresh stickiness!
    obs_lookup = observed_terminal or {}
    for rid, item in by_id.items():
        if item.get("status") in (DONE_STATUSES | FAILED_STATUSES):
            upd = float(item.get("updated_at") or 0.0)
            persisted = _positive_finite_ts(obs_lookup.get(rid))
            existing = _positive_finite_ts(item.get("observed_at"))
            if upd <= 0.0:
                if persisted is not None:
                    item["observed_at"] = persisted
                elif existing is not None:
                    item["observed_at"] = existing
                else:
                    item["observed_at"] = round(ts, 3)
            elif existing is None:
                item["observed_at"] = round(upd, 3)

    counts = {"running": 0, "queued": 0, "completed": 0, "failed": 0}
    for r in by_id.values():
        st = r["status"]
        if st in RUNNING_STATUSES:
            counts["running"] += 1
        elif st in QUEUED_STATUSES:
            counts["queued"] += 1
        elif st in DONE_STATUSES:
            counts["completed"] += 1
        elif st in FAILED_STATUSES:
            counts["failed"] += 1

    def sort_key(r: dict[str, Any]) -> tuple[int, float]:
        st = r["status"]
        if st in FAILED_STATUSES:
            bucket = 0
        elif st in RUNNING_STATUSES:
            bucket = 1
        elif st in QUEUED_STATUSES:
            bucket = 2
        elif st in DONE_STATUSES:
            bucket = 3
        else:
            bucket = 4
        return (bucket, -float(r.get("updated_at") or r.get("observed_at") or 0.0))

    ordered = sorted(by_id.values(), key=sort_key)
    omitted = max(0, len(ordered) - MAX_ITEMS)

    health_val = health if health in VALID_HEALTH_STATES else (HEALTH_READY if gateway_ok else HEALTH_OFFLINE)
    clean_receipt: dict[str, Any] | None = None
    if isinstance(receipt, dict):
        proj_r = project_upload_receipt(receipt, now=ts)
        if proj_r is not None and (ts - float(proj_r.get("updated_at") or 0.0)) <= UPLOAD_RECEIPT_TTL_S:
            clean_receipt = proj_r

    if last_sync_at is not None and isinstance(last_sync_at, (int, float)) and math.isfinite(float(last_sync_at)) and float(last_sync_at) > 0:
        sync_ts = float(last_sync_at)
    else:
        sync_ts = ts

    # Persist exact event timestamp and absolute expiration deadlines so mode-switch rerenders NEVER extend lifetimes!
    event_ts = ts
    if health_val not in HEALTH_ERROR_STATES and counts["running"] == 0 and counts["queued"] == 0:
        cand_ts = 0.0
        if clean_receipt is not None:
            cand_ts = max(cand_ts, float(clean_receipt.get("updated_at") or 0.0))
        if ordered:
            top = ordered[0]
            if top.get("status") in (DONE_STATUSES | FAILED_STATUSES):
                cand_ts = max(cand_ts, float(top.get("updated_at") or top.get("observed_at") or 0.0))
        if cand_ts > 0.0:
            event_ts = cand_ts

    active_stale_at = round(sync_ts + stale_after_s, 3)
    active_expire_at = round(sync_ts + expire_after_s, 3)
    sticky_expire_at = round(event_ts + COMPLETED_STICKY_S, 3)

    norm_scope = validate_scope_id(scope)
    norm_origin = validate_gateway_origin(gateway_origin) if norm_scope != "demo" else ""
    snap_doc: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "scope": norm_scope,
        "generation": int(generation),
        "seq": int(seq),
        "source": sanitize_text(source, 24) or "poll",
        "gateway_ok": bool(gateway_ok),
        "health": health_val,
        "updated_at": round(ts, 3),
        "last_sync_at": round(sync_ts, 3),
        "event_at": round(event_ts, 3),
        "stale_at": active_stale_at,
        "expires_at": active_expire_at,
        "active_stale_at": active_stale_at,
        "active_expire_at": active_expire_at,
        "sticky_expire_at": sticky_expire_at,
        "counts": counts,
        "omitted": omitted,
        "items": ordered[:MAX_ITEMS],
    }
    if norm_origin:
        snap_doc["gateway_origin"] = norm_origin
    if clean_receipt is not None:
        snap_doc["upload_receipt"] = clean_receipt
        snap_doc["receipt"] = clean_receipt
    return snap_doc


def _mode_file_path(cache_dir: Path | None, *, scope: str | None = None, create: bool = False) -> Path:
    cdir = cache_dir or default_cache_dir()
    if scope is not None:
        sc = validate_scope_id(scope)
        if not sc:
            raise ValueError(f"Invalid scope id for mode config: {scope!r}")
        return scope_dir(cdir, sc, create=create) / "hud-mode.env"
    return cdir / "hud-mode.env"


def load_mode(cache_dir: Path | None = None, *, scope: str | None = None) -> dict[str, Any]:
    raw = read_regular_file(_mode_file_path(cache_dir, scope=scope, create=False), max_bytes=1024)
    mode = DEFAULT_MODE
    auto_reveal = DEFAULT_AUTO_REVEAL
    theme = "dark"
    if raw:
        for line in raw.splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip()
            v = v.strip().strip("'\"")
            if k == "HUD_MODE" and v in VALID_MODES:
                mode = v
            elif k == "HUD_AUTO_REVEAL":
                auto_reveal = v not in ("0", "false", "False", "off")
            elif k == "HUD_THEME" and v in ("dark", "light"):
                theme = v
    return {"mode": mode, "auto_reveal": auto_reveal, "theme": theme}


def save_mode(
    *,
    mode: str | None = None,
    auto_reveal: bool | None = None,
    theme: str | None = None,
    cache_dir: Path | None = None,
    scope: str | None = None,
) -> dict[str, Any]:
    cur = load_mode(cache_dir, scope=scope)
    if mode is not None:
        m = MODE_ALIASES.get(mode.strip().lower())
        if m is None:
            raise ValueError(f"Unsupported HUD mode: {mode!r} (expected: {', '.join(VALID_MODES)})")
        cur["mode"] = m
    if auto_reveal is not None:
        cur["auto_reveal"] = bool(auto_reveal)
    if theme is not None:
        t = theme.strip().lower()
        if t not in ("dark", "light"):
            raise ValueError(f"Unsupported theme: {theme!r}")
        cur["theme"] = t

    content = (
        f"HUD_MODE={cur['mode']}\n"
        f"HUD_AUTO_REVEAL={'1' if cur['auto_reveal'] else '0'}\n"
        f"HUD_THEME={cur['theme']}\n"
    )
    atomic_write_text(_mode_file_path(cache_dir, scope=scope, create=True), content, mode=0o600)
    return cur


def load_active_scope_id(cache_dir: Path | None = None) -> str:
    cdir = cache_dir or default_cache_dir()
    raw = read_regular_file(cdir / "active-scope", max_bytes=64)
    return validate_scope_id(raw) if raw else ""


def set_active_scope(
    cache_dir: Path | None,
    scope: str,
    *,
    activate: bool = True,
) -> tuple[str, bool]:
    """Atomically update `<cache>/active-scope` under the unified root `publish.lock`.

    - ``activate=True`` (foreground): unconditionally sets ``active-scope`` to ``scope``.
    - ``activate=False`` (background self-wake): conditionally sets ``active-scope`` ONLY
      when currently empty or already equal to ``scope``; never hijacks another scope.

    Returns ``(effective_active_scope, claimed_by_caller)``.
    """
    sc = validate_scope_id(scope)
    if not sc:
        raise ValueError(f"Invalid scope id: {scope!r}")
    cdir = ensure_secure_dir(cache_dir or default_cache_dir())
    with publish_lock(cdir):
        cur = load_active_scope_id(cdir)
        if not activate and cur and cur != sc:
            return (cur, False)
        scope_dir(cdir, sc, create=True)
        if cur != sc:
            atomic_write_text(cdir / "active-scope", f"{sc}\n", mode=0o600)
        return (sc, True)


def set_active_scope_id(scope: str, *, cache_dir: Path | None = None) -> str:
    eff, _ = set_active_scope(cache_dir, scope, activate=True)
    return eff


def load_snapshot(cache_dir: Path | None = None, *, scope: str | None = None) -> dict[str, Any] | None:
    cdir = cache_dir or default_cache_dir()
    sc = validate_scope_id(scope) if scope is not None else load_active_scope_id(cdir)
    if not sc:
        return None
    sdir = scope_dir(cdir, sc, create=False)
    raw = read_regular_file(sdir / "hud-snapshot.json", max_bytes=MAX_SNAPSHOT_BYTES)
    if not raw:
        return None
    try:
        doc = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(doc, dict) or doc.get("schema_version") != SCHEMA_VERSION:
        return None
    return doc


def demo_snapshot(now: float | None = None) -> dict[str, Any]:
    ts = time.time() if now is None else float(now)
    rows = [
        project_job_row(
            {
                "job_id": "sb-demo-04",
                "service": "storyboard",
                "preset": "cinema-4shot",
                "status": "running",
                "progress": {"done": 2, "total": 4, "eta_s": 94},
                "private": True,
                "node": "local-gpu",
                "updated_at": ts - 1,
                "shots": [
                    {"idx": 1, "status": "done", "job_id": "shot-01", "review_overall": 9.2, "seam_ssim": None, "has_artifact": True},
                    {"idx": 2, "status": "done", "job_id": "shot-02", "review_overall": 8.9, "seam_ssim": 0.942, "has_artifact": True},
                    {"idx": 3, "status": "running", "job_id": "shot-03", "review_overall": None, "seam_ssim": None, "has_artifact": False},
                    {"idx": 4, "status": "queued", "job_id": "shot-04", "review_overall": None, "seam_ssim": None, "has_artifact": False},
                ],
            }
        ),
        project_job_row(
            {
                "job_id": "vid-demo-12",
                "service": "video",
                "preset": "i2v-hd-5s",
                "status": "running",
                "progress": 0.68,
                "eta_s": 42,
                "private": False,
                "node": "render-a",
                "updated_at": ts - 2,
            },
            progress_unit="fraction",
        ),
        project_job_row(
            {
                "job_id": "mus-demo-07",
                "service": "music",
                "preset": "ambient-90s",
                "status": "queued_local",
                "progress": None,
                "eta_s": 115,
                "private": False,
                "node": "audio-1",
                "updated_at": ts - 5,
            }
        ),
        project_job_row(
            {
                "job_id": "img-demo-21",
                "service": "image",
                "preset": "flux-studio",
                "status": "completed",
                "progress": 1.0,
                "eta_s": 0,
                "private": False,
                "node": "render-a",
                "asset_id": "as-demo21studio",
                "has_artifact": True,
                "updated_at": ts - 18,
            },
            progress_unit="fraction",
        ),
    ]
    return build_snapshot([r for r in rows if r is not None], source="demo", scope="demo", now=ts)
