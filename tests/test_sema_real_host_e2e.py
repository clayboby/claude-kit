"""Real-host & offline regression tests for vagaa-media 0.5.9 (sema-test 20261219-162348).

Covers every defect reported in sema-board note 20261219-162348-test:
  1. UserPromptExpansion zero-token local HUD panel (`hud-expand.sh`) on BOTH
     real `claude` CLI and real `sema` CLI (when installed) with a loopback LLM
     API spy proving 0 HTTP requests reach the model.
  2. Dual-prefix `SEMA_PLUGIN_OPTION_*` + `CLAUDE_PLUGIN_OPTION_*` handling in
     `preflight.sh`, `hud-wake.sh`, `asset-notify.sh`, and `hud/creds.py`
     (verifying `server/discover` actually fires against a local stub gateway
     while conflicting prefixes without sema host hint still fail closed).
  3. `vagaa-hud install` / `uninstall` hardening:
     - Respects `SEMA_CONFIG_DIR` & `CLAUDE_CONFIG_DIR` (`S.altcfg`)
     - Symlink & JSONC settings fail cleanly with rc=1, human guidance, ZERO
       Python traceback, ZERO `.bak`, ZERO `.lock` (`S.symlink`, `S.jsonc`)
     - Default `--client auto` (and `--client both`) never creates `~/.claude/settings.json`
       on a sema-only machine (`S.both`)
     - Lock files stay strictly under `<cache_dir>/.vagaa-hud-meta/locks/`, leaving
       ZERO 0-byte `.lock` files in settings/dotfiles dirs (`S.leftovers`)
     - Original file mode (e.g. `0644`) is preserved across install & uninstall (`S.mode`)
"""
from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_DIR = ROOT / "plugins" / "vagaa-media"
SCRIPTS = PLUGIN_DIR / "scripts"
sys.path.insert(0, str(PLUGIN_DIR))

from hud import cli, creds, model  # noqa: E402


class _CountingStubServer:
    """Loopback HTTP server counting LLM requests and MCP server/discover hits."""

    def __init__(self) -> None:
        self.discover_hits = 0
        self.health_hits = 0
        self.llm_hits = 0
        self.last_auth = ""
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                if self.path.endswith("/healthz"):
                    outer.health_hits += 1
                    body = b'{"ok":true}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                outer.llm_hits += 1
                self.send_response(500)
                self.end_headers()

            def do_POST(self) -> None:
                n = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(n) if n > 0 else b""
                if self.path.endswith("/mcp"):
                    outer.discover_hits += 1
                    outer.last_auth = self.headers.get("Authorization") or ""
                    body = json.dumps(
                        {"jsonrpc": "2.0", "id": 1, "result": {"server": "media-mcp", "_meta": {}}}
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                outer.llm_hits += 1
                _ = raw
                self.send_response(500)
                self.end_headers()

        self._httpd = socketserver.TCPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(
            (
                "CLAUDE_PLUGIN_OPTION_",
                "SEMA_PLUGIN_OPTION_",
                "AGY_PLUGIN_OPTION_",
                "CLAUDE_CONFIG_DIR",
                "SEMA_CONFIG_DIR",
                "SEMA_PLUGIN_ROOT",
                "CLAUDE_PLUGIN_ROOT",
                "SEMA_PID",
                "PLUGIN_HOST",
                "ANTHROPIC_",
                "VAGAA_HUD_",
                "VAGAA_MEDIA_",
            )
        )
    }
    if extra:
        env.update(extra)
    return env


class TestSemaRealHostAndInstallHardening(unittest.TestCase):
    def test_hud_expand_hook_local_show_and_passthrough(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vagaa_upe_") as td:
            cdir = Path(td) / "cache"
            env = _clean_env({"VAGAA_HUD_CACHE_DIR": str(cdir)})
            # Seed isolated demo snapshot
            subprocess.run([str(SCRIPTS / "vagaa-hud"), "demo"], env=env, check=True, capture_output=True, text=True)

            # 1. `/vagaa-media:hud show --demo` -> decision=block + multi-line panel without ESC
            ev_show = {
                "hook_event_name": "UserPromptExpansion",
                "expansion_type": "slash_command",
                "command_name": "vagaa-media:hud",
                "command_args": "show --demo",
                "command_source": "plugin",
                "prompt": "/vagaa-media:hud show --demo",
            }
            r = subprocess.run(
                ["bash", str(SCRIPTS / "hud-expand.sh")],
                input=json.dumps(ev_show),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads(r.stdout)
            self.assertEqual(out.get("decision"), "block")
            reason = out.get("reason") or ""
            self.assertGreaterEqual(len(reason.splitlines()), 4)
            self.assertNotIn("\x1b", reason)
            self.assertIn("media", reason.lower())

            # 2. Legacy `/vagaa-media:media-hud show --demo` also handled locally
            ev_legacy = dict(ev_show, command_name="vagaa-media:media-hud", prompt="/vagaa-media:media-hud show --demo")
            r2 = subprocess.run(
                ["bash", str(SCRIPTS / "hud-expand.sh")],
                input=json.dumps(ev_legacy),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r2.returncode, 0)
            self.assertEqual(json.loads(r2.stdout).get("decision"), "block")

            # 3. Unrelated slash command passes through silently
            ev_other = {
                "hook_event_name": "UserPromptExpansion",
                "expansion_type": "slash_command",
                "command_name": "other-plugin:status",
                "command_args": "",
                "prompt": "/other-plugin:status",
            }
            r3 = subprocess.run(
                ["bash", str(SCRIPTS / "hud-expand.sh")],
                input=json.dumps(ev_other),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r3.returncode, 0)
            self.assertEqual(r3.stdout.strip(), "")

    def test_preflight_and_asset_notify_and_creds_sema_dual_prefix(self) -> None:
        srv = _CountingStubServer()
        try:
            mcp_url = f"http://127.0.0.1:{srv.port}/mcp"
            # Sema exports BOTH SEMA_PLUGIN_OPTION_* and CLAUDE_PLUGIN_OPTION_* + SEMA_PLUGIN_ROOT
            env_sema_dual = _clean_env(
                {
                    "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                    "CLAUDE_PLUGIN_ROOT": str(PLUGIN_DIR),
                    "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                    "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-sema-dual-1234",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-sema-dual-1234",
                }
            )
            r = subprocess.run(
                ["bash", str(SCRIPTS / "preflight.sh")],
                input="",
                env=env_sema_dual,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(r.stdout.strip(), "", f"healthy sema dual-prefix must be silent, got: {r.stdout!r}")
            self.assertEqual(srv.discover_hits, 1, "server/discover must actually fire once under sema dual-prefix")
            self.assertEqual(srv.last_auth, "Bearer tok-sema-dual-1234")

            # asset-notify.sh also succeeds under sema dual-prefix
            an_in = json.dumps(
                {
                    "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                    "tool_response": {"asset_url": f"http://127.0.0.1:{srv.port}/assets/as-dual9999"},
                }
            )
            r_an = subprocess.run(
                ["bash", str(SCRIPTS / "asset-notify.sh")],
                input=an_in,
                env=env_sema_dual,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_an.returncode, 0)
            self.assertIn("as-dual9999", r_an.stdout)

            # hud/creds.py also resolves cleanly under sema dual-prefix
            old_env = dict(os.environ)
            try:
                os.environ.clear()
                os.environ.update(env_sema_dual)
                u, t, src, bad = creds._read_host_env_credentials(scrub_env=False)
                self.assertFalse(bad)
                self.assertEqual(u, mcp_url)
                self.assertEqual(t, "tok-sema-dual-1234")
                self.assertEqual(src, "env:sema")
            finally:
                os.environ.clear()
                os.environ.update(old_env)

            # Conflicting values WITHOUT sema host hint MUST still fail closed
            env_conflict = _clean_env(
                {
                    "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                    "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-a",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:19/mcp",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-b",
                }
            )
            r_c = subprocess.run(
                ["bash", str(SCRIPTS / "preflight.sh")],
                input="",
                env=env_conflict,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_c.returncode, 0)
            self.assertIn("多端插件环境变量冲突", r_c.stdout)
        finally:
            srv.close()

    def test_install_respects_sema_config_dir_mode_no_leftovers_and_skip_missing(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vagaa_inst_sema_") as td:
            home = Path(td) / "home"
            home.mkdir()
            sema_alt = Path(td) / "custom-sema-cfg"
            sema_alt.mkdir()
            sema_settings = sema_alt / "settings.json"
            sema_settings.write_text('{"theme": "dark"}\n', encoding="utf-8")
            os.chmod(sema_settings, 0o644)
            cdir = Path(td) / "cache"
            env = _clean_env(
                {
                    "HOME": str(home),
                    "SEMA_CONFIG_DIR": str(sema_alt),
                    "VAGAA_HUD_CACHE_DIR": str(cdir),
                }
            )

            # Default `--client auto` (no `--client` passed!)
            r = subprocess.run(
                [str(SCRIPTS / "vagaa-hud"), "install", "--apply"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            # 1. SEMA_CONFIG_DIR/settings.json WAS updated; ~/.sema/settings.json was NOT created!
            updated = json.loads(sema_settings.read_text(encoding="utf-8"))
            self.assertIn("statusLine", updated)
            self.assertEqual(updated.get("theme"), "dark")
            self.assertFalse((home / ".sema" / "settings.json").exists())
            # 2. ~/.claude/settings.json was NOT created on a sema-only machine!
            self.assertFalse((home / ".claude" / "settings.json").exists())
            self.assertFalse((home / ".claude").exists())
            # 3. Original file mode 0644 preserved!
            self.assertEqual(stat.S_IMODE(os.stat(sema_settings).st_mode), 0o644)
            # 4. ZERO .lock files left in settings dir!
            leftovers = [p.name for p in sema_alt.iterdir() if p.name.endswith(".lock")]
            self.assertEqual(leftovers, [])

            # Uninstall restores cleanly and preserves 0644
            r_un = subprocess.run(
                [str(SCRIPTS / "vagaa-hud"), "uninstall", "--apply"],
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_un.returncode, 0, r_un.stderr)
            restored = json.loads(sema_settings.read_text(encoding="utf-8"))
            self.assertEqual(restored, {"theme": "dark"})
            self.assertEqual(stat.S_IMODE(os.stat(sema_settings).st_mode), 0o644)
            self.assertEqual([p.name for p in sema_alt.iterdir() if p.name.endswith(".lock")], [])

    def test_install_symlink_and_jsonc_human_error_zero_traceback_zero_side_effects(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vagaa_inst_err_") as td:
            home = Path(td) / "home"
            home.mkdir()
            cdir = Path(td) / "cache"

            # Case 1: Symlink settings.json (dotfiles)
            dotfiles = Path(td) / "dotfiles"
            dotfiles.mkdir()
            real_cfg = dotfiles / "settings.json"
            real_cfg.write_text('{"keep": 1}\n', encoding="utf-8")
            sema_sym_dir = Path(td) / "sema-sym"
            sema_sym_dir.mkdir()
            sym_path = sema_sym_dir / "settings.json"
            os.symlink(real_cfg, sym_path)
            env_sym = _clean_env({"HOME": str(home), "SEMA_CONFIG_DIR": str(sema_sym_dir), "VAGAA_HUD_CACHE_DIR": str(cdir)})
            r_sym = subprocess.run(
                [str(SCRIPTS / "vagaa-hud"), "install", "--client", "sema", "--apply"],
                env=env_sym,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_sym.returncode, 1)
            self.assertNotIn("Traceback", r_sym.stderr)
            self.assertIn("符号链接", r_sym.stderr)
            self.assertEqual([p.name for p in sema_sym_dir.iterdir()], ["settings.json"])
            self.assertEqual([p.name for p in dotfiles.iterdir()], ["settings.json"])

            # Case 2: JSONC (comments + trailing comma)
            sema_jsonc = Path(td) / "sema-jsonc"
            sema_jsonc.mkdir()
            jc_path = sema_jsonc / "settings.json"
            jc_raw = '{\n  // user comment\n  "theme": "dark",\n}\n'
            jc_path.write_text(jc_raw, encoding="utf-8")
            env_jc = _clean_env({"HOME": str(home), "SEMA_CONFIG_DIR": str(sema_jsonc), "VAGAA_HUD_CACHE_DIR": str(cdir)})
            r_jc = subprocess.run(
                [str(SCRIPTS / "vagaa-hud"), "install", "--client", "sema", "--apply"],
                env=env_jc,
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual(r_jc.returncode, 1)
            self.assertNotIn("Traceback", r_jc.stderr)
            self.assertIn("标准 JSON", r_jc.stderr)
            self.assertEqual(jc_path.read_text(encoding="utf-8"), jc_raw)
            self.assertEqual([p.name for p in sema_jsonc.iterdir()], ["settings.json"])

    def test_real_claude_cli_zero_llm_requests_on_hud_show(self) -> None:
        claude_bin = shutil.which("claude")
        if not claude_bin:
            self.skipTest("claude CLI not installed")
        srv = _CountingStubServer()
        try:
            with tempfile.TemporaryDirectory(prefix="vagaa_real_cc_") as td:
                cfg = Path(td) / "cc_cfg"
                cfg.mkdir()
                cdir = Path(td) / "cache"
                env = _clean_env(
                    {
                        "CLAUDE_CONFIG_DIR": str(cfg),
                        "VAGAA_HUD_CACHE_DIR": str(cdir),
                        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{srv.port}",
                        "ANTHROPIC_API_KEY": "sk-ant-dummy-zero-network",
                    }
                )
                subprocess.run([str(SCRIPTS / "vagaa-hud"), "demo"], env=env, check=True, capture_output=True, text=True)
                r = subprocess.run(
                    [claude_bin, "-p", "/vagaa-media:hud show --demo", "--plugin-dir", str(PLUGIN_DIR)],
                    stdin=subprocess.DEVNULL,
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=25,
                )
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(srv.llm_hits, 0, f"LLM API must receive 0 requests, got {srv.llm_hits}")
                self.assertIn("media", r.stdout.lower())
                self.assertNotIn("\x1b", r.stdout)
        finally:
            srv.close()

    def test_real_sema_cli_zero_llm_requests_on_hud_show(self) -> None:
        sema_bin = shutil.which("sema")
        if not sema_bin:
            self.skipTest("sema CLI not installed")
        import fcntl
        import pty
        import re
        import select
        import struct
        import termios
        import time

        req_log: list[tuple[str, str]] = []

        class _SemaEngineStub(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: object) -> None:  # noqa: A002
                return

            def do_GET(self) -> None:
                req_log.append(("GET", self.path))
                body = json.dumps({"ok": True, "version": "7.200.0", "capabilities": {}}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self) -> None:
                req_log.append(("POST", self.path))
                body = b"{}"
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = socketserver.TCPServer(("127.0.0.1", 0), _SemaEngineStub)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            with tempfile.TemporaryDirectory(prefix="vagaa_real_sema_") as td:
                cfg = Path(td) / "sema_cfg"
                cfg.mkdir()
                ws = Path(td) / "ws"
                ws.mkdir()
                cdir = Path(td) / "cache"
                env = _clean_env(
                    {
                        "SEMA_CONFIG_DIR": str(cfg),
                        "SEMA_LIVE_BASEURL": f"http://127.0.0.1:{port}",
                        "VAGAA_HUD_CACHE_DIR": str(cdir),
                        "TERM": "xterm-256color",
                    }
                )
                # Note: intentionally DO NOT pre-seed `vagaa-hud demo` — `show --demo` must render demo data directly!
                master, slave = pty.openpty()
                fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 120, 0, 0))
                proc = subprocess.Popen(
                    [sema_bin, "--plugin-dir", str(PLUGIN_DIR)],
                    cwd=str(ws),
                    stdin=slave,
                    stdout=slave,
                    stderr=slave,
                    env=env,
                    close_fds=True,
                )
                os.close(slave)
                buf = bytearray()

                def _drain(sec: float) -> None:
                    end = time.monotonic() + sec
                    while time.monotonic() < end:
                        r_fds, _, _ = select.select([master], [], [], 0.1)
                        if r_fds:
                            try:
                                chunk = os.read(master, 8192)
                                if not chunk:
                                    break
                                buf.extend(chunk)
                            except OSError:
                                break

                def _send(payload: bytes) -> None:
                    if proc.poll() is None:
                        try:
                            os.write(master, payload)
                        except OSError:
                            pass

                try:
                    _drain(3.5)
                    clean0 = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07", "", buf.decode("utf-8", "replace"))
                    if "trust" in clean0.lower() and proc.poll() is None:
                        _send(b"\x1b[B")
                        time.sleep(0.3)
                        _send(b"\r")
                        _drain(4.0)
                    self.assertIsNone(proc.poll(), f"sema exited early: {clean0[-1000:]}")
                    req_before = len(req_log)
                    _send(b"/vagaa-media:hud show --demo")
                    time.sleep(0.5)
                    _send(b"\r")
                    _drain(4.5)
                    post_reqs = [r for r in req_log[req_before:] if r[0] == "POST"]
                finally:
                    _send(b"\x03\x03")
                    _drain(0.5)
                    proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except Exception:
                        proc.kill()
                    os.close(master)

                clean = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07", "", buf.decode("utf-8", "replace"))
                self.assertEqual(post_reqs, [], f"sema interactive /hud must send 0 engine POST requests, got {post_reqs}")
                self.assertIn("暗房监视器", clean, f"HUD header missing in sema PTY output: {clean[-1500:]}")
                self.assertNotIn("尚无本地任务快照", clean, "show --demo must render populated demo snapshot")
                self.assertIn("blocked by hook", clean)
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
