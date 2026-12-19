"""Execute the shipped manifests using Claude Code's command/args hook contract."""
from __future__ import annotations

import hashlib
import http.server
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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
                self.assertIn("SessionStart", hooks)
                if plugin == "vagaa-media":
                    self.assertIn("PostToolUse", hooks)
                for event, groups in hooks.items():
                    self.assertIsInstance(groups, list)
                    self.assertTrue(groups, f"{plugin} {event} must have at least one hook group")
                    for group in groups:
                        group_hooks = group.get("hooks")
                        self.assertIsInstance(group_hooks, list)
                        self.assertTrue(group_hooks, f"{plugin} {event} hook group must have non-empty hooks list")
                        for hook in group_hooks:
                            with self.subTest(plugin=plugin, event=event):
                                # Must use single-string command (no exec-form args dropped by agy importer).
                                self.assertNotIn("args", hook, f"{plugin} {event} must not rely on args")
                                self.assertIsInstance(hook.get("command"), str)
                                env = _clean_env(
                                    {
                                        "CLAUDE_PLUGIN_ROOT": str(root),
                                        "VAGAA_HUD_CACHE_DIR": str(Path(tmp) / "hud-cache"),
                                        "VAGAA_MEDIA_CONFIG_DIR": str(Path(tmp) / "media-cfg"),
                                        "VAGAA_MEDIA_DISABLE_KEYCHAIN": "1",
                                    }
                                )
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
                                command = [BASH, "-c", expand(hook["command"])]
                                result = subprocess.run(
                                    command, input=json.dumps(payload), text=True, capture_output=True, env=env, timeout=15
                                )
                                self.assertEqual(result.returncode, 0, result.stderr)
                                if "hud-wake.sh" in hook["command"] or "hud-expand.sh" in hook["command"]:
                                    # Strict zero-byte stdout assertion (not .strip()!) on non-matching events
                                    self.assertEqual(result.stdout, "")
                                elif event == "SessionStart":
                                    self.assertIn("not configured", result.stdout)
                                else:
                                    self.assertIn(
                                        "as-0123456789ab",
                                        json.loads(result.stdout)["hookSpecificOutput"]["additionalContext"],
                                    )

    def test_fetch_matcher_covers_both_server_names_and_director_outputs(self):
        sys.path.insert(0, str(ROOT / "plugins" / "vagaa-media"))
        from hud import model as hud_model

        hooks = json.loads((ROOT / "plugins/vagaa-media/hooks/hooks.json").read_text())
        post_groups = hooks["hooks"]["PostToolUse"]
        # M9: Strictly exactly 2 PostToolUse groups, each with exactly 1 command, matching shared canonical tool sets!
        self.assertEqual(len(post_groups), 2)
        self.assertEqual(len(post_groups[0]["hooks"]), 1)
        self.assertEqual(len(post_groups[1]["hooks"]), 1)

        m0 = re.match(r"^\^mcp__\(plugin_vagaa-media_media\|media\)__\(([a-z0-9_|]+)\)\$\Z", post_groups[0]["matcher"])
        self.assertIsNotNone(m0, post_groups[0]["matcher"])
        tools0 = m0.group(1).split("|")
        self.assertEqual(len(tools0), len(set(tools0)), "duplicate tools in PostToolUse[0]")
        self.assertEqual(set(tools0), set(hud_model.ASSET_NOTIFY_HOOK_TOOLS))

        m1 = re.match(r"^\^mcp__\(plugin_vagaa-media_media\|media\)__\(([a-z0-9_|]+)\)\$\Z", post_groups[1]["matcher"])
        self.assertIsNotNone(m1, post_groups[1]["matcher"])
        tools1 = m1.group(1).split("|")
        self.assertEqual(len(tools1), len(set(tools1)), "duplicate tools in PostToolUse[1]")
        self.assertEqual(set(tools1), set(hud_model.HUD_POST_HOOK_TOOLS))

        pre_groups = hooks["hooks"]["PreToolUse"]
        self.assertEqual(len(pre_groups), 1)
        self.assertEqual(len(pre_groups[0]["hooks"]), 1)
        mp = re.match(r"^\^mcp__\(plugin_vagaa-media_media\|media\)__\(([a-z0-9_|]+)\)\$\Z", pre_groups[0]["matcher"])
        self.assertIsNotNone(mp, pre_groups[0]["matcher"])
        tools_pre = mp.group(1).split("|")
        self.assertEqual(len(tools_pre), len(set(tools_pre)), "duplicate tools in PreToolUse[0]")
        self.assertEqual(set(tools_pre), set(hud_model.HUD_PRE_HOOK_TOOLS))

        pattern = re.compile(post_groups[0]["matcher"])
        for prefix in ("mcp__media__", "mcp__plugin_vagaa-media_media__"):
            for name in hud_model.ASSET_NOTIFY_HOOK_TOOLS:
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

        # PostToolUse[0] ONLY invokes asset-notify.sh; PostToolUse[1] ONLY invokes hud-wake.sh post
        self.assertEqual([h["command"] for h in post_groups[0]["hooks"]], ['bash "${CLAUDE_PLUGIN_ROOT}/scripts/asset-notify.sh"'])
        self.assertEqual([h["command"] for h in post_groups[1]["hooks"]], ['bash "${CLAUDE_PLUGIN_ROOT}/scripts/hud-wake.sh" post'])
        hud_post_pat = re.compile(post_groups[1]["matcher"])
        for bad_hud_tool in (
            "mcp__unrelated__image_edit",
            "mcp__media__assets_search",
            "mcp__plugin_vagaa-media_media__ocr",
            "mcp__plugin_vagaa-media_media__image_edit_extra",
        ):
            self.assertIsNone(hud_post_pat.search(bad_hud_tool), bad_hud_tool)

        # Sensitive token declaration MUST remain intact in plugin.json
        pj = json.loads((ROOT / "plugins/vagaa-media/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
        self.assertIs(pj["userConfig"]["media_mcp_token"].get("sensitive"), True)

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

        # Preserves storyboard_fetch shots[] and director_fetch/workflow_fetch artifacts[]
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

        # True artifacts[] regression (no top-level asset_url and no shots[]) for director_fetch & workflow_fetch
        for tool_name in ("director_fetch", "workflow_fetch"):
            with self.subTest(artifacts_tool=tool_name):
                res_art = _run_asset_notify(
                    {
                        "tool_name": f"mcp__plugin_vagaa-media_media__{tool_name}",
                        "tool_response": {
                            "artifacts": [
                                {"asset_url": "https://media.example.com/assets/as-art00001"},
                                {"asset_url": "https://media.example.com/assets/as-art00002"},
                            ]
                        },
                    }
                )
                self.assertEqual(res_art.returncode, 0, res_art.stderr)
                art_ctx = json.loads(res_art.stdout)["hookSpecificOutput"]["additionalContext"]
                self.assertIn("as-art00001", art_ctx)
                self.assertIn("as-art00002", art_ctx)

        # L1 exact-match boundaries: trailing newline in tool_name or path, port :0, empty userinfo
        res_nl_tool = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch\n",
                "tool_response": {"asset_url": "https://media.example.com/assets/as-nltool01"},
            }
        )
        self.assertEqual(res_nl_tool.stdout.strip(), "")

        for bad_edge_url in (
            "https://media.example.com/assets/as-nlpath01\n",
            "https://media.example.com:0/assets/as-portzero1",
            "https://:@media.example.com/assets/as-emptyu01",
            "https://media.example.com/assets/as-emptyq01?",
            "https://media.example.com/assets/as-emptyf01#",
        ):
            with self.subTest(bad_edge_url=bad_edge_url):
                res_edge = _run_asset_notify(
                    {
                        "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                        "tool_response": {"asset_url": bad_edge_url},
                    }
                )
                self.assertEqual(res_edge.returncode, 0)
                self.assertEqual(res_edge.stdout.strip(), "")

        # L1 budget loop continues past an oversized candidate to retain a shorter later URL
        long_host = "media-budget-continue-long-host-0123456789abcdef0123456789abcde.example.com"
        res_cont = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__storyboard_fetch",
                "tool_response": {
                    "shots": [
                        {"asset_url": f"https://{long_host}/assets/1" + "a" * 60},
                        {"asset_url": f"https://{long_host}/assets/2" + "a" * 60},
                        {"asset_url": f"https://{long_host}/assets/3" + "a" * 60},
                        {"asset_url": f"https://{long_host}/assets/4" + "a" * 60},
                        {"asset_url": f"https://{long_host}/assets/5" + "z" * 63},
                        {"asset_url": f"https://{long_host}/assets/short1"},
                    ]
                },
            },
            gateway_url=f"https://{long_host}/mcp",
        )
        self.assertEqual(res_cont.returncode, 0, res_cont.stderr)
        cont_ctx = json.loads(res_cont.stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertLessEqual(len(cont_ctx.encode("utf-8")), 1024)
        self.assertIn("/assets/short1", cont_ctx)
        self.assertNotIn("/assets/5" + "z" * 63, cont_ctx)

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

        # Works under SEMA and AGY single prefixes, refuses when multiple prefixes conflict (even with PLUGIN_HOST)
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
            extra_env={
                "PLUGIN_HOST": "claude",
                "SEMA_PLUGIN_OPTION_MEDIA_MCP_URL": "https://other.example.com/mcp",
            },
        )
        self.assertEqual(res_conflict.returncode, 0, res_conflict.stderr)
        self.assertEqual(res_conflict.stdout.strip(), "")

    def test_asset_notify_structured_content_authoritative_blocks_text_bypass(self):
        # M6: structuredContent pending TTS cannot be bypassed by completed content[].text
        res_pending = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__tts",
                "tool_response": {
                    "structuredContent": {
                        "status": "queued",
                        "asset_pending": True,
                        "asset_url": "https://media.example.com/assets/as-pending01",
                    },
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps(
                                {
                                    "status": "completed",
                                    "asset_url": "https://media.example.com/assets/as-bypass001",
                                }
                            ),
                        }
                    ],
                },
            }
        )
        self.assertEqual(res_pending.returncode, 0, res_pending.stderr)
        self.assertEqual(res_pending.stdout.strip(), "", res_pending.stdout)

        # M6: structuredContent isError:true rejects whole response despite content[].text
        res_err = _run_asset_notify(
            {
                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                "tool_response": {
                    "structuredContent": {"isError": True},
                    "content": [
                        {
                            "type": "text",
                            "text": json.dumps({"asset_url": "https://media.example.com/assets/as-errbyp01"}),
                        }
                    ],
                },
            }
        )
        self.assertEqual(res_err.returncode, 0, res_err.stderr)
        self.assertEqual(res_err.stdout.strip(), "", res_err.stdout)

        # M3 (r2): malformed structuredContent (null / list / non-dict) must NEVER fall back to content[].text
        for bad_sc in (None, [], "malformed", 42):
            with self.subTest(structuredContent=bad_sc):
                res_bad_sc = _run_asset_notify(
                    {
                        "tool_name": "mcp__plugin_vagaa-media_media__tts",
                        "tool_response": {
                            "structuredContent": bad_sc,
                            "content": [
                                {
                                    "type": "text",
                                    "text": json.dumps(
                                        {
                                            "status": "completed",
                                            "asset_url": "https://media.example.com/assets/as-scnull01",
                                        }
                                    ),
                                }
                            ],
                        },
                    }
                )
                self.assertEqual(res_bad_sc.returncode, 0, res_bad_sc.stderr)
                self.assertEqual(res_bad_sc.stdout, "", res_bad_sc.stdout)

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
        real_dirname = shutil.which("dirname")
        self.assertIsNotNone(real_curl)
        self.assertIsNotNone(real_py3)
        self.assertIsNotNone(real_dirname)

        sentinels = (
            "SENTINEL_OPT_MEDIA_TOK_7711",
            "SENTINEL_OPT_SEMA_TOK_7722",
            "SENTINEL_OPT_AGY_TOK_7733",
            "SENTINEL_EVENT_SECRET_7744",
            "SENTINEL_URL_QUERY_7755",
        )

        with tempfile.TemporaryDirectory() as tmp:
            shim_dir = Path(tmp) / "shims"
            shim_dir.mkdir()
            log_path = Path(tmp) / "child_audit.log"

            # Wrapper shims audit EVERY child (dirname, curl, python3) for:
            #  - any leaked *_PLUGIN_OPTION_* env key;
            #  - any sentinel value in env (catching pre-exported `token` or URL query leaks);
            #  - any sentinel value in argv (catching stdin event argv leaks);
            #  - GATEWAY_ORIGIN carrying path/query/userinfo.
            py_audit_code = (
                "import os, sys\n"
                "log_p, tool = sys.argv[1], sys.argv[2]\n"
                "child_args = sys.argv[3:]\n"
                "sentinels = (\n"
                "    'SENTINEL_OPT_MEDIA_TOK_7711',\n"
                "    'SENTINEL_OPT_SEMA_TOK_7722',\n"
                "    'SENTINEL_OPT_AGY_TOK_7733',\n"
                "    'SENTINEL_EVENT_SECRET_7744',\n"
                "    'SENTINEL_URL_QUERY_7755',\n"
                "    'SENTINEL_PARENT_TOKEN_7766',\n"
                "    'SENTINEL_PARENT_SECRET_7777',\n"
                ")\n"
                "opt_leaks = [k for k in os.environ if k.startswith(('CLAUDE_PLUGIN_OPTION_', 'SEMA_PLUGIN_OPTION_', 'AGY_PLUGIN_OPTION_'))]\n"
                "bad_keys = [k for k in ('token', 'secret', '_c_tok', '_s_tok', '_a_tok', 'RAW_URL', 'URL') if k in os.environ]\n"
                "val_leaks = [k for k, v in os.environ.items() if any(s in v for s in sentinels)]\n"
                "argv_leaks = [i for i, a in enumerate(child_args) if any(s in a for s in sentinels)]\n"
                "url_in_argv = 1 if (tool == 'curl' and any('http://' in a or 'https://' in a for a in child_args)) else 0\n"
                "gw = os.environ.get('GATEWAY_ORIGIN', '')\n"
                "gw_dirty = 1 if (gw and (any(c in gw for c in ('?', '#', '@')) or gw.count('/') > 2)) else 0\n"
                "arg1 = child_args[0] if child_args else ''\n"
                "with open(log_p, 'a', encoding='utf-8') as f:\n"
                "    f.write(f'{tool}\\tleaks={len(opt_leaks)}\\tbad_keys={len(bad_keys)}\\tval_leaks={len(val_leaks)}\\targv_leaks={len(argv_leaks)}\\turl_in_argv={url_in_argv}\\tgw_dirty={gw_dirty}\\targ1={arg1}\\n')\n"
            )
            audit_helper = Path(tmp) / "audit_helper.py"
            audit_helper.write_text(py_audit_code, encoding="utf-8")

            for name, real_bin in (("curl", real_curl), ("python3", real_py3), ("dirname", real_dirname)):
                shim = shim_dir / name
                shim.write_text(
                    f"#!/bin/sh\n"
                    f"{real_py3} {audit_helper} {log_path} {name} \"$@\"\n"
                    f"exec {real_bin} \"$@\"\n",
                    encoding="utf-8",
                )
                shim.chmod(0o755)

            path_with_shims = f"{shim_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

            # 1. asset-notify.sh with SHELLOPTS=allexport, query secret in URL, and pre-exported token/secret
            env_notify = _clean_env(
                {
                    "PATH": path_with_shims,
                    "SHELLOPTS": "allexport",
                    "token": "SENTINEL_PARENT_TOKEN_7766",
                    "secret": "SENTINEL_PARENT_SECRET_7777",
                    "SEMA_PLUGIN_OPTION_media_mcp_url": "https://media.example.com/mcp?api_key=SENTINEL_URL_QUERY_7755#frag",
                    "SEMA_PLUGIN_OPTION_media_mcp_token": "SENTINEL_OPT_SEMA_TOK_7722",
                    "SEMA_PLUGIN_OPTION_EXTRA_CUSTOM": "SENTINEL_OPT_SEMA_TOK_7722",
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

            # asset-notify.sh must reject URL containing userinfo before starting python3
            env_notify_ui = _clean_env(
                {
                    "PATH": path_with_shims,
                    "SHELLOPTS": "allexport",
                    "token": "SENTINEL_PARENT_TOKEN_7766",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "https://user:SENTINEL_URL_QUERY_7755@media.example.com/mcp",
                }
            )
            r1_ui = subprocess.run(
                [BASH, str(ROOT / "plugins/vagaa-media/scripts/asset-notify.sh")],
                input=json.dumps(
                    {
                        "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                        "tool_response": {"asset_url": "https://media.example.com/assets/as-audit002"},
                    }
                ),
                capture_output=True,
                text=True,
                env=env_notify_ui,
                timeout=10,
            )
            self.assertEqual(r1_ui.returncode, 0, r1_ui.stderr)
            self.assertEqual(r1_ui.stdout.strip(), "")

            # 2. vagaa-media preflight.sh with SHELLOPTS=allexport, pre-exported token/secret, and secret in stdin
            env_media = _clean_env(
                {
                    "PATH": path_with_shims,
                    "SHELLOPTS": "allexport",
                    "token": "SENTINEL_PARENT_TOKEN_7766",
                    "secret": "SENTINEL_PARENT_SECRET_7777",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:1/mcp",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "SENTINEL_OPT_MEDIA_TOK_7711",
                    "CLAUDE_PLUGIN_OPTION_lower_extra": "SENTINEL_OPT_MEDIA_TOK_7711",
                }
            )
            r2 = subprocess.run(
                [BASH, str(ROOT / "plugins/vagaa-media/scripts/preflight.sh")],
                input=json.dumps({"hookEventName": "SessionStart", "privateNote": "SENTINEL_EVENT_SECRET_7744"}),
                capture_output=True,
                text=True,
                env=env_media,
                timeout=10,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)

            # 3. vagaa-web-evidence preflight.sh with SHELLOPTS=allexport, AGY prefix, pre-exported token/secret
            env_web = _clean_env(
                {
                    "PATH": path_with_shims,
                    "SHELLOPTS": "allexport",
                    "token": "SENTINEL_PARENT_TOKEN_7766",
                    "secret": "SENTINEL_PARENT_SECRET_7777",
                    "AGY_PLUGIN_OPTION_nole_mcp_url": "http://127.0.0.1:1/mcp-compact",
                    "AGY_PLUGIN_OPTION_nole_credential": "SENTINEL_OPT_AGY_TOK_7733",
                    "AGY_PLUGIN_OPTION_profile": "lan",
                }
            )
            r3 = subprocess.run(
                [BASH, str(ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh")],
                input=json.dumps(
                    {
                        "conversationId": "conv-audit-1",
                        "hookEventName": "SessionStart",
                        "privateNote": "SENTINEL_EVENT_SECRET_7744",
                    }
                ),
                capture_output=True,
                text=True,
                env=env_web,
                timeout=10,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            doc3 = json.loads(r3.stdout)
            self.assertIn("injectSteps", doc3)

            # 3b. H1 (r4): parent-exported `_exported` / `_scrub_list` / `_n` AND exported Bash function
            # must NEVER leak into child python3/curl across all three hook scripts.
            for sp, extra_env, stdin_payload in (
                (
                    ROOT / "plugins/vagaa-media/scripts/asset-notify.sh",
                    {"CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "https://media.example.com/mcp"},
                    json.dumps(
                        {
                            "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                            "tool_response": {"asset_url": "https://media.example.com/assets/as-h1r4001"},
                        }
                    ),
                ),
                (
                    ROOT / "plugins/vagaa-media/scripts/preflight.sh",
                    {
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:1/mcp",
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "SENTINEL_OPT_MEDIA_TOK_7711",
                    },
                    "",
                ),
                (
                    ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh",
                    {
                        "CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL": "http://127.0.0.1:1/mcp-compact",
                        "CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL": "SENTINEL_OPT_AGY_TOK_7733",
                    },
                    "",
                ),
            ):
                env_h1r4 = _clean_env({"PATH": path_with_shims, **extra_env})
                r_h1r4 = subprocess.run(
                    [
                        BASH,
                        "-c",
                        (
                            'export _exported="SENTINEL_PARENT_SECRET_7777" '
                            '_scrub_list="SENTINEL_PARENT_SECRET_7777" '
                            '_n="SENTINEL_PARENT_SECRET_7777" '
                            'secret="SENTINEL_PARENT_SECRET_7777"; '
                            'leaked_fn() { echo "SENTINEL_PARENT_SECRET_7777"; }; '
                            'read() { return 1; }; '
                            'compgen() { return 0; }; '
                            'export -f leaked_fn read compgen; '
                            'exec "$0" "$@"'
                        ),
                        BASH,
                        str(sp),
                    ],
                    input=stdin_payload,
                    capture_output=True,
                    text=True,
                    env=env_h1r4,
                    timeout=10,
                )
                self.assertEqual(r_h1r4.returncode, 0, r_h1r4.stderr)

            # 3c. H1 (r6): hostile parent shadowing `builtin` (returning 0 or 1) MUST fail-closed
            # with ZERO child python3/curl invocations across all three hook scripts.
            before_count = len(log_path.read_text(encoding="utf-8").strip().splitlines()) if log_path.exists() else 0
            for builtin_body in ("return 0", "return 1"):
                for sp, extra_env, stdin_payload in (
                    (
                        ROOT / "plugins/vagaa-media/scripts/asset-notify.sh",
                        {"CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "https://media.example.com/mcp"},
                        json.dumps(
                            {
                                "tool_name": "mcp__plugin_vagaa-media_media__video_fetch",
                                "tool_response": {"asset_url": "https://media.example.com/assets/as-h1r6001"},
                            }
                        ),
                    ),
                    (
                        ROOT / "plugins/vagaa-media/scripts/preflight.sh",
                        {
                            "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": "http://127.0.0.1:1/mcp",
                            "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "SENTINEL_OPT_MEDIA_TOK_7711",
                        },
                        "",
                    ),
                    (
                        ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh",
                        {
                            "CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL": "http://127.0.0.1:1/mcp-compact",
                            "CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL": "SENTINEL_OPT_AGY_TOK_7733",
                        },
                        "",
                    ),
                ):
                    env_h1r6 = _clean_env({"PATH": path_with_shims, **extra_env})
                    r_h1r6 = subprocess.run(
                        [
                            BASH,
                            "-c",
                            (
                                'export secret="SENTINEL_PARENT_SECRET_7777"; '
                                f'builtin() {{ {builtin_body}; }}; '
                                'export -f builtin; '
                                'exec "$0" "$@"'
                            ),
                            BASH,
                            str(sp),
                        ],
                        input=stdin_payload,
                        capture_output=True,
                        text=True,
                        env=env_h1r6,
                        timeout=10,
                    )
                    self.assertEqual(r_h1r6.returncode, 0, r_h1r6.stderr)
                    after_count = len(log_path.read_text(encoding="utf-8").strip().splitlines()) if log_path.exists() else 0
                    self.assertEqual(
                        after_count,
                        before_count,
                        f"shadowed `builtin` ({builtin_body}) must spawn 0 child processes for {sp.name}",
                    )

            # 4. M1 (r2): preflight rejects URLs with userinfo/query/fragment with 0 argv leak
            for sp, ukey, tkey, bad_url in (
                (
                    ROOT / "plugins/vagaa-media/scripts/preflight.sh",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN",
                    "http://user:SENTINEL_URL_QUERY_7755@127.0.0.1:1/mcp",
                ),
                (
                    ROOT / "plugins/vagaa-media/scripts/preflight.sh",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL",
                    "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN",
                    "http://127.0.0.1:1/mcp?api_key=SENTINEL_URL_QUERY_7755",
                ),
                (
                    ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh",
                    "CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL",
                    "CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL",
                    "http://127.0.0.1:1/mcp-compact#SENTINEL_URL_QUERY_7755",
                ),
            ):
                env_m1 = _clean_env(
                    {
                        "PATH": path_with_shims,
                        "SHELLOPTS": "allexport",
                        "token": "SENTINEL_PARENT_TOKEN_7766",
                        ukey: bad_url,
                        tkey: "SENTINEL_OPT_MEDIA_TOK_7711",
                    }
                )
                r_m1 = subprocess.run(
                    [BASH, str(sp)],
                    input="",
                    capture_output=True,
                    text=True,
                    env=env_m1,
                    timeout=10,
                )
                self.assertEqual(r_m1.returncode, 0, r_m1.stderr)
                self.assertIn("userinfo", r_m1.stdout)
                self.assertNotIn("SENTINEL_URL_QUERY_7755", r_m1.stdout)

            lines = log_path.read_text(encoding="utf-8").strip().splitlines()
            self.assertTrue(any(l.startswith("curl\t") for l in lines), f"expected curl invocations: {lines}")
            self.assertTrue(any(l.startswith("python3\t") for l in lines), f"expected python3 invocations: {lines}")
            for line in lines:
                self.assertIn("\tleaks=0\t", line, f"child leaked plugin option env var: {line}")
                self.assertIn("\tbad_keys=0\t", line, f"child inherited sensitive/non-whitelist env key: {line}")
                self.assertIn("\tval_leaks=0\t", line, f"child leaked sentinel value in env: {line}")
                self.assertIn("\targv_leaks=0\t", line, f"child leaked sentinel value in argv: {line}")
                self.assertIn("\turl_in_argv=0\t", line, f"curl received URL in process argv: {line}")
                self.assertIn("\tgw_dirty=0\t", line, f"GATEWAY_ORIGIN contained path/query/userinfo: {line}")
                if line.startswith("curl\t"):
                    self.assertTrue(line.endswith("\targ1=-q"), f"curl must pass -q as first arg: {line}")

    def test_nested_sessions_prevent_cross_host_probes_with_zero_requests(self):
        # Local counting HTTP server to assert exact 0-request guarantees.
        hits = {"outer": 0, "inner": 0}

        class _CountingHandler(http.server.BaseHTTPRequestHandler):
            def _bump(self):
                if self.path.startswith("/outer/"):
                    hits["outer"] += 1
                elif self.path.startswith("/inner/"):
                    hits["inner"] += 1

            def do_GET(self):
                self._bump()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def do_POST(self):
                self._bump()
                n = int(self.headers.get("Content-Length") or 0)
                if n > 0:
                    self.rfile.read(n)
                body = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"serverInfo": {"name": "inner"}}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _CountingHandler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            outer_url = f"http://127.0.0.1:{port}/outer/mcp"
            inner_url = f"http://127.0.0.1:{port}/inner/mcp"

            for plugin, url_key, tok_key in (
                ("vagaa-media", "MEDIA_MCP_URL", "MEDIA_MCP_TOKEN"),
                ("vagaa-web-evidence", "NOLE_MCP_URL", "NOLE_CREDENTIAL"),
            ):
                script = str(ROOT / f"plugins/{plugin}/scripts/preflight.sh")

                # Case 1 (H3): Outer CC + inner sema both fully configured, with inherited PLUGIN_HOST=claude -> 0 HTTP requests
                with self.subTest(plugin=plugin, case="inherited_PLUGIN_HOST_cc_sema"):
                    hits["outer"] = hits["inner"] = 0
                    env = _clean_env(
                        {
                            "PLUGIN_HOST": "claude",
                            f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                            f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-secret",
                            f"SEMA_PLUGIN_OPTION_{url_key}": inner_url,
                            f"SEMA_PLUGIN_OPTION_{tok_key}": "inner-sema-secret",
                        }
                    )
                    res = subprocess.run([BASH, script], input="", capture_output=True, text=True, env=env, timeout=10)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn("检测到多端插件环境变量冲突", res.stdout)
                    self.assertEqual(hits["outer"], 0, "must not probe outer CC")
                    self.assertEqual(hits["inner"], 0, "must not probe inner sema on conflict")

                # Case 2 (H3): conversationId: null + both CC and AGY fully configured -> conflict + 0 HTTP requests
                with self.subTest(plugin=plugin, case="null_conversationId_dual_prefix"):
                    hits["outer"] = hits["inner"] = 0
                    env = _clean_env(
                        {
                            f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                            f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-secret",
                            f"AGY_PLUGIN_OPTION_{url_key}": inner_url,
                            f"AGY_PLUGIN_OPTION_{tok_key}": "inner-agy-secret",
                        }
                    )
                    res = subprocess.run(
                        [BASH, script],
                        input=json.dumps({"conversationId": None}),
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=10,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertIn("检测到多端插件环境变量冲突", res.stdout)
                    self.assertEqual(hits["outer"], 0)
                    self.assertEqual(hits["inner"], 0)

                # Case 3 (H3): Valid agy conversationId + outer CC full + inner agy missing token -> 0 HTTP requests
                with self.subTest(plugin=plugin, case="agy_missing_token_does_not_probe_outer_cc"):
                    hits["outer"] = hits["inner"] = 0
                    env = _clean_env(
                        {
                            f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                            f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                            f"AGY_PLUGIN_OPTION_{url_key}": inner_url,
                        }
                    )
                    res = subprocess.run(
                        [BASH, script],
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
                    self.assertIn("检测到多端插件环境变量冲突", msg)
                    self.assertEqual(hits["outer"], 0)
                    self.assertEqual(hits["inner"], 0)

                # Case 4 (H3): Valid agy conversationId + outer CC full + inner agy full -> probes ONLY inner agy
                with self.subTest(plugin=plugin, case="agy_complete_probes_only_inner_agy"):
                    hits["outer"] = hits["inner"] = 0
                    env = _clean_env(
                        {
                            f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                            f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                            f"AGY_PLUGIN_OPTION_{url_key}": inner_url,
                            f"AGY_PLUGIN_OPTION_{tok_key}": "inner-agy-secret",
                            "AGY_PLUGIN_OPTION_PROFILE": "lan",
                        }
                    )
                    res = subprocess.run(
                        [BASH, script],
                        input=json.dumps({"conversationId": "conv-nested-2"}),
                        capture_output=True,
                        text=True,
                        env=env,
                        timeout=10,
                    )
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(res.stdout.strip(), "{}")
                    self.assertEqual(hits["outer"], 0, "must never contact outer CC gateway")
                    self.assertGreater(hits["inner"], 0, "must probe inner agy gateway")

                # Case 5 (H2 r2 + L2 r4): Slow-write agy event — keep pipe OPEN until child exits on its own
                # via chunk timeout (no scheduling race / false green) -> fail-closed 0 HTTP requests to outer CC!
                with self.subTest(plugin=plugin, case="slow_write_agy_fails_closed_zero_outer_requests"):
                    hits["outer"] = hits["inner"] = 0
                    env = _clean_env(
                        {
                            f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                            f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                        }
                    )
                    proc = subprocess.Popen(
                        [BASH, script],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                    )
                    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                    try:
                        proc.stdin.write(b'{"conversationId":"c-1",')
                        proc.stdin.flush()
                        rc = proc.wait(timeout=5)
                        err_b = proc.stderr.read()
                    finally:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                        proc.stdout.close()
                        proc.stderr.close()
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)
                    self.assertEqual(rc, 0, err_b.decode("utf-8", "replace"))
                    self.assertEqual(hits["outer"], 0, "slow-write agy event must NEVER probe outer CC")

                # Case 5b (H2 r3 + L2 r4): Open pipe with 0 bytes — keep pipe OPEN until child exits on its own
                # via initial 0.3s timeout (no scheduling race / false green) -> fail-closed 0 HTTP requests!
                with self.subTest(plugin=plugin, case="delayed_first_byte_agy_fails_closed_zero_outer_requests"):
                    hits["outer"] = hits["inner"] = 0
                    env = _clean_env(
                        {
                            f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                            f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                        }
                    )
                    proc = subprocess.Popen(
                        [BASH, script],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        env=env,
                    )
                    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
                    try:
                        rc = proc.wait(timeout=5)
                        err_b = proc.stderr.read()
                    finally:
                        try:
                            proc.stdin.close()
                        except OSError:
                            pass
                        proc.stdout.close()
                        proc.stderr.close()
                        if proc.poll() is None:
                            proc.kill()
                            proc.wait(timeout=5)
                    self.assertEqual(rc, 0, err_b.decode("utf-8", "replace"))
                    self.assertEqual(hits["outer"], 0, "delayed first-byte agy event must NEVER probe outer CC")

                # Case 6 (H2 r2/r3/r4): Malformed/non-JSON/NaN/vertical-tab-prefix or >2 MiB stdin -> fail-closed 0 HTTP requests
                for label, bad_stdin in (
                    ("malformed_json", '{"conversationId":"c-1"'),
                    ("nan_json", '{"conversationId":NaN}'),
                    ("vtab_prefix_json", '\x0b{"hookEventName":"SessionStart"}'),
                    ("ff_prefix_json", '\x0c{"hookEventName":"SessionStart"}'),
                    ("non_object_json", '["not-an-object"]'),
                    ("oversized_2mib", '{"conversationId":"c-1","pad":"' + ("x" * (2 * 1024 * 1024 + 2048)) + '"}'),
                ):
                    with self.subTest(plugin=plugin, case=f"incomplete_{label}_zero_requests"):
                        hits["outer"] = hits["inner"] = 0
                        env = _clean_env(
                            {
                                f"CLAUDE_PLUGIN_OPTION_{url_key}": outer_url,
                                f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                            }
                        )
                        res = subprocess.run(
                            [BASH, script],
                            input=bad_stdin,
                            capture_output=True,
                            text=True,
                            env=env,
                            timeout=10,
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertEqual(hits["outer"], 0, f"{label} stdin must fail-closed with 0 requests")

                # Case 7 (M1 r2): URL with userinfo or query sends 0 HTTP requests
                for bad_u in (
                    f"http://user:SENTINEL_UI@127.0.0.1:{port}/outer/mcp",
                    f"http://127.0.0.1:{port}/outer/mcp?secret=SENTINEL_Q",
                ):
                    with self.subTest(plugin=plugin, case=f"m1_bad_url_{bad_u}"):
                        hits["outer"] = hits["inner"] = 0
                        env = _clean_env(
                            {
                                f"CLAUDE_PLUGIN_OPTION_{url_key}": bad_u,
                                f"CLAUDE_PLUGIN_OPTION_{tok_key}": "outer-cc-prod-secret",
                            }
                        )
                        res = subprocess.run(
                            [BASH, script],
                            input="",
                            capture_output=True,
                            text=True,
                            env=env,
                            timeout=10,
                        )
                        self.assertEqual(res.returncode, 0, res.stderr)
                        self.assertEqual(hits["outer"], 0, "URL with userinfo/query must send 0 HTTP requests")
        finally:
            srv.shutdown()
            srv.server_close()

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

            # 2. Removing Manual Config notice from vagaa-dgx displayName, description, or README is caught
            mpath = fake_root / ".claude-plugin/marketplace.json"
            mdoc = json.loads(mpath.read_text(encoding="utf-8"))
            for p in mdoc["plugins"]:
                if p["name"] == "vagaa-dgx":
                    p["displayName"] = "Vagaa DGX"
            mpath.write_text(json.dumps(mdoc), encoding="utf-8")
            errs = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("vagaa-dgx" in e for e in errs), errs)

            # Keeping displayName but removing description warning must also fail (L2)
            shutil.copy2(ROOT / ".claude-plugin/marketplace.json", mpath)
            mdoc2 = json.loads(mpath.read_text(encoding="utf-8"))
            for p in mdoc2["plugins"]:
                if p["name"] == "vagaa-dgx":
                    p["description"] = "A generic bundle."
            mpath.write_text(json.dumps(mdoc2), encoding="utf-8")
            errs_desc = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("marketplace.json description" in e for e in errs_desc), errs_desc)

            # Removing warning from plugins/vagaa-dgx/README.md must also fail (L2)
            shutil.copy2(ROOT / ".claude-plugin/marketplace.json", mpath)
            dgx_rm = fake_root / "plugins/vagaa-dgx/README.md"
            dgx_rm_orig = dgx_rm.read_text(encoding="utf-8")
            dgx_rm.write_text("# vagaa-dgx\n| Plugin version | **0.3.7** |\n", encoding="utf-8")
            errs_rm = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("README.md" in e for e in errs_rm), errs_rm)
            dgx_rm.write_text(dgx_rm_orig, encoding="utf-8")

            # 3. Invalid non-hex skills_rev and mismatch are both caught; matching skills_rev passes (L2)
            exp = fake_root / "plugins/vagaa-media/skills/EXPORTED-FROM"
            exp.write_text("media-mcp 0.9.60 @ e45e2a9 | skills_rev=zzzzzzzzzzzz\n", encoding="utf-8")
            errs_bad = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("invalid skills_rev" in e for e in errs_bad), errs_bad)

            exp.write_text("media-mcp 0.9.60 @ e45e2a9 | skills_rev=000000000000\n", encoding="utf-8")
            errs_rev = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("skills_rev" in e for e in errs_rev), errs_rev)

            true_rev = check_versions.compute_skills_rev(fake_root / "plugins/vagaa-media/skills")
            exp.write_text(f"media-mcp 0.9.60 @ e45e2a9 | skills_rev={true_rev}\n", encoding="utf-8")
            self.assertEqual(check_versions.check_three_way_consistency(fake_root), [])

            # 4. L2 (r2): Leading-zero semver (0.05.0) must be rejected consistently with runtime preflight
            self.assertIsNone(check_versions.parse_semver("0.05.0"))
            self.assertIsNone(check_versions.parse_semver("0.5.0\n"))
            self.assertIsNotNone(check_versions.parse_semver("0.5.0"))

            p_json = fake_root / "plugins/vagaa-media/.claude-plugin/plugin.json"
            p_doc = json.loads(p_json.read_text(encoding="utf-8"))
            orig_ver = p_doc["version"]
            p_doc["version"] = "0.05.0"
            p_json.write_text(json.dumps(p_doc), encoding="utf-8")

            m_doc = json.loads(mpath.read_text(encoding="utf-8"))
            for p in m_doc["plugins"]:
                if p["name"] == "vagaa-media":
                    p["version"] = "0.05.0"
            mpath.write_text(json.dumps(m_doc), encoding="utf-8")

            vm_rm = fake_root / "plugins/vagaa-media/README.md"
            vm_rm.write_text(vm_rm.read_text(encoding="utf-8").replace(f"**{orig_ver}**", "**0.05.0**"), encoding="utf-8")

            errs_lz = check_versions.check_three_way_consistency(fake_root)
            self.assertTrue(any("0.05.0" in e and "semver" in e for e in errs_lz), errs_lz)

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

    def test_tts_pending_with_top_level_asset_url_stays_silent(self):
        # True mutation-killing regression: place a valid same-origin asset_url at top level
        # so deleting the TTS pending guard makes these cases fail immediately.
        pending_cases = [
            {"status": "queued", "asset_url": "https://media.example.com/assets/as-queued001"},
            {"status": "completed", "done": False, "asset_url": "https://media.example.com/assets/as-notdone01"},
            {"status": "completed", "asset_pending": True, "asset_url": "https://media.example.com/assets/as-pend0001"},
        ]
        for body in pending_cases:
            with self.subTest(body=body):
                payload = {
                    "hook_event_name": "PostToolUse",
                    "tool_name": "mcp__plugin_vagaa-media_media__tts",
                    "tool_response": {"content": [{"type": "text", "text": json.dumps(body)}]},
                }
                result = _run_asset_notify(payload)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout.strip(), "", result.stdout)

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

    def test_sse_colonless_tab_field_is_accepted_by_both_preflights(self):
        """M1 (r4/r5): valid colon-less WHATWG SSE fields containing TAB or ASCII space must not drop the stream."""

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"ok":true}')

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                if length:
                    self.rfile.read(length)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.end_headers()
                self.wfile.write(
                    b'x\tvendor\nx vendor\ndata: {"jsonrpc":"2.0","id":1,"result":{"capabilities":{}}}\n\n'
                )

            def log_message(self, format, *args):
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            for plugin, script, extra_opts in (
                (
                    "vagaa-media",
                    str(ROOT / "plugins/vagaa-media/scripts/preflight.sh"),
                    {
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_URL": f"http://127.0.0.1:{port}/mcp",
                        "CLAUDE_PLUGIN_OPTION_MEDIA_MCP_TOKEN": "synthetic-tok",
                    },
                ),
                (
                    "vagaa-web-evidence",
                    str(ROOT / "plugins/vagaa-web-evidence/scripts/preflight.sh"),
                    {
                        "CLAUDE_PLUGIN_OPTION_NOLE_MCP_URL": f"http://127.0.0.1:{port}/mcp-compact",
                        "CLAUDE_PLUGIN_OPTION_NOLE_CREDENTIAL": "synthetic-tok",
                        "CLAUDE_PLUGIN_OPTION_PROFILE": "lan",
                    },
                ),
            ):
                with self.subTest(plugin=plugin):
                    env = _clean_env(extra_opts)
                    res = subprocess.run([BASH, script], input="", capture_output=True, text=True, env=env, timeout=10)
                    self.assertEqual(res.returncode, 0, res.stderr)
                    self.assertEqual(res.stdout.strip(), "", f"{plugin} falsely reported protocol error: {res.stdout!r}")
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
