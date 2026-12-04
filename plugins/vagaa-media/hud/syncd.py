"""Single-writer flock MCP session syncer & PostToolUse instant event ingester.

Security boundary:
- Credentials (`url`, `token`) are read ONCE from stdin JSON into memory and
  NEVER persisted to disk, NEVER passed in process argv, and NEVER re-exported.
- Zero external dependencies (Python 3 stdlib urllib + fcntl).
- Zero resident daemon: automatically exits when `parent_pid` terminates, when
  HUD mode switches to `off`, or when idle for `idle_exit_s`.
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
IDLE_POLL_S = 12.0
MAX_BACKOFF_S = 30.0
DEFAULT_IDLE_EXIT_S = 1800.0
REQUEST_TIMEOUT_S = 6.0
MAX_RESPONSE_BYTES = 2 * 1024 * 1024


def _parse_sse_json_messages(text: str) -> list[dict[str, Any]]:
    """Parse Streamable-HTTP SSE `data:` events into JSON objects."""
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


def unwrap_mcp_tool_payload(raw_result: Any) -> list[dict[str, Any]]:
    """Extract structured JSON dicts from an MCP tool result or hook tool_response."""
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
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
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
            if exc.code in (400, 404):
                self._session_id = None
            return (exc.code, None)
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
            if code in (400, 404) and attempt == 0:
                self._session_id = None
                continue
            if code < 200 or code >= 300 or not isinstance(doc, dict):
                return None
            if "error" in doc:
                return None
            res = doc.get("result")
            docs = unwrap_mcp_tool_payload(res)
            return docs[0] if docs else None
        return None


def _extract_rows_from_doc(doc: dict[str, Any], *, default_service: str = "") -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if isinstance(doc.get("jobs"), list):
        for raw in doc["jobs"]:
            if isinstance(raw, dict):
                row = model.project_job_row(raw, progress_unit="fraction")
                if row:
                    rows.append(row)
        return rows
    # Single job / storyboard / workflow status or submit/fetch response
    cand = dict(doc)
    if default_service and not cand.get("service"):
        cand["service"] = default_service
    row = model.project_job_row(cand, progress_unit="fraction")
    if row:
        rows.append(row)
    return rows


def ingest_tool_event(payload: dict[str, Any], *, cache_dir: Path | None = None) -> dict[str, Any] | None:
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
        new_rows.extend(_extract_rows_from_doc(d, default_service=svc))
    if not new_rows:
        return None

    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    prev = model.load_snapshot(cdir)
    merged_rows: list[dict[str, Any]] = []
    if prev and not is_full_list:
        for it in prev.get("items") or []:
            if isinstance(it, dict):
                merged_rows.append(it)
    merged_rows.extend(new_rows)

    gen = int((prev or {}).get("generation", 1))
    seq = int((prev or {}).get("seq", 0)) + 1
    snap = model.build_snapshot(merged_rows, source=f"event:{short[:18]}", generation=gen, seq=seq)
    render.write_rendered_artifacts(snap, cache_dir=cdir)
    _signal_running_syncd(cdir)
    return snap


def _signal_running_syncd(cache_dir: Path) -> None:
    raw = model.read_regular_file(cache_dir / "syncd.pid", max_bytes=64)
    if not raw:
        return
    try:
        pid = int(raw.strip())
    except ValueError:
        return
    if pid > 1 and pid != os.getpid():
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
    generation: int,
    seq: int,
    tracked_storyboards: set[str] | None = None,
) -> tuple[bool, dict[str, Any] | None]:
    """Run one read-only jobs_list (+ active storyboard_status) poll and atomically publish."""
    res = client.call_tool("jobs_list", {"limit": 20})
    if res is None:
        return (False, None)
    rows = _extract_rows_from_doc(res)

    # Enrich active storyboard runs (discovered from previous snapshot or tracked set)
    sb_ids: set[str] = set(tracked_storyboards or ())
    prev = model.load_snapshot(cache_dir)
    if prev:
        for it in prev.get("items") or []:
            if it.get("service") == "storyboard" and it.get("status") in model.ACTIVE_STATUSES:
                sb_ids.add(it["id"])
    for r in rows:
        if r.get("id", "").startswith("sb-") and r.get("status") in model.ACTIVE_STATUSES:
            sb_ids.add(r["id"])

    for run_id in sorted(sb_ids)[:4]:
        sb_doc = client.call_tool("storyboard_status", {"run_id": run_id})
        if isinstance(sb_doc, dict):
            sb_rows = _extract_rows_from_doc(sb_doc, default_service="storyboard")
            rows.extend(sb_rows)

    snap = model.build_snapshot(rows, source="poll", generation=generation, seq=seq, gateway_ok=True)
    render.write_rendered_artifacts(snap, cache_dir=cache_dir)
    return (True, snap)


def run_syncd(
    *,
    url: str,
    token: str,
    cache_dir: Path | None = None,
    parent_pid: int | None = None,
    idle_exit_s: float = DEFAULT_IDLE_EXIT_S,
    once: bool = False,
) -> int:
    """Acquire per-cache flock and poll until idle, parent exit, or HUD off."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    lock_path = cdir / "syncd.lock"
    if lock_path.is_symlink():
        return 1
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        os.close(lock_fd)
        # Another syncd is already running; wake it cleanly.
        _signal_running_syncd(cdir)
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
    client = StreamableMcpClient(url, token)
    generation = int(time.time())
    seq = 0
    backoff = ACTIVE_POLL_S
    last_active = time.monotonic()

    try:
        while not woke["stop"]:
            if not _pid_alive(parent_pid):
                break
            mcfg = model.load_mode(cdir)
            if mcfg.get("mode") == "off" and not once:
                break

            seq += 1
            ok, snap = poll_once(client, cache_dir=cdir, generation=generation, seq=seq)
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
                time.sleep(min(0.4, max(0.05, deadline - time.monotonic())))
        return 0
    finally:
        try:
            os.unlink(cdir / "syncd.pid")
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
    # Clear any inherited credentials immediately
    for k in list(os.environ.keys()):
        if "TOKEN" in k.upper() or "SECRET" in k.upper() or "PLUGIN_OPTION_" in k.upper():
            os.environ.pop(k, None)
    parent_pid = cfg.get("parent_pid")
    if parent_pid is not None:
        try:
            parent_pid = int(parent_pid)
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
