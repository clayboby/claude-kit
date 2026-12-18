"""Per-scope flock MCP session syncer & PostToolUse instant event ingester.

Structural guarantees (zero cross-scope contention or races):
- Each gateway/account lives in its own isolated directory `<cache>/scopes/<scope_id>/`
  with its own `syncd.lock`, `publish.lock`, `wake.seq`, `redacted-floor.json`, and
  rendered artifacts. Scope A can NEVER block, overwrite, or mix with Scope B!
- ZERO `os.kill` on cached PIDs: wakeups use `scopes/<scope>/wake.seq`.
- PostToolUse events write ONLY inside their own `scopes/<scope>/` (never change
  `active-scope`, and empty/unscoped events are strictly rejected).
- Only explicit session start / foreground tool start / manual sync sets `active-scope`.
- Credentialed HTTP requests disable 3xx redirects; `notifications/initialized` MUST
  return 2xx (401/403 raise `PermanentAuthError`; transient non-2xx clears session ID).
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

from . import model, render

MCP_PROTOCOL_VERSION = "2025-06-18"
ACTIVE_POLL_S = 2.5
IDLE_POLL_S = 10.0
MAX_BACKOFF_S = 30.0
DEFAULT_IDLE_EXIT_S = 1800.0
DEFAULT_MAX_LEASE_S = 1800.0
DEFAULT_PARENT_MAX_LEASE_S = 14400.0
REQUEST_TIMEOUT_S = 6.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
JOBS_LIST_LIMIT = 20
MAX_PROBES_PER_POLL = 4
MAX_MISSING_POLLS = 5
_PARENT_CHECK_INTERVAL_S = 5.0


class PermanentAuthError(RuntimeError):
    """Raised when the gateway permanently refuses credentials or required scope."""

    def __init__(self, message: str, *, status_code: int = 403, is_token_invalid: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.is_token_invalid = is_token_invalid


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse all 3xx redirects so Bearer & Mcp-Session-Id are never forwarded."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        return None


_NO_REDIRECT_OPENER = urllib.request.build_opener(_NoRedirectHandler())


def _parse_sse_json_messages(text: str) -> list[dict[str, Any]]:
    if text.startswith("\ufeff"):
        text = text[1:]
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[dict[str, Any]] = []
    buf: list[str] = []
    for line in lines:
        if line == "":
            if buf:
                raw = "\n".join(buf).strip()
                buf = []
                if raw.startswith("{"):
                    try:
                        doc = json.loads(raw)
                        if isinstance(doc, dict):
                            out.append(doc)
                    except ValueError:
                        pass
            continue
        if line.startswith("data:"):
            val = line[5:]
            if val.startswith(" "):
                val = val[1:]
            buf.append(val)
    if buf:
        raw = "\n".join(buf).strip()
        if raw.startswith("{"):
            try:
                doc = json.loads(raw)
                if isinstance(doc, dict):
                    out.append(doc)
            except ValueError:
                pass
    return out


def _is_scope_forbidden(raw_result: Any) -> bool:
    if not isinstance(raw_result, dict) or raw_result.get("isError") is not True:
        return False
    content = raw_result.get("content")
    if isinstance(content, list):
        for blk in content:
            if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                low = blk["text"].lower()
                if "forbidden:" in low or "unauthorized" in low or ("scope " in low and "required" in low):
                    return True
    return False


_EXPLICIT_JOB_NOT_FOUND_CODES = frozenset({"job_not_found", "run_not_found", "chain_not_found"})
_ERROR_TARGET_ID_KEYS = ("job_id", "run_id", "chain_id", "id", "target_id")
_RUN_ID_PROBE_TOOLS = frozenset({"storyboard_status"})
_JOB_ID_PROBE_TOOLS = frozenset({"image_status", "video_status", "music_status", "workflow_status"})
_FLEX_ID_PROBE_TOOLS = frozenset({"director_status"})
_STATUS_PROBE_TOOLS = _RUN_ID_PROBE_TOOLS | _JOB_ID_PROBE_TOOLS | _FLEX_ID_PROBE_TOOLS


def _dict_has_direct_job_not_found_code(obj: dict[str, Any]) -> bool:
    """Return True ONLY when ``obj`` itself directly carries a task-specific not-found code."""
    if obj.get("code") == -32601:
        return False
    for key in ("error_code", "code", "error"):
        val = obj.get(key)
        if isinstance(val, str) and val.strip().lower() in _EXPLICIT_JOB_NOT_FOUND_CODES:
            return True
    return False


def _dict_direct_structured_ids(obj: dict[str, Any]) -> tuple[bool, set[str]]:
    """Collect structured target IDs directly on ``obj`` (returns valid=False on non-str ID values)."""
    ids: set[str] = set()
    for k in _ERROR_TARGET_ID_KEYS:
        if k not in obj or obj.get(k) is None:
            continue
        v = obj.get(k)
        if not isinstance(v, str):
            return (False, set())
        sv = v.strip()
        if sv:
            ids.add(sv)
    return (True, ids)


def _dict_matches_bound_job_not_found(obj: dict[str, Any], clean_target: str) -> bool:
    """Return True ONLY when THIS exact structured error dict carries BOTH a task-specific
    not-found code AND structured target ID(s) strictly equal to ``{clean_target}``."""
    if not _dict_has_direct_job_not_found_code(obj):
        return False
    ok_ids, direct_ids = _dict_direct_structured_ids(obj)
    return ok_ids and direct_ids == {clean_target}


def _has_bound_job_not_found_object(obj: Any, clean_target: str) -> bool:
    """Search structured error envelopes for a SINGLE dict binding both code and matching target ID."""
    if isinstance(obj, dict):
        # JSON-RPC -32601 is "Method not found" (tool missing), NEVER job-not-found!
        if obj.get("code") == -32601:
            return False
        if _dict_matches_bound_job_not_found(obj, clean_target):
            return True
        for sub_k in ("error", "data", "structuredContent"):
            sub = obj.get(sub_k)
            if isinstance(sub, (dict, str)) and _has_bound_job_not_found_object(sub, clean_target):
                return True
        content = obj.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                    if _has_bound_job_not_found_object(blk["text"], clean_target):
                        return True
        return False
    if isinstance(obj, str):
        stripped = obj.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return False
            if isinstance(parsed, dict):
                return _has_bound_job_not_found_object(parsed, clean_target)
    return False


def _extract_error_structured_ids(obj: Any) -> tuple[bool, set[str]]:
    """Collect all structured target IDs from an error payload (returns valid=False on non-str ID values)."""
    ids: set[str] = set()
    if isinstance(obj, dict):
        ok_direct, direct_ids = _dict_direct_structured_ids(obj)
        if not ok_direct:
            return (False, set())
        ids.update(direct_ids)
        for sub_k in ("error", "data", "structuredContent"):
            sub = obj.get(sub_k)
            if isinstance(sub, (dict, str)):
                ok, sub_ids = _extract_error_structured_ids(sub)
                if not ok:
                    return (False, set())
                ids.update(sub_ids)
        content = obj.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and isinstance(blk.get("text"), str):
                    ok, sub_ids = _extract_error_structured_ids(blk["text"])
                    if not ok:
                        return (False, set())
                    ids.update(sub_ids)
        return (True, ids)
    if isinstance(obj, str):
        stripped = obj.strip()
        if stripped.startswith("{"):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return (True, set())
            if isinstance(parsed, dict):
                return _extract_error_structured_ids(parsed)
    return (True, set())


def _is_explicit_job_not_found_payload(obj: Any, *, target_id: str = "") -> bool:
    """Return True ONLY when ``obj`` contains a SINGLE explicit structured error object with BOTH
    a task-specific not-found code AND structured target ID(s) strictly matching ``target_id``
    (with no conflicting structured IDs elsewhere and NO free-text matching)."""
    clean_target = target_id.strip() if isinstance(target_id, str) else ""
    if not clean_target:
        return False
    if not _has_bound_job_not_found_object(obj, clean_target):
        return False
    ok_ids, all_ids = _extract_error_structured_ids(obj)
    return ok_ids and all_ids == {clean_target}


def _is_tool_not_found(raw_result: Any, *, target_id: str = "") -> bool:
    """Return True ONLY when an MCP tool error carries a single structured error object
    binding a task-specific not-found code to ``target_id``."""
    if not isinstance(raw_result, dict) or raw_result.get("isError") is not True:
        return False
    return _is_explicit_job_not_found_payload(raw_result, target_id=target_id)


def _is_tool_error_payload(doc: Any) -> bool:
    """Return True if a tool result payload represents an error envelope rather than a normal result.

    Any ``ok: false``, ``isError: true``, structured ``error`` dict, or non-empty ``error``/``error_code``
    not paired with a legitimate terminal failed status is classified as an error payload so callers
    treat it as ``transient`` instead of projecting ``status="unknown"`` and evicting active jobs.
    """
    if not isinstance(doc, dict):
        return True
    if doc.get("ok") is False or doc.get("isError") is True:
        return True
    err = doc.get("error")
    if isinstance(err, dict):
        return True
    norm_status = model.normalize_status(doc.get("status") or doc.get("state"))
    if err is not None and err != "" and err is not False:
        if norm_status not in model.FAILED_STATUSES:
            return True
    err_code = doc.get("error_code")
    if err_code is not None and err_code != "" and err_code is not False:
        if norm_status not in model.FAILED_STATUSES:
            return True
    return False


def status_doc_matches_target(doc: dict[str, Any], target_id: str, *, tool_name: str = "") -> bool:
    """Strictly verify a status/list response matches ``target_id`` on its authoritative ID field
    while rejecting ANY conflicting identity fields (``job_id``, ``run_id``, ``id``) in the same payload.

    Per media-mcp contract, ``director_status(run_id)`` delegates to workflow status and returns
    ``job_id`` (or ``run_id`` / ``id``), so ``director_status`` accepts ``job_id`` / ``run_id`` / ``id``
    while still rejecting conflicting values across any present identity fields.
    """
    present: dict[str, str] = {}
    for k in ("job_id", "run_id", "id"):
        if k not in doc or doc.get(k) is None:
            continue
        raw_v = doc.get(k)
        if not isinstance(raw_v, str):
            return False
        s_v = raw_v.strip()
        if s_v:
            present[k] = s_v
    if not present or len(set(present.values())) != 1:
        return False
    if tool_name in _RUN_ID_PROBE_TOOLS:
        return (present.get("run_id") or present.get("id")) == target_id
    if tool_name in _JOB_ID_PROBE_TOOLS:
        return (present.get("job_id") or present.get("id")) == target_id
    if tool_name in _FLEX_ID_PROBE_TOOLS:
        return (present.get("job_id") or present.get("run_id") or present.get("id")) == target_id
    return next(iter(present.values())) == target_id


def _probe_doc_matches_target(doc: dict[str, Any], target_id: str, *, tool_name: str) -> bool:
    return status_doc_matches_target(doc, target_id, tool_name=tool_name)


def unwrap_mcp_tool_payload(raw_result: Any) -> list[dict[str, Any]]:
    if not isinstance(raw_result, (dict, list)):
        return []
    out: list[dict[str, Any]] = []
    items = raw_result if isinstance(raw_result, list) else [raw_result]
    for item in items:
        if not isinstance(item, dict) or item.get("isError") is True:
            continue
        if "structuredContent" in item:
            sc = item["structuredContent"]
            if isinstance(sc, dict) and sc.get("isError") is not True:
                out.append(sc)
            continue
        content = item.get("content")
        if isinstance(content, list):
            for blk in content:
                if isinstance(blk, dict) and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                    txt = blk["text"].strip()
                    if txt.startswith("{"):
                        try:
                            doc = json.loads(txt)
                            if isinstance(doc, dict) and doc.get("isError") is not True:
                                out.append(doc)
                        except ValueError:
                            pass
            continue
        out.append(item)
    return out


class StreamableMcpClient:
    """Minimal zero-dep Streamable-HTTP MCP client holding bearer token only in RAM."""

    def __init__(self, url: str, token: str, timeout_s: float = REQUEST_TIMEOUT_S) -> None:
        self._url = url.strip()
        self._token = token.strip()
        self._timeout_s = timeout_s
        self._session_id: str | None = None
        self._req_id = 0
        self.last_tool_error: str = ""
        self.last_tool_error_target: str = ""

    def _post(self, payload: dict[str, Any], *, expect_response: bool = True) -> tuple[int, dict[str, Any] | None]:
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "MCP-Protocol-Version": MCP_PROTOCOL_VERSION,
        }
        if self._session_id:
            headers["Mcp-Session-Id"] = self._session_id
        req = urllib.request.Request(self._url, data=body, headers=headers, method="POST")
        try:
            with _NO_REDIRECT_OPENER.open(req, timeout=self._timeout_s) as resp:
                status = getattr(resp, "status", 200)
                sid = resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id")
                if sid:
                    self._session_id = sid.strip()
                if not expect_response or status == 202:
                    return (status, None)
                raw = resp.read(MAX_RESPONSE_BYTES + 1)
                if len(raw) > MAX_RESPONSE_BYTES:
                    return (status, None)
                text = raw.decode("utf-8", errors="replace").strip()
                if not text:
                    return (status, None)
                req_id = payload.get("id")
                if text.startswith("{"):
                    try:
                        doc = json.loads(text)
                    except ValueError:
                        return (status, None)
                    if not isinstance(doc, dict):
                        return (status, None)
                    if req_id is not None and (
                        "id" not in doc or type(doc.get("id")) is not type(req_id) or doc.get("id") != req_id
                    ):
                        return (status, None)
                    return (status, doc)
                msgs = _parse_sse_json_messages(text)
                if req_id is not None:
                    for m in reversed(msgs):
                        if "id" in m and type(m.get("id")) is type(req_id) and m.get("id") == req_id:
                            return (status, m)
                    return (status, None)
                return (status, msgs[-1] if msgs else None)
        except urllib.error.HTTPError as exc:
            code = exc.code
            try:
                exc.close()
            except Exception:
                pass
            if code in (400, 404):
                self._session_id = None
            return (code, None)
        except (urllib.error.URLError, TimeoutError, OSError):
            return (0, None)

    def ensure_initialized(self) -> bool:
        if self._session_id:
            return True
        self._req_id += 1
        code, doc = self._post(
            {
                "jsonrpc": "2.0",
                "id": self._req_id,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "vagaa-media-hud", "version": "1.0.0"},
                },
            }
        )
        if code == 401:
            self._session_id = None
            raise PermanentAuthError("MCP initialize unauthorized (HTTP 401)", status_code=401, is_token_invalid=True)
        if code == 403:
            self._session_id = None
            raise PermanentAuthError("MCP initialize forbidden (HTTP 403)", status_code=403, is_token_invalid=False)
        if code < 200 or code >= 300 or not isinstance(doc, dict) or "error" in doc:
            self._session_id = None
            return False
        ncode, _ = self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_response=False)
        if ncode == 401:
            self._session_id = None
            raise PermanentAuthError("MCP notifications/initialized unauthorized (HTTP 401)", status_code=401, is_token_invalid=True)
        if ncode == 403:
            self._session_id = None
            raise PermanentAuthError("MCP notifications/initialized forbidden (HTTP 403)", status_code=403, is_token_invalid=False)
        if ncode < 200 or ncode >= 300:
            self._session_id = None
            return False
        return True

    def call_tool(self, name: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        self.last_tool_error = ""
        self.last_tool_error_target = ""
        req_target = ""
        if isinstance(arguments, dict):
            for tk in ("job_id", "run_id", "chain_id"):
                tv = arguments.get(tk)
                if isinstance(tv, str) and tv.strip():
                    req_target = tv.strip()
                    break
        for attempt in range(2):
            if not self.ensure_initialized():
                self.last_tool_error = "transient"
                return None
            self._req_id += 1
            code, doc = self._post(
                {
                    "jsonrpc": "2.0",
                    "id": self._req_id,
                    "method": "tools/call",
                    "params": {"name": name, "arguments": arguments},
                }
            )
            if code == 401:
                raise PermanentAuthError(f"MCP {name} unauthorized (HTTP 401)", status_code=401, is_token_invalid=True)
            if code == 403:
                raise PermanentAuthError(f"MCP {name} forbidden (HTTP 403)", status_code=403, is_token_invalid=False)
            if code in (400, 404) and attempt == 0:
                self._session_id = None
                continue
            if code < 200 or code >= 300 or not isinstance(doc, dict):
                self.last_tool_error = "transient"
                return None
            if "error" in doc:
                err_obj = doc.get("error")
                if req_target and _is_explicit_job_not_found_payload(err_obj, target_id=req_target):
                    self.last_tool_error = "not_found"
                    self.last_tool_error_target = req_target
                else:
                    self.last_tool_error = "transient"
                return None
            res = doc.get("result")
            if _is_scope_forbidden(res):
                raise PermanentAuthError(f"MCP {name} scope forbidden", status_code=403, is_token_invalid=False)
            if req_target and _is_tool_not_found(res, target_id=req_target):
                self.last_tool_error = "not_found"
                self.last_tool_error_target = req_target
                return None
            # M1-B (r6): Check outer result envelope BEFORE unwrapping structuredContent so outer ok:false is never lost
            if isinstance(res, dict) and _is_tool_error_payload(res):
                if req_target and _is_explicit_job_not_found_payload(res, target_id=req_target):
                    self.last_tool_error = "not_found"
                    self.last_tool_error_target = req_target
                else:
                    self.last_tool_error = "transient"
                return None
            docs = unwrap_mcp_tool_payload(res)
            if docs:
                first_doc = docs[0]
                # M1-A/M1-B (r6): Check full `res` for cross-payload ID conflicts whenever testing not_found!
                if _is_tool_error_payload(first_doc):
                    if req_target and _is_explicit_job_not_found_payload(res, target_id=req_target):
                        self.last_tool_error = "not_found"
                        self.last_tool_error_target = req_target
                    else:
                        self.last_tool_error = "transient"
                    return None
                if name in _STATUS_PROBE_TOOLS:
                    norm_st = model.normalize_status(first_doc.get("status") or first_doc.get("state"))
                    if norm_st == "unknown":
                        if req_target and _is_explicit_job_not_found_payload(res, target_id=req_target):
                            self.last_tool_error = "not_found"
                            self.last_tool_error_target = req_target
                        else:
                            self.last_tool_error = "transient"
                        return None
                self.last_tool_error = ""
                return first_doc
            self.last_tool_error = "transient"
            return None
        self.last_tool_error = "transient"
        return None


def _extract_rows_from_doc(doc: dict[str, Any], *, default_service: str = "", progress_unit: str = "fraction") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(doc.get("jobs"), list):
        for raw in doc["jobs"]:
            if not isinstance(raw, dict) or _is_tool_error_payload(raw):
                continue
            try:
                row = model.project_job_row(raw, progress_unit=progress_unit)
            except Exception:
                continue
            if row:
                rows.append(row)
        return rows
    cand = dict(doc)
    if default_service and not cand.get("service"):
        cand["service"] = default_service
    try:
        row = model.project_job_row(cand, progress_unit=progress_unit)
    except Exception:
        return []
    if row:
        rows.append(row)
    return rows


def _read_wake_seq(sdir: Path) -> int:
    raw = model.read_regular_file(sdir / "wake.seq", max_bytes=64)
    if not raw:
        return 0
    try:
        return int(raw.strip())
    except ValueError:
        return 0


def bump_wake_seq_locked(sdir: Path) -> int:
    """Increment `wake.seq` inside `sdir` while caller ALREADY holds `model.publish_lock(sdir)`."""
    nxt = _read_wake_seq(sdir) + 1
    model.atomic_write_text(sdir / "wake.seq", f"{nxt}\n", mode=0o600)
    return nxt


def bump_wake_seq(cache_dir: Path, scope: str) -> int:
    """Signal running syncd for `scope` via its own atomic counter file (ZERO os.kill)."""
    sc = model.validate_scope_id(scope)
    if not sc:
        return 0
    sdir = model.scope_dir(cache_dir, sc, create=True)
    with model.publish_lock(sdir):
        return bump_wake_seq_locked(sdir)


def _is_pid_alive(pid: int) -> bool:
    """Check whether a host parent PID is still alive without using os.kill or full-cmdline matching."""
    if not isinstance(pid, int) or pid <= 1:
        return False
    proc_root = Path("/proc")
    if proc_root.is_dir():
        return (proc_root / str(pid)).exists()
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if res.returncode != 0:
        return False
    return str(pid) in res.stdout.split()


def syncd_is_running(cache_dir: Path, scope: str) -> bool:
    """Non-blocking flock probe checking whether syncd currently holds `scopes/<scope>/syncd.lock`."""
    sc = model.validate_scope_id(scope)
    if not sc:
        return False
    sdir = model.scope_dir(cache_dir, sc, create=False)
    lock_path = sdir / "syncd.lock"
    if not lock_path.exists() or lock_path.is_symlink():
        return False
    try:
        fd = model.open_lock_fd(lock_path)
    except (OSError, ValueError):
        return False
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    else:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            pass
        return False
    finally:
        os.close(fd)


def _publish_merged(
    new_rows: list[dict[str, Any]],
    *,
    cache_dir: Path,
    source: str,
    scope: str,
    gateway_origin: str = "",
    replace_scope_list: bool = False,
    preserve_active_ids: set[str] | None = None,
    drop_tracked_ids: set[str] | None = None,
    inspected_tracked_ids: set[str] | None = None,
    probed_timestamps: dict[str, float] | None = None,
    missing_counts: dict[str, int] | None = None,
    gateway_ok: bool = True,
    health: str = model.HEALTH_READY,
    receipt: dict[str, Any] | None = None,
    preserve_last_sync_at: bool = False,
    preserve_error_health: bool = False,
) -> dict[str, Any] | None:
    """Transactional read-merge-render-publish isolated strictly inside `scopes/<scope>/`."""
    sc = model.validate_scope_id(scope)
    if not sc:
        return None
    sdir = model.scope_dir(cache_dir, sc, create=True)
    with model.publish_lock(sdir):
        floor = model.load_redacted_floor(sdir)
        obs_map = model.load_observed_terminal(sdir)
        prev = model.load_snapshot(cache_dir, scope=sc)
        tracked = model.load_tracked_active(sdir)
        combined: list[dict[str, Any]] = []
        keep_ids = set(preserve_active_ids or ())
        drop_ids = set(drop_tracked_ids or ())
        probed_ts = probed_timestamps or {}
        miss_map = missing_counts or {}

        prev_items: list[dict[str, Any]] = []
        if prev and prev.get("scope") == sc:
            prev_items = [it for it in (prev.get("items") or []) if isinstance(it, dict)]

        # Build lookup of known active items across BOTH latest tracked-active.json and prev snapshot
        known_active: dict[str, dict[str, Any]] = {}
        for iid, t_it in tracked.items():
            if t_it.get("status") in model.ACTIVE_STATUSES:
                known_active[iid] = dict(t_it)
        for it in prev_items:
            iid = it.get("id")
            if iid and it.get("status") in model.ACTIVE_STATUSES:
                t_prev = tracked.get(iid)
                merged_act = dict(t_prev or {})
                merged_act.update({k: v for k, v in it.items() if k not in ("last_probed_at", "missing_polls")})
                if t_prev:
                    if "last_probed_at" in t_prev:
                        merged_act["last_probed_at"] = t_prev["last_probed_at"]
                    if "missing_polls" in t_prev:
                        merged_act["missing_polls"] = t_prev["missing_polls"]
                known_active[iid] = merged_act

        # M1-B / M3 (r6): Preserve redaction watermark BEFORE filtering `unknown`-status rows so
        # a `redacted: true` update with an unrecognized status (e.g. `cancel_pending`) still redacts!
        filtered_new_rows: list[dict[str, Any]] = []
        for r in new_rows:
            rid = r.get("id")
            if rid and rid in known_active and rid not in drop_ids and r.get("status") == "unknown":
                if r.get("redacted") is True:
                    _, floor = model.apply_redacted_floor([r], floor)
                    model.save_redacted_floor(sdir, floor)
                keep_ids.add(rid)
                continue
            filtered_new_rows.append(r)
        new_rows = filtered_new_rows
        new_ids = {r.get("id") for r in new_rows if r.get("id")}
        if replace_scope_list:
            for it in prev_items:
                iid = it.get("id")
                if iid in new_ids and (
                    it.get("redacted") is True
                    or it.get("status") in model.DONE_STATUSES
                    or it.get("status") in model.FAILED_STATUSES
                ):
                    combined.append(it)
            # M1: Preserve concurrently arrived Hook active jobs added AFTER poll_once read tracked-active.json!
            if inspected_tracked_ids is not None:
                for iid in sorted(known_active.keys()):
                    if iid not in inspected_tracked_ids and iid not in new_ids and iid not in drop_ids:
                        keep_ids.add(iid)
            # Re-inject ALL preserved unconfirmed active jobs (including ones beyond MAX_ITEMS!)
            for iid in sorted(keep_ids):
                if iid in new_ids or iid in drop_ids:
                    continue
                act_it = known_active.get(iid)
                if act_it is not None and act_it.get("status") in model.ACTIVE_STATUSES:
                    combined.append(act_it)
        else:
            combined.extend(prev_items)
            # Also keep previously tracked active items that were omitted beyond MAX_ITEMS
            prev_item_ids = {it.get("id") for it in prev_items if it.get("id")}
            for iid, act_it in known_active.items():
                if iid not in prev_item_ids and iid not in new_ids and iid not in drop_ids:
                    combined.append(act_it)

        combined.extend(new_rows)
        pub_now = time.time()
        enforced_rows, new_floor = model.apply_redacted_floor(combined, floor)
        if new_floor != floor:
            model.save_redacted_floor(sdir, new_floor)
        enforced_rows, new_obs = model.apply_observed_terminal(enforced_rows, obs_map, now=pub_now)
        if new_obs != obs_map:
            model.save_observed_terminal(sdir, new_obs)

        # Update persistent background tracked-active set (separated from MAX_ITEMS display cap!)
        new_tracked: dict[str, dict[str, Any]] = {}
        for r in enforced_rows:
            rid = r.get("id")
            if not rid or rid in drop_ids:
                continue
            if r.get("status") in model.ACTIVE_STATUSES:
                entry = dict(r)
                prev_entry = tracked.get(rid) or {}
                prev_lp = prev_entry.get("last_probed_at")
                if rid in probed_ts:
                    entry["last_probed_at"] = round(probed_ts[rid], 3)
                elif prev_lp is not None:
                    entry["last_probed_at"] = prev_lp
                if rid in new_ids:
                    entry.pop("missing_polls", None)
                elif rid in miss_map:
                    if miss_map[rid] > 0:
                        entry["missing_polls"] = int(miss_map[rid])
                    else:
                        entry.pop("missing_polls", None)
                elif prev_entry.get("missing_polls"):
                    entry["missing_polls"] = int(prev_entry["missing_polls"])
                new_tracked[rid] = entry
        for r in enforced_rows:
            rid = r.get("id")
            if rid and (r.get("status") in model.DONE_STATUSES or r.get("status") in model.FAILED_STATUSES):
                new_tracked.pop(rid, None)
        if new_tracked != tracked:
            model.save_tracked_active(sdir, new_tracked)

        prev_receipt = (prev.get("upload_receipt") or prev.get("receipt")) if isinstance(prev, dict) else None
        eff_receipt = receipt if receipt is not None else prev_receipt
        seq = int((prev or {}).get("seq", 0)) + 1
        last_sync_at: float | None = None
        if preserve_last_sync_at and isinstance(prev, dict):
            prev_ls = prev.get("last_sync_at") or prev.get("updated_at")
            if isinstance(prev_ls, (int, float)) and not isinstance(prev_ls, bool) and float(prev_ls) > 0:
                last_sync_at = float(prev_ls)

        eff_health = health
        eff_gateway_ok = gateway_ok
        if preserve_error_health and isinstance(prev, dict):
            prev_h = prev.get("health")
            if prev_h in model.HEALTH_ERROR_STATES:
                eff_health = str(prev_h)
                eff_gateway_ok = False

        eff_origin = model.validate_gateway_origin(gateway_origin)
        if not eff_origin and isinstance(prev, dict) and prev.get("scope") == sc:
            eff_origin = model.validate_gateway_origin(prev.get("gateway_origin"))
        if not eff_origin:
            eff_origin = model.load_scope_gateway_origin(cache_dir, sc)
        if eff_origin:
            model.save_scope_gateway_origin(cache_dir, sc, eff_origin)

        snap_rows = [
            {k: v for k, v in r.items() if k not in ("last_probed_at", "missing_polls")}
            for r in enforced_rows
        ]
        snap = model.build_snapshot(
            snap_rows,
            source=source,
            scope=sc,
            gateway_origin=eff_origin,
            generation=1,
            seq=seq,
            now=pub_now,
            last_sync_at=last_sync_at,
            gateway_ok=eff_gateway_ok,
            health=eff_health,
            receipt=eff_receipt,
            redacted_floor=new_floor,
            observed_terminal=new_obs,
        )
        render.write_rendered_artifacts(snap, cache_dir=cache_dir, scope=sc)
        return snap


def publish_health_state(
    *,
    cache_dir: Path,
    scope: str,
    health: str,
    source: str = "health",
    gateway_origin: str = "",
) -> dict[str, Any] | None:
    """Publish an explicit non-silent health enum (auth_failed / forbidden / offline / no_credentials)."""
    sc = model.validate_scope_id(scope)
    if not sc:
        render.write_idle_bootstrap_artifacts(cache_dir, health=health)
        return None
    gw_ok = health in (model.HEALTH_READY, model.HEALTH_WAITING)
    return _publish_merged(
        [],
        cache_dir=cache_dir,
        source=source,
        scope=sc,
        gateway_origin=gateway_origin,
        replace_scope_list=False,
        gateway_ok=gw_ok,
        health=health,
        preserve_last_sync_at=(health in model.HEALTH_ERROR_STATES),
    )


def record_upload_receipt(
    receipt_doc: dict[str, Any],
    *,
    cache_dir: Path | None = None,
    scope: str = "",
    gateway_origin: str = "",
) -> dict[str, Any] | None:
    """Write a sanitized short-lived `asset_upload` receipt ONLY into the explicitly given scope (never hijacks active-scope)."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    sc = model.validate_scope_id(scope)
    if not sc:
        return None
    proj = model.project_upload_receipt(receipt_doc)
    if proj is None:
        return None
    snap = _publish_merged(
        [],
        cache_dir=cdir,
        source="cli:upload",
        scope=sc,
        gateway_origin=gateway_origin,
        replace_scope_list=False,
        gateway_ok=True,
        health=model.HEALTH_READY,
        receipt=proj,
        preserve_last_sync_at=True,
        preserve_error_health=True,
    )
    if snap is not None:
        bump_wake_seq(cdir, sc)
    return snap


def _infer_service_from_tool(short_tool: str) -> str:
    if short_tool in ("image_edit", "image_upscale", "character_swap"):
        return "image"
    if short_tool in ("video_upscale", "video_interpolate", "motion_animate"):
        return "video"
    if short_tool in ("asset_upload", "asset_again"):
        return "asset"
    for prefix in ("video", "image", "music", "storyboard", "director", "workflow", "tts"):
        if short_tool == prefix or short_tool.startswith(prefix + "_"):
            return prefix
    return ""


def ingest_tool_event(
    payload: dict[str, Any],
    *,
    cache_dir: Path | None = None,
    scope: str = "",
    gateway_origin: str = "",
) -> dict[str, Any] | None:
    """Merge a PostToolUse event ONLY into its own scope directory (never switches active-scope, rejects empty scope)."""
    sc = model.validate_scope_id(scope)
    if not sc or not isinstance(payload, dict):
        return None
    tool_name = str(payload.get("tool_name") or "")
    short = tool_name.split("__")[-1] if "__" in tool_name else tool_name
    svc = _infer_service_from_tool(short)

    docs = unwrap_mcp_tool_payload(payload.get("tool_response"))
    if not docs:
        return None

    new_rows: list[dict[str, Any]] = []
    receipt: dict[str, Any] | None = None
    for d in docs:
        if _is_tool_error_payload(d):
            continue
        extracted = _extract_rows_from_doc(d, default_service=svc, progress_unit="fraction")
        if extracted:
            new_rows.extend(extracted)
        elif short in ("asset_upload", "asset_again") or (d.get("asset_id") and not (d.get("job_id") or d.get("run_id") or d.get("id"))):
            cand_r = model.project_upload_receipt(d)
            if cand_r is not None:
                receipt = cand_r

    if not new_rows and receipt is None:
        return None

    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    # M1: PostToolUse `jobs_list` may be filtered or paginated; ALWAYS merge incrementally, NEVER wipe unreturned active jobs!
    receipt_only = not new_rows and receipt is not None
    snap = _publish_merged(
        new_rows,
        cache_dir=cdir,
        source=f"event:{short[:18]}",
        scope=sc,
        gateway_origin=gateway_origin,
        replace_scope_list=False,
        receipt=receipt,
        preserve_last_sync_at=receipt_only,
        preserve_error_health=receipt_only,
    )
    if snap is not None:
        bump_wake_seq(cdir, sc)
    return snap


def _status_tool_for_item(item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    jid = str(item.get("id") or "")
    svc = str(item.get("service") or "").lower()
    if not jid:
        return None
    if svc == "storyboard" or jid.startswith(("run-", "storyboard-", "sb-")):
        return ("storyboard_status", {"run_id": jid})
    if svc == "director" or jid.startswith(("director-", "dir-")):
        return ("director_status", {"run_id": jid})
    if svc == "workflow" or jid.startswith(("workflow-", "wf-", "chain-")):
        return ("workflow_status", {"job_id": jid})
    if svc == "music" or jid.startswith(("music-", "mus-")):
        return ("music_status", {"job_id": jid})
    if svc == "image" or jid.startswith(("image-", "img-")):
        return ("image_status", {"job_id": jid})
    if svc in ("video", "shot") or jid.startswith(("video-", "vid-", "shot-")):
        return ("video_status", {"job_id": jid})
    return None


def poll_once(
    client: StreamableMcpClient,
    *,
    cache_dir: Path,
    scope: str,
    allow_storyboard: bool = True,
    tracked_storyboards: set[str] | None = None,
) -> tuple[bool, dict[str, Any] | None, bool]:
    """Run one read-only jobs_list (+ round-robin active job/storyboard probes) poll for `scope`."""
    res = client.call_tool("jobs_list", {"limit": JOBS_LIST_LIMIT})
    if res is None:
        return (False, None, allow_storyboard)
    rows = _extract_rows_from_doc(res, progress_unit="fraction")
    list_count = len(rows)
    seen_ids = {r.get("id") for r in rows if r.get("id")}

    sdir = model.scope_dir(cache_dir, scope, create=True)
    prev = model.load_snapshot(cache_dir, scope=scope)
    prev_items = [it for it in (prev.get("items") or []) if isinstance(it, dict)] if (prev and prev.get("scope") == scope) else []
    tracked_map = model.load_tracked_active(sdir)
    for it in prev_items:
        iid = it.get("id")
        if iid and it.get("status") in model.ACTIVE_STATUSES:
            t_prev = tracked_map.get(iid)
            merged_t = dict(t_prev or {})
            merged_t.update({k: v for k, v in it.items() if k not in ("last_probed_at", "missing_polls")})
            if t_prev:
                if "last_probed_at" in t_prev:
                    merged_t["last_probed_at"] = t_prev["last_probed_at"]
                if "missing_polls" in t_prev:
                    merged_t["missing_polls"] = t_prev["missing_polls"]
            tracked_map[iid] = merged_t

    inspected_tracked_ids: set[str] = set(tracked_map.keys())
    preserve_active_ids: set[str] = set()
    drop_tracked_ids: set[str] = set()
    probed_timestamps: dict[str, float] = {}
    missing_counts: dict[str, int] = {}

    # M1: Retain ALL unconfirmed active IDs outside the jobs_list window (never silently drop 5th+!)
    # and probe up to MAX_PROBES_PER_POLL per round in round-robin (least-recently-probed first) order.
    missing_active = [
        it
        for iid, it in tracked_map.items()
        if it.get("status") in model.ACTIVE_STATUSES
        and iid not in seen_ids
        and it.get("redacted") is not True
    ]
    missing_active.sort(key=lambda x: (float(x.get("last_probed_at") or 0.0), str(x.get("id") or "")))

    now_ts = time.time()
    for it in missing_active[:MAX_PROBES_PER_POLL]:
        iid = str(it["id"])
        probed_timestamps[iid] = now_ts
        probe = _status_tool_for_item(it)
        probed_doc = None
        probe_err = ""
        probe_err_target = ""
        probe_tool = ""
        if probe is not None:
            t_name, t_args = probe
            probe_tool = t_name
            try:
                probed_doc = client.call_tool(t_name, t_args)
                probe_err = str(getattr(client, "last_tool_error", "") or "")
                probe_err_target = str(getattr(client, "last_tool_error_target", "") or "")
            except PermanentAuthError as exc:
                if exc.is_token_invalid:
                    raise
                probed_doc = None
                probe_err = "transient"
                probe_err_target = ""
        if (
            isinstance(probed_doc, dict)
            and not _is_tool_error_payload(probed_doc)
            and _probe_doc_matches_target(probed_doc, iid, tool_name=probe_tool)
        ):
            extra_rows = _extract_rows_from_doc(probed_doc, default_service=str(it.get("service") or ""), progress_unit="fraction")
            matched_rows = [r for r in extra_rows if r.get("id") == iid and r.get("status") != "unknown"]
            if matched_rows:
                rows.extend(matched_rows)
                seen_ids.add(iid)
                missing_counts[iid] = 0
                continue
        # M1: Only drop immediately on explicit task-specific not-found error bound to THIS target `iid`;
        # retain on generic not_found / unattributed / mismatched / transient errors up to MAX_MISSING_POLLS!
        if probe_err == "not_found" and probe_err_target == iid:
            drop_tracked_ids.add(iid)
        else:
            next_misses = int(it.get("missing_polls") or 0) + 1
            if list_count < JOBS_LIST_LIMIT and next_misses >= MAX_MISSING_POLLS:
                drop_tracked_ids.add(iid)
            else:
                preserve_active_ids.add(iid)
                missing_counts[iid] = next_misses

    # Unprobed overflow active jobs (5th, 6th, ...) MUST remain preserved for subsequent round-robin polls!
    for it in missing_active[MAX_PROBES_PER_POLL:]:
        preserve_active_ids.add(str(it["id"]))

    sb_allowed = allow_storyboard
    if sb_allowed:
        sb_ids: set[str] = set(tracked_storyboards or ())
        for it in list(prev_items) + list(tracked_map.values()):
            if it.get("service") == "storyboard" and it.get("status") in model.ACTIVE_STATUSES and it.get("id"):
                sb_ids.add(str(it["id"]))
        for r in rows:
            rid = str(r.get("id") or "")
            if (rid.startswith(("sb-", "run-", "storyboard-")) or r.get("service") == "storyboard") and r.get("status") in model.ACTIVE_STATUSES:
                sb_ids.add(rid)

        for run_id in sorted(sb_ids)[:4]:
            if run_id in probed_timestamps:
                continue
            try:
                sb_doc = client.call_tool("storyboard_status", {"run_id": run_id})
            except PermanentAuthError as exc:
                if exc.is_token_invalid:
                    raise
                sb_allowed = False
                break
            if (
                isinstance(sb_doc, dict)
                and not _is_tool_error_payload(sb_doc)
                and _probe_doc_matches_target(sb_doc, run_id, tool_name="storyboard_status")
            ):
                sb_rows = _extract_rows_from_doc(sb_doc, default_service="storyboard", progress_unit="fraction")
                rows.extend(r for r in sb_rows if r.get("id") == run_id and r.get("status") != "unknown")

    snap = _publish_merged(
        rows,
        cache_dir=cache_dir,
        source="poll",
        scope=scope,
        gateway_origin=model.normalize_mcp_endpoint_to_gateway_origin(getattr(client, "_url", "")),
        replace_scope_list=True,
        preserve_active_ids=preserve_active_ids,
        drop_tracked_ids=drop_tracked_ids,
        inspected_tracked_ids=inspected_tracked_ids,
        probed_timestamps=probed_timestamps,
        missing_counts=missing_counts,
        gateway_ok=True,
        health=model.HEALTH_READY,
    )
    return (True, snap, sb_allowed)


def run_syncd(
    *,
    url: str,
    token: str,
    cache_dir: Path | None = None,
    idle_exit_s: float = DEFAULT_IDLE_EXIT_S,
    max_lease_s: float | None = None,
    once: bool = False,
    activate: bool = True,
    parent_pid: int | None = None,
) -> int:
    """Acquire THIS scope's own flock (zero cross-scope lock contention!) and poll cleanly.

    - ``activate=True`` (foreground SessionStart / PreToolUse / manual wake): claims ``active-scope``.
    - ``activate=False`` (background self-wake): ONLY activates if no ``active-scope`` exists yet;
      if another account is currently active, exits cleanly without hijacking ``active-scope``.
    - Enforces bounded lease / ``idle_exit_s`` in BOTH idle and continuous-offline branches so
      daemons without a verifiable host ``parent_pid`` NEVER linger indefinitely.
    """
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    scope = model.compute_scope_id(url, token)
    if not scope:
        return 2
    _eff_active, claimed = model.set_active_scope(cdir, scope, activate=activate)
    if not claimed:
        return 0
    sdir = model.scope_dir(cdir, scope, create=True)
    gw_origin = model.save_scope_gateway_origin(
        cdir, scope, model.normalize_mcp_endpoint_to_gateway_origin(url)
    )

    lock_fd = model.open_lock_fd(sdir / "syncd.lock")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        bump_wake_seq(cdir, scope)
        return 0

    stop_flag = {"stop": False}

    def _on_stop(_signum: int, _frame: Any) -> None:
        stop_flag["stop"] = True

    try:
        signal.signal(signal.SIGTERM, _on_stop)
        signal.signal(signal.SIGINT, _on_stop)
    except ValueError:
        pass

    client = StreamableMcpClient(url, token)
    backoff = ACTIVE_POLL_S
    start_mono = time.monotonic()
    last_active = start_mono
    last_parent_check = start_mono
    consec_failures = 0
    allow_storyboard = True
    watch_ppid = int(parent_pid) if isinstance(parent_pid, int) and parent_pid > 1 else None
    # M3: ALWAYS enforce an absolute upper-bound lease regardless of whether parent_pid is set!
    if max_lease_s is not None and float(max_lease_s) > 0:
        eff_lease_s = float(max_lease_s)
    elif watch_ppid is None:
        eff_lease_s = min(float(idle_exit_s), DEFAULT_MAX_LEASE_S)
    else:
        eff_lease_s = max(float(idle_exit_s), DEFAULT_PARENT_MAX_LEASE_S)

    try:
        while not stop_flag["stop"]:
            now_loop = time.monotonic()
            if not once and (now_loop - start_mono) >= eff_lease_s:
                break
            if watch_ppid is not None and not once:
                if not _is_pid_alive(watch_ppid):
                    break
                last_parent_check = now_loop

            # If user explicitly switched to another scope, gracefully retire this background syncer
            active_sc = model.load_active_scope_id(cdir)
            if not once and active_sc and active_sc != scope:
                break
            mcfg = model.load_mode(cdir)
            if mcfg.get("mode") == "off" and not once:
                break

            wake_before = _read_wake_seq(sdir)
            try:
                ok, snap, allow_storyboard = poll_once(
                    client,
                    cache_dir=cdir,
                    scope=scope,
                    allow_storyboard=allow_storyboard,
                )
            except PermanentAuthError as exc:
                err_health = model.HEALTH_AUTH_FAILED if exc.is_token_invalid else model.HEALTH_FORBIDDEN
                publish_health_state(cache_dir=cdir, scope=scope, health=err_health, source="auth", gateway_origin=gw_origin)
                return 1

            if once:
                if not ok:
                    publish_health_state(cache_dir=cdir, scope=scope, health=model.HEALTH_OFFLINE, source="poll", gateway_origin=gw_origin)
                return 0 if ok else 1

            now_after = time.monotonic()
            if (now_after - start_mono) >= eff_lease_s:
                break
            if ok and snap is not None:
                consec_failures = 0
                backoff = ACTIVE_POLL_S
                counts = snap.get("counts") or {}
                active = int(counts.get("running", 0)) + int(counts.get("queued", 0))
                if active > 0:
                    last_active = now_after
                    sleep_s = ACTIVE_POLL_S
                else:
                    # Re-check wake.seq before idle exit so a PreToolUse wake during poll_once is NEVER lost!
                    if _read_wake_seq(sdir) != wake_before:
                        last_active = now_after
                        continue
                    if (now_after - last_active) >= idle_exit_s:
                        break
                    sleep_s = IDLE_POLL_S
            else:
                consec_failures += 1
                if consec_failures >= 2:
                    publish_health_state(cache_dir=cdir, scope=scope, health=model.HEALTH_OFFLINE, source="poll", gateway_origin=gw_origin)
                # M3: Also enforce idle_exit_s and bounded lease in continuous-offline branch!
                if (now_after - last_active) >= idle_exit_s:
                    break
                sleep_s = backoff
                backoff = min(MAX_BACKOFF_S, backoff * 2.0)

            # Cap sleep so we do not overshoot remaining idle/lease budget by much
            remaining_budget = min(
                idle_exit_s - (time.monotonic() - last_active),
                eff_lease_s - (time.monotonic() - start_mono),
            )
            if remaining_budget <= 0:
                break
            sleep_s = min(sleep_s, max(0.05, remaining_budget))

            deadline = time.monotonic() + sleep_s
            while time.monotonic() < deadline and not stop_flag["stop"]:
                if _read_wake_seq(sdir) != wake_before:
                    # M3: In continuous-offline branch, wake triggers immediate re-probe WITHOUT resetting idle_exit_s timer!
                    if ok:
                        last_active = time.monotonic()
                    break
                cur_active = model.load_active_scope_id(cdir)
                if cur_active and cur_active != scope:
                    stop_flag["stop"] = True
                    break
                now_mono = time.monotonic()
                if (now_mono - start_mono) >= eff_lease_s:
                    stop_flag["stop"] = True
                    break
                if watch_ppid is not None and (now_mono - last_parent_check) >= _PARENT_CHECK_INTERVAL_S:
                    last_parent_check = now_mono
                    if not _is_pid_alive(watch_ppid):
                        stop_flag["stop"] = True
                        break
                time.sleep(min(0.4, max(0.05, deadline - now_mono)))
        return 0
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def main_from_stdin() -> int:
    """Entry point reading JSON config `{url, token, idle_exit_s?, max_lease_s?, once?, activate?, parent_pid?}` from stdin."""
    raw = sys.stdin.read(65536)
    try:
        cfg = json.loads(raw) if raw.strip() else {}
    except ValueError:
        return 2
    if not isinstance(cfg, dict):
        return 2
    url = str(cfg.get("url") or "").strip()
    token = str(cfg.get("token") or "").strip()
    if not url or not token:
        return 2
    for k in list(os.environ.keys()):
        if "TOKEN" in k.upper() or "SECRET" in k.upper() or "PLUGIN_OPTION_" in k.upper():
            os.environ.pop(k, None)
    idle_exit_s = float(cfg.get("idle_exit_s") or DEFAULT_IDLE_EXIT_S)
    raw_lease = cfg.get("max_lease_s")
    max_lease_s = float(raw_lease) if isinstance(raw_lease, (int, float)) and not isinstance(raw_lease, bool) and float(raw_lease) > 0 else None
    cache_dir = Path(cfg["cache_dir"]) if cfg.get("cache_dir") else None
    raw_ppid = cfg.get("parent_pid")
    parent_pid = int(raw_ppid) if isinstance(raw_ppid, int) and not isinstance(raw_ppid, bool) and raw_ppid > 1 else None
    return run_syncd(
        url=url,
        token=token,
        cache_dir=cache_dir,
        idle_exit_s=idle_exit_s,
        max_lease_s=max_lease_s,
        once=bool(cfg.get("once", False)),
        activate=bool(cfg.get("activate", True)),
        parent_pid=parent_pid,
    )


if __name__ == "__main__":
    raise SystemExit(main_from_stdin())
