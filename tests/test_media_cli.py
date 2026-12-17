"""Comprehensive offline unit & integration tests for creds.py, vagaa-upload, vagaa-fetch, and vagaa-diff."""
from __future__ import annotations

import hashlib
import http.server
import io
import json
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from urllib.parse import unquote, urlsplit
import zlib

ROOT = Path(__file__).resolve().parents[1]
PLUGIN_ROOT = ROOT / "plugins" / "vagaa-media"
sys.path.insert(0, str(PLUGIN_ROOT))

from hud import creds, media_cli, model  # noqa: E402


def _make_png(width: int, height: int, rgb_fill: tuple[int, int, int]) -> bytes:
    """Create a minimal valid 8-bit RGB PNG using stdlib only."""
    def _chunk(ctype: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(ctype + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + ctype + payload + struct.pack(">I", crc)

    row = bytes([0]) + bytes(rgb_fill) * width
    raw = row * height
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=6))
        + _chunk(b"IEND", b"")
    )


def _make_minimal_jpeg(width: int = 16, height: int = 12, *, truncated: bool = False) -> bytes:
    """Create a minimal JPEG stream with valid SOI, SOF0 dims, and optional EOI."""
    sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, height, width, 1) + b"\x01\x11\x00"
    body = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + sof0 + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00"
    return body if truncated else body + b"\xff\xd9"


class CredsTests(unittest.TestCase):
    def test_url_normalization_preserves_reverse_proxy_prefix_and_rejects_unsafe(self):
        self.assertEqual(
            creds.normalize_gateway_base_url("https://media.example.com/mcp"),
            "https://media.example.com",
        )
        self.assertEqual(
            creds.normalize_gateway_base_url("https://media.example.com/team/sub/mcp"),
            "https://media.example.com/team/sub",
        )
        self.assertEqual(
            creds.normalize_gateway_base_url("https://media.example.com:8443/team/mcp-compact/"),
            "https://media.example.com:8443/team",
        )
        self.assertEqual(
            creds.build_gateway_url("https://media.example.com/team/mcp", "/v1/assets/upload"),
            "https://media.example.com/team/v1/assets/upload",
        )
        self.assertEqual(
            creds.build_gateway_url("https://media.example.com/team/mcp-compact", "/assets/as-123456"),
            "https://media.example.com/team/assets/as-123456",
        )
        for bad in (
            "",
            "ftp://media.example.com/mcp",
            "https://user:pass@media.example.com/mcp",
            "https://media.example.com/mcp?tok=1",
            "https://media.example.com/mcp#frag",
            "https://media.example.com/mcp\nX-Inject: 1",
            "https://media.example.com:0/mcp",
        ):
            with self.subTest(bad_url=bad):
                with self.assertRaises(creds.CredentialError):
                    creds.normalize_gateway_base_url(bad)

    def test_credential_resolution_priority_env_scrub_and_strict_0600_enforcement(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg_dir = Path(tmp) / "cfg"
            saved = creds.save_credentials_to_keychain(
                "https://gw.example.com/prefix/mcp",
                "tok-file-0600",
                config_dir=cfg_dir,
                use_keychain=False,
            )
            self.assertTrue(saved["ok"])
            self.assertEqual(saved["backend"], "file-0600")
            self.assertEqual(stat.S_IMODE(os.lstat(cfg_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(cfg_dir / "token").st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.lstat(cfg_dir / "endpoint.json").st_mode), 0o600)
            # endpoint.json MUST NOT contain plaintext token
            self.assertNotIn("tok-file-0600", (cfg_dir / "endpoint.json").read_text(encoding="utf-8"))

            # Priority 3: file-0600 + endpoint.json
            u3, t3, s3 = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
            self.assertEqual((u3, t3, s3), ("https://gw.example.com/prefix/mcp", "tok-file-0600", "file-0600"))

            # Priority 2: host env overrides file AND immediately scrubs os.environ!
            os.environ["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL"] = "https://env.example.com/mcp"
            os.environ["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN"] = "tok-from-env"
            try:
                u2, t2, s2 = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
                self.assertEqual((u2, t2, s2), ("https://env.example.com/mcp", "tok-from-env", "env:claude"))
                self.assertNotIn("CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL", os.environ)
                self.assertNotIn("CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN", os.environ)
            finally:
                creds.scrub_plugin_option_env()

            # Priority 1: --credentials-stdin overrides both env & file
            os.environ["SEMA_PLUGIN_OPTION_MEDIA_MCP_URL"] = "https://env.example.com/mcp"
            os.environ["SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN"] = "tok-from-env"
            try:
                stream = io.StringIO(json.dumps({"url": "https://stdin.example.com/mcp", "token": "tok-from-stdin"}))
                u1, t1, s1 = creds.resolve_credentials(
                    credentials_stdin=True,
                    stdin_stream=stream,
                    config_dir=cfg_dir,
                    allow_keychain=False,
                    allow_host_settings=False,
                )
                self.assertEqual((u1, t1, s1), ("https://stdin.example.com/mcp", "tok-from-stdin", "stdin"))
                self.assertNotIn("SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN", os.environ)
            finally:
                creds.scrub_plugin_option_env()

            # Strict 0600 check: chmod 0644 token file MUST be refused!
            os.chmod(cfg_dir / "token", 0o644)
            u_bad, t_bad, _ = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
            self.assertEqual((u_bad, t_bad), ("", ""))

            # Symlink token file MUST be refused via O_NOFOLLOW!
            real_tok = Path(tmp) / "outside-tok"
            real_tok.write_text("tok-symlink-secret\n", encoding="utf-8")
            real_tok.chmod(0o600)
            (cfg_dir / "token").unlink()
            (cfg_dir / "token").symlink_to(real_tok)
            u_sym, t_sym, _ = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
            self.assertEqual((u_sym, t_sym), ("", ""))


class MediaCliTests(unittest.TestCase):
    def test_upload_local_preflight_rejects_corrupt_streams_and_token_argv(self):
        upload_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-upload")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            # 1. --token argv MUST be rejected by argparse (exit 2)
            good_png = base / "good.png"
            good_png.write_bytes(_make_png(8, 8, (10, 20, 30)))
            r_tok = subprocess.run([upload_bin, str(good_png), "--token", "secret"], capture_output=True, text=True, timeout=5)
            self.assertEqual(r_tok.returncode, 2)

            # 2. 0-byte file
            empty = base / "empty.png"
            empty.write_bytes(b"")
            r_empty = subprocess.run([upload_bin, str(empty)], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(r_empty.returncode, 0)
            self.assertEqual(json.loads(r_empty.stdout)["error_code"], "empty_file")

            # 3. HTML disguised as image
            html_img = base / "fake.jpg"
            html_img.write_text("<!DOCTYPE html><html><body>502 Bad Gateway</body></html>", encoding="utf-8")
            r_html = subprocess.run([upload_bin, str(html_img)], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(r_html.returncode, 0)
            self.assertEqual(json.loads(r_html.stdout)["error_code"], "html_disguised_as_media")

            # 4. Truncated PNG missing IEND
            trunc_png = base / "trunc.png"
            trunc_png.write_bytes(_make_png(8, 8, (10, 20, 30))[:-12])
            r_tpng = subprocess.run([upload_bin, str(trunc_png)], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(r_tpng.returncode, 0)
            self.assertEqual(json.loads(r_tpng.stdout)["error_code"], "truncated_png")

            # 5. Truncated JPEG missing FF D9
            trunc_jpg = base / "trunc.jpg"
            trunc_jpg.write_bytes(_make_minimal_jpeg(16, 12, truncated=True))
            r_tjpg = subprocess.run([upload_bin, str(trunc_jpg)], capture_output=True, text=True, timeout=5)
            self.assertNotEqual(r_tjpg.returncode, 0)
            self.assertEqual(json.loads(r_tjpg.stdout)["error_code"], "truncated_jpeg")

    def test_upload_streams_prefix_cjk_filename_idempotency_hud_receipt_and_refuses_3xx(self):
        captured: list[dict] = []
        redirect_leaks: list[str] = []
        secret = "tok-upload-never-print-987654"

        class UploadHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                if self.path.startswith("/redir/"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/steal")
                    self.end_headers()
                    return
                if self.path == "/steal":
                    redirect_leaks.append(self.headers.get("Authorization") or "")
                    self.send_response(200)
                    self.end_headers()
                    return
                cl = int(self.headers.get("Content-Length") or "0")
                raw = self.rfile.read(cl)
                sha = hashlib.sha256(raw).hexdigest()
                captured.append(
                    {
                        "path": self.path,
                        "auth": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "content_length": cl,
                        "idem": self.headers.get("Idempotency-Key"),
                        "x_media_sha": self.headers.get("X-Media-SHA256"),
                        "x_content_sha": self.headers.get("X-Content-SHA256"),
                        "x_media_fn": self.headers.get("X-Media-Filename"),
                        "x_fn": self.headers.get("X-Filename"),
                        "x_media_priv": self.headers.get("X-Media-Private"),
                        "x_priv": self.headers.get("X-Private"),
                        "x_media_note": self.headers.get("X-Media-Note"),
                        "x_media_tags": self.headers.get("X-Media-Tags"),
                        "sha": sha,
                    }
                )
                resp_doc = {
                    "asset_id": "as-upload998877",
                    "mime": "image/png",
                    "width": 32,
                    "height": 24,
                    "size_bytes": len(raw),
                    "sha256": sha,
                    "deduplicated": len(captured) > 1,
                    "filename": unquote(self.headers.get("X-Media-Filename") or ""),
                }
                body = json.dumps(resp_doc, ensure_ascii=False).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        srv = http.server.HTTPServer(("127.0.0.1", 0), UploadHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                cdir = base / "hud-cache"
                cfg_dir = base / "cfg"
                png_path = base / "春季海报_终版 v2.png"
                png_bytes = _make_png(32, 24, (120, 40, 200))
                png_path.write_bytes(png_bytes)
                expected_sha = hashlib.sha256(png_bytes).hexdigest()

                upload_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-upload")
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1",
                    "VAGAA_MEDIA_DISABLE_HOST_SETTINGS": "1",
                }
                gw_url = f"http://127.0.0.1:{port}/team/sub/mcp"
                stdin_creds = json.dumps({"url": gw_url, "token": secret})

                # 1. Valid upload with CJK filename, private, note, tags under reverse-proxy prefix
                r1 = subprocess.run(
                    [
                        upload_bin,
                        str(png_path),
                        "--private",
                        "--note",
                        "海报原图",
                        "--tags",
                        "poster,v2",
                        "--credentials-stdin",
                        "--cache-dir",
                        str(cdir),
                        "--config-dir",
                        str(cfg_dir),
                    ],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
                self.assertNotIn(secret, r1.stdout)
                self.assertNotIn(secret, r1.stderr)
                lines = r1.stdout.strip().splitlines()
                self.assertEqual(len(lines), 1)
                out1 = json.loads(lines[0])
                self.assertTrue(out1["ok"])
                self.assertEqual(out1["asset_id"], "as-upload998877")
                self.assertEqual(out1["width"], 32)
                self.assertEqual(out1["height"], 24)
                self.assertEqual(out1["sha256"], expected_sha)
                self.assertEqual(out1["filename"], "春季海报_终版 v2.png")

                self.assertEqual(len(captured), 1)
                rec = captured[0]
                self.assertTrue(rec["path"].startswith("/team/sub/v1/assets/upload?filename="))
                self.assertEqual(rec["auth"], f"Bearer {secret}")
                self.assertEqual(rec["content_type"], "application/octet-stream")
                self.assertEqual(rec["content_length"], len(png_bytes))
                self.assertEqual(rec["idem"], f"vagaa-sha256-{expected_sha[:40]}-p1")
                self.assertEqual(rec["x_media_sha"], expected_sha)
                self.assertEqual(rec["x_content_sha"], expected_sha)
                self.assertEqual(unquote(rec["x_media_fn"]), "春季海报_终版 v2.png")
                self.assertEqual(rec["x_media_fn"], rec["x_fn"])
                self.assertEqual(rec["x_media_priv"], "true")
                self.assertEqual(rec["x_priv"], "true")
                self.assertEqual(unquote(rec["x_media_note"]), "海报原图")
                self.assertEqual(unquote(rec["x_media_tags"]), "poster,v2")

                # HUD received zero-secret upload receipt and bumped wake.seq
                scope = model.compute_scope_id(gw_url, secret)
                snap = model.load_snapshot(cdir, scope=scope)
                self.assertIsNotNone(snap)
                self.assertEqual(snap["receipt"]["asset_id"], "as-upload998877")
                self.assertTrue(snap["receipt"]["private"])
                for fp in cdir.rglob("*"):
                    if fp.is_file():
                        self.assertNotIn(secret, fp.read_text(encoding="utf-8", errors="replace"))

                # 2. --id-only outputs bare asset_id with deterministic Idempotency-Key
                r2 = subprocess.run(
                    [upload_bin, str(png_path), "--private", "--id-only", "--credentials-stdin", "--cache-dir", str(cdir)],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(r2.returncode, 0, r2.stderr)
                self.assertEqual(r2.stdout.strip(), "as-upload998877")
                self.assertEqual(captured[1]["idem"], captured[0]["idem"])

                # 3. 302 redirect is refused without forwarding Authorization!
                r_redir = subprocess.run(
                    [upload_bin, str(png_path), "--credentials-stdin", "--cache-dir", str(cdir)],
                    input=json.dumps({"url": f"http://127.0.0.1:{port}/redir/mcp", "token": secret}),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(r_redir.returncode, 0)
                self.assertEqual(json.loads(r_redir.stdout)["error_code"], "redirect_refused")
                self.assertEqual(redirect_leaks, [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_fetch_by_asset_id_and_job_id_sha256_verify_and_no_redirect(self):
        payload_bytes = _make_png(20, 10, (50, 180, 90))
        payload_sha = hashlib.sha256(payload_bytes).hexdigest()
        secret = "tok-fetch-secret-112233"
        redirect_leaks: list[str] = []

        class FetchHandler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                return

            def do_POST(self):
                n = int(self.headers.get("Content-Length") or "0")
                req = json.loads(self.rfile.read(n).decode("utf-8"))
                m = req.get("method")
                if m == "initialize":
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                    self.send_response(200)
                    self.send_header("Mcp-Session-Id", "sess-fetch")
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                elif m == "notifications/initialized":
                    self.send_response(202)
                    self.end_headers()
                elif m == "tools/call":
                    body = json.dumps(
                        {"jsonrpc": "2.0", "id": req["id"], "result": {"structuredContent": {"job_id": "img-job-42", "status": "completed", "asset_id": "as-fromjob42"}}}
                    ).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def do_GET(self):
                if self.path.startswith("/redir/"):
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/steal")
                    self.end_headers()
                    return
                if self.path == "/steal":
                    redirect_leaks.append(self.headers.get("Authorization") or "")
                    self.send_response(200)
                    self.end_headers()
                    return
                if self.path == "/team/assets/as-badsha01":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("X-Media-SHA256", "0" * 64)
                    self.send_header("Content-Length", str(len(payload_bytes)))
                    self.end_headers()
                    self.wfile.write(payload_bytes)
                    return
                if self.path in ("/team/assets/as-direct01", "/team/assets/as-fromjob42"):
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("X-Media-SHA256", payload_sha)
                    self.send_header("Content-Length", str(len(payload_bytes)))
                    self.end_headers()
                    self.wfile.write(payload_bytes)
                    return
                self.send_response(404)
                self.end_headers()

        srv = http.server.HTTPServer(("127.0.0.1", 0), FetchHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                base = Path(tmp)
                fetch_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-fetch")
                env = {
                    "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                    "HOME": tmp,
                    "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1",
                    "VAGAA_MEDIA_DISABLE_HOST_SETTINGS": "1",
                }
                stdin_creds = json.dumps({"url": f"http://127.0.0.1:{port}/team/mcp", "token": secret})

                # 1. Rejects --token argv
                r_tok = subprocess.run([fetch_bin, "as-direct01", "--token", "x"], capture_output=True, text=True, timeout=5)
                self.assertEqual(r_tok.returncode, 2)

                # 2. Fetch by asset_id
                out1 = base / "direct.png"
                r1 = subprocess.run([fetch_bin, "as-direct01", "--out", str(out1), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                self.assertEqual(r1.returncode, 0, r1.stderr + r1.stdout)
                self.assertNotIn(secret, r1.stdout)
                j1 = json.loads(r1.stdout)
                self.assertTrue(j1["ok"])
                self.assertEqual(j1["sha256"], payload_sha)
                self.assertEqual(out1.read_bytes(), payload_bytes)

                # 3. Fetch by job_id resolves asset_id via MCP
                out2 = base / "from_job.png"
                r2 = subprocess.run([fetch_bin, "img-job-42", "--out", str(out2), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                self.assertEqual(r2.returncode, 0, r2.stderr + r2.stdout)
                j2 = json.loads(r2.stdout)
                self.assertTrue(j2["ok"])
                self.assertEqual(j2["asset_id"], "as-fromjob42")
                self.assertEqual(out2.read_bytes(), payload_bytes)

                # 4. SHA-256 mismatch fails and does NOT leave partial file
                out_bad = base / "badsha.png"
                r_bad = subprocess.run([fetch_bin, "as-badsha01", "--out", str(out_bad), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                self.assertNotEqual(r_bad.returncode, 0)
                self.assertEqual(json.loads(r_bad.stdout)["error_code"], "sha256_mismatch")
                self.assertFalse(out_bad.exists())

                # 5. 302 redirect refused without forwarding Authorization
                r_redir = subprocess.run(
                    [fetch_bin, "as-direct01", "--out", str(base / "r.png"), "--credentials-stdin"],
                    input=json.dumps({"url": f"http://127.0.0.1:{port}/redir/mcp", "token": secret}),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(r_redir.returncode, 0)
                self.assertEqual(json.loads(r_redir.stdout)["error_code"], "redirect_refused")
                self.assertEqual(redirect_leaks, [])
        finally:
            srv.shutdown()
            srv.server_close()

    def test_diff_rgb_mae_high_diff_ratio_and_triptych_stdlib_and_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            before = base / "before.png"
            after = base / "after.png"
            out_stdlib = base / "diff-stdlib.png"
            out_cli = base / "diff-cli.png"

            # 16x16 image: before=(100,100,100), after=(130,100,100) -> per-channel abs=(30,0,0), pixel mean=10 (<=15)
            # Let's make after=(160,100,100) -> per-channel abs=(60,0,0), pixel mean=20 (>15), RGB MAE=20.0, high_diff_ratio=1.0
            before.write_bytes(_make_png(16, 16, (100, 100, 100)))
            after.write_bytes(_make_png(16, 16, (160, 100, 100)))

            # 1. Pure-stdlib PNG backend (allow_pillow=False)
            rc_std, res_std = media_cli.diff_images(before, after, out_path=out_stdlib, allow_pillow=False)
            self.assertEqual(rc_std, 0, res_std)
            self.assertEqual(res_std["backend"], "stdlib-png")
            self.assertAlmostEqual(res_std["rgb_mae"], 20.0, places=3)
            self.assertAlmostEqual(res_std["high_diff_ratio"], 1.0, places=4)
            self.assertTrue(out_stdlib.is_file())
            # Triptych width is 3 * 16 = 48, height = 16
            dec = media_cli._decode_png_rgb_stdlib(out_stdlib)
            self.assertIsNotNone(dec)
            self.assertEqual((dec[0], dec[1]), (48, 16))

            # 2. Real CLI execution
            diff_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-diff")
            r_cli = subprocess.run([diff_bin, str(before), str(after), "--out", str(out_cli)], capture_output=True, text=True, timeout=10)
            self.assertEqual(r_cli.returncode, 0, r_cli.stderr + r_cli.stdout)
            doc = json.loads(r_cli.stdout)
            self.assertTrue(doc["ok"])
            self.assertAlmostEqual(doc["rgb_mae"], 20.0, places=3)
            self.assertAlmostEqual(doc["high_diff_ratio"], 1.0, places=4)
            self.assertTrue(out_cli.is_file())

            # 3. Non-PNG fallback when Pillow unavailable degrades cleanly
            f1 = base / "a.jpg"
            f2 = base / "b.jpg"
            f1.write_bytes(_make_minimal_jpeg(16, 12))
            f2.write_bytes(_make_minimal_jpeg(16, 12))
            rc_fb, res_fb = media_cli.diff_images(f1, f2, allow_pillow=False)
            self.assertEqual(rc_fb, 0)
            self.assertEqual(res_fb["backend"], "stdlib-fallback")
            self.assertTrue(res_fb["pillow_unavailable"])
            self.assertEqual(res_fb["rgb_mae"], 0.0)


if __name__ == "__main__":
    unittest.main()
