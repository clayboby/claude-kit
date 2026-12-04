"""Comprehensive offline unit & integration tests for vagaa-media CLI + Desktop HUD."""
from __future__ import annotations

import http.server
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
        # Malformed job row with NaN progress never breaks sibling rows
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
            # Child shot job already owned by sb-04 must NOT double count
            model.project_job_row({"job_id": "shot-2", "service": "shot", "status": "running", "progress": 0.4}),
            # Terminal job followed by stale running poll must keep terminal completed
            model.project_job_row({"job_id": "vid-7", "service": "video", "status": "completed", "progress": 1.0, "updated_at": 200}),
            model.project_job_row({"job_id": "vid-7", "service": "video", "status": "running", "progress": 0.9, "updated_at": 210}),
        ]
        snap = model.build_snapshot([r for r in rows if r is not None], now=1000)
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
            # Narrow width degrades gracefully
            narrow = render.render_statusline(snap, mode=mode, auto_reveal=True, max_cols=36, color=True)
            self.assertLessEqual(render.display_width(narrow), 36)

        self.assertEqual(render.render_statusline(snap, mode="off", auto_reveal=True), "")

        idle_snap = model.build_snapshot(
            [model.project_job_row({"job_id": "img-1", "service": "image", "status": "completed", "progress": 1.0})],
            now=2000,
        )
        # Auto-Reveal ON hides completed-only idle state; Auto-Reveal OFF keeps it visible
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
        # Verified Sema 1.0.174 desktop surface table omits ToolProgress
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
            render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir, mode_cfg=cfg)

            # Check 0700 dir & 0600 files
            self.assertEqual(stat.S_IMODE(os.lstat(cdir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(cdir / "hud-snapshot.json").st_mode), 0o600)

            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "VAGAA_HUD_CACHE_DIR": str(cdir)}

            # Warm-up + median latency check across 5 runs (guards against 1st-exec macOS provenance jitter)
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

            # Composition with existing user statusLine
            env_wrap = dict(env, VAGAA_HUD_WRAP_CMD="printf 'user-branch'")
            res_wrap = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env_wrap, timeout=5)
            self.assertEqual(res_wrap.returncode, 0)
            self.assertIn("user-branch │ ", res_wrap.stdout)
            self.assertIn("SB04", res_wrap.stdout)

            # Stale (25s old) switches to stale line
            old_t = time.time() - 25
            os.utime(cdir / "statusline-ribbon.ansi", (old_t, old_t))
            res_stale = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertIn("上次状态", res_stale.stdout)

            # Expired (90s old) outputs empty
            exp_t = time.time() - 90
            os.utime(cdir / "statusline-ribbon.ansi", (exp_t, exp_t))
            res_exp = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(res_exp.stdout.strip(), "")

            # Off mode outputs empty even when fresh
            model.save_mode(mode="off", cache_dir=cdir)
            now_t = time.time()
            os.utime(cdir / "statusline-ribbon.ansi", (now_t, now_t))
            res_off = subprocess.run([line_script], input="{}", text=True, capture_output=True, env=env, timeout=5)
            self.assertEqual(res_off.stdout.strip(), "")

            # Symlink cache dir is refused cleanly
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
                # Verify secret NEVER appeared in any file inside cache dir
                for fp in cdir.rglob("*"):
                    if fp.is_file():
                        self.assertNotIn(secret, fp.read_text(encoding="utf-8", errors="replace"))
        finally:
            srv.shutdown()
            srv.server_close()

    def test_hud_wake_posttooluse_ingests_silently(self):
        wake = str(PLUGIN_ROOT / "scripts" / "hud-wake.sh")
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="mini", cache_dir=cdir)
            payload = {
                "tool_name": "mcp__plugin_vagaa-media_media__video_submit",
                "tool_response": {
                    "structuredContent": {
                        "job_id": "vid-hook-88",
                        "service": "video",
                        "preset": "i2v-5s",
                        "status": "running",
                        "progress": 0.25,
                        "eta_s": 60,
                    }
                },
            }
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "HOME": tmp,
                "VAGAA_HUD_CACHE_DIR": str(cdir),
            }
            res = subprocess.run(["/bin/bash", wake], input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=10)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "")
            snap = model.load_snapshot(cdir)
            self.assertIsNotNone(snap)
            self.assertEqual(snap["items"][0]["id"], "vid-hook-88")

    def test_companion_server_csrf_and_html_js_syntax(self):
        # Validate inline JS syntax via node --check if node is present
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
            render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir)
            srv, tok = companion.create_server(cache_dir=cdir, port=0)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                # Anonymous GET /, /api/state, /events MUST be rejected (401)
                for ep in ("/", "/api/state", "/events"):
                    with self.assertRaises(urllib.error.HTTPError) as ctx_anon:
                        urllib.request.urlopen(f"http://127.0.0.1:{port}{ep}", timeout=3)
                    self.assertEqual(ctx_anon.exception.code, 401, ep)
                    ctx_anon.exception.close()

                # Single-use POST /launch exchanges launch_token -> HUD HTML with port-isolated JS session token & ZERO Cookies
                launch_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/launch",
                    data=f"token={tok}".encode("utf-8"),
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                    method="POST",
                )
                with urllib.request.urlopen(launch_req, timeout=3) as r_html:
                    self.assertEqual(r_html.status, 200)
                    self.assertIsNone(r_html.headers.get("Set-Cookie"))
                    self.assertEqual(r_html.headers.get("X-Frame-Options"), "DENY")
                    self.assertIn("frame-ancestors 'none'", r_html.headers.get("Content-Security-Policy") or "")
                    html_body = r_html.read().decode("utf-8")
                m_tok = re.search(r'const HUD_TOKEN = "([^"]+)";', html_body)
                self.assertIsNotNone(m_tok)
                sess_tok = m_tok.group(1)
                self.assertNotEqual(sess_tok, tok)

                # Reusing the one-time launch token MUST fail (401)
                with self.assertRaises(urllib.error.HTTPError) as ctx_reuse:
                    urllib.request.urlopen(launch_req, timeout=3)
                self.assertEqual(ctx_reuse.exception.code, 401)
                ctx_reuse.exception.close()

                # With X-HUD-Token session header, /api/state succeeds
                req_state = urllib.request.Request(f"http://127.0.0.1:{port}/api/state", headers={"X-HUD-Token": sess_tok})
                with urllib.request.urlopen(req_state, timeout=3) as r:
                    self.assertEqual(r.status, 200)
                    st = json.loads(r.read().decode("utf-8"))
                    self.assertEqual(st["mode_cfg"]["mode"], "mini")
                    self.assertEqual(st["snapshot"]["counts"]["running"], 2)

                # Missing session token -> 403
                bad_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/mode",
                    data=b'{"mode":"drawer"}',
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(bad_req, timeout=3)
                self.assertEqual(ctx.exception.code, 403)
                ctx.exception.close()

                # Wrong port Origin -> 403 even with valid session token
                wrong_origin = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/mode",
                    data=b'{"mode":"drawer"}',
                    headers={
                        "Content-Type": "application/json",
                        "X-HUD-Token": sess_tok,
                        "Origin": f"http://127.0.0.1:{port + 1}",
                    },
                    method="POST",
                )
                with self.assertRaises(urllib.error.HTTPError) as ctx2:
                    urllib.request.urlopen(wrong_origin, timeout=3)
                self.assertEqual(ctx2.exception.code, 403)
                ctx2.exception.close()

                # Valid session token + exact Origin -> 200 and persists mode
                good_req = urllib.request.Request(
                    f"http://127.0.0.1:{port}/api/mode",
                    data=b'{"mode":"drawer","theme":"light"}',
                    headers={
                        "Content-Type": "application/json",
                        "X-HUD-Token": sess_tok,
                        "Origin": f"http://127.0.0.1:{port}",
                    },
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

    def test_install_uninstall_idempotent_and_preserves_extra_fields(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            cc_cfg = Path(tmp) / "claude-settings.json"
            sema_cfg = Path(tmp) / "sema-settings.json"
            orig_cc_sl = {"type": "command", "command": "my-prompt-status", "padding": 3}
            cc_cfg.write_text(json.dumps({"statusLine": orig_cc_sl, "keep": 1}), encoding="utf-8")
            sema_cfg.write_text(json.dumps({"keep": 2}), encoding="utf-8")

            # Dry-run makes zero changes
            rep_dry = cli.install_statusline(
                clients=["claude", "sema"], apply=False, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertFalse(rep_dry[0]["applied"])
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], orig_cc_sl)

            # First apply wraps existing CC statusLine and preserves padding=3
            cli.install_statusline(
                clients=["claude", "sema"], apply=True, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertTrue((Path(tmp) / "claude-settings.json.vagaa-hud.bak").exists())
            cc_after1 = json.loads(cc_cfg.read_text())
            self.assertIn("VAGAA_HUD_WRAP_CMD=my-prompt-status", cc_after1["statusLine"]["command"])
            self.assertEqual(cc_after1["statusLine"]["padding"], 3)

            # Repeated install MUST keep VAGAA_HUD_WRAP_CMD intact (never drop original command)
            cli.install_statusline(
                clients=["claude", "sema"], apply=True, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            cc_after2 = json.loads(cc_cfg.read_text())
            self.assertIn("VAGAA_HUD_WRAP_CMD=my-prompt-status", cc_after2["statusLine"]["command"])
            self.assertEqual(cc_after2["statusLine"]["padding"], 3)

            # Uninstall restores exact original CC statusLine object (including padding=3) and removes Sema statusLine
            cli.uninstall_statusline(
                clients=["claude", "sema"], apply=True, settings_override={"claude": cc_cfg, "sema": sema_cfg}, cache_dir=cdir
            )
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], orig_cc_sl)
            self.assertNotIn("statusLine", json.loads(sema_cfg.read_text()))

            # User manually swaps to a new statusLine, then reinstalls + uninstalls -> MUST restore the new object
            replaced_sl = {"type": "command", "command": "newer-custom-bar", "padding": 5}
            cc_cfg.write_text(json.dumps({"statusLine": replaced_sl, "keep": 1}), encoding="utf-8")
            cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertIn("VAGAA_HUD_WRAP_CMD=newer-custom-bar", json.loads(cc_cfg.read_text())["statusLine"]["command"])
            cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], replaced_sl)

            # User's own command mentioning substring `vagaa-hud-line` MUST NOT be deleted by uninstall!
            user_sub = {"type": "command", "command": "my-status --note vagaa-hud-line"}
            cc_cfg.write_text(json.dumps({"statusLine": user_sub, "keep": 1}), encoding="utf-8")
            rep_un = cli.uninstall_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_cfg}, cache_dir=cdir)
            self.assertEqual(rep_un[0]["status"], "unchanged")
            self.assertEqual(json.loads(cc_cfg.read_text())["statusLine"], user_sub)

    def test_r2_redacted_clears_details_epoch_fencing_no_redirect_and_isolated_python(self):
        # 1. Redacted update (even non-terminal!) MUST wipe prior completed job details
        rows = [
            model.project_job_row(
                {"job_id": "vid-priv-1", "service": "video", "preset": "secret-p", "node": "gpu1", "status": "completed", "asset_id": "as-123456", "updated_at": 100}
            ),
            model.project_job_row(
                {"job_id": "vid-priv-1", "service": "video", "status": "running", "redacted": True, "updated_at": 105}
            ),
        ]
        snap = model.build_snapshot([r for r in rows if r is not None], now=200)
        it = snap["items"][0]
        self.assertTrue(it["redacted"])
        self.assertEqual(it["preset"], "")
        self.assertEqual(it["node"], "")
        self.assertEqual(it["asset_id"], "")

        # 2. Stale epoch from slow poll is rejected cleanly without overwriting newer account
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="mini", cache_dir=cdir)
            with model.publish_lock(cdir):
                ep_a = model.claim_active_scope("scope-a", cache_dir=cdir)
            with model.publish_lock(cdir):
                ep_b = model.claim_active_scope("scope-b", cache_dir=cdir)
            self.assertGreater(ep_b, ep_a)
            syncd._publish_merged(
                [model.project_job_row({"job_id": "vid-b", "status": "running", "progress": 0.4})],
                cache_dir=cdir,
                source="poll",
                scope="scope-b",
                expected_epoch=ep_b,
            )
            with self.assertRaises(syncd.StaleEpochError):
                syncd._publish_merged(
                    [model.project_job_row({"job_id": "vid-a", "status": "running", "progress": 0.9})],
                    cache_dir=cdir,
                    source="poll",
                    scope="scope-a",
                    expected_epoch=ep_a,
                )
            self.assertEqual([x["id"] for x in model.load_snapshot(cdir)["items"]], ["vid-b"])

            # 3. Malicious hud.py in untrusted CWD MUST NOT execute under hud-wake.sh (python3 -I)
            evil_dir = Path(tmp) / "untrusted-cwd"
            evil_dir.mkdir()
            marker = evil_dir / "pwned.txt"
            (evil_dir / "hud.py").write_text(f"open({str(marker)!r}, 'w').write('bad')\n", encoding="utf-8")
            wake = str(PLUGIN_ROOT / "scripts" / "hud-wake.sh")
            env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": tmp, "VAGAA_HUD_CACHE_DIR": str(cdir)}
            payload = {"tool_name": "mcp__media__video_fetch", "tool_response": {"job_id": "vid-safe", "status": "completed"}}
            r_wake = subprocess.run(["/bin/bash", wake], input=json.dumps(payload), text=True, capture_output=True, cwd=str(evil_dir), env=env, timeout=10)
            self.assertEqual(r_wake.returncode, 0, r_wake.stderr)
            self.assertFalse(marker.exists(), "untrusted CWD hud.py was imported!")

        # 4. StreamableMcpClient refuses 302 redirects (never forwards Bearer to redirect target)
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

        srv = http.server.HTTPServer(("127.0.0.1", 0), RedirHandler)
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            cli_mcp = syncd.StreamableMcpClient(f"http://127.0.0.1:{srv.server_address[1]}/mcp", "tok-no-redirect")
            self.assertFalse(cli_mcp.ensure_initialized())
            self.assertEqual(redir_hits, [])
        finally:
            srv.shutdown()
            srv.server_close()

        # 5. PreToolUse matcher covers submit/run/wait tools while PostToolUse stays 1 group
        hooks = json.loads((PLUGIN_ROOT / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]
        self.assertEqual(len(hooks["PostToolUse"]), 1)
        pre_pat = re.compile(hooks["PreToolUse"][0]["matcher"])
        for t in ("video_submit", "image_submit", "storyboard_run", "job_wait", "jobs_list"):
            self.assertIsNotNone(pre_pat.search("mcp__plugin_vagaa-media_media__" + t), t)

    def test_scope_isolation_clears_previous_account_rows_and_permanent_403_stops(self):
        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp) / "cache"
            model.save_mode(mode="mini", cache_dir=cdir)
            scope_a = model.compute_scope_id("https://gw-a.example.com/mcp", "tok-a")
            scope_b = model.compute_scope_id("https://gw-b.example.com/mcp", "tok-b")
            self.assertNotEqual(scope_a, scope_b)

            # Event from scope A writes vid-a (establishes active scope A)
            syncd.ingest_tool_event(
                {"tool_name": "mcp__media__video_submit", "tool_response": {"job_id": "vid-a", "status": "running", "progress": 0.2}},
                cache_dir=cdir,
                scope=scope_a,
            )
            self.assertEqual([it["id"] for it in model.load_snapshot(cdir)["items"]], ["vid-a"])

            # Late/different-scope or empty-scope PostToolUse event MUST NOT hijack or mix into active scope A!
            res_other = syncd.ingest_tool_event(
                {"tool_name": "mcp__media__video_submit", "tool_response": {"job_id": "vid-b", "status": "running", "progress": 0.3}},
                cache_dir=cdir,
                scope=scope_b,
            )
            self.assertIsNone(res_other)
            res_empty = syncd.ingest_tool_event(
                {"tool_name": "mcp__media__video_submit", "tool_response": {"job_id": "vid-anon", "status": "running", "progress": 0.3}},
                cache_dir=cdir,
                scope="",
            )
            self.assertIsNone(res_empty)
            self.assertEqual([it["id"] for it in model.load_snapshot(cdir)["items"]], ["vid-a"])

            # Explicit scope claim (e.g. run_syncd switching to scope B) clears scope A cleanly
            with model.publish_lock(cdir):
                ep_b = model.claim_active_scope(scope_b, cache_dir=cdir)
                syncd._unlink_artifacts_unlocked(cdir)
            syncd._publish_merged(
                [model.project_job_row({"job_id": "vid-b", "status": "running", "progress": 0.3})],
                cache_dir=cdir,
                source="poll",
                scope=scope_b,
                expected_epoch=ep_b,
            )
            snap_b = model.load_snapshot(cdir)
            self.assertEqual([it["id"] for it in snap_b["items"]], ["vid-b"])
            self.assertEqual(snap_b["scope"], scope_b)

            # Structural guarantee: syncd.py AST contains ZERO os.kill calls (no stale-PID signal hazard)
            import ast
            tree = ast.parse((PLUGIN_ROOT / "hud" / "syncd.py").read_text(encoding="utf-8"))
            kill_calls = [
                n for n in ast.walk(tree)
                if isinstance(n, ast.Attribute) and n.attr == "kill"
            ]
            self.assertEqual(kill_calls, [])
            self.assertGreater(syncd.bump_wake_seq(cdir), 0)

            # Permanent 403 exits run_syncd immediately without looping
            class DenyHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    self.send_response(403)
                    self.end_headers()

            srv = http.server.HTTPServer(("127.0.0.1", 0), DenyHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                t0 = time.monotonic()
                rc = syncd.run_syncd(url=f"http://127.0.0.1:{port}/mcp", token="tok-denied", cache_dir=cdir, once=False)
                self.assertEqual(rc, 1)
                self.assertLess(time.monotonic() - t0, 3.0)
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
