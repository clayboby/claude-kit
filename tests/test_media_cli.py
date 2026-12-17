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

from hud import creds, media_cli, model, syncd  # noqa: E402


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
            self.assertTrue(saved.get("token_file", "").startswith("token."))
            tok_path = cfg_dir / saved["token_file"]
            self.assertEqual(stat.S_IMODE(os.lstat(cfg_dir).st_mode), 0o700)
            self.assertEqual(stat.S_IMODE(os.lstat(tok_path).st_mode), 0o600)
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
                os.chmod(tok_path, bad_mode)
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
            max_tok_path = cfg_dir / res_max["token_file"]
            self.assertEqual(max_tok_path.stat().st_size, creds.MAX_TOKEN_BYTES + 1)
            u_m, t_m, s_m = creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False)
            self.assertEqual((u_m, t_m, s_m), ("https://gw.example.com/mcp", max_tok, "file-0600"))

            # Symlink token file MUST be refused via O_NOFOLLOW!
            real_tok = Path(tmp) / "outside-tok"
            real_tok.write_text("tok-symlink-secret\n", encoding="utf-8")
            real_tok.chmod(0o600)
            max_tok_path.unlink()
            max_tok_path.symlink_to(real_tok)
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

                # H1-r2: Same-backend generational update crash consistency (keychain -> keychain)
                orig_atomic = model.atomic_write_text

                def _fail_on_endpoint(path: Path, text: str, mode: int = 0o600) -> None:
                    if path.name == "endpoint.json":
                        raise OSError("simulated crash before endpoint.json commit")
                    orig_atomic(path, text, mode=mode)

                model.atomic_write_text = _fail_on_endpoint  # type: ignore[assignment]
                try:
                    with self.assertRaises(OSError):
                        creds.save_credentials_to_keychain("https://b-new.example.com/mcp", "tok-kc-beta-NEW-9999", config_dir=cfg_b, use_keychain=True)
                finally:
                    model.atomic_write_text = orig_atomic  # type: ignore[assignment]

                # After mid-commit crash, cfg_b MUST STILL resolve exact old (url, token) pair!
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_b, allow_keychain=True, allow_host_settings=False),
                    ("https://b.example.com/mcp", tok_b_kc, expected_kc),
                )
                # Now commit succeeds with a brand-new generation account and cleans up old generation
                r_b2 = creds.save_credentials_to_keychain("https://b-new.example.com/mcp", "tok-kc-beta-NEW-9999", config_dir=cfg_b, use_keychain=True)
                self.assertNotEqual(r_b2["keychain_account"], r_b["keychain_account"])
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_b, allow_keychain=True, allow_host_settings=False),
                    ("https://b-new.example.com/mcp", "tok-kc-beta-NEW-9999", expected_kc),
                )
                db_after = json.loads(store_file.read_text(encoding="utf-8"))
                self.assertNotIn(f"{creds.KEYCHAIN_SERVICE}:{r_b['keychain_account']}", db_after)
            finally:
                os.environ["PATH"] = old_path
                if old_dis is not None:
                    os.environ["VAGAA_MEDIA_DISABLE_KEYCHAIN"] = old_dis

    def test_h1_r2_file_generation_crash_partial_env_forbid_and_schema_v2_fail_closed(self):
        """H1-r2: file-0600 same-backend crash leaves old pair intact; partial host env never stitches; schema v2 fails closed."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_dir = base / "cfg"
            r1 = creds.save_credentials_to_keychain("https://gw1.example.com/mcp", "tok-gen1-aaa", config_dir=cfg_dir, use_keychain=False)
            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                ("https://gw1.example.com/mcp", "tok-gen1-aaa", "file-0600"),
            )

            # 1. Crash during same-backend file-0600 update preserves Gen 1 (url1, tok1) 100% intact!
            orig_atomic = model.atomic_write_text

            def _fail_ep(path: Path, text: str, mode: int = 0o600) -> None:
                if path.name == "endpoint.json":
                    raise OSError("disk full on endpoint.json")
                orig_atomic(path, text, mode=mode)

            model.atomic_write_text = _fail_ep  # type: ignore[assignment]
            try:
                with self.assertRaises(OSError):
                    creds.save_credentials_to_keychain("https://gw2.example.com/mcp", "tok-gen2-bbb", config_dir=cfg_dir, use_keychain=False)
            finally:
                model.atomic_write_text = orig_atomic  # type: ignore[assignment]

            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                ("https://gw1.example.com/mcp", "tok-gen1-aaa", "file-0600"),
            )
            # Only Gen 1 token file exists (staged Gen 2 rolled back)
            self.assertEqual([p.name for p in cfg_dir.glob("token.*")], [r1["token_file"]])

            # Successful Gen 2 save switches atomically and removes Gen 1 file
            r2 = creds.save_credentials_to_keychain("https://gw2.example.com/mcp", "tok-gen2-bbb", config_dir=cfg_dir, use_keychain=False)
            self.assertNotEqual(r2["token_file"], r1["token_file"])
            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                ("https://gw2.example.com/mcp", "tok-gen2-bbb", "file-0600"),
            )
            self.assertEqual([p.name for p in cfg_dir.glob("token.*")], [r2["token_file"]])

            # 2. Partial host env (only URL or only TOKEN) MUST NEVER stitch with local saved credentials!
            os.environ["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL"] = "https://partial-host.example.com/mcp"
            try:
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                    ("", "", "none"),
                )
                self.assertNotIn("CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL", os.environ)
            finally:
                creds.scrub_plugin_option_env()

            os.environ["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN"] = "tok-partial-only"
            try:
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                    ("", "", "none"),
                )
                self.assertNotIn("CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN", os.environ)
            finally:
                creds.scrub_plugin_option_env()

            # Non-credential host plugin option (e.g. SURFACE) does NOT block stored credentials
            os.environ["CLAUDE_PLUGIN_OPTION_SURFACE"] = "terminal"
            try:
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                    ("https://gw2.example.com/mcp", "tok-gen2-bbb", "file-0600"),
                )
            finally:
                creds.scrub_plugin_option_env()

            # 3. Schema v2 with illegal/unknown token_backend fails closed (NEVER falls back to legacy token file!)
            legacy_tok = cfg_dir / "token"
            model.atomic_write_text(legacy_tok, "tok-legacy-should-never-load\n", mode=0o600)
            model.atomic_write_text(
                cfg_dir / "endpoint.json",
                json.dumps({"schema_version": 2, "url": "https://gw2.example.com/mcp", "token_backend": "bogus-backend"}) + "\n",
                mode=0o600,
            )
            self.assertFalse(creds.has_stored_credentials(cfg_dir))
            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=True, allow_host_settings=False),
                ("", "", "none"),
            )

            # 4. Schema v2 with mismatched platform keychain backend fails closed!
            wrong_kc = "linux-secret-tool" if sys.platform == "darwin" else "macos-keychain"
            model.atomic_write_text(
                cfg_dir / "endpoint.json",
                json.dumps({
                    "schema_version": 2,
                    "url": "https://gw2.example.com/mcp",
                    "token_backend": wrong_kc,
                    "keychain_service": creds.KEYCHAIN_SERVICE,
                    "keychain_account": creds.keychain_account_for_dir(cfg_dir),
                }) + "\n",
                mode=0o600,
            )
            self.assertFalse(creds.has_stored_credentials(cfg_dir))
            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=True, allow_host_settings=False),
                ("", "", "none"),
            )

    def test_h1_r3_url_override_forbid_stdin_invalid_url_generation_binding_and_endpoint_size(self):
        """H1-r3 + H1-derived Medium: forbid cross-gateway url_override, fail-closed stdin invalid URL,
        strict generation <-> token_file/keychain_account binding, and 4096B endpoint size + readback guard."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_dir = base / "cfg"
            r1 = creds.save_credentials_to_keychain(
                "https://gw1.example.com/team/mcp",
                "tok-bound-gen1",
                config_dir=cfg_dir,
                use_keychain=False,
            )
            self.assertTrue(r1["ok"])
            gen1 = r1["generation"]

            # 1. Cross-gateway or malformed url_override MUST raise CredentialError on stored creds!
            for bad_ovr in (
                "https://evil.example.com/team/mcp",
                "https://gw1.example.com/other/mcp",
                "http://gw1.example.com/team/mcp",
                "ftp://gw1.example.com/team/mcp",
            ):
                with self.assertRaises(creds.CredentialError, msg=f"override should fail: {bad_ovr}"):
                    creds.resolve_credentials(
                        config_dir=cfg_dir,
                        url_override=bad_ovr,
                        allow_keychain=False,
                        allow_host_settings=False,
                    )

            # Same normalized gateway (/mcp <-> /mcp-compact) IS allowed
            self.assertEqual(
                creds.resolve_credentials(
                    config_dir=cfg_dir,
                    url_override="https://gw1.example.com/team/mcp-compact",
                    allow_keychain=False,
                    allow_host_settings=False,
                ),
                ("https://gw1.example.com/team/mcp-compact", "tok-bound-gen1", "file-0600"),
            )

            # 2. Cross-gateway url_override MUST raise CredentialError on host env creds too (and still scrub env)!
            os.environ["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL"] = "https://env.example.com/mcp"
            os.environ["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN"] = "tok-env-bound"
            try:
                with self.assertRaises(creds.CredentialError):
                    creds.resolve_credentials(
                        config_dir=cfg_dir,
                        url_override="https://evil.example.com/mcp",
                        allow_keychain=False,
                        allow_host_settings=False,
                    )
                self.assertNotIn("CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN", os.environ)
            finally:
                creds.scrub_plugin_option_env()

            # 3. --credentials-stdin with explicit invalid or conflicting URL MUST raise CredentialError
            # (NEVER blank URL and stitch stdin token onto local endpoint.json!)
            for bad_stdin in (
                json.dumps({"url": "ftp://bad.example.com/mcp", "token": "tok-stdin-1"}),
                json.dumps({"url": "not-a-valid-url", "token": "tok-stdin-2"}),
                json.dumps({"url": "https://a.example.com/mcp", "media_mcp_url": "https://b.example.com/mcp", "token": "tok-stdin-3"}),
                "https://user:pass@bad.example.com/mcp\ntok-stdin-4\n",
            ):
                with self.assertRaises(creds.CredentialError, msg=f"stdin should fail closed: {bad_stdin}"):
                    creds.resolve_credentials(
                        credentials_stdin=True,
                        stdin_stream=io.StringIO(bad_stdin),
                        config_dir=cfg_dir,
                        allow_keychain=False,
                        allow_host_settings=False,
                    )

            # Conflicting url_override with valid stdin URL also raises CredentialError
            with self.assertRaises(creds.CredentialError):
                creds.resolve_credentials(
                    credentials_stdin=True,
                    stdin_stream=io.StringIO(json.dumps({"url": "https://a.example.com/mcp", "token": "tok-stdin-5"})),
                    config_dir=cfg_dir,
                    url_override="https://b.example.com/mcp",
                    allow_keychain=False,
                    allow_host_settings=False,
                )

            # CLI upload_file & fetch_asset surface CredentialError cleanly as exit 2 (zero HTTP traffic)
            dummy_png = base / "tiny.png"
            dummy_png.write_bytes(_make_png(4, 4, (1, 2, 3)))
            rc_up, res_up = media_cli.upload_file(
                dummy_png,
                url_override="https://evil.example.com/mcp",
                config_dir=cfg_dir,
                notify_hud=False,
            )
            self.assertEqual(rc_up, 2)
            self.assertEqual(res_up["error_code"], "invalid_gateway_url")

            rc_ft, res_ft = media_cli.fetch_asset(
                "as-dummy0001",
                out_path=base / "out.png",
                url_override="https://evil.example.com/mcp",
                config_dir=cfg_dir,
            )
            self.assertEqual(rc_ft, 2)
            self.assertEqual(res_ft["error_code"], "invalid_gateway_url")

            # 4. H1-derived Medium: Oversized URL (>4096B endpoint.json) MUST fail BEFORE commit and keep Gen 1 intact!
            huge_url = "https://gw2.example.com/" + ("p" * 4050) + "/mcp"
            with self.assertRaises(creds.CredentialError):
                creds.save_credentials_to_keychain(huge_url, "tok-huge-fail", config_dir=cfg_dir, use_keychain=False)
            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                ("https://gw1.example.com/team/mcp", "tok-bound-gen1", "file-0600"),
            )
            self.assertEqual([p.name for p in cfg_dir.glob("token.*")], [f"token.{gen1}"])

            # Readback verification failure after endpoint.json commit MUST NOT delete Gen 1 token file!
            orig_read = model.read_regular_file
            def _fail_ep_readback(path: Path, max_bytes: int = 256 * 1024) -> str | None:
                if path.name == "endpoint.json":
                    return None
                return orig_read(path, max_bytes=max_bytes)

            model.read_regular_file = _fail_ep_readback  # type: ignore[assignment]
            try:
                with self.assertRaises(creds.CredentialError):
                    creds.save_credentials_to_keychain("https://gw2.example.com/mcp", "tok-gen2-rb", config_dir=cfg_dir, use_keychain=False)
            finally:
                model.read_regular_file = orig_read  # type: ignore[assignment]
            self.assertTrue((cfg_dir / f"token.{gen1}").is_file())

            # 5. Schema v2 generation <-> token_file & keychain_account strict binding (fail-closed on mismatch!)
            ep_path = cfg_dir / "endpoint.json"
            bad_gen_docs = [
                # Invalid generation format
                {"schema_version": 2, "url": "https://gw1.example.com/mcp", "token_backend": "file-0600", "generation": "BADGEN", "token_file": f"token.{gen1}"},
                # Empty generation string
                {"schema_version": 2, "url": "https://gw1.example.com/mcp", "token_backend": "file-0600", "generation": "", "token_file": f"token.{gen1}"},
                # file-0600 token_file does not match generation
                {"schema_version": 2, "url": "https://gw1.example.com/mcp", "token_backend": "file-0600", "generation": "aaaaaaaaaaaa", "token_file": f"token.{gen1}"},
                # file-0600 with generation but omitted token_file
                {"schema_version": 2, "url": "https://gw1.example.com/mcp", "token_backend": "file-0600", "generation": gen1},
                # keychain account does not match cfg-<dir_hash>-<generation>
                {
                    "schema_version": 2,
                    "url": "https://gw1.example.com/mcp",
                    "token_backend": "macos-keychain" if sys.platform == "darwin" else "linux-secret-tool",
                    "generation": gen1,
                    "keychain_service": creds.KEYCHAIN_SERVICE,
                    "keychain_account": f"cfg-000000000000-{gen1}",
                },
            ]
            for bad_doc in bad_gen_docs:
                model.atomic_write_text(ep_path, json.dumps(bad_doc) + "\n", mode=0o600)
                cfg_res = creds.load_endpoint_config(cfg_dir)
                self.assertIsNotNone(cfg_res)
                self.assertFalse(cfg_res["valid"], f"should fail closed: {bad_doc}")
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=True, allow_host_settings=False),
                    ("", "", "none"),
                )

            # Old schema v2 WITHOUT generation field remains backward-compatible
            model.atomic_write_text(cfg_dir / "token", "tok-legacy-v2-compat\n", mode=0o600)
            model.atomic_write_text(
                ep_path,
                json.dumps({"schema_version": 2, "url": "https://gw1.example.com/mcp", "token_backend": "file-0600", "token_file": "token"}) + "\n",
                mode=0o600,
            )
            self.assertEqual(
                creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=False, allow_host_settings=False),
                ("https://gw1.example.com/mcp", "tok-legacy-v2-compat", "file-0600"),
            )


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

            # 10. M10-r2: JPEG missing SOF frame header MUST be rejected as corrupted_jpeg!
            nosof_jpg = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00\x00\xff\xd9"
            nosof_p = base / "nosof.jpg"
            nosof_p.write_bytes(nosof_jpg)
            m_nosof = media_cli.inspect_media_file(nosof_p)
            self.assertFalse(m_nosof["ok"], m_nosof)
            self.assertEqual(m_nosof["error_code"], "corrupted_jpeg")

            # 11. M10-r2: JPEG with SOF0 but NO SOS scan before EOI MUST be rejected as corrupted_jpeg!
            nosos_jpg = (
                b"\xff\xd8"
                + b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 12, 16, 1) + b"\x01\x11\x00"
                + b"\xff\xd9"
            )
            nosos_p = base / "nosos.jpg"
            nosos_p.write_bytes(nosos_jpg)
            m_nosos = media_cli.inspect_media_file(nosos_p)
            self.assertFalse(m_nosos["ok"], m_nosos)
            self.assertEqual(m_nosos["error_code"], "corrupted_jpeg")

            # 12. M10-r2: PNG with duplicate IHDR (both 13B and short 4B!) rejected cleanly with zero struct.error!
            def _mk_chunk(ct: bytes, pl: bytes) -> bytes:
                return struct.pack(">I", len(pl)) + ct + pl + struct.pack(">I", zlib.crc32(ct + pl) & 0xFFFFFFFF)

            valid_png_b = _make_png(8, 8, (10, 20, 30))
            ihdr_short_dup = valid_png_b[:-12] + _mk_chunk(b"IHDR", b"\x00\x00\x00\x01") + valid_png_b[-12:]
            dup_short_p = base / "dup-short-ihdr.png"
            dup_short_p.write_bytes(ihdr_short_dup)
            m_dup_short = media_cli.inspect_media_file(dup_short_p)
            self.assertFalse(m_dup_short["ok"], m_dup_short)
            self.assertEqual(m_dup_short["error_code"], "corrupted_png")

            ihdr_13_dup = valid_png_b[:-12] + _mk_chunk(b"IHDR", struct.pack(">IIBBBBB", 8, 8, 8, 2, 0, 0, 0)) + valid_png_b[-12:]
            dup_13_p = base / "dup-13-ihdr.png"
            dup_13_p.write_bytes(ihdr_13_dup)
            m_dup_13 = media_cli.inspect_media_file(dup_13_p)
            self.assertFalse(m_dup_13["ok"], m_dup_13)
            self.assertEqual(m_dup_13["error_code"], "corrupted_png")

            # 13. T2: JPEG crossing exact 64 KiB CHUNK_SIZE boundary with 0xFF at chunk edge
            pad_len = media_cli.CHUNK_SIZE - 2 - 4 - 13 - 10  # places SOS entropy 0xFF right on 64 KiB boundary
            app1 = b"\xff\xe1" + struct.pack(">H", pad_len + 2) + (b"P" * pad_len)
            sof0 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 32, 48, 1) + b"\x01\x11\x00"
            sos = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
            boundary_jpg = b"\xff\xd8" + app1 + sof0 + sos + (b"\x11" * 16) + b"\xff\x00\x22\xff\xd9"
            b_p = base / "boundary-64k.jpg"
            b_p.write_bytes(boundary_jpg)
            m_b = media_cli.inspect_media_file(b_p)
            self.assertTrue(m_b["ok"], m_b)
            self.assertEqual((m_b["width"], m_b["height"]), (48, 32))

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
                        "x_tags": self.headers.get("X-Tags"),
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
                expected_idem_1 = media_cli._compute_upload_idempotency_key(
                    sha256=expected_sha,
                    private=True,
                    filename="春季海报_终版 v2.png",
                    note="海报原图",
                    normalized_tags=["poster", "v2"],
                )
                self.assertTrue(expected_idem_1.startswith("vagaa-u2-"))
                self.assertEqual(rec["idem"], expected_idem_1)
                self.assertEqual(rec["x_media_sha"], expected_sha)
                self.assertEqual(rec["x_content_sha"], expected_sha)
                self.assertEqual(unquote(rec["x_media_fn"]), "春季海报_终版 v2.png")
                self.assertEqual(rec["x_media_fn"], rec["x_fn"])
                self.assertEqual(rec["x_media_priv"], "true")
                self.assertEqual(rec["x_priv"], "true")
                self.assertEqual(unquote(rec["x_media_note"]), "海报原图")
                self.assertEqual(rec["x_media_tags"], "poster,v2")
                self.assertEqual(rec["x_tags"], "poster,v2")

                # HUD received zero-secret upload receipt and bumped wake.seq
                scope = model.compute_scope_id(gw_url, secret)
                snap = model.load_snapshot(cdir, scope=scope)
                self.assertIsNotNone(snap)
                self.assertEqual(snap["receipt"]["asset_id"], "as-upload998877")
                self.assertTrue(snap["receipt"]["private"])
                for fp in cdir.rglob("*"):
                    if fp.is_file():
                        self.assertNotIn(secret, fp.read_text(encoding="utf-8", errors="replace"))

                # 2. --id-only outputs bare asset_id with deterministic Idempotency-Key for identical metadata
                r2 = subprocess.run(
                    [
                        upload_bin,
                        str(png_path),
                        "--private",
                        "--note",
                        "海报原图",
                        "--tags",
                        "poster,v2",
                        "--id-only",
                        "--credentials-stdin",
                        "--cache-dir",
                        str(cdir),
                    ],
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
                        # M11: Storyboard still running with only per-shot clips -> job_not_completed!
                        sc = {"run_id": "run-sb-onlyshots", "status": "running", "shots": [{"idx": 1, "asset_id": "as-shotclip01"}]}
                    elif tname == "storyboard_status" and jid == "run-sb-done-onlyshots":
                        # M11: Completed storyboard with only shots[] and NO top-level final asset_id -> asset_not_resolved!
                        sc = {"run_id": "run-sb-done-onlyshots", "status": "completed", "shots": [{"idx": 1, "asset_id": "as-shotclip01"}]}
                    elif tname == "storyboard_status" and jid == "run-sb-final":
                        sc = {"run_id": "run-sb-final", "status": "completed", "asset_id": "as-sbfinal99", "shots": [{"idx": 1, "asset_id": "as-shotclip01"}]}
                    elif tname == "workflow_status" and jid == "workflow-wf-77":
                        sc = {"job_id": "workflow-wf-77", "status": "completed", "asset_id": "as-wffinal77"}
                    elif tname == "workflow_status" and jid == "workflow-unmarked-art":
                        # M11-r2: Single unmarked intermediate artifact MUST NOT be mistaken for final product!
                        sc = {"job_id": "workflow-unmarked-art", "status": "completed", "artifacts": [{"asset_id": "as-wffinal77"}]}
                    elif tname == "workflow_status" and jid == "workflow-marked-final":
                        sc = {"job_id": "workflow-marked-final", "status": "completed", "artifacts": [{"asset_id": "as-mid01"}, {"asset_id": "as-wffinal77", "is_final": True}]}
                    elif tname == "music_status" and jid == "music-m-88":
                        sc = {"job_id": "music-m-88", "status": "completed", "asset_id": "as-music88"}
                    elif tname == "image_status" and jid == "image-wrongid":
                        sc = {"job_id": "image-other-999", "status": "completed", "asset_id": "as-wrong999"}
                    elif tname == "image_status" and jid == "image-noid":
                        # M11-r2: Missing job_id in server reply MUST be rejected!
                        sc = {"status": "completed", "asset_id": "as-fromjob42"}
                    elif tname == "image_status" and jid == "image-running-aid":
                        # M11-r2: Non-terminal running job with intermediate asset_id MUST return job_not_completed!
                        sc = {"job_id": "image-running-aid", "status": "running", "asset_id": "as-fromjob42"}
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
                if self.path == "/team/assets/as-chunked-drop":
                    # T3: Transfer-Encoding: chunked interrupted mid-chunk triggers real http.client.IncompleteRead!
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    self.wfile.write(b"1000\r\n" + b"PARTIAL_CHUNK_ONLY")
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

                # T3: Chunked stream cut mid-chunk triggers IncompleteRead -> truncated_download, preserving existing file!
                r_chunk = subprocess.run(
                    [fetch_bin, "as-chunked-drop", "--out", str(existing), "--credentials-stdin"],
                    input=stdin_creds,
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertNotEqual(r_chunk.returncode, 0)
                self.assertEqual(json.loads(r_chunk.stdout)["error_code"], "truncated_download")
                self.assertEqual(existing.read_bytes(), b"ORIGINAL_KEEP_BYTES")

                # 8. M11: Real gateway prefixes (run-, workflow-, music-), identity check, completed status, and explicit final artifact only
                for jid, want_aid in (
                    ("run-sb-final", "as-sbfinal99"),
                    ("workflow-wf-77", "as-wffinal77"),
                    ("workflow-marked-final", "as-wffinal77"),
                    ("music-m-88", "as-music88"),
                ):
                    out_p = base / f"{jid}.bin"
                    rj = subprocess.run([fetch_bin, jid, "--out", str(out_p), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                    self.assertEqual(rj.returncode, 0, rj.stdout + rj.stderr)
                    self.assertEqual(json.loads(rj.stdout)["asset_id"], want_aid)

                # Running storyboard / running image with intermediate asset_id MUST fail with explicit job_not_completed!
                for non_term_id in ("run-sb-onlyshots", "image-running-aid"):
                    r_nt = subprocess.run([fetch_bin, non_term_id, "--out", str(base / f"{non_term_id}.bin"), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                    self.assertNotEqual(r_nt.returncode, 0)
                    self.assertEqual(json.loads(r_nt.stdout)["error_code"], "job_not_completed", non_term_id)

                # Completed storyboard with only shots[], unmarked single artifact, missing job_id, or mismatched job_id MUST be rejected!
                for bad_jid in ("run-sb-done-onlyshots", "workflow-unmarked-art", "image-noid", "image-wrongid"):
                    r_bad_j = subprocess.run([fetch_bin, bad_jid, "--out", str(base / f"{bad_jid}.bin"), "--credentials-stdin"], input=stdin_creds, capture_output=True, text=True, env=env, timeout=10)
                    self.assertNotEqual(r_bad_j.returncode, 0)
                    self.assertEqual(json.loads(r_bad_j.stdout)["error_code"], "asset_not_resolved", bad_jid)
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

    def test_m10_m11_r3_jpeg_entropy_sof_sos_components_and_authoritative_id_conflicts(self):
        """M10-r3 & M11-r3: Reject zero-entropy SOS and mismatched SOF/SOS components; enforce authoritative ID & conflict rejection."""
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # --- M10-r3: JPEG zero-entropy SOS & SOF/SOS component validation ---
            sof_c1 = b"\xff\xc0" + struct.pack(">HBHHB", 11, 8, 16, 24, 1) + b"\x01\x11\x00"
            sof_c123 = (
                b"\xff\xc0"
                + struct.pack(">HBHHB", 17, 8, 16, 24, 3)
                + b"\x01\x22\x00\x02\x11\x01\x03\x11\x01"
            )
            sos_c1 = b"\xff\xda\x00\x08\x01\x01\x00\x00\x3f\x00"
            sos_c2 = b"\xff\xda\x00\x08\x01\x02\x00\x00\x3f\x00"
            sos_dup11 = b"\xff\xda\x00\x0a\x02\x01\x00\x01\x00\x00\x3f\x00"
            sof_dup11 = b"\xff\xc0" + struct.pack(">HBHHB", 14, 8, 16, 24, 2) + b"\x01\x11\x00\x01\x11\x00"

            bad_jpegs = {
                "sos_direct_eoi.jpg": b"\xff\xd8" + sof_c1 + sos_c1 + b"\xff\xd9",
                "sos_fill_only_eoi.jpg": b"\xff\xd8" + sof_c1 + sos_c1 + b"\xff\xff\xff\xd9",
                "sos_rst_only_eoi.jpg": b"\xff\xd8" + sof_c1 + sos_c1 + b"\xff\xd0\xff\xd9",
                "sos_unknown_comp.jpg": b"\xff\xd8" + sof_c1 + sos_c2 + b"\x11\xff\xd9",
                "sos_dup_comp.jpg": b"\xff\xd8" + sof_c123 + sos_dup11 + b"\x11\xff\xd9",
                "sof_dup_comp.jpg": b"\xff\xd8" + sof_dup11 + sos_c1 + b"\x11\xff\xd9",
                # 2nd progressive scan has zero entropy -> rejected!
                "prog_second_scan_empty.jpg": b"\xff\xd8" + sof_c1 + sos_c1 + b"\x42" + sos_c1 + b"\xff\xd9",
            }
            for fname, payload in bad_jpegs.items():
                p = base / fname
                p.write_bytes(payload)
                res = media_cli.inspect_media_file(p)
                self.assertFalse(res["ok"], f"{fname} should be rejected: {res}")
                self.assertEqual(res["error_code"], "corrupted_jpeg", fname)

            # Valid stuffed 0xFF00 single entropy byte IS accepted
            stuffed_p = base / "stuffed-entropy.jpg"
            stuffed_p.write_bytes(b"\xff\xd8" + sof_c1 + sos_c1 + b"\xff\x00\xff\xd9")
            res_ok = media_cli.inspect_media_file(stuffed_p)
            self.assertTrue(res_ok["ok"], res_ok)
            self.assertEqual((res_ok["width"], res_ok["height"]), (24, 16))

            # --- M11-r3: Authoritative ID field per tool, conflict rejection & jobs_list fallback ---
            self.assertTrue(media_cli._doc_matches_job_id({"job_id": "img-1"}, "img-1", tool_name="image_status"))
            self.assertTrue(media_cli._doc_matches_job_id({"job_id": "img-1", "id": "img-1"}, "img-1", tool_name="image_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"job_id": "img-other", "id": "img-1"}, "img-1", tool_name="image_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"run_id": "img-1"}, "img-1", tool_name="image_status"))
            self.assertTrue(media_cli._doc_matches_job_id({"run_id": "run-1"}, "run-1", tool_name="storyboard_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"run_id": "run-other", "job_id": "run-1"}, "run-1", tool_name="storyboard_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"job_id": "run-1"}, "run-1", tool_name="storyboard_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"job_id": "img-1", "run_id": "run-other"}, "img-1", tool_name="jobs_list"))

            # End-to-end _resolve_asset_id_from_job test via loopback MCP stub
            class ConflictMcpHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or "0")
                    req = json.loads(self.rfile.read(n).decode("utf-8"))
                    m = req.get("method")
                    if m == "initialize":
                        body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                        self.send_response(200)
                        self.send_header("Mcp-Session-Id", "sess-m11")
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
                    sc: dict = {}
                    if tname == "image_status" and jid == "image-conflict-1":
                        sc = {"job_id": "image-other-99", "id": "image-conflict-1", "status": "completed", "asset_id": "as-wrong01"}
                    elif tname == "storyboard_status" and jid == "run-conflict-1":
                        sc = {"run_id": "run-other-99", "job_id": "run-conflict-1", "status": "completed", "asset_id": "as-wrong02"}
                    elif tname == "jobs_list":
                        sc = {
                            "jobs": [
                                {"job_id": "image-list-conflict", "run_id": "run-other", "status": "completed", "asset_id": "as-wrong03"},
                                {"job_id": "image-list-running", "status": "running", "asset_id": "as-mid04"},
                                {"job_id": "image-list-ok", "status": "completed", "asset_id": "as-listok05"},
                            ]
                        }
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"structuredContent": sc}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            srv = http.server.HTTPServer(("127.0.0.1", 0), ConflictMcpHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                mcp_url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                for bad_id in ("image-conflict-1", "run-conflict-1", "image-list-conflict"):
                    aid, err_c, _ = media_cli._resolve_asset_id_from_job(mcp_url, "tok-m11", bad_id)
                    self.assertEqual(aid, "", bad_id)
                    self.assertEqual(err_c, "asset_not_resolved", bad_id)
                aid_r, err_r, _ = media_cli._resolve_asset_id_from_job(mcp_url, "tok-m11", "image-list-running")
                self.assertEqual(aid_r, "")
                self.assertEqual(err_r, "job_not_completed")
                aid_ok, err_ok, _ = media_cli._resolve_asset_id_from_job(mcp_url, "tok-m11", "image-list-ok")
                self.assertEqual((aid_ok, err_ok), ("as-listok05", ""))
            finally:
                srv.shutdown()
                srv.server_close()

    def test_r4_h1_m11_m10_and_upload_tags_regressions(self):
        """R4 comprehensive regressions:
        - H1: stdin explicit null/empty/whitespace/non-str URL fails closed (never falls back to local gateway);
          endpoint.json explicit generation=null/empty/invalid fails closed; legacy compat without generation
          ONLY accepts `token` and unversioned `cfg-<dir_hash>`.
        - M11: director_status accepts `job_id` / `run_id` / `id` (shared validator with syncd), still rejects
          conflicting identity fields, and works under restricted director-only token scopes.
        - M10: JPEG rejects duplicate SOF and incomplete SOS component coverage across multi-component frames.
        - Tags: `--tags "a,b"` sends literal `a,b` in X-Tags / X-Media-Tags (comma never percent-encoded).
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_dir = base / "cfg-h1-r4"
            r1 = creds.save_credentials_to_keychain(
                "https://gw-local.example.com/mcp",
                "tok-local-r4",
                config_dir=cfg_dir,
                use_keychain=False,
            )
            gen1 = r1["generation"]

            # --- 1. H1: stdin JSON explicit null/empty/whitespace/non-str URL MUST raise CredentialError ---
            for bad_stdin in (
                json.dumps({"url": None, "token": "tok-stdin-null"}),
                json.dumps({"url": "", "token": "tok-stdin-empty"}),
                json.dumps({"url": "   \t ", "token": "tok-stdin-ws"}),
                json.dumps({"url": 12345, "token": "tok-stdin-int"}),
                json.dumps({"media_mcp_url": None, "token": "tok-stdin-mnull"}),
                json.dumps({"MEDIA_MCP_URL": "  ", "token": "tok-stdin-Mws"}),
            ):
                with self.assertRaises(creds.CredentialError, msg=f"explicit empty/null url must fail: {bad_stdin}"):
                    creds.resolve_credentials(
                        credentials_stdin=True,
                        stdin_stream=io.StringIO(bad_stdin),
                        config_dir=cfg_dir,
                        allow_keychain=False,
                        allow_host_settings=False,
                    )

            # Missing URL key in stdin JSON (token-only) STILL resolves configured local URL cleanly
            self.assertEqual(
                creds.resolve_credentials(
                    credentials_stdin=True,
                    stdin_stream=io.StringIO(json.dumps({"token": "tok-only-stdin"})),
                    config_dir=cfg_dir,
                    allow_keychain=False,
                    allow_host_settings=False,
                ),
                ("https://gw-local.example.com/mcp", "tok-only-stdin", "stdin"),
            )

            # --- 2. H1: endpoint.json generation=null & legacy compat restrictions ---
            ep_path = cfg_dir / "endpoint.json"
            kc_backend = "macos-keychain" if sys.platform == "darwin" else "linux-secret-tool"
            legacy_acct = creds.keychain_account_for_dir(cfg_dir)
            bad_ep_docs = [
                # Explicit generation: null MUST fail closed (never enter legacy compat!)
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": "file-0600", "generation": None, "token_file": f"token.{gen1}"},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": "file-0600", "generation": None, "token_file": "token"},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": kc_backend, "generation": None, "keychain_service": creds.KEYCHAIN_SERVICE, "keychain_account": f"{legacy_acct}-{gen1}"},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": kc_backend, "generation": None, "keychain_service": creds.KEYCHAIN_SERVICE, "keychain_account": legacy_acct},
                # Missing generation key (legacy compat) MUST reject generational token.<hex>, null token_file, and generational keychain account!
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": "file-0600", "token_file": f"token.{gen1}"},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": "file-0600", "token_file": None},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": "file-0600", "token_file": ""},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": kc_backend, "keychain_service": creds.KEYCHAIN_SERVICE, "keychain_account": f"{legacy_acct}-{gen1}"},
                {"schema_version": 2, "url": "https://gw-local.example.com/mcp", "token_backend": kc_backend, "keychain_service": creds.KEYCHAIN_SERVICE, "keychain_account": "cfg-000000000000"},
                # Explicit null url field alongside valid alias MUST fail closed
                {"schema_version": 2, "url": None, "media_mcp_url": "https://gw-local.example.com/mcp", "token_backend": "file-0600", "token_file": "token"},
            ]
            for bad_doc in bad_ep_docs:
                model.atomic_write_text(ep_path, json.dumps(bad_doc) + "\n", mode=0o600)
                cfg_res = creds.load_endpoint_config(cfg_dir)
                self.assertIsNotNone(cfg_res)
                self.assertFalse(cfg_res["valid"], f"should fail closed: {bad_doc}")
                self.assertEqual(
                    creds.resolve_credentials(config_dir=cfg_dir, allow_keychain=True, allow_host_settings=False),
                    ("", "", "none"),
                )

            # Legacy schema v2 without generation key STILL accepts unversioned `cfg-<dir_hash>` and `token`
            model.atomic_write_text(
                ep_path,
                json.dumps({
                    "schema_version": 2,
                    "url": "https://gw-local.example.com/mcp",
                    "token_backend": kc_backend,
                    "keychain_service": creds.KEYCHAIN_SERVICE,
                    "keychain_account": legacy_acct,
                }) + "\n",
                mode=0o600,
            )
            kc_ok = creds.load_endpoint_config(cfg_dir)
            self.assertIsNotNone(kc_ok)
            self.assertTrue(kc_ok["valid"], kc_ok)
            self.assertEqual(kc_ok["keychain_account"], legacy_acct)

            # --- 3. M11: director_status accepts job_id / run_id / id, rejects conflicts, works under restricted scopes ---
            self.assertTrue(media_cli._doc_matches_job_id({"job_id": "wf-dir-1"}, "wf-dir-1", tool_name="director_status"))
            self.assertTrue(media_cli._doc_matches_job_id({"run_id": "wf-dir-1"}, "wf-dir-1", tool_name="director_status"))
            self.assertTrue(media_cli._doc_matches_job_id({"id": "wf-dir-1"}, "wf-dir-1", tool_name="director_status"))
            self.assertTrue(media_cli._doc_matches_job_id({"job_id": "wf-dir-1", "run_id": "wf-dir-1"}, "wf-dir-1", tool_name="director_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"job_id": "wf-dir-1", "run_id": "wf-other-2"}, "wf-dir-1", tool_name="director_status"))
            self.assertFalse(media_cli._doc_matches_job_id({"job_id": "wf-other-2"}, "wf-dir-1", tool_name="director_status"))
            # syncd & media_cli share exact same validation helper
            self.assertTrue(syncd.status_doc_matches_target({"job_id": "director-9"}, "director-9", tool_name="director_status"))
            self.assertFalse(syncd.status_doc_matches_target({"job_id": "director-9", "run_id": "director-0"}, "director-9", tool_name="director_status"))

            dir_png = _make_png(8, 8, (10, 200, 30))
            dir_sha = hashlib.sha256(dir_png).hexdigest()
            captured_tags: list[dict[str, str | None]] = []

            class DirectorAndTagsHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or "0")
                    raw_body = self.rfile.read(n)
                    if self.path.startswith("/v1/assets/upload"):
                        captured_tags.append({
                            "x_tags": self.headers.get("X-Tags"),
                            "x_media_tags": self.headers.get("X-Media-Tags"),
                        })
                        resp = json.dumps({
                            "asset_id": "as-tags0001",
                            "mime": "image/png",
                            "width": 8,
                            "height": 8,
                            "size_bytes": len(raw_body),
                            "sha256": hashlib.sha256(raw_body).hexdigest(),
                        }).encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(resp)))
                        self.end_headers()
                        self.wfile.write(resp)
                        return

                    req = json.loads(raw_body.decode("utf-8"))
                    m = req.get("method")
                    if m == "initialize":
                        body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"protocolVersion": "2025-06-18"}}).encode()
                        self.send_response(200)
                        self.send_header("Mcp-Session-Id", "sess-dir-r4")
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
                    # Simulate restricted director-only token: workflow_status & jobs_list are FORBIDDEN!
                    if tname in ("workflow_status", "jobs_list"):
                        body = json.dumps({
                            "jsonrpc": "2.0",
                            "id": req["id"],
                            "result": {"isError": True, "content": [{"type": "text", "text": "forbidden: scope workflow.raw required"}]},
                        }).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)
                        return
                    if tname == "director_status" and targs.get("run_id") == "wf-dir-only-1":
                        # Real media-mcp contract: director_status(run_id=...) returns `job_id`!
                        sc = {"job_id": "wf-dir-only-1", "status": "completed", "final_asset_id": "as-dirfinal01"}
                    else:
                        sc = {}
                    body = json.dumps({"jsonrpc": "2.0", "id": req["id"], "result": {"structuredContent": sc}}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def do_GET(self):
                    if self.path == "/assets/as-dirfinal01":
                        self.send_response(200)
                        self.send_header("Content-Type", "image/png")
                        self.send_header("Content-Length", str(len(dir_png)))
                        self.send_header("X-Media-SHA256", dir_sha)
                        self.end_headers()
                        self.wfile.write(dir_png)
                        return
                    self.send_response(404)
                    self.end_headers()

            srv = http.server.HTTPServer(("127.0.0.1", 0), DirectorAndTagsHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                gw_url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                cfg_dir_tok = base / "cfg-dir-tok"
                creds.save_credentials_to_keychain(gw_url, "tok-dir-scope", config_dir=cfg_dir_tok, use_keychain=False)

                out_png = base / "fetched-dir.png"
                rc_f, res_f = media_cli.fetch_asset("wf-dir-only-1", out_path=out_png, config_dir=cfg_dir_tok)
                self.assertEqual(rc_f, 0, res_f)
                self.assertEqual(res_f["asset_id"], "as-dirfinal01")
                self.assertEqual(out_png.read_bytes(), dir_png)

                # --- 4. Multi-tag upload `--tags "a,b"` & `" e2e-probe , overnight "` preserve literal comma ---
                up_png = base / "tag-test.png"
                up_png.write_bytes(dir_png)
                rc_u1, res_u1 = media_cli.upload_file(up_png, tags="a,b", config_dir=cfg_dir_tok, notify_hud=False)
                self.assertEqual(rc_u1, 0, res_u1)
                rc_u2, res_u2 = media_cli.upload_file(up_png, tags=" e2e-probe , overnight ", config_dir=cfg_dir_tok, notify_hud=False)
                self.assertEqual(rc_u2, 0, res_u2)
                self.assertEqual(captured_tags[0], {"x_tags": "a,b", "x_media_tags": "a,b"})
                self.assertEqual(captured_tags[1], {"x_tags": "e2e-probe,overnight", "x_media_tags": "e2e-probe,overnight"})
            finally:
                srv.shutdown()
                srv.server_close()

            # --- 5. M10 Low: JPEG rejects duplicate SOF and partial SOS component coverage ---
            sof_3comp = (
                b"\xff\xc0"
                + struct.pack(">HBHHB", 17, 8, 16, 16, 3)
                + b"\x01\x11\x00\x02\x11\x01\x03\x11\x01"
            )
            sos_c1 = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x01\x00\x00\x3f\x00" + b"\x11\x22"
            sos_c2 = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x02\x00\x00\x3f\x00" + b"\x33\x44"
            sos_c3 = b"\xff\xda" + struct.pack(">H", 8) + b"\x01\x03\x00\x00\x3f\x00" + b"\x55\x66"
            sos_all3 = b"\xff\xda" + struct.pack(">H", 12) + b"\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00" + b"\xaa\xbb"

            # Partial scan (only comp 1 of 3) -> MUST fail
            p_partial1 = base / "partial-1of3.jpg"
            p_partial1.write_bytes(b"\xff\xd8" + sof_3comp + sos_c1 + b"\xff\xd9")
            r_p1 = media_cli.inspect_media_file(p_partial1)
            self.assertFalse(r_p1["ok"], r_p1)
            self.assertEqual(r_p1["error_code"], "corrupted_jpeg")

            # Partial scan (comps 1 & 2 of 3, missing 3) -> MUST fail
            p_partial2 = base / "partial-2of3.jpg"
            p_partial2.write_bytes(b"\xff\xd8" + sof_3comp + sos_c1 + sos_c2 + b"\xff\xd9")
            r_p2 = media_cli.inspect_media_file(p_partial2)
            self.assertFalse(r_p2["ok"], r_p2)
            self.assertEqual(r_p2["error_code"], "corrupted_jpeg")

            # Duplicate SOF -> MUST fail
            p_dupsof = base / "dup-sof.jpg"
            p_dupsof.write_bytes(b"\xff\xd8" + sof_3comp + sof_3comp + sos_all3 + b"\xff\xd9")
            r_ds = media_cli.inspect_media_file(p_dupsof)
            self.assertFalse(r_ds["ok"], r_ds)
            self.assertEqual(r_ds["error_code"], "corrupted_jpeg")

            # Multi-scan covering ALL 3 components -> MUST pass
            p_multi_ok = base / "multi-3of3.jpg"
            p_multi_ok.write_bytes(b"\xff\xd8" + sof_3comp + sos_c1 + sos_c2 + sos_c3 + b"\xff\xd9")
            r_mok = media_cli.inspect_media_file(p_multi_ok)
            self.assertTrue(r_mok["ok"], r_mok)
            self.assertEqual((r_mok["width"], r_mok["height"]), (16, 16))

            # Single interleaved scan covering ALL 3 components -> MUST pass
            p_inter_ok = base / "interleaved-3of3.jpg"
            p_inter_ok.write_bytes(b"\xff\xd8" + sof_3comp + sos_all3 + b"\xff\xd9")
            r_iok = media_cli.inspect_media_file(p_inter_ok)
            self.assertTrue(r_iok["ok"], r_iok)
            self.assertEqual((r_iok["width"], r_iok["height"]), (16, 16))

    def test_r5_h1_twoline_stdin_complex_tags_and_idempotency_metadata(self):
        """R5 regressions:
        - H1: 2-line stdin preserves exact line positions; empty/whitespace line 0 (URL) or line 1 (token)
          MUST fail closed with CredentialError (never collapse into 1-line token-only & bind local gateway).
        - Low: Complex upload tags (CJK, spaces, +, #) use ASCII-escaped JSON array (zero %XX),
          while simple pure-ASCII tags stay literal comma-separated `a,b`.
        - Idempotency-Key: Deterministic SHA-256 over (sha256, private, filename, note, normalized_tags)
          prevents 409 idempotency_conflict when re-uploading the same file with changed metadata.
        """
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cfg_dir = base / "cfg-r5"
            creds.save_credentials_to_keychain(
                "https://gw-local-r5.example.com/mcp",
                "tok-local-r5",
                config_dir=cfg_dir,
                use_keychain=False,
            )

            # --- 1. H1: Empty URL / empty token in 2-line stdin MUST raise CredentialError ---
            for bad_2line in (
                "\ntok-sneaky-1\n",
                "   \t\ntok-sneaky-2\n",
                "\r\ntok-sneaky-3",
                "\n\ntok-sneaky-4\n",
                "https://gw-remote.example.com/mcp\n\n",
                "https://gw-remote.example.com/mcp\n   \n",
                "https://gw-remote.example.com/mcp\n\ntok-after-blank\n",
            ):
                with self.assertRaises(creds.CredentialError, msg=f"2-line blank field must fail closed: {bad_2line!r}"):
                    creds.resolve_credentials(
                        credentials_stdin=True,
                        stdin_stream=io.StringIO(bad_2line),
                        config_dir=cfg_dir,
                        allow_keychain=False,
                        allow_host_settings=False,
                    )

            # Genuine single-line token-only stdin STILL resolves local URL cleanly
            for good_1line in ("tok-single-line-1", "tok-single-line-2\n", "  tok-single-line-3 \r\n"):
                u, t, src = creds.resolve_credentials(
                    credentials_stdin=True,
                    stdin_stream=io.StringIO(good_1line),
                    config_dir=cfg_dir,
                    allow_keychain=False,
                    allow_host_settings=False,
                )
                self.assertEqual((u, t, src), ("https://gw-local-r5.example.com/mcp", good_1line.strip(), "stdin"))

            # Genuine valid 2-line stdin binds explicitly to line-0 URL
            self.assertEqual(
                creds.resolve_credentials(
                    credentials_stdin=True,
                    stdin_stream=io.StringIO("https://gw-remote.example.com/mcp\ntok-remote-2line\n"),
                    config_dir=cfg_dir,
                    allow_keychain=False,
                    allow_host_settings=False,
                ),
                ("https://gw-remote.example.com/mcp", "tok-remote-2line", "stdin"),
            )

            # CLI `vagaa-hud auth --credentials-stdin` rejects empty-line-0 2-line stdin with exit 2
            hud_bin = str(PLUGIN_ROOT / "scripts" / "vagaa-hud")
            r_auth = subprocess.run(
                [hud_bin, "auth", "--credentials-stdin", "--config-dir", str(cfg_dir), "--no-keychain"],
                input="\ntok-empty-url-line\n",
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r_auth.returncode, 2, r_auth.stderr + r_auth.stdout)

            # --- 2 & 3. Complex tags JSON array (zero %XX) + strict server Idempotency-Key conflict check ---
            seen_idem_meta: dict[str, tuple[str, str, str, str]] = {}
            captured_uploads: list[dict[str, str | None]] = []

            class StrictIdemTagsHandler(http.server.BaseHTTPRequestHandler):
                def log_message(self, *args):
                    return

                def do_POST(self):
                    n = int(self.headers.get("Content-Length") or "0")
                    raw_body = self.rfile.read(n)
                    idem = self.headers.get("Idempotency-Key") or ""
                    x_tags = self.headers.get("X-Tags")
                    x_media_tags = self.headers.get("X-Media-Tags")
                    x_note = self.headers.get("X-Note") or ""
                    x_fn = self.headers.get("X-Filename") or ""
                    x_priv = self.headers.get("X-Private") or ""
                    captured_uploads.append({
                        "idem": idem,
                        "x_tags": x_tags,
                        "x_media_tags": x_media_tags,
                        "x_note": x_note,
                        "x_fn": x_fn,
                        "x_priv": x_priv,
                    })
                    # Mirror media-mcp upload_api.py: JSON array or comma split, NO percent-decoding!
                    if x_tags is not None:
                        if x_tags.startswith("["):
                            parsed_tags = json.loads(x_tags)
                        else:
                            parsed_tags = [t.strip() for t in x_tags.split(",") if t.strip()]
                        for t in parsed_tags:
                            if "%" in t:
                                err = json.dumps({"error": {"code": "invalid_argument", "message": f"bad tag {t}"}}).encode()
                                self.send_response(400)
                                self.send_header("Content-Type", "application/json")
                                self.send_header("Content-Length", str(len(err)))
                                self.end_headers()
                                self.wfile.write(err)
                                return
                        dedup_tags: list[str] = []
                        for t in parsed_tags:
                            tl = t.strip().lower()
                            if tl and tl not in dedup_tags:
                                dedup_tags.append(tl)
                        norm_tags_sig = json.dumps(dedup_tags)
                    else:
                        norm_tags_sig = "[]"

                    meta_sig = (x_priv, x_fn, x_note, norm_tags_sig)
                    replay = False
                    if idem in seen_idem_meta:
                        if seen_idem_meta[idem] != meta_sig:
                            err = json.dumps({"error": {"code": "idempotency_conflict", "message": "conflict"}}).encode()
                            self.send_response(409)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(err)))
                            self.end_headers()
                            self.wfile.write(err)
                            return
                        replay = True
                    else:
                        seen_idem_meta[idem] = meta_sig

                    resp = json.dumps({
                        "asset_id": "as-r5upload01",
                        "mime": "image/png",
                        "width": 8,
                        "height": 8,
                        "size_bytes": len(raw_body),
                        "sha256": hashlib.sha256(raw_body).hexdigest(),
                        "idempotent_replay": replay,
                    }).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(resp)))
                    self.end_headers()
                    self.wfile.write(resp)

            srv = http.server.HTTPServer(("127.0.0.1", 0), StrictIdemTagsHandler)
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                gw_url = f"http://127.0.0.1:{srv.server_address[1]}/mcp"
                cfg_up = base / "cfg-up-r5"
                creds.save_credentials_to_keychain(gw_url, "tok-up-r5", config_dir=cfg_up, use_keychain=False)

                same_png = _make_png(8, 8, (99, 120, 210))
                f1 = base / "sample-a.png"
                f2 = base / "sample-b.png"
                f1.write_bytes(same_png)
                f2.write_bytes(same_png)

                # Upload 1: complex CJK + space + '+' tags -> ASCII-escaped JSON array, zero %XX
                rc1, r1 = media_cli.upload_file(f1, tags="参考图, shot 1+2, #hero", note="v1", config_dir=cfg_up, notify_hud=False)
                self.assertEqual(rc1, 0, r1)
                self.assertFalse(r1.get("idempotent_replay", False))
                raw_hdr1 = captured_uploads[0]["x_tags"]
                self.assertIsNotNone(raw_hdr1)
                assert raw_hdr1 is not None
                self.assertEqual(raw_hdr1, captured_uploads[0]["x_media_tags"])
                self.assertTrue(raw_hdr1.isascii(), raw_hdr1)
                self.assertNotIn("%", raw_hdr1)
                self.assertTrue(raw_hdr1.startswith("["), raw_hdr1)
                self.assertEqual(json.loads(raw_hdr1), ["参考图", "shot 1+2", "#hero"])

                # Upload 2: identical file & metadata (with case/whitespace/dup tag normalization) -> exact same key & replay!
                rc2, r2 = media_cli.upload_file(f1, tags=" 参考图 , SHOT 1+2 , #HERO , 参考图 ", note=" v1 ", config_dir=cfg_up, notify_hud=False)
                self.assertEqual(rc2, 0, r2)
                self.assertTrue(r2.get("idempotent_replay"))
                self.assertEqual(captured_uploads[1]["idem"], captured_uploads[0]["idem"])

                # Upload 3: same file, DIFFERENT --tags (simple ASCII -> literal comma) -> NEW Idempotency-Key, NO 409!
                rc3, r3 = media_cli.upload_file(f1, tags="alpha,beta", note="v1", config_dir=cfg_up, notify_hud=False)
                self.assertEqual(rc3, 0, r3)
                self.assertEqual(captured_uploads[2]["x_tags"], "alpha,beta")
                self.assertNotEqual(captured_uploads[2]["idem"], captured_uploads[0]["idem"])

                # Upload 4: same file & tags, DIFFERENT --note -> NEW Idempotency-Key, NO 409!
                rc4, r4 = media_cli.upload_file(f1, tags="alpha,beta", note="v2", config_dir=cfg_up, notify_hud=False)
                self.assertEqual(rc4, 0, r4)
                self.assertNotEqual(captured_uploads[3]["idem"], captured_uploads[2]["idem"])

                # Upload 5: same bytes & tags & note, DIFFERENT filename -> NEW Idempotency-Key, NO 409!
                rc5, r5 = media_cli.upload_file(f2, tags="alpha,beta", note="v2", config_dir=cfg_up, notify_hud=False)
                self.assertEqual(rc5, 0, r5)
                self.assertNotEqual(captured_uploads[4]["idem"], captured_uploads[3]["idem"])

                # Upload 6: same file & tags & note, DIFFERENT --private -> NEW Idempotency-Key, NO 409!
                rc6, r6 = media_cli.upload_file(f1, tags="alpha,beta", note="v2", private=True, config_dir=cfg_up, notify_hud=False)
                self.assertEqual(rc6, 0, r6)
                self.assertNotEqual(captured_uploads[5]["idem"], captured_uploads[3]["idem"])
            finally:
                srv.shutdown()
                srv.server_close()


if __name__ == "__main__":
    unittest.main()
