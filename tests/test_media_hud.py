"""Comprehensive offline unit & integration tests for vagaa-media CLI + Desktop HUD."""
from __future__ import annotations

import ast
import contextlib
import http.server
import io
import json
import os
from pathlib import Path
import re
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

from hud import cli, companion, model, render, syncd  # noqa: E402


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

            old_t = time.time() - 25
            os.utime(sdir / "statusline-ribbon.ansi", (old_t, old_t))
            res_stale = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("上次状态", res_stale.stdout)

            exp_t = time.time() - 90
            os.utime(sdir / "statusline-ribbon.ansi", (exp_t, exp_t))
            res_exp = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(res_exp.stdout.strip(), "")

            model.save_mode(mode="off", cache_dir=cdir)
            now_t = time.time()
            os.utime(sdir / "statusline-ribbon.ansi", (now_t, now_t))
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
            active_snap = model.build_snapshot(
                [model.project_job_row({"job_id": "img-9a2f", "service": "image", "preset": "qi21-edit", "status": "running", "progress": 0.45, "eta_s": 18, "node": "PRO6000"})],
                scope=sc,
            )
            render.write_rendered_artifacts(active_snap, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            r_live = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("改图", r_live.stdout)
            self.assertIn("45%", r_live.stdout)

            t_stale = time.time() - 30
            os.utime(sdir / "statusline-ribbon.ansi", (t_stale, t_stale))
            r_stale = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("上次状态", r_stale.stdout)

            t_dead = time.time() - 120
            os.utime(sdir / "statusline-ribbon.ansi", (t_dead, t_dead))
            r_dead = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("media 就绪", r_dead.stdout)
            self.assertNotIn("45%", r_dead.stdout)

            # 2. Sticky completion stays visible for 300s (e.g. age=120s), then returns to idle at age=360s
            done_snap = model.build_snapshot(
                [model.project_job_row({"job_id": "img-9a2f", "service": "image", "preset": "qi21-edit", "status": "completed", "progress": 1.0, "asset_id": "as-9f31c8a2"})],
                scope=sc,
            )
            render.write_rendered_artifacts(done_snap, cache_dir=cdir, scope=sc, mode_cfg=cfg)
            t_120 = time.time() - 120
            os.utime(sdir / "statusline-ribbon.ansi", (t_120, t_120))
            r_sticky = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("as-9f31c8a2", r_sticky.stdout)

            t_360 = time.time() - 360
            os.utime(sdir / "statusline-ribbon.ansi", (t_360, t_360))
            r_idle_after = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("media 就绪", r_idle_after.stdout)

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

            # 4. Explicit health states render visibly instead of disappearing
            for h_state, needle in (
                (model.HEALTH_NO_CREDENTIALS, "未配凭据"),
                (model.HEALTH_AUTH_FAILED, "鉴权失败"),
                (model.HEALTH_FORBIDDEN, "权限不足"),
                (model.HEALTH_OFFLINE, "网关离线"),
            ):
                syncd.publish_health_state(cache_dir=cdir, scope=sc, health=h_state)
                r_h = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
                self.assertIn(needle, r_h.stdout, h_state)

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


if __name__ == "__main__":
    unittest.main()
