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
REQUEST_TIMEOUT_S = 6.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
JOBS_LIST_LIMIT = 20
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
                if text.startswith("{"):
                    try:
                        doc = json.loads(text)
                        return (status, doc if isinstance(doc, dict) else None)
                    except ValueError:
                        return (status, None)
                msgs = _parse_sse_json_messages(text)
                req_id = payload.get("id")
                for m in reversed(msgs):
                    if req_id is None or m.get("id") == req_id:
                        return (status, m)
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
        for attempt in range(2):
            if not self.ensure_initialized():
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
                return None
            if "error" in doc:
                return None
            res = doc.get("result")
            if _is_scope_forbidden(res):
                raise PermanentAuthError(f"MCP {name} scope forbidden", status_code=403, is_token_invalid=False)
            docs = unwrap_mcp_tool_payload(res)
            return docs[0] if docs else None
        return None


def _extract_rows_from_doc(doc: dict[str, Any], *, default_service: str = "", progress_unit: str = "fraction") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(doc.get("jobs"), list):
        for raw in doc["jobs"]:
            if not isinstance(raw, dict):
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


def bump_wake_seq(cache_dir: Path, scope: str) -> int:
    """Signal running syncd for `scope` via its own atomic counter file (ZERO os.kill)."""
    sc = model.validate_scope_id(scope)
    if not sc:
        return 0
    sdir = model.scope_dir(cache_dir, sc, create=True)
    with model.publish_lock(sdir):
        nxt = _read_wake_seq(sdir) + 1
        model.atomic_write_text(sdir / "wake.seq", f"{nxt}\n", mode=0o600)
        return nxt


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
    replace_scope_list: bool = False,
    preserve_active_ids: set[str] | None = None,
    gateway_ok: bool = True,
    health: str = model.HEALTH_READY,
    receipt: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Transactional read-merge-render-publish isolated strictly inside `scopes/<scope>/`."""
    sc = model.validate_scope_id(scope)
    if not sc:
        return None
    sdir = model.scope_dir(cache_dir, sc, create=True)
    with model.publish_lock(sdir):
        floor = model.load_redacted_floor(sdir)
        prev = model.load_snapshot(cache_dir, scope=sc)
        combined: list[dict[str, Any]] = []
        keep_ids = preserve_active_ids or set()
        if prev and prev.get("scope") == sc:
            prev_items = [it for it in (prev.get("items") or []) if isinstance(it, dict)]
            if replace_scope_list:
                new_ids = {r.get("id") for r in new_rows if r.get("id")}
                for it in prev_items:
                    iid = it.get("id")
                    if iid in new_ids and (
                        it.get("redacted") is True
                        or it.get("status") in model.DONE_STATUSES
                        or it.get("status") in model.FAILED_STATUSES
                    ):
                        combined.append(it)
                    elif iid and iid not in new_ids and iid in keep_ids and it.get("status") in model.ACTIVE_STATUSES:
                        combined.append(it)
            else:
                combined.extend(prev_items)
        combined.extend(new_rows)
        enforced_rows, new_floor = model.apply_redacted_floor(combined, floor)
        if new_floor != floor:
            model.save_redacted_floor(sdir, new_floor)
        eff_receipt = receipt if receipt is not None else (prev.get("receipt") if isinstance(prev, dict) else None)
        seq = int((prev or {}).get("seq", 0)) + 1
        snap = model.build_snapshot(
            enforced_rows,
            source=source,
            scope=sc,
            generation=1,
            seq=seq,
            gateway_ok=gateway_ok,
            health=health,
            receipt=eff_receipt,
            redacted_floor=new_floor,
        )
        render.write_rendered_artifacts(snap, cache_dir=cache_dir, scope=sc)
        return snap


def publish_health_state(
    *,
    cache_dir: Path,
    scope: str,
    health: str,
    source: str = "health",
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
        replace_scope_list=False,
        gateway_ok=gw_ok,
        health=health,
    )


def record_upload_receipt(
    receipt_doc: dict[str, Any],
    *,
    cache_dir: Path | None = None,
    scope: str = "",
) -> dict[str, Any] | None:
    """Write a sanitized short-lived `asset_upload` receipt into HUD cache and bump wake.seq."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    sc = model.validate_scope_id(scope) or model.load_active_scope_id(cdir)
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
        replace_scope_list=False,
        gateway_ok=True,
        health=model.HEALTH_READY,
        receipt=proj,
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
    is_full_list = False
    for d in docs:
        if isinstance(d.get("jobs"), list):
            is_full_list = True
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
    snap = _publish_merged(
        new_rows,
        cache_dir=cdir,
        source=f"event:{short[:18]}",
        scope=sc,
        replace_scope_list=is_full_list,
        receipt=receipt,
    )
    if snap is not None:
        bump_wake_seq(cdir, sc)
    return snap


def _status_tool_for_item(item: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    jid = str(item.get("id") or "")
    svc = str(item.get("service") or "").lower()
    if not jid:
        return None
    if svc == "storyboard" or jid.startswith("sb-"):
        return ("storyboard_status", {"run_id": jid})
    if svc == "director" or jid.startswith("dir-"):
        return ("director_status", {"run_id": jid})
    if svc == "workflow" or jid.startswith("wf-"):
        return ("workflow_status", {"job_id": jid})
    if svc == "image" or jid.startswith("img-"):
        return ("image_status", {"job_id": jid})
    if svc == "video" or jid.startswith("vid-"):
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
    """Run one read-only jobs_list (+ active storyboard/truncated-job status) poll for `scope`."""
    res = client.call_tool("jobs_list", {"limit": JOBS_LIST_LIMIT})
    if res is None:
        return (False, None, allow_storyboard)
    rows = _extract_rows_from_doc(res, progress_unit="fraction")
    list_count = len(rows)
    seen_ids = {r.get("id") for r in rows if r.get("id")}

    prev = model.load_snapshot(cache_dir, scope=scope)
    prev_items = [it for it in (prev.get("items") or []) if isinstance(it, dict)] if (prev and prev.get("scope") == scope) else []
    preserve_active_ids: set[str] = set()

    # Protect in-flight jobs that fell outside jobs_list(limit=20) window!
    if list_count >= JOBS_LIST_LIMIT:
        missing_active = [
            it
            for it in prev_items
            if it.get("status") in model.ACTIVE_STATUSES
            and it.get("id")
            and it["id"] not in seen_ids
            and it.get("redacted") is not True
        ]
        for it in missing_active[:4]:
            iid = str(it["id"])
            probe = _status_tool_for_item(it)
            probed_doc = None
            if probe is not None:
                t_name, t_args = probe
                try:
                    probed_doc = client.call_tool(t_name, t_args)
                except PermanentAuthError as exc:
                    if exc.is_token_invalid:
                        raise
                    probed_doc = None
            if isinstance(probed_doc, dict):
                extra_rows = _extract_rows_from_doc(probed_doc, default_service=str(it.get("service") or ""), progress_unit="fraction")
                if extra_rows:
                    rows.extend(extra_rows)
                    seen_ids.update(r.get("id") for r in extra_rows if r.get("id"))
                    continue
            # Keep unconfirmed active job rather than silently evicting it during high queue volume
            preserve_active_ids.add(iid)

    sb_allowed = allow_storyboard
    if sb_allowed:
        sb_ids: set[str] = set(tracked_storyboards or ())
        for it in prev_items:
            if it.get("service") == "storyboard" and it.get("status") in model.ACTIVE_STATUSES:
                sb_ids.add(it["id"])
        for r in rows:
            if r.get("id", "").startswith("sb-") and r.get("status") in model.ACTIVE_STATUSES:
                sb_ids.add(r["id"])

        for run_id in sorted(sb_ids)[:4]:
            try:
                sb_doc = client.call_tool("storyboard_status", {"run_id": run_id})
            except PermanentAuthError as exc:
                if exc.is_token_invalid:
                    raise
                sb_allowed = False
                break
            if isinstance(sb_doc, dict):
                rows.extend(_extract_rows_from_doc(sb_doc, default_service="storyboard", progress_unit="fraction"))

    snap = _publish_merged(
        rows,
        cache_dir=cache_dir,
        source="poll",
        scope=scope,
        replace_scope_list=True,
        preserve_active_ids=preserve_active_ids,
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
    once: bool = False,
    activate: bool = True,
    parent_pid: int | None = None,
) -> int:
    """Acquire THIS scope's own flock (zero cross-scope lock contention!) and poll cleanly."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    scope = model.compute_scope_id(url, token)
    if not scope:
        return 2
    sdir = model.scope_dir(cdir, scope, create=True)
    if activate:
        model.set_active_scope_id(scope, cache_dir=cdir)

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

    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    client = StreamableMcpClient(url, token)
    backoff = ACTIVE_POLL_S
    last_active = time.monotonic()
    last_parent_check = time.monotonic()
    consec_failures = 0
    allow_storyboard = True
    watch_ppid = int(parent_pid) if isinstance(parent_pid, int) and parent_pid > 1 else None

    try:
        while not stop_flag["stop"]:
            if watch_ppid is not None and not once:
                if not _is_pid_alive(watch_ppid):
                    break
                last_parent_check = time.monotonic()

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
                publish_health_state(cache_dir=cdir, scope=scope, health=err_health, source="auth")
                return 1

            if once:
                if not ok:
                    publish_health_state(cache_dir=cdir, scope=scope, health=model.HEALTH_OFFLINE, source="poll")
                return 0 if ok else 1

            if ok and snap is not None:
                consec_failures = 0
                backoff = ACTIVE_POLL_S
                counts = snap.get("counts") or {}
                active = int(counts.get("running", 0)) + int(counts.get("queued", 0))
                if active > 0:
                    last_active = time.monotonic()
                    sleep_s = ACTIVE_POLL_S
                else:
                    # Re-check wake.seq before idle exit so a PreToolUse wake during poll_once is NEVER lost!
                    if _read_wake_seq(sdir) != wake_before:
                        last_active = time.monotonic()
                        continue
                    if time.monotonic() - last_active >= idle_exit_s:
                        break
                    sleep_s = IDLE_POLL_S
            else:
                consec_failures += 1
                if consec_failures >= 2:
                    publish_health_state(cache_dir=cdir, scope=scope, health=model.HEALTH_OFFLINE, source="poll")
                sleep_s = backoff
                backoff = min(MAX_BACKOFF_S, backoff * 2.0)

            deadline = time.monotonic() + sleep_s
            while time.monotonic() < deadline and not stop_flag["stop"]:
                if _read_wake_seq(sdir) != wake_before:
                    break
                cur_active = model.load_active_scope_id(cdir)
                if cur_active and cur_active != scope:
                    stop_flag["stop"] = True
                    break
                now_mono = time.monotonic()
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
    """Entry point reading JSON config `{url, token, idle_exit_s?, once?, activate?, parent_pid?}` from stdin."""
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
    cache_dir = Path(cfg["cache_dir"]) if cfg.get("cache_dir") else None
    raw_ppid = cfg.get("parent_pid")
    parent_pid = int(raw_ppid) if isinstance(raw_ppid, int) and not isinstance(raw_ppid, bool) and raw_ppid > 1 else None
    return run_syncd(
        url=url,
        token=token,
        cache_dir=cache_dir,
        idle_exit_s=idle_exit_s,
        once=bool(cfg.get("once", False)),
        activate=bool(cfg.get("activate", True)),
        parent_pid=parent_pid,
    )


if __name__ == "__main__":
    raise SystemExit(main_from_stdin())
