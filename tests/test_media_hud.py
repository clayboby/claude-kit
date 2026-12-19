"""Comprehensive offline unit & integration tests for vagaa-media CLI + Desktop HUD."""
from __future__ import annotations

import ast
import contextlib
import fcntl
import http.server
import io
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "vagaa-media"
sys.path.insert(0, str(PLUGIN_ROOT))

from hud import cli, companion, creds, model, render, syncd  # noqa: E402


class HudModelAndRenderTests(unittest.TestCase):
    def test_explicit_progress_units_never_guess_from_value(self):
        self.assertEqual(model.normalize_progress(0.68, unit="fraction"), 68)
        self.assertEqual(model.normalize_progress(1.0, unit="fraction"), 100)
        self.assertEqual(model.normalize_progress(0.68, unit="percent"), 1)
        self.assertEqual(model.normalize_progress(68, unit="percent"), 68)
        self.assertEqual(model.normalize_progress(2, unit="ratio", total=4), 50)
        self.assertIsNone(model.normalize_progress(2, unit="ratio", total=0))
        self.assertIsNone(model.normalize_progress(2, unit="ratio", total="nan"))
        self.assertIsNone(model.normalize_progress(2, unit="ratio", total="inf"))
        self.assertIsNone(model.normalize_progress("nan", unit="fraction"))
        self.assertIsNone(model.normalize_progress(0.5, unit="unknown"))
        self.assertIsNone(model.normalize_progress(True, unit="fraction"))
        rows = syncd._extract_rows_from_doc(
            {
                "jobs": [
                    {"job_id": "sb-bad", "service": "storyboard", "status": "running", "progress": {"done": 1, "total": "nan"}},
                    {"job_id": "vid-good", "service": "video", "status": "running", "progress": 0.5},
                ]
            }
        )
        self.assertEqual(len(rows), 2)
        by_id = {r["id"]: r for r in rows}
        self.assertIsNone(by_id["sb-bad"]["progress"])
        self.assertEqual(by_id["vid-good"]["progress"], 50)

    def test_privacy_allowlist_and_redacted_stripping(self):
        secret_job = {
            "job_id": "vid-0012",
            "service": "video",
            "preset": "i2v-hd",
            "status": "running",
            "progress": 0.5,
            "private": True,
            "prompt": "TOP SECRET FAMILY PROMPT MUST NOT PERSIST",
            "token": "sk-secret-token-must-not-persist",
            "url": "https://media.example.com/presigned?sig=abc123",
            "error": "upstream https://internal.example/foo failed\x1b[31m",
        }
        row = model.project_job_row(secret_job, progress_unit="fraction")
        self.assertIsNotNone(row)
        dumped = json.dumps(row, ensure_ascii=False)
        self.assertNotIn("TOP SECRET", dumped)
        self.assertNotIn("sk-secret-token", dumped)
        self.assertNotIn("sig=abc123", dumped)
        self.assertTrue(row["private"])

        redacted_row = model.project_job_row(
            {"job_id": "vid-9999", "service": "video", "preset": "secret-preset", "status": "running", "redacted": True}
        )
        self.assertTrue(redacted_row["redacted"])
        self.assertEqual(redacted_row["preset"], "")
        self.assertEqual(redacted_row["node"], "")
        self.assertIsNone(redacted_row["progress"])

    def test_storyboard_shot_deduplication_and_terminal_sticky(self):
        rows = [
            model.project_job_row(
                {
                    "job_id": "sb-04",
                    "service": "storyboard",
                    "status": "running",
                    "progress": {"done": 2, "total": 4, "eta_s": 80},
                    "shots": [
                        {"idx": 1, "status": "done", "job_id": "shot-1", "review_overall": 9.1},
                        {"idx": 2, "status": "running", "job_id": "shot-2"},
                    ],
                }
            ),
            model.project_job_row({"job_id": "shot-2", "service": "shot", "status": "running", "progress": 0.4}),
            model.project_job_row({"job_id": "vid-7", "service": "video", "status": "completed", "progress": 1.0, "updated_at": 200}),
            model.project_job_row({"job_id": "vid-7", "service": "video", "status": "running", "progress": 0.9, "updated_at": 210}),
        ]
        snap = model.build_snapshot([r for r in rows if r is not None], scope="demo", now=1000)
        self.assertEqual(snap["counts"]["running"], 1)
        self.assertEqual(snap["counts"]["completed"], 1)
        ids = {it["id"]: it["status"] for it in snap["items"]}
        self.assertNotIn("shot-2", ids)
        self.assertEqual(ids["vid-7"], "completed")

    def test_statusline_cjk_width_cap_and_auto_reveal(self):
        snap = model.demo_snapshot(now=2000)
        for mode in ("mini", "ribbon"):
            line = render.render_statusline(snap, mode=mode, auto_reveal=True, max_cols=72, color=True)
            self.assertTrue(line)
            self.assertLessEqual(render.display_width(line), 72)
            self.assertNotIn("\n", line)
            narrow = render.render_statusline(snap, mode=mode, auto_reveal=True, max_cols=36, color=True)
            self.assertLessEqual(render.display_width(narrow), 36)

        self.assertEqual(render.render_statusline(snap, mode="off", auto_reveal=True), "")

        idle_snap = model.build_snapshot(
            [model.project_job_row({"job_id": "img-1", "service": "image", "status": "completed", "progress": 1.0})],
            scope="demo",
            now=2000,
        )
        self.assertEqual(render.render_statusline(idle_snap, mode="mini", auto_reveal=True), "")
        self.assertIn("1 就绪", render.render_statusline(idle_snap, mode="mini", auto_reveal=False, color=False))

    def test_sema_modui_10174_surface_and_budget_compliance(self):
        snap = model.demo_snapshot(now=2000)
        term_trees = render.render_modui_bundle(snap, surface="terminal", mode="drawer", auto_reveal=True)
        desk_trees = render.render_modui_bundle(snap, surface="desktop", mode="drawer", auto_reveal=True)

        term_sites = {e["site"] for e in term_trees}
        desk_sites = {e["site"] for e in desk_trees}
        self.assertIn("AbovePrompt", term_sites)
        self.assertIn("ToolProgress", term_sites)
        self.assertIn("Pane", term_sites)
        self.assertNotIn("ToolProgress", desk_sites)
        self.assertIn("Placed", desk_sites)
        self.assertIn("Pane", desk_sites)

        def walk(node, depth=1):
            self.assertLessEqual(depth, render.MOD_UI_MAX_DEPTH)
            if isinstance(node, dict):
                self.assertIn(node.get("type"), render.MOD_UI_ELEMENTS_ALLOWED)
                for ch in node.get("children") or []:
                    walk(ch, depth + 1)

        for entry in term_trees + desk_trees:
            walk(entry["tree"])
            nodes, depth, chars = render._count_tree_stats(entry["tree"])
            self.assertLessEqual(nodes, render.MOD_UI_MAX_NODES)
            self.assertLessEqual(depth, render.MOD_UI_MAX_DEPTH)
            if entry["site"] == "Placed":
                self.assertLessEqual(chars, render.MOD_UI_PLACED_MAX_UTF16)
            elif entry["site"] == "Pane":
                self.assertLessEqual(chars, render.MOD_UI_PANE_MAX_UTF16)


class HudHotPathAndPermissionsTests(unittest.TestCase):
    def test_posix_statusline_hot_path_fresh_stale_off_wrap_and_symlink_refusal(self):
        line_script = str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            cfg = model.save_mode(mode="ribbon", auto_reveal=True, cache_dir=cdir)
            model.set_active_scope_id("demo", cache_dir=cdir)
            render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir, scope="demo", mode_cfg=cfg)

            sdir = model.scope_dir(cdir, "demo", create=False)
            self.assertEqual(stat.S_IMODE(os.lstat(cdir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(sdir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(sdir / "hud-snapshot.json").st_mode), 0o600)

            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VAGAA_HUD_CACHE_DIR": str(cdir)}

            res = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("SB04", res.stdout)
            latencies = []
            for _ in range(5):
                t0 = time.perf_counter()
                r = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
                latencies.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(r.returncode, 0)
            latencies.sort()
            self.assertLess(latencies[2], 80.0, f"median hot path unexpectedly slow: {latencies}")

            env_wrap = dict(env, VAGAA_HUD_WRAP_CMD="printf 'user-branch'")
            res_wrap = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env_wrap, timeout=5)
            self.assertEqual(res_wrap.returncode, 0)
            self.assertIn("user-branch │ ", res_wrap.stdout)
            self.assertIn("SB04", res_wrap.stdout)

            # M4: Persisted absolute timestamps in statusline-meta.env control 15s stale / 60s expiry
            render.write_rendered_artifacts(model.demo_snapshot(now=time.time() - 25), cache_dir=cdir, scope="demo", mode_cfg=cfg)
            res_stale = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("上次状态", res_stale.stdout)

            render.write_rendered_artifacts(model.demo_snapshot(now=time.time() - 90), cache_dir=cdir, scope="demo", mode_cfg=cfg)
            res_exp = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(res_exp.stdout.strip(), "")

            model.save_mode(mode="off", cache_dir=cdir)
            render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir, scope="demo", mode_cfg=cfg)
            res_off = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(res_off.stdout.strip(), "")

            sym = Path(tmp) / "symcache"
            sym.symlink_to(cdir)
            res_sym = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=dict(env, VAGAA_HUD_CACHE_DIR=str(sym)), timeout=5)
            self.assertEqual(res_sym.returncode, 0)
            self.assertEqual(res_sym.stdout.strip(), "")


class HudSyncAndCompanionTests(unittest.TestCase):
    def test_syncd_polls_loopback_mcp_and_writes_zero_secrets(self):
        secret = "tok-never-write-to-disk-998877"
        seen_auth = []

        class StubMcp(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization"))
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                method = req.get("method")
                if method == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", "sess-stub-1")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                elif method == "tools/call":
                    tool = req["params"]["name"]
                    if tool == "jobs_list":
                        res = {
                            "structuredContent": {
                                "jobs": [
                                    {"job_id": "vid-live-42", "service": "video", "preset": "wan-hd", "status": "running", "progress": 0.44, "eta_s": 51, "private": True},
                                    {"job_id": "sb-live-09", "service": "storyboard", "preset": "4shot", "status": "running", "progress": 0.5, "private": False},
                                ]
                            }
                        }
                    else:
                        res = {
                            "structuredContent": {
                                "run_id": "sb-live-09",
                                "status": "running",
                                "progress": {"done": 2, "total": 4, "eta_s": 70},
                                "shots": [
                                    {"idx": 1, "status": "done", "job_id": "sh-1", "review_overall": 9.4},
                                    {"idx": 2, "status": "running", "job_id": "sh-2"},
                                ],
                            }
                        }
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), StubMcp)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cdir = Path(tmp) / "cache"
                model.save_mode(mode="mini", cache_dir=cdir)
                rc = syncd.run_syncd(url=f"http://127.0.0.1:{port}/mcp", token=secret, cache_dir=cdir, once=True)
                self.assertEqual(rc, 0)
                self.assertIn(f"Bearer {secret}", seen_auth)
                snap = model.load_snapshot(cdir)
                self.assertIsNotNone(snap)
                self.assertEqual(snap["counts"]["running"], 2)
                for fp in cdir.rglob("*"):
                    if fp.is_file():
                        self.assertNotIn(secret, fp.read_text(encoding="utf-8", errors="replace"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hud_wake_posttooluse_is_isolated_per_scope_and_never_steals_active(self):
        wake = str(PLUGIN_ROOT / "scripts" / "hud-wake.sh")
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="mini", cache_dir=cdir)
            scope_a = model.compute_scope_id("https://gw-a.example.com/mcp", "tok-a")
            scope_b = model.compute_scope_id("https://gw-b.example.com/mcp", "tok-b")
            # Active scope is B with vid-b
            model.set_active_scope_id(scope_b, cache_dir=cdir)
            syncd.ingest_tool_event(
                {"tool_name": "mcp__media__video_fetch", "tool_response": {"job_id": "vid-b", "status": "completed"}},
                cache_dir=cdir,
                scope=scope_b,
            )

            # Late PostToolUse from Account A via real hud-wake.sh MUST write ONLY into scopes/<scope_a>/
            # and NEVER touch active-scope (remains scope_b) or Account B's snapshot!
            payload = {
                "hook_event_name": "PostToolUse",
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                "tool_response": {
                    "structuredContent": {
                        "job_id": "vid-late-a",
                        "service": "video",
                        "preset": "i2v-5s",
                        "status": "completed",
                    }
                },
            }
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "https://gw-a.example.com/mcp",
                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-a",
            }
            res = subprocess.run(["/bin/bash", wake, "post"], input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "")

            self.assertEqual(model.load_active_scope_id(cdir), scope_b)
            self.assertEqual([it["id"] for it in model.load_snapshot(cdir)["items"]], ["vid-b"])
            self.assertEqual([it["id"] for it in model.load_snapshot(cdir, scope=scope_a)["items"]], ["vid-late-a"])

            # Malformed/empty stdin on explicit `post` mode MUST STILL NEVER steal active-scope!
            res_bad = subprocess.run(["/bin/bash", wake, "post"], input="{not-json", text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(res_bad.returncode, 0, res_bad.stderr)
            self.assertEqual(model.load_active_scope_id(cdir), scope_b)

            # Same origin with different paths MUST produce distinct scopes
            self.assertNotEqual(
                model.compute_scope_id("https://gw.example.com/mcp-a", "same-tok"),
                model.compute_scope_id("https://gw.example.com/mcp-b", "same-tok"),
            )

    def test_companion_post_only_launch_sessionstorage_refresh_and_relaunch(self):
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", companion.COMPANION_HTML, re.S | re.I)
        self.assertEqual(len(scripts), 1)
        node_bin = subprocess.run(["which", "node"], capture_output=True, text=True).stdout.strip()
        if node_bin:
            with tempfile.NamedTemporaryFile("w", suffix=".js", delete=True) as fh:
                fh.write(scripts[0])
                fh.flush()
                chk = subprocess.run([node_bin, "--check", fh.name], capture_output=True, text=True)
                self.assertEqual(chk.returncode, 0, chk.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="mini", cache_dir=cdir)
            model.set_active_scope_id("demo", cache_dir=cdir)
            render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir, scope="demo")
            srv, tok = companion.create_server(cache_dir=cdir, port=0)
            port = srv.server_address[1]
            ctrl_secret = getattr(srv, "control_secret")
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                # 1. Anonymous /api/state and /events MUST fail 401
                for ep in ("/api/state", "/events"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_anon:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=3)
                    self.assertEqual(ctx_anon.exception.code, 401, ep)
                    ctx_anon.exception.close()

                # 2. GET /?token=<tok> MUST be refused (400) and MUST NOT consume tok!
                with self.assertRaises(urllib.error.HTTPError) as ctx_getq:
                    urllib.request.urlopen(f"http://127.0.0.1:{port}/?token={tok}", timeout=3)
                self.assertEqual(ctx_getq.exception.code, 400)
                ctx_getq.exception.close()

                # 3. GET / serves secret-free static shell (for F5 refresh) with anti-framing headers & NO token
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=3) as r_shell:
                    self.assertEqual(r_shell.status, 200)
                    self.assertIsNone(r_shell.headers.get("Set-Cookie"))
                    self.assertEqual(r_shell.headers.get("X-Frame-Options"), "DENY")
                    self.assertIn("frame-ancestors 'none'", r_shell.headers.get("Content-Security-Policy") or "")
                    shell_body = r_shell.read().decode("utf-8")
                    self.assertNotIn(tok, shell_body)
                    self.assertNotIn(ctrl_secret, shell_body)
                    self.assertNotIn("sb-demo-04", shell_body)

                # 4. POST /launch redeems one-time tok -> stores session token in sessionStorage & redirects to /
                launch_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/launch",
                    data=f"token={tok}".encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST",
                )
                with urllib.request.urlopen(launch_req, timeout=3) as r_boot:
                    self.assertEqual(r_boot.status, 200)
                    self.assertIsNone(r_boot.headers.get("Set-Cookie"))
                    boot_body = r_boot.read().decode("utf-8")
                m_tok = re.search(r"sessionStorage\.setItem\('vagaa_hud_tok',\"([^\"]+)\"\)", boot_body)
                self.assertIsNotNone(m_tok)
                sess_tok = m_tok.group(1)
                self.assertNotEqual(sess_tok, tok)

                # 5. Reusing launch token fails 401
                with self.assertRaises(urllib.error.HTTPError) as ctx_reuse:
                    urllib.request.urlopen(launch_req, timeout=3)
                self.assertEqual(ctx_reuse.exception.code, 401)
                ctx_reuse.exception.close()

                # 6. POST /api/relaunch requires control secret (403 without; 200 mints fresh launch token!)
                bad_relaunch = urllib.request.Request(f"http://127.0.0.1:{port}/api/relaunch", data=b"{}", method="POST")
                with self.assertRaises(urllib.error.HTTPError) as ctx_rbad:
                    urllib.request.urlopen(bad_relaunch, timeout=3)
                self.assertEqual(ctx_rbad.exception.code, 403)
                ctx_rbad.exception.close()

                model.atomic_write_text(
                    cdir / "companion.json",
                    json.dumps({"pid": os.getpid(), "port": port, "control_secret": ctrl_secret}) + "\n",
                    mode=0o600,
                )
                # Concurrent relaunches even with bogus HTTP_PROXY env MUST BOTH succeed with distinct launchers & tokens!
                old_proxy = os.environ.get("HTTP_PROXY")
                os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
                try:
                    relaunch_uri_1 = companion.try_relaunch_existing(cdir)
                    relaunch_uri_2 = companion.try_relaunch_existing(cdir)
                finally:
                    if old_proxy is None:
                        os.environ.pop("HTTP_PROXY", None)
                    else:
                        os.environ["HTTP_PROXY"] = old_proxy
                self.assertIsNotNone(relaunch_uri_1)
                self.assertIsNotNone(relaunch_uri_2)
                self.assertNotEqual(relaunch_uri_1, relaunch_uri_2)
                for uri in (relaunch_uri_1, relaunch_uri_2):
                    lp = Path(urllib.parse.unquote(urllib.parse.urlparse(uri).path))
                    self.assertTrue(lp.is_file(), f"missing launcher {lp}")
                    launcher_html = lp.read_text(encoding="utf-8")
                    m_new = re.search(r"value='([^']+)'", launcher_html)
                    self.assertIsNotNone(m_new)
                    new_launch_tok = m_new.group(1)
                    self.assertNotEqual(new_launch_tok, tok)
                    re_req = urllib.request.Request(
                        f"http://127.0.0.1:{port}/launch",
                        data=f"token={new_launch_tok}".encode("utf-8"),
                        headers={"Content-Type": "application/x-www-form-urlencoded"},
                        method="POST",
                    )
                    with urllib.request.urlopen(re_req, timeout=3) as r_boot2:
                        self.assertEqual(r_boot2.status, 200)

                # 7. Authenticated /api/state & /api/mode (with exact Origin check)
                req_state = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"X-HUD-Token": sess_tok})
                with urllib.request.urlopen(req_state, timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    st = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(st["mode_cfg"]["mode"], "mini")
                    self.assertEqual(st["snapshot"]["counts"]["running"], 2)

                wrong_origin = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/mode",
                    data=b'{"mode":"drawer"}',
                    headers={"Content-Type": "application/json", "X-HUD-Token": sess_tok, "Origin": f"http://127.0.0.1:{port + 1}"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(wrong_origin, timeout=3)
                self.assertEqual(ctx2.exception.code, 403)
                ctx2.exception.close()

                good_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/mode",
                    data=b'{"mode":"drawer","theme":"light"}',
                    headers={"Content-Type": "application/json", "X-HUD-Token": sess_tok, "Origin": f"http://127.0.0.1:{port}"},
                    method="POST",
                )
                with urllib.request.urlopen(good_req, timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    out = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(out["mode_cfg"]["mode"], "drawer")
                    self.assertEqual(out["mode_cfg"]["theme"], "light")
                self.assertEqual(model.load_mode(cdir)["mode"], "drawer")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_install_uninstall_exact_ownership_and_sibling_script_protection(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            cc_cfg = Path(tmp) / "claude-settings.json"
            sema_cfg = Path(tmp) / "sema-settings.json"
            orig_cc_sl = {"type": "command", "command": "my-prompt-status", "padding": 3}
            cc_cfg.write_text(json.dumps({"statusLine": orig_cc_sl, "keep": 1}), encoding="utf-8")
            sema_cfg.write_text(json.dumps({"keep": 2}), encoding="utf-8")

            rep_dry = cli.install_statusline(
                clients=["claude", "sema"], apply=False, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertFalse(rep_dry[0]["applied"])
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], orig_cc_sl)

            cli.install_statusline(
                clients=["claude", "sema"], apply=True, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertTrue((Path(tmp) / "claude-settings.json.vagaa-hud.bak").exists())
            cc_after1 = json.loads(cc_cfg.read_text())
            self.assertIn("VAGAA_HUD_WRAP_CMD=my-prompt-status", cc_after1["statusLine"]["command"])
            self.assertEqual(cc_after1["statusLine"]["padding"], 3)

            # Repeated install preserves wrapped command
            cli.install_statusline(
                clients=["claude", "sema"], apply=True, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertIn("VAGAA_HUD_WRAP_CMD=my-prompt-status", json.loads(cc_cfg.read_text())["statusLine"]["command"])

            cli.uninstall_statusline(
                clients=["claude", "sema"], apply=True, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], orig_cc_sl)
            self.assertNotIn("statusLine", json.loads(sema_cfg.read_text()))

            # User manually swaps to a new statusLine, reinstalls + uninstalls -> restores new object
            replaced_sl = {"type": "command", "command": "newer-custom-bar", "padding": 5}
            cc_cfg.write_text(json.dumps({"statusLine": replaced_sl, "keep": 1}), encoding="utf-8")
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], replaced_sl)

            # External script in ANOTHER directory sharing `scripts/vagaa-hud-line` MUST NOT be treated as plugin-managed!
            ext_sl = {"type": "command", "command": "/other/plugin/scripts/vagaa-hud-line"}
            cc_cfg.write_text(json.dumps({"statusLine": ext_sl, "keep": 1}), encoding="utf-8")
            rep_un = cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertEqual(rep_un[0]["status"], "unchanged")
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], ext_sl)
            # Installing over it wraps it cleanly instead of clobbering it
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertIn("VAGAA_HUD_WRAP_CMD=/other/plugin/scripts/vagaa-hud-line", json.loads(cc_cfg.read_text())["statusLine"]["command"])
            cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], ext_sl)

    def test_redaction_watermark_persists_across_empty_polls_and_isolated_python(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="mini", cache_dir=cdir)
            sc = "scope-red"
            model.set_active_scope_id(sc, cache_dir=cdir)

            # 1. Job is redacted at t=105
            syncd._publish_merged(
                [model.project_job_row({"job_id": "vid-priv-1", "service": "video", "status": "running", "redacted": True, "updated_at": 105})],
                cache_dir=cdir,
                source="poll",
                scope=sc,
                replace_scope_list=True,
            )
            # 2. Job temporarily leaves the 20-item poll window (empty poll)
            syncd._publish_merged([], cache_dir=cdir, source="poll", scope=sc, replace_scope_list=True)
            # 3. Stale non-redacted row (t=100 <= watermark 105) arrives later -> MUST remain redacted!
            syncd._publish_merged(
                [
                    model.project_job_row(
                        {"job_id": "vid-priv-1", "service": "video", "preset": "secret-p", "node": "gpu1", "status": "completed", "asset_id": "as-123456", "updated_at": 100}
                    )
                ],
                cache_dir=cdir,
                source="poll",
                scope=sc,
                replace_scope_list=True,
            )
            it = model.load_snapshot(cdir, scope=sc)["items"][0]
            self.assertTrue(it["redacted"])
            self.assertEqual(it["preset"], "")
            self.assertEqual(it["node"], "")
            self.assertEqual(it["asset_id"], "")

            # 3b. >512 redacted IDs never evict entry #1
            sdir_red = model.scope_dir(cdir, sc, create=False)
            big_floor = {f"vid-hist-{i}": float(i + 1) for i in range(600)}
            model.save_redacted_floor(sdir_red, big_floor)
            loaded_floor = model.load_redacted_floor(sdir_red)
            self.assertEqual(len(loaded_floor), 600)
            self.assertEqual(loaded_floor["vid-hist-0"], 1.0)

            # 4. Empty scope event is strictly rejected (never creates anonymous snapshot)
            self.assertIsNone(
                syncd.ingest_tool_event({"tool_name": "mcp__media__video_submit", "tool_response": {"job_id": "vid-anon", "status": "running"}}, cache_dir=cdir, scope="")
            )

            # 5. Malicious hud.py in untrusted CWD MUST NOT execute under hud-wake.sh (python3 -I)
            evil_dir = Path(tmp) / "untrusted-cwd"
            evil_dir.mkdir()
            marker = evil_dir / "pwned.txt"
            (evil_dir / "hud.py").write_text(f"open({str(marker)!r}, 'w').write('bad')\n", encoding="utf-8")
            wake = str(PLUGIN_ROOT / "scripts" / "hud-wake.sh")
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "https://gw.example.com/mcp",
                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-1",
            }
            payload = {"hook_event_name": "PostToolUse", "tool_name": "mcp__media__video_fetch", "tool_response": {"job_id": "vid-safe", "status": "completed"}}
            r_wake = subprocess.run(["/bin/bash", wake], input=json.dumps(payload), text=True, capture_output=True, cwd=str(evil_dir), env=env, timeout=10)
            self.assertEqual(r_wake.returncode, 0, r_wake.stderr)
            self.assertFalse(marker.exists(), "untrusted CWD hud.py was imported!")

    def test_no_redirect_initialized_503_retry_no_os_kill_and_403_stop(self):
        # 1. Structural guarantee: syncd.py AST contains ZERO .kill() calls
        tree = ast.parse((PLUGIN_ROOT / "hud" / "syncd.py").read_text(encoding="utf-8"))
        kill_calls = [n for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "kill"]
        self.assertEqual(kill_calls, [])

        # 2. StreamableMcpClient refuses 302 redirects (never forwards Bearer)
        redir_hits = []

        class RedirHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                if self.path == "/mcp":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/steal")
                    self.end_headers()
                else:
                    redir_hits.append(self.headers.get("Authorization"))
                    self.send_response(200)
                    self.end_headers()

        srv1 = http.server.HTTPServer(("127.0.0.1", 0), RedirHandler)
        th1 = threading.Thread(target=srv1.serve_forever, daemon=True)
        th1.start()
        try:
            cli_mcp = syncd.StreamableMcpClient(f"http://127.0.0.1:{srv1.server_address[1]}/mcp", "tok-no-redirect")
            self.assertFalse(cli_mcp.ensure_initialized())
            self.assertEqual(redir_hits, [])
        finally:
            srv1.shutdown()
            srv1.server_close()

        # 3. Transient 503 on notifications/initialized clears session_id so next attempt retries cleanly
        init_calls = {"n": 0}

        class FlakyInitHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                if req.get("method") == "initialize":
                    init_calls["n"] += 1
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", f"sess-{init_calls['n']}")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                else:
                    self.send_response(503 if init_calls["n"] == 1 else 202)
                    self.end_headers()

        srv2 = http.server.HTTPServer(("127.0.0.1", 0), FlakyInitHandler)
        th2 = threading.Thread(target=srv2.serve_forever, daemon=True)
        th2.start()
        try:
            cli2 = syncd.StreamableMcpClient(f"http://127.0.0.1:{srv2.server_address[1]}/mcp", "tok-flaky")
            self.assertFalse(cli2.ensure_initialized())
            self.assertIsNone(cli2._session_id)
            self.assertTrue(cli2.ensure_initialized())
            self.assertEqual(init_calls["n"], 2)
        finally:
            srv2.shutdown()
            srv2.server_close()

        # 4. Permanent 403 exits run_syncd immediately
        class DenyHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                self.send_response(403)
                self.end_headers()

        srv3 = http.server.HTTPServer(("127.0.0.1", 0), DenyHandler)
        th3 = threading.Thread(target=srv3.serve_forever, daemon=True)
        th3.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cdir = Path(tmp) / "cache"
                model.save_mode(mode="mini", cache_dir=cdir)
                t0 = time.monotonic()
                rc = syncd.run_syncd(url=f"http://127.0.0.1:{srv3.server_address[1]}/mcp", token="tok-denied", cache_dir=cdir, once=False)
                self.assertEqual(rc, 1)
                self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            srv3.shutdown()
            srv3.server_close()

        # 5. PreToolUse covers full media tools and PostToolUse has 2 orthogonal groups
        hooks = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(len(hooks["PostToolUse"]), 2)
        pre_pat = re.compile(hooks["PreToolUse"][0]["matcher"])
        post_hud_pat = re.compile(hooks["PostToolUse"][1]["matcher"])
        for t in (
            "video_submit",
            "image_submit",
            "image_edit",
            "image_upscale",
            "video_upscale",
            "video_interpolate",
            "character_swap",
            "motion_animate",
            "asset_upload",
            "asset_again",
            "storyboard_run",
            "job_wait",
            "jobs_list",
            "image_status",
            "workflow_status",
        ):
            self.assertIsNotNone(pre_pat.search("mcp__plugin_vagaa-media_media__" + t), f"pre:{t}")
            self.assertIsNotNone(post_hud_pat.search("mcp__plugin_vagaa-media_media__" + t), f"post:{t}")

    def test_install_apply_initializes_mode_trampoline_refresh_interval_and_first_frame(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            cc_cfg = Path(tmp) / "claude-settings.json"
            cc_cfg.write_text(json.dumps({"keep": True}), encoding="utf-8")

            rep = cli.install_statusline(
                clients=["claude"],
                apply=True,
                settings_override={"claude": cc_cfg},
                cache_dir=cdir,
            )
            self.assertTrue(rep[0]["applied"])

            # 1. hud-mode.env initialized to ribbon + auto_reveal=0
            cfg = model.load_mode(cdir)
            self.assertEqual(cfg["mode"], "ribbon")
            self.assertFalse(cfg["auto_reveal"])
            self.assertTrue((cdir / "hud-mode.env").is_file())

            # 2. Versionless trampoline exists, regular file, 0700, non-symlink
            tramp = cli.trampoline_path(cdir)
            self.assertTrue(tramp.is_file())
            self.assertFalse(tramp.is_symlink())
            self.assertEqual(stat.S_IMODE(os.lstat(tramp).st_mode), 0o700)

            # 3. settings.json points to versionless trampoline with refreshInterval=2
            sdoc = json.loads(cc_cfg.read_text(encoding="utf-8"))
            self.assertEqual(sdoc["statusLine"]["command"], str(tramp))
            self.assertEqual(sdoc["statusLine"]["refreshInterval"], 2)

            # 4. Immediate first frame visible (<1s, BEFORE any MCP call!) & fast warm hot path
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "VAGAA_HUD_NO_SELF_WAKE": "1",
            }
            r0 = subprocess.run([str(tramp)], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(r0.returncode, 0, r0.stderr)
            self.assertIn("media 就绪", r0.stdout)
            latencies = []
            for _ in range(5):
                t0 = time.perf_counter()
                rw = subprocess.run([str(tramp)], input="{}", text=True, capture_output=True, env=env, timeout=5)
                latencies.append((time.perf_counter() - t0) * 1000.0)
                self.assertEqual(rw.returncode, 0)
                self.assertIn("media 就绪", rw.stdout)
            latencies.sort()
            self.assertLess(latencies[2], 80.0, f"median trampoline hot path too slow: {latencies}")

            # 5. Existing user preference in hud-mode.env is preserved on re-install
            model.save_mode(mode="mini", auto_reveal=True, cache_dir=cdir)
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            cfg2 = model.load_mode(cdir)
            self.assertEqual(cfg2["mode"], "mini")
            self.assertTrue(cfg2["auto_reveal"])

    def test_cross_version_upgrade_no_nesting_and_sessionstart_trampoline_self_heal(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache"
            cc_cfg = base / "claude-settings.json"
            old_versioned = "/Users/example/.claude/plugins/cache/claude-kit/vagaa-media/0.5.2/scripts/vagaa-hud-line"
            cc_cfg.write_text(
                json.dumps({"statusLine": {"type": "command", "command": f"VAGAA_HUD_WRAP_CMD='git-branch' {old_versioned}"}}),
                encoding="utf-8",
            )

            # Installing over historical 0.5.2 path MUST NOT double-wrap 0.5.2 into VAGAA_HUD_WRAP_CMD!
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            cmd = json.loads(cc_cfg.read_text(encoding="utf-8"))["statusLine"]["command"]
            self.assertNotIn("0.5.2", cmd)
            self.assertIn("VAGAA_HUD_WRAP_CMD=git-branch", cmd)
            self.assertIn(str(cli.trampoline_path(cdir)), cmd)

            # Simulate SessionStart from a newer plugin checkout (0.5.6 copy) -> current-plugin-root auto-heals!
            fake_new_root = base / "vagaa-media-0.5.6"
            (fake_new_root / "scripts").mkdir(parents=True)
            (fake_new_root / "hud").mkdir(parents=True)
            (fake_new_root / ".claude-plugin").mkdir(parents=True)
            (fake_new_root / ".claude-plugin" / "plugin.json").write_bytes(
                (PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_bytes()
            )
            for fn in ("hud-wake.sh", "vagaa-hud-line"):
                src = PLUGIN_ROOT / "scripts" / fn
                dst = fake_new_root / "scripts" / fn
                dst.write_bytes(src.read_bytes())
                dst.chmod(0o755)
            for p in (PLUGIN_ROOT / "hud").glob("*.py"):
                (fake_new_root / "hud" / p.name).write_bytes(p.read_bytes())

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
            }
            r_wake = subprocess.run(
                ["/bin/bash", str(fake_new_root / "scripts" / "hud-wake.sh"), "wake"],
                input="{}",
                text=True,
                capture_output=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(r_wake.returncode, 0, r_wake.stderr)
            self.assertEqual(r_wake.stdout.strip(), "")
            healed = cli.current_root_path(cdir).read_text(encoding="utf-8").strip()
            self.assertEqual(Path(healed).resolve(), fake_new_root.resolve())

    def test_persistent_idle_300s_sticky_completion_60s_crash_fallback_and_health_states(self):
        line_script = str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            cfg = model.save_mode(mode="ribbon", auto_reveal=False, cache_dir=cdir)
            sc = "scope-life"
            model.set_active_scope_id(sc, cache_dir=cdir)
            sdir = model.scope_dir(cdir, sc, create=True)
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "VAGAA_HUD_NO_SELF_WAKE": "1",
            }

            # 1. Active running job -> 15s stale -> 60s crash fallback to persistent idle (NOT blank!)
            active_row = model.project_job_row(
                {"job_id": "img-9a2f", "service": "image", "preset": "qi21-edit", "status": "running", "progress": 0.45, "eta_s": 18, "node": "PRO6000"}
            )
            active_snap = model.build_snapshot([active_row], scope=sc)
            render.write_rendered_artifacts(active_snap, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            r_live = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("改图", r_live.stdout)
            self.assertIn("45%", r_live.stdout)

            # Aged 30s -> stale; AND switching modes (rerender) MUST NOT reset stale clock back to fresh!
            stale_snap = model.build_snapshot([active_row], scope=sc, now=time.time() - 30)
            render.write_rendered_artifacts(stale_snap, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["--cache-dir", str(cdir), "mini"])
                cli.main(["--cache-dir", str(cdir), "ribbon"])
            r_stale = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("上次状态", r_stale.stdout)

            # Aged 120s -> expired to idle; rerendering MUST NOT resurrect active progress!
            dead_snap = model.build_snapshot([active_row], scope=sc, now=time.time() - 120)
            render.write_rendered_artifacts(dead_snap, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["--cache-dir", str(cdir), "mini"])
                cli.main(["--cache-dir", str(cdir), "ribbon"])
            r_dead = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("media 就绪", r_dead.stdout)
            self.assertNotIn("45%", r_dead.stdout)

            # 2. Sticky completion (even WITHOUT upstream updated_at!) stays visible for 300s (age=120s),
            # then expires cleanly at age=360s — and mode rerender NEVER extends the 300s TTL!
            done_row_no_ts = model.project_job_row(
                {"job_id": "img-9a2f", "service": "image", "preset": "qi21-edit", "status": "completed", "progress": 1.0, "asset_id": "as-9f31c8a2"}
            )
            done_120 = model.build_snapshot([done_row_no_ts], scope=sc, now=time.time() - 120)
            render.write_rendered_artifacts(done_120, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            r_sticky = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("as-9f31c8a2", r_sticky.stdout)

            done_360 = model.build_snapshot([done_row_no_ts], scope=sc, now=time.time() - 360)
            render.write_rendered_artifacts(done_360, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["--cache-dir", str(cdir), "mini"])
                cli.main(["--cache-dir", str(cdir), "ribbon"])
            r_idle_after = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("media 就绪", r_idle_after.stdout)
            self.assertNotIn("as-9f31c8a2", r_idle_after.stdout)

            # 3. Short-lived asset_upload receipt without job_id renders cleanly
            syncd.ingest_tool_event(
                {
                    "tool_name": "mcp__plugin_vagaa-media_media__asset_upload",
                    "tool_response": {"structuredContent": {"asset_id": "as-upload001", "filename": "poster.png", "width": 1664, "height": 2496, "private": True}},
                },
                cache_dir=cdir,
                scope=sc,
            )
            r_up = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("已上传", r_up.stdout)
            self.assertIn("as-upload001", r_up.stdout)
            self.assertIn("🔒", r_up.stdout)

            # 4. M5: Explicit health states override lingering running jobs, mark old snapshot & hide ETA!
            live_m5_row = model.project_job_row(
                {"job_id": "image-live-m5", "service": "image", "preset": "qi21-edit", "status": "running", "progress": 0.45, "eta_s": 18, "node": "PRO6000"}
            )
            syncd._publish_merged([live_m5_row], cache_dir=cdir, source="poll", scope=sc, replace_scope_list=True)
            for h_state, needle in (
                (model.HEALTH_NO_CREDENTIALS, "未配凭据"),
                (model.HEALTH_AUTH_FAILED, "鉴权失败"),
                (model.HEALTH_FORBIDDEN, "权限不足"),
                (model.HEALTH_OFFLINE, "网关离线"),
            ):
                snap_h = syncd.publish_health_state(cache_dir=cdir, scope=sc, health=h_state)
                self.assertEqual(render._classify_statusline_state(snap_h), "error", h_state)
                r_h = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
                self.assertIn(needle, r_h.stdout, h_state)
                self.assertIn("旧快照", r_h.stdout, h_state)
                self.assertNotIn("45%", r_h.stdout, h_state)
                self.assertNotIn("00:18", r_h.stdout, h_state)
                modui_term = render.render_modui_bundle(snap_h, surface="terminal", mode="ribbon", auto_reveal=False)
                self.assertNotIn("ToolProgress", {e["site"] for e in modui_term})

    def test_syncd_1800s_default_parent_pid_exit_queue_protection_and_demo_isolation(self):
        self.assertEqual(syncd.DEFAULT_IDLE_EXIT_S, 1800.0)

        # Demo isolation: running `vagaa-hud demo` MUST NOT overwrite real active-scope!
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.set_active_scope_id("real12345678", cache_dir=cdir)
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc_demo = cli.main(["--cache-dir", str(cdir), "demo"])
            self.assertEqual(rc_demo, 0)
            self.assertIn("scope=demo", buf.getvalue())
            self.assertEqual(model.load_active_scope_id(cdir), "real12345678")
            self.assertIsNotNone(model.load_snapshot(cdir, scope="demo"))

        # Queue truncation protection: active job outside 20-item jobs_list window is probed/preserved!
        probed_ids = []

        class TruncatingMcp(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                method = req.get("method")
                if method == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", "sess-trunc")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif method == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                elif method == "tools/call":
                    tool = req["params"]["name"]
                    if tool == "jobs_list":
                        # 20 other completed jobs pushing img-tracked-99 outside limit=20
                        jobs = [{"job_id": f"img-other-{i:02d}", "service": "image", "status": "completed", "progress": 1.0, "updated_at": 5000 + i} for i in range(20)]
                        res = {"structuredContent": {"jobs": jobs}}
                    elif tool == "image_status":
                        jid = req["params"]["arguments"]["job_id"]
                        probed_ids.append(jid)
                        res = {"structuredContent": {"job_id": jid, "service": "image", "preset": "qi21-edit", "status": "running", "progress": 0.72, "eta_s": 12}}
                    else:
                        res = {"structuredContent": {}}
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), TruncatingMcp)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cdir = Path(tmp) / "cache"
                url = f"http://127.0.0.1:{port}/mcp"
                tok = "tok-trunc-test"
                sc = model.compute_scope_id(url, tok)
                model.set_active_scope_id(sc, cache_dir=cdir)
                syncd.ingest_tool_event(
                    {"tool_name": "mcp__media__image_edit", "tool_response": {"job_id": "img-tracked-99", "status": "running", "progress": 0.1}},
                    cache_dir=cdir,
                    scope=sc,
                )
                rc = syncd.run_syncd(url=url, token=tok, cache_dir=cdir, once=True)
                self.assertEqual(rc, 0)
                self.assertIn("img-tracked-99", probed_ids)
                snap = model.load_snapshot(cdir, scope=sc)
                by_id = {it["id"]: it for it in snap["items"]}
                self.assertIn("img-tracked-99", by_id)
                self.assertEqual(by_id["img-tracked-99"]["progress"], 72)

                # Dead parent_pid causes run_syncd to exit immediately without waiting idle_exit_s
                t0 = time.monotonic()
                rc_pp = syncd.run_syncd(url=url, token=tok, cache_dir=cdir, idle_exit_s=1800.0, once=False, parent_pid=999999)
                self.assertEqual(rc_pp, 0)
                self.assertLess(time.monotonic() - t0, 3.0)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_sema_zero_hook_self_wake_and_doctor_and_auth(self):
        class LiveMcp(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                m = req.get("method")
                if m == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", "sess-sema")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif m == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                else:
                    body = json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": req["id"],
                            "result": {
                                "structuredContent": {
                                    "jobs": [{"job_id": "img-sema-7", "service": "image", "preset": "qi21-edit", "status": "running", "progress": 0.55, "eta_s": 14}]
                                }
                            },
                        }
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), LiveMcp)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                cdir = base / "cache"
                cfg_dir = base / "cfg"
                cc_cfg = base / "claude-settings.json"
                cc_cfg.write_text("{}", encoding="utf-8")

                # 1. Install + auth via stdin (no --token argv!)
                cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
                url = f"http://127.0.0.1:{port}/mcp"
                tok = "tok-sema-self-wake-secret"
                auth_res = subprocess.run(
                    [str(PLUGIN_ROOT / "scripts" / "vagaa-hud"), "--cache-dir", str(cdir), "auth", "--credentials-stdin", "--config-dir", str(cfg_dir), "--no-keychain"],
                    input=json.dumps({"url": url, "token": tok}),
                    text=True,
                    capture_output=True,
                    env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1"},
                    timeout=10,
                )
                self.assertEqual(auth_res.returncode, 0, auth_res.stderr)
                self.assertNotIn(tok, auth_res.stdout)
                self.assertNotIn(tok, auth_res.stderr)

                # 2. doctor reports ok when wired & credentials stored
                diag = cli.run_doctor(cache_dir=cdir, config_dir=cfg_dir, settings_override={"claude": cc_cfg, "sema": cc_cfg})
                self.assertTrue(diag["ok"], diag["issues"])
                self.assertTrue(diag["trampoline"]["ok"])
                self.assertTrue(diag["idle_bootstrap_ready"])
                self.assertTrue(diag["stored_credentials"])

                # 3. Sema zero-hook self-wake: running vagaa-hud-line WITHOUT any Pre/PostToolUse hook
                # returns immediately with idle frame and spawns background wake that pulls live job!
                env_sema = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "VAGAA_HUD_CACHE_DIR": str(cdir),
                    "VAGAA_MEDIA_CONFIG_DIR": str(cfg_dir),
                    "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1",
                    "VAGAA_MEDIA_DISABLE_HOST_SETTINGS": "1",
                }
                r1 = subprocess.run([str(cli.trampoline_path(cdir))], input="{}", text=True, capture_output=True, env=env_sema, timeout=5)
                self.assertEqual(r1.returncode, 0, r1.stderr)
                self.assertIn("media 就绪", r1.stdout)

                # Wait briefly for background syncd to finish first poll
                deadline = time.monotonic() + 5.0
                got_live = False
                while time.monotonic() < deadline:
                    snap = model.load_snapshot(cdir)
                    if snap and any(it["id"] == "img-sema-7" for it in snap.get("items") or []):
                        got_live = True
                        break
                    time.sleep(0.15)
                self.assertTrue(got_live, "Sema zero-hook self-wake did not populate snapshot from loopback MCP")

                # Stop background syncd cleanly via HUD_MODE=off so no daemon lingers after test
                model.save_mode(mode="off", cache_dir=cdir)
                sc = model.load_active_scope_id(cdir)
                if sc:
                    syncd.bump_wake_seq(cdir, sc)
                time.sleep(0.5)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_h4_cross_cache_migration_wrap_recursion_timeout_and_truncation(self):
        """H4: Cross-cache old trampoline unwraps cleanly; wrap command has recursion guard, timeout & 512B cap."""
        line_script = str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir_new = base / "new-cache" / "vagaa-media"
            cc_cfg = base / "claude-settings.json"
            old_tramp = "/Users/example/old-xdg/vagaa-media/bin/vagaa-hud-line"
            cc_cfg.write_text(
                json.dumps({"statusLine": {"type": "command", "command": f"VAGAA_HUD_WRAP_CMD='my-git-status' {old_tramp}"}}),
                encoding="utf-8",
            )
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir_new)
            new_cmd = json.loads(cc_cfg.read_text(encoding="utf-8"))["statusLine"]["command"]
            self.assertNotIn("old-xdg", new_cmd)
            self.assertIn("VAGAA_HUD_WRAP_CMD=my-git-status", new_cmd)
            self.assertIn(str(cli.trampoline_path(cdir_new)), new_cmd)

            # Even a doubly-nested legacy command unwraps cleanly to the true user command
            nested_cmd = f"VAGAA_HUD_WRAP_CMD=\"VAGAA_HUD_WRAP_CMD='real-bar' {old_tramp}\" {old_tramp}"
            cc_cfg.write_text(json.dumps({"statusLine": {"type": "command", "command": nested_cmd}}), encoding="utf-8")
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir_new)
            unwrapped_cmd = json.loads(cc_cfg.read_text(encoding="utf-8"))["statusLine"]["command"]
            self.assertEqual(unwrapped_cmd.count("VAGAA_HUD_WRAP_CMD="), 1)
            self.assertIn("real-bar", unwrapped_cmd)
            self.assertNotIn("old-xdg", unwrapped_cmd)

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "VAGAA_HUD_CACHE_DIR": str(cdir_new),
                "VAGAA_HUD_NO_SELF_WAKE": "1",
            }
            # Self-referential wrap command terminates immediately with zero infinite recursion
            r_rec = subprocess.run(
                [line_script],
                input="{}",
                text=True,
                capture_output=True,
                env=dict(env, VAGAA_HUD_WRAP_CMD=line_script),
                timeout=5,
            )
            self.assertEqual(r_rec.returncode, 0, r_rec.stderr)

            # Hanging wrap command (`sleep 30`) is killed by short timeout instead of freezing statusLine
            t0 = time.monotonic()
            r_to = subprocess.run(
                [line_script],
                input="{}",
                text=True,
                capture_output=True,
                env=dict(env, VAGAA_HUD_WRAP_CMD="sleep 30", VAGAA_HUD_WRAP_TIMEOUT_S="1"),
                timeout=6,
            )
            elapsed = time.monotonic() - t0
            self.assertEqual(r_to.returncode, 0, r_to.stderr)
            self.assertLess(elapsed, 4.0, f"hanging wrap command was not bounded: {elapsed:.2f}s")
            self.assertIn("media 就绪", r_to.stdout)

            # Oversized wrap output is truncated to <= 512 bytes on line 1
            r_big = subprocess.run(
                [line_script],
                input="{}",
                text=True,
                capture_output=True,
                env=dict(env, VAGAA_HUD_WRAP_CMD="printf '%02000d' 0"),
                timeout=5,
            )
            self.assertEqual(r_big.returncode, 0)
            wrap_part = r_big.stdout.split(" │ ", 1)[0]
            self.assertLessEqual(len(wrap_part.encode("utf-8")), 512)

    def test_m1_round_robin_overflow_active_tracking_and_filtered_posttooluse_merge(self):
        """M1: 6 active jobs outside 20-item window are ALL retained & round-robin probed; filtered PostToolUse never wipes."""
        probed_rounds: list[str] = []

        class OverflowMcp(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                m = req.get("method")
                if m == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", "sess-m1")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif m == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                elif m == "tools/call":
                    tool = req["params"]["name"]
                    if tool == "jobs_list":
                        jobs = [{"job_id": f"image-done-{i:02d}", "service": "image", "status": "completed", "progress": 1.0, "updated_at": 6000 + i} for i in range(20)]
                        res = {"structuredContent": {"jobs": jobs}}
                    elif tool == "image_status":
                        jid = req["params"]["arguments"]["job_id"]
                        probed_rounds.append(jid)
                        res = {"structuredContent": {"job_id": jid, "service": "image", "status": "running", "progress": 0.5}}
                    else:
                        res = {"structuredContent": {}}
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": res}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), OverflowMcp)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                cdir = Path(tmp) / "cache"
                url = f"http://127.0.0.1:{port}/mcp"
                tok = "tok-m1"
                sc = model.compute_scope_id(url, tok)
                model.set_active_scope_id(sc, cache_dir=cdir)
                # Submit 6 active jobs (exceeds MAX_PROBES_PER_POLL=4!)
                six_ids = [f"image-act-{i:02d}" for i in range(6)]
                for jid in six_ids:
                    syncd.ingest_tool_event(
                        {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": jid, "status": "running", "progress": 0.1}},
                        cache_dir=cdir,
                        scope=sc,
                    )

                # Filtered PostToolUse jobs_list returning only 1 completed job MUST NOT wipe the 6 active jobs!
                syncd.ingest_tool_event(
                    {"tool_name": "mcp__media__jobs_list", "tool_response": {"jobs": [{"job_id": "image-only-done", "status": "completed", "progress": 1.0}]}},
                    cache_dir=cdir,
                    scope=sc,
                )
                sdir = model.scope_dir(cdir, sc, create=False)
                self.assertEqual(set(model.load_tracked_active(sdir).keys()), set(six_ids))

                # Poll round 1: probes 4 jobs, retains ALL 6 in tracked-active & snapshot counts!
                client = syncd.StreamableMcpClient(url, tok)
                ok1, snap1, _ = syncd.poll_once(client, cache_dir=cdir, scope=sc)
                self.assertTrue(ok1)
                self.assertEqual(len(probed_rounds), 4)
                self.assertEqual(snap1["counts"]["running"], 6)
                self.assertEqual(set(model.load_tracked_active(sdir).keys()), set(six_ids))

                # Poll round 2: round-robin probes the remaining 2 unprobed jobs!
                ok2, snap2, _ = syncd.poll_once(client, cache_dir=cdir, scope=sc)
                self.assertTrue(ok2)
                self.assertEqual(set(probed_rounds), set(six_ids))
                self.assertEqual(snap2["counts"]["running"], 6)
        finally:
            srv.shutdown()
            srv.server_close()

    def test_m2_h2_concurrent_self_wake_storm_guard_and_non_hijack(self):
        """M2 + H2: 8 concurrent refreshes spawn at most 1 self-wake; background self-wake never hijacks active-scope."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_bin = base / "scripts"
            fake_bin.mkdir()
            cdir = base / "cache"
            cdir.mkdir()
            cfg_dir = base / "cfg"
            cfg_dir.mkdir()
            (cfg_dir / "endpoint.json").write_text('{"url":"https://a.example.com/mcp","token_backend":"file-0600"}\n', encoding="utf-8")
            spawn_log = base / "spawns.log"

            # Copy real vagaa-hud-line alongside a counting fake vagaa-hud binary
            line_copy = fake_bin / "vagaa-hud-line"
            line_copy.write_bytes((PLUGIN_ROOT / "scripts" / "vagaa-hud-line").read_bytes())
            line_copy.chmod(0o755)
            fake_hud = fake_bin / "vagaa-hud"
            fake_hud.write_text(f"#!/bin/sh\necho \"$$ $*\" >> \"{spawn_log}\"\n", encoding="utf-8")
            fake_hud.chmod(0o755)

            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "VAGAA_MEDIA_CONFIG_DIR": str(cfg_dir),
            }
            procs = [
                subprocess.Popen([str(line_copy)], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
                for _ in range(8)
            ]
            for p in procs:
                p.communicate(timeout=5)
            deadline = time.monotonic() + 3.0
            while time.monotonic() < deadline and not spawn_log.exists():
                time.sleep(0.1)
            time.sleep(0.3)
            lines = spawn_log.read_text(encoding="utf-8").strip().splitlines() if spawn_log.exists() else []
            self.assertEqual(len(lines), 1, f"expected exactly 1 throttled self-wake spawn, got {len(lines)}: {lines}")
            self.assertIn("--self-wake", lines[0])

            # H2: Background --self-wake with Account A MUST NOT hijack existing active-scope B!
            cdir2 = base / "cache2"
            cfg_a = base / "cfg-a"
            creds.save_credentials_to_keychain("http://127.0.0.1:1/mcp", "tok-account-a", config_dir=cfg_a, use_keychain=False)
            scope_b = model.compute_scope_id("https://b.example.com/mcp", "tok-account-b")
            model.set_active_scope_id(scope_b, cache_dir=cdir2)
            rc = cli.main(["--cache-dir", str(cdir2), "wake", "--self-wake", "--once", "--config-dir", str(cfg_a)])
            self.assertEqual(rc, 0)
            self.assertEqual(model.load_active_scope_id(cdir2), scope_b)

    def test_m3_midflight_parent_exit_and_offline_bounded_lease(self):
        """M3: Mid-flight parent exit terminates syncd; continuous offline without parent_pid exits within bounded lease."""
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="ribbon", cache_dir=cdir)
            # 1. Continuous offline with parent_pid=None exits cleanly within bounded lease
            t0 = time.monotonic()
            rc_off = syncd.run_syncd(
                url="http://127.0.0.1:1/mcp",
                token="tok-offline-lease",
                cache_dir=cdir,
                idle_exit_s=0.6,
                max_lease_s=0.6,
                once=False,
                parent_pid=None,
            )
            elapsed_off = time.monotonic() - t0
            self.assertEqual(rc_off, 0)
            self.assertLess(elapsed_off, 5.0, f"continuous offline syncd did not obey bounded lease: {elapsed_off:.2f}s")

            # 2. Parent PID dies mid-flight -> syncd detects death and exits promptly
            cdir2 = Path(tmp) / "cache2"
            model.save_mode(mode="ribbon", cache_dir=cdir2)
            dummy_parent = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
            result_box: dict[str, int] = {}
            orig_interval = syncd._PARENT_CHECK_INTERVAL_S
            syncd._PARENT_CHECK_INTERVAL_S = 0.2
            try:
                th = threading.Thread(
                    target=lambda: result_box.__setitem__(
                        "rc",
                        syncd.run_syncd(
                            url="http://127.0.0.1:1/mcp",
                            token="tok-parent-watch",
                            cache_dir=cdir2,
                            idle_exit_s=60.0,
                            once=False,
                            parent_pid=dummy_parent.pid,
                        ),
                    ),
                    daemon=True,
                )
                th.start()
                time.sleep(0.35)
                dummy_parent.terminate()
                dummy_parent.wait(timeout=5)
                th.join(timeout=5.0)
                self.assertFalse(th.is_alive(), "syncd did not exit after parent PID died mid-flight")
                self.assertEqual(result_box.get("rc"), 0)
            finally:
                syncd._PARENT_CHECK_INTERVAL_S = orig_interval
                if dummy_parent.poll() is None:
                    dummy_parent.kill()

    def test_m6_m7_m8_l2_demo_isolation_journal_recovery_trampoline_guard_and_companion_l2(self):
        """M6/M7/M8/L2: Demo mode & companion scope isolation; install journal recovery; trampoline -x/downgrade/off-heal; L2 JS checks."""
        # L2: Companion HTML JS keeps authError independent of 1s timer and expires receipt locally
        self.assertIn("if (authError)", companion.COMPANION_HTML)
        self.assertIn("isFreshReceipt(snap, nowSec)", companion.COMPANION_HTML)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache"

            # M6a: `demo --mode drawer` MUST NOT mutate global hud-mode.env
            model.save_mode(mode="mini", auto_reveal=True, cache_dir=cdir)
            with contextlib.redirect_stdout(io.StringIO()):
                rc_d = cli.main(["--cache-dir", str(cdir), "demo", "--mode", "drawer"])
            self.assertEqual(rc_d, 0)
            self.assertEqual(model.load_mode(cdir)["mode"], "mini")
            self.assertTrue(model.load_mode(cdir)["auto_reveal"])
            self.assertEqual(model.load_mode(cdir, scope="demo")["mode"], "drawer")

            # M6b: Real companion and demo companion NEVER reuse each other!
            srv_real, _ = companion.create_server(cache_dir=cdir, port=0, scope_override=None)
            srv_demo, _ = companion.create_server(cache_dir=cdir, port=0, scope_override="demo")
            th_r = threading.Thread(target=srv_real.serve_forever, daemon=True)
            th_d = threading.Thread(target=srv_demo.serve_forever, daemon=True)
            th_r.start()
            th_d.start()
            try:
                model.atomic_write_text(
                    companion._registry_path(cdir, None),
                    json.dumps({"pid": os.getpid(), "port": srv_real.server_address[1], "control_secret": srv_real.control_secret, "scope_override": None}) + "\n",
                    mode=0o600,
                )
                # Real companion exists, demo does NOT -> relaunching demo returns None!
                self.assertIsNone(companion.try_relaunch_existing(cdir, scope_override="demo"))
                self.assertIsNotNone(companion.try_relaunch_existing(cdir, scope_override=None))

                # Register demo companion -> relaunching demo succeeds & points to demo, real still points to real
                model.atomic_write_text(
                    companion._registry_path(cdir, "demo"),
                    json.dumps({"pid": os.getpid(), "port": srv_demo.server_address[1], "control_secret": srv_demo.control_secret, "scope_override": "demo"}) + "\n",
                    mode=0o600,
                )
                self.assertIsNotNone(companion.try_relaunch_existing(cdir, scope_override="demo"))
            finally:
                srv_real.shutdown()
                srv_real.server_close()
                srv_demo.shutdown()
                srv_demo.server_close()

            # M7: Crash after settings.json write with journal still `pending` still restores EXACT original statusLine!
            cc_cfg = base / "cc-settings.json"
            orig_sl = {"type": "command", "command": "custom-bar"}  # NOTE: NO refreshInterval / padding!
            cc_cfg.write_text(json.dumps({"statusLine": orig_sl, "keep": 42}), encoding="utf-8")
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            meta_p = cli._install_meta_path(cdir, "claude", cc_cfg)
            meta_doc = json.loads(meta_p.read_text(encoding="utf-8"))
            self.assertEqual(meta_doc["state"], "committed")
            meta_doc["state"] = "pending"  # simulate crash before commit marker!
            meta_p.write_text(json.dumps(meta_doc), encoding="utf-8")
            cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            restored_doc = json.loads(cc_cfg.read_text(encoding="utf-8"))
            self.assertEqual(restored_doc["statusLine"], orig_sl)
            self.assertNotIn("refreshInterval", restored_doc["statusLine"])
            self.assertNotIn("padding", restored_doc["statusLine"])

            # M8: Non-executable vagaa-hud-line rejected; older version cannot downgrade; HUD_MODE=off still heals trampoline!
            def _make_fake_plugin(name: str, version: str, executable: bool = True) -> Path:
                root = base / name
                (root / "scripts").mkdir(parents=True)
                (root / "hud").mkdir(parents=True)
                (root / ".claude-plugin").mkdir(parents=True)
                (root / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "vagaa-media", "version": version}), encoding="utf-8")
                for fn in ("hud-wake.sh", "vagaa-hud-line"):
                    dst = root / "scripts" / fn
                    dst.write_bytes((PLUGIN_ROOT / "scripts" / fn).read_bytes())
                    dst.chmod(0o755 if executable else 0o644)
                for p in (PLUGIN_ROOT / "hud").glob("*.py"):
                    (root / "hud" / p.name).write_bytes(p.read_bytes())
                return root

            bad_root = _make_fake_plugin("bad-noexec", "0.5.6", executable=False)
            with self.assertRaises(ValueError):
                cli.ensure_trampoline(cdir, plugin_root=bad_root)

            root_56 = _make_fake_plugin("p-056", "0.5.6", executable=True)
            root_52 = _make_fake_plugin("p-052", "0.5.2", executable=True)
            root_57 = _make_fake_plugin("p-057", "0.5.7", executable=True)

            cli.ensure_trampoline(cdir, plugin_root=root_56, allow_downgrade=True)
            self.assertEqual(Path(cli.current_root_path(cdir).read_text().strip()).resolve(), root_56.resolve())

            # Older 0.5.2 MUST NOT downgrade 0.5.6!
            cli.ensure_trampoline(cdir, plugin_root=root_52)
            self.assertEqual(Path(cli.current_root_path(cdir).read_text().strip()).resolve(), root_56.resolve())

            # Even with HUD_MODE=off, newer 0.5.7 SessionStart wake MUST still auto-heal current-plugin-root!
            model.save_mode(mode="off", cache_dir=cdir)
            r_heal = subprocess.run(
                ["/bin/bash", str(root_57 / "scripts" / "hud-wake.sh"), "wake"],
                input="{}",
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_HUD_CACHE_DIR": str(cdir)},
                timeout=10,
            )
            self.assertEqual(r_heal.returncode, 0, r_heal.stderr)
            self.assertEqual(r_heal.stdout, "")
            self.assertEqual(Path(cli.current_root_path(cdir).read_text().strip()).resolve(), root_57.resolve())

            # doctor catches non-executable target after chmod 0644
            (root_57 / "scripts" / "vagaa-hud-line").chmod(0o644)
            diag = cli.run_doctor(cache_dir=cdir, settings_override={"claude": cc_cfg, "sema": cc_cfg})
            self.assertFalse(diag["trampoline"]["ok"])
            self.assertFalse(diag["ok"])

    def test_h2_h5_concurrent_activation_lock_and_real_cli_double_check_no_deadlock(self):
        """H2 + H5: Foreground/background activation share root lock; real CLI wake --daemon double-check never deadlocks."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache"
            scope_a = model.compute_scope_id("https://acct-a.example.com/mcp", "tok-a")
            scope_b = model.compute_scope_id("https://acct-b.example.com/mcp", "tok-b")

            # H2: Hold root publish_lock (simulating foreground B writing active-scope on empty cache),
            # launch background A (`activate=False`) concurrently -> A MUST block on root lock, then yield to B!
            bg_result: list[tuple[str, bool]] = []
            with model.publish_lock(cdir):
                th_bg = threading.Thread(
                    target=lambda: bg_result.append(model.set_active_scope(cdir, scope_a, activate=False)),
                    daemon=True,
                )
                th_bg.start()
                time.sleep(0.15)
                # Background thread MUST still be waiting for the root lock!
                self.assertTrue(th_bg.is_alive())
                model.scope_dir(cdir, scope_b, create=True)
                model.atomic_write_text(cdir / "active-scope", f"{scope_b}\n", mode=0o600)
            th_bg.join(timeout=3.0)
            self.assertFalse(th_bg.is_alive())
            self.assertEqual(bg_result, [(scope_b, False)])
            self.assertEqual(model.load_active_scope_id(cdir), scope_b)

            # H5: Real CLI `wake --daemon` hits the double-check branch INSIDE `publish_lock(sdir)` without deadlocking!
            cdir2 = base / "cache-h5"
            cfg_dir = base / "cfg-h5"
            url = "https://h5.example.com/mcp"
            tok = "tok-h5-double-check"
            creds.save_credentials_to_keychain(url, tok, config_dir=cfg_dir, use_keychain=False)
            sc = model.compute_scope_id(url, tok)
            sdir = model.scope_dir(cdir2, sc, create=True)

            # Force 1st syncd_is_running -> False (so CLI enters `with publish_lock(sdir):`),
            # and 2nd syncd_is_running (inside lock!) -> True (so CLI calls bump_wake_seq_locked!).
            calls = {"n": 0}
            orig_running = syncd.syncd_is_running

            def _flip_running(cache_p: Path, scope_id: str) -> bool:
                calls["n"] += 1
                return calls["n"] >= 2

            syncd.syncd_is_running = _flip_running  # type: ignore[assignment]
            try:
                rc_box: list[int] = []
                th_cli = threading.Thread(
                    target=lambda: rc_box.append(
                        cli.main(["--cache-dir", str(cdir2), "wake", "--daemon", "--config-dir", str(cfg_dir)])
                    ),
                    daemon=True,
                )
                th_cli.start()
                th_cli.join(timeout=3.0)
                self.assertFalse(th_cli.is_alive(), "H5 regression: wake --daemon deadlocked on nested publish.lock!")
                self.assertEqual(rc_box, [0])
                self.assertEqual(calls["n"], 2)
                self.assertEqual(syncd._read_wake_seq(sdir), 1)
            finally:
                syncd.syncd_is_running = orig_running  # type: ignore[assignment]

    def test_h4_r2_wrap_preserves_stdin_degraded_trampoline_bounded_and_custom_cache_unwrap(self):
        """H4-r2: Normal & degraded trampoline share bounded wrapper preserving host stdin; custom --cache-dir unwraps without nesting."""
        line_script = str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir1 = base / "my-custom-cache-one"
            cdir2 = base / "my-custom-cache-two"
            cc_cfg = base / "cc-settings.json"
            cc_cfg.write_text(json.dumps({"statusLine": {"type": "command", "command": "my-stdin-bar"}}), encoding="utf-8")

            # 1. Install into custom non-standard --cache-dir (does NOT end in /vagaa-media/bin/)
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir1)
            tramp1 = cli.trampoline_path(cdir1)
            self.assertIn(cli._TRAMPOLINE_MAGIC, tramp1.read_text(encoding="utf-8"))

            # Normal path preserves host JSON stdin for wrapped command!
            host_json = '{"model":"opus","cost":{"usd":0.12}}'
            env1 = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "VAGAA_HUD_CACHE_DIR": str(cdir1),
                "VAGAA_HUD_NO_SELF_WAKE": "1",
                "VAGAA_HUD_WRAP_CMD": "cat",
            }
            r_norm = subprocess.run([line_script], input=host_json, text=True, capture_output=True, env=env1, timeout=5)
            self.assertEqual(r_norm.returncode, 0, r_norm.stderr)
            self.assertIn(host_json, r_norm.stdout)
            self.assertIn("media 就绪", r_norm.stdout)

            # 2. Degraded trampoline (current-plugin-root points to missing target) STILL preserves stdin,
            # bounds hanging command by timeout, truncates output to 512B, and blocks recursion!
            cli.current_root_path(cdir1).write_text("/nonexistent/plugin/root\n", encoding="utf-8")
            r_deg_in = subprocess.run(
                [str(tramp1)],
                input=host_json,
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VAGAA_HUD_WRAP_CMD": "cat"},
                timeout=5,
            )
            self.assertEqual(r_deg_in.returncode, 0, r_deg_in.stderr)
            self.assertEqual(r_deg_in.stdout.strip(), host_json)

            t0 = time.monotonic()
            r_deg_to = subprocess.run(
                [str(tramp1)],
                input="{}",
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VAGAA_HUD_WRAP_CMD": "sleep 30", "VAGAA_HUD_WRAP_TIMEOUT_S": "1"},
                timeout=6,
            )
            self.assertEqual(r_deg_to.returncode, 0)
            self.assertLess(time.monotonic() - t0, 4.0)

            r_deg_big = subprocess.run(
                [str(tramp1)],
                input="{}",
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VAGAA_HUD_WRAP_CMD": "printf '%02000d' 0"},
                timeout=5,
            )
            self.assertEqual(r_deg_big.returncode, 0)
            self.assertLessEqual(len(r_deg_big.stdout.strip().encode("utf-8")), 512)

            r_deg_rec = subprocess.run(
                [str(tramp1)],
                input="{}",
                text=True,
                capture_output=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VAGAA_HUD_WRAP_CMD": str(tramp1)},
                timeout=5,
            )
            self.assertEqual(r_deg_rec.returncode, 0)

            # 3. Migrating from custom cache 1 -> custom cache 2 recognizes tramp1 via magic+owner, zero nesting!
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir2)
            cmd2 = json.loads(cc_cfg.read_text(encoding="utf-8"))["statusLine"]["command"]
            self.assertEqual(cmd2.count("VAGAA_HUD_WRAP_CMD="), 1)
            self.assertIn("VAGAA_HUD_WRAP_CMD=my-stdin-bar", cmd2)
            self.assertNotIn("my-custom-cache-one", cmd2)
            self.assertIn(str(cli.trampoline_path(cdir2)), cmd2)

    def test_m1_m3_m4_m5_m6_m7_m8_l1_l2_r2_comprehensive_regressions(self):
        """Comprehensive r2 regressions for M1, M3, M4, M5, M6, M7, M8, L1, L2."""
        import ast

        # M3a: hud-wake.sh contains zero Python 3.10+ `X | Y` union syntax (Python 3.9 safe!)
        wake_sh_src = (PLUGIN_ROOT / "scripts" / "hud-wake.sh").read_text(encoding="utf-8")
        self.assertNotIn("-> int | None", wake_sh_src)
        # Extract the host PID resolver snippet and verify AST has no BitOr in annotations
        idx = wake_sh_src.index("def _resolve_stable_host_pid")
        end_idx = wake_sh_src.index("' \"$PLUGIN_ROOT\" \"${PPID:-}\"", idx)
        snippet = "import json, os, subprocess, sys\n" + wake_sh_src[idx:end_idx]
        tree = ast.parse(snippet)
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.returns is not None:
                self.assertFalse(any(isinstance(n, ast.BinOp) and isinstance(n.op, ast.BitOr) for n in ast.walk(node.returns)))

        # L2: Companion HTML checks local receipt expiration BEFORE returning on authError!
        clk_start = companion.COMPANION_HTML.index("function updateClockLabels()")
        clk_end = companion.COMPANION_HTML.index("function renderAll()", clk_start)
        clk_body = companion.COMPANION_HTML[clk_start:clk_end]
        self.assertLess(clk_body.index("isFreshReceipt(snap, nowSec)"), clk_body.index("if (authError)"))

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # M1: Short list + transient probe failure retains unconfirmed active job up to MAX_MISSING_POLLS,
            # drops on explicit 404/not_found, AND preserves concurrent Hook job added mid-poll!
            cdir_m1 = base / "cache-m1"
            sc_m1 = "scopem1test0"
            model.set_active_scope_id(sc_m1, cache_dir=cdir_m1)
            sdir_m1 = model.scope_dir(cdir_m1, sc_m1, create=True)
            syncd.ingest_tool_event(
                {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": "image-keep-transient", "status": "running", "progress": 0.2}},
                cache_dir=cdir_m1,
                scope=sc_m1,
            )
            syncd.ingest_tool_event(
                {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": "image-gone-404", "status": "running", "progress": 0.3}},
                cache_dir=cdir_m1,
                scope=sc_m1,
            )

            class FlakyClient:
                def __init__(self) -> None:
                    self.last_tool_error = ""
                    self.last_tool_error_target = ""
                    self.injected_concurrent = False

                def call_tool(self, name: str, arguments: dict) -> dict | None:
                    self.last_tool_error = ""
                    self.last_tool_error_target = ""
                    if name == "jobs_list":
                        # Simulate a concurrent PostToolUse Hook arriving mid-poll!
                        if not self.injected_concurrent:
                            self.injected_concurrent = True
                            syncd.ingest_tool_event(
                                {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": "image-concurrent-hook", "status": "running", "progress": 0.05}},
                                cache_dir=cdir_m1,
                                scope=sc_m1,
                            )
                        return {"jobs": [{"job_id": "image-done-1", "status": "completed", "progress": 1.0}]}
                    if name == "image_status":
                        jid = arguments.get("job_id")
                        if jid == "image-gone-404":
                            self.last_tool_error = "not_found"
                            self.last_tool_error_target = str(jid)
                            return None
                        self.last_tool_error = "transient"
                        return None
                    return None

            fc = FlakyClient()
            ok_m1, snap_m1, _ = syncd.poll_once(fc, cache_dir=cdir_m1, scope=sc_m1)  # type: ignore[arg-type]
            self.assertTrue(ok_m1)
            tracked_after_1 = model.load_tracked_active(sdir_m1)
            # 404 dropped, transient retained, concurrent Hook job preserved!
            self.assertNotIn("image-gone-404", tracked_after_1)
            self.assertIn("image-keep-transient", tracked_after_1)
            self.assertIn("image-concurrent-hook", tracked_after_1)
            self.assertEqual(tracked_after_1["image-keep-transient"].get("missing_polls"), 1)

            # After MAX_MISSING_POLLS consecutive transient failures on short list, it finally ages out
            for _ in range(syncd.MAX_MISSING_POLLS - 1):
                syncd.poll_once(fc, cache_dir=cdir_m1, scope=sc_m1)  # type: ignore[arg-type]
            self.assertNotIn("image-keep-transient", model.load_tracked_active(sdir_m1))

            # M3b: Continuous offline with LIVE parent_pid AND repeated wake.seq bumps STILL obeys idle_exit_s & max_lease_s!
            cdir_m3 = base / "cache-m3"
            model.save_mode(mode="ribbon", cache_dir=cdir_m3)
            url_m3 = "http://127.0.0.1:1/mcp"
            tok_m3 = "tok-m3-offline-wake"
            sc_m3 = model.compute_scope_id(url_m3, tok_m3)
            stop_bumper = threading.Event()

            def _bump_loop() -> None:
                while not stop_bumper.is_set():
                    syncd.bump_wake_seq(cdir_m3, sc_m3)
                    time.sleep(0.12)

            bumper = threading.Thread(target=_bump_loop, daemon=True)
            bumper.start()
            t0_m3 = time.monotonic()
            try:
                rc_m3 = syncd.run_syncd(
                    url=url_m3,
                    token=tok_m3,
                    cache_dir=cdir_m3,
                    idle_exit_s=0.6,
                    max_lease_s=2.0,
                    once=False,
                    parent_pid=os.getpid(),  # LIVE parent PID!
                )
            finally:
                stop_bumper.set()
                bumper.join(timeout=2.0)
            elapsed_m3 = time.monotonic() - t0_m3
            self.assertEqual(rc_m3, 0)
            self.assertLess(elapsed_m3, 3.5, f"offline syncd with live parent_pid & wakes failed to exit: {elapsed_m3:.2f}s")

            # M4 + M5: Persisted observed_at survives 12-item window eviction; upload receipt preserves last_sync_at AND error health!
            cdir_m4 = base / "cache-m4"
            sc_m4 = "scopem4m5000"
            model.set_active_scope_id(sc_m4, cache_dir=cdir_m4)
            sdir_m4 = model.scope_dir(cdir_m4, sc_m4, create=True)
            # First publish a timestamp-less completed job
            snap_init = syncd._publish_merged(
                [model.project_job_row({"job_id": "img-nots-01", "status": "completed"})],  # type: ignore[list-item]
                cache_dir=cdir_m4,
                source="poll",
                scope=sc_m4,
                replace_scope_list=True,
            )
            orig_obs = snap_init["items"][0]["observed_at"]
            # Push it out of the 12-item display window with 15 newer jobs
            fifteen_newer = [
                model.project_job_row({"job_id": f"img-new-{i:02d}", "status": "completed", "updated_at": time.time() + 10 + i})
                for i in range(15)
            ]
            syncd._publish_merged(
                [r for r in fifteen_newer if r is not None],
                cache_dir=cdir_m4,
                source="poll",
                scope=sc_m4,
                replace_scope_list=True,
            )
            time.sleep(0.05)
            # Now img-nots-01 reappears without updated_at -> MUST keep exact original observed_at from observed-terminal.json!
            snap_reappear = syncd._publish_merged(
                [model.project_job_row({"job_id": "img-nots-01", "status": "completed"})],  # type: ignore[list-item]
                cache_dir=cdir_m4,
                source="poll",
                scope=sc_m4,
                replace_scope_list=True,
            )
            self.assertEqual(snap_reappear["items"][0]["observed_at"], orig_obs)

            # Seed an active job with old last_sync_at and auth_failed health, then record upload receipt!
            old_sync_ts = time.time() - 50.0
            active_err_snap = model.build_snapshot(
                [model.project_job_row({"job_id": "vid-stale-1", "service": "video", "status": "running", "progress": 0.4, "eta_s": 42})],  # type: ignore[list-item]
                scope=sc_m4,
                now=old_sync_ts,
                last_sync_at=old_sync_ts,
                gateway_ok=False,
                health=model.HEALTH_AUTH_FAILED,
            )
            render.write_rendered_artifacts(active_err_snap, cache_dir=cdir_m4, scope=sc_m4)
            snap_after_up = syncd.record_upload_receipt({"asset_id": "as-up999999", "filename": "a.png"}, cache_dir=cdir_m4, scope=sc_m4)
            self.assertIsNotNone(snap_after_up)
            # M4: last_sync_at NOT refreshed by upload receipt, and upload_receipt field populated!
            self.assertAlmostEqual(snap_after_up["last_sync_at"], round(old_sync_ts, 3), places=2)
            self.assertEqual(snap_after_up["upload_receipt"]["asset_id"], "as-up999999")
            # M5: Error health state NOT reset to ready by upload receipt!
            self.assertEqual(snap_after_up["health"], model.HEALTH_AUTH_FAILED)
            self.assertFalse(snap_after_up["gateway_ok"])

            # M5: MOD_UI Placed & Pane honor health error and hide old active counts & stale ETA!
            desk_modui = render.render_modui_bundle(snap_after_up, surface="desktop", mode="drawer", auto_reveal=False)
            placed = [x for x in desk_modui if x["site"] == "Placed"][0]
            pane = [x for x in desk_modui if x["site"] == "Pane"][0]
            placed_lbl = placed["tree"]["children"][0]["props"]["label"]
            self.assertIn("鉴权失败", placed_lbl)
            self.assertNotIn("◆", placed_lbl)
            pane_json = json.dumps(pane, ensure_ascii=False)
            self.assertIn("鉴权失败", pane_json)
            self.assertNotIn("运行 1", pane_json)
            self.assertNotIn("00:42", pane_json)

            # M6: demo on empty cache MUST NOT create root statusline-idle.ansi; companion exit never deletes other scope's launcher!
            cdir_m6 = base / "cache-m6"
            with contextlib.redirect_stdout(io.StringIO()):
                cli.main(["--cache-dir", str(cdir_m6), "demo"])
            self.assertFalse((cdir_m6 / "statusline-idle.ansi").exists())
            live_launcher = companion.write_launcher_html(cdir_m6, 18791, "tok-live", scope_override=None)
            self.assertTrue(live_launcher.name.startswith("launch-companion-live-"))
            # Run a short demo companion serve_forever and stop it via thread shutdown -> live launcher MUST survive!
            srv_demo, tok_d = companion.create_server(cache_dir=cdir_m6, port=0, scope_override="demo")
            demo_launcher = companion.write_launcher_html(cdir_m6, srv_demo.server_address[1], tok_d, scope_override="demo")
            self.assertTrue(demo_launcher.name.startswith("launch-companion-demo-"))
            srv_demo.owned_launchers.add(demo_launcher)
            srv_demo.server_close()
            for lf in list(srv_demo.owned_launchers):
                lf.unlink()
            self.assertFalse(demo_launcher.exists())
            self.assertTrue(live_launcher.exists())

            # M7: Cross-cache migration + 2nd install preserves has_original_statusLine=False so uninstall restores user cmd!
            cc_m7 = base / "m7-settings.json"
            old_tramp_m7 = "/Users/example/old-xdg/vagaa-media/bin/vagaa-hud-line"
            cc_m7.write_text(
                json.dumps({"statusLine": {"type": "command", "command": f"VAGAA_HUD_WRAP_CMD='my-user-bar' {old_tramp_m7}"}}),
                encoding="utf-8",
            )
            cdir_m7 = base / "cache-m7-new"
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=cdir_m7)
            meta1 = json.loads(cli._install_meta_path(cdir_m7, "claude", cc_m7).read_text(encoding="utf-8"))
            self.assertFalse(meta1["has_original_statusLine"])
            # 2nd reinstall in the new cache MUST keep has_original_statusLine=False!
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=cdir_m7)
            meta2 = json.loads(cli._install_meta_path(cdir_m7, "claude", cc_m7).read_text(encoding="utf-8"))
            self.assertFalse(meta2["has_original_statusLine"])
            # Uninstall MUST unwrap and restore `my-user-bar` instead of deleting statusLine!
            cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=cdir_m7)
            after_uninst = json.loads(cc_m7.read_text(encoding="utf-8"))
            self.assertEqual(after_uninst["statusLine"]["command"], "my-user-bar")
            # Shared settings lock lives under per-user ~/.cache/vagaa-hud-locks (independent of HUD cache env, never pollutes settings dir)!
            with cli._settings_install_lock(cc_m7, cache_dir=cdir_m7) as lock_p:
                self.assertEqual(lock_p.parent, cli._user_settings_lock_dir())
                self.assertNotEqual(lock_p.parent, cc_m7.resolve().parent)

            # M8: Unparseable or older plugin version refuses BOTH root pointer AND trampoline script overwrite!
            cdir_m8 = base / "cache-m8"
            def _mk_plug(name: str, ver: str | None) -> Path:
                rt = base / name
                (rt / "scripts").mkdir(parents=True)
                (rt / ".claude-plugin").mkdir(parents=True)
                if ver is not None:
                    (rt / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "vagaa-media", "version": ver}), encoding="utf-8")
                dst = rt / "scripts" / "vagaa-hud-line"
                dst.write_bytes((PLUGIN_ROOT / "scripts" / "vagaa-hud-line").read_bytes())
                dst.chmod(0o755)
                return rt

            p_good = _mk_plug("m8-good-056", "0.5.6")
            p_old = _mk_plug("m8-old-052", "0.5.2")
            p_badver = _mk_plug("m8-badver", "not-a-semver")
            p_nover = _mk_plug("m8-nover", None)

            tramp_m8 = cli.ensure_trampoline(cdir_m8, plugin_root=p_good, allow_downgrade=True)
            st_m8_before = os.lstat(tramp_m8)

            for bad_root in (p_old, p_badver, p_nover):
                cli.ensure_trampoline(cdir_m8, plugin_root=bad_root)
                self.assertEqual(Path(cli.current_root_path(cdir_m8).read_text().strip()).resolve(), p_good.resolve())
                st_m8_after = os.lstat(tramp_m8)
                self.assertEqual(
                    (st_m8_before.st_dev, st_m8_before.st_ino, st_m8_before.st_mtime_ns),
                    (st_m8_after.st_dev, st_m8_after.st_ino, st_m8_after.st_mtime_ns),
                )

            # User-modified trampoline (even keeping magic comment) MUST be rejected & untouched
            orig_tramp_m8 = tramp_m8.read_text(encoding="utf-8")
            marker_text = orig_tramp_m8 + "# SENTINEL_DO_NOT_OVERWRITE\n"
            tramp_m8.write_text(marker_text, encoding="utf-8")
            tramp_m8.chmod(0o700)
            try:
                for bad_root in (p_old, p_badver, p_nover):
                    with self.assertRaises(ValueError):
                        cli.ensure_trampoline(cdir_m8, plugin_root=bad_root)
                    self.assertEqual(Path(cli.current_root_path(cdir_m8).read_text().strip()).resolve(), p_good.resolve())
                    self.assertIn("SENTINEL_DO_NOT_OVERWRITE", tramp_m8.read_text(encoding="utf-8"))
            finally:
                tramp_m8.write_text(orig_tramp_m8, encoding="utf-8")
                tramp_m8.chmod(0o700)

            # L1: `vagaa-hud sync --token-file` accepts 4096B token + trailing newline (4097B file)!
            tok_4096_p = base / "tok4096.txt"
            tok_4096 = "A" * creds.MAX_TOKEN_BYTES
            model.atomic_write_text(tok_4096_p, tok_4096 + "\n", mode=0o600)
            self.assertEqual(tok_4096_p.stat().st_size, creds.MAX_TOKEN_BYTES + 1)
            seen_sync_tok: list[str] = []
            orig_run_syncd = syncd.run_syncd

            def _cap_syncd(**kwargs: object) -> int:
                seen_sync_tok.append(str(kwargs.get("token") or ""))
                return 0

            syncd.run_syncd = _cap_syncd  # type: ignore[assignment]
            try:
                rc_l1 = cli.main(["--cache-dir", str(cdir_m8), "sync", "--url", "https://l1.example.com/mcp", "--token-file", str(tok_4096_p), "--once"])
                self.assertEqual(rc_l1, 0)
                self.assertEqual(seen_sync_tok, [tok_4096])
            finally:
                syncd.run_syncd = orig_run_syncd  # type: ignore[assignment]

    def test_h4_r3_non_closing_stdin_pipe_bounded_timeout_normal_and_degraded(self):
        """H4-r3: Unclosed stdin pipe with <64 KiB MUST stay strictly bounded by timeout in BOTH normal and degraded paths."""
        line_script = str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache-h4r3"
            tmp_probe = base / "wrap-tmp"
            tmp_probe.mkdir()
            cc_cfg = base / "cc-h4r3.json"
            cc_cfg.write_text(json.dumps({"statusLine": {"type": "command", "command": "cat"}}), encoding="utf-8")
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            tramp = cli.trampoline_path(cdir)

            base_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "TMPDIR": str(tmp_probe),
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "VAGAA_HUD_NO_SELF_WAKE": "1",
                "VAGAA_HUD_WRAP_TIMEOUT_S": "1",
            }

            # 1. Normal vagaa-hud-line with OPEN stdin pipe (<64 KiB) + `cat` waiting for EOF:
            # MUST exit within timeout (never block forever in `head -c 65536`)!
            env1 = dict(base_env, VAGAA_HUD_WRAP_CMD="cat")
            p1 = subprocess.Popen(
                [line_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env1,
            )
            assert p1.stdin is not None and p1.stdout is not None
            try:
                p1.stdin.write(b'{"model":"opus"}\n')
                p1.stdin.flush()
                # DO NOT close p1.stdin while waiting — proves stdin reading is inside timeout control!
                t0 = time.monotonic()
                rc1 = p1.wait(timeout=4.5)
                elapsed1 = time.monotonic() - t0
                out1 = p1.stdout.read().decode("utf-8", errors="replace")
            finally:
                for stream in (p1.stdin, p1.stdout, p1.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if p1.poll() is None:
                    p1.kill()
                    p1.wait(timeout=2)
            self.assertEqual(rc1, 0)
            self.assertLess(elapsed1, 3.8, f"normal wrap hung with unclosed stdin pipe: {elapsed1:.2f}s")
            self.assertIn("media 就绪", out1)
            self.assertEqual(list(tmp_probe.glob("vagaa-wrap.*")), [])

            # 2. Normal vagaa-hud-line with OPEN 0-byte stdin pipe + fast non-reading command finishes quickly!
            env2 = dict(base_env, VAGAA_HUD_WRAP_CMD="echo fast-bar", VAGAA_HUD_WRAP_TIMEOUT_S="3")
            p2 = subprocess.Popen(
                [line_script],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env2,
            )
            assert p2.stdin is not None and p2.stdout is not None
            try:
                t0 = time.monotonic()
                rc2 = p2.wait(timeout=2.5)
                elapsed2 = time.monotonic() - t0
                out2 = p2.stdout.read().decode("utf-8", errors="replace")
            finally:
                for stream in (p2.stdin, p2.stdout, p2.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if p2.poll() is None:
                    p2.kill()
                    p2.wait(timeout=2)
            self.assertEqual(rc2, 0)
            self.assertLess(elapsed2, 1.8, f"fast command delayed by unclosed stdin: {elapsed2:.2f}s")
            self.assertIn("fast-bar", out2)
            self.assertIn("media 就绪", out2)

            # 3. Closed oversized stdin (>64 KiB) MUST still enforce the exact 65536-byte input cap!
            env3 = dict(base_env, VAGAA_HUD_WRAP_CMD="wc -c | tr -d ' '", VAGAA_HUD_WRAP_TIMEOUT_S="3")
            r3 = subprocess.run(
                [line_script],
                input=("X" * (100 * 1024)),
                text=True,
                capture_output=True,
                env=env3,
                timeout=5,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertIn("65536", r3.stdout)
            self.assertEqual(list(tmp_probe.glob("vagaa-wrap.*")), [])

            # 4. Degraded trampoline (broken current-plugin-root) with OPEN stdin pipe (<64 KiB) + `cat`:
            # MUST also stay strictly bounded by timeout!
            cli.current_root_path(cdir).write_text("/nonexistent/plugin/root\n", encoding="utf-8")
            env4 = dict(base_env, VAGAA_HUD_WRAP_CMD="cat")
            p4 = subprocess.Popen(
                [str(tramp)],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env4,
            )
            assert p4.stdin is not None and p4.stdout is not None
            try:
                p4.stdin.write(b'{"degraded":true}\n')
                p4.stdin.flush()
                t0 = time.monotonic()
                rc4 = p4.wait(timeout=4.5)
                elapsed4 = time.monotonic() - t0
                _ = p4.stdout.read()
            finally:
                for stream in (p4.stdin, p4.stdout, p4.stderr):
                    if stream is not None:
                        try:
                            stream.close()
                        except OSError:
                            pass
                if p4.poll() is None:
                    p4.kill()
                    p4.wait(timeout=2)
            self.assertEqual(rc4, 0)
            self.assertLess(elapsed4, 3.8, f"degraded trampoline hung with unclosed stdin pipe: {elapsed4:.2f}s")
            self.assertEqual(list(tmp_probe.glob("vagaa-wrap.*")), [])

    def test_r3_h2_m1_m4_m7_m6_comprehensive_regressions(self):
        """Comprehensive r3 regressions for H2-derived, M1, M4, M7, and L1/M6 registry lock."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # --- 1. H2-derived: foreground `wake` switches active-scope immediately even when target daemon is ALREADY running! ---
            cdir_h2 = base / "cache-h2"
            cfg_a = base / "cfg-a"
            creds.save_credentials_to_keychain("https://a.example.com/mcp", "tok-h2-aaa", config_dir=cfg_a, use_keychain=False)
            scope_a = model.compute_scope_id("https://a.example.com/mcp", "tok-h2-aaa")
            scope_b = model.compute_scope_id("https://b.example.com/mcp", "tok-h2-bbb")
            sdir_a = model.scope_dir(cdir_h2, scope_a, create=True)
            # Hold scope_a's syncd.lock to simulate an already-running daemon for account A
            lock_fd_a = model.open_lock_fd(sdir_a / "syncd.lock")
            fcntl.flock(lock_fd_a, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                self.assertTrue(syncd.syncd_is_running(cdir_h2, scope_a))
                # Active scope is currently B
                model.set_active_scope_id(scope_b, cache_dir=cdir_h2)
                self.assertEqual(model.load_active_scope_id(cdir_h2), scope_b)
                seq_before = syncd._read_wake_seq(sdir_a)

                # Background self-wake for A MUST NOT hijack B
                rc_bg = cli.main(["--cache-dir", str(cdir_h2), "wake", "--daemon", "--self-wake", "--config-dir", str(cfg_a)])
                self.assertEqual(rc_bg, 0)
                self.assertEqual(model.load_active_scope_id(cdir_h2), scope_b)

                # Foreground wake for A MUST immediately switch active-scope to A AND bump wake.seq!
                rc_fg = cli.main(["--cache-dir", str(cdir_h2), "wake", "--daemon", "--config-dir", str(cfg_a)])
                self.assertEqual(rc_fg, 0)
                self.assertEqual(model.load_active_scope_id(cdir_h2), scope_a)
                self.assertGreater(syncd._read_wake_seq(sdir_a), seq_before)
            finally:
                fcntl.flock(lock_fd_a, fcntl.LOCK_UN)
                os.close(lock_fd_a)

            # --- 2. M1-r3/r4/r5: Single structured error object binding task-specific not-found code + target_id ---
            self.assertTrue(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": '{"error_code":"job_not_found","job_id":"image-1"}'}]}, target_id="image-1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": "job_not_found: image-1"}]}, target_id="image-1"))
            self.assertTrue(syncd._is_tool_not_found({"isError": True, "structuredContent": {"error_code": "run_not_found", "run_id": "run-1"}}, target_id="run-1"))
            self.assertTrue(syncd._is_tool_not_found({"isError": True, "structuredContent": {"error_code": "chain_not_found", "chain_id": "chain-1"}}, target_id="chain-1"))
            # Generic `not_found`, missing target attribution, mismatched target, generic 404, -32601 MUST NOT match!
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": '{"error_code":"not_found","job_id":"image-1"}'}]}, target_id="image-1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "structuredContent": {"error_code": "job_not_found"}}, target_id="image-1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "structuredContent": {"error_code": "job_not_found", "job_id": "image-other"}}, target_id="image-1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": "HTTP 404 from upstream proxy"}]}, target_id="image-1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": "model checkpoint not found"}]}, target_id="image-1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": "prompt_not_found: p1"}]}, target_id="p1"))
            self.assertFalse(syncd._is_tool_not_found({"isError": True, "content": [{"type": "text", "text": "Tool image_status not found"}]}, target_id="image-1"))
            self.assertFalse(syncd._is_explicit_job_not_found_payload({"code": -32601, "message": "Method not found"}, target_id="image-1"))

            cdir_m1 = base / "cache-m1-r3"
            sc_m1 = "scopem1r3000"
            model.set_active_scope_id(sc_m1, cache_dir=cdir_m1)
            sdir_m1 = model.scope_dir(cdir_m1, sc_m1, create=True)
            syncd.ingest_tool_event(
                {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": "image-target-keep", "status": "running", "progress": 0.25}},
                cache_dir=cdir_m1,
                scope=sc_m1,
            )

            class WrongIdProbeClient:
                def __init__(self) -> None:
                    self.last_tool_error = ""

                def call_tool(self, name: str, arguments: dict) -> dict | None:
                    self.last_tool_error = ""
                    if name == "jobs_list":
                        return {"jobs": [{"job_id": "image-other-done", "status": "completed", "progress": 1.0}]}
                    if name == "image_status":
                        # Returns a DIFFERENT job_id -> MUST NOT drop `image-target-keep`!
                        return {"job_id": "image-wrong-999", "status": "completed", "progress": 1.0}
                    return None

            ok_m1, _snap_m1, _ = syncd.poll_once(WrongIdProbeClient(), cache_dir=cdir_m1, scope=sc_m1)  # type: ignore[arg-type]
            self.assertTrue(ok_m1)
            tracked_m1 = model.load_tracked_active(sdir_m1)
            self.assertIn("image-target-keep", tracked_m1)
            self.assertEqual(tracked_m1["image-target-keep"].get("missing_polls"), 1)

            # --- 3. M4-r3: Repeated timestamp-less redacted failed job preserves `observed_at` & NEVER refreshes `sticky_expire_at`! ---
            cdir_m4 = base / "cache-m4-r3"
            sc_m4 = "scopem4r3000"
            model.set_active_scope_id(sc_m4, cache_dir=cdir_m4)
            sdir_m4 = model.scope_dir(cdir_m4, sc_m4, create=True)

            raw_priv_fail = model.project_job_row({"job_id": "img-priv-fail-1", "service": "image", "status": "failed", "redacted": True})
            assert raw_priv_fail is not None
            self.assertTrue(raw_priv_fail["redacted"])
            self.assertEqual(raw_priv_fail["updated_at"], 0.0)

            snap_t0 = syncd._publish_merged(
                [raw_priv_fail],
                cache_dir=cdir_m4,
                source="poll",
                scope=sc_m4,
                replace_scope_list=True,
            )
            obs_t0 = snap_t0["items"][0]["observed_at"]
            sticky_t0 = snap_t0["sticky_expire_at"]
            self.assertGreater(obs_t0, 0.0)

            time.sleep(0.06)
            # Re-poll same timestamp-less redacted failed job (also passes through build_snapshot's apply_redacted_floor & dedup!)
            raw_priv_fail_2 = model.project_job_row({"job_id": "img-priv-fail-1", "service": "image", "status": "failed", "redacted": True})
            assert raw_priv_fail_2 is not None
            snap_t1 = syncd._publish_merged(
                [raw_priv_fail_2],
                cache_dir=cdir_m4,
                source="poll",
                scope=sc_m4,
                replace_scope_list=True,
            )
            self.assertEqual(snap_t1["items"][0]["observed_at"], obs_t0)
            self.assertEqual(snap_t1["sticky_expire_at"], sticky_t0)

            # Direct build_snapshot dedup test with duplicate redacted rows & redacted_floor at now = T0 + 400s
            dup_snap = model.build_snapshot(
                [
                    model.redacted_row("img-priv-fail-1", "image", "failed", 0.0, observed_at=1000.0),
                    model.redacted_row("img-priv-fail-1", "image", "failed", 0.0),
                ],
                scope=sc_m4,
                now=1400.0,
                redacted_floor={"img-priv-fail-1": 0.0},
                observed_terminal={"img-priv-fail-1": 1000.0},
            )
            self.assertEqual(dup_snap["items"][0]["observed_at"], 1000.0)
            self.assertEqual(dup_snap["sticky_expire_at"], 1300.0)

            # --- 4. M7-r3: Switching back to older cache after another cache updated wrapped user command ---
            cc_m7 = base / "m7-r3-settings.json"
            c1 = base / "cache-m7-c1"
            c2 = base / "cache-m7-c2"
            cc_m7.write_text(json.dumps({"statusLine": {"type": "command", "command": "old-user-bar"}}), encoding="utf-8")
            # Install in C1 -> C1 journal records original_statusLine = old-user-bar
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=c1)
            # User updates statusLine to new-user-bar and installs in C2 (C1 journal remains stale on disk!)
            cc_m7.write_text(json.dumps({"statusLine": {"type": "command", "command": "new-user-bar"}}), encoding="utf-8")
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=c2)
            self.assertIn("new-user-bar", json.loads(cc_m7.read_text(encoding="utf-8"))["statusLine"]["command"])

            # Direct uninstall from C1 (with stale journal) MUST NOT restore old-user-bar; it unwraps new-user-bar!
            rep_un_direct = cli.uninstall_statusline(clients=["claude"], apply=False, settings_override={"claude": cc_m7}, cache_dir=c1)
            self.assertEqual(rep_un_direct[0]["restored"]["command"], "new-user-bar")

            # Reinstall back in C1 MUST NOT inherit C1's stale original_statusLine (`old-user-bar`)!
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=c1)
            c1_meta = json.loads(cli._install_meta_path(c1, "claude", cc_m7).read_text(encoding="utf-8"))
            self.assertFalse(c1_meta["has_original_statusLine"])
            self.assertIsNone(c1_meta["original_statusLine"])
            # Uninstall from C1 now restores `new-user-bar`, NOT `old-user-bar`!
            cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_m7}, cache_dir=c1)
            self.assertEqual(json.loads(cc_m7.read_text(encoding="utf-8"))["statusLine"]["command"], "new-user-bar")

            # --- 5. L1/M6-r3: Companion registry write & conditional cleanup share the SAME scope publish_lock ---
            cdir_m6 = base / "cache-m6-r3"
            companion._write_companion_registry(
                cdir_m6,
                {"pid": os.getpid(), "port": 18791, "launcher": "a", "control_secret": "sec-old", "scope_override": None},
                scope_override=None,
            )
            lock_dir = companion._registry_lock_dir(cdir_m6, None)
            cleanup_result: list[bool] = []
            cleanup_started = threading.Event()

            def _old_instance_cleanup() -> None:
                cleanup_started.set()
                cleanup_result.append(
                    companion._cleanup_companion_registry_if_owner(cdir_m6, "sec-old", scope_override=None)
                )

            with model.publish_lock(lock_dir):
                th_clean = threading.Thread(target=_old_instance_cleanup)
                th_clean.start()
                cleanup_started.wait(timeout=2.0)
                time.sleep(0.05)
                # While holding the SAME lock, newer instance overwrites the registry with sec-new
                model.atomic_write_text(
                    companion._registry_path(cdir_m6, None),
                    json.dumps({"pid": os.getpid(), "port": 18793, "launcher": "b", "control_secret": "sec-new", "scope_override": None}) + "\n",
                    mode=0o600,
                )
            th_clean.join(timeout=3.0)
            self.assertFalse(th_clean.is_alive())
            self.assertEqual(cleanup_result, [False])
            # Newer instance's registry MUST still exist intact!
            surviving = json.loads(companion._registry_path(cdir_m6, None).read_text(encoding="utf-8"))
            self.assertEqual(surviving["control_secret"], "sec-new")
            # Cleanup by actual owner removes it cleanly
            self.assertTrue(companion._cleanup_companion_registry_if_owner(cdir_m6, "sec-new", scope_override=None))
            self.assertFalse(companion._registry_path(cdir_m6, None).exists())

    def test_r4_h2_h4_m1_m11_comprehensive_regressions(self):
        """R4 comprehensive HUD regressions:
        - H2-derived: foreground `wake --daemon` activates in parent and spawns daemon with `activate=False`,
          so a delayed A daemon starting AFTER B activated NEVER steals `active-scope` back to A.
        - H4-derived: process-group TERM -> delayed KILL kills SIGTERM-ignoring grandchildren and
          orphaned descendants in BOTH `vagaa-hud-line` and degraded trampoline (< 8192B, POSIX sh).
        - M1: JSON-RPC strict `id == req_id` (JSON & SSE), reject generic `not_found` / unattributed /
          wrong-target errors, drop ONLY on target-matched `job_not_found` / `run_not_found` / `chain_not_found`.
        - M11: `poll_once` probing `director_status` accepts upstream `job_id` response.
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # --- 1. H2-derived: wake --daemon parent activates & child receives activate=False ---
            cdir_h2 = base / "cache-h2-r4"
            cfg_a = base / "cfg-a"
            cfg_b = base / "cfg-b"
            creds.save_credentials_to_keychain("http://127.0.0.1:1/a/mcp", "tok-h2-a", config_dir=cfg_a, use_keychain=False)
            creds.save_credentials_to_keychain("http://127.0.0.1:1/b/mcp", "tok-h2-b", config_dir=cfg_b, use_keychain=False)
            scope_a = model.compute_scope_id("http://127.0.0.1:1/a/mcp", "tok-h2-a")
            scope_b = model.compute_scope_id("http://127.0.0.1:1/b/mcp", "tok-h2-b")

            captured_payloads: list[dict] = []

            class _FakeStdin:
                def __init__(self) -> None:
                    self._buf = bytearray()

                def write(self, data: bytes) -> int:
                    self._buf.extend(data)
                    return len(data)

                def close(self) -> None:
                    captured_payloads.append(json.loads(self._buf.decode("utf-8")))

            class _FakeProc:
                def __init__(self) -> None:
                    self.stdin = _FakeStdin()

            orig_popen = cli.subprocess.Popen
            cli.subprocess.Popen = lambda *a, **kw: _FakeProc()  # type: ignore[assignment]
            try:
                rc_a = cli.main(["--cache-dir", str(cdir_h2), "wake", "--daemon", "--config-dir", str(cfg_a)])
                self.assertEqual(rc_a, 0)
            finally:
                cli.subprocess.Popen = orig_popen  # type: ignore[assignment]

            # Parent activated scope_a immediately AND passed activate=False to child daemon!
            self.assertEqual(model.load_active_scope_id(cdir_h2), scope_a)
            self.assertEqual(len(captured_payloads), 1)
            self.assertFalse(captured_payloads[0]["activate"])

            # Now B activates before delayed A daemon starts; delayed A daemon MUST exit cleanly without stealing B!
            model.set_active_scope(cdir_h2, scope_b, activate=True)
            self.assertEqual(model.load_active_scope_id(cdir_h2), scope_b)
            rc_late_a = syncd.run_syncd(
                url="http://127.0.0.1:1/a/mcp",
                token="tok-h2-a",
                cache_dir=cdir_h2,
                once=True,
                activate=captured_payloads[0]["activate"],
            )
            self.assertEqual(rc_late_a, 0)
            self.assertEqual(model.load_active_scope_id(cdir_h2), scope_b)

            # --- 2. H4-derived: Process-group TERM -> delayed KILL cleans SIGTERM-ignoring grandchildren ---
            self.assertLess(len(cli._TRAMPOLINE_SCRIPT.encode("utf-8")), 8192)
            syn = subprocess.run(["/bin/sh", "-n"], input=cli._TRAMPOLINE_SCRIPT, text=True, capture_output=True, timeout=5)
            self.assertEqual(syn.returncode, 0, syn.stderr)

            cdir_h4 = base / "cache-h4-r4"
            cdir_h4.mkdir(mode=0o700)
            tramp_h4 = cdir_h4 / "bin" / "vagaa-hud-line"
            tramp_h4.parent.mkdir(parents=True, mode=0o700)
            tramp_h4.write_text(cli._TRAMPOLINE_SCRIPT, encoding="utf-8")
            os.chmod(tramp_h4, 0o700)

            for label, script_path in (
                ("normal", str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")),
                ("degraded_trampoline", str(tramp_h4)),
            ):
                gpid_file = base / f"grandchild-{label}.pid"
                # Spawn a nested grandchild that traps SIGTERM and sleeps 30s; write its PID to gpid_file
                wrap_cmd = (
                    f"sh -c 'trap \"\" TERM; echo $$ > {shlex.quote(str(gpid_file))}; sleep 30' & wait"
                )
                env_h4 = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "VAGAA_HUD_CACHE_DIR": str(cdir_h4),
                    "VAGAA_HUD_WRAP_CMD": wrap_cmd,
                    "VAGAA_HUD_WRAP_TIMEOUT_S": "1",
                }
                t0 = time.monotonic()
                res_h4 = subprocess.run(
                    ["/bin/sh", script_path],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=env_h4,
                    timeout=8,
                )
                dt = time.monotonic() - t0
                self.assertEqual(res_h4.returncode, 0, f"{label}: {res_h4.stderr}")
                self.assertLess(dt, 5.5, f"{label} took too long: {dt:.2f}s")
                self.assertTrue(gpid_file.is_file(), f"{label}: grandchild never started")
                gpid = int(gpid_file.read_text(encoding="utf-8").strip())
                # Grandchild trapping SIGTERM MUST be dead via delayed SIGKILL on process group!
                time.sleep(0.15)
                alive = True
                try:
                    os.kill(gpid, 0)
                except ProcessLookupError:
                    alive = False
                except PermissionError:
                    alive = True
                if alive:
                    try:
                        os.kill(gpid, signal.SIGKILL)
                    except OSError:
                        pass
                self.assertFalse(alive, f"{label}: SIGTERM-ignoring grandchild pid={gpid} leaked!")

            # Fast command leaving a SIGTERM-ignoring orphan grandchild MUST return output AND kill orphan!
            opid_file = base / "orphan.pid"
            orphan_cmd = (
                f"echo fast-orphan-ok; (trap '' TERM; echo $$ > {shlex.quote(str(opid_file))}; sleep 30) &"
            )
            res_orp = subprocess.run(
                ["/bin/sh", str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env={
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "VAGAA_HUD_CACHE_DIR": str(cdir_h4),
                    "VAGAA_HUD_WRAP_CMD": orphan_cmd,
                    "VAGAA_HUD_WRAP_TIMEOUT_S": "2",
                },
                timeout=8,
            )
            self.assertEqual(res_orp.returncode, 0, res_orp.stderr)
            self.assertIn("fast-orphan-ok", res_orp.stdout)
            if opid_file.is_file() and opid_file.read_text(encoding="utf-8").strip().isdigit():
                opid = int(opid_file.read_text(encoding="utf-8").strip())
                time.sleep(0.15)
                o_alive = True
                try:
                    os.kill(opid, 0)
                except ProcessLookupError:
                    o_alive = False
                except PermissionError:
                    o_alive = True
                if o_alive:
                    try:
                        os.kill(opid, signal.SIGKILL)
                    except OSError:
                        pass
                self.assertFalse(o_alive, f"SIGTERM-ignoring orphan pid={opid} leaked!")

            # --- 3. M1 & M11: Real HTTP MCP client JSON-RPC id matching, target-bound not_found & director_status job_id ---
            class StrictMcpHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or "0")
                    req = json.loads(self.rfile.read(n).decode("utf-8"))
                    m = req.get("method")
                    rid = req.get("id")
                    if m == "initialize":
                        body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18"}}).encode()
                        self.send_response(200)
                        self.send_header("Mcp-Session-Id", "sess-m1-r4")
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if m == "notifications/initialized":
                        self.send_response(202)
                        self.end_headers()
                        return
                    tname = req["params"]["name"]
                    targs = req["params"]["arguments"]
                    jid = targs.get("job_id") or targs.get("run_id") or ""

                    if tname == "jobs_list":
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"structuredContent": {"jobs": [{"job_id": "image-ok-1", "status": "completed", "progress": 1.0}]}}}
                        body = json.dumps(doc).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return

                    if jid == "image-wrong-rpc-id":
                        # Mismatched JSON-RPC response id (rid + 999) with job_not_found -> MUST be rejected as transient!
                        doc = {"jsonrpc": "2.0", "id": rid + 999, "result": {"isError": True, "structuredContent": {"error_code": "job_not_found", "job_id": jid}}}
                    elif jid == "image-wrong-sse-id":
                        # SSE stream with ONLY mismatched id -> MUST return None/transient!
                        sse = f"event: message\ndata: {json.dumps({'jsonrpc': '2.0', 'id': rid + 888, 'result': {'isError': True, 'structuredContent': {'error_code': 'job_not_found', 'job_id': jid}}})}\n\n".encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(sse)))
                        self.end_headers()
                        self.wfile.write(sse)
                        return
                    elif jid == "image-generic-nf":
                        # Generic `not_found` even with job_id -> MUST NOT drop immediately!
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"isError": True, "structuredContent": {"error_code": "not_found", "job_id": jid}}}
                    elif jid == "image-unattributed-nf":
                        # Task-specific code WITHOUT target attribution -> MUST NOT drop immediately!
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"isError": True, "structuredContent": {"error_code": "job_not_found"}}}
                    elif jid == "image-mismatch-target-nf":
                        # Task-specific code referencing a DIFFERENT job_id -> MUST NOT drop immediately!
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"isError": True, "structuredContent": {"error_code": "job_not_found", "job_id": "image-other-777"}}}
                    elif jid == "chain-exact-gone":
                        # Exact target-bound chain_not_found -> MUST drop immediately!
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"isError": True, "structuredContent": {"error_code": "chain_not_found", "chain_id": jid}}}
                    elif tname == "director_status" and jid == "director-r4-ok":
                        # M11: director_status(run_id=...) returns `job_id`!
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"structuredContent": {"job_id": jid, "status": "completed", "progress": 1.0}}}
                    else:
                        doc = {"jsonrpc": "2.0", "id": rid, "result": {"structuredContent": {}}}

                    body = json.dumps(doc).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = http.server.HTTPServer(("127.0.0.1", 0), StrictMcpHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                mcp_url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                client = syncd.StreamableMcpClient(mcp_url, "tok-m1-r4")
                cdir_m1r4 = base / "cache-m1-r4"
                sc_m1r4 = "scopem1r4000"
                model.set_active_scope_id(sc_m1r4, cache_dir=cdir_m1r4)
                sdir_m1r4 = model.scope_dir(cdir_m1r4, sc_m1r4, create=True)

                # Direct call_tool verification on all 5 reject cases + 1 drop case
                for keep_id in (
                    "image-wrong-rpc-id",
                    "image-wrong-sse-id",
                    "image-generic-nf",
                    "image-unattributed-nf",
                    "image-mismatch-target-nf",
                ):
                    self.assertIsNone(client.call_tool("image_status", {"job_id": keep_id}))
                    self.assertEqual(client.last_tool_error, "transient", keep_id)
                    self.assertEqual(client.last_tool_error_target, "", keep_id)

                self.assertIsNone(client.call_tool("workflow_status", {"job_id": "chain-exact-gone"}))
                self.assertEqual(client.last_tool_error, "not_found")
                self.assertEqual(client.last_tool_error_target, "chain-exact-gone")

                # Poll verification: retain generic/unattributed/wrong-id, drop exact chain_not_found, resolve director job_id!
                for tid, tname_ev in (
                    ("image-wrong-rpc-id", "mcp__media__image_submit"),
                    ("image-generic-nf", "mcp__media__image_submit"),
                    ("chain-exact-gone", "mcp__media__workflow_submit"),
                    ("director-r4-ok", "mcp__media__director_start"),
                ):
                    syncd.ingest_tool_event(
                        {"tool_name": tname_ev, "tool_response": {"job_id": tid, "status": "running", "progress": 0.3}},
                        cache_dir=cdir_m1r4,
                        scope=sc_m1r4,
                    )

                ok_p, snap_p, _ = syncd.poll_once(client, cache_dir=cdir_m1r4, scope=sc_m1r4)
                self.assertTrue(ok_p)
                assert snap_p is not None
                tracked_p = model.load_tracked_active(sdir_m1r4)
                self.assertIn("image-wrong-rpc-id", tracked_p)
                self.assertIn("image-generic-nf", tracked_p)
                self.assertNotIn("chain-exact-gone", tracked_p)
                self.assertNotIn("director-r4-ok", tracked_p)
                dir_items = [it for it in snap_p["items"] if it.get("id") == "director-r4-ok"]
                self.assertEqual(len(dir_items), 1)
                self.assertEqual(dir_items[0]["status"], "completed")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_r5_h4_non_pgid_fallback_and_m1a_m1b_regressions(self):
        """R5 comprehensive HUD regressions:
        - H4-derived: When no independent process group is available (recursive fallback path),
          snapshot all descendants BEFORE SIGTERM, check alive across the full saved PID set
          (catching reparented grandchildren after root/parent exits on TERM), merge any new
          descendants, and SIGKILL all surviving PIDs. Verified for BOTH vagaa-hud-line and
          degraded trampoline (< 8192B, /bin/sh -n clean).
        - M1-A: Require a SINGLE explicit structured error object carrying BOTH task-specific
          not-found code AND structured target ID (reject free-text mentions & split objects).
        - M1-B: Any error envelope (`ok: false` / `error` / `isError: true`) or probe missing a
          valid `status` stays `transient` and preserves tracked active jobs (never projected as
          `status="unknown"` and evicted!).
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # --- 1. H4-derived: Forced non-pgid recursive fallback path (reparented SIGTERM-ignoring grandchild) ---
            self.assertLess(len(cli._TRAMPOLINE_SCRIPT.encode("utf-8")), 8192)
            for script_label, script_text in (
                ("trampoline", cli._TRAMPOLINE_SCRIPT),
                ("vagaa-hud-line", (PLUGIN_ROOT / "scripts" / "vagaa-hud-line").read_text(encoding="utf-8")),
            ):
                syn = subprocess.run(["/bin/sh", "-n"], input=script_text, text=True, capture_output=True, timeout=5)
                self.assertEqual(syn.returncode, 0, f"{script_label}: {syn.stderr}")

            # Build a restricted PATH with NO setsid and a `ps` wrapper that forces `_wpgid=""`
            # (simulating an environment where neither setsid nor set -m yields a separate pgid)
            # while passing `ps -eo pid=,ppid=` straight through to real /bin/ps!
            fake_bin = base / "no-pgid-bin"
            fake_bin.mkdir(mode=0o700)
            real_ps = shutil.which("ps") or "/bin/ps"
            for tool_name in (
                "sh", "awk", "sleep", "mktemp", "mkfifo", "chmod", "head",
                "dd", "tr", "mv", "rm", "date", "stat", "cat", "dirname", "kill", "echo",
            ):
                real_path = shutil.which(tool_name)
                if real_path:
                    (fake_bin / tool_name).symlink_to(real_path)
            ps_wrapper = fake_bin / "ps"
            ps_wrapper.write_text(
                f"#!/bin/sh\n"
                f"case \"$*\" in\n"
                f"  *-o*pgid=*) echo 1; exit 0 ;;\n"
                f"  *) exec {shlex.quote(real_ps)} \"$@\" ;;\n"
                f"esac\n",
                encoding="utf-8",
            )
            os.chmod(ps_wrapper, 0o700)

            cdir_h4 = base / "cache-h4-r5"
            cdir_h4.mkdir(mode=0o700)
            tramp_h4 = cdir_h4 / "bin" / "vagaa-hud-line"
            tramp_h4.parent.mkdir(parents=True, mode=0o700)
            tramp_h4.write_text(cli._TRAMPOLINE_SCRIPT, encoding="utf-8")
            os.chmod(tramp_h4, 0o700)

            for label, script_path in (
                ("normal_fallback", str(PLUGIN_ROOT / "scripts" / "vagaa-hud-line")),
                ("trampoline_fallback", str(tramp_h4)),
            ):
                gpid_file = base / f"r5-gc-{label}.pid"
                ggpid_file = base / f"r5-ggc-{label}.pid"
                # Parent exits on TERM (reparenting grandchild to PID 1); grandchild ignores TERM and spawns sleep 30!
                wrap_cmd = (
                    f"sh -c 'trap \"\" TERM; echo $$ > {shlex.quote(str(gpid_file))}; "
                    f"sleep 30 & echo $! > {shlex.quote(str(ggpid_file))}; wait' & wait"
                )
                env_h4 = {
                    "PATH": str(fake_bin),
                    "HOME": tmp,
                    "VAGAA_HUD_CACHE_DIR": str(cdir_h4),
                    "VAGAA_HUD_WRAP_CMD": wrap_cmd,
                    "VAGAA_HUD_WRAP_TIMEOUT_S": "1",
                }
                t0 = time.monotonic()
                res_h4 = subprocess.run(
                    ["/bin/sh", script_path],
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    env=env_h4,
                    timeout=10,
                )
                dt = time.monotonic() - t0
                self.assertEqual(res_h4.returncode, 0, f"{label}: {res_h4.stderr}")
                self.assertLess(dt, 6.0, f"{label} took too long: {dt:.2f}s")
                self.assertTrue(gpid_file.is_file(), f"{label}: grandchild never started")
                self.assertTrue(ggpid_file.is_file(), f"{label}: great-grandchild never started")
                time.sleep(0.15)
                for pkind, pfile in (("grandchild", gpid_file), ("great-grandchild", ggpid_file)):
                    pid = int(pfile.read_text(encoding="utf-8").strip())
                    alive = True
                    try:
                        os.kill(pid, 0)
                    except ProcessLookupError:
                        alive = False
                    except PermissionError:
                        alive = True
                    if alive:
                        try:
                            os.kill(pid, signal.SIGKILL)
                        except OSError:
                            pass
                    self.assertFalse(alive, f"{label}: reparented {pkind} pid={pid} leaked in non-pgid fallback!")

            # --- 2. M1-A: Single explicit structured error object required (no free-text, no split objects) ---
            # Valid single structured error objects -> True
            self.assertTrue(syncd._is_tool_not_found(
                {"isError": True, "structuredContent": {"error_code": "job_not_found", "job_id": "img-r5-1"}},
                target_id="img-r5-1",
            ))
            self.assertTrue(syncd._is_tool_not_found(
                {"isError": True, "content": [{"type": "text", "text": json.dumps({"error_code": "run_not_found", "run_id": "run-r5-1"})}]},
                target_id="run-r5-1",
            ))
            self.assertTrue(syncd._is_explicit_job_not_found_payload(
                {"code": -32000, "message": "missing", "data": {"error_code": "chain_not_found", "chain_id": "chain-r5-1"}},
                target_id="chain-r5-1",
            ))
            self.assertTrue(syncd._is_explicit_job_not_found_payload(
                {"ok": False, "error": {"code": "job_not_found", "job_id": "img-r5-1"}},
                target_id="img-r5-1",
            ))

            # Reject free text mentioning target_id AND split code/ID across separate dicts/blocks!
            for bad_nf in (
                {"isError": True, "content": [{"type": "text", "text": "job_not_found: parent img-r5-1 missing child img-other"}]},
                {"isError": True, "structuredContent": {"error_code": "job_not_found", "message": "while inspecting img-r5-1, subjob missing"}},
                {"isError": True, "structuredContent": {"job_id": "img-r5-1", "error": {"code": "job_not_found"}}},
                {"isError": True, "content": [
                    {"type": "text", "text": json.dumps({"error_code": "job_not_found"})},
                    {"type": "text", "text": json.dumps({"job_id": "img-r5-1"})},
                ]},
                {"isError": True, "structuredContent": {"error_code": "job_not_found", "job_id": "img-r5-1"},
                 "content": [{"type": "text", "text": json.dumps({"job_id": "img-conflict"})}]},
            ):
                self.assertFalse(syncd._is_tool_not_found(bad_nf, target_id="img-r5-1"), f"must reject: {bad_nf}")

            self.assertFalse(syncd._is_explicit_job_not_found_payload(
                {"code": -32000, "message": "job_not_found: img-r5-1", "data": {"job_id": "img-r5-1"}},
                target_id="img-r5-1",
            ))
            self.assertFalse(syncd._is_explicit_job_not_found_payload(
                {"code": -32601, "message": "Method not found", "data": {"error_code": "job_not_found", "job_id": "img-r5-1"}},
                target_id="img-r5-1",
            ))

            # --- 3. M1-B: Ordinary error envelopes & missing-status probes MUST stay transient & preserve active jobs ---
            class M1BProbeHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or "0")
                    req = json.loads(self.rfile.read(n).decode("utf-8"))
                    m = req.get("method")
                    rid = req.get("id")
                    if m == "initialize":
                        body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"protocolVersion": "2025-06-18"}}).encode()
                        self.send_response(200)
                        self.send_header("Mcp-Session-Id", "sess-m1b-r5")
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if m == "notifications/initialized":
                        self.send_response(202)
                        self.end_headers()
                        return
                    tname = req["params"]["name"]
                    targs = req["params"]["arguments"]
                    jid = targs.get("job_id") or targs.get("run_id") or ""
                    if tname == "jobs_list":
                        sc: dict = {"jobs": [{"job_id": "image-other-done", "status": "completed", "progress": 1.0}]}
                    elif jid == "image-m1b-okfalse":
                        # Ordinary ok:false error WITH matching job_id -> MUST be transient, NEVER status="unknown"!
                        sc = {"ok": False, "job_id": jid, "error_code": "backend_busy", "error": "try again"}
                    elif jid == "image-m1b-errfield":
                        # Error field without valid status -> MUST be transient!
                        sc = {"job_id": jid, "error": "temporary db lock"}
                    elif jid == "image-m1b-nostatus":
                        # Missing status field -> MUST be transient, NEVER projected to unknown!
                        sc = {"job_id": jid, "service": "image"}
                    elif jid == "image-m1b-badstatus":
                        # Unrecognized status -> normalizes to unknown -> MUST be transient!
                        sc = {"job_id": jid, "status": "mysterious_state"}
                    elif jid == "image-m1b-realfail":
                        # Legitimate terminal failed job -> MUST succeed and transition to failed!
                        sc = {"job_id": jid, "status": "failed", "error": "CUDA out of memory"}
                    else:
                        sc = {}
                    body = json.dumps({"jsonrpc": "2.0", "id": rid, "result": {"structuredContent": sc}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = http.server.HTTPServer(("127.0.0.1", 0), M1BProbeHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                mcp_url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                client = syncd.StreamableMcpClient(mcp_url, "tok-m1b-r5")
                cdir_m1b = base / "cache-m1b-r5"
                sc_m1b = "scopem1br500"
                model.set_active_scope_id(sc_m1b, cache_dir=cdir_m1b)
                sdir_m1b = model.scope_dir(cdir_m1b, sc_m1b, create=True)

                # Direct call_tool verification: all 4 bad/error responses return None + transient
                transient_ids = (
                    "image-m1b-okfalse",
                    "image-m1b-errfield",
                    "image-m1b-nostatus",
                    "image-m1b-badstatus",
                )
                for tid in transient_ids:
                    self.assertIsNone(client.call_tool("image_status", {"job_id": tid}), tid)
                    self.assertEqual(client.last_tool_error, "transient", tid)
                    self.assertEqual(client.last_tool_error_target, "", tid)

                # Legitimate failed job still returns normally
                fail_doc = client.call_tool("image_status", {"job_id": "image-m1b-realfail"})
                self.assertIsNotNone(fail_doc)
                assert fail_doc is not None
                self.assertEqual(fail_doc["status"], "failed")

                # Poll verification: seed all 4 transient jobs (exact MAX_PROBES_PER_POLL=4)
                for tid in transient_ids:
                    syncd.ingest_tool_event(
                        {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": tid, "status": "running", "progress": 0.4}},
                        cache_dir=cdir_m1b,
                        scope=sc_m1b,
                    )
                ok_p, snap_p, _ = syncd.poll_once(client, cache_dir=cdir_m1b, scope=sc_m1b)
                self.assertTrue(ok_p)
                assert snap_p is not None
                tracked_after = model.load_tracked_active(sdir_m1b)
                for tid in transient_ids:
                    self.assertIn(tid, tracked_after, f"M1-B regression: {tid} was evicted from tracked_active!")
                    self.assertEqual(tracked_after[tid]["status"], "running", tid)
                    self.assertEqual(tracked_after[tid].get("missing_polls"), 1, tid)

                # Direct _publish_merged defense-in-depth: incoming unknown row MUST NOT evict tracked active job
                unknown_row = model.project_job_row({"job_id": "image-m1b-okfalse"})
                assert unknown_row is not None
                self.assertEqual(unknown_row["status"], "unknown")
                syncd._publish_merged(
                    [unknown_row],
                    cache_dir=cdir_m1b,
                    source="test:unknown-guard",
                    scope=sc_m1b,
                    replace_scope_list=True,
                )
                tracked_guard = model.load_tracked_active(sdir_m1b)
                self.assertIn("image-m1b-okfalse", tracked_guard)
                self.assertEqual(tracked_guard["image-m1b-okfalse"]["status"], "running")

                # Legitimate failed job transitions out of tracked_active cleanly
                syncd.ingest_tool_event(
                    {"tool_name": "mcp__media__image_submit", "tool_response": {"job_id": "image-m1b-realfail", "status": "running", "progress": 0.2}},
                    cache_dir=cdir_m1b,
                    scope=sc_m1b,
                )
                # Poll once (realfail has last_probed_at=0 so it is probed first!)
                ok_p2, snap_p2, _ = syncd.poll_once(client, cache_dir=cdir_m1b, scope=sc_m1b)
                self.assertTrue(ok_p2)
                assert snap_p2 is not None
                tracked_after2 = model.load_tracked_active(sdir_m1b)
                self.assertNotIn("image-m1b-realfail", tracked_after2)
                rf_items = [it for it in snap_p2["items"] if it.get("id") == "image-m1b-realfail"]
                self.assertEqual(len(rf_items), 1)
                self.assertEqual(rf_items[0]["status"], "failed")
            finally:
                srv.shutdown()
                srv.server_close()

    def test_hud_ui_overhaul_web_daemon_trampolines_render_and_commands(self):
        """Verify /vagaa-media:hud commands, progressive idle bar, CLI/PATH trampolines, and non-blocking web daemon."""
        # 1. Slash command & plugin.json invariants
        hud_cmd_md = (PLUGIN_ROOT / "commands" / "hud.md").read_text(encoding="utf-8")
        self.assertIn("name: hud", hud_cmd_md)
        self.assertIn("fenced code block", hud_cmd_md)
        self.assertIn("web --open", hud_cmd_md)
        self.assertIn("vagaa-hud show", hud_cmd_md)
        media_hud_md = (PLUGIN_ROOT / "commands" / "media-hud.md").read_text(encoding="utf-8")
        self.assertIn("/vagaa-media:hud", media_hud_md)
        self.assertIn("fenced code block", media_hud_md)
        self.assertIn("web --open", media_hud_md)
        pj = json.loads((PLUGIN_ROOT / ".claude-plugin" / "plugin.json").read_text(encoding="utf-8"))
        self.assertIs(pj["userConfig"]["media_mcp_token"].get("sensitive"), True)
        self.assertIs(pj["userConfig"]["media_mcp_token"].get("required"), True)

        # 2. Progressive idle statusline & terminal drawer footer
        wide_idle = render.render_idle_statusline(None, max_cols=72, color=False)
        self.assertEqual(wide_idle, "○ media 就绪 · /vagaa-media:hud")
        narrow_idle = render.render_idle_statusline(None, max_cols=24, color=False)
        self.assertEqual(narrow_idle, "○ media 就绪")
        self.assertNotIn("/vagaa", narrow_idle)

        done_snap = model.build_snapshot(
            [model.project_job_row({"job_id": "img-old-1", "service": "image", "status": "completed", "progress": 1.0, "updated_at": 100})],
            scope="demo",
            now=2000,
        )
        wide_done = render.render_statusline(done_snap, mode="ribbon", auto_reveal=False, max_cols=72, color=False, now=2000)
        self.assertEqual(wide_done, "○ media 就绪 · 1完成 · /vagaa-media:hud")
        narrow_done = render.render_statusline(done_snap, mode="ribbon", auto_reveal=False, max_cols=16, color=False, now=2000)
        self.assertEqual(narrow_done, "○ media 就绪")

        for snap_arg in (None, model.demo_snapshot()):
            drawer_txt = render.render_terminal_drawer(snap_arg, mode_cfg={"mode": "ribbon", "auto_reveal": False}, color=False)
            self.assertIn("/vagaa-media:hud web（开网页）· /vagaa-media:hud off|mini|ribbon", drawer_txt)

        # 3. Companion HTML layout & UX invariants
        self.assertIn("white-space: nowrap; flex-shrink: 0;", companion.COMPANION_HTML)
        self.assertIn("brand-info", companion.COMPANION_HTML)
        self.assertIn("终端底栏档位", companion.COMPANION_HTML)
        self.assertIn("打开媒体库后台", companion.COMPANION_HTML)
        self.assertIn('document.getElementById("viewRibbon").addEventListener("click"', companion.COMPANION_HTML)
        self.assertIn("let webExpanded = true;", companion.COMPANION_HTML)

        # 4. CLI trampoline (`<cache>/bin/vagaa-hud`) + immutable one-time `~/.local/bin/vagaa-hud`
        syn_cli = subprocess.run(["/bin/sh", "-n"], input=cli._HUD_CLI_TRAMPOLINE_SCRIPT, text=True, capture_output=True, timeout=5)
        self.assertEqual(syn_cli.returncode, 0, syn_cli.stderr)
        syn_lbin = subprocess.run(["/bin/sh", "-n"], input=cli._LOCAL_BIN_TRAMPOLINE_SCRIPT, text=True, capture_output=True, timeout=5)
        self.assertEqual(syn_lbin.returncode, 0, syn_lbin.stderr)

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache"
            lbin = base / "local-bin"
            lbin.mkdir(mode=0o755)

            cli.ensure_trampoline(cdir, install_local_bin=True, local_bin_dir=lbin)
            cli_tramp = cli.cli_trampoline_path(cdir)
            lbin_hud = lbin / "vagaa-hud"
            self.assertTrue(cli_tramp.is_file() and os.access(cli_tramp, os.X_OK))
            self.assertTrue(lbin_hud.is_file() and os.access(lbin_hud, os.X_OK))
            # Parent dir permissions preserved (not forced to 0700)
            self.assertEqual(stat.S_IMODE(os.lstat(lbin).st_mode), 0o755)

            # Running the local-bin trampoline works with isolated HOME/VAGAA_HUD_CACHE_DIR
            env_tramp = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_HUD_CACHE_DIR": str(cdir)}
            r_tr = subprocess.run([str(lbin_hud), "status"], capture_output=True, text=True, env=env_tramp, timeout=10)
            self.assertEqual(r_tr.returncode, 0, r_tr.stderr)
            self.assertIn('"mode_cfg"', r_tr.stdout)

            # Foreign file in ~/.local/bin/vagaa-hud MUST NEVER be overwritten
            lbin_foreign = base / "local-bin-foreign"
            lbin_foreign.mkdir(mode=0o755)
            foreign_cmd = lbin_foreign / "vagaa-hud"
            foreign_cmd.write_text("#!/bin/sh\necho foreign-user-tool\n", encoding="utf-8")
            foreign_cmd.chmod(0o755)
            res_for = cli.install_local_bin_trampoline(lbin_foreign)
            self.assertFalse(res_for["installed"])
            self.assertTrue(res_for["conflict"])
            self.assertEqual(res_for["reason"], "exists_other")
            self.assertIn("foreign-user-tool", foreign_cmd.read_text(encoding="utf-8"))

            # Symlink in ~/.local/bin/vagaa-hud MUST NEVER be overwritten
            lbin_sym = base / "local-bin-sym"
            lbin_sym.mkdir(mode=0o755)
            (lbin_sym / "vagaa-hud").symlink_to(foreign_cmd)
            res_sym = cli.install_local_bin_trampoline(lbin_sym)
            self.assertFalse(res_sym["installed"])
            self.assertTrue(res_sym["conflict"])
            self.assertEqual(res_sym["reason"], "exists_other")

            # 5. Non-blocking `vagaa-hud web --demo` daemon lifecycle (<1.5s), auth checks, reuse & `--stop`
            import socket
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                free_port = s.getsockname()[1]

            hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")
            env_web = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "VAGAA_HUD_NO_OPEN": "1",
            }
            try:
                t0 = time.monotonic()
                r_start = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(free_port), "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                dt = time.monotonic() - t0
                self.assertEqual(r_start.returncode, 0, r_start.stderr)
                self.assertLess(dt, 2.5, f"web daemon start unexpectedly slow: {dt:.2f}s")
                start_info = json.loads(r_start.stdout)
                self.assertEqual(start_info["port"], free_port)
                self.assertFalse(start_info["reused"])
                self.assertTrue(start_info["file_url"].startswith("file://"))

                # Unauthenticated /api/ping and /api/shutdown MUST return 403
                for ep in ("/api/ping", "/api/shutdown"):
                    req_bad = urllib.request.Request(f"http://127.0.0.1:{free_port}{ep}", data=b"{}", method="POST")
                    with self.assertRaises(urllib.error.HTTPError) as ctx_ep:
                        urllib.request.urlopen(req_bad, timeout=3)
                    self.assertEqual(ctx_ep.exception.code, 403, ep)
                    ctx_ep.exception.close()

                # Reuse running daemon
                r_reuse = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(free_port), "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_reuse.returncode, 0, r_reuse.stderr)
                reuse_info = json.loads(r_reuse.stdout)
                self.assertTrue(reuse_info["reused"])
                self.assertEqual(reuse_info["pid"], start_info["pid"])

                # Status check reports running
                r_st = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--status", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_st.returncode, 0, r_st.stderr)
                st_info = json.loads(r_st.stdout)
                self.assertTrue(st_info["running"])
                self.assertEqual(st_info["port"], free_port)

                # Clean stop tears down process, registry, and listening port
                r_stop = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--stop", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_stop.returncode, 0, r_stop.stderr)
                stop_info = json.loads(r_stop.stdout)
                self.assertTrue(stop_info["stopped"])
                self.assertFalse((cdir / "companion-demo.json").exists())

                r_st2 = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--status", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertFalse(json.loads(r_st2.stdout)["running"])
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", free_port), timeout=0.5):
                        pass
            finally:
                subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--stop"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=5,
                )

    def test_astra_r7_high1_high2_high3_daemon_lifecycle_legacy_stop_and_port_switch(self):
        """H1+H2+H3: per-scope lifecycle lock dedups concurrent starts; stop preserves live/legacy registries; port switch validates before stopping."""
        import concurrent.futures
        import http.server
        import socket

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache"
            env_web = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
                "VAGAA_HUD_NO_OPEN": "1",
            }

            # H1: 3 concurrent `web --demo --port <p>` invocations MUST converge on ONE daemon PID/port
            p1 = _free_port()
            try:
                def _call_start() -> subprocess.CompletedProcess[str]:
                    return subprocess.run(
                        [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(p1), "--json"],
                        capture_output=True,
                        text=True,
                        env=env_web,
                        timeout=15,
                    )

                with concurrent.futures.ThreadPoolExecutor(max_workers=3) as ex:
                    results = list(ex.map(lambda _: _call_start(), range(3)))
                docs = []
                for r in results:
                    self.assertEqual(r.returncode, 0, r.stderr)
                    docs.append(json.loads(r.stdout))
                pids = {int(d["pid"]) for d in docs}
                ports = {int(d["port"]) for d in docs}
                self.assertEqual(len(pids), 1, f"concurrent web starts spawned multiple daemons: {docs}")
                self.assertEqual(ports, {p1})
                self.assertEqual(sum(1 for d in docs if not d.get("reused")), 1)
                self.assertEqual(sum(1 for d in docs if d.get("reused")), 2)
                orig_pid = next(iter(pids))
                lock_file = cdir / "companion-demo.lifecycle.lock"
                self.assertTrue(lock_file.is_file())
                self.assertEqual(stat.S_IMODE(os.lstat(lock_file).st_mode), 0o600)

                # H3a: Invalid explicit port (0 / 70000) MUST fail non-zero and keep original daemon untouched
                for bad_p in (0, 70000):
                    r_bad = subprocess.run(
                        [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(bad_p), "--json"],
                        capture_output=True,
                        text=True,
                        env=env_web,
                        timeout=10,
                    )
                    self.assertEqual(r_bad.returncode, 1)
                    bad_doc = json.loads(r_bad.stdout)
                    self.assertFalse(bad_doc.get("ok"))
                    st_after = companion.ping_companion(cdir, scope_override="demo")
                    self.assertIsNotNone(st_after)
                    self.assertEqual(st_after["pid"], orig_pid)
                    self.assertEqual(st_after["port"], p1)

                # H3b: Switching to an already-occupied port MUST keep original daemon alive & untouched
                occ_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                occ_sock.bind(("127.0.0.1", 0))
                occ_sock.listen(1)
                occ_port = occ_sock.getsockname()[1]
                try:
                    r_occ = subprocess.run(
                        [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(occ_port), "--json"],
                        capture_output=True,
                        text=True,
                        env=env_web,
                        timeout=10,
                    )
                    self.assertEqual(r_occ.returncode, 1)
                    occ_doc = json.loads(r_occ.stdout)
                    self.assertFalse(occ_doc.get("ok"))
                    st_still = companion.ping_companion(cdir, scope_override="demo")
                    self.assertIsNotNone(st_still)
                    self.assertEqual(st_still["pid"], orig_pid)
                    self.assertEqual(st_still["port"], p1)
                finally:
                    occ_sock.close()

                # H3c: Explicit different port while ALIVE MUST fail-closed (exit 1, port_in_use_by_existing)
                #      keeping original daemon & registry 100% untouched; after running stop_command, p2 starts cleanly!
                p2 = _free_port()
                r_sw = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(p2), "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_sw.returncode, 1, r_sw.stdout + r_sw.stderr)
                sw_doc = json.loads(r_sw.stdout)
                self.assertFalse(sw_doc.get("ok"))
                self.assertEqual(sw_doc["error"], "port_in_use_by_existing")
                self.assertEqual(sw_doc["running_port"], p1)
                self.assertEqual(sw_doc["requested_port"], p2)
                self.assertIn("--stop", sw_doc["stop_command"])
                # Original daemon on p1 MUST remain untouched, and p2 MUST NOT be listening
                st_p1_intact = companion.ping_companion(cdir, scope_override="demo")
                self.assertIsNotNone(st_p1_intact)
                self.assertEqual(st_p1_intact["port"], p1)
                self.assertEqual(st_p1_intact["pid"], orig_pid)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p2), timeout=0.4):
                        pass
                # Run emitted stop_command, then start on p2 cleanly
                stop_toks = shlex.split(sw_doc["stop_command"])
                r_stop_p1 = subprocess.run(
                    [hud_bin, *stop_toks[1:]],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_stop_p1.returncode, 0, r_stop_p1.stderr)
                r_p2_ok = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--port", str(p2), "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_p2_ok.returncode, 0, r_p2_ok.stderr)
                p2_doc = json.loads(r_p2_ok.stdout)
                self.assertEqual(p2_doc["port"], p2)
                self.assertNotEqual(p2_doc["pid"], orig_pid)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p1), timeout=0.5):
                        pass
            finally:
                subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir), "web", "--demo", "--stop"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=5,
                )

            # H2a + H3d: Legacy server supporting /api/relaunch (200) but returning 404 on /api/shutdown
            cdir_leg = base / "cache-legacy"
            model.ensure_secure_dir(cdir_leg)
            leg_secret = "legacy-ctrl-secret-01"
            launcher_leg = companion.write_launcher_html(cdir_leg, 18799, "tok-leg", scope_override="demo")

            class _LegacyHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    if self.path == "/api/relaunch":
                        body = json.dumps(
                            {
                                "launcher": str(launcher_leg),
                                "file_url": launcher_leg.resolve().as_uri(),
                                "scope_override": "demo",
                                "port": self.server.server_address[1],
                                "pid": os.getpid(),
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    self.send_error(404, "Not Found")

            leg_srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _LegacyHandler)
            leg_port = leg_srv.server_address[1]
            leg_thr = threading.Thread(target=leg_srv.serve_forever, daemon=True)
            leg_thr.start()
            try:
                reg_leg = companion._write_companion_registry(
                    cdir_leg,
                    {
                        "pid": os.getpid(),
                        "port": leg_port,
                        "launcher": str(launcher_leg),
                        "control_secret": leg_secret,
                        "scope_override": "demo",
                    },
                    scope_override="demo",
                )
                r_leg_stop = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_leg), "web", "--demo", "--stop", "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_leg_stop.returncode, 1)
                leg_stop_doc = json.loads(r_leg_stop.stdout)
                self.assertFalse(leg_stop_doc["stopped"])
                self.assertTrue(leg_stop_doc["was_running"])
                self.assertEqual(leg_stop_doc["error"], "legacy_unsupported_shutdown")
                self.assertEqual(leg_stop_doc["status_code"], 404)
                # Registry MUST remain intact!
                self.assertTrue(reg_leg.exists(), "Legacy live companion registry was wrongly deleted!")

                # H3d: Explicit port switch against unstoppable legacy companion MUST abort without spawning a 2nd daemon
                p_new = _free_port()
                r_leg_sw = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_leg), "web", "--demo", "--port", str(p_new), "--json"],
                    capture_output=True,
                    text=True,
                    env=env_web,
                    timeout=10,
                )
                self.assertEqual(r_leg_sw.returncode, 1)
                self.assertFalse(json.loads(r_leg_sw.stdout).get("ok"))
                self.assertTrue(reg_leg.exists())
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p_new), timeout=0.4):
                        pass
            finally:
                leg_srv.shutdown()
                leg_srv.server_close()

            # H2b: Dead process + connection_refused cleans stale registry; live process + connection_refused preserves it
            cdir_stale = base / "cache-stale"
            model.ensure_secure_dir(cdir_stale)
            dead_port = _free_port()
            reg_dead = companion._write_companion_registry(
                cdir_stale,
                {
                    "pid": 999999,
                    "port": dead_port,
                    "launcher": "",
                    "control_secret": "dead-sec",
                    "scope_override": "demo",
                },
                scope_override="demo",
            )
            res_dead = companion.stop_companion(cdir_stale, scope_override="demo")
            self.assertFalse(res_dead["was_running"])
            self.assertTrue(res_dead.get("cleaned_stale"))
            self.assertFalse(reg_dead.exists())

            sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(15)"])
            try:
                reg_alive = companion._write_companion_registry(
                    cdir_stale,
                    {
                        "pid": sleeper.pid,
                        "port": dead_port,
                        "launcher": "",
                        "control_secret": "alive-sec",
                        "scope_override": "demo",
                    },
                    scope_override="demo",
                )
                res_alive = companion.stop_companion(cdir_stale, scope_override="demo")
                self.assertFalse(res_alive["stopped"])
                self.assertTrue(res_alive["was_running"])
                self.assertEqual(res_alive["error"], "process_alive_connection_refused")
                self.assertTrue(reg_alive.exists(), "Live process registry deleted on connection_refused!")

                # H2c: /api/shutdown timeout preserves registry and returns structured error
                from unittest import mock as _mock
                with _mock.patch.object(companion, "_control_post", return_value=(None, None, "timeout")):
                    res_to = companion.stop_companion(cdir_stale, scope_override="demo")
                self.assertFalse(res_to["stopped"])
                self.assertTrue(res_to["was_running"])
                self.assertEqual(res_to["error"], "timeout")
                self.assertTrue(reg_alive.exists(), "Registry deleted on shutdown timeout!")
            finally:
                sleeper.terminate()
                sleeper.wait(timeout=5)

    def test_astra_r7_high4_and_m1_to_m6_comprehensive_regressions(self):
        """H4+M1+M2+M3+M4+M5+M6: atomic O_EXCL trampoline, surfaced status, same-origin links, clean JSON, non-TTY show, long asset layout."""
        import io
        from unittest import mock

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cdir = base / "cache"
            lbin = base / "local-bin"
            lbin.mkdir(mode=0o755)
            cc_cfg = base / "claude-settings.json"
            cc_cfg.write_text("{}", encoding="utf-8")

            # H4a: _atomic_create_exclusive refuses to overwrite an already-created external file
            dst = lbin / "vagaa-hud"
            dst.write_text("#!/bin/sh\necho external-winner\n", encoding="utf-8")
            dst.chmod(0o755)
            self.assertFalse(cli._atomic_create_exclusive(dst, cli._HUD_CLI_TRAMPOLINE_SCRIPT, mode=0o700))
            self.assertIn("external-winner", dst.read_text(encoding="utf-8"))

            # H4b: Simulated race where lstat sees FileNotFoundError then concurrent external file appears before O_CREAT|O_EXCL
            real_lstat = os.lstat
            race_dst = base / "local-bin-race" / "vagaa-hud"
            race_dst.parent.mkdir(mode=0o755)
            seen_first = {"done": False}

            def _racing_lstat(path, *a, **kw):
                if Path(path) == race_dst and not seen_first["done"]:
                    seen_first["done"] = True
                    race_dst.write_text("#!/bin/sh\necho concurrent-foreign\n", encoding="utf-8")
                    race_dst.chmod(0o755)
                    raise FileNotFoundError(str(path))
                return real_lstat(path, *a, **kw)

            with mock.patch("os.lstat", side_effect=_racing_lstat):
                res_race = cli.install_local_bin_trampoline(race_dst.parent, cache_dir=cdir)
            self.assertFalse(res_race["installed"])
            self.assertEqual(res_race["reason"], "exists_other")
            self.assertTrue(res_race["conflict"])
            self.assertIn("concurrent-foreign", race_dst.read_text(encoding="utf-8"))

            # H4c: Existing permanent plugin trampoline in local_bin returns `already_installed` with ZERO os.replace / ZERO writes
            upd_dir = base / "local-bin-upd"
            upd_dir.mkdir(mode=0o755)
            res_first = cli.install_local_bin_trampoline(upd_dir, cache_dir=cdir)
            self.assertTrue(res_first["installed"])
            self.assertEqual(res_first["reason"], "created")
            upd_dst = upd_dir / "vagaa-hud"
            first_st = os.lstat(upd_dst)
            first_txt = upd_dst.read_text(encoding="utf-8")
            self.assertIn(cli._LOCAL_BIN_PERMANENT_MAGIC, first_txt)
            with mock.patch("os.replace", side_effect=AssertionError("os.replace MUST NEVER run for local_bin trampoline")):
                res_same = cli.install_local_bin_trampoline(upd_dir, cache_dir=cdir)
            self.assertTrue(res_same["installed"])
            self.assertFalse(res_same["conflict"])
            self.assertEqual(res_same["reason"], "already_installed")
            after_st = os.lstat(upd_dst)
            self.assertEqual((after_st.st_dev, after_st.st_ino, after_st.st_mtime_ns), (first_st.st_dev, first_st.st_ino, first_st.st_mtime_ns))

            # M1: install (dry-run + apply) and doctor surface local_bin_status and fallback path on conflict
            rep_dry = cli.install_statusline(
                clients=["claude"],
                apply=False,
                settings_override={"claude": cc_cfg},
                cache_dir=cdir,
                local_bin_dir=lbin,
            )
            lbs_dry = rep_dry[0]["local_bin_status"]
            self.assertFalse(lbs_dry["installed"])
            self.assertTrue(lbs_dry["conflict"])
            self.assertEqual(lbs_dry["reason"], "exists_other")
            self.assertIn(str(cli.cli_trampoline_path(cdir)), lbs_dry["fallback_path"])

            rep_app = cli.install_statusline(
                clients=["claude"],
                apply=True,
                settings_override={"claude": cc_cfg},
                cache_dir=cdir,
                install_local_bin=True,
                local_bin_dir=lbin,
            )
            lbs_app = rep_app[0]["local_bin_status"]
            self.assertFalse(lbs_app["installed"])
            self.assertTrue(lbs_app["conflict"])
            self.assertIn("external-winner", dst.read_text(encoding="utf-8"))

            diag_conflict = cli.run_doctor(
                cache_dir=cdir,
                settings_override={"claude": cc_cfg, "sema": cc_cfg},
                local_bin_dir=lbin,
            )
            self.assertFalse(diag_conflict["ok"])
            self.assertTrue(diag_conflict["local_bin_status"]["conflict"])
            self.assertTrue(any(str(cli.cli_trampoline_path(cdir)) in iss for iss in diag_conflict["issues"]))

            # M2: Gateway links strictly follow active scope's bound gateway_origin (never leak default gateway A!)
            cdir_gw = base / "cache-gw"
            cfg_a = base / "cfg-a"
            creds.save_credentials_to_keychain("https://gw-a.example.com/mcp", "tok-a-secret", config_dir=cfg_a, use_keychain=False)
            scope_b = model.compute_scope_id("https://gw-b.example.com/mcp", "tok-b-secret")
            model.set_active_scope_id(scope_b, cache_dir=cdir_gw)
            snap_b = model.build_snapshot(
                [model.project_job_row({"job_id": "img-b-1", "service": "image", "status": "completed", "asset_id": "as-b1", "updated_at": time.time()})],
                scope=scope_b,
                gateway_origin=model.normalize_mcp_endpoint_to_gateway_origin("https://gw-b.example.com/mcp"),
            )
            render.write_rendered_artifacts(snap_b, cache_dir=cdir_gw, scope=scope_b)
            with mock.patch.dict(os.environ, {"VAGAA_MEDIA_CONFIG_DIR": str(cfg_a), "VAGAA_MEDIA_DISABLE_HOST_SETTINGS": "1"}):
                pl_b = companion.build_state_payload(cdir_gw)
            self.assertEqual(pl_b["gateway_base_url"], "https://gw-b.example.com")
            self.assertEqual(pl_b["admin_url"], "https://gw-b.example.com/admin")

            # Scope C without gateway_origin or scope-meta MUST hide links even though cfg_a has gw-a!
            scope_c = model.compute_scope_id("https://gw-c.example.com/mcp", "tok-c-secret")
            model.set_active_scope_id(scope_c, cache_dir=cdir_gw)
            snap_c = model.build_snapshot(
                [model.project_job_row({"job_id": "img-c-1", "service": "image", "status": "completed", "asset_id": "as-c1", "updated_at": time.time()})],
                scope=scope_c,
            )
            render.write_rendered_artifacts(snap_c, cache_dir=cdir_gw, scope=scope_c)
            with mock.patch.dict(os.environ, {"VAGAA_MEDIA_CONFIG_DIR": str(cfg_a), "VAGAA_MEDIA_DISABLE_HOST_SETTINGS": "1"}):
                pl_c = companion.build_state_payload(cdir_gw)
            self.assertEqual(pl_c["gateway_base_url"], "")
            self.assertEqual(pl_c["admin_url"], "")

            # Malicious / non-http gateway_origin rejected
            self.assertEqual(model.sanitize_gateway_base_url("javascript:alert(1)"), "")
            self.assertEqual(model.sanitize_gateway_base_url("https://u:p@gw.example.com/mcp"), "")
            self.assertEqual(model.sanitize_gateway_base_url("https://gw.example.com/mcp?tok=1"), "")
            self.assertEqual(model.sanitize_gateway_base_url("https://gw.example.com/sub/mcp"), "https://gw.example.com/sub")

            # M3 + M4: web --open separates auto-open vs manual link; missing xdg-open keeps web --json valid JSON
            import socket
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                wport = s.getsockname()[1]
            cdir_web = base / "cache-web-m34"
            try:
                # M4: Linux without xdg-open -> --json stdout MUST be strictly valid single JSON (zero stray text!)
                buf_out = io.StringIO()
                buf_err = io.StringIO()
                clean_env = {k: v for k, v in os.environ.items() if k != "VAGAA_HUD_NO_OPEN"}
                with (
                    mock.patch.dict(os.environ, clean_env, clear=True),
                    mock.patch.object(cli.sys, "platform", "linux"),
                    mock.patch.object(cli.shutil, "which", return_value=None),
                    mock.patch("sys.stdout", buf_out),
                    mock.patch("sys.stderr", buf_err),
                ):
                    rc_m4 = cli.main(["--cache-dir", str(cdir_web), "web", "--demo", "--port", str(wport), "--json"])
                self.assertEqual(rc_m4, 0, buf_err.getvalue())
                m4_doc = json.loads(buf_out.getvalue())
                self.assertFalse(m4_doc["opened"])
                self.assertEqual(m4_doc["open_note"], "no_browser_launcher")
                self.assertFalse(m4_doc["launcher_consumed"])
                self.assertTrue(m4_doc["file_url"].startswith("file://"))

                # M3a: Browser launch requested -> text omits old file:// link and points to `--no-open`
                buf_open_out = io.StringIO()
                with (
                    mock.patch.object(cli, "_open_browser_app", return_value=(True, "browser_app")),
                    mock.patch("sys.stdout", buf_open_out),
                ):
                    rc_m3a = cli.main(["--cache-dir", str(cdir_web), "web", "--demo", "--port", str(wport), "--open"])
                self.assertEqual(rc_m3a, 0)
                txt_open = buf_open_out.getvalue()
                self.assertNotIn("file://", txt_open)
                self.assertIn(f"vagaa-hud --cache-dir {shlex.quote(str(cdir_web.resolve()))} web --demo --no-open", txt_open)

                # M3b: --no-open prints fresh one-time file:// link marked as one-time
                buf_noopen = io.StringIO()
                with mock.patch("sys.stdout", buf_noopen):
                    rc_m3b = cli.main(["--cache-dir", str(cdir_web), "web", "--demo", "--port", str(wport), "--no-open"])
                self.assertEqual(rc_m3b, 0)
                txt_noopen = buf_noopen.getvalue()
                self.assertIn("file://", txt_noopen)
                self.assertIn("一次性有效", txt_noopen)
            finally:
                companion.stop_companion(cdir_web, scope_override="demo")

            # M5: Non-TTY `vagaa-hud show` emits zero ANSI escapes; --color forces ANSI; commands use show --no-color
            env_show = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_HUD_CACHE_DIR": str(cdir)}
            subprocess.run([hud_bin, "--cache-dir", str(cdir), "demo"], capture_output=True, text=True, env=env_show, timeout=10)
            r_pipe = subprocess.run([hud_bin, "--cache-dir", str(cdir), "show", "--demo"], capture_output=True, text=True, env=env_show, timeout=10)
            self.assertEqual(r_pipe.returncode, 0)
            self.assertNotIn("\x1b", r_pipe.stdout, "Non-TTY show leaked ANSI escape codes!")
            r_force = subprocess.run([hud_bin, "--cache-dir", str(cdir), "show", "--demo", "--color"], capture_output=True, text=True, env=env_show, timeout=10)
            self.assertEqual(r_force.returncode, 0)
            self.assertIn("\x1b[", r_force.stdout)
            r_nocol = subprocess.run([hud_bin, "--cache-dir", str(cdir), "show", "--demo", "--no-color"], capture_output=True, text=True, env=env_show, timeout=10)
            self.assertEqual(r_nocol.returncode, 0)
            self.assertNotIn("\x1b", r_nocol.stdout)

            for md_name in ("hud.md", "media-hud.md"):
                md_txt = (PLUGIN_ROOT / "commands" / md_name).read_text(encoding="utf-8")
                self.assertIn("show --no-color", md_txt, md_name)
                self.assertIn("一次性有效", md_txt, md_name)

            # M6: Long 80-char asset ID wrapping & truncation invariants in COMPANION_HTML
            self.assertIn("flex-wrap: wrap; min-width: 0; max-width: 100%;", companion.COMPANION_HTML)
            self.assertIn("function shortAssetLabel(id)", companion.COMPANION_HTML)
            self.assertIn("shortAssetLabel(it.asset_id)", companion.COMPANION_HTML)
            self.assertIn("shortAssetLabel(receipt.asset_id)", companion.COMPANION_HTML)
            long_id = "as-" + ("a1b2c3d4" * 9) + "12345"
            self.assertEqual(len(long_id), 80)
            self.assertEqual(model.sanitize_id(long_id), long_id)

    def test_astra_r2_structural_refactor_all_5_high_and_4_medium(self):
        """R2 structural refactor regressions: 5 High + 4 Medium closed cleanly with zero workarounds."""
        import concurrent.futures
        import http.server
        import io
        import socket
        from unittest import mock

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # ------------------------------------------------------------------
            # 1. [High 4 + High 5] --cache-dir ~/.local path-overlap hard-block
            #    + immutable O_EXCL ~/.local/bin/vagaa-hud with ZERO os.replace
            # ------------------------------------------------------------------
            fake_home = base / "home-overlap"
            lbin = fake_home / ".local" / "bin"
            lbin.mkdir(parents=True, mode=0o755)
            os.chmod(lbin, 0o755)
            foreign_bin = lbin / "vagaa-hud"
            foreign_bin.write_text("#!/bin/sh\necho keep-user-command\n", encoding="utf-8")
            foreign_bin.chmod(0o755)
            foreign_st_before = os.lstat(foreign_bin)

            env_overlap = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home),
            }
            for bad_cache in (fake_home / ".local", lbin, fake_home):
                r_ov = subprocess.run(
                    [hud_bin, "--cache-dir", str(bad_cache), "install", "--apply"],
                    capture_output=True,
                    text=True,
                    env=env_overlap,
                    timeout=10,
                )
                self.assertEqual(r_ov.returncode, 2, f"Expected exit 2 for {bad_cache}: {r_ov.stdout} {r_ov.stderr}")
                ov_doc = json.loads(r_ov.stdout)
                self.assertFalse(ov_doc["ok"])
                self.assertEqual(ov_doc["error"], "cache_dir_path_overlap")
                with mock.patch("pathlib.Path.home", return_value=fake_home):
                    with self.assertRaises(ValueError):
                        cli.ensure_trampoline(bad_cache)
            # Foreign user command and ~/.local/bin permissions MUST be 100% untouched!
            self.assertEqual(stat.S_IMODE(os.lstat(lbin).st_mode), 0o755)
            self.assertIn("keep-user-command", foreign_bin.read_text(encoding="utf-8"))
            foreign_st_after = os.lstat(foreign_bin)
            self.assertEqual((foreign_st_before.st_dev, foreign_st_before.st_ino), (foreign_st_after.st_dev, foreign_st_after.st_ino))

            # Fresh immutable trampoline creation + zero os.replace on repeat / version refresh
            lbin_clean = base / "home-clean" / ".local" / "bin"
            cdir_clean = base / "home-clean" / ".cache" / "vagaa-media"
            res_create = cli.ensure_trampoline_detailed(cdir_clean, install_local_bin=True, local_bin_dir=lbin_clean)
            self.assertEqual(res_create["local_bin_status"]["reason"], "created")
            perm_dst = lbin_clean / "vagaa-hud"
            perm_body = perm_dst.read_text(encoding="utf-8")
            self.assertIn(cli._LOCAL_BIN_PERMANENT_MAGIC, perm_body)
            self.assertIn('exec "$TARGET" "$@"', perm_body)
            self.assertNotIn(str(PLUGIN_ROOT), perm_body)
            st_perm_1 = os.lstat(perm_dst)

            # Repeat install: ONLY private cache updated; ~/.local/bin/vagaa-hud has ZERO os.replace / ZERO writes!
            real_replace = os.replace
            local_bin_replaced = {"hit": False}

            def _guard_replace(src, dst, *a, **kw):
                if Path(dst).resolve() == perm_dst.resolve():
                    local_bin_replaced["hit"] = True
                    raise AssertionError("os.replace called on ~/.local/bin/vagaa-hud!")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_guard_replace):
                res_again = cli.ensure_trampoline_detailed(cdir_clean, install_local_bin=True, local_bin_dir=lbin_clean)
            self.assertFalse(local_bin_replaced["hit"])
            self.assertTrue(res_again["local_bin_status"]["installed"])
            self.assertEqual(res_again["local_bin_status"]["reason"], "already_installed")
            st_perm_2 = os.lstat(perm_dst)
            self.assertEqual((st_perm_1.st_dev, st_perm_1.st_ino, st_perm_1.st_mtime_ns), (st_perm_2.st_dev, st_perm_2.st_ino, st_perm_2.st_mtime_ns))

            # Directory at ~/.local/bin/vagaa-hud MUST return exists_other without touching it
            lbin_dir_conflict = base / "local-bin-dir-conflict"
            (lbin_dir_conflict / "vagaa-hud").mkdir(parents=True)
            res_dir_c = cli.install_local_bin_trampoline(lbin_dir_conflict, cache_dir=cdir_clean)
            self.assertFalse(res_dir_c["installed"])
            self.assertTrue(res_dir_c["conflict"])
            self.assertEqual(res_dir_c["reason"], "exists_other")
            self.assertTrue((lbin_dir_conflict / "vagaa-hud").is_dir())

            # ------------------------------------------------------------------
            # 2. [High 1] 4-state discovery: relaunch timeout / ping timeout while
            #    original process is alive MUST NEVER spawn a 2nd instance or overwrite registry!
            # ------------------------------------------------------------------
            cdir_h1 = base / "cache-h1"
            p_h1_orig = _free_port()
            p_h1_other = _free_port()
            env_h1 = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir_h1),
                "VAGAA_HUD_NO_OPEN": "1",
            }
            try:
                r_init = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_h1), "web", "--demo", "--port", str(p_h1_orig), "--json"],
                    capture_output=True, text=True, env=env_h1, timeout=10,
                )
                self.assertEqual(r_init.returncode, 0, r_init.stderr)
                init_doc = json.loads(r_init.stdout)
                orig_pid = int(init_doc["pid"])
                reg_file_h1 = cdir_h1 / "companion-demo.json"
                orig_reg_txt = reg_file_h1.read_text(encoding="utf-8")

                # 2a: /api/ping times out -> UNKNOWN_BUSY -> explicit new port AND default port fallback MUST abort!
                with mock.patch.object(companion, "_control_post", return_value=(None, None, "timeout")):
                    insp_to = companion.inspect_existing_companion(cdir_h1, demo=True)
                    self.assertEqual(insp_to["state"], companion.STATE_UNKNOWN_BUSY)
                    self.assertEqual(insp_to["reason"], "timeout")
                    with self.assertRaises(RuntimeError):
                        cli._start_companion_daemon(cdir_h1, port=p_h1_other, explicit_port=True, scope_override="demo")
                    with self.assertRaises(RuntimeError):
                        cli._start_companion_daemon(cdir_h1, port=p_h1_orig, explicit_port=False, scope_override="demo")
                # Original registry and process MUST be completely untouched, and p_h1_other never bound!
                self.assertEqual(reg_file_h1.read_text(encoding="utf-8"), orig_reg_txt)
                st_ok = companion.ping_companion(cdir_h1, scope_override="demo")
                self.assertIsNotNone(st_ok)
                self.assertEqual(st_ok["pid"], orig_pid)
                self.assertEqual(st_ok["port"], p_h1_orig)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p_h1_other), timeout=0.3):
                        pass

                # 2b: /api/ping succeeds (ALIVE) but /api/relaunch times out -> MUST fail without spawning 2nd daemon!
                with mock.patch.object(companion, "relaunch_companion_record", return_value=(None, None, "timeout")):
                    with self.assertRaises(RuntimeError):
                        cli._start_companion_daemon(cdir_h1, port=p_h1_orig, explicit_port=False, scope_override="demo")
                self.assertEqual(reg_file_h1.read_text(encoding="utf-8"), orig_reg_txt)
                self.assertEqual(companion.ping_companion(cdir_h1, scope_override="demo")["pid"], orig_pid)

                # ------------------------------------------------------------------
                # 3. [High 3] Explicit different port while ALIVE fails closed
                #    (`CompanionPortConflictError`), keeping healthy old instance & registry intact!
                # ------------------------------------------------------------------
                p_h3_target = _free_port()
                with self.assertRaises(cli.CompanionPortConflictError) as ctx_h3:
                    cli._start_companion_daemon(
                        cdir_h1,
                        port=p_h3_target,
                        explicit_port=True,
                        scope_override="demo",
                        custom_cache_dir=str(cdir_h1),
                    )
                self.assertEqual(ctx_h3.exception.running_port, p_h1_orig)
                self.assertEqual(ctx_h3.exception.requested_port, p_h3_target)
                self.assertIn("--stop", ctx_h3.exception.stop_command)
                self.assertEqual(reg_file_h1.read_text(encoding="utf-8"), orig_reg_txt)
                st_after_3 = companion.ping_companion(cdir_h1, scope_override="demo")
                self.assertIsNotNone(st_after_3)
                self.assertEqual(st_after_3["pid"], orig_pid)
                self.assertEqual(st_after_3["port"], p_h1_orig)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p_h3_target), timeout=0.4):
                        pass
            finally:
                companion.stop_companion(cdir_h1, scope_override="demo")

            # ------------------------------------------------------------------
            # 4. [High 2] Concurrent foreground `desktop` + background `web` on
            #    different ports MUST serialize under `companion_lifecycle_lock`:
            #    winner starts cleanly, loser fails closed (exit 1) -> ONE live instance!
            # ------------------------------------------------------------------
            cdir_h2 = base / "cache-h2-conc"
            p_fg = _free_port()
            p_bg = _free_port()
            env_h2 = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir_h2),
                "VAGAA_HUD_NO_OPEN": "1",
            }
            fg_proc = subprocess.Popen(
                [hud_bin, "--cache-dir", str(cdir_h2), "desktop", "--demo", "--port", str(p_fg), "--no-open"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env_h2,
            )
            bg_proc = subprocess.Popen(
                [hud_bin, "--cache-dir", str(cdir_h2), "web", "--demo", "--port", str(p_bg), "--json"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=env_h2,
            )
            try:
                bg_out, bg_err = bg_proc.communicate(timeout=12)
                bg_doc = json.loads(bg_out)
                if bg_proc.returncode == 0:
                    # Background won first -> foreground MUST fail closed with exit 1
                    _fg_out, fg_err = fg_proc.communicate(timeout=8)
                    self.assertEqual(fg_proc.returncode, 1, fg_err)
                    self.assertIn(f"127.0.0.1:{p_bg}", fg_err)
                else:
                    # Foreground won first -> background MUST fail closed with port_in_use_by_existing
                    self.assertEqual(bg_proc.returncode, 1, bg_err)
                    self.assertEqual(bg_doc.get("error"), "port_in_use_by_existing")
                    self.assertEqual(bg_doc.get("running_port"), p_fg)
                    self.assertEqual(bg_doc.get("requested_port"), p_bg)
                # Acquire/release lifecycle lock once so no transition is in flight when asserting steady state
                with companion.companion_lifecycle_lock(cdir_h2, "demo"):
                    listening = []
                    for cand_p in (p_fg, p_bg):
                        try:
                            with socket.create_connection(("127.0.0.1", cand_p), timeout=0.3):
                                listening.append(cand_p)
                        except OSError:
                            pass
                    self.assertEqual(len(listening), 1, f"Dual instances detected on ports {listening}!")
                    st_final = companion.ping_companion(cdir_h2, scope_override="demo")
                    self.assertIsNotNone(st_final)
                    self.assertEqual(st_final["port"], listening[0])
                # Single --stop MUST tear down the sole surviving instance and free BOTH ports!
                stop_h2 = companion.stop_companion(cdir_h2, scope_override="demo")
                self.assertTrue(stop_h2.get("stopped"), stop_h2)
                for cand_p in (p_fg, p_bg):
                    with self.assertRaises(OSError):
                        with socket.create_connection(("127.0.0.1", cand_p), timeout=0.3):
                            pass
            finally:
                companion.stop_companion(cdir_h2, scope_override="demo")
                if fg_proc.poll() is None:
                    fg_proc.terminate()
                    try:
                        fg_proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        fg_proc.kill()
                        fg_proc.wait(timeout=2)

            # ------------------------------------------------------------------
            # 5. [Medium 1] Authentic 0b05f6f legacy protocol: /api/ping & /api/shutdown
            #    return 403 ("Invalid HUD session token") while /api/relaunch returns 200
            #    (without port/pid fields)!
            # ------------------------------------------------------------------
            cdir_m1 = base / "cache-legacy-0b05f6f"
            model.ensure_secure_dir(cdir_m1)
            sec_0b = "ctrl-secret-0b05f6f"
            launcher_0b = companion.write_launcher_html(cdir_m1, 18799, "tok-0b", scope_override="demo")

            class _Authentic0b05f6fHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    if self.path == "/api/relaunch":
                        if (self.headers.get("X-HUD-Control") or "").strip() != sec_0b:
                            self.send_error(403, "Control secret required")
                            return
                        if (self.headers.get("X-HUD-Scope") or "").strip() != "demo":
                            self.send_error(409, "Companion scope mismatch")
                            return
                        # Authentic 0b05f6f response shape (no `port` / `pid` fields)
                        body = json.dumps(
                            {
                                "launcher": str(launcher_0b),
                                "file_url": launcher_0b.resolve().as_uri(),
                                "scope_override": "demo",
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    # Authentic 0b05f6f order: session header check BEFORE unknown-path 404 -> 403!
                    if (self.headers.get("X-HUD-Token") or "").strip() != "never-sent-by-control-client":
                        self.send_error(403, "Invalid HUD session token")
                        return
                    self.send_error(404)

            srv_0b = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Authentic0b05f6fHandler)
            port_0b = srv_0b.server_address[1]
            threading.Thread(target=srv_0b.serve_forever, daemon=True).start()
            try:
                reg_0b = companion._write_companion_registry(
                    cdir_m1,
                    {
                        "pid": os.getpid(),
                        "port": port_0b,
                        "launcher": str(launcher_0b),
                        "control_secret": sec_0b,
                        "scope_override": "demo",
                    },
                    scope_override="demo",
                )
                insp_0b = companion.inspect_existing_companion(cdir_m1, demo=True)
                self.assertEqual(insp_0b["state"], companion.STATE_ALIVE)
                self.assertTrue(insp_0b["legacy"])
                self.assertEqual(insp_0b["port"], port_0b)

                ping_0b = companion.ping_companion(cdir_m1, scope_override="demo")
                self.assertIsNotNone(ping_0b)
                self.assertTrue(ping_0b["running"])
                self.assertTrue(ping_0b["legacy"])

                # CLI --status --json reports running=True, legacy=True
                buf_st0b = io.StringIO()
                with mock.patch("sys.stdout", buf_st0b):
                    rc_st0b = cli.main(["--cache-dir", str(cdir_m1), "web", "--demo", "--status", "--json"])
                self.assertEqual(rc_st0b, 0)
                st0b_doc = json.loads(buf_st0b.getvalue())
                self.assertTrue(st0b_doc["running"])
                self.assertTrue(st0b_doc["legacy"])

                # stop_companion classifies 403 + valid relaunch as legacy_unsupported_shutdown & preserves registry
                stop_0b = companion.stop_companion(cdir_m1, scope_override="demo")
                self.assertFalse(stop_0b["stopped"])
                self.assertTrue(stop_0b["was_running"])
                self.assertTrue(stop_0b.get("legacy"))
                self.assertEqual(stop_0b["error"], "legacy_unsupported_shutdown")
                self.assertEqual(stop_0b["status_code"], 403)
                self.assertTrue(reg_0b.exists())

                # Wrong control_secret: /api/ping 403 AND /api/relaunch 403 -> auth_failed (NOT legacy!), registry preserved
                companion._write_companion_registry(
                    cdir_m1,
                    {
                        "pid": os.getpid(),
                        "port": port_0b,
                        "launcher": str(launcher_0b),
                        "control_secret": "wrong-secret",
                        "scope_override": "demo",
                    },
                    scope_override="demo",
                )
                insp_bad = companion.inspect_existing_companion(cdir_m1, demo=True)
                self.assertEqual(insp_bad["state"], companion.STATE_UNKNOWN_BUSY)
                self.assertEqual(insp_bad["reason"], "auth_failed")
                stop_bad = companion.stop_companion(cdir_m1, scope_override="demo")
                self.assertEqual(stop_bad["error"], "auth_failed")
                self.assertTrue(reg_0b.exists())
            finally:
                srv_0b.shutdown()
                srv_0b.server_close()

            # ------------------------------------------------------------------
            # 6. [Medium 3] Single-strip MCP suffix preserves reverse-proxy prefix
            #    `https://gw.example/team/mcp/mcp` -> `https://gw.example/team/mcp`
            # ------------------------------------------------------------------
            raw_proxy_mcp = "https://gw.example/team/mcp/mcp"
            norm_origin = model.normalize_mcp_endpoint_to_gateway_origin(raw_proxy_mcp)
            self.assertEqual(norm_origin, "https://gw.example/team/mcp")
            self.assertEqual(model.validate_gateway_origin(norm_origin), "https://gw.example/team/mcp")

            cdir_m3 = base / "cache-m3-proxy"
            sc_proxy = model.compute_scope_id(raw_proxy_mcp, "tok-proxy-1")
            model.set_active_scope_id(sc_proxy, cache_dir=cdir_m3)
            saved_o = model.save_scope_gateway_origin(cdir_m3, sc_proxy, norm_origin)
            self.assertEqual(saved_o, "https://gw.example/team/mcp")
            self.assertEqual(model.load_scope_gateway_origin(cdir_m3, sc_proxy), "https://gw.example/team/mcp")

            # Round-trip through syncd._publish_merged -> build_snapshot -> companion.build_state_payload
            snap_proxy = syncd._publish_merged(
                [model.project_job_row({"job_id": "img-proxy-1", "service": "image", "status": "completed", "asset_id": "as-px1", "updated_at": time.time()})],
                cache_dir=cdir_m3,
                source="poll",
                scope=sc_proxy,
                gateway_origin=norm_origin,
            )
            self.assertEqual(snap_proxy["gateway_origin"], "https://gw.example/team/mcp")
            pl_proxy = companion.build_state_payload(cdir_m3)
            self.assertEqual(pl_proxy["gateway_base_url"], "https://gw.example/team/mcp")
            self.assertEqual(pl_proxy["admin_url"], "https://gw.example/team/mcp/admin")

            # ------------------------------------------------------------------
            # 7. [Medium 2] Browser launch decoupled from token redemption
            #    + [Medium 4] Foreground `desktop --json` rejected with single valid JSON (exit 2)
            # ------------------------------------------------------------------
            cdir_m24 = base / "cache-m24"
            p_m24 = _free_port()
            # M4: Foreground desktop --json MUST exit 2 with single valid JSON & spawn nothing
            buf_m4 = io.StringIO()
            with mock.patch("sys.stdout", buf_m4):
                rc_fg_json = cli.main(["--cache-dir", str(cdir_m24), "desktop", "--demo", "--port", str(p_m24), "--json"])
            self.assertEqual(rc_fg_json, 2)
            fg_err_doc = json.loads(buf_m4.getvalue())
            self.assertFalse(fg_err_doc["ok"])
            self.assertEqual(fg_err_doc["error"], "desktop_foreground_json_unsupported")
            self.assertIn("--daemon", fg_err_doc["message"])
            self.assertFalse((cdir_m24 / "companion-demo.json").exists())

            # M2: web --open --json sets browser_launch_requested=True & launcher_consumed=False (NEVER True!)
            try:
                buf_m2 = io.StringIO()
                with (
                    mock.patch.object(cli, "_open_browser_app", return_value=(True, "xdg_open")),
                    mock.patch("sys.stdout", buf_m2),
                ):
                    rc_m2 = cli.main(["--cache-dir", str(cdir_m24), "web", "--demo", "--port", str(p_m24), "--open", "--json"])
                self.assertEqual(rc_m2, 0)
                m2_doc = json.loads(buf_m2.getvalue())
                self.assertTrue(m2_doc["browser_launch_requested"])
                self.assertFalse(m2_doc["launcher_consumed"], "MUST NEVER fabricate launcher_consumed=True on Popen!")
                self.assertIn("--no-open", m2_doc["manual_open_command"])
                for md_name in ("hud.md", "media-hud.md"):
                    md_txt = (PLUGIN_ROOT / "commands" / md_name).read_text(encoding="utf-8")
                    self.assertIn("web --no-open", md_txt, md_name)
                    self.assertIn("已向系统发起打开浏览器请求", md_txt, md_name)
            finally:
                companion.stop_companion(cdir_m24, scope_override="demo")

    def test_astra_r3_final_3_high_and_3_medium_regressions(self):
        """R3 final regressions: 3 High + 3 Medium closed with real subprocess, socket, and protocol coverage."""
        import http.server
        import io
        import socket
        from unittest import mock
        import urllib.request

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # ------------------------------------------------------------------
            # 1. [High 1] Custom --cache-dir pointing at a venv / tool prefix
            #    containing a non-HUD bin/vagaa-hud MUST fail BEFORE any chmod
            #    or write, preserving permissions & foreign command; fresh cache
            #    creation uses O_CREAT|O_EXCL|O_NOFOLLOW!
            # ------------------------------------------------------------------
            tmp_venv = base / "tmp_venv"
            venv_bin = tmp_venv / "bin"
            venv_bin.mkdir(parents=True, mode=0o755)
            os.chmod(tmp_venv, 0o755)
            os.chmod(venv_bin, 0o755)
            foreign_hud = venv_bin / "vagaa-hud"
            foreign_hud.write_text("#!/bin/sh\necho custom-venv-tool\n", encoding="utf-8")
            foreign_hud.chmod(0o755)
            foreign_st0 = os.lstat(foreign_hud)

            with self.assertRaises(ValueError):
                cli.ensure_trampoline(tmp_venv)
            r_venv = subprocess.run(
                [hud_bin, "--cache-dir", str(tmp_venv), "install", "--apply"],
                capture_output=True,
                text=True,
                env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp},
                timeout=10,
            )
            self.assertEqual(r_venv.returncode, 2, r_venv.stdout + r_venv.stderr)
            venv_err = json.loads(r_venv.stdout)
            self.assertFalse(venv_err["ok"])
            self.assertEqual(venv_err["error"], "cache_dir_foreign_command")
            self.assertEqual(stat.S_IMODE(os.lstat(tmp_venv).st_mode), 0o755)
            self.assertEqual(stat.S_IMODE(os.lstat(venv_bin).st_mode), 0o755)
            self.assertIn("custom-venv-tool", foreign_hud.read_text(encoding="utf-8"))
            foreign_st1 = os.lstat(foreign_hud)
            self.assertEqual((foreign_st0.st_dev, foreign_st0.st_ino), (foreign_st1.st_dev, foreign_st1.st_ino))
            self.assertFalse((venv_bin / "current-plugin-root").exists())

            # Symlink at bin/vagaa-hud-line MUST also be rejected before chmod
            sym_venv = base / "sym_venv"
            sym_bin = sym_venv / "bin"
            sym_bin.mkdir(parents=True, mode=0o755)
            os.chmod(sym_venv, 0o755)
            os.chmod(sym_bin, 0o755)
            (sym_bin / "vagaa-hud-line").symlink_to("/bin/echo")
            with self.assertRaises(ValueError):
                cli.ensure_trampoline(sym_venv)
            self.assertEqual(stat.S_IMODE(os.lstat(sym_bin).st_mode), 0o755)
            self.assertTrue((sym_bin / "vagaa-hud-line").is_symlink())

            # Fresh cache dir creates trampolines exclusively via _atomic_create_exclusive (O_CREAT|O_EXCL|O_NOFOLLOW)
            fresh_cdir = base / "fresh-cache-excl"
            excl_calls: list[Path] = []
            real_excl = cli._atomic_create_exclusive

            def _spy_excl(path: Path, text: str, mode: int = 0o700) -> bool:
                excl_calls.append(path)
                return real_excl(path, text, mode=mode)

            with mock.patch.object(cli, "_atomic_create_exclusive", side_effect=_spy_excl):
                cli.ensure_trampoline(fresh_cdir, install_local_bin=False)
            self.assertIn(fresh_cdir / "bin" / "vagaa-hud", excl_calls)
            self.assertIn(fresh_cdir / "bin" / "vagaa-hud-line", excl_calls)

            # ------------------------------------------------------------------
            # 2. [High 2] Registry commit failure MUST tear down new server
            #    (serve_forever child & foreground), foreground serve_thread is daemon=True!
            # ------------------------------------------------------------------
            # 2a: Child serve_forever registry write fails -> shuts down bound server, frees port, cleans registry
            cdir_h2a = base / "cache-h2a-daemon-fail"
            p_h2a = _free_port()
            with mock.patch.object(
                companion, "_write_companion_registry", side_effect=PermissionError("publish.lock denied")
            ):
                with self.assertRaises(PermissionError):
                    companion.serve_forever(cache_dir=cdir_h2a, port=p_h2a, scope_override="demo")
            with self.assertRaises(OSError):
                with socket.create_connection(("127.0.0.1", p_h2a), timeout=0.4):
                    pass
            self.assertFalse((cdir_h2a / "companion-demo.json").exists())

            # 2b: Foreground desktop serve_thread is daemon=True + commit failure cleans up server & port
            cdir_h2b = base / "cache-h2b-fg-fail"
            p_h2b = _free_port()
            srv_chk, th_chk, _rec_chk, _url_chk = companion.start_bound_server_ready(
                cache_dir=cdir_h2b, port=0, scope_override="demo"
            )
            try:
                self.assertTrue(th_chk.daemon, "Foreground companion serve_thread MUST be daemon=True")
            finally:
                companion.shutdown_bound_server(srv_chk, th_chk)

            buf_h2b_err = io.StringIO()
            with (
                mock.patch.object(companion, "_write_companion_registry", side_effect=OSError("publish.lock busy")),
                mock.patch("sys.stderr", buf_h2b_err),
            ):
                rc_h2b = cli._run_foreground_desktop(
                    cdir_h2b, port=p_h2b, explicit_port=True, do_open=False, scope_override="demo"
                )
            self.assertEqual(rc_h2b, 1)
            with self.assertRaises(OSError):
                with socket.create_connection(("127.0.0.1", p_h2b), timeout=0.4):
                    pass
            self.assertFalse((cdir_h2b / "companion-demo.json").exists())

            # ------------------------------------------------------------------
            # 3. [High 3] Explicit different port while ALIVE fails closed with
            #    structured error + stop_command; NEVER stops/touches old instance!
            # ------------------------------------------------------------------
            cdir_h3 = base / "cache-h3-switch"
            p_old = _free_port()
            p_new = _free_port()
            try:
                info_old = cli._start_companion_daemon(cdir_h3, port=p_old, explicit_port=True, scope_override="demo")
                old_pid = int(info_old["pid"])
                old_reg_path = cdir_h3 / "companion-demo.json"
                old_reg_txt = old_reg_path.read_text(encoding="utf-8")

                with self.assertRaises(cli.CompanionPortConflictError) as ctx_sw:
                    cli._start_companion_daemon(
                        cdir_h3,
                        port=p_new,
                        explicit_port=True,
                        scope_override="demo",
                        custom_cache_dir=str(cdir_h3),
                    )
                self.assertEqual(ctx_sw.exception.running_port, p_old)
                self.assertEqual(ctx_sw.exception.requested_port, p_new)
                self.assertEqual(old_reg_path.read_text(encoding="utf-8"), old_reg_txt)
                st_old = companion.ping_companion(cdir_h3, scope_override="demo")
                self.assertIsNotNone(st_old)
                self.assertEqual(st_old["port"], p_old)
                self.assertEqual(st_old["pid"], old_pid)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p_new), timeout=0.4):
                        pass
            finally:
                companion.stop_companion(cdir_h3, scope_override="demo")

            # ------------------------------------------------------------------
            # 4. [Medium 1] Strict registry PID validation: missing / bool / <=1 /
            #    non-numeric PID MUST classify as UNKNOWN_BUSY (NEVER DEAD_STALE
            #    and NEVER ValueError) in both discover and stop paths!
            # ------------------------------------------------------------------
            cdir_m1 = base / "cache-m1-bad-pid"
            model.ensure_secure_dir(cdir_m1)
            dead_port = _free_port()
            reg_m1 = companion._registry_path(cdir_m1, "demo")
            bad_pid_docs = [
                {"port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": True, "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": False, "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": 0, "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": 1, "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": -42, "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": "not-a-pid", "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
                {"pid": "12345", "port": dead_port, "control_secret": "sec-m1", "scope_override": "demo"},
            ]
            for bad_doc in bad_pid_docs:
                model.atomic_write_text(reg_m1, json.dumps(bad_doc) + "\n", mode=0o600)
                insp_bad_pid = companion.inspect_existing_companion(cdir_m1, demo=True)
                self.assertEqual(insp_bad_pid["state"], companion.STATE_UNKNOWN_BUSY, bad_doc)
                self.assertEqual(insp_bad_pid["reason"], "invalid_registry", bad_doc)

                stop_rec_bad = companion.stop_companion_record(cdir_m1, bad_doc, scope_override="demo")
                self.assertEqual(stop_rec_bad["error"], "invalid_registry", bad_doc)
                self.assertFalse(stop_rec_bad["stopped"], bad_doc)

                stop_bad = companion.stop_companion(cdir_m1, scope_override="demo")
                self.assertEqual(stop_bad["error"], "invalid_registry", bad_doc)
                self.assertTrue(reg_m1.exists(), f"Registry must be preserved for {bad_doc}")

                buf_m1 = io.StringIO()
                with mock.patch("sys.stdout", buf_m1):
                    rc_m1 = cli.main(["--cache-dir", str(cdir_m1), "web", "--demo", "--status", "--json"])
                self.assertEqual(rc_m1, 0)
                m1_st = json.loads(buf_m1.getvalue())
                self.assertEqual(m1_st["state"], companion.STATE_UNKNOWN_BUSY)
                self.assertFalse(m1_st["running"])

            # ------------------------------------------------------------------
            # 5. [Medium 2] Repeated `--status` polling against legacy 0b05f6f
            #    MUST use cached (pid, port, sha16(secret)) and NEVER exhaust
            #    the legacy 8-token launch queue!
            # ------------------------------------------------------------------
            cdir_m2 = base / "cache-m2-legacy-queue"
            model.ensure_secure_dir(cdir_m2)
            sec_m2 = "legacy-secret-queue-0b05f6f"
            token_queue: list[str] = ["user-initial-tok-000"]
            relaunch_hits = {"count": 0}
            launcher_m2 = companion.write_launcher_html(cdir_m2, 18799, token_queue[0], scope_override="demo")

            class _Legacy8TokenQueueHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    if self.path == "/api/relaunch":
                        if (self.headers.get("X-HUD-Control") or "").strip() != sec_m2:
                            self.send_error(403, "Control secret required")
                            return
                        if (self.headers.get("X-HUD-Scope") or "").strip() != "demo":
                            self.send_error(409, "Companion scope mismatch")
                            return
                        relaunch_hits["count"] += 1
                        new_tok = f"relaunch-tok-{relaunch_hits['count']}"
                        token_queue.append(new_tok)
                        while len(token_queue) > 8:
                            token_queue.pop(0)
                        body = json.dumps(
                            {
                                "launcher": str(launcher_m2),
                                "file_url": launcher_m2.resolve().as_uri(),
                                "scope_override": "demo",
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path == "/launch":
                        length = int(self.headers.get("Content-Length") or "0")
                        raw_body = self.rfile.read(length).decode("utf-8")
                        tok_val = raw_body.split("token=", 1)[-1].strip()
                        if tok_val in token_queue:
                            token_queue.remove(tok_val)
                            self.send_response(200)
                            self.end_headers()
                            self.wfile.write(b"ok")
                            return
                        self.send_error(403, "Expired or evicted launch token")
                        return
                    # Authentic 0b05f6f returns 403 on /api/ping and /api/shutdown
                    self.send_error(403, "Invalid HUD session token")

            srv_m2 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Legacy8TokenQueueHandler)
            port_m2 = srv_m2.server_address[1]
            threading.Thread(target=srv_m2.serve_forever, daemon=True).start()
            try:
                companion._write_companion_registry(
                    cdir_m2,
                    {
                        "pid": os.getpid(),
                        "port": port_m2,
                        "launcher": str(launcher_m2),
                        "control_secret": sec_m2,
                        "scope_override": "demo",
                    },
                    scope_override="demo",
                )
                for _i in range(12):
                    buf_poll = io.StringIO()
                    with mock.patch("sys.stdout", buf_poll):
                        rc_poll = cli.main(["--cache-dir", str(cdir_m2), "web", "--demo", "--status", "--json"])
                    self.assertEqual(rc_poll, 0)
                    poll_doc = json.loads(buf_poll.getvalue())
                    self.assertTrue(poll_doc["running"])
                    self.assertTrue(poll_doc["legacy"])
                self.assertEqual(
                    relaunch_hits["count"],
                    1,
                    f"12 status polls should only call /api/relaunch ONCE (got {relaunch_hits['count']})",
                )
                # Cache file must exist and MUST NOT contain raw control_secret
                cache_f = companion._legacy_probe_cache_path(cdir_m2, "demo")
                self.assertTrue(cache_f.exists())
                cache_txt = cache_f.read_text(encoding="utf-8")
                self.assertNotIn(sec_m2, cache_txt)
                self.assertIn(companion._control_secret_sha16(sec_m2), cache_txt)
                # Original user launch token MUST still be redeemable in the 8-token queue!
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                req_launch = urllib.request.Request(
                    f"http://127.0.0.1:{port_m2}/launch",
                    data=b"token=user-initial-tok-000",
                    method="POST",
                )
                with opener.open(req_launch, timeout=2.0) as resp:
                    self.assertEqual(resp.status, 200)
            finally:
                srv_m2.shutdown()
                srv_m2.server_close()

            # ------------------------------------------------------------------
            # 6. [Medium 3] Custom --cache-dir (including spaces) MUST propagate
            #    with shlex.quote to reopen_command / manual_open_command /
            #    stop_command & foreground reuse hints; executing emitted stop
            #    command stops ONLY the custom instance while default stays alive!
            # ------------------------------------------------------------------
            fake_home_m3 = base / "home-m3-dual"
            cdir_default_m3 = fake_home_m3 / ".cache" / "vagaa-media"
            cdir_custom_m3 = base / "custom hud cache"
            p_def_m3 = _free_port()
            p_cust_m3 = _free_port()
            try:
                with mock.patch("pathlib.Path.home", return_value=fake_home_m3), mock.patch.dict(
                    os.environ, {"HOME": str(fake_home_m3), "VAGAA_HUD_NO_OPEN": "1"}, clear=False
                ):
                    os.environ.pop("VAGAA_HUD_CACHE_DIR", None)
                    os.environ.pop("XDG_CACHE_HOME", None)

                    buf_def = io.StringIO()
                    with mock.patch("sys.stdout", buf_def):
                        rc_def = cli.main(["web", "--demo", "--port", str(p_def_m3), "--no-open", "--json"])
                    self.assertEqual(rc_def, 0)
                    def_doc = json.loads(buf_def.getvalue())
                    self.assertEqual(def_doc["reopen_command"], "vagaa-hud web --demo")
                    self.assertEqual(def_doc["manual_open_command"], "vagaa-hud web --demo --no-open")
                    self.assertEqual(def_doc["stop_command"], "vagaa-hud web --demo --stop")

                    buf_cust = io.StringIO()
                    with mock.patch("sys.stdout", buf_cust):
                        rc_cust = cli.main(
                            ["--cache-dir", str(cdir_custom_m3), "web", "--demo", "--port", str(p_cust_m3), "--no-open", "--json"]
                        )
                    self.assertEqual(rc_cust, 0)
                    cust_doc = json.loads(buf_cust.getvalue())
                    quoted_custom = shlex.quote(str(cdir_custom_m3.resolve()))
                    self.assertEqual(cust_doc["reopen_command"], f"vagaa-hud --cache-dir {quoted_custom} web --demo")
                    self.assertEqual(
                        cust_doc["manual_open_command"], f"vagaa-hud --cache-dir {quoted_custom} web --demo --no-open"
                    )
                    self.assertEqual(cust_doc["stop_command"], f"vagaa-hud --cache-dir {quoted_custom} web --demo --stop")

                    # Foreground reuse prompt MUST also preserve --cache-dir!
                    buf_fg_reuse = io.StringIO()
                    with (
                        mock.patch.object(cli, "_open_browser_app", return_value=(True, "browser_app")),
                        mock.patch("sys.stdout", buf_fg_reuse),
                    ):
                        rc_fg_reuse = cli.main(
                            ["--cache-dir", str(cdir_custom_m3), "desktop", "--demo", "--port", str(p_cust_m3), "--open"]
                        )
                    self.assertEqual(rc_fg_reuse, 0)
                    self.assertIn(cust_doc["manual_open_command"], buf_fg_reuse.getvalue())

                    # Running the emitted custom stop_command MUST stop ONLY custom, leaving default running!
                    stop_argv = shlex.split(cust_doc["stop_command"])
                    self.assertEqual(stop_argv[0], "vagaa-hud")
                    buf_stop_cust = io.StringIO()
                    with mock.patch("sys.stdout", buf_stop_cust):
                        rc_stop_cust = cli.main(stop_argv[1:])
                    self.assertEqual(rc_stop_cust, 0)
                    self.assertIsNone(companion.ping_companion(cdir_custom_m3, scope_override="demo"))
                    st_def_still = companion.ping_companion(cdir_default_m3, scope_override="demo")
                    self.assertIsNotNone(st_def_still, "Stopping custom cache instance MUST NOT stop default instance!")
                    self.assertEqual(st_def_still["port"], p_def_m3)
            finally:
                companion.stop_companion(cdir_custom_m3, scope_override="demo")
                companion.stop_companion(cdir_default_m3, scope_override="demo")

    def test_astra_r4_minimal_refactor_all_6_regressions(self):
        """R4 D-414 minimal subtraction refactor: all 3 High + 3 Medium closed at the root."""
        import concurrent.futures
        import http.server
        import inspect
        import io
        import socket
        from unittest import mock
        import urllib.request

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # ------------------------------------------------------------------
            # 1. [High 1] Immutable O_EXCL cache trampolines + full SHA-256 check
            #    + private `.vagaa-hud-meta/current-plugin-root` (NEVER touches bin/current-plugin-root)
            # ------------------------------------------------------------------
            cdir_imm = base / "cache-imm"
            lbin_imm = base / "local-bin-imm"
            res1 = cli.ensure_trampoline_detailed(cdir_imm, install_local_bin=True, local_bin_dir=lbin_imm)
            tramp_line = res1["trampoline"]
            tramp_cli = res1["cli_trampoline"]
            lbin_hud = lbin_imm / "vagaa-hud"
            meta_root = cli.current_root_path(cdir_imm)
            self.assertEqual(meta_root, cdir_imm / ".vagaa-hud-meta" / "current-plugin-root")
            self.assertTrue(meta_root.is_file())
            self.assertFalse((cdir_imm / "bin" / "current-plugin-root").exists())
            self.assertEqual(Path(meta_root.read_text(encoding="utf-8").strip()).resolve(), PLUGIN_ROOT.resolve())

            # Both cache trampolines work end-to-end reading ONLY `.vagaa-hud-meta/current-plugin-root`
            env_imm = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_HUD_CACHE_DIR": str(cdir_imm)}
            r_cli_tramp = subprocess.run([str(tramp_cli), "status"], capture_output=True, text=True, env=env_imm, timeout=10)
            self.assertEqual(r_cli_tramp.returncode, 0, r_cli_tramp.stderr)
            self.assertIn('"mode_cfg"', r_cli_tramp.stdout)
            r_line_tramp = subprocess.run([str(tramp_line)], input="{}", capture_output=True, text=True, env=env_imm, timeout=10)
            self.assertEqual(r_line_tramp.returncode, 0, r_line_tramp.stderr)

            # Repeat ensure_trampoline_detailed MUST do ZERO os.replace on bin/vagaa-hud, bin/vagaa-hud-line, or local_bin
            st_line_1 = os.lstat(tramp_line)
            st_cli_1 = os.lstat(tramp_cli)
            st_lbin_1 = os.lstat(lbin_hud)
            protected_tramps = {tramp_line.resolve(), tramp_cli.resolve(), lbin_hud.resolve()}
            real_replace = os.replace

            def _forbid_tramp_replace(src, dst, *a, **kw):
                if Path(dst).resolve() in protected_tramps:
                    raise AssertionError(f"os.replace MUST NEVER run on immutable trampoline: {dst}")
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_forbid_tramp_replace):
                res2 = cli.ensure_trampoline_detailed(cdir_imm, install_local_bin=True, local_bin_dir=lbin_imm)
            self.assertTrue(res2["updated"])
            self.assertEqual(res2["local_bin_status"]["reason"], "already_installed")
            self.assertEqual((st_line_1.st_dev, st_line_1.st_ino, st_line_1.st_mtime_ns), (os.lstat(tramp_line).st_dev, os.lstat(tramp_line).st_ino, os.lstat(tramp_line).st_mtime_ns))
            self.assertEqual((st_cli_1.st_dev, st_cli_1.st_ino, st_cli_1.st_mtime_ns), (os.lstat(tramp_cli).st_dev, os.lstat(tramp_cli).st_ino, os.lstat(tramp_cli).st_mtime_ns))
            self.assertEqual((st_lbin_1.st_dev, st_lbin_1.st_ino, st_lbin_1.st_mtime_ns), (os.lstat(lbin_hud).st_dev, os.lstat(lbin_hud).st_ino, os.lstat(lbin_hud).st_mtime_ns))

            # User-modified script keeping original magic comments MUST fail full SHA-256 check and NEVER be overwritten!
            mod_cdir = base / "cache-user-modified"
            cli.ensure_trampoline(mod_cdir, install_local_bin=False)
            mod_cli = mod_cdir / "bin" / "vagaa-hud"
            mod_body = mod_cli.read_text(encoding="utf-8") + "# user custom hook\necho custom\n"
            mod_cli.write_text(mod_body, encoding="utf-8")
            mod_cli.chmod(0o700)
            with self.assertRaises(ValueError):
                cli.ensure_trampoline(mod_cdir, install_local_bin=False)
            self.assertEqual(mod_cli.read_text(encoding="utf-8"), mod_body)

            # User-modified ~/.local/bin/vagaa-hud keeping magic comment MUST be detected as conflict (exists_other)!
            lbin_mod = base / "local-bin-user-modified"
            cli.install_local_bin_trampoline(lbin_mod, cache_dir=cdir_imm)
            lbin_mod_f = lbin_mod / "vagaa-hud"
            lbin_mod_body = lbin_mod_f.read_text(encoding="utf-8") + "# custom edit\n"
            lbin_mod_f.write_text(lbin_mod_body, encoding="utf-8")
            lbin_mod_f.chmod(0o700)
            res_lbin_mod = cli.install_local_bin_trampoline(lbin_mod, cache_dir=cdir_imm)
            self.assertFalse(res_lbin_mod["installed"])
            self.assertTrue(res_lbin_mod["conflict"])
            self.assertEqual(res_lbin_mod["reason"], "exists_other")
            self.assertEqual(lbin_mod_f.read_text(encoding="utf-8"), lbin_mod_body)

            # Arbitrary user `bin/current-plugin-root` MUST be rejected BEFORE any chmod or overwrite!
            foreign_root_cdir = base / "cache-foreign-cpr"
            (foreign_root_cdir / "bin").mkdir(parents=True, mode=0o755)
            os.chmod(foreign_root_cdir, 0o755)
            os.chmod(foreign_root_cdir / "bin", 0o755)
            user_cpr = foreign_root_cdir / "bin" / "current-plugin-root"
            user_cpr.write_text("user-precious-data\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                cli.ensure_trampoline(foreign_root_cdir, install_local_bin=False)
            self.assertEqual(user_cpr.read_text(encoding="utf-8"), "user-precious-data\n")
            self.assertEqual(stat.S_IMODE(os.lstat(foreign_root_cdir / "bin").st_mode), 0o755)
            self.assertFalse((foreign_root_cdir / ".vagaa-hud-meta").exists())

            # ------------------------------------------------------------------
            # 2. [High 2 + High 3] Deleted hot port switching & defer_registry/watchdog:
            #    - serve_forever has NO defer_registry / ready_file / commit_grace_s
            #    - explicit different port while ALIVE fails closed in JSON, text, and foreground desktop
            # ------------------------------------------------------------------
            sf_params = set(inspect.signature(companion.serve_forever).parameters)
            self.assertNotIn("defer_registry", sf_params)
            self.assertNotIn("ready_file", sf_params)
            self.assertNotIn("commit_grace_s", sf_params)
            self.assertFalse(hasattr(cli, "_spawn_staged_companion"))
            self.assertFalse(hasattr(cli, "_should_rollback_new_after_stop"))
            self.assertFalse(hasattr(cli, "_verify_staged_alive_for_commit"))

            cdir_fc = base / "cache-fail-closed-port"
            p1 = _free_port()
            p2 = _free_port()
            env_fc = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir_fc),
                "VAGAA_HUD_NO_OPEN": "1",
            }
            try:
                r_p1 = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_fc), "web", "--demo", "--port", str(p1), "--json"],
                    capture_output=True, text=True, env=env_fc, timeout=10,
                )
                self.assertEqual(r_p1.returncode, 0, r_p1.stderr)
                p1_doc = json.loads(r_p1.stdout)
                reg_fc = cdir_fc / "companion-demo.json"
                reg_fc_before = reg_fc.read_text(encoding="utf-8")

                # JSON mode fail-closed
                r_fc_json = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_fc), "web", "--demo", "--port", str(p2), "--json"],
                    capture_output=True, text=True, env=env_fc, timeout=10,
                )
                self.assertEqual(r_fc_json.returncode, 1)
                fc_doc = json.loads(r_fc_json.stdout)
                self.assertEqual(fc_doc["error"], "port_in_use_by_existing")
                self.assertEqual(fc_doc["running_port"], p1)
                self.assertEqual(fc_doc["requested_port"], p2)
                expected_stop = f"vagaa-hud --cache-dir {shlex.quote(str(cdir_fc.resolve()))} web --demo --stop"
                self.assertEqual(fc_doc["stop_command"], expected_stop)

                # Text mode fail-closed
                r_fc_txt = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_fc), "web", "--demo", "--port", str(p2), "--no-open"],
                    capture_output=True, text=True, env=env_fc, timeout=10,
                )
                self.assertEqual(r_fc_txt.returncode, 1)
                self.assertIn(f"127.0.0.1:{p1}", r_fc_txt.stderr)
                self.assertIn(str(p2), r_fc_txt.stderr)
                self.assertIn(expected_stop, r_fc_txt.stderr)

                # Foreground desktop mode fail-closed
                r_fc_fg = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_fc), "desktop", "--demo", "--port", str(p2), "--no-open"],
                    capture_output=True, text=True, env=env_fc, timeout=10,
                )
                self.assertEqual(r_fc_fg.returncode, 1)
                self.assertIn(f"127.0.0.1:{p1}", r_fc_fg.stderr)
                self.assertIn(expected_stop, r_fc_fg.stderr)

                # Original instance & registry 100% untouched, p2 never bound
                self.assertEqual(reg_fc.read_text(encoding="utf-8"), reg_fc_before)
                st_fc = companion.ping_companion(cdir_fc, scope_override="demo")
                self.assertIsNotNone(st_fc)
                self.assertEqual(st_fc["pid"], int(p1_doc["pid"]))
                self.assertEqual(st_fc["port"], p1)
                with self.assertRaises(OSError):
                    with socket.create_connection(("127.0.0.1", p2), timeout=0.3):
                        pass
            finally:
                companion.stop_companion(cdir_fc, scope_override="demo")

            # ------------------------------------------------------------------
            # 3. [Medium 1] `stop_companion_record` strictly validates HTTP 200
            #    /api/shutdown response: ok===True, stopping===True, pid, port, scope!
            # ------------------------------------------------------------------
            cdir_m1 = base / "cache-r4-m1-shutdown-val"
            model.ensure_secure_dir(cdir_m1)
            sec_m1 = "ctrl-secret-r4-m1"
            cur_resp_box: dict[str, Any] = {"body": {}}

            class _FakeShutdownHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    if self.path == "/api/shutdown":
                        raw = json.dumps(cur_resp_box["body"]).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    if self.path == "/api/ping":
                        raw = json.dumps(
                            {"ok": True, "pid": os.getpid(), "port": self.server.server_address[1], "scope_override": "demo"}
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(raw)))
                        self.end_headers()
                        self.wfile.write(raw)
                        return
                    self.send_error(404)

            srv_m1 = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _FakeShutdownHandler)
            port_m1 = srv_m1.server_address[1]
            threading.Thread(target=srv_m1.serve_forever, daemon=True).start()
            try:
                reg_m1_doc = {
                    "pid": os.getpid(),
                    "port": port_m1,
                    "launcher": "",
                    "control_secret": sec_m1,
                    "scope_override": "demo",
                }
                reg_m1_path = companion._write_companion_registry(cdir_m1, reg_m1_doc, scope_override="demo")
                invalid_shutdown_bodies = [
                    {"ok": False, "stopping": True, "pid": os.getpid(), "port": port_m1, "scope_override": "demo"},
                    {"ok": 1, "stopping": True, "pid": os.getpid(), "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "stopping": False, "pid": os.getpid(), "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "stopping": "yes", "pid": os.getpid(), "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "pid": os.getpid(), "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "stopping": True, "pid": os.getpid() + 1, "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "stopping": True, "pid": str(os.getpid()), "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "stopping": True, "pid": True, "port": port_m1, "scope_override": "demo"},
                    {"ok": True, "stopping": True, "pid": os.getpid(), "port": port_m1 + 1, "scope_override": "demo"},
                    {"ok": True, "stopping": True, "pid": os.getpid(), "port": str(port_m1), "scope_override": "demo"},
                    {"ok": True, "stopping": True, "pid": os.getpid(), "port": port_m1, "scope_override": None},
                    {"ok": True, "stopping": True, "pid": os.getpid(), "port": port_m1},
                ]
                for bad_body in invalid_shutdown_bodies:
                    cur_resp_box["body"] = bad_body
                    stop_bad = companion.stop_companion_record(cdir_m1, reg_m1_doc, scope_override="demo", timeout_s=0.6)
                    self.assertFalse(stop_bad["stopped"], bad_body)
                    self.assertFalse(stop_bad["shutdown_accepted"], bad_body)
                    self.assertIn(stop_bad["error"], ("invalid_shutdown_response", "scope_mismatch"), bad_body)
                    self.assertTrue(reg_m1_path.exists(), f"Registry must be preserved for {bad_body}")

                # Valid 200 response but server refuses to actually shut down (still answers /api/ping) ->
                # shutdown_timeout with shutdown_accepted=False and registry preserved!
                cur_resp_box["body"] = {
                    "ok": True,
                    "stopping": True,
                    "pid": os.getpid(),
                    "port": port_m1,
                    "scope_override": "demo",
                }
                stop_stuck = companion.stop_companion_record(cdir_m1, reg_m1_doc, scope_override="demo", timeout_s=0.5)
                self.assertFalse(stop_stuck["stopped"])
                self.assertFalse(stop_stuck["shutdown_accepted"])
                self.assertEqual(stop_stuck["error"], "shutdown_timeout")
                self.assertTrue(reg_m1_path.exists())
            finally:
                srv_m1.shutdown()
                srv_m1.server_close()

            # ------------------------------------------------------------------
            # 4. [Medium 2] Concurrent cold `--status` polls against legacy 0b05f6f
            #    serialize under `companion_lifecycle_lock` -> ONLY 1 /api/relaunch;
            #    unwritable cache avoids repeated side-effectful /api/relaunch!
            # ------------------------------------------------------------------
            cdir_m2_conc = base / "cache-r4-m2-conc"
            model.ensure_secure_dir(cdir_m2_conc)
            sec_m2c = "legacy-secret-r4-m2-conc"
            tok_q_conc: list[str] = ["orig-user-token-conc"]
            relaunch_lock = threading.Lock()
            relaunch_hits_c = {"count": 0}
            launcher_m2c = companion.write_launcher_html(cdir_m2_conc, 18799, tok_q_conc[0], scope_override="demo")

            class _SlowLegacy0bHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, format, *args):
                    return

                def do_POST(self):
                    if self.path == "/api/relaunch":
                        if (self.headers.get("X-HUD-Control") or "").strip() != sec_m2c:
                            self.send_error(403)
                            return
                        if (self.headers.get("X-HUD-Scope") or "").strip() != "demo":
                            self.send_error(409)
                            return
                        # Slight delay amplifies concurrency window so lock serialization is genuinely tested
                        time.sleep(0.05)
                        with relaunch_lock:
                            relaunch_hits_c["count"] += 1
                            tok_q_conc.append(f"tok-{relaunch_hits_c['count']}")
                            while len(tok_q_conc) > 8:
                                tok_q_conc.pop(0)
                        body = json.dumps(
                            {
                                "launcher": str(launcher_m2c),
                                "file_url": launcher_m2c.resolve().as_uri(),
                                "scope_override": "demo",
                            }
                        ).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if self.path == "/launch":
                        n = int(self.headers.get("Content-Length") or "0")
                        tv = self.rfile.read(n).decode("utf-8").split("token=", 1)[-1].strip()
                        with relaunch_lock:
                            ok_t = tv in tok_q_conc
                            if ok_t:
                                tok_q_conc.remove(tv)
                        if ok_t:
                            self.send_response(200)
                            self.end_headers()
                            self.wfile.write(b"ok")
                            return
                        self.send_error(403)
                        return
                    self.send_error(403, "Invalid HUD session token")

            class _BacklogHTTPServer(http.server.ThreadingHTTPServer):
                request_queue_size = 32

            srv_m2c = _BacklogHTTPServer(("127.0.0.1", 0), _SlowLegacy0bHandler)
            port_m2c = srv_m2c.server_address[1]
            threading.Thread(target=srv_m2c.serve_forever, daemon=True).start()
            try:
                companion._write_companion_registry(
                    cdir_m2_conc,
                    {
                        "pid": os.getpid(),
                        "port": port_m2c,
                        "launcher": str(launcher_m2c),
                        "control_secret": sec_m2c,
                        "scope_override": "demo",
                    },
                    scope_override="demo",
                )
                # 12 concurrent cold queries (using barrier so all hit cold cache simultaneously!)
                barrier = threading.Barrier(12)

                def _cold_status(_idx: int) -> dict[str, Any]:
                    barrier.wait(timeout=5.0)
                    return companion.inspect_existing_companion(cdir_m2_conc, demo=True)

                with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                    res_list = list(ex.map(_cold_status, range(12)))
                for r_it in res_list:
                    self.assertEqual(r_it["state"], companion.STATE_ALIVE)
                    self.assertTrue(r_it["legacy"])
                self.assertEqual(
                    relaunch_hits_c["count"],
                    1,
                    f"12 concurrent cold status checks MUST call /api/relaunch ONCE (got {relaunch_hits_c['count']})",
                )
                # Original user token MUST still be redeemable!
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(
                    urllib.request.Request(f"http://127.0.0.1:{port_m2c}/launch", data=b"token=orig-user-token-conc", method="POST"),
                    timeout=2.0,
                ) as resp:
                    self.assertEqual(resp.status, 200)

                # Cache write failure: clearing disk cache + simulating OSError on _save_legacy_probe_ok
                # MUST NOT repeatedly call /api/relaunch across 10 subsequent polls!
                companion._clear_legacy_probe_ok(cdir_m2_conc, "demo")
                hits_before_unwritable = relaunch_hits_c["count"]
                with mock.patch.object(companion, "_save_legacy_probe_ok", return_value=False):
                    for _i in range(10):
                        insp_uw = companion.inspect_existing_companion(cdir_m2_conc, demo=True)
                        self.assertEqual(insp_uw["state"], companion.STATE_ALIVE)
                        self.assertTrue(insp_uw["legacy"])
                        self.assertTrue(insp_uw.get("legacy_cache_unwritable"))
                self.assertEqual(
                    relaunch_hits_c["count"] - hits_before_unwritable,
                    1,
                    "Unwritable legacy cache MUST stop calling /api/relaunch after first probe!",
                )

                # Unwritable lifecycle lock (e.g. EROFS / EACCES on lock open): 0 /api/relaunch calls!
                companion._clear_legacy_probe_ok(cdir_m2_conc, "demo")
                hits_before_ro = relaunch_hits_c["count"]
                with mock.patch.object(model, "open_lock_fd", side_effect=PermissionError("read-only filesystem")):
                    for _i in range(3):
                        insp_ro = companion.inspect_existing_companion(cdir_m2_conc, demo=True)
                        self.assertEqual(insp_ro["state"], companion.STATE_UNKNOWN_BUSY)
                        self.assertEqual(insp_ro["reason"], "legacy_probe_cache_unwritable")
                self.assertEqual(relaunch_hits_c["count"], hits_before_ro)
            finally:
                srv_m2c.shutdown()
                srv_m2c.server_close()

            # ------------------------------------------------------------------
            # 5. [Medium 3] Relative `--cache-dir .hud` canonicalized to resolved
            #    absolute path so executing reopen/manual/stop from ANOTHER cwd
            #    ALWAYS targets the exact original instance!
            # ------------------------------------------------------------------
            proj_a = base / "proj A"
            proj_b = base / "proj B"
            proj_a.mkdir()
            proj_b.mkdir()
            p_a = _free_port()
            p_b = _free_port()
            env_rel = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_NO_OPEN": "1",
            }
            try:
                r_a = subprocess.run(
                    [hud_bin, "--cache-dir", ".hud", "web", "--demo", "--port", str(p_a), "--no-open", "--json"],
                    cwd=str(proj_a),
                    capture_output=True, text=True, env=env_rel, timeout=10,
                )
                self.assertEqual(r_a.returncode, 0, r_a.stderr)
                doc_a = json.loads(r_a.stdout)
                r_b = subprocess.run(
                    [hud_bin, "--cache-dir", ".hud", "web", "--demo", "--port", str(p_b), "--no-open", "--json"],
                    cwd=str(proj_b),
                    capture_output=True, text=True, env=env_rel, timeout=10,
                )
                self.assertEqual(r_b.returncode, 0, r_b.stderr)
                doc_b = json.loads(r_b.stdout)

                abs_a = shlex.quote(str((proj_a / ".hud").resolve()))
                self.assertEqual(doc_a["reopen_command"], f"vagaa-hud --cache-dir {abs_a} web --demo")
                self.assertEqual(doc_a["manual_open_command"], f"vagaa-hud --cache-dir {abs_a} web --demo --no-open")
                self.assertEqual(doc_a["stop_command"], f"vagaa-hud --cache-dir {abs_a} web --demo --stop")

                # Execute proj_a's manual_open_command FROM cwd=proj_b -> MUST reuse proj_a (p_a), NOT proj_b!
                manual_a_argv = shlex.split(doc_a["manual_open_command"])
                r_man_a_from_b = subprocess.run(
                    [hud_bin, *manual_a_argv[1:], "--json"],
                    cwd=str(proj_b),
                    capture_output=True, text=True, env=env_rel, timeout=10,
                )
                self.assertEqual(r_man_a_from_b.returncode, 0, r_man_a_from_b.stderr)
                man_a_doc = json.loads(r_man_a_from_b.stdout)
                self.assertEqual(man_a_doc["port"], p_a)
                self.assertEqual(man_a_doc["pid"], doc_a["pid"])
                self.assertTrue(man_a_doc["reused"])

                # Execute proj_a's stop_command FROM cwd=proj_b -> MUST stop ONLY proj_a, leaving proj_b ALIVE!
                stop_a_argv = shlex.split(doc_a["stop_command"])
                r_stop_a_from_b = subprocess.run(
                    [hud_bin, *stop_a_argv[1:], "--json"],
                    cwd=str(proj_b),
                    capture_output=True, text=True, env=env_rel, timeout=10,
                )
                self.assertEqual(r_stop_a_from_b.returncode, 0, r_stop_a_from_b.stderr)
                self.assertTrue(json.loads(r_stop_a_from_b.stdout).get("stopped"))
                self.assertIsNone(companion.ping_companion(proj_a / ".hud", scope_override="demo"))
                st_b_still = companion.ping_companion(proj_b / ".hud", scope_override="demo")
                self.assertIsNotNone(st_b_still, "Stopping proj_a from cwd=proj_b MUST NOT stop proj_b!")
                self.assertEqual(st_b_still["port"], p_b)
                self.assertEqual(st_b_still["pid"], doc_b["pid"])
            finally:
                companion.stop_companion(proj_a / ".hud", scope_override="demo")
                companion.stop_companion(proj_b / ".hud", scope_override="demo")

    def test_astra_r5_all_3_regressions(self):
        """R5 regressions: 0b05f6f legacy trampoline upgrade (old dir intact & deleted),
        child-inherited lifecycle lock FD across parent kill, and os.link atomic publish + non-blocking --stop."""
        import fcntl
        import hashlib
        import io
        import shutil
        import socket
        from unittest import mock

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        baseline_0b_tramp = cli._TRAMPOLINE_SCRIPT.replace(
            '# Versionless stable trampoline for vagaa-media HUD (immutable O_EXCL; reads ../.vagaa-hud-meta/current-plugin-root).\n'
            'set -eu\n'
            'case "$0" in */*) _sd="${0%/*}" ;; *) _sd="." ;; esac\n'
            'SELF_CACHE="$(CDPATH= cd -- "$_sd/.." && pwd -P)"\n'
            'case "$SELF_CACHE" in */.vagaa-hud-meta) SELF_CACHE="${SELF_CACHE%/.vagaa-hud-meta}"; [ -n "$SELF_CACHE" ] || SELF_CACHE="/" ;; esac\n'
            'CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-$SELF_CACHE}"\n'
            'ROOT_FILE="$SELF_CACHE/.vagaa-hud-meta/current-plugin-root"',
            '# Versionless stable trampoline for vagaa-media HUD (auto-updated on SessionStart).\n'
            'set -eu\n'
            'SELF_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"\n'
            'CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-$(CDPATH= cd -- "$SELF_DIR/.." && pwd -P)}"\n'
            'ROOT_FILE="$SELF_DIR/current-plugin-root"',
        )
        self.assertEqual(
            hashlib.sha256(baseline_0b_tramp.encode("utf-8")).hexdigest(),
            "370399ca4bb6eb97725f30bebcb23f6657ab45ce2fe573a06c763c9c4fa51ad7",
        )

        def _seed_0b05f6f_cache(cdir: Path, old_root: Path) -> None:
            bdir = cdir / "bin"
            bdir.mkdir(parents=True, mode=0o700)
            os.chmod(cdir, 0o700)
            os.chmod(bdir, 0o700)
            t = bdir / "vagaa-hud-line"
            t.write_text(baseline_0b_tramp, encoding="utf-8")
            t.chmod(0o700)
            cpr = bdir / "current-plugin-root"
            cpr.write_text(f"{old_root}\n", encoding="utf-8")
            cpr.chmod(0o600)
            pl = bdir / "publish.lock"
            pl.write_text("", encoding="utf-8")
            pl.chmod(0o600)

        def _make_fake_old_plugin(root: Path, version: str = "0.5.5") -> Path:
            (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
            (root / ".claude-plugin" / "plugin.json").write_text(
                json.dumps({"name": "vagaa-media", "version": version}) + "\n", encoding="utf-8"
            )
            (root / "scripts").mkdir(parents=True, exist_ok=True)
            hl = root / "scripts" / "vagaa-hud-line"
            hl.write_text("#!/bin/sh\necho OLD_0B05F6F_PLUGIN_EXECUTED\n", encoding="utf-8")
            hl.chmod(0o700)
            return root

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            fake_home = base / "home"
            fake_home.mkdir()

            # ------------------------------------------------------------------
            # 1a. [High 1] Baseline 0b05f6f upgrade when old plugin dir STILL exists:
            #     managed `.vagaa-hud-meta/bin/vagaa-hud-line` is published via os.link while
            #     legacy `bin/vagaa-hud-line` is NEVER overwritten (ZERO os.replace);
            #     new managed trampoline executes the NEW plugin (not OLD_0B05F6F_PLUGIN_EXECUTED)!
            # ------------------------------------------------------------------
            old_plug_intact = _make_fake_old_plugin(base / "old-plugin-intact", version="0.5.5")
            cdir_1a = base / "cache-0b-intact"
            _seed_0b05f6f_cache(cdir_1a, old_plug_intact)
            env_1a = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(fake_home)}

            # Sanity: before upgrade, 0b05f6f trampoline executes old plugin
            legacy_st_1a = os.lstat(cdir_1a / "bin" / "vagaa-hud-line")
            r_pre = subprocess.run([str(cdir_1a / "bin" / "vagaa-hud-line")], input="{}", capture_output=True, text=True, env=env_1a, timeout=10)
            self.assertIn("OLD_0B05F6F_PLUGIN_EXECUTED", r_pre.stdout)

            r_upg_1a = subprocess.run(
                [hud_bin, "--cache-dir", str(cdir_1a), "install", "--apply"],
                capture_output=True, text=True, env=env_1a, timeout=10,
            )
            self.assertEqual(r_upg_1a.returncode, 0, r_upg_1a.stdout + r_upg_1a.stderr)
            # Legacy bin/vagaa-hud-line MUST remain 100% untouched (ZERO in-place os.replace)
            legacy_st_1a_after = os.lstat(cdir_1a / "bin" / "vagaa-hud-line")
            self.assertEqual(
                (legacy_st_1a.st_dev, legacy_st_1a.st_ino, legacy_st_1a.st_mtime_ns),
                (legacy_st_1a_after.st_dev, legacy_st_1a_after.st_ino, legacy_st_1a_after.st_mtime_ns),
            )
            self.assertEqual(
                hashlib.sha256((cdir_1a / "bin" / "vagaa-hud-line").read_bytes()).hexdigest(),
                "370399ca4bb6eb97725f30bebcb23f6657ab45ce2fe573a06c763c9c4fa51ad7",
            )
            # New managed entry under .vagaa-hud-meta/bin/vagaa-hud-line executes NEW plugin
            new_tramp_1a = cli.trampoline_path(cdir_1a)
            self.assertEqual(new_tramp_1a, cdir_1a / ".vagaa-hud-meta" / "bin" / "vagaa-hud-line")
            self.assertEqual(
                hashlib.sha256(new_tramp_1a.read_bytes()).hexdigest(),
                cli._sha256_text(cli._TRAMPOLINE_SCRIPT),
            )
            self.assertEqual(
                Path(cli.current_root_path(cdir_1a).read_text(encoding="utf-8").strip()).resolve(),
                PLUGIN_ROOT.resolve(),
            )
            r_post = subprocess.run([str(new_tramp_1a)], input="{}", capture_output=True, text=True, env=env_1a, timeout=10)
            self.assertEqual(r_post.returncode, 0, r_post.stderr)
            self.assertNotIn("OLD_0B05F6F_PLUGIN_EXECUTED", r_post.stdout)

            # ------------------------------------------------------------------
            # 1b. [High 1] Baseline 0b05f6f upgrade when old plugin dir WAS DELETED:
            #     Neither `web --stop` nor `install --apply` may be blocked by the stale
            #     legacy `bin/current-plugin-root`; managed entry publishes cleanly via os.link!
            # ------------------------------------------------------------------
            old_plug_del = _make_fake_old_plugin(base / "old-plugin-deleted", version="0.5.5")
            cdir_1b = base / "cache-0b-deleted"
            _seed_0b05f6f_cache(cdir_1b, old_plug_del)
            shutil.rmtree(old_plug_del)
            self.assertFalse(old_plug_del.exists())

            r_stop_1b = subprocess.run(
                [hud_bin, "--cache-dir", str(cdir_1b), "web", "--demo", "--stop", "--json"],
                capture_output=True, text=True, env=env_1a, timeout=10,
            )
            self.assertEqual(r_stop_1b.returncode, 0, r_stop_1b.stdout + r_stop_1b.stderr)

            legacy_st_1b = os.lstat(cdir_1b / "bin" / "vagaa-hud-line")
            r_upg_1b = subprocess.run(
                [hud_bin, "--cache-dir", str(cdir_1b), "install", "--apply"],
                capture_output=True, text=True, env=env_1a, timeout=10,
            )
            self.assertEqual(r_upg_1b.returncode, 0, r_upg_1b.stdout + r_upg_1b.stderr)
            legacy_st_1b_after = os.lstat(cdir_1b / "bin" / "vagaa-hud-line")
            self.assertEqual(
                (legacy_st_1b.st_dev, legacy_st_1b.st_ino, legacy_st_1b.st_mtime_ns),
                (legacy_st_1b_after.st_dev, legacy_st_1b_after.st_ino, legacy_st_1b_after.st_mtime_ns),
            )
            new_tramp_1b = cli.trampoline_path(cdir_1b)
            self.assertEqual(
                hashlib.sha256(new_tramp_1b.read_bytes()).hexdigest(),
                cli._sha256_text(cli._TRAMPOLINE_SCRIPT),
            )
            self.assertEqual(
                Path(cli.current_root_path(cdir_1b).read_text(encoding="utf-8").strip()).resolve(),
                PLUGIN_ROOT.resolve(),
            )
            r_post_1b = subprocess.run([str(new_tramp_1b)], input="{}", capture_output=True, text=True, env=env_1a, timeout=10)
            self.assertEqual(r_post_1b.returncode, 0, r_post_1b.stderr)

            # 1c. User-modified 0b05f6f trampoline MUST still be strictly refused (ZERO overwrites)!
            cdir_1c = base / "cache-0b-user-edited"
            _seed_0b05f6f_cache(cdir_1c, old_plug_intact)
            edited_body = baseline_0b_tramp + "# user customization\n"
            (cdir_1c / "bin" / "vagaa-hud-line").write_text(edited_body, encoding="utf-8")
            (cdir_1c / "bin" / "vagaa-hud-line").chmod(0o700)
            r_refuse = subprocess.run(
                [hud_bin, "--cache-dir", str(cdir_1c), "install", "--apply"],
                capture_output=True, text=True, env=env_1a, timeout=10,
            )
            self.assertEqual(r_refuse.returncode, 2, r_refuse.stdout + r_refuse.stderr)
            self.assertEqual(json.loads(r_refuse.stdout)["error"], "cache_dir_foreign_command")
            self.assertEqual((cdir_1c / "bin" / "vagaa-hud-line").read_text(encoding="utf-8"), edited_body)

            # ------------------------------------------------------------------
            # 2. [High 2] Parent killed BEFORE child commits registry:
            #    Child MUST continue holding inherited lifecycle flock FD until
            #    `_write_companion_registry` finishes so an immediate concurrent
            #    retry blocks and reuses child (ZERO double instances)!
            # ------------------------------------------------------------------
            cdir_h2 = base / "cache-r5-h2-lock-inherit"
            p_h2 = _free_port()
            bound_marker = base / "h2-bound.txt"
            child_pid_file = base / "h2-child-pid.txt"

            # Parent acquires companion_lifecycle_lock, spawns child passing lock_fd via pass_fds
            # where child binds p_h2, signals bound_marker, sleeps 0.35s BEFORE _write_companion_registry,
            # and parent immediately kills itself (os._exit(99)) as soon as child binds p_h2!
            child_script = (
                "import os, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from hud import companion\n"
                "orig_write = companion._write_companion_registry\n"
                "def delayed_write(*a, **kw):\n"
                "    Path(sys.argv[4]).write_text(str(os.getpid()), encoding='utf-8')\n"
                "    time.sleep(0.35)\n"
                "    return orig_write(*a, **kw)\n"
                "companion._write_companion_registry = delayed_write\n"
                "raise SystemExit(companion.serve_forever(\n"
                "    cache_dir=Path(sys.argv[2]),\n"
                "    port=int(sys.argv[3]),\n"
                "    scope_override='demo',\n"
                "    hold_lock_fd=int(sys.argv[5]),\n"
                "))\n"
            )
            parent_script = (
                "import os, subprocess, sys, time\n"
                "from pathlib import Path\n"
                "sys.path.insert(0, sys.argv[1])\n"
                "from hud import companion\n"
                "cdir = Path(sys.argv[2])\n"
                "port = int(sys.argv[3])\n"
                "bound_f = Path(sys.argv[4])\n"
                "pid_f = Path(sys.argv[5])\n"
                "child_code = sys.argv[6]\n"
                "with companion.companion_lifecycle_lock(cdir, 'demo'):\n"
                "    lock_fd = companion.current_lifecycle_lock_fd(cdir, 'demo')\n"
                "    assert lock_fd is not None and lock_fd >= 0\n"
                "    proc = subprocess.Popen(\n"
                "        [sys.executable, '-I', '-B', '-c', child_code, sys.argv[1], str(cdir), str(port), str(bound_f), str(lock_fd)],\n"
                "        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,\n"
                "        start_new_session=True, close_fds=True, pass_fds=(lock_fd,),\n"
                "    )\n"
                "    pid_f.write_text(str(proc.pid), encoding='utf-8')\n"
                "    deadline = time.monotonic() + 5.0\n"
                "    while time.monotonic() < deadline and not bound_f.exists():\n"
                "        time.sleep(0.01)\n"
                "    os._exit(99)\n"
            )
            try:
                p_parent = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", parent_script, str(PLUGIN_ROOT), str(cdir_h2), str(p_h2), str(bound_marker), str(child_pid_file), child_script],
                    capture_output=True, text=True, timeout=10,
                )
                self.assertEqual(p_parent.returncode, 99, p_parent.stderr)
                self.assertTrue(bound_marker.exists(), "Child should have bound port before parent exited")
                child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
                # Registry MUST NOT exist yet when parent was killed — proving lock inheritance bridges the gap!
                self.assertFalse((cdir_h2 / "companion-demo.json").exists())

                # Immediately retry with implicit port (would fall back to random port if lock were released early!)
                t0 = time.monotonic()
                retry_info = cli._start_companion_daemon(
                    cdir_h2, port=p_h2, explicit_port=False, scope_override="demo", timeout_s=4.0
                )
                elapsed = time.monotonic() - t0
                self.assertTrue(retry_info["reused"], "Retry MUST block on child's inherited flock and reuse child!")
                self.assertEqual(int(retry_info["pid"]), child_pid)
                self.assertEqual(int(retry_info["port"]), p_h2)
                self.assertGreaterEqual(elapsed, 0.15, "Retry should have waited for child to commit registry")
            finally:
                companion.stop_companion(cdir_h2, scope_override="demo")

            # Also verify real `_start_companion_daemon` passes `pass_fds=(lock_fd,)` & `--hold-lock-fd`
            cdir_h2_wire = base / "cache-r5-h2-wire"
            p_h2_wire = _free_port()
            seen_popen: list[tuple[list[str], tuple[int, ...]]] = []
            real_popen = subprocess.Popen

            def _spy_popen(cmd, *a, **kw):
                seen_popen.append((list(cmd), tuple(kw.get("pass_fds") or ())))
                return real_popen(cmd, *a, **kw)

            try:
                with mock.patch("subprocess.Popen", side_effect=_spy_popen):
                    wire_info = cli._start_companion_daemon(
                        cdir_h2_wire, port=p_h2_wire, explicit_port=True, scope_override="demo"
                    )
                self.assertEqual(len(seen_popen), 1)
                sp_cmd, sp_fds = seen_popen[0]
                self.assertEqual(len(sp_fds), 1)
                self.assertIn("--hold-lock-fd", sp_cmd)
                self.assertEqual(sp_cmd[sp_cmd.index("--hold-lock-fd") + 1], str(sp_fds[0]))
                self.assertEqual(int(wire_info["port"]), p_h2_wire)
            finally:
                companion.stop_companion(cdir_h2_wire, scope_override="demo")

            # Also verify serve_forever closes hold_lock_fd in finally on exception!
            cdir_h2_err = base / "cache-r5-h2-err-close"
            model.ensure_secure_dir(cdir_h2_err)
            lfd_path = companion._lifecycle_lock_path(cdir_h2_err, "demo")
            held_fd = model.open_lock_fd(lfd_path)
            fcntl.flock(held_fd, fcntl.LOCK_EX)
            with mock.patch.object(companion, "_write_companion_registry", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    companion.serve_forever(
                        cache_dir=cdir_h2_err, port=_free_port(), scope_override="demo", hold_lock_fd=held_fd
                    )
            # held_fd MUST be closed & flock released!
            probe_fd = model.open_lock_fd(lfd_path)
            try:
                fcntl.flock(probe_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(probe_fd)

            # ------------------------------------------------------------------
            # 3. [Medium 1] `_atomic_create_exclusive` uses temp + fsync + os.link
            #    (mid-write failure leaves ZERO empty/truncated target) AND
            #    unrelated trampoline corruption NEVER blocks web/desktop --stop|--status, show, or doctor!
            # ------------------------------------------------------------------
            cdir_m1 = base / "cache-r5-m1-link"
            (cdir_m1 / "bin").mkdir(parents=True, mode=0o700)
            target_excl = cdir_m1 / "bin" / "vagaa-hud-line"
            with mock.patch("os.fsync", side_effect=OSError("simulated crash mid-write")):
                with self.assertRaises(OSError):
                    cli._atomic_create_exclusive(target_excl, cli._TRAMPOLINE_SCRIPT, mode=0o700)
            self.assertFalse(target_excl.exists(), "Crash before os.link MUST NOT leave empty/truncated target!")
            self.assertEqual(list((cdir_m1 / "bin").iterdir()), [], "Temp file MUST be cleaned up in finally")

            # Leftover hidden dot temp file from SIGKILL MUST NOT block subsequent install --apply
            (cdir_m1 / "bin" / ".vagaa-hud-line.excl.99999.1.abcd").write_text("partial", encoding="utf-8")
            self.assertTrue(cli._atomic_create_exclusive(target_excl, cli._TRAMPOLINE_SCRIPT, mode=0o700))
            st_excl = os.lstat(target_excl)
            # Second exclusive attempt MUST return False via os.link FileExistsError without modifying target!
            self.assertFalse(cli._atomic_create_exclusive(target_excl, "#!/bin/sh\necho overwrite\n", mode=0o700))
            st_excl2 = os.lstat(target_excl)
            self.assertEqual((st_excl.st_dev, st_excl.st_ino), (st_excl2.st_dev, st_excl2.st_ino))
            self.assertEqual(target_excl.read_text(encoding="utf-8"), cli._TRAMPOLINE_SCRIPT)

            # Corrupted/foreign trampoline MUST NOT block web/desktop --stop|--status, show, or doctor!
            cdir_m1_stop = base / "cache-r5-m1-stop-unblocked"
            p_m1 = _free_port()
            env_m1 = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home),
                "VAGAA_HUD_NO_OPEN": "1",
            }
            try:
                r_start = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m1_stop), "web", "--demo", "--port", str(p_m1), "--no-open", "--json"],
                    capture_output=True, text=True, env=env_m1, timeout=10,
                )
                self.assertEqual(r_start.returncode, 0, r_start.stderr)
                # Inject a broken/empty trampoline in cdir_m1_stop/bin/
                (cdir_m1_stop / "bin").mkdir(parents=True, exist_ok=True)
                broken_tramp = cdir_m1_stop / "bin" / "vagaa-hud-line"
                broken_tramp.write_text("", encoding="utf-8")
                broken_tramp.chmod(0o700)

                # install --apply MUST still reject broken/foreign trampoline (exit 2)
                r_inst_bad = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m1_stop), "install", "--apply"],
                    capture_output=True, text=True, env=env_m1, timeout=10,
                )
                self.assertEqual(r_inst_bad.returncode, 2)
                self.assertEqual(json.loads(r_inst_bad.stdout)["error"], "cache_dir_foreign_command")

                # web --status / desktop --status / show / doctor / web --stop / desktop --stop MUST all work!
                for cmd_args in (
                    ["web", "--demo", "--status", "--json"],
                    ["desktop", "--demo", "--status", "--json"],
                    ["show", "--demo"],
                ):
                    r_ok = subprocess.run(
                        [hud_bin, "--cache-dir", str(cdir_m1_stop), *cmd_args],
                        capture_output=True, text=True, env=env_m1, timeout=10,
                    )
                    self.assertEqual(r_ok.returncode, 0, f"{cmd_args}: {r_ok.stdout} {r_ok.stderr}")
                r_doc = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m1_stop), "doctor", "--json"],
                    capture_output=True, text=True, env=env_m1, timeout=10,
                )
                self.assertIn(r_doc.returncode, (0, 1), r_doc.stdout + r_doc.stderr)
                self.assertIn("trampoline", json.loads(r_doc.stdout))

                r_stop_ok = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m1_stop), "web", "--demo", "--stop", "--json"],
                    capture_output=True, text=True, env=env_m1, timeout=10,
                )
                self.assertEqual(r_stop_ok.returncode, 0, r_stop_ok.stdout + r_stop_ok.stderr)
                self.assertTrue(json.loads(r_stop_ok.stdout).get("stopped"))

                r_dstop_ok = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m1_stop), "desktop", "--demo", "--stop", "--json"],
                    capture_output=True, text=True, env=env_m1, timeout=10,
                )
                self.assertEqual(r_dstop_ok.returncode, 0, r_dstop_ok.stdout + r_dstop_ok.stderr)
            finally:
                companion.stop_companion(cdir_m1_stop, scope_override="demo")

    def test_astra_r6_all_3_regressions(self):
        """R6 regressions:
        1. [High 1] ZERO in-place os.replace on any trampoline (new managed `.vagaa-hud-meta/bin/`,
           concurrent user edit never overwritten, legacy `~/.local/bin/vagaa-hud` V1 whitelisted & working,
           new `~/.local/bin/vagaa-hud` prefers `.vagaa-hud-meta/bin/vagaa-hud` with fallback to `bin/vagaa-hud`).
        2. [Medium 1] Strict publish ordering (write+verify `.vagaa-hud-meta/current-plugin-root` ->
           publish `.vagaa-hud-meta/bin/vagaa-hud{,-line}` -> switch `settings.json`), safe across crash at every boundary.
        3. [Medium 2] `web/desktop --status|--stop` unblocked even if `cache_dir/bin` becomes a symlink to `~/.local/bin`,
           while `install --apply` and root `$HOME`/`~/.local/bin` protection remain hard-blocked.
        """
        import hashlib
        import shlex
        import shutil
        import socket
        from unittest import mock

        hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")

        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        baseline_0b_tramp = cli._TRAMPOLINE_SCRIPT.replace(
            '# Versionless stable trampoline for vagaa-media HUD (immutable O_EXCL; reads ../.vagaa-hud-meta/current-plugin-root).\n'
            'set -eu\n'
            'case "$0" in */*) _sd="${0%/*}" ;; *) _sd="." ;; esac\n'
            'SELF_CACHE="$(CDPATH= cd -- "$_sd/.." && pwd -P)"\n'
            'case "$SELF_CACHE" in */.vagaa-hud-meta) SELF_CACHE="${SELF_CACHE%/.vagaa-hud-meta}"; [ -n "$SELF_CACHE" ] || SELF_CACHE="/" ;; esac\n'
            'CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-$SELF_CACHE}"\n'
            'ROOT_FILE="$SELF_CACHE/.vagaa-hud-meta/current-plugin-root"',
            '# Versionless stable trampoline for vagaa-media HUD (auto-updated on SessionStart).\n'
            'set -eu\n'
            'SELF_DIR="$(CDPATH= cd -- "$(dirname -- "$0")" && pwd -P)"\n'
            'CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-$(CDPATH= cd -- "$SELF_DIR/.." && pwd -P)}"\n'
            'ROOT_FILE="$SELF_DIR/current-plugin-root"',
        )
        self.assertEqual(
            hashlib.sha256(baseline_0b_tramp.encode("utf-8")).hexdigest(),
            "370399ca4bb6eb97725f30bebcb23f6657ab45ce2fe573a06c763c9c4fa51ad7",
        )

        old_local_bin_v1 = (
            '#!/bin/sh\n'
            '# VAGAA_HUD_LOCAL_BIN_TRAMPOLINE_V1\n'
            '# Immutable permanent PATH trampoline for vagaa-media HUD (created once via O_EXCL, never overwritten).\n'
            'set -eu\n'
            'CACHE_DIR="${VAGAA_HUD_CACHE_DIR:-${XDG_CACHE_HOME:-${HOME:-/nonexistent}/.cache}/vagaa-media}"\n'
            'TARGET="$CACHE_DIR/bin/vagaa-hud"\n'
            'if [ -f "$TARGET" ] && [ ! -L "$TARGET" ] && [ -x "$TARGET" ] && [ -O "$TARGET" ]; then\n'
            '  exec "$TARGET" "$@"\n'
            'fi\n'
            "printf '[vagaa-hud] 未找到有效的 vagaa-media 缓存入口（%s），请先在插件目录运行 scripts/vagaa-hud install --apply\\n' \"$TARGET\" >&2\n"
            'exit 127\n'
        )
        self.assertEqual(
            hashlib.sha256(old_local_bin_v1.encode("utf-8")).hexdigest(),
            "0695ad44b3bb78e119834f204cf74605475e923aac2bf665fac903e589779f33",
        )

        def _make_fake_old_plugin(root: Path, version: str = "0.5.5") -> Path:
            (root / ".claude-plugin").mkdir(parents=True, exist_ok=True)
            (root / ".claude-plugin" / "plugin.json").write_text(
                json.dumps({"name": "vagaa-media", "version": version}) + "\n", encoding="utf-8"
            )
            (root / "scripts").mkdir(parents=True, exist_ok=True)
            hl = root / "scripts" / "vagaa-hud-line"
            hl.write_text("#!/bin/sh\necho OLD_0B05F6F_PLUGIN_EXECUTED\n", encoding="utf-8")
            hl.chmod(0o700)
            return root

        def _seed_0b_install(cdir: Path, old_root: Path, settings_file: Path, *, wrap_cmd: str = "") -> None:
            bdir = cdir / "bin"
            bdir.mkdir(parents=True, mode=0o700)
            os.chmod(cdir, 0o700)
            os.chmod(bdir, 0o700)
            t = bdir / "vagaa-hud-line"
            t.write_text(baseline_0b_tramp, encoding="utf-8")
            t.chmod(0o700)
            (bdir / "current-plugin-root").write_text(f"{old_root}\n", encoding="utf-8")
            (bdir / "current-plugin-root").chmod(0o600)
            (bdir / "publish.lock").write_text("", encoding="utf-8")
            (bdir / "publish.lock").chmod(0o600)
            settings_file.parent.mkdir(parents=True, exist_ok=True)
            cmd = f"VAGAA_HUD_WRAP_CMD={shlex.quote(wrap_cmd)} {shlex.quote(str(t))}" if wrap_cmd else shlex.quote(str(t))
            settings_file.write_text(
                json.dumps({"statusLine": {"type": "command", "command": cmd, "refreshInterval": 2}}, indent=2) + "\n",
                encoding="utf-8",
            )

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            old_plug = _make_fake_old_plugin(base / "old-plugin-055", version="0.5.5")

            # ------------------------------------------------------------------
            # 1. [High 1] ZERO os.replace on any trampoline + concurrent edit safe + local_bin compat
            # ------------------------------------------------------------------
            cdir_h1 = base / "cache-r6-h1"
            lbin_h1 = base / "lbin-r6-h1"
            lbin_h1.mkdir(parents=True, mode=0o755)
            # Pre-install R5 ~/.local/bin/vagaa-hud (MUST be whitelisted, ZERO conflict, ZERO os.replace!)
            old_lbin_file = lbin_h1 / "vagaa-hud"
            old_lbin_file.write_text(old_local_bin_v1, encoding="utf-8")
            old_lbin_file.chmod(0o700)
            old_lbin_st = os.lstat(old_lbin_file)

            cc_cfg_h1 = base / "cc-h1" / "settings.json"
            _seed_0b_install(cdir_h1, old_plug, cc_cfg_h1, wrap_cmd="echo user-wrapped-bar")
            legacy_line = cdir_h1 / "bin" / "vagaa-hud-line"
            legacy_line_st = os.lstat(legacy_line)

            replaced_dsts: list[Path] = []
            real_replace = os.replace

            def _spy_replace(src, dst, *a, **kw):
                replaced_dsts.append(Path(dst).resolve())
                return real_replace(src, dst, *a, **kw)

            with mock.patch("os.replace", side_effect=_spy_replace):
                rep_h1 = cli.install_statusline(
                    clients=["claude"],
                    apply=True,
                    settings_override={"claude": cc_cfg_h1},
                    cache_dir=cdir_h1,
                    install_local_bin=True,
                    local_bin_dir=lbin_h1,
                )

            # ZERO os.replace on ANY trampoline (legacy or managed or ~/.local/bin)!
            for forbidden in (
                legacy_line.resolve(),
                (cdir_h1 / "bin" / "vagaa-hud").resolve(),
                cli.trampoline_path(cdir_h1).resolve(),
                cli.cli_trampoline_path(cdir_h1).resolve(),
                old_lbin_file.resolve(),
            ):
                self.assertNotIn(forbidden, replaced_dsts, f"os.replace MUST NEVER run on trampoline {forbidden}")

            # Legacy bin/vagaa-hud-line is 100% untouched; old ~/.local/bin/vagaa-hud accepted without conflict
            self.assertEqual(
                (legacy_line_st.st_dev, legacy_line_st.st_ino, legacy_line_st.st_mtime_ns),
                (os.lstat(legacy_line).st_dev, os.lstat(legacy_line).st_ino, os.lstat(legacy_line).st_mtime_ns),
            )
            self.assertEqual(
                (old_lbin_st.st_dev, old_lbin_st.st_ino, old_lbin_st.st_mtime_ns),
                (os.lstat(old_lbin_file).st_dev, os.lstat(old_lbin_file).st_ino, os.lstat(old_lbin_file).st_mtime_ns),
            )
            self.assertTrue(rep_h1[0]["local_bin_status"]["installed"])
            self.assertEqual(rep_h1[0]["local_bin_status"]["reason"], "already_installed")

            # settings.json atomically switched to `.vagaa-hud-meta/bin/vagaa-hud-line` preserving VAGAA_HUD_WRAP_CMD!
            new_cc_doc = json.loads(cc_cfg_h1.read_text(encoding="utf-8"))
            new_cmd = new_cc_doc["statusLine"]["command"]
            self.assertIn(str(cdir_h1 / ".vagaa-hud-meta" / "bin" / "vagaa-hud-line"), new_cmd)
            self.assertIn("VAGAA_HUD_WRAP_CMD='echo user-wrapped-bar'", new_cmd)
            self.assertNotIn(str(legacy_line), new_cmd)

            # Old ~/.local/bin/vagaa-hud works via compat `bin/vagaa-hud`!
            env_h1 = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_HUD_CACHE_DIR": str(cdir_h1)}
            r_old_lbin = subprocess.run([str(old_lbin_file), "status"], capture_output=True, text=True, env=env_h1, timeout=10)
            self.assertEqual(r_old_lbin.returncode, 0, r_old_lbin.stderr)
            self.assertIn('"mode_cfg"', r_old_lbin.stdout)

            # New ~/.local/bin/vagaa-hud prefers `.vagaa-hud-meta/bin/vagaa-hud` & falls back to `bin/vagaa-hud`
            lbin_new = base / "lbin-r6-new"
            res_lbin_new = cli.install_local_bin_trampoline(lbin_new, cache_dir=cdir_h1)
            self.assertTrue(res_lbin_new["installed"])
            new_lbin_file = lbin_new / "vagaa-hud"
            r_new_lbin = subprocess.run([str(new_lbin_file), "status"], capture_output=True, text=True, env=env_h1, timeout=10)
            self.assertEqual(r_new_lbin.returncode, 0, r_new_lbin.stderr)
            self.assertIn('"mode_cfg"', r_new_lbin.stdout)
            # Fallback check: cache with ONLY `bin/vagaa-hud` (no `.vagaa-hud-meta/bin/vagaa-hud`)
            cdir_fb = base / "cache-r6-lbin-fallback"
            cli.ensure_trampoline(cdir_fb, install_local_bin=False)
            os.unlink(cdir_fb / ".vagaa-hud-meta" / "bin" / "vagaa-hud")
            env_fb = {**env_h1, "VAGAA_HUD_CACHE_DIR": str(cdir_fb)}
            r_fb_lbin = subprocess.run([str(new_lbin_file), "status"], capture_output=True, text=True, env=env_fb, timeout=10)
            self.assertEqual(r_fb_lbin.returncode, 0, r_fb_lbin.stderr)
            self.assertIn('"mode_cfg"', r_fb_lbin.stdout)

            # Concurrent user edit AFTER pre-validation MUST NEVER be overwritten!
            cdir_race = base / "cache-r6-concurrent-edit"
            _seed_0b_install(cdir_race, old_plug, base / "cc-race" / "settings.json")
            race_legacy = cdir_race / "bin" / "vagaa-hud-line"
            user_concurrent_body = "#!/bin/sh\necho USER_CONCURRENT_SAVE_PRESERVED\n"
            real_ensure_imm = cli._ensure_immutable_cache_trampoline

            def _inject_concurrent_save(path: Path, text: str, allowed_digests: frozenset[str], *, mode: int = 0o700) -> bool:
                if path == race_legacy:
                    # User editor atomically saves a custom script RIGHT BEFORE we touch legacy_tramp!
                    model.atomic_write_text(race_legacy, user_concurrent_body, mode=0o700)
                return real_ensure_imm(path, text, allowed_digests, mode=mode)

            with mock.patch.object(cli, "_ensure_immutable_cache_trampoline", side_effect=_inject_concurrent_save):
                with self.assertRaises(ValueError):
                    cli.ensure_trampoline_detailed(cdir_race, install_local_bin=False)
            self.assertEqual(
                race_legacy.read_text(encoding="utf-8"),
                user_concurrent_body,
                "Concurrently saved user script MUST NEVER be overwritten!",
            )

            # ------------------------------------------------------------------
            # 2. [Medium 1] Migration publish order & crash-safety at EVERY step boundary
            # ------------------------------------------------------------------
            # 2a. Verify exact order: current-plugin-root write -> readback verify -> meta trampolines -> settings.json
            cdir_ord = base / "cache-r6-order"
            cc_ord = base / "cc-order" / "settings.json"
            _seed_0b_install(cdir_ord, old_plug, cc_ord)
            events: list[str] = []
            real_aw = model.atomic_write_text
            real_aw_settings = cli._atomic_write_user_settings
            real_read_line = cli._read_single_abs_path_line

            def _trace_aw(path: Path, text: str, mode: int = 0o600):
                if path == cli.current_root_path(cdir_ord):
                    events.append("root_write")
                return real_aw(path, text, mode=mode)

            def _trace_aw_settings(path: Path, text: str | bytes, *, mode: int = 0o600, **kwargs):
                if cli._canonical_settings_target(path) == cli._canonical_settings_target(cc_ord):
                    events.append("settings_write")
                return real_aw_settings(path, text, mode=mode, **kwargs)

            def _trace_read_line(path: Path):
                res = real_read_line(path)
                if path == cli.current_root_path(cdir_ord) and "root_write" in events:
                    events.append("root_verify")
                return res

            def _trace_imm(path: Path, text: str, allowed_digests: frozenset[str], *, mode: int = 0o700) -> bool:
                if path == cli.trampoline_path(cdir_ord):
                    events.append("meta_line_publish")
                elif path == cli.cli_trampoline_path(cdir_ord):
                    events.append("meta_cli_publish")
                return real_ensure_imm(path, text, allowed_digests, mode=mode)

            with (
                mock.patch.object(model, "atomic_write_text", side_effect=_trace_aw),
                mock.patch.object(cli, "_atomic_write_user_settings", side_effect=_trace_aw_settings),
                mock.patch.object(cli, "_read_single_abs_path_line", side_effect=_trace_read_line),
                mock.patch.object(cli, "_ensure_immutable_cache_trampoline", side_effect=_trace_imm),
            ):
                cli.install_statusline(
                    clients=["claude"], apply=True, settings_override={"claude": cc_ord}, cache_dir=cdir_ord, install_local_bin=False
                )
            self.assertEqual(
                events,
                ["root_write", "root_verify", "meta_line_publish", "meta_cli_publish", "settings_write"],
            )

            # 2b. Crash in Step 1 (current-plugin-root write fails) -> original statusLine 100% intact & working
            cdir_c1 = base / "cache-r6-crash-step1"
            cc_c1 = base / "cc-c1" / "settings.json"
            _seed_0b_install(cdir_c1, old_plug, cc_c1)
            orig_cc_c1 = cc_c1.read_text(encoding="utf-8")

            def _fail_root_write(path: Path, text: str, mode: int = 0o600):
                if path == cli.current_root_path(cdir_c1):
                    raise OSError("ENOSPC on current-plugin-root")
                return real_aw(path, text, mode=mode)

            with mock.patch.object(model, "atomic_write_text", side_effect=_fail_root_write):
                with self.assertRaises(OSError):
                    cli.install_statusline(
                        clients=["claude"], apply=True, settings_override={"claude": cc_c1}, cache_dir=cdir_c1, install_local_bin=False
                    )
            self.assertFalse(cli.trampoline_path(cdir_c1).exists())
            self.assertEqual(cc_c1.read_text(encoding="utf-8"), orig_cc_c1)
            r_c1_orig = subprocess.run(
                shlex.split(json.loads(cc_c1.read_text(encoding="utf-8"))["statusLine"]["command"]),
                input="{}", capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp}, timeout=10,
            )
            self.assertIn("OLD_0B05F6F_PLUGIN_EXECUTED", r_c1_orig.stdout)

            # 2c. Crash in Step 2 (after meta line trampoline published, before meta cli trampoline) ->
            #     BOTH original statusLine AND newly published meta line trampoline work!
            cdir_c2 = base / "cache-r6-crash-step2"
            cc_c2 = base / "cc-c2" / "settings.json"
            _seed_0b_install(cdir_c2, old_plug, cc_c2)
            orig_cc_c2 = cc_c2.read_text(encoding="utf-8")

            def _fail_second_tramp(path: Path, text: str, allowed_digests: frozenset[str], *, mode: int = 0o700) -> bool:
                if path == cli.cli_trampoline_path(cdir_c2):
                    raise OSError("ENOSPC on second trampoline")
                return real_ensure_imm(path, text, allowed_digests, mode=mode)

            with mock.patch.object(cli, "_ensure_immutable_cache_trampoline", side_effect=_fail_second_tramp):
                with self.assertRaises(OSError):
                    cli.install_statusline(
                        clients=["claude"], apply=True, settings_override={"claude": cc_c2}, cache_dir=cdir_c2, install_local_bin=False
                    )
            self.assertEqual(cc_c2.read_text(encoding="utf-8"), orig_cc_c2)
            # Original statusLine still works!
            r_c2_orig = subprocess.run(
                shlex.split(json.loads(cc_c2.read_text(encoding="utf-8"))["statusLine"]["command"]),
                input="{}", capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp}, timeout=10,
            )
            self.assertIn("OLD_0B05F6F_PLUGIN_EXECUTED", r_c2_orig.stdout)
            # Newly created `.vagaa-hud-meta/bin/vagaa-hud-line` ALSO already works because root pointer was written first!
            r_c2_new = subprocess.run(
                [str(cli.trampoline_path(cdir_c2))],
                input="{}", capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp}, timeout=10,
            )
            self.assertEqual(r_c2_new.returncode, 0, r_c2_new.stderr)
            self.assertNotIn("OLD_0B05F6F_PLUGIN_EXECUTED", r_c2_new.stdout)

            # 2d. Crash in Step 3 (`settings.json` write fails) -> original statusLine still 100% intact & working
            cdir_c3 = base / "cache-r6-crash-step3"
            cc_c3 = base / "cc-c3" / "settings.json"
            _seed_0b_install(cdir_c3, old_plug, cc_c3)
            orig_cc_c3 = cc_c3.read_text(encoding="utf-8")

            def _fail_settings_write(path: Path, text: str | bytes, *, mode: int = 0o600, **kwargs):
                if cli._canonical_settings_target(path) == cli._canonical_settings_target(cc_c3):
                    raise OSError("EACCES on settings.json")
                return real_aw_settings(path, text, mode=mode, **kwargs)

            with mock.patch.object(cli, "_atomic_write_user_settings", side_effect=_fail_settings_write):
                with self.assertRaises(OSError):
                    cli.install_statusline(
                        clients=["claude"], apply=True, settings_override={"claude": cc_c3}, cache_dir=cdir_c3, install_local_bin=False
                    )
            self.assertEqual(cc_c3.read_text(encoding="utf-8"), orig_cc_c3)
            r_c3_orig = subprocess.run(
                shlex.split(json.loads(cc_c3.read_text(encoding="utf-8"))["statusLine"]["command"]),
                input="{}", capture_output=True, text=True, env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp}, timeout=10,
            )
            self.assertIn("OLD_0B05F6F_PLUGIN_EXECUTED", r_c3_orig.stdout)

            # ------------------------------------------------------------------
            # 3. [Medium 2] Running companion `--status`/`--stop` works even after
            #    `cache_dir/bin` is replaced with a symlink to `~/.local/bin`!
            # ------------------------------------------------------------------
            fake_home_m2 = base / "home-r6-m2"
            lbin_m2 = fake_home_m2 / ".local" / "bin"
            lbin_m2.mkdir(parents=True, mode=0o755)
            os.chmod(lbin_m2, 0o755)
            (lbin_m2 / "keep-tool").write_text("#!/bin/sh\necho keep\n", encoding="utf-8")
            (lbin_m2 / "keep-tool").chmod(0o755)
            cdir_m2 = base / "cache-r6-m2-symlink-bin"
            p_m2 = _free_port()
            env_m2 = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": str(fake_home_m2),
                "VAGAA_HUD_NO_OPEN": "1",
            }
            try:
                r_start_m2 = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m2), "web", "--demo", "--port", str(p_m2), "--no-open", "--json"],
                    capture_output=True, text=True, env=env_m2, timeout=10,
                )
                self.assertEqual(r_start_m2.returncode, 0, r_start_m2.stdout + r_start_m2.stderr)

                # Replace `cdir_m2/bin` with a symlink pointing directly to `~/.local/bin`!
                if (cdir_m2 / "bin").exists() or (cdir_m2 / "bin").is_symlink():
                    shutil.rmtree(cdir_m2 / "bin")
                (cdir_m2 / "bin").symlink_to(lbin_m2)

                # `install --apply` MUST still be hard-blocked (exit 2) without touching `~/.local/bin`!
                r_inst_m2 = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m2), "install", "--apply"],
                    capture_output=True, text=True, env=env_m2, timeout=10,
                )
                self.assertEqual(r_inst_m2.returncode, 2, r_inst_m2.stdout + r_inst_m2.stderr)
                self.assertEqual(json.loads(r_inst_m2.stdout)["error"], "cache_dir_path_overlap")
                self.assertEqual(stat.S_IMODE(os.lstat(lbin_m2).st_mode), 0o755)

                # `web --status` and `desktop --status` MUST succeed and report running=True!
                for subcmd in ("web", "desktop"):
                    r_st_m2 = subprocess.run(
                        [hud_bin, "--cache-dir", str(cdir_m2), subcmd, "--demo", "--status", "--json"],
                        capture_output=True, text=True, env=env_m2, timeout=10,
                    )
                    self.assertEqual(r_st_m2.returncode, 0, f"{subcmd} --status: {r_st_m2.stdout} {r_st_m2.stderr}")
                    st_doc = json.loads(r_st_m2.stdout)
                    self.assertTrue(st_doc["running"])
                    self.assertEqual(int(st_doc["port"]), p_m2)

                # `web --stop` MUST succeed and cleanly stop the live server!
                r_stop_m2 = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m2), "web", "--demo", "--stop", "--json"],
                    capture_output=True, text=True, env=env_m2, timeout=10,
                )
                self.assertEqual(r_stop_m2.returncode, 0, r_stop_m2.stdout + r_stop_m2.stderr)
                self.assertTrue(json.loads(r_stop_m2.stdout).get("stopped"))

                # `desktop --stop` also unblocked!
                r_dstop_m2 = subprocess.run(
                    [hud_bin, "--cache-dir", str(cdir_m2), "desktop", "--demo", "--stop", "--json"],
                    capture_output=True, text=True, env=env_m2, timeout=10,
                )
                self.assertEqual(r_dstop_m2.returncode, 0, r_dstop_m2.stdout + r_dstop_m2.stderr)

                # Root protection (`$HOME` and `~/.local/bin` as cache_dir itself) MUST STILL reject --stop/--status!
                for bad_root in (fake_home_m2, lbin_m2):
                    for flag in ("--status", "--stop"):
                        r_bad = subprocess.run(
                            [hud_bin, "--cache-dir", str(bad_root), "web", "--demo", flag, "--json"],
                            capture_output=True, text=True, env=env_m2, timeout=10,
                        )
                        self.assertEqual(r_bad.returncode, 2, f"{bad_root} {flag}: {r_bad.stdout}")
                        self.assertEqual(json.loads(r_bad.stdout)["error"], "cache_dir_path_overlap")
            finally:
                companion.stop_companion(cdir_m2, scope_override="demo")


if __name__ == "__main__":
    unittest.main()
