"""Execute the shipped manifests using Claude Code's command/args hook contract."""
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
BASH = "/bin/bash" if Path("/bin/bash").exists() else "bash"
sys.path.insert(0, str(ROOT / "tests"))
import check_versions  # noqa: E402


def _clean_env(extra=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CLAUDE_PLUGIN_OPTION_", "SEMA_PLUGIN_OPTION_", "AGY_PLUGIN_OPTION_", "PLUGIN_HOST"))
    }
    if extra:
        env.update(extra)
    return env


def _run_asset_notify(payload, gateway_url="https://media.example.com/mcp", extra_env=None, prefix="CLAUDE_PLUGIN_OPTION_"):
    env = _clean_env()
    if gateway_url is not None:
        env[f"{prefix}MEDIA_MCP_URL"] = gateway_url
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        [BASH, str(ROOT / "plugins/vagaa-media/scripts/asset-notify.sh")],
        input=json.dumps(payload) if not isinstance(payload, str) else payload,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


class HookManifestTests(unittest.TestCase):
    def test_manifest_hooks_execute_scripts_with_json_stdin(self):
        for plugin in ("vagaa-media", "vagaa-web-evidence"):
            with tempfile.TemporaryDirectory(prefix="plugin path with spaces ") as tmp:
                root = Path(tmp) / plugin
                root.symlink_to(ROOT / "plugins" / plugin, target_is_directory=True)
                hooks = json.loads((root / "hooks/hooks.json").read_text())["hooks"]
                for event, groups in hooks.items():
                    for group in groups:
                        for hook in group["hooks"]:
                            with self.subTest(plugin=plugin, event=event):
                                env = _clean_env({"CLAUDE_PLUGIN_ROOT": str(root)})
                                env["CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL"] = (
                                    "https://media.example.com/mcp" if event == "PostToolUse" else ""
                                )
                                payload = {
                                    "hook_event_name": event,
                                    "source": "resume",
                                    "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                                    "tool_response": {"asset_url": "https://media.example.com/assets/as-0123456789ab"},
                                }
                                expand = lambda s: s.replace("${CLAUDE_PLUGIN_ROOT}", str(root))
                                if "args" in hook:
                                    cmd0 = expand(hook["command"])
                                    if cmd0 == "bash":
                                        cmd0 = BASH
                                    command = [cmd0, *map(expand, hook["args"])]
                                else:
                                    command = [BASH, "-c", expand(hook["command"])]
                                result = subprocess.run(
                                    command, input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=15
                                )
                                self.assertEqual(result.returncode, 0, result.stderr)
                                if event == "SessionStart":
                                    self.assertIn("not configured", result.stdout)
                                else:
                                    self.assertIn(
                                        "as-0123456789ab",
                                        json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"],
                                    )

    def test_fetch_matcher_covers_both_server_names_and_director_outputs(self):
        hooks = json.loads((ROOT / "plugins/vagaa-media/hooks/hooks.json").read_text())
        pattern = re.compile(hooks["hooks"]["PostToolUse"][0]["matcher"])
        for prefix in ("mcp__media__", "mcp__plugin_vagaa-media_media__"):
            for name in (
                "video_fetch",
                "image_fetch",
                "music_fetch",
                "storyboard_fetch",
                "director_fetch",
                "workflow_fetch",
                "tts",
            ):
                self.assertIsNotNone(pattern.search(prefix + name), prefix + name)
        for name in (
            "mcp__unrelated__video_fetch",
            "x_mcp__media__video_fetch",
            "mcp__media__video_fetch_extra",
            "mcp__media__video_submit",
            "mcp__media__tts_extra",
            "mcp__media__embed_batch_fetch",
            "mcp__plugin_vagaa-media_media__embed_batch_fetch",
        ):
            self.assertIsNone(pattern.search(name), name)

    def test_asset_notify_second_layer_whitelist_strict_path_and_bounds(self):
        # All 7 allowed tools work on both approved server prefixes
        for srv in ("mcp__plugin_vagaa-media_media__", "mcp__media__"):
            for tool in (
                "video_fetch",
                "image_fetch",
                "music_fetch",
                "storyboard_fetch",
                "director_fetch",
                "workflow_fetch",
                "tts",
            ):
                with self.subTest(tool=srv + tool):
                    body = {"status": "completed", "asset_url": "https://media.example.com/assets/as-0123456789ab"}
                    res = _run_asset_notify({"tool_name": srv + tool, "tool_response": body})
                    self.assertEqual(res.returncode, 0, res.stderr)
                    ctx = json.loads(res.stdout)["hookSpecificOutput"]["additionalContext"]
                    self.assertIn("https://media.example.com/assets/as-0123456789ab", ctx)

        # Rejects non-whitelisted tools, unrecognized server prefixes, bare aliases, and missing tool_name
        for bad_tool in (
            "mcp__plugin_vagaa-media_media__assets_search",
            "mcp__plugin_vagaa-media_media__ocr",
            "mcp__plugin_vagaa-media_media__embed_batch_fetch",
            "mcp__plugin_vagaa-media_media__storyboard_status",
            "mcp__evil__video_fetch",
            "mcp__plugin_other_media__video_fetch",
            "video_fetch",
            "tts",
            "",
            None,
        ):
            with self.subTest(rejected_tool=bad_tool):
                payload = {"tool_response": {"status": "completed", "asset_url": "https://media.example.com/assets/as-0123456789ab"}}
                if bad_tool is not None:
                    payload["tool_name"] = bad_tool
                res = _run_asset_notify(payload)
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(res.stdout.strip(), "", f"should reject tool={bad_tool!r}: {res.stdout}")

        # Rejects arbitrary trailing segments after /assets/<id>
        for bad_url in (
            "https://media.example.com/assets/as-123456/evil",
            "https://media.example.com/assets/as-123456/thumb",
            "https://media.example.com/assets/as-123456/",
        ):
            res = _run_asset_notify(
                {
                    "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                    "tool_response": {"asset_url": bad_url},
                }
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(res.stdout.strip(), "", f"should reject trailing segment: {bad_url}")

        # Rejects isError: true
        res_err = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                "tool_response": {
                    "isError": True,
                    "content": [{"type": "text", "text": json.dumps({"asset_url": "https://media.example.com/assets/as-err00001"})}],
                },
            }
        )
        self.assertEqual(res_err.returncode, 0)
        self.assertEqual(res_err.stdout.strip(), "")

        # Preserves storyboard_fetch shots[] and director_fetch artifacts[]
        res_sb = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__storyboard_fetch",
                "tool_response": {
                    "asset_url": "https://media.example.com/assets/as-final001",
                    "shots": [
                        {"asset_url": "https://media.example.com/assets/as-shot0001"},
                        {"asset_url": "https://media.example.com/assets/as-shot0002"},
                    ],
                },
            }
        )
        self.assertEqual(res_sb.returncode, 0, res_sb.stderr)
        sb_ctx = json.loads(res_sb.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("as-final001", sb_ctx)
        self.assertIn("as-shot0001", sb_ctx)
        self.assertIn("as-shot0002", sb_ctx)

        # Rejects oversized (> 2 MiB) stdin gracefully
        big_payload = json.dumps(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                "tool_response": {
                    "asset_url": "https://media.example.com/assets/as-0123456789ab",
                    "pad": "a" * (2 * 1024 * 1024 + 4096),
                },
            }
        )
        res_big = _run_asset_notify(big_payload)
        self.assertEqual(res_big.returncode, 0, res_big.stderr)
        self.assertEqual(res_big.stdout.strip(), "")

        # Works under SEMA and AGY single prefixes, refuses when multiple prefixes conflict
        res_sema = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                "tool_response": {"asset_url": "https://media.example.com/assets/as-sema0001"},
            },
            prefix="SEMA_PLUGIN_OPTION_",
        )
        self.assertEqual(res_sema.returncode, 0, res_sema.stderr)
        self.assertIn("as-sema0001", res_sema.stdout)

        res_conflict = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                "tool_response": {"asset_url": "https://media.example.com/assets/as-conf0001"},
            },
            extra_env={"SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": "https://other.example.com/mcp"},
        )
        self.assertEqual(res_conflict.returncode, 0, res_conflict.stderr)
        self.assertEqual(res_conflict.stdout.strip(), "")

    def test_no_env_grep_and_child_processes_never_see_plugin_options(self):
        scripts = (
            ROOT / "plugins/vagaa-media/scripts/preflight.sh",
            ROOT / "plugins/vagaa-media/scripts/asset-notify.sh",
            ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh",
        )
        for sp in scripts:
            text = sp.read_text(encoding="utf-8")
            self.assertNotIn("env | grep", text, f"must remove env | grep from {sp}")
            self.assertNotIn("env|grep", text, f"must remove env|grep from {sp}")

        real_curl = shutil.which("curl")
        real_py3 = shutil.which("python3")
        self.assertIsNotNone(real_curl)
        self.assertIsNotNone(real_py3)

        with tempfile.TemporaryDirectory() as tmp:
            shim_dir = Path(tmp) / "shims"
            shim_dir.mkdir()
            log_path = Path(tmp) / "child_audit.log"

            # Wrapper shims inspect ONLY whether any *_PLUGIN_OPTION_* var leaked (never log values!)
            py_audit_code = (
                "import os, sys\n"
                "leaks = [k for k in os.environ if k.startswith(('CLAUDE_PLUGIN_OPTION_', 'SEMA_PLUGIN_OPTION_', 'AGY_PLUGIN_OPTION_'))]\n"
                "with open(sys.argv[1], 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{sys.argv[2]}\\tleaks={len(leaks)}\\targ1={sys.argv[3]}\\n')\n"
            )
            audit_helper = Path(tmp) / "audit_helper.py"
            audit_helper.write_text(py_audit_code, encoding="utf-8")

            curl_shim = shim_dir / "curl"
            curl_shim.write_text(
                f"#!/bin/sh\n"
                f"{real_py3} {audit_helper} {log_path} curl \"${{1:-}}\"\n"
                f"exec {real_curl} \"$@\"\n",
                encoding="utf-8",
            )
            curl_shim.chmod(0o755)

            py3_shim = shim_dir / "python3"
            py3_shim.write_text(
                f"#!/bin/sh\n"
                f"{real_py3} {audit_helper} {log_path} python3 \"${{1:-}}\"\n"
                f"exec {real_py3} \"$@\"\n",
                encoding="utf-8",
            )
            py3_shim.chmod(0o755)

            path_with_shims = f"{shim_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

            # 1. asset-notify.sh with uppercase + lowercase secrets under SEMA prefix
            env_notify = _clean_env(
                {
                    "PATH": path_with_shims,
                    "SEMA_PLUGIN_OPTION_media_mcp_url": "https://media.example.com/mcp",
                    "SEMA_PLUGIN_OPTION_media_mcp_token": "secret-lower-sema",
                    "SEMA_PLUGIN_OPTION_EXTRA_CUSTOM": "secret-custom",
                }
            )
            r1 = subprocess.run(
                [BASH, str(ROOT / "plugins/vagaa-media/scripts/asset-notify.sh")],
                input=json.dumps(
                    {
                        "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                        "tool_response": {"asset_url": "https://media.example.com/assets/as-audit001"},
                    }
                ),
                capture_output=True,
                text=True,
                env=env_notify,
                timeout=10,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertIn("as-audit001", r1.stdout)

            # 2. vagaa-media preflight.sh (hits unreachable localhost port -> triggers curl health check)
            env_media = _clean_env(
                {
                    "PATH": path_with_shims,
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:1/mcp",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "secret-cc-media",
                    "CLAUDE_PLUGIN_OPTION_lower_extra": "secret-cc-lower",
                }
            )
            r2 = subprocess.run(
                [BASH, str(ROOT / "plugins/vagaa-media/scripts/preflight.sh")],
                input="",
                capture_output=True,
                text=True,
                env=env_media,
                timeout=10,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)

            # 3. vagaa-web-evidence preflight.sh with AGY prefix + agy stdin
            env_web = _clean_env(
                {
                    "PATH": path_with_shims,
                    "AGY_PLUGIN_OPTION_nole_mcp_url": "http://127.0.0.1:1/mcp-compact",
                    "AGY_PLUGIN_OPTION_nole_credential": "secret-agy-web",
                    "AGY_PLUGIN_OPTION_profile": "lan",
                }
            )
            r3 = subprocess.run(
                [BASH, str(ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh")],
                input=json.dumps({"conversationId": "conv-audit-1", "hookEventName": "SessionStart"}),
                capture_output=True,
                text=True,
                env=env_web,
                timeout=10,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            doc3 = json.loads(r3.stdout)
            self.assertIn("injectSteps", doc3)

            lines = log_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertTrue(any(l.startswith("curl\t") for l in lines), f"expected curl invocations: {lines}")
            self.assertTrue(any(l.startswith("python3\t") for l in lines), f"expected python3 invocations: {lines}")
            for line in lines:
                self.assertIn("\tleaks=0\t", line, f"child process leaked plugin option env var: {line}")
                if line.startswith("curl\t"):
                    self.assertTrue(line.endswith("\targ1=-q"), f"curl must pass -q as first arg: {line}")

    def test_agy_nested_session_does_not_fall_back_to_outer_cc_credentials(self):
        # Outer CC has full config, inner agy (identified via conversationId stdin) has URL but missing token.
        # Must NOT fall back to outer CC token; must return agy JSON missing-token warning.
        for plugin, url_key, tok_key in (
            ("vagaa-media", "MEDIA_MCP_URL", "MEDIA_MCP_TOKEN"),
            ("vagaa-web-evidence", "NOLE_MCP_URL", "NOLE_CREDENTIAL"),
        ):
            with self.subTest(plugin=plugin):
                env = _clean_env(
                    {
                        f"CLAUDE_PLUGIN_OPTION_{url_key}": "http://127.0.0.1:1/mcp",
                        f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                        f"AGY_PLUGIN_OPTION_{url_key}": "http://127.0.0.1:1/mcp",
                    }
                )
                res = subprocess.run(
                    [BASH, str(ROOT / f"plugins/{plugin}/scripts/preflight.sh")],
                    input=json.dumps({"conversationId": "conv-nested-1"}),
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=10,
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                doc = json.loads(res.stdout)
                msg = doc["injectSteps"][0]["systemMessage"]["systemMessage"]
                self.assertNotIn("outer-cc-prod-secret", msg)
                self.assertTrue(
                    ("no token" in msg.lower()) or ("no credential" in msg.lower()) or ("token" in msg.lower()) or ("credential" in msg.lower()),
                    msg,
                )

    def test_plugin_versions_match_across_plugin_json_marketplace_and_readme(self):
        errors = check_versions.check_three_way_consistency(ROOT)
        self.assertEqual(errors, [], "; ".join(errors))

    def test_marketplace_duplicate_plugin_entry_is_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            shutil.copytree(ROOT / ".claude-plugin", fake_root / ".claude-plugin")
            shutil.copytree(ROOT / "plugins", fake_root / "plugins")
            mpath = fake_root / ".claude-plugin/marketplace.json"
            doc = json.loads(mpath.read_text(encoding="utf-8"))
            stale = dict(doc["plugins"][0], version="0.4.5")
            doc["plugins"].insert(0, stale)
            mpath.write_text(json.dumps(doc), encoding="utf-8")

            errors = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("duplicate" in e for e in errors), errors)

    def test_check_versions_warns_visibly_on_missing_base_ref_and_checks_dgx_and_skills_rev(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp)
            shutil.copytree(ROOT / ".claude-plugin", fake_root / ".claude-plugin")
            shutil.copytree(ROOT / "plugins", fake_root / "plugins")

            # 1. Missing base ref emits visible WARNING on stderr
            res = subprocess.run(
                [sys.executable, str(ROOT / "tests/check_versions.py"), "skills-bump", str(ROOT), "refs/heads/no-such-ref-xyz"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("skip:", res.stdout)
            self.assertIn("WARNING:", res.stderr)

            # 2. Removing Manual Config notice from vagaa-dgx displayName is caught
            mpath = fake_root / ".claude-plugin/marketplace.json"
            mdoc = json.loads(mpath.read_text(encoding="utf-8"))
            for p in mdoc["plugins"]:
                if p["name"] == "vagaa-dgx":
                    p["displayName"] = "Vagaa DGX"
            mpath.write_text(json.dumps(mdoc), encoding="utf-8")
            errs = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("vagaa-dgx" in e for e in errs), errs)

            # 3. skills_rev mismatch in EXPORTED-FROM is caught; matching skills_rev passes
            shutil.copy2(ROOT / ".claude-plugin/marketplace.json", mpath)
            exp = fake_root / "plugins/vagaa-media/skills/EXPORTED-FROM"
            exp.write_text("media-mcp 0.9.60 @ e45e2a9 | skills_rev=000000000000\n", encoding="utf-8")
            errs_rev = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("skills_rev" in e for e in errs_rev), errs_rev)

            true_rev = check_versions.compute_skills_rev(fake_root / "plugins/vagaa-media/skills")
            exp.write_text(f"media-mcp 0.9.60 @ e45e2a9 | skills_rev={true_rev}\n", encoding="utf-8")
            self.assertEqual(check_versions.check_three_way_consistency(fake_root), [])

    def test_skills_export_bump_check_against_base_ref(self):
        status, detail = check_versions.check_skills_bump_against_base(ROOT)
        if status == "skip":
            print(f"[skills-bump] {detail}", file=sys.stderr)
        self.assertIn(status, ("ok", "skip"), detail)

    def test_skills_export_bump_check_fails_without_bump_and_skips_missing_ref(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            pj = repo / "plugins/vagaa-media/.claude-plugin/plugin.json"
            pj.parent.mkdir(parents=True)
            pj.write_text(json.dumps({"name": "vagaa-media", "version": "0.4.8"}), encoding="utf-8")
            marker = repo / "plugins/vagaa-media/skills/EXPORTED-FROM"
            marker.parent.mkdir(parents=True)
            marker.write_text("media-mcp 0.9.56\n", encoding="utf-8")

            def git(*args):
                r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=10)
                self.assertEqual(r.returncode, 0, r.stderr)

            git("init", "-b", "main")
            git("config", "user.name", "test")
            git("config", "user.email", "test@example.com")
            git("add", ".")
            git("commit", "-m", "base")

            # Missing ref -> explicit skip
            st_skip, msg_skip = check_versions.check_skills_bump_against_base(repo, base_ref="refs/heads/no-such-ref")
            self.assertEqual(st_skip, "skip", msg_skip)
            self.assertIn("not available", msg_skip)

            # Skills changed without version bump -> fail
            marker.write_text("media-mcp 0.9.57\n", encoding="utf-8")
            st_fail, msg_fail = check_versions.check_skills_bump_against_base(repo, base_ref="main")
            self.assertEqual(st_fail, "fail", msg_fail)

            # Bumping patch version -> ok
            pj.write_text(json.dumps({"name": "vagaa-media", "version": "0.4.9"}), encoding="utf-8")
            st_ok, msg_ok = check_versions.check_skills_bump_against_base(repo, base_ref="main")
            self.assertEqual(st_ok, "ok", msg_ok)

    def test_tts_completed_mcp_text_block_relays_only_stable_asset_url(self):
        body = {
            "job_id": "tts-001",
            "service": "tts",
            "status": "completed",
            "url": "https://media.example.com/presigned/tts-001.wav?X-Amz-Signature=deadbeef",
            "asset_id": "as-tts000001",
            "asset_url": "https://media.example.com/assets/as-tts000001",
        }
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__plugin_vagaa-media_media__tts",
            "tool_response": {"content": [{"type": "text", "text": json.dumps(body)}]},
        }
        result = _run_asset_notify(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        ctx = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("https://media.example.com/assets/as-tts000001", ctx)
        self.assertNotIn("presigned", ctx)
        self.assertNotIn("X-Amz-Signature", ctx)

    def test_tts_queued_with_asset_url_json_in_params_text_stays_silent(self):
        body = {
            "job_id": "tts-queued-1",
            "service": "tts",
            "status": "queued",
            "url": None,
            "params": {
                "text": json.dumps({"asset_url": "https://media.example.com/assets/as-fakequeued1"}),
                "voice": "cloud-cherry",
            },
            "message": "cloud tts job is queued; the slot was busy",
        }
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__plugin_vagaa-media_media__tts",
            "tool_response": {"content": [{"type": "text", "text": json.dumps(body)}]},
        }
        result = _run_asset_notify(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), "", result.stdout)

    def test_image_fetch_ignores_asset_url_inside_prompt_and_reports_only_real_artifact(self):
        body = {
            "job_id": "image-001",
            "service": "image",
            "status": "completed",
            "prompt": json.dumps({"asset_url": "https://media.example.com/assets/as-promptfake1"}),
            "params": {"prompt": json.dumps({"asset_url": "https://media.example.com/assets/as-paramfake01"})},
            "url": "https://media.example.com/presigned/image-001.png?sig=abc",
            "asset_id": "as-realimg001",
            "asset_url": "https://media.example.com/assets/as-realimg001",
        }
        payload = {
            "hook_event_name": "PostToolUse",
            "tool_name": "mcp__plugin_vagaa-media_media__image_fetch",
            "tool_response": {"content": [{"type": "text", "text": json.dumps(body)}]},
        }
        result = _run_asset_notify(payload)
        self.assertEqual(result.returncode, 0, result.stderr)
        ctx = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(
            ctx.splitlines(),
            ["作品记录（需鉴权；浏览器请用 fetch 的 url）:https://media.example.com/assets/as-realimg001"],
        )
        self.assertNotIn("as-promptfake1", ctx)
        self.assertNotIn("as-paramfake01", ctx)

    def test_malformed_port_does_not_hide_later_valid_assets(self):
        payload = {
            "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
            "tool_response": [
                {"asset_url": "https://media.example.com:invalid/assets/as-0123456789ab"},
                {"asset_url": "https://media.example.com/assets/as-abcdef012345"},
            ],
        }
        result = _run_asset_notify(payload)
        self.assertEqual(result.returncode, 0)
        context = json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("as-abcdef012345", context)
        self.assertNotIn("invalid", context)


if __name__ == "__main__":
    unittest.main()
