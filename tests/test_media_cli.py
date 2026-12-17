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

            # Strict 0600 check: chmod 0644, 0700, and 0400 token files MUST all be refused!
            for bad_mode in (0o644, 0o700, 0o400):
                os.chmod(cfg_dir / "token", bad_mode)
                u_bad, t_bad, _ = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
                self.assertEqual((u_bad, t_bad), ("", ""), f"mode {oct(bad_mode)} should be refused")

            # L1: Exact 4096-byte token survives write (+ trailing newline = 4097 B) & read round-trip!
            max_tok = "T" * creds.MAX_TOKEN_BYTES
            res_max = creds.save_credentials_to_keychain(
                "https://gw.example.com/mcp",
                max_tok,
                config_dir=cfg_dir,
                use_keychain=False,
            )
            self.assertTrue(res_max["ok"])
            self.assertEqual((cfg_dir / "token").stat().st_size, creds.MAX_TOKEN_BYTES + 1)
            u_m, t_m, s_m = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
            self.assertEqual((u_m, t_m, s_m), ("https://gw.example.com/mcp", max_tok, "file-0600"))

            # Symlink token file MUST be refused via O_NOFOLLOW!
            real_tok = Path(tmp) / "outside-tok"
            real_tok.write_text("tok-symlink-secret\n", encoding="utf-8")
            real_tok.chmod(0o600)
            (cfg_dir / "token").unlink()
            (cfg_dir / "token").symlink_to(real_tok)
            u_sym, t_sym, _ = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
            self.assertEqual((u_sym, t_sym), ("", ""))

    def test_h1_keychain_isolation_per_config_dir_and_backend_switch_strict_binding(self):
        """H1: Mocked macOS security / Linux secret-tool proves per-config_dir isolation and strict backend binding."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            shim_dir = base / "shims"
            shim_dir.mkdir()
            store_file = base / "kc_store.json"
            argv_log = base / "kc_argv.log"
            py_exe = sys.executable

            # Fake macOS `security` and Linux `secret-tool` backed by local JSON store (zero OS keychain mutation)
            kc_helper = base / "kc_helper.py"
            kc_helper.write_text(
                "import json, os, shlex, sys\n"
                "from pathlib import Path\n"
                "store_p = Path(sys.argv[1])\n"
                "log_p = Path(sys.argv[2])\n"
                "tool = sys.argv[3]\n"
                "args = sys.argv[4:]\n"
                "with log_p.open('a', encoding='utf-8') as lf:\n"
                "    lf.write(tool + ' ' + ' '.join(args) + '\\n')\n"
                "db = json.loads(store_p.read_text(encoding='utf-8')) if store_p.exists() else {}\n"
                "if tool == 'security':\n"
                "    if args == ['-i']:\n"
                "        for line in sys.stdin.read().splitlines():\n"
                "            toks = shlex.split(line)\n"
                "            if toks and toks[0] == 'add-generic-password':\n"
                "                acct = toks[toks.index('-a') + 1]\n"
                "                svc = toks[toks.index('-s') + 1]\n"
                "                hexv = toks[toks.index('-X') + 1]\n"
                "                db[f'{svc}:{acct}'] = bytes.fromhex(hexv).decode('utf-8')\n"
                "        store_p.write_text(json.dumps(db), encoding='utf-8')\n"
                "        sys.exit(0)\n"
                "    if args and args[0] == 'find-generic-password':\n"
                "        if '-a' not in args:\n"
                "            sys.exit(44)\n"
                "        svc = args[args.index('-s') + 1]\n"
                "        acct = args[args.index('-a') + 1]\n"
                "        val = db.get(f'{svc}:{acct}')\n"
                "        if val is None:\n"
                "            sys.exit(44)\n"
                "        sys.stdout.write(val + '\\n')\n"
                "        sys.exit(0)\n"
                "    if args and args[0] == 'delete-generic-password':\n"
                "        svc = args[args.index('-s') + 1]\n"
                "        acct = args[args.index('-a') + 1]\n"
                "        db.pop(f'{svc}:{acct}', None)\n"
                "        store_p.write_text(json.dumps(db), encoding='utf-8')\n"
                "        sys.exit(0)\n"
                "elif tool == 'secret-tool':\n"
                "    if args and args[0] == 'store':\n"
                "        svc = args[args.index('service') + 1]\n"
                "        acct = args[args.index('account') + 1]\n"
                "        db[f'{svc}:{acct}'] = sys.stdin.read()\n"
                "        store_p.write_text(json.dumps(db), encoding='utf-8')\n"
                "        sys.exit(0)\n"
                "    if args and args[0] == 'lookup':\n"
                "        svc = args[args.index('service') + 1]\n"
                "        acct = args[args.index('account') + 1]\n"
                "        val = db.get(f'{svc}:{acct}')\n"
                "        if val is None:\n"
                "            sys.exit(1)\n"
                "        sys.stdout.write(val)\n"
                "        sys.exit(0)\n"
                "    if args and args[0] == 'clear':\n"
                "        svc = args[args.index('service') + 1]\n"
                "        acct = args[args.index('account') + 1]\n"
                "        db.pop(f'{svc}:{acct}', None)\n"
                "        store_p.write_text(json.dumps(db), encoding='utf-8')\n"
                "        sys.exit(0)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            for bin_name in ("security", "secret-tool"):
                shim = shim_dir / bin_name
                shim.write_text(f"#!/bin/sh\nexec {py_exe} {kc_helper} {store_file} {argv_log} {bin_name} \"$@\"\n", encoding="utf-8")
                shim.chmod(0o755)

            old_path = os.environ.get("PATH", "")
            old_dis = os.environ.pop("VAGAA_MEDIA_DISABLE_KEYCHAIN", None)
            os.environ["PATH"] = f"{shim_dir}:{old_path}"
            try:
                cfg_a = base / "cfg-a"
                cfg_b = base / "cfg-b"
                tok_a_kc = "tok-kc-alpha-secret-1111"
                tok_b_kc = "tok-kc-beta-secret-2222"
                tok_a_file = "tok-file-alpha-new-3333"

                r_a = creds.save_credentials_to_keychain("https://a.example.com/mcp", tok_a_kc, config_dir=cfg_a, use_keychain=True)
                r_b = creds.save_credentials_to_keychain("https://b.example.com/mcp", tok_b_kc, config_dir=cfg_b, use_keychain=True)
                expected_kc = "macos-keychain" if sys.platform == "darwin" else "linux-secret-tool"
                self.assertEqual(r_a["backend"], expected_kc)
                self.assertEqual(r_b["backend"], expected_kc)
                self.assertNotEqual(r_a["keychain_account"], r_b["keychain_account"])

                # Isolated config dirs read their own distinct keychain tokens
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_a, allow_keychain=True, allow_host_settings=False),
                    ("https://a.example.com/mcp", tok_a_kc, expected_kc),
                )
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_b, allow_keychain=True, allow_host_settings=False),
                    ("https://b.example.com/mcp", tok_b_kc, expected_kc),
                )

                # Switch cfg_a from Keychain -> file-0600 (`auth --no-keychain`)
                r_sw = creds.save_credentials_to_keychain("https://a2.example.com/mcp", tok_a_file, config_dir=cfg_a, use_keychain=False)
                self.assertEqual(r_sw["backend"], "file-0600")
                # Even if a stale keychain entry is re-injected under cfg_a's account, file-0600 backend MUST win!
                db = json.loads(store_file.read_text(encoding="utf-8"))
                db[f"{creds.KEYCHAIN_SERVICE}:{r_a['keychain_account']}"] = "tok-stale-kc-zombie"
                store_file.write_text(json.dumps(db), encoding="utf-8")

                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_a, allow_keychain=True, allow_host_settings=False),
                    ("https://a2.example.com/mcp", tok_a_file, "file-0600"),
                )
                # cfg_b remains unaffected on Keychain
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_b, allow_keychain=True, allow_host_settings=False),
                    ("https://b.example.com/mcp", tok_b_kc, expected_kc),
                )

                # Zero plaintext tokens ever appeared in subprocess argv!
                logged = argv_log.read_text(encoding="utf-8")
                self.assertNotIn(tok_a_kc, logged)
                self.assertNotIn(tok_b_kc, logged)
                self.assertNotIn(tok_a_file, logged)
            finally:
                os.environ["PATH"] = old_path
                if old_dis is not None:
                    os.environ["VAGAA_MEDIA_DISABLE_KEYCHAIN"] = old_dis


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

            # 6. M10: PNG with mid-stream IDAT byte corruption (intact IEND, broken CRC32) MUST be rejected!
            good_bytes = bytearray(_make_png(16, 16, (10, 20, 30)))
            idat_idx = good_bytes.index(b"IDAT")
            good_bytes[idat_idx + 6] ^= 0xFF
            corrupt_png = base / "corrupt-crc.png"
            corrupt_png.write_bytes(bytes(good_bytes))
            m_crc = media_cli.inspect_media_file(corrupt_png)
            self.assertFalse(m_crc["ok"])
            self.assertEqual(m_crc["error_code"], "corrupted_png")

            # 7. M10: PNG with corrupted IEND CRC32 MUST be rejected!
            bad_iend = bytearray(_make_png(8, 8, (10, 20, 30)))
            bad_iend[-1] ^= 0xFF
            bad_iend_p = base / "bad-iend-crc.png"
            bad_iend_p.write_bytes(bytes(bad_iend))
            m_iend = media_cli.inspect_media_file(bad_iend_p)
            self.assertFalse(m_iend["ok"])
            self.assertEqual(m_iend["error_code"], "corrupted_png")

            # 8. M10: JPEG with >256 KiB multi-segment APP1/EXIF prefix still extracts true SOF0 dimensions!
            exif_seg = b"\xff\xe1" + struct.pack(">H", 65000) + (b"E" * (65000 - 2))
            big_exif_jpg = (
                b"\xff\xd8"
                + (exif_seg * 5)  # ~325 KiB before SOF0 (> 256 KiB!)
                + b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 480, 640, 1) + b"\x01\x11\x00"
                + b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"
            )
            big_exif_p = base / "big-exif.jpg"
            big_exif_p.write_bytes(big_exif_jpg)
            m_exif = media_cli.inspect_media_file(big_exif_p)
            self.assertTrue(m_exif["ok"], m_exif)
            self.assertEqual((m_exif["width"], m_exif["height"]), (640, 480))

            # 9. M10: Valid JPEG with >64 bytes of trailing camera/XMP bytes after EOI is accepted cleanly!
            trail_jpg = _make_minimal_jpeg(24, 18) + (b"XMP_TRAILER" * 12)
            trail_p = base / "trailing.jpg"
            trail_p.write_bytes(trail_jpg)
            m_trail = media_cli.inspect_media_file(trail_p)
            self.assertTrue(m_trail["ok"], m_trail)
            self.assertEqual((m_trail["width"], m_trail["height"]), (24, 18))
            self.assertEqual(m_trail.get("trailing_bytes"), len(b"XMP_TRAILER" * 12))

            # 10. M10: Valid JPEG missing SOF marker yields unknown dimensions (None, None) rather than false corruption
            nosof_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"
            nosof_p = base / "nosof.jpg"
            nosof_p.write_bytes(nosof_jpg)
            m_nosof = media_cli.inspect_media_file(nosof_p)
            self.assertTrue(m_nosof["ok"], m_nosof)
            self.assertIsNone(m_nosof["width"])
            self.assertIsNone(m_nosof["height"])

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

                # 4. H2: Pre-existing active account B MUST NOT receive account A's upload receipt!
                scope_b = model.compute_scope_id("https://other-account.example.com/mcp", "tok-account-b")
                model.set_active_scope_id(scope_b, cache_dir=cdir)
                from hud import render as hud_render
                hud_render.write_rendered_artifacts(
                    model.build_snapshot(
                        [model.project_job_row({"job_id": "video-b-1", "service": "video", "status": "completed", "asset_id": "as-b00001"})],
                        scope=scope_b,
                    ),
                    cache_dir=cdir,
                    scope=scope_b,
                )
                # Also exercise real >64 KiB multi-chunk streaming (> 130 KiB PNG!)
                big_png = base / "large-multichunk.png"
                row_noise = bytes([0]) + bytes([(i * 37 + j * 13) & 0xFF for j in range(180 * 3) for i in (1,)])
                def _big_png_bytes() -> bytes:
                    def _chk(ct: bytes, pl: bytes) -> bytes:
                        return struct.pack(">I", len(pl)) + ct + pl + struct.pack(">I", zlib.crc32(ct + pl) & 0xFFFFFFFF)
                    raw_img = bytearray()
                    for y in range(260):
                        raw_img.append(0)
                        raw_img.extend(os.urandom(180 * 3))
                    ihdr = struct.pack(">IIBBBBB", 180, 260, 8, 2, 0, 0, 0)
                    return b"\x89PNG\r\n\x1a\n" + _chk(b"IHDR", ihdr) + _chk(b"IDAT", zlib.compress(bytes(raw_img), level=1)) + _chk(b"IEND", b"")
                big_bytes = _big_png_bytes()
                self.assertGreater(len(big_bytes), 128 * 1024)
                big_png.write_bytes(big_bytes)
                big_sha = hashlib.sha256(big_bytes).hexdigest()

                r_h2 = subprocess.run(
                    [upload_bin, str(big_png), "--private", "--credentials-stdin", "--cache-dir", str(cdir)],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(r_h2.returncode, 0, r_h2.stderr + r_h2.stdout)
                self.assertEqual(json.loads(r_h2.stdout)["sha256"], big_sha)
                self.assertEqual(captured[-1]["sha"], big_sha)
                self.assertEqual(captured[-1]["content_length"], len(big_bytes))
                # active-scope stays B, B has NO receipt from A, A's own scope got the receipt!
                self.assertEqual(model.load_active_scope_id(cdir), scope_b)
                snap_b = model.load_snapshot(cdir, scope=scope_b)
                self.assertIsNone((snap_b or {}).get("receipt"))
                snap_a = model.load_snapshot(cdir, scope=scope)
                self.assertEqual((snap_a or {}).get("receipt", {}).get("filename"), "large-multichunk.png")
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
                    tname = req["params"]["name"]
                    targs = req["params"]["arguments"]
                    jid = targs.get("job_id") or targs.get("run_id") or ""
                    if tname == "image_status" and jid == "img-job-42":
                        sc = {"job_id": "img-job-42", "status": "completed", "asset_id": "as-fromjob42"}
                    elif tname == "storyboard_status" and jid == "run-sb-onlyshots":
                        # M11: Storyboard still only has per-shot clips, NO final assembled asset_id!
                        sc = {"run_id": "run-sb-onlyshots", "status": "running", "shots": [{"idx": 1, "asset_id": "as-shotclip01"}]}
                    elif tname == "storyboard_status" and jid == "run-sb-final":
                        sc = {"run_id": "run-sb-final", "status": "completed", "asset_id": "as-sbfinal99", "shots": [{"idx": 1, "asset_id": "as-shotclip01"}]}
                    elif tname == "workflow_status" and jid == "workflow-wf-77":
                        sc = {"job_id": "workflow-wf-77", "status": "completed", "asset_id": "as-wffinal77"}
                    elif tname == "music_status" and jid == "music-m-88":
                        sc = {"job_id": "music-m-88", "status": "completed", "asset_id": "as-music88"}
                    elif tname == "image_status" and jid == "image-wrongid":
                        sc = {"job_id": "image-other-999", "status": "completed", "asset_id": "as-wrong999"}
                    else:
                        sc = {}
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"structuredContent": sc}}).encode()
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
                if self.path == "/team/assets/as-truncated01":
                    # H3: Declares 100 KiB Content-Length with NO SHA-256 header, then closes after 20 KiB!
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(100 * 1024))
                    self.end_headers()
                    self.wfile.write(b"\x89PNG" + b"A" * (20 * 1024))
                    self.wfile.flush()
                    self.close_connection = True
                    return
                if self.path == "/team/assets/as-empty01":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if self.path == "/team/assets/as-partial206":
                    self.send_response(206)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(payload_bytes)))
                    self.end_headers()
                    self.wfile.write(payload_bytes)
                    return
                if self.path == "/team/assets/as-badsha01":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("X-Media-SHA256", "0" * 64)
                    self.send_header("Content-Length", str(len(payload_bytes)))
                    self.end_headers()
                    self.wfile.write(payload_bytes)
                    return
                if self.path in (
                    "/team/assets/as-direct01",
                    "/team/assets/as-fromjob42",
                    "/team/assets/as-sbfinal99",
                    "/team/assets/as-wffinal77",
                    "/team/assets/as-music88",
                ):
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

                # 6. H3: Truncated download WITHOUT SHA-256 header MUST fail and preserve pre-existing target file!
                existing = base / "keep-existing.png"
                existing.write_bytes(b"ORIGINAL_KEEP_BYTES")
                r_trunc = subprocess.run(
                    [fetch_bin, "as-truncated01", "--out", str(existing), "--credentials-stdin"],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(r_trunc.returncode, 0)
                self.assertEqual(json.loads(r_trunc.stdout)["error_code"], "truncated_download")
                self.assertEqual(existing.read_bytes(), b"ORIGINAL_KEEP_BYTES")
                # No leftover temp files
                self.assertEqual([p.name for p in base.glob(".keep-existing.png.tmp.*")], [])

                # 7. H3: Empty (0-byte) and unexpected 206 Partial Content refused, preserving existing file
                r_empty = subprocess.run(
                    [fetch_bin, "as-empty01", "--out", str(existing), "--credentials-stdin"],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(r_empty.returncode, 0)
                self.assertEqual(json.loads(r_empty.stdout)["error_code"], "empty_response")
                self.assertEqual(existing.read_bytes(), b"ORIGINAL_KEEP_BYTES")

                r_206 = subprocess.run(
                    [fetch_bin, "as-partial206", "--out", str(existing), "--credentials-stdin"],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(r_206.returncode, 0)
                self.assertEqual(json.loads(r_206.stdout)["error_code"], "unexpected_partial_content")
                self.assertEqual(existing.read_bytes(), b"ORIGINAL_KEEP_BYTES")

                # 8. M11: Real gateway prefixes (run-, workflow-, music-), identity check, and never using shot clip as final
                for jid, want_aid in (("run-sb-final", "as-sbfinal99"), ("workflow-wf-77", "as-wffinal77"), ("music-m-88", "as-music88")):
                    out_p = base / f"{jid}.bin"
                    rj = subprocess.run([fetch_bin, jid, "--out", str(out_p), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                    self.assertEqual(rj.returncode, 0, rj.stdout + rj.stderr)
                    self.assertEqual(json.loads(rj.stdout)["asset_id"], want_aid)

                # Storyboard with only shots[] and NO top-level final asset_id MUST NOT return shots[0]!
                r_onlyshots = subprocess.run([fetch_bin, "run-sb-onlyshots", "--out", str(base / "sb-fail.mp4"), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                self.assertNotEqual(r_onlyshots.returncode, 0)
                self.assertEqual(json.loads(r_onlyshots.stdout)["error_code"], "asset_not_resolved")

                # Mismatched job_id in server reply MUST be ignored
                r_wrongid = subprocess.run([fetch_bin, "image-wrongid", "--out", str(base / "wid.png"), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                self.assertNotEqual(r_wrongid.returncode, 0)
                self.assertEqual(json.loads(r_wrongid.stdout)["error_code"], "asset_not_resolved")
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

            # 3. M12: Non-PNG without Pillow MUST return explicit pixel_decode_unsupported error
            # (never impersonate rgb_mae, and never silently report ok:true when --out was requested!)
            f1 = base / "a.jpg"
            f2 = base / "b.jpg"
            f1.write_bytes(_make_minimal_jpeg(16, 12))
            f2.write_bytes(_make_minimal_jpeg(16, 12))
            missing_out = base / "not-created.png"
            rc_fb, res_fb = media_cli.diff_images(f1, f2, out_path=missing_out, allow_pillow=False)
            self.assertNotEqual(rc_fb, 0)
            self.assertFalse(res_fb["ok"])
            self.assertEqual(res_fb["error_code"], "pixel_decode_unsupported")
            self.assertNotIn("rgb_mae", res_fb)
            self.assertIsNone(res_fb["out"])
            self.assertFalse(missing_out.exists())
            self.assertTrue(res_fb["byte_equal"])
            self.assertEqual(res_fb["byte_diff_ratio"], 0.0)


if __name__ == "__main__":
    unittest.main()
