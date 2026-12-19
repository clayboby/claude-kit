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

            # 4. Multiline plain prompt whose first line looks like /vagaa-media:hud MUST pass through untouched!
            ev_multiline = {
                "hook_event_name": "UserPromptSubmit",
                "prompt": "/vagaa-media:hud show\n顺便帮我解释一下上面这个命令怎么用",
            }
            r4 = subprocess.run(
                ["bash", str(SCRIPTS / "hud-expand.sh")],
                input=json.dumps(ev_multiline),
                env=env,
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(r4.returncode, 0)
            self.assertEqual(r4.stdout.strip(), "")

            # 5. Desktop browser env vars (DISPLAY / WAYLAND_DISPLAY / XDG_RUNTIME_DIR) stay in allowlist for Linux web launch
            hook_src = (SCRIPTS / "hud-expand.sh").read_text(encoding="utf-8")
            for vname in ("DISPLAY", "WAYLAND_DISPLAY", "XDG_RUNTIME_DIR", "BROWSER"):
                self.assertIn(vname, hook_src)

    def test_preflight_hud_wake_asset_notify_and_creds_unified_sema_dual_prefix_matrix(self) -> None:
        srv = _CountingStubServer()
        try:
            mcp_url = f"http://127.0.0.1:{srv.port}/mcp"
            with tempfile.TemporaryDirectory(prefix="vagaa_dual_matrix_") as td:
                cdir = Path(td) / "cache"
                # Case A: Authentic sema dual-prefix (SEMA_PLUGIN_ROOT + identical SEMA_* and CLAUDE_*)
                env_sema_dual = _clean_env(
                    {
                        "VAGAA_HUD_CACHE_DIR": str(cdir),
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

                # asset-notify.sh accepts authentic sema dual-prefix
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

                # hud-wake.sh accepts authentic sema dual-prefix and creates a valid scope dir
                wake_in = json.dumps(
                    {
                        "hook_event_name": "PostToolUse",
                        "tool_name": "mcp__plugin_vagaa-media_media__image_submit",
                        "tool_response": {"job_id": "img-dual01", "status": "queued"},
                    }
                )
                r_wk = subprocess.run(
                    ["bash", str(SCRIPTS / "hud-wake.sh")],
                    input=wake_in,
                    env=env_sema_dual,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r_wk.returncode, 0, r_wk.stderr)
                expected_scope = model.compute_scope_id(mcp_url, "tok-sema-dual-1234")
                self.assertTrue((cdir / "scopes" / expected_scope).is_dir())

                # hud/creds.py resolves cleanly under authentic sema dual-prefix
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

                # Case B: Conflicting values EVEN WITH SEMA_PLUGIN_ROOT present MUST fail closed across ALL 4 entrypoints!
                cdir_conflict = Path(td) / "cache-conflict"
                env_conflict_with_hint = _clean_env(
                    {
                        "VAGAA_HUD_CACHE_DIR": str(cdir_conflict),
                        "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-sema-a",
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-claude-b",
                    }
                )
                # Also test Case C: Identical values WITHOUT any sema host hint MUST fail closed across ALL 4 entrypoints!
                cdir_nohint = Path(td) / "cache-nohint"
                env_no_hint = _clean_env(
                    {
                        "VAGAA_HUD_CACHE_DIR": str(cdir_nohint),
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-same",
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": mcp_url,
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-same",
                    }
                )
                for label, bad_env, bad_cdir in (
                    ("conflict_with_hint", env_conflict_with_hint, cdir_conflict),
                    ("same_without_hint", env_no_hint, cdir_nohint),
                ):
                    hits_before = srv.discover_hits
                    r_p = subprocess.run(
                        ["bash", str(SCRIPTS / "preflight.sh")],
                        input="",
                        env=bad_env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(r_p.returncode, 0, label)
                    self.assertIn("多端插件环境变量冲突", r_p.stdout, label)
                    self.assertEqual(srv.discover_hits, hits_before, f"{label}: must send 0 HTTP requests")

                    r_a = subprocess.run(
                        ["bash", str(SCRIPTS / "asset-notify.sh")],
                        input=an_in,
                        env=bad_env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(r_a.returncode, 0, label)
                    self.assertEqual(r_a.stdout.strip(), "", f"{label}: asset-notify must stay silent on conflict")

                    r_w = subprocess.run(
                        ["bash", str(SCRIPTS / "hud-wake.sh")],
                        input=wake_in,
                        env=bad_env,
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    self.assertEqual(r_w.returncode, 0, label)
                    self.assertFalse((bad_cdir / "scopes").exists(), f"{label}: hud-wake must not create scope on conflict")

                    old_env = dict(os.environ)
                    try:
                        os.environ.clear()
                        os.environ.update(bad_env)
                        u, t, src, bad = creds._read_host_env_credentials(scrub_env=False)
                        self.assertTrue(bad, f"{label}: creds.py must fail closed")
                        self.assertEqual((u, t), ("", ""), label)
                    finally:
                        os.environ.clear()
                        os.environ.update(old_env)
        finally:
            srv.close()

    def test_interleaved_config_dirs_multi_client_atomic_uninstall_dir_mode_lock_and_size_cap(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vagaa_astra_r1_") as td:
            base = Path(td)
            home = base / "home"
            home.mkdir()
            cdir = base / "cache-1"
            cdir2 = base / "cache-2"

            # 1. Parent dir mode (0755) + file mode (0644) MUST BOTH be preserved across install & uninstall
            dir_a = base / "sema-cfg-a"
            dir_a.mkdir(mode=0o755)
            os.chmod(dir_a, 0o755)
            set_a = dir_a / "settings.json"
            orig_a = {"theme": "dark", "statusLine": {"type": "command", "command": "bar-a"}}
            set_a.write_text(json.dumps(orig_a) + "\n", encoding="utf-8")
            os.chmod(set_a, 0o644)

            dir_b = base / "sema-cfg-b"
            dir_b.mkdir(mode=0o750)
            os.chmod(dir_b, 0o750)
            set_b = dir_b / "settings.json"
            orig_b = {"theme": "light", "statusLine": {"type": "command", "command": "bar-b", "padding": 3}}
            set_b.write_text(json.dumps(orig_b) + "\n", encoding="utf-8")
            os.chmod(set_b, 0o644)

            old_home = os.environ.get("HOME")
            os.environ["HOME"] = str(home)
            try:
                # 2. Interleaved install A -> install B -> uninstall A -> uninstall B restores EXACT originals!
                cli.install_statusline(clients=["sema"], apply=True, settings_override={"sema": set_a}, cache_dir=cdir)
                cli.install_statusline(clients=["sema"], apply=True, settings_override={"sema": set_b}, cache_dir=cdir)
                self.assertEqual(stat.S_IMODE(os.stat(dir_a).st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(os.stat(set_a).st_mode), 0o644)
                self.assertEqual(stat.S_IMODE(os.stat(dir_b).st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(os.stat(set_b).st_mode), 0o644)

                cli.uninstall_statusline(clients=["sema"], apply=True, settings_override={"sema": set_a}, cache_dir=cdir)
                self.assertEqual(json.loads(set_a.read_text(encoding="utf-8")), orig_a)
                self.assertEqual(stat.S_IMODE(os.stat(dir_a).st_mode), 0o755)
                self.assertEqual(stat.S_IMODE(os.stat(set_a).st_mode), 0o644)
                # Uninstalling A MUST NOT delete B's restore journal!
                self.assertTrue(cli._install_meta_path(cdir, "sema", set_b).exists())

                cli.uninstall_statusline(clients=["sema"], apply=True, settings_override={"sema": set_b}, cache_dir=cdir)
                self.assertEqual(json.loads(set_b.read_text(encoding="utf-8")), orig_b)
                self.assertEqual(stat.S_IMODE(os.stat(dir_b).st_mode), 0o750)
                self.assertEqual(stat.S_IMODE(os.stat(set_b).st_mode), 0o644)

                # 3. Multi-client uninstall: if 2nd client (sema) is invalid JSONC, 1st client (claude) & its journal stay untouched!
                cc_dir = base / "cc-cfg"
                cc_dir.mkdir()
                cc_set = cc_dir / "settings.json"
                cc_set.write_text('{"keep": "cc"}\n', encoding="utf-8")
                cli.install_statusline(clients=["claude"], apply=True, settings_override={"claude": cc_set}, cache_dir=cdir)
                cc_installed_text = cc_set.read_text(encoding="utf-8")
                cc_meta = cli._install_meta_path(cdir, "claude", cc_set)
                self.assertTrue(cc_meta.exists())

                bad_sema = base / "sema-bad" / "settings.json"
                bad_sema.parent.mkdir()
                bad_sema.write_text('{\n // jsonc\n "a": 1,\n}\n', encoding="utf-8")
                with self.assertRaises(cli.SettingsWriteError):
                    cli.uninstall_statusline(
                        clients=["claude", "sema"],
                        apply=True,
                        settings_override={"claude": cc_set, "sema": bad_sema},
                        cache_dir=cdir,
                    )
                self.assertEqual(cc_set.read_text(encoding="utf-8"), cc_installed_text)
                self.assertTrue(cc_meta.exists())

                # 4. Shared lock is invariant across different VAGAA_HUD_CACHE_DIR / XDG_CACHE_HOME and symlinked parent dir!
                alias_dir = base / "sema-alias"
                os.symlink(dir_a, alias_dir)
                alias_set = alias_dir / "settings.json"
                old_vcache = os.environ.get("VAGAA_HUD_CACHE_DIR")
                old_xdg = os.environ.get("XDG_CACHE_HOME")
                try:
                    os.environ["VAGAA_HUD_CACHE_DIR"] = str(cdir)
                    os.environ["XDG_CACHE_HOME"] = str(base / "xdg1")
                    with cli._settings_install_lock(set_a, cache_dir=cdir) as lp1:
                        p1 = lp1
                    os.environ["VAGAA_HUD_CACHE_DIR"] = str(cdir2)
                    os.environ["XDG_CACHE_HOME"] = str(base / "xdg2")
                    with cli._settings_install_lock(alias_set, cache_dir=cdir2) as lp2:
                        p2 = lp2
                    self.assertEqual(p1, p2)
                    self.assertNotEqual(p1.parent, dir_a)
                finally:
                    if old_vcache is None:
                        os.environ.pop("VAGAA_HUD_CACHE_DIR", None)
                    else:
                        os.environ["VAGAA_HUD_CACHE_DIR"] = old_vcache
                    if old_xdg is None:
                        os.environ.pop("XDG_CACHE_HOME", None)
                    else:
                        os.environ["XDG_CACHE_HOME"] = old_xdg

                # 5. Near-2MiB compact JSON whose pretty-printed install would exceed 2 MiB MUST fail BEFORE creating .bak/journal!
                big_dir = base / "big-cfg"
                big_dir.mkdir()
                big_set = big_dir / "settings.json"
                # Compact JSON ~1.7 MiB of short keys expands to >2.3 MiB with indent=2
                big_obj = {f"k{i}": i for i in range(135000)}
                compact_raw = json.dumps(big_obj, separators=(",", ":"))
                self.assertLess(len(compact_raw.encode("utf-8")), cli._MAX_SETTINGS_BYTES)
                big_set.write_text(compact_raw, encoding="utf-8")
                cdir_big = base / "cache-big"
                with self.assertRaises(cli.SettingsWriteError) as ctx:
                    cli.install_statusline(clients=["sema"], apply=True, settings_override={"sema": big_set}, cache_dir=cdir_big)
                self.assertEqual(ctx.exception.code, "file_too_large")
                self.assertEqual([p.name for p in big_dir.iterdir()], ["settings.json"])
                self.assertFalse(cli._install_meta_path(cdir_big, "sema", big_set).exists())

                # 6. Multi-client uninstall: if 2nd client's restored output exceeds 2 MiB, 1st client & journal stay untouched!
                tramp_big = str(cli.trampoline_path(cdir))
                big_un_obj = {f"u{i}": i for i in range(135000)}
                big_un_obj["statusLine"] = {"type": "command", "command": tramp_big}
                big_un_raw = json.dumps(big_un_obj, separators=(",", ":"))
                self.assertLess(len(big_un_raw.encode("utf-8")), cli._MAX_SETTINGS_BYTES)
                big_un_set = base / "sema-big-un" / "settings.json"
                big_un_set.parent.mkdir()
                big_un_set.write_text(big_un_raw, encoding="utf-8")
                with self.assertRaises(cli.SettingsWriteError) as ctx_un:
                    cli.uninstall_statusline(
                        clients=["claude", "sema"],
                        apply=True,
                        settings_override={"claude": cc_set, "sema": big_un_set},
                        cache_dir=cdir,
                    )
                self.assertEqual(ctx_un.exception.code, "file_too_large")
                self.assertEqual(cc_set.read_text(encoding="utf-8"), cc_installed_text)
                self.assertTrue(cc_meta.exists())

                # 7. Legacy single-file journal WITHOUT settings_path is refused (never adopted or deleted);
                #    valid legacy journal WITH matching settings_path + client migrates cleanly!
                leg_dir = base / "sema-leg"
                leg_dir.mkdir()
                leg_set = leg_dir / "settings.json"
                leg_set.write_text(json.dumps({"statusLine": {"type": "command", "command": tramp_big}}) + "\n", encoding="utf-8")
                cdir_leg = base / "cache-leg"
                cdir_leg.mkdir()
                legacy_meta = cli._install_meta_path(cdir_leg, "sema", None)
                legacy_meta.write_text(
                    json.dumps({"schema_version": 4, "client": "sema", "installed_command": tramp_big, "original_statusLine": {"type": "command", "command": "stolen"}}),
                    encoding="utf-8",
                )
                doc_bad, path_bad = cli._load_install_meta_with_path(cdir_leg, "sema", leg_set)
                self.assertIsNone(doc_bad)
                self.assertIsNone(path_bad)
                self.assertTrue(legacy_meta.exists())

                # Valid legacy journal with matching canonical settings_path + client IS accepted and cleaned on uninstall
                legacy_meta.write_text(
                    json.dumps(
                        {
                            "schema_version": 4,
                            "client": "sema",
                            "settings_path": cli._canonical_settings_target(leg_set),
                            "installed_command": tramp_big,
                            "original_statusLine": {"type": "command", "command": "legit-bar"},
                            "has_original_statusLine": True,
                        }
                    ),
                    encoding="utf-8",
                )
                cli.uninstall_statusline(clients=["sema"], apply=True, settings_override={"sema": leg_set}, cache_dir=cdir_leg)
                self.assertEqual(json.loads(leg_set.read_text(encoding="utf-8"))["statusLine"], {"type": "command", "command": "legit-bar"})
                self.assertFalse(legacy_meta.exists())

                # 8. Large (>16 KiB) custom statusLine command journal round-trips cleanly across install & uninstall
                big_cmd_dir = base / "big-cmd-cfg"
                big_cmd_dir.mkdir()
                big_cmd_set = big_cmd_dir / "settings.json"
                long_orig = {"type": "command", "command": "echo " + ("x" * 10000)}
                big_cmd_set.write_text(json.dumps({"statusLine": long_orig}) + "\n", encoding="utf-8")
                cli.install_statusline(clients=["sema"], apply=True, settings_override={"sema": big_cmd_set}, cache_dir=cdir)
                cli.install_statusline(clients=["sema"], apply=True, settings_override={"sema": big_cmd_set}, cache_dir=cdir)
                meta_big_p = cli._install_meta_path(cdir, "sema", big_cmd_set)
                self.assertGreater(meta_big_p.stat().st_size, 16384)
                cli.uninstall_statusline(clients=["sema"], apply=True, settings_override={"sema": big_cmd_set}, cache_dir=cdir)
                self.assertEqual(json.loads(big_cmd_set.read_text(encoding="utf-8"))["statusLine"], long_orig)

                # 9. Duplicate canonical target across claude + sema is cleanly refused (duplicate_target)
                with self.assertRaises(cli.SettingsWriteError) as ctx_dup:
                    cli.install_statusline(
                        clients=["claude", "sema"],
                        apply=False,
                        settings_override={"claude": set_a, "sema": alias_set},
                        cache_dir=cdir,
                    )
                self.assertEqual(ctx_dup.exception.code, "duplicate_target")
                with self.assertRaises(cli.SettingsWriteError) as ctx_dup_u:
                    cli.uninstall_statusline(
                        clients=["claude", "sema"],
                        apply=False,
                        settings_override={"claude": set_a, "sema": alias_set},
                        cache_dir=cdir,
                    )
                self.assertEqual(ctx_dup_u.exception.code, "duplicate_target")

                # 10. creds.py parity: trailing whitespace diff, third non-cred AGY option, and SEMA_CONFIG_DIR override never pairs unbound token!
                old_env = dict(os.environ)
                try:
                    # Trailing whitespace mismatch must fail closed just like bash scripts
                    os.environ.clear()
                    os.environ.update(
                        _clean_env(
                            {
                                "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                                "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:8150/mcp",
                                "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-1",
                                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:8150/mcp ",
                                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-1",
                            }
                        )
                    )
                    _, _, _, bad_ws = creds._read_host_env_credentials(scrub_env=False)
                    self.assertTrue(bad_ws)

                    # Extra non-cred AGY option alongside sema+claude must fail closed just like bash scripts
                    os.environ.clear()
                    os.environ.update(
                        _clean_env(
                            {
                                "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                                "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:8150/mcp",
                                "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-1",
                                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:8150/mcp",
                                "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "tok-1",
                                "AGY_PLUGIN_OPTION_PROFILE": "lan",
                            }
                        )
                    )
                    _, _, _, bad_agy = creds._read_host_env_credentials(scrub_env=False)
                    self.assertTrue(bad_agy)

                    # SEMA_CONFIG_DIR / CLAUDE_CONFIG_DIR override without endpoint.json refuses unbound URL discovery
                    # First prove positive baseline with real `pluginOptions` schema in default ~/.sema/settings.json + legacy token file!
                    def_sema = home / ".sema"
                    def_sema.mkdir(exist_ok=True)
                    (def_sema / "settings.json").write_text(
                        json.dumps({"pluginOptions": {"vagaa-media": {"media_mcp_url": "https://default.example.com/mcp"}}}),
                        encoding="utf-8",
                    )
                    leg_cred_dir = base / "legacy-cred-cfg"
                    leg_cred_dir.mkdir()
                    tok_file = leg_cred_dir / "token"
                    tok_file.write_text("legacy-unbound-tok\n", encoding="utf-8")
                    os.chmod(tok_file, 0o600)

                    # Positive baseline: NO override -> resolves default ~/.sema/settings.json URL + legacy token
                    os.environ.clear()
                    os.environ.update(
                        _clean_env(
                            {
                                "HOME": str(home),
                                "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1",
                            }
                        )
                    )
                    u_base, t_base, src_base = creds.resolve_credentials(config_dir=leg_cred_dir, allow_keychain=False)
                    self.assertEqual(u_base, "https://default.example.com/mcp")
                    self.assertEqual(t_base, "legacy-unbound-tok")
                    self.assertEqual(src_base, "file-0600")

                    # With SEMA_CONFIG_DIR override pointing at another gateway, resolve_credentials MUST refuse unbound pairing!
                    alt_sm = base / "alt-sema-creds"
                    alt_sm.mkdir()
                    (alt_sm / "settings.json").write_text(
                        json.dumps({"pluginOptions": {"vagaa-media": {"media_mcp_url": "https://other.example.com/mcp"}}}),
                        encoding="utf-8",
                    )
                    os.environ.clear()
                    os.environ.update(
                        _clean_env(
                            {
                                "HOME": str(home),
                                "SEMA_CONFIG_DIR": str(alt_sm),
                                "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1",
                            }
                        )
                    )
                    self.assertEqual(creds.load_configured_url(config_dir=leg_cred_dir), "")
                    u_ovr, t_ovr, src_ovr = creds.resolve_credentials(config_dir=leg_cred_dir, allow_keychain=False)
                    self.assertEqual((u_ovr, t_ovr, src_ovr), ("", "", "none"))

                    # Explicit bound endpoint.json STILL works even when SEMA_CONFIG_DIR is overridden!
                    bound_dir = base / "bound-cred-cfg"
                    creds.save_credentials_to_keychain(
                        "https://bound.example.com/mcp",
                        "bound-tok-999",
                        config_dir=bound_dir,
                        use_keychain=False,
                    )
                    u_bnd, t_bnd, src_bnd = creds.resolve_credentials(config_dir=bound_dir, allow_keychain=False)
                    self.assertEqual(u_bnd, "https://bound.example.com/mcp")
                    self.assertEqual(t_bnd, "bound-tok-999")
                    self.assertEqual(src_bnd, "file-0600")
                finally:
                    os.environ.clear()
                    os.environ.update(old_env)

                # 11. CRLF file > 2 MiB raw bytes (even if LF-normalized < 2 MiB) MUST be rejected by raw-byte validator!
                crlf_dir = base / "crlf-cfg"
                crlf_dir.mkdir()
                crlf_set = crlf_dir / "settings.json"
                # 120,000 CRLF lines of `"a":1` -> raw > 2 MiB, LF-stripped < 2 MiB
                lines_payload = [f'"{i:06d}":1,' for i in range(172000)]
                lines_payload[-1] = lines_payload[-1].rstrip(",")
                crlf_raw = ("{\r\n" + "\r\n".join(lines_payload) + "\r\n}\r\n").encode("utf-8")
                self.assertGreater(len(crlf_raw), cli._MAX_SETTINGS_BYTES)
                self.assertLess(len(crlf_raw.replace(b"\r\n", b"\n")), cli._MAX_SETTINGS_BYTES)
                crlf_set.write_bytes(crlf_raw)
                with self.assertRaises(cli.SettingsWriteError) as ctx_crlf:
                    cli._validate_and_read_settings_raw(crlf_set)
                self.assertEqual(ctx_crlf.exception.code, "file_too_large")

                # 12. Fault injection: 2nd client write fails AND rollback of 1st client also fails -> raises rollback_failed + saves recovery snapshot!
                rb_c1_dir = base / "rb-c1"
                rb_c1_dir.mkdir()
                rb_c1 = rb_c1_dir / "settings.json"
                rb_c1.write_text('{"id": 1}\n', encoding="utf-8")
                rb_c2_dir = base / "rb-c2"
                rb_c2_dir.mkdir()
                rb_c2 = rb_c2_dir / "settings.json"
                rb_c2.write_text('{"id": 2}\n', encoding="utf-8")
                cdir_rb = base / "cache-rb"
                cli.install_statusline(
                    clients=["claude", "sema"],
                    apply=True,
                    settings_override={"claude": rb_c1, "sema": rb_c2},
                    cache_dir=cdir_rb,
                )
                rb_c1_orig_bytes = rb_c1.read_bytes()
                real_aw_u = cli._atomic_write_user_settings
                calls_rb = {"n": 0}

                def _fail_second_and_rollback(path: Path, text: str | bytes, *, mode: int = 0o600, **kwargs) -> None:
                    calls_rb["n"] += 1
                    if calls_rb["n"] == 1:
                        return real_aw_u(path, text, mode=mode, **kwargs)
                    raise OSError("ENOSPC simulated disk full")

                from unittest import mock as _mock

                with _mock.patch.object(cli, "_atomic_write_user_settings", side_effect=_fail_second_and_rollback):
                    with self.assertRaises(cli.SettingsWriteError) as ctx_rb:
                        cli.uninstall_statusline(
                            clients=["claude", "sema"],
                            apply=True,
                            settings_override={"claude": rb_c1, "sema": rb_c2},
                            cache_dir=cdir_rb,
                        )
                self.assertEqual(ctx_rb.exception.code, "rollback_failed")
                self.assertIn("回滚失败", str(ctx_rb.exception))
                rec_matches = list(cdir_rb.glob(f"uninstall-recovery-claude-{cli._settings_path_key(rb_c1)}-*.json"))
                self.assertEqual(len(rec_matches), 1)
                rec_file = rec_matches[0]
                self.assertEqual(rec_file.read_bytes(), rb_c1_orig_bytes)

                # Retry uninstall afterwards MUST NOT overwrite or delete the prior unresolved recovery snapshot!
                cli.uninstall_statusline(
                    clients=["sema"],
                    apply=True,
                    settings_override={"sema": rb_c2},
                    cache_dir=cdir_rb,
                )
                self.assertTrue(rec_file.exists())
                self.assertEqual(rec_file.read_bytes(), rb_c1_orig_bytes)

                # Multi-client install failure on 2nd client rolls back 1st client + journal cleanly!
                mi_c1 = base / "mi-c1" / "settings.json"
                mi_c1.parent.mkdir()
                mi_c1.write_text('{"id": "mi1"}\n', encoding="utf-8")
                mi_c2 = base / "mi-c2" / "settings.json"
                mi_c2.parent.mkdir()
                mi_c2.write_text('{"id": "mi2"}\n', encoding="utf-8")
                cdir_mi = base / "cache-mi"
                calls_mi = {"n": 0}

                def _fail_second_install(path: Path, text: str | bytes, *, mode: int = 0o600, **kwargs) -> None:
                    calls_mi["n"] += 1
                    if calls_mi["n"] == 2:
                        raise OSError("ENOSPC on 2nd install")
                    return real_aw_u(path, text, mode=mode, **kwargs)

                with _mock.patch.object(cli, "_atomic_write_user_settings", side_effect=_fail_second_install):
                    with self.assertRaises(OSError):
                        cli.install_statusline(
                            clients=["claude", "sema"],
                            apply=True,
                            settings_override={"claude": mi_c1, "sema": mi_c2},
                            cache_dir=cdir_mi,
                        )
                self.assertEqual(mi_c1.read_text(encoding="utf-8"), '{"id": "mi1"}\n')
                self.assertFalse(cli._install_meta_path(cdir_mi, "claude", mi_c1).exists())
                # Also verify failure during 2nd client's committed journal write rolls back BOTH clients cleanly!
                real_aw_meta = model.atomic_write_text
                committed_hits = {"n": 0}

                def _fail_second_committed(p: Path, text: str, mode: int = 0o600):
                    if p.name.startswith("install-meta-sema-") and '"committed"' in text:
                        committed_hits["n"] += 1
                        raise OSError("ENOSPC on 2nd committed journal")
                    return real_aw_meta(p, text, mode=mode)

                with _mock.patch.object(model, "atomic_write_text", side_effect=_fail_second_committed):
                    with self.assertRaises(OSError):
                        cli.install_statusline(
                            clients=["claude", "sema"],
                            apply=True,
                            settings_override={"claude": mi_c1, "sema": mi_c2},
                            cache_dir=cdir_mi,
                        )
                self.assertEqual(committed_hits["n"], 1)
                self.assertEqual(mi_c1.read_text(encoding="utf-8"), '{"id": "mi1"}\n')
                self.assertEqual(mi_c2.read_text(encoding="utf-8"), '{"id": "mi2"}\n')
                self.assertFalse(cli._install_meta_path(cdir_mi, "claude", mi_c1).exists())
                self.assertFalse(cli._install_meta_path(cdir_mi, "sema", mi_c2).exists())

                # 13. hud-wake.sh normalizes identical trailing-whitespace dual-prefix token across BOTH PostToolUse AND foreground wake!
                cdir_ws = base / "cache-ws-wake"
                ws_url = "http://127.0.0.1:1/mcp "
                ws_tok = "tok-ws-1234 "
                env_ws = _clean_env(
                    {
                        "VAGAA_HUD_CACHE_DIR": str(cdir_ws),
                        "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": ws_url,
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": ws_tok,
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": ws_url,
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": ws_tok,
                    }
                )
                wake_ev = json.dumps(
                    {
                        "hook_event_name": "PostToolUse",
                        "tool_name": "mcp__plugin_vagaa-media_media__image_submit",
                        "tool_response": {"job_id": "img-ws01", "status": "queued"},
                    }
                )
                r_ws = subprocess.run(
                    ["bash", str(SCRIPTS / "hud-wake.sh")],
                    input=wake_ev,
                    env=env_ws,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r_ws.returncode, 0, r_ws.stderr)
                expected_clean_scope = model.compute_scope_id(ws_url.strip(), ws_tok.strip())
                self.assertTrue((cdir_ws / "scopes" / expected_clean_scope).is_dir())
                # Also invoke explicit foreground wake (PreToolUse / SessionStart path) and verify active-scope matches EXACTLY!
                r_fg = subprocess.run(
                    ["bash", str(SCRIPTS / "hud-wake.sh"), "wake"],
                    input="{}",
                    env=env_ws,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r_fg.returncode, 0, r_fg.stderr)
                self.assertEqual(model.load_active_scope_id(cdir_ws), expected_clean_scope)

                # 14. hud-wake.sh rejects embedded newline in URL (zero scope created!) and accepts mixed-case scheme + `@` in proxy path!
                cdir_nl = base / "cache-nl-wake"
                env_nl = _clean_env(
                    {
                        "VAGAA_HUD_CACHE_DIR": str(cdir_nl),
                        "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:1/mcp\nspoofed-tok",
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "real-tok",
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:1/mcp\nspoofed-tok",
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "real-tok",
                    }
                )
                r_nl = subprocess.run(
                    ["bash", str(SCRIPTS / "hud-wake.sh"), "wake"],
                    input="{}",
                    env=env_nl,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r_nl.returncode, 0)
                self.assertFalse((cdir_nl / "scopes").exists())

                # Mixed-case scheme + leading/trailing spaces + `@` in reverse-proxy path works in BOTH wake AND preflight!
                cdir_mc = base / "cache-mc-wake"
                mc_url = "  HTTP://127.0.0.1:1/team@proxy/mcp  "
                mc_tok = "tok-mc-999"
                env_mc = _clean_env(
                    {
                        "VAGAA_HUD_CACHE_DIR": str(cdir_mc),
                        "SEMA_PLUGIN_ROOT": str(PLUGIN_DIR),
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": mc_url,
                        "SEMA_PLUGIN_OPTION_MEDIA_MCP_TOKEN": mc_tok,
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": mc_url,
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": mc_tok,
                    }
                )
                r_mc = subprocess.run(
                    ["bash", str(SCRIPTS / "hud-wake.sh"), "wake"],
                    input="{}",
                    env=env_mc,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r_mc.returncode, 0)
                self.assertEqual(model.load_active_scope_id(cdir_mc), model.compute_scope_id(mc_url, mc_tok))
                r_pre_mc = subprocess.run(
                    ["bash", str(SCRIPTS / "preflight.sh")],
                    input="",
                    env=env_mc,
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                self.assertEqual(r_pre_mc.returncode, 0)
                self.assertNotIn("not http(s)", r_pre_mc.stdout)
                self.assertNotIn("userinfo", r_pre_mc.stdout)

                # 15. uninstall_statusline rejects unsafe cache_dir=HOME BEFORE touching HOME perms or settings!
                os.chmod(home, 0o755)
                with self.assertRaises(ValueError):
                    cli.uninstall_statusline(
                        clients=["claude"],
                        apply=True,
                        settings_override={"claude": cc_set},
                        cache_dir=home,
                    )
                self.assertEqual(stat.S_IMODE(os.stat(home).st_mode), 0o755)
            finally:
                if old_home is None:
                    os.environ.pop("HOME", None)
                else:
                    os.environ["HOME"] = old_home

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

                def _clean_buf() -> str:
                    return re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07", "", buf.decode("utf-8", "replace"))

                try:
                    # Wait deterministically (up to 15s) for trust prompt or REPL readiness instead of fixed sleep
                    deadline = time.monotonic() + 15.0
                    handled_trust = False
                    while time.monotonic() < deadline and proc.poll() is None:
                        _drain(0.4)
                        txt = _clean_buf()
                        if not handled_trust and ("trust" in txt.lower() or "safety" in txt.lower()):
                            time.sleep(0.3)
                            _send(b"\x1b[B")
                            time.sleep(0.3)
                            _send(b"\r")
                            handled_trust = True
                            continue
                        if handled_trust and ("shift+tab" in txt.lower() or "engine" in txt.lower() or "❯" in txt):
                            # Wait a beat for REPL input loop to settle after banner
                            _drain(1.5)
                            break
                    self.assertIsNone(proc.poll(), f"sema exited early: {_clean_buf()[-1000:]}")
                    req_before = len(req_log)
                    _send(b"/vagaa-media:hud show --demo")
                    time.sleep(0.5)
                    _send(b"\r")
                    # Poll up to 8s for local hook panel render
                    p_deadline = time.monotonic() + 8.0
                    while time.monotonic() < p_deadline and proc.poll() is None:
                        _drain(0.3)
                        if "暗房监视器" in _clean_buf() and "blocked by hook" in _clean_buf():
                            break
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
