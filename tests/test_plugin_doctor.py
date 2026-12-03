"""Offline tests for tools/plugin-doctor.sh under macOS /bin/bash (Bash 3.2)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = ROOT / "tools/plugin-doctor.sh"
BASH = "/bin/bash" if Path("/bin/bash").exists() else "bash"


def _run_doctor(config_dir: Path | str, *extra_args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("CLAUDE_PLUGIN_OPTION_", "SEMA_PLUGIN_OPTION_", "AGY_PLUGIN_OPTION_", "CLAUDE_CONFIG_DIR"))
    }
    return subprocess.run(
        [BASH, str(DOCTOR), "--config-dir", str(config_dir), *extra_args],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(cwd) if cwd is not None else None,
        timeout=10,
    )


def _write_plugins_state(config_dir: Path, installed: dict, marketplaces: dict) -> None:
    pdir = config_dir / "plugins"
    pdir.mkdir(parents=True, exist_ok=True)
    (pdir / "installed_plugins.json").write_text(json.dumps(installed, indent=2), encoding="utf-8")
    (pdir / "known_marketplaces.json").write_text(json.dumps(marketplaces, indent=2), encoding="utf-8")


class PluginDoctorTests(unittest.TestCase):
    def test_detects_user_and_project_dual_scope_shadowing_and_clears_after_fix(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            installed = {
                "version": 2,
                "plugins": {
                    "vagaa-media@claude-kit": [
                        {
                            "scope": "user",
                            "version": "0.5.0",
                            "installPath": "/tmp/cache/vagaa-media/0.5.0",
                            "enabled": True,
                            "lastUpdated": "2026-12-03T10:00:00Z",
                        },
                        {
                            "scope": "project",
                            "projectPath": "/tmp/demo-project",
                            "version": "0.4.5",
                            "installPath": "/tmp/cache/vagaa-media/0.4.5",
                            "enabled": True,
                            "lastUpdated": "2026-11-20T10:00:00Z",
                        },
                    ],
                    "vagaa-web-evidence@claude-kit": [
                        {
                            "scope": "user",
                            "version": "0.3.10",
                            "installPath": "/tmp/cache/vagaa-web-evidence/0.3.10",
                            "enabled": True,
                        }
                    ],
                },
            }
            marketplaces = {
                "claude-kit": {
                    "source": {"source": "github", "repo": "clayboby/claude-kit"},
                    "installLocation": "/tmp/marketplaces/claude-kit",
                    "lastUpdated": "2026-12-03T12:00:00Z",
                }
            }
            _write_plugins_state(cfg, installed, marketplaces)

            # Human-readable output
            res = _run_doctor(cfg)
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("vagaa-media@claude-kit", res.stdout)
            self.assertIn("0.5.0", res.stdout)
            self.assertIn("0.4.5", res.stdout)
            self.assertIn("/tmp/demo-project", res.stdout)
            self.assertIn("claude plugin uninstall vagaa-media@claude-kit --scope project", res.stdout)
            self.assertIn("github", res.stdout)
            self.assertIn("2026-12-03T12:00:00Z", res.stdout)

            # Machine-readable JSON output
            res_json = _run_doctor(cfg, "--json")
            self.assertEqual(res_json.returncode, 1, res_json.stdout + res_json.stderr)
            doc = json.loads(res_json.stdout)
            self.assertEqual(len(doc["conflicts"]), 1)
            conflict = doc["conflicts"][0]
            self.assertEqual(conflict["plugin"], "vagaa-media@claude-kit")
            self.assertTrue(
                any(
                    "/tmp/demo-project" in c
                    and "claude plugin uninstall vagaa-media@claude-kit --scope project" in c
                    for c in conflict["cleanup_commands"]
                ),
                conflict["cleanup_commands"],
            )
            self.assertEqual(conflict["cleanup_actions"][0]["project_path"], "/tmp/demo-project")
            self.assertEqual(
                conflict["cleanup_actions"][0]["command"],
                "claude plugin uninstall vagaa-media@claude-kit --scope project",
            )
            self.assertEqual(doc["marketplaces"][0]["name"], "claude-kit")
            self.assertEqual(doc["marketplaces"][0]["source_type"], "github")
            self.assertEqual(doc["marketplaces"][0]["last_updated"], "2026-12-03T12:00:00Z")

            # After removing the stale project-scope entry, doctor reports clean (exit 0)
            installed["plugins"]["vagaa-media@claude-kit"] = [
                installed["plugins"]["vagaa-media@claude-kit"][0]
            ]
            _write_plugins_state(cfg, installed, marketplaces)

            clean = _run_doctor(cfg)
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            self.assertNotIn("uninstall", clean.stdout)

            clean_json = _run_doctor(cfg, "--json")
            self.assertEqual(clean_json.returncode, 0, clean_json.stdout + clean_json.stderr)
            self.assertEqual(json.loads(clean_json.stdout)["conflicts"], [])

    def test_never_touches_credentials_or_settings_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            sentinel = "SENTINEL_SECRET_MUST_NEVER_BE_READ_998877"
            creds = cfg / ".credentials.json"
            settings = cfg / "settings.json"
            creds.write_text(json.dumps({"token": sentinel}), encoding="utf-8")
            settings.write_text(json.dumps({"apiKey": sentinel}), encoding="utf-8")
            # Remove read permissions to prove plugin-doctor.sh never even opens them
            creds.chmod(0)
            settings.chmod(0)
            try:
                _write_plugins_state(
                    cfg,
                    {"version": 2, "plugins": {}},
                    {
                        "local-kit": {
                            "source": {"source": "directory", "path": "/tmp/local-kit"},
                            "lastUpdated": "2026-11-24T00:00:00Z",
                        }
                    },
                )
                res = _run_doctor(cfg, "--json")
                self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                self.assertNotIn(sentinel, res.stdout)
                self.assertNotIn(sentinel, res.stderr)
                doc = json.loads(res.stdout)
                self.assertEqual(doc["marketplaces"][0]["source_type"], "directory")
            finally:
                creds.chmod(stat.S_IRUSR | stat.S_IWUSR)
                settings.chmod(stat.S_IRUSR | stat.S_IWUSR)

    def test_same_version_across_scopes_is_not_flagged_as_version_conflict(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            _write_plugins_state(
                cfg,
                {
                    "version": 2,
                    "plugins": {
                        "vagaa-media@claude-kit": [
                            {"scope": "user", "version": "0.5.0"},
                            {"scope": "project", "version": "0.5.0", "projectPath": "/tmp/p"},
                        ]
                    },
                },
                {},
            )
            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(json.loads(res.stdout)["conflicts"], [])

    def test_empty_config_dir_and_bad_args(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["plugins"], [])
            self.assertEqual(doc["marketplaces"], [])
            self.assertEqual(doc["conflicts"], [])

            bad = _run_doctor(cfg, "--unknown-flag")
            self.assertEqual(bad.returncode, 2)

    def test_rejects_symlinks_fifo_and_oversized_files(self):
        # H4: symlinked installed_plugins.json must be refused (exit 2) without leaking target
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            outside = base / "outside_secret.json"
            outside.write_text(
                json.dumps({"version": 2, "plugins": {"leaked-plugin": [{"scope": "user", "version": "1.0.0"}]}}),
                encoding="utf-8",
            )
            cfg = base / "cfg_file_symlink"
            pdir = cfg / "plugins"
            pdir.mkdir(parents=True)
            (pdir / "installed_plugins.json").symlink_to(outside)

            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertNotIn("leaked-plugin", res.stdout)
            self.assertIn("symlink", res.stderr.lower())

        # H4: symlinked plugins directory must be refused (exit 2)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_pdir = base / "other_plugins"
            real_pdir.mkdir()
            (real_pdir / "installed_plugins.json").write_text('{"version": 2, "plugins": {}}', encoding="utf-8")
            cfg = base / "cfg_dir_symlink"
            cfg.mkdir()
            (cfg / "plugins").symlink_to(real_pdir)

            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("symlink", res.stderr.lower())

        # M8/H4: FIFO must be rejected non-blockingly (exit 2, no hang)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            pdir = cfg / "plugins"
            pdir.mkdir()
            os.mkfifo(pdir / "installed_plugins.json")

            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("non-regular", res.stderr.lower())

        # M8/H4: oversized (> 4 MiB) JSON file must be refused (exit 2)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            pdir = cfg / "plugins"
            pdir.mkdir()
            (pdir / "installed_plugins.json").write_bytes(b" " * (4 * 1024 * 1024 + 128))

            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("limit", res.stderr.lower())

        # H3 (r2): Ancestor symlink directory (alias -> dir_b, --config-dir alias/cfg) must exit 2 and leak 0 sentinels
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dir_b = base / "dir_b"
            cfg_b = dir_b / "cfg"
            sentinel = "SENTINEL_ANCESTOR_SECRET_PLUGIN_9911"
            _write_plugins_state(
                cfg_b,
                {"version": 2, "plugins": {sentinel: [{"scope": "user", "version": "1.0.0"}]}},
                {},
            )
            (base / "alias").symlink_to(dir_b, target_is_directory=True)

            # Test both absolute path and relative path alias/cfg
            for arg, cwd in ((base / "alias" / "cfg", None), ("alias/cfg", base)):
                with self.subTest(ancestor_arg=str(arg)):
                    res = _run_doctor(arg, "--json", cwd=cwd)
                    self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
                    self.assertNotIn(sentinel, res.stdout)
                    self.assertNotIn(sentinel, res.stderr)
                    self.assertIn("symlink", res.stderr.lower())

    def test_sanitizes_marketplace_url_userinfo_query_and_fragment(self):
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            _write_plugins_state(
                cfg,
                {"version": 2, "plugins": {}},
                {
                    "private-mkt": {
                        "source": {
                            "source": "url",
                            "url": "https://alice:SUPER_SECRET_PASS@git.example.com:8443/org/kit.git?token=SECRET_Q#frag123",
                        },
                        "lastUpdated": "2026-12-03T12:00:00Z",
                    },
                    "proto-rel-mkt": {
                        "source": {
                            "source": "url",
                            "url": "//user:SENTINEL_PROTO_PASS@git.example.test/org/kit.git?k=SENTINEL_PROTO_Q#SENTINEL_PROTO_F",
                        },
                        "lastUpdated": "2026-12-03T12:00:00Z",
                    },
                    "scp-mkt": {
                        "source": {
                            "source": "git",
                            "url": "user:SENTINEL_SCP_PASS@git.example.test:org/kit.git?tok=SENTINEL_SCP_Q#SENTINEL_SCP_F",
                        },
                        "lastUpdated": "2026-12-03T12:00:00Z",
                    },
                    "opaque-at-mkt": {
                        "source": {
                            "source": "url",
                            "url": "user:SENTINEL_OPAQUE_PASS@git.example.test/no-scheme-or-colon",
                        },
                        "lastUpdated": "2026-12-03T12:00:00Z",
                    },
                },
            )
            for args in ((), ("--json",)):
                with self.subTest(args=args):
                    res = _run_doctor(cfg, *args)
                    self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
                    for secret in (
                        "SUPER_SECRET_PASS",
                        "SECRET_Q",
                        "frag123",
                        "alice",
                        "SENTINEL_PROTO_PASS",
                        "SENTINEL_PROTO_Q",
                        "SENTINEL_PROTO_F",
                        "SENTINEL_SCP_PASS",
                        "SENTINEL_SCP_Q",
                        "SENTINEL_SCP_F",
                        "SENTINEL_OPAQUE_PASS",
                    ):
                        self.assertNotIn(secret, res.stdout)
                        self.assertNotIn(secret, res.stderr)
                    self.assertIn("https://git.example.com:8443/org/kit.git", res.stdout)
                    self.assertIn("//git.example.test/org/kit.git", res.stdout)
                    self.assertIn("git.example.test:org/kit.git", res.stdout)
                    self.assertIn("<redacted-url>", res.stdout)

    def test_distinct_project_paths_without_user_scope_are_not_a_conflict(self):
        # M8: Project A and Project B independently pinned to different versions do NOT shadow each other
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            _write_plugins_state(
                cfg,
                {
                    "version": 2,
                    "plugins": {
                        "vagaa-media@claude-kit": [
                            {"scope": "project", "projectPath": "/tmp/proj-a", "version": "0.4.5"},
                            {"scope": "project", "projectPath": "/tmp/proj-b", "version": "0.5.0"},
                        ]
                    },
                },
                {},
            )
            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(json.loads(res.stdout)["conflicts"], [])

            # Same projectPath with two different versions (e.g. project vs local) IS a conflict
            _write_plugins_state(
                cfg,
                {
                    "version": 2,
                    "plugins": {
                        "vagaa-media@claude-kit": [
                            {"scope": "project", "projectPath": "/tmp/proj-a", "version": "0.4.5"},
                            {"scope": "local", "projectPath": "/tmp/proj-a", "version": "0.5.0"},
                        ]
                    },
                },
                {},
            )
            res_same = _run_doctor(cfg, "--json")
            self.assertEqual(res_same.returncode, 1, res_same.stdout + res_same.stderr)
            conflicts = json.loads(res_same.stdout)["conflicts"]
            self.assertEqual(len(conflicts), 1)
            self.assertTrue(any("/tmp/proj-a" in c for c in conflicts[0]["cleanup_commands"]))

    def test_malformed_json_structures_exit_2_never_clean(self):
        malformed_docs = [
            None,
            {"version": 2, "plugins": []},
            ["not", "a", "dict"],
            {"version": 2, "plugins": {"vagaa-media@claude-kit": "not-a-list-or-dict"}},
            {"version": 2, "plugins": {"vagaa-media@claude-kit": ["not-an-object"]}},
        ]
        for bad_doc in malformed_docs:
            with self.subTest(installed=bad_doc):
                with tempfile.TemporaryDirectory() as tmp:
                    cfg = Path(tmp)
                    _write_plugins_state(cfg, bad_doc, {})
                    res = _run_doctor(cfg, "--json")
                    self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

        # M5 (r2): top-level null in known_marketplaces.json must also exit 2 (never clean)
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            _write_plugins_state(cfg, {"version": 2, "plugins": {}}, None)
            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

    def test_disabled_entry_skipped_and_missing_project_path_omits_bare_uninstall(self):
        # M5 (r2): user + disabled project entry without projectPath must NOT be flagged as a conflict
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp)
            _write_plugins_state(
                cfg,
                {
                    "version": 2,
                    "plugins": {
                        "vagaa-media@claude-kit": [
                            {"scope": "user", "version": "0.5.0", "enabled": True},
                            {"scope": "project", "version": "0.4.5", "enabled": False},
                        ]
                    },
                },
                {},
            )
            res = _run_doctor(cfg, "--json")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertEqual(json.loads(res.stdout)["conflicts"], [])

        # M5 (r2): user + enabled (True or omitted) project entry missing projectPath -> conflict (exit 1),
        # but MUST NOT output a bare `claude plugin uninstall <id> --scope project` command!
        for enabled_val in (True, None):
            with self.subTest(enabled=enabled_val):
                with tempfile.TemporaryDirectory() as tmp:
                    cfg = Path(tmp)
                    proj_entry = {"scope": "project", "version": "0.4.5"}
                    if enabled_val is not None:
                        proj_entry["enabled"] = enabled_val
                    _write_plugins_state(
                        cfg,
                        {
                            "version": 2,
                            "plugins": {
                                "vagaa-media@claude-kit": [
                                    {"scope": "user", "version": "0.5.0", "enabled": True},
                                    proj_entry,
                                ]
                            },
                        },
                        {},
                    )
                    res_txt = _run_doctor(cfg)
                    self.assertEqual(res_txt.returncode, 1, res_txt.stdout + res_txt.stderr)
                    self.assertIn("projectPath", res_txt.stdout)
                    self.assertNotIn("claude plugin uninstall", res_txt.stdout)

                    res_json = _run_doctor(cfg, "--json")
                    self.assertEqual(res_json.returncode, 1, res_json.stdout + res_json.stderr)
                    doc = json.loads(res_json.stdout)
                    self.assertEqual(len(doc["conflicts"]), 1)
                    conflict = doc["conflicts"][0]
                    self.assertTrue(conflict["cleanup_actions"])
                    self.assertIsNone(conflict["cleanup_actions"][0]["command"])
                    self.assertIsNone(conflict["cleanup_actions"][0]["project_path"])
                    for cmd in conflict["cleanup_commands"]:
                        self.assertNotIn("claude plugin uninstall", cmd)

    def test_r3_query_with_at_parent_traversal_and_trailing_space_project_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # H3 r3: query containing '@' must strip '?' BEFORE checking SCP '@'
            cfg = root / "cfg"
            _write_plugins_state(
                cfg,
                {"version": 2, "plugins": {}},
                {"mp": {"source": {"source": "git", "url": "org/kit?token=user@host.test:CANARY_Q"}, "lastUpdated": "2026-12-03T00:00:00Z"}},
            )
            r_txt = _run_doctor(cfg)
            self.assertEqual(r_txt.returncode, 0, r_txt.stdout + r_txt.stderr)
            self.assertNotIn("CANARY_Q", r_txt.stdout)
            self.assertIn("org/kit", r_txt.stdout)
            r_json = _run_doctor(cfg, "--json")
            self.assertEqual(r_json.returncode, 0)
            self.assertNotIn("CANARY_Q", r_json.stdout)

            # M2 r3: reject '..' traversal segment before abspath collapses it
            res_dotdot = _run_doctor(str(cfg) + "/../cfg")
            self.assertEqual(res_dotdot.returncode, 2)

            # M5 r3: preserve trailing space in projectPath
            cfg_sp = root / "cfg-sp"
            _write_plugins_state(
                cfg_sp,
                {
                    "version": 2,
                    "plugins": {
                        "vagaa-media@claude-kit": [
                            {"scope": "user", "version": "0.5.0", "enabled": True},
                            {"scope": "project", "version": "0.4.5", "enabled": True, "projectPath": "/work/demo "},
                        ]
                    },
                },
                {},
            )
            r_sp = _run_doctor(cfg_sp, "--json")
            self.assertEqual(r_sp.returncode, 1)
            doc_sp = json.loads(r_sp.stdout)
            self.assertEqual(doc_sp["conflicts"][0]["cleanup_actions"][0]["project_path"], "/work/demo ")

    def test_doctor_runs_under_system_python39_when_available(self):
        """M4 + L2 (r4/r5): embedded Python must use `from __future__ import annotations` and pass under CPython 3.9."""
        script_text = DOCTOR.read_text(encoding="utf-8")
        self.assertIn("from __future__ import annotations", script_text)
        sys_py = Path("/usr/bin/python3")
        if not sys_py.is_file():
            self.skipTest("/usr/bin/python3 not available")
        ver_res = subprocess.run(
            [str(sys_py), "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if ver_res.returncode != 0 or ver_res.stdout.strip() != "3.9":
            self.skipTest(f"/usr/bin/python3 is {ver_res.stdout.strip()!r}, not CPython 3.9")
        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "cfg"
            _write_plugins_state(cfg, {"version": 2, "plugins": {}}, {})
            env = {
                "PATH": "/usr/bin:/bin",
                "LANG": os.environ.get("LANG", "C.UTF-8"),
                "HOME": tmp,
            }
            res = subprocess.run(
                [BASH, str(DOCTOR), "--config-dir", str(cfg), "--json"],
                capture_output=True,
                text=True,
                env=env,
                timeout=10,
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            doc = json.loads(res.stdout)
            self.assertEqual(doc["conflicts"], [])


if __name__ == "__main__":
    unittest.main()
