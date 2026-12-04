"""Single-writer flock MCP session syncer & PostToolUse instant event ingester.

Security & correctness invariants:
- Credentials (`url`, `token`) are read ONCE from stdin JSON into memory and
  NEVER persisted to disk, NEVER passed in process argv, and NEVER re-exported.
- Credentialed MCP HTTP requests disable automatic HTTP redirects so Authorization
  and Mcp-Session-Id headers can NEVER be forwarded to another origin.
- Non-secret scope + monotonic epoch fencing inside `publish_lock`: switching
  gateway or account immediately advances the epoch and clears old snapshots,
  so any slow in-flight poll from the previous account is dropped on commit.
- Permanent auth/scope errors: HTTP 401 stops the syncer immediately; storyboard-only
  403/forbidden disables storyboard enrichment for that scope without stopping jobs_list.
- Zero resident daemon: auto-exits after `idle_exit_s` with zero active jobs,
  when HUD mode switches to `off`, or when an explicit long-lived `parent_pid` exits.
"""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import signal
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
DEFAULT_IDLE_EXIT_S = 180.0
REQUEST_TIMEOUT_S = 6.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


class PermanentAuthError(RuntimeError):
    """Raised when the gateway permanently refuses credentials or required scope."""

    def __init__(self, message: str, *, status_code: int = 403, is_token_invalid: bool = False) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.is_token_invalid = is_token_invalid


class StaleEpochError(RuntimeError):
    """Raised when another scope/session took ownership while a poll was in flight."""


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
            raise PermanentAuthError("MCP initialize unauthorized (HTTP 401)", status_code=401, is_token_invalid=True)
        if code == 403:
            raise PermanentAuthError("MCP initialize forbidden (HTTP 403)", status_code=403, is_token_invalid=False)
        if code < 200 or code >= 300 or not isinstance(doc, dict) or "error" in doc:
            return False
        self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, expect_response=False)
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


def _unlink_artifacts_unlocked(cdir: Path) -> None:
    for fname in ("hud-snapshot.json", "statusline-mini.ansi", "statusline-ribbon.ansi", "statusline-stale.ansi", "modui-bundle.json"):
        try:
            os.unlink(cdir / fname)
        except OSError:
            pass


def _publish_merged(
    new_rows: list[dict[str, Any]],
    *,
    cache_dir: Path,
    source: str,
    scope: str,
    expected_epoch: int | None = None,
    replace_scope_list: bool = False,
    gateway_ok: bool = True,
) -> dict[str, Any]:
    """Single transactional read-merge-render-publish fenced by (scope, epoch) inside publish_lock."""
    with model.publish_lock(cache_dir) as cdir:
        cur_scope, cur_epoch = model.load_active_scope(cdir)
        if expected_epoch is not None:
            if cur_epoch != expected_epoch or (scope and cur_scope != scope):
                raise StaleEpochError(f"stale epoch {expected_epoch} vs active ({cur_scope}, {cur_epoch})")
        elif scope:
            if cur_scope != scope:
                cur_epoch = model.claim_active_scope(scope, cache_dir=cdir)
                _unlink_artifacts_unlocked(cdir)
                cur_scope = scope

        prev = model.load_snapshot(cdir)
        same_scope = bool(prev) and (not scope or not prev.get("scope") or prev.get("scope") == scope)
        combined: list[dict[str, Any]] = []
        if same_scope and prev:
            prev_items = [it for it in (prev.get("items") or []) if isinstance(it, dict)]
            if replace_scope_list:
                new_ids = {r.get("id") for r in new_rows if r.get("id")}
                for it in prev_items:
                    if it.get("id") in new_ids and (it.get("status") in model.DONE_STATUSES or it.get("status") in model.FAILED_STATUSES):
                        combined.append(it)
            else:
                combined.extend(prev_items)
        combined.extend(new_rows)
        gen = max(1, cur_epoch) if cur_epoch > 0 else int((prev or {}).get("generation", 1))
        seq = int((prev or {}).get("seq", 0)) + 1 if same_scope else 1
        snap = model.build_snapshot(
            combined,
            source=source,
            scope=scope or (prev or {}).get("scope", ""),
            generation=gen,
            seq=seq,
            gateway_ok=gateway_ok,
        )
        render.write_rendered_artifacts(snap, cache_dir=cdir)
        return snap


def ingest_tool_event(
    payload: dict[str, Any],
    *,
    cache_dir: Path | None = None,
    scope: str = "",
) -> dict[str, Any] | None:
    """Merge a PostToolUse event into the local atomic snapshot (<30 ms, zero network)."""
    if not isinstance(payload, dict):
        return None
    tool_name = str(payload.get("tool_name") or "")
    short = tool_name.split("__")[-1] if "__" in tool_name else tool_name
    svc = ""
    for prefix in ("video", "image", "music", "storyboard", "director", "workflow", "tts"):
        if short == prefix or short.startswith(prefix + "_"):
            svc = prefix
            break

    docs = unwrap_mcp_tool_payload(payload.get("tool_response"))
    if not docs:
        return None

    new_rows: list[dict[str, Any]] = []
    is_full_list = False
    for d in docs:
        if isinstance(d.get("jobs"), list):
            is_full_list = True
        new_rows.extend(_extract_rows_from_doc(d, default_service=svc, progress_unit="fraction"))
    if not new_rows:
        return None

    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    snap = _publish_merged(
        new_rows,
        cache_dir=cdir,
        source=f"event:{short[:18]}",
        scope=scope,
        replace_scope_list=is_full_list,
    )
    _signal_running_syncd(cdir, expected_scope=scope)
    return snap


def _read_running_syncd(cache_dir: Path) -> tuple[int | None, str]:
    raw_pid = model.read_regular_file(cache_dir / "syncd.pid", max_bytes=64)
    raw_scope = model.read_regular_file(cache_dir / "syncd.scope", max_bytes=64)
    pid = None
    if raw_pid:
        try:
            v = int(raw_pid.strip())
            if v > 1:
                pid = v
        except ValueError:
            pid = None
    return (pid, (raw_scope or "").strip())


def _signal_running_syncd(cache_dir: Path, *, expected_scope: str = "") -> None:
    pid, cur_scope = _read_running_syncd(cache_dir)
    if pid is None or pid == os.getpid():
        return
    if expected_scope and cur_scope and expected_scope != cur_scope:
        return
    try:
        os.kill(pid, signal.SIGUSR1)
    except OSError:
        pass


def _pid_alive(pid: int | None) -> bool:
    if pid is None or pid <= 1:
        return True
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def poll_once(
    client: StreamableMcpClient,
    *,
    cache_dir: Path,
    scope: str,
    expected_epoch: int,
    allow_storyboard: bool = True,
    tracked_storyboards: set[str] | None = None,
) -> tuple[bool, dict[str, Any] | None, bool]:
    """Run one read-only jobs_list (+ active storyboard_status) poll; returns `(ok, snap, allow_storyboard)`."""
    res = client.call_tool("jobs_list", {"limit": 20})
    if res is None:
        return (False, None, allow_storyboard)
    rows = _extract_rows_from_doc(res, progress_unit="fraction")

    sb_allowed = allow_storyboard
    if sb_allowed:
        sb_ids: set[str] = set(tracked_storyboards or ())
        prev = model.load_snapshot(cache_dir)
        if prev and (not scope or prev.get("scope") == scope):
            for it in prev.get("items") or []:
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
                # Storyboard-only scope refusal: disable storyboard enrichment for this scope
                sb_allowed = False
                break
            if isinstance(sb_doc, dict):
                rows.extend(_extract_rows_from_doc(sb_doc, default_service="storyboard", progress_unit="fraction"))

    snap = _publish_merged(
        rows,
        cache_dir=cache_dir,
        source="poll",
        scope=scope,
        expected_epoch=expected_epoch,
        replace_scope_list=True,
        gateway_ok=True,
    )
    return (True, snap, sb_allowed)


def run_syncd(
    *,
    url: str,
    token: str,
    cache_dir: Path | None = None,
    parent_pid: int | None = None,
    idle_exit_s: float = DEFAULT_IDLE_EXIT_S,
    once: bool = False,
) -> int:
    """Acquire per-cache flock with epoch-fenced scope isolation and poll cleanly."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    scope = model.compute_scope_id(url, token)

    # Atomically claim active scope & advance epoch immediately so any slow in-flight
    # poll from a previous account can NEVER overwrite snapshots after this instant!
    with model.publish_lock(cdir):
        prev_scope, _ = model.load_active_scope(cdir)
        my_epoch = model.claim_active_scope(scope, cache_dir=cdir)
        if prev_scope and prev_scope != scope:
            _unlink_artifacts_unlocked(cdir)

    lock_fd = model.open_lock_fd(cdir / "syncd.lock")
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        prev_pid, prev_scope = _read_running_syncd(cdir)
        if prev_scope == scope:
            os.close(lock_fd)
            _signal_running_syncd(cdir, expected_scope=scope)
            return 0
        if prev_pid is not None and prev_pid != os.getpid():
            try:
                os.kill(prev_pid, signal.SIGTERM)
            except OSError:
                pass
        acquired = False
        for _ in range(30):
            time.sleep(0.1)
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
                break
            except BlockingIOError:
                continue
        if not acquired:
            os.close(lock_fd)
            return 0

    woke = {"flag": False, "stop": False}

    def _on_wake(_signum: int, _frame: Any) -> None:
        woke["flag"] = True

    def _on_stop(_signum: int, _frame: Any) -> None:
        woke["stop"] = True

    signal.signal(signal.SIGUSR1, _on_wake)
    signal.signal(signal.SIGTERM, _on_stop)
    signal.signal(signal.SIGINT, _on_stop)

    model.atomic_write_text(cdir / "syncd.pid", f"{os.getpid()}\n", mode=0o600)
    model.atomic_write_text(cdir / "syncd.scope", f"{scope}\n", mode=0o600)
    client = StreamableMcpClient(url, token)
    backoff = ACTIVE_POLL_S
    last_active = time.monotonic()
    allow_storyboard = True

    try:
        while not woke["stop"]:
            if not _pid_alive(parent_pid):
                break
            cur_scope, cur_epoch = model.load_active_scope(cdir)
            if cur_epoch != my_epoch or cur_scope != scope:
                break
            mcfg = model.load_mode(cdir)
            if mcfg.get("mode") == "off" and not once:
                break

            try:
                ok, snap, allow_storyboard = poll_once(
                    client,
                    cache_dir=cdir,
                    scope=scope,
                    expected_epoch=my_epoch,
                    allow_storyboard=allow_storyboard,
                )
            except PermanentAuthError:
                return 1
            except StaleEpochError:
                return 0

            if once:
                return 0 if ok else 1

            if ok and snap is not None:
                backoff = ACTIVE_POLL_S
                counts = snap.get("counts") or {}
                active = int(counts.get("running", 0)) + int(counts.get("queued", 0))
                if active > 0:
                    last_active = time.monotonic()
                    sleep_s = ACTIVE_POLL_S
                else:
                    if time.monotonic() - last_active >= idle_exit_s:
                        break
                    sleep_s = IDLE_POLL_S
            else:
                sleep_s = backoff
                backoff = min(MAX_BACKOFF_S, backoff * 2.0)

            deadline = time.monotonic() + sleep_s
            woke["flag"] = False
            while time.monotonic() < deadline and not woke["flag"] and not woke["stop"]:
                if not _pid_alive(parent_pid):
                    woke["stop"] = True
                    break
                cur_scope, cur_epoch = model.load_active_scope(cdir)
                if cur_epoch != my_epoch or cur_scope != scope:
                    woke["stop"] = True
                    break
                time.sleep(min(0.4, max(0.05, deadline - time.monotonic())))
        return 0
    finally:
        # Only unlink pid/scope if we still own them
        cur_pid, _ = _read_running_syncd(cdir)
        if cur_pid == os.getpid():
            for fname in ("syncd.pid", "syncd.scope"):
                try:
                    os.unlink(cdir / fname)
                except OSError:
                    pass
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


def main_from_stdin() -> int:
    """Entry point reading JSON config `{url, token, parent_pid?, idle_exit_s?, once?}` from stdin."""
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
    parent_pid = cfg.get("parent_pid")
    if parent_pid is not None:
        try:
            parent_pid = int(parent_pid)
            if parent_pid <= 1:
                parent_pid = None
        except (TypeError, ValueError):
            parent_pid = None
    idle_exit_s = float(cfg.get("idle_exit_s") or DEFAULT_IDLE_EXIT_S)
    cache_dir = Path(cfg["cache_dir"]) if cfg.get("cache_dir") else None
    return run_syncd(
        url=url,
        token=token,
        cache_dir=cache_dir,
        parent_pid=parent_pid,
        idle_exit_s=idle_exit_s,
        once=bool(cfg.get("once", False)),
    )


if __name__ == "__main__":
    raise SystemExit(main_from_stdin())
