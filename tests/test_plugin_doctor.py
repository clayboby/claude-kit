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


def _run_doctor(config_dir: Path, *extra_args: str) -> subprocess.CompletedProcess[str]:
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
            self.assertIn(
                "claude plugin uninstall vagaa-media@claude-kit --scope project",
                conflict["cleanup_commands"],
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


if __name__ == "__main__":
    unittest.main()
