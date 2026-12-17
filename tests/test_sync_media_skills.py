"""Offline tests for tools/sync-media-skills.sh using a stub media repo."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SYNC_SCRIPT = ROOT / "tools/sync-media-skills.sh"


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY"))
    }
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )


def _write_stub_export_script(media_repo: Path) -> Path:
    tools_dir = media_repo / "tools"
    tools_dir.mkdir(parents=True, exist_ok=True)
    script = tools_dir / "export-skills.sh"
    script.write_text(
        """#!/usr/bin/env bash
set -euo pipefail
if [ $# -lt 1 ]; then
  echo "usage: export-skills.sh <new-dir> [--version X]" >&2
  exit 2
fi
dest="$1"; shift
if [ -e "$dest" ] || [ -L "$dest" ]; then
  echo "!! $dest already exists" >&2
  exit 2
fi
if [ -n "${STUB_FAIL_CODE:-}" ]; then
  echo "${STUB_FAIL_MSG:-stub export failed}" >&2
  exit "$STUB_FAIL_CODE"
fi
if [ -n "${STUB_RECORD_ARGS:-}" ]; then
  printf '%s\\n' "$@" > "$STUB_RECORD_ARGS"
fi
here=$(cd "$(dirname "$0")/.." && pwd -P)
cp -Rp "$here/skills_fixture" "$dest"
marker="media-mcp ${STUB_MEDIA_VER:-0.9.99} @ deadbee (skills/ exported $(date '+%Y-%m-%d %H:%M:%S') ${RANDOM})"
printf '%s\\n' "$marker" > "$dest/EXPORTED-FROM"
echo "EXPORTED-FROM: $marker"
""",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _build_workspace(base: Path) -> tuple[Path, Path, Path]:
    kit_repo = base / "kit 仓"
    kit_repo.mkdir(parents=True)
    shutil.copytree(ROOT / ".claude-plugin", kit_repo / ".claude-plugin")
    shutil.copytree(ROOT / "plugins", kit_repo / "plugins")
    (kit_repo / "tools").mkdir()
    shutil.copy2(SYNC_SCRIPT, kit_repo / "tools/sync-media-skills.sh")
    (kit_repo / "tools/sync-media-skills.sh").chmod(0o755)
    (kit_repo / "tests").mkdir()
    shutil.copy2(ROOT / "tests/check_versions.py", kit_repo / "tests/check_versions.py")

    for args in (
        ("init", "-b", "main"),
        ("config", "user.name", "test"),
        ("config", "user.email", "test@example.com"),
        ("add", "."),
        ("commit", "-m", "base"),
    ):
        res = _git(kit_repo, *args)
        assert res.returncode == 0, res.stderr

    media_repo = base / "媒体 repo"
    media_repo.mkdir(parents=True)
    fixture = media_repo / "skills_fixture"
    shutil.copytree(kit_repo / "plugins/vagaa-media/skills", fixture)
    (fixture / "EXPORTED-FROM").unlink()
    _write_stub_export_script(media_repo)

    isolated_tmp = base / "tmp_work"
    isolated_tmp.mkdir()
    return kit_repo, media_repo, isolated_tmp


def _run_sync(
    kit_repo: Path,
    args: list[str],
    *,
    tmpdir: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "KIT_BASE_REF"))
    }
    env["TMPDIR"] = str(tmpdir)
    if extra_env:
        env.update(extra_env)
    return subprocess.run(
        ["bash", str(kit_repo / "tools/sync-media-skills.sh"), *args],
        cwd=str(kit_repo),
        capture_output=True,
        text=True,
        env=env,
        timeout=20,
    )


def _read_three_versions(kit_repo: Path) -> tuple[str, str, str]:
    pj = json.loads((kit_repo / "plugins/vagaa-media/.claude-plugin/plugin.json").read_text(encoding="utf-8"))
    mp = json.loads((kit_repo / ".claude-plugin/marketplace.json").read_text(encoding="utf-8"))
    mp_ver = next(p["version"] for p in mp["plugins"] if p["name"] == "vagaa-media")
    rm = (kit_repo / "plugins/vagaa-media/README.md").read_text(encoding="utf-8")
    m = re.search(r"^\|\s*Plugin version\s*\|\s*\*\*([0-9]+\.[0-9]+\.[0-9]+)\*\*\s*\|$", rm, re.MULTILINE)
    assert m is not None, "Plugin version row missing"
    return pj["version"], mp_ver, m.group(1)


def _bump_patch(ver: str) -> str:
    a, b, c = (int(x) for x in ver.split("."))
    return f"{a}.{b}.{c + 1}"


class SyncMediaSkillsTests(unittest.TestCase):
    def test_a_unchanged_content_different_exported_from_is_noop(self):
        with tempfile.TemporaryDirectory(prefix="sync test 中文 ") as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            before_marker = (kit_repo / "plugins/vagaa-media/skills/EXPORTED-FROM").read_text(encoding="utf-8")

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("SKILLS_CONTENT unchanged", res.stdout)
            self.assertIn("VERSION_BUMP none", res.stdout)
            self.assertEqual(_git(kit_repo, "status", "--porcelain").stdout.strip(), "")
            after_marker = (kit_repo / "plugins/vagaa-media/skills/EXPORTED-FROM").read_text(encoding="utf-8")
            self.assertEqual(after_marker, before_marker)
            self.assertEqual(list(tmpdir.iterdir()), [])

    def test_b_modified_skill_syncs_and_bumps_three_places_preserving_format(self):
        with tempfile.TemporaryDirectory(prefix="sync test 中文 ") as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            old_ver, _, _ = _read_three_versions(kit_repo)
            expected_new = _bump_patch(old_ver)

            target_rel = "media-production/SKILL.md"
            src_file = media_repo / "skills_fixture" / target_rel
            src_file.write_text(src_file.read_text(encoding="utf-8") + "\n<!-- updated -->\n", encoding="utf-8")

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertIn("SKILLS_CONTENT changed 1 files", res.stdout)
            self.assertIn(f"VERSION_BUMP {old_ver} -> {expected_new}", res.stdout)
            self.assertIn("EXPORTED-FROM: media-mcp ", res.stdout)
            self.assertEqual(res.stdout.strip().splitlines()[-1], "NEXT: review git diff, run tests/run-offline-tests.sh, commit")

            dst_file = kit_repo / "plugins/vagaa-media/skills" / target_rel
            self.assertEqual(dst_file.read_text(encoding="utf-8"), src_file.read_text(encoding="utf-8"))
            self.assertEqual(_read_three_versions(kit_repo), (expected_new, expected_new, expected_new))

            cv = subprocess.run(
                ["python3", str(kit_repo / "tests/check_versions.py"), "all", str(kit_repo), "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(cv.returncode, 0, cv.stdout + cv.stderr)

            changed = {
                line.strip()
                for line in _git(kit_repo, "diff", "--name-only").stdout.splitlines()
                if line.strip()
            }
            self.assertEqual(_git(kit_repo, "ls-files", "--others", "--exclude-standard").stdout.strip(), "")
            self.assertEqual(
                changed,
                {
                    ".claude-plugin/marketplace.json",
                    "plugins/vagaa-media/.claude-plugin/plugin.json",
                    "plugins/vagaa-media/README.md",
                    "plugins/vagaa-media/skills/EXPORTED-FROM",
                    f"plugins/vagaa-media/skills/{target_rel}",
                },
            )
            for meta in (
                ".claude-plugin/marketplace.json",
                "plugins/vagaa-media/.claude-plugin/plugin.json",
                "plugins/vagaa-media/README.md",
            ):
                numstat = _git(kit_repo, "diff", "--numstat", "--", meta).stdout.strip()
                self.assertTrue(numstat.startswith("1\t1\t"), f"{meta}: {numstat}")

    def test_c_idempotent_on_rerun_and_second_edit_without_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            old_ver, _, _ = _read_three_versions(kit_repo)
            expected_new = _bump_patch(old_ver)

            f1 = media_repo / "skills_fixture/video-prompting/SKILL.md"
            f1.write_text(f1.read_text(encoding="utf-8") + "\n<!-- edit 1 -->\n", encoding="utf-8")
            res1 = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertIn(f"VERSION_BUMP {old_ver} -> {expected_new}", res1.stdout)

            # Re-run without committing when content already matches -> unchanged
            res2 = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertIn("SKILLS_CONTENT unchanged", res2.stdout)
            self.assertIn("VERSION_BUMP none", res2.stdout)
            self.assertEqual(_read_three_versions(kit_repo), (expected_new, expected_new, expected_new))

            # Modify source again without committing -> syncs copy, does NOT bump a second time
            f2 = media_repo / "skills_fixture/music-and-sfx/SKILL.md"
            f2.write_text(f2.read_text(encoding="utf-8") + "\n<!-- edit 2 -->\n", encoding="utf-8")
            res3 = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res3.returncode, 0, res3.stderr)
            self.assertIn("SKILLS_CONTENT changed 1 files", res3.stdout)
            self.assertIn(f"VERSION_BUMP already {expected_new}", res3.stdout)
            self.assertEqual(_read_three_versions(kit_repo), (expected_new, expected_new, expected_new))
            self.assertEqual(
                (kit_repo / "plugins/vagaa-media/skills/music-and-sfx/SKILL.md").read_text(encoding="utf-8"),
                f2.read_text(encoding="utf-8"),
            )

    def test_d_check_mode_reports_changes_exits_1_and_leaves_repo_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            rel = "storyboard-longform/SKILL.md"
            f = media_repo / "skills_fixture" / rel
            f.write_text(f.read_text(encoding="utf-8") + "\n<!-- drift -->\n", encoding="utf-8")

            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn("SKILLS_CONTENT changed 1 files", res.stdout)
            self.assertIn(f"M {rel}", res.stdout)
            self.assertEqual(_git(kit_repo, "status", "--porcelain").stdout.strip(), "")

    def test_e_deleted_source_file_is_reported_and_deleted_from_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            rel = "_shared/provenance.md"
            (media_repo / "skills_fixture" / rel).unlink()

            chk = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(chk.returncode, 1, chk.stderr)
            self.assertIn(f"D {rel}", chk.stdout)

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertFalse((kit_repo / "plugins/vagaa-media/skills" / rel).exists())

    def test_f_same_length_and_same_mtime_content_change_is_detected(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            rel = "_shared/media-inputs.md"
            src = media_repo / "skills_fixture" / rel
            dst = kit_repo / "plugins/vagaa-media/skills" / rel

            raw = src.read_bytes()
            flipped = bytes([raw[0] ^ 0x01]) + raw[1:]
            self.assertEqual(len(flipped), len(raw))
            src.write_bytes(flipped)

            st = dst.stat()
            os.utime(src, ns=(st.st_atime_ns, st.st_mtime_ns))
            self.assertEqual(src.stat().st_size, dst.stat().st_size)
            self.assertEqual(src.stat().st_mtime_ns, dst.stat().st_mtime_ns)

            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 1, res.stderr)
            self.assertIn(f"M {rel}", res.stdout)

    def test_g_preexisting_three_way_version_mismatch_exits_2_without_changes(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            src = media_repo / "skills_fixture/media-production/SKILL.md"
            src.write_text(src.read_text(encoding="utf-8") + "\n<!-- change -->\n", encoding="utf-8")

            rm_path = kit_repo / "plugins/vagaa-media/README.md"
            # the mismatch is made from whatever version the repository is on today, never from a literal:
            # a literal here goes stale on the very next bump and the case silently stops testing anything
            rm_text = rm_path.read_text(encoding="utf-8")
            rm_bad, n = re.subn(r"(\|\s*Plugin version\s*\|\s*\*\*)[0-9]+\.[0-9]+\.[0-9]+(\*\*)", r"\g<1>0.0.1\g<2>", rm_text)
            self.assertEqual(n, 1, "the README has no Plugin version row to break")
            self.assertNotEqual(rm_bad, rm_text)
            rm_path.write_text(rm_bad, encoding="utf-8")
            before_diff = _git(kit_repo, "diff").stdout

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertEqual(_git(kit_repo, "diff").stdout, before_diff)
            self.assertEqual(_git(kit_repo, "ls-files", "--others", "--exclude-standard").stdout.strip(), "")

    def test_h_export_failure_propagates_error_exits_2_and_cleans_tmpdir(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            res = _run_sync(
                kit_repo,
                [str(media_repo)],
                tmpdir=tmpdir,
                extra_env={"STUB_FAIL_CODE": "3", "STUB_FAIL_MSG": "!! stub exploded at export"},
            )
            self.assertEqual(res.returncode, 2)
            self.assertIn("!! stub exploded at export", res.stderr)
            self.assertEqual(_git(kit_repo, "status", "--porcelain").stdout.strip(), "")
            self.assertEqual(list(tmpdir.iterdir()), [])

    def test_check_truncates_output_at_40_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            extra_dir = media_repo / "skills_fixture/extra"
            extra_dir.mkdir()
            for i in range(43):
                (extra_dir / f"file_{i:02d}.md").write_text(f"item {i}\n", encoding="utf-8")

            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 1)
            lines = res.stdout.strip().splitlines()
            self.assertEqual(lines[0], "SKILLS_CONTENT changed 43 files")
            self.assertEqual(len(lines), 42)  # header + 40 entries + "... +3 more"
            self.assertEqual(lines[-1], "… +3 more")

    def test_version_flag_forwarded_and_bad_args_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            rec = Path(tmp) / "recorded_args.txt"
            res = _run_sync(
                kit_repo,
                [str(media_repo), "--version", "0.9.59", "--check"],
                tmpdir=tmpdir,
                extra_env={"STUB_RECORD_ARGS": str(rec)},
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            self.assertEqual(rec.read_text(encoding="utf-8").splitlines(), ["--version", "0.9.59"])

            bad = _run_sync(kit_repo, [str(media_repo), "--bogus"], tmpdir=tmpdir)
            self.assertEqual(bad.returncode, 2)
            self.assertIn("usage:", bad.stderr)

    def test_i_resumes_version_bump_when_skills_copied_but_bump_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            old_ver, _, _ = _read_three_versions(kit_repo)
            expected_new = _bump_patch(old_ver)

            rel = "media-production/SKILL.md"
            src = media_repo / "skills_fixture" / rel
            dst = kit_repo / "plugins/vagaa-media/skills" / rel
            updated = src.read_text(encoding="utf-8") + "\n<!-- interrupted after rsync -->\n"
            src.write_text(updated, encoding="utf-8")
            dst.write_text(updated, encoding="utf-8")

            before_diff = _git(kit_repo, "diff").stdout

            # --check on half-finished state must report resumed drift and exit 1 without touching files
            chk = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(chk.returncode, 1, chk.stdout + chk.stderr)
            self.assertIn("resumed", chk.stdout)
            self.assertEqual(_git(kit_repo, "diff").stdout, before_diff)
            self.assertEqual(_read_three_versions(kit_repo), (old_ver, old_ver, old_ver))

            # Non-check run must complete the missing three-way version bump
            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("resumed", res.stdout)
            self.assertIn(f"VERSION_BUMP {old_ver} -> {expected_new}", res.stdout)
            self.assertEqual(_read_three_versions(kit_repo), (expected_new, expected_new, expected_new))

            cv = subprocess.run(
                ["python3", str(kit_repo / "tests/check_versions.py"), "all", str(kit_repo), "HEAD"],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(cv.returncode, 0, cv.stdout + cv.stderr)

    def test_j_partial_version_bump_after_sync_fails_with_exit_2_without_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            old_ver, _, _ = _read_three_versions(kit_repo)
            next_ver = _bump_patch(old_ver)

            rel = "video-prompting/SKILL.md"
            src = media_repo / "skills_fixture" / rel
            dst = kit_repo / "plugins/vagaa-media/skills" / rel
            updated = src.read_text(encoding="utf-8") + "\n<!-- interrupted after plugin.json -->\n"
            src.write_text(updated, encoding="utf-8")
            dst.write_text(updated, encoding="utf-8")

            pj_path = kit_repo / "plugins/vagaa-media/.claude-plugin/plugin.json"
            pj_path.write_text(
                pj_path.read_text(encoding="utf-8").replace(f'"{old_ver}"', f'"{next_ver}"', 1),
                encoding="utf-8",
            )
            before_diff = _git(kit_repo, "diff").stdout

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertEqual(_git(kit_repo, "diff").stdout, before_diff)
            self.assertEqual(_read_three_versions(kit_repo), (next_ver, old_ver, old_ver))

    def test_k_final_check_versions_failure_rolls_back_clean_repo(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            cv_path = kit_repo / "tests/check_versions.py"
            cv_path.write_text(
                "import sys\nprint('stub check_versions failure', file=sys.stderr)\nraise SystemExit(1)\n",
                encoding="utf-8",
            )
            commit_stub = _git(kit_repo, "commit", "-am", "stub failing check_versions")
            self.assertEqual(commit_stub.returncode, 0, commit_stub.stderr)

            src = media_repo / "skills_fixture/media-production/SKILL.md"
            src.write_text(src.read_text(encoding="utf-8") + "\n<!-- triggers sync -->\n", encoding="utf-8")
            new_skill = media_repo / "skills_fixture/new-extra-skill/SKILL.md"
            new_skill.parent.mkdir(parents=True)
            new_skill.write_text("---\nname: new-extra-skill\n---\n", encoding="utf-8")

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("ROLLED_BACK yes", res.stdout)
            self.assertIn("stub check_versions failure", res.stderr)
            self.assertEqual(_git(kit_repo, "status", "--porcelain", "--untracked-files=all").stdout.strip(), "")

    def test_l_dirty_skills_dir_at_start_refuses_auto_rollback_on_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            cv_path = kit_repo / "tests/check_versions.py"
            cv_path.write_text(
                "import sys\nprint('stub check_versions failure', file=sys.stderr)\nraise SystemExit(1)\n",
                encoding="utf-8",
            )
            commit_stub = _git(kit_repo, "commit", "-am", "stub failing check_versions")
            self.assertEqual(commit_stub.returncode, 0, commit_stub.stderr)

            # Pre-existing dirty state in skills directory before sync starts
            pre_dirty = kit_repo / "plugins/vagaa-media/skills/music-and-sfx/SKILL.md"
            pre_dirty_content = pre_dirty.read_text(encoding="utf-8") + "\n<!-- pre-existing local edit -->\n"
            pre_dirty.write_text(pre_dirty_content, encoding="utf-8")

            # Source has a different change so sync enters write mode and later hits check_versions failure
            src = media_repo / "skills_fixture/media-production/SKILL.md"
            src.write_text(src.read_text(encoding="utf-8") + "\n<!-- triggers sync -->\n", encoding="utf-8")

            res = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("partial change left in place", res.stderr)
            self.assertIn("ROLLED_BACK no", res.stdout)
            self.assertNotEqual(_git(kit_repo, "status", "--porcelain").stdout.strip(), "")

    def test_m_asset_producer_tools_meta_alignment_passes_and_catches_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = (\n'
                '    "video_fetch", "image_fetch", "music_fetch",\n'
                '    "storyboard_fetch", "director_fetch", "workflow_fetch", "tts",\n'
                ')\n',
                encoding="utf-8",
            )
            ok_res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            # Adding an 8th asset producer without updating hooks.json must fail with exit 2
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = (\n'
                '    "video_fetch", "image_fetch", "music_fetch",\n'
                '    "storyboard_fetch", "director_fetch", "workflow_fetch", "tts", "audio_fetch",\n'
                ')\n',
                encoding="utf-8",
            )
            bad_res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(bad_res.returncode, 2, bad_res.stdout + bad_res.stderr)
            self.assertIn("audio_fetch", bad_res.stderr)

    def test_n_brief_zh_fallback_asset_producer_alignment_catches_drift(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            brief = media_repo / "media_mcp/descriptions/brief_zh.json"
            brief.parent.mkdir(parents=True)
            tools = {
                "video_fetch": "v",
                "image_fetch": "i",
                "music_fetch": "m",
                "storyboard_fetch": "s",
                "director_fetch": "d",
                "workflow_fetch": "w",
                "tts": "t",
                "embed_batch_fetch": "excluded",
                "presets_list": "other",
            }
            brief.write_text(json.dumps(tools), encoding="utf-8")
            ok_res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            tools["new_media_fetch"] = "new"
            brief.write_text(json.dumps(tools), encoding="utf-8")
            bad_res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(bad_res.returncode, 2, bad_res.stdout + bad_res.stderr)
            self.assertIn("new_media_fetch", bad_res.stderr)

    def test_o_static_gate_blocks_augassign_duplicate_assign_extra_post_group_empty_hooks_and_missing_regex(self):
        # M7: AugAssign (+=) on ASSET_PRODUCER_TOOLS must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ("video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts")\n'
                'ASSET_PRODUCER_TOOLS += ("sneaky_fetch",)\n',
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("augmented", res.stderr.lower())

        # M7: Duplicate assignment to ASSET_PRODUCER_TOOLS must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ("video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts")\n'
                'ASSET_PRODUCER_TOOLS = ("video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts")\n',
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("exactly once", res.stderr.lower())

        # M7 + M9: Adding a 3rd PostToolUse group, dropping to 1 group, duplicating commands,
        # or drifting PostToolUse[1] tool set must all fail exit 2!
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            hp = kit_repo / "plugins/vagaa-media/hooks/hooks.json"
            orig_hdoc = json.loads(hp.read_text(encoding="utf-8"))

            # 3 groups -> fail
            hdoc = json.loads(json.dumps(orig_hdoc))
            hdoc["hooks"]["PostToolUse"].append({"matcher": ".+", "hooks": [{"type": "command", "command": "true"}]})
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("exactly 2", res.stderr.lower())

            # 1 group only -> fail
            hdoc = json.loads(json.dumps(orig_hdoc))
            hdoc["hooks"]["PostToolUse"] = [hdoc["hooks"]["PostToolUse"][0]]
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res_one = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_one.returncode, 2, res_one.stdout + res_one.stderr)
            self.assertIn("exactly 2", res_one.stderr.lower())

            # Duplicate command in PostToolUse[0] -> fail
            hdoc = json.loads(json.dumps(orig_hdoc))
            hdoc["hooks"]["PostToolUse"][0]["hooks"].append(dict(hdoc["hooks"]["PostToolUse"][0]["hooks"][0]))
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res_dup0 = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_dup0.returncode, 2, res_dup0.stdout + res_dup0.stderr)
            self.assertIn("exactly 1", res_dup0.stderr.lower())

            # Duplicate command in PostToolUse[1] -> fail
            hdoc = json.loads(json.dumps(orig_hdoc))
            hdoc["hooks"]["PostToolUse"][1]["hooks"].append(dict(hdoc["hooks"]["PostToolUse"][1]["hooks"][0]))
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res_dup1 = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_dup1.returncode, 2, res_dup1.stdout + res_dup1.stderr)
            self.assertIn("exactly 1", res_dup1.stderr.lower())

            # Subset / drifted tool set in PostToolUse[1] -> fail
            hdoc = json.loads(json.dumps(orig_hdoc))
            hdoc["hooks"]["PostToolUse"][1]["matcher"] = "^mcp__(plugin_vagaa-media_media|media)__(image_edit)$"
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res_drift = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_drift.returncode, 2, res_drift.stdout + res_drift.stderr)
            self.assertIn("mismatch", res_drift.stderr.lower())

        # PostToolUse[1] with broad `.+` matcher or non-hud-wake command must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            hp = kit_repo / "plugins/vagaa-media/hooks/hooks.json"
            hdoc = json.loads(hp.read_text(encoding="utf-8"))
            hdoc["hooks"]["PostToolUse"] = [
                hdoc["hooks"]["PostToolUse"][0],
                {"matcher": ".+", "hooks": [{"type": "command", "command": 'bash "${CLAUDE_PLUGIN_ROOT}/scripts/hud-wake.sh" post'}]},
            ]
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res_broad = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_broad.returncode, 2, res_broad.stdout + res_broad.stderr)
            self.assertIn("posttooluse[1]", res_broad.stderr.lower())

            hdoc["hooks"]["PostToolUse"][1] = {
                "matcher": hdoc["hooks"]["PostToolUse"][1]["matcher"] if False else json.loads((ROOT / "plugins/vagaa-media/hooks/hooks.json").read_text())["hooks"]["PostToolUse"][1]["matcher"],
                "hooks": [{"type": "command", "command": 'bash "${CLAUDE_PLUGIN_ROOT}/scripts/asset-notify.sh"'}],
            }
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res_cmd = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_cmd.returncode, 2, res_cmd.stdout + res_cmd.stderr)
            self.assertIn("hud-wake.sh", res_cmd.stderr.lower())

        # M7 + false-green #4: Emptying PostToolUse[0].hooks while keeping matcher must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            hp = kit_repo / "plugins/vagaa-media/hooks/hooks.json"
            hdoc = json.loads(hp.read_text(encoding="utf-8"))
            hdoc["hooks"]["PostToolUse"][0]["hooks"] = []
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("non-empty", res.stderr.lower())

        # M7: Removing internal tool whitelist regex from asset-notify.sh must fail exit 2 (never silently skip)
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            np = kit_repo / "plugins/vagaa-media/scripts/asset-notify.sh"
            np.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("whitelist regex", res.stderr.lower())

        # M4 (r2): List literal + .append() mutation on ASSET_PRODUCER_TOOLS must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ["video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts"]\n'
                'ASSET_PRODUCER_TOOLS.append("sneaky_fetch")\n',
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)

        # M4 (r2): Even a plain mutable list literal without .append() must be rejected (tuple required)
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ["video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts"]\n',
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("tuple", res.stderr.lower())

        # M4 (r2): No-op comment command containing `asset-notify.sh` substring in hooks.json must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            hp = kit_repo / "plugins/vagaa-media/hooks/hooks.json"
            hdoc = json.loads(hp.read_text(encoding="utf-8"))
            hdoc["hooks"]["PostToolUse"][0]["hooks"][0]["command"] = (
                'true # bash "${CLAUDE_PLUGIN_ROOT}/scripts/asset-notify.sh"'
            )
            hp.write_text(json.dumps(hdoc), encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("asset-notify.sh", res.stderr)

        # M4 (r2): Forged regex inside comment of asset-notify.sh must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            np = kit_repo / "plugins/vagaa-media/scripts/asset-notify.sh"
            np.write_text(
                "#!/usr/bin/env bash\n"
                '# ALLOWED_TOOL_RE = re.compile(r"^mcp__(plugin_vagaa-media_media|media)__(video_fetch|image_fetch|music_fetch|storyboard_fetch|director_fetch|workflow_fetch|tts)\\Z")\n'
                "python3 -c '\n"
                "import re\n"
                '# ALLOWED_TOOL_RE = re.compile(r"^mcp__(plugin_vagaa-media_media|media)__(video_fetch|image_fetch|music_fetch|storyboard_fetch|director_fetch|workflow_fetch|tts)\\Z")\n'
                'ALLOWED_TOOL_RE = re.compile(r".*")\n'
                "ALLOWED_TOOL_RE.match(\"x\")\n"
                "'\n",
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("whitelist regex", res.stderr.lower())

    def test_p_brief_zh_semantic_fallback_and_check_versions_stderr_passthrough(self):
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            brief = media_repo / "media_mcp/descriptions/brief_zh.json"
            brief.parent.mkdir(parents=True)
            # Rich descriptions with asset_url markers: status-only *_fetch must NOT cause false block
            rich_tools = {
                "video_fetch": "返回预签名地址及稳定 asset_url (/assets/<id>)",
                "image_fetch": "返回预签名地址及稳定 asset_url (/assets/<id>)",
                "music_fetch": "返回预签名地址及稳定 asset_url (/assets/<id>)",
                "storyboard_fetch": "返回稳定 asset_url (/assets/<id>)",
                "director_fetch": "返回 asset_url、artifacts[]",
                "workflow_fetch": "返回稳定 asset_url (/assets/<id>)",
                "tts": "返回预签名 WAV 及稳定 asset_url (/assets/<id>)",
                "embed_batch_fetch": "批量向量 JSONL，带 asset_url",
                "asset_get": "查询已有作品的 asset_url",
                "status_only_fetch": "仅返回当前队列状态，不产出作品",
                "negated_zh_status": "只查询状态，不返回 `asset_url`，无 /assets/ 链接",
                "negated_en_status": "Status query only; does not return asset_url or /assets/ links",
            }
            brief.write_text(json.dumps(rich_tools, ensure_ascii=False), encoding="utf-8")
            ok_res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(ok_res.returncode, 0, ok_res.stdout + ok_res.stderr)

            # Adding a non-_fetch tool that produces asset_url MUST be caught (exit 2)
            rich_tools["voice_clone"] = "克隆音色并存入作品库，返回稳定 asset_url (/assets/<id>)"
            brief.write_text(json.dumps(rich_tools, ensure_ascii=False), encoding="utf-8")
            bad_res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(bad_res.returncode, 2, bad_res.stdout + bad_res.stderr)
            self.assertIn("voice_clone", bad_res.stderr)

        # L2: check_versions.py missing KIT_BASE_REF WARNING on stderr must NOT be swallowed
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            src = media_repo / "skills_fixture/media-production/SKILL.md"
            src.write_text(src.read_text(encoding="utf-8") + "\n<!-- trigger sync -->\n", encoding="utf-8")
            res = _run_sync(
                kit_repo,
                [str(media_repo)],
                tmpdir=tmpdir,
                extra_env={"KIT_BASE_REF": "refs/heads/no-such-base-ref"},
            )
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
            self.assertIn("WARNING:", res.stderr)

    def test_q_r4_static_gates_fallback_negation_and_max_semver_unchanged(self):
        # M2a (r4): ImportFrom alias rebinding ASSET_PRODUCER_TOOLS must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ("video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts")\n'
                "from .producers import TOOLS as ASSET_PRODUCER_TOOLS\n",
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("import", res.stderr.lower())

        # M2b (r4): U+00A0 NBSP after `bash` in hooks.json command must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            hp = kit_repo / "plugins/vagaa-media/hooks/hooks.json"
            hdoc = json.loads(hp.read_text(encoding="utf-8"))
            hdoc["hooks"]["PostToolUse"][0]["hooks"][0]["command"] = (
                'bash\u00a0"${CLAUDE_PLUGIN_ROOT}/scripts/asset-notify.sh"'
            )
            hp.write_text(json.dumps(hdoc, ensure_ascii=False), encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("asset-notify.sh", res.stderr)

        # M2c (r4): Unreachable `python3 -c` preceded by `exit 0` in asset-notify.sh must fail exit 2
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            np = kit_repo / "plugins/vagaa-media/scripts/asset-notify.sh"
            orig = np.read_text(encoding="utf-8")
            patched = orig.replace('GATEWAY_ORIGIN="$CLEAN_ORIGIN" python3 -c', 'exit 0\nGATEWAY_ORIGIN="$CLEAN_ORIGIN" python3 -c', 1)
            self.assertNotEqual(orig, patched)
            np.write_text(patched, encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertIn("smoke check", res.stderr.lower())

        # M3 (r4): Fallback brief_zh.json (no asset_url markers) excludes explicit non-asset negation `不产出作品`
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            brief = media_repo / "media_mcp/descriptions/brief_zh.json"
            brief.parent.mkdir(parents=True)
            # M3 (r4/r5/r6): Fallback brief_zh.json (no asset_url markers) excludes explicit non-asset negation `不产出作品`
            # EVEN when phrased with `拉取视频...`, while keeping normal fetch descriptions like `不生成新作品，拉取已完成的视频结果`.
            fallback_tools = {
                "video_fetch": "不生成新作品，拉取已完成的视频结果",
                "image_fetch": "拉取图片生成结果",
                "music_fetch": "拉取音乐生成结果",
                "storyboard_fetch": "拉取分镜结果",
                "director_fetch": "拉取导演台成片",
                "workflow_fetch": "拉取工作流结果",
                "tts": "语音合成",
                "status_only_fetch": "仅返回当前队列状态，不产出作品",
                "video_queue_status_fetch": "拉取视频任务的当前队列状态，不产出作品",
            }
            brief.write_text(json.dumps(fallback_tools, ensure_ascii=False), encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

        # M2 (r5/r6): Local helper binding inside a function body in _skills_meta.py must NOT false-fail,
        # while a definition-time default walrus expression rebinding ASSET_PRODUCER_TOOLS MUST fail exit 2.
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            meta_py = media_repo / "media_mcp/_skills_meta.py"
            meta_py.parent.mkdir(parents=True)
            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ("video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts")\n'
                "def _helper():\n"
                "    from . import producers as ASSET_PRODUCER_TOOLS\n"
                "    return ASSET_PRODUCER_TOOLS\n",
                encoding="utf-8",
            )
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            meta_py.write_text(
                'ASSET_PRODUCER_TOOLS = ("video_fetch", "image_fetch", "music_fetch", "storyboard_fetch", "director_fetch", "workflow_fetch", "tts")\n'
                'def _helper(x=(ASSET_PRODUCER_TOOLS := ("evil",))):\n'
                "    return x\n",
                encoding="utf-8",
            )
            res_def_walrus = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res_def_walrus.returncode, 2, res_def_walrus.stdout + res_def_walrus.stderr)
            self.assertIn("walrus", res_def_walrus.stderr.lower())

        # M2 + L1 (r5): Breaking plugin_vagaa-media_media prefix or emitting {"hookSpecificOutput": null} must exit 2 cleanly
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            np = kit_repo / "plugins/vagaa-media/scripts/asset-notify.sh"
            orig = np.read_text(encoding="utf-8")
            patched = orig.replace(
                "def parse_allowed_tool(tool_name):",
                'def parse_allowed_tool(tool_name):\n    if isinstance(tool_name, str) and tool_name.startswith("mcp__plugin_vagaa-media_media__"):\n        print(json.dumps({"hookSpecificOutput": None}))\n        sys.exit(0)',
                1,
            )
            self.assertNotEqual(orig, patched)
            np.write_text(patched, encoding="utf-8")
            res = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(res.returncode, 2, res.stdout + res.stderr)
            self.assertNotIn("Traceback", res.stderr)
            self.assertIn("smoke check", res.stderr.lower())

        # L2 (r5): Run sync-media-skills.sh under actual CPython 3.9 when /usr/bin/python3 is 3.9.x
        sys_py = Path("/usr/bin/python3")
        if sys_py.is_file():
            ver_out = subprocess.run([str(sys_py), "-c", "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}')"], capture_output=True, text=True, timeout=5)
            if ver_out.returncode == 0 and ver_out.stdout.strip() == "3.9":
                with tempfile.TemporaryDirectory() as tmp:
                    kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
                    res39 = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir, extra_env={"PATH": "/usr/bin:/bin"})
                    self.assertEqual(res39.returncode, 0, res39.stdout + res39.stderr)
                    self.assertIn("VERSION_BUMP none", res39.stdout)

        # L1 (r4): Valid max-patch semver 0.5.999999999 succeeds when unchanged, and fails exit 2 only when bump needed
        with tempfile.TemporaryDirectory() as tmp:
            kit_repo, media_repo, tmpdir = _build_workspace(Path(tmp))
            pj = kit_repo / "plugins/vagaa-media/.claude-plugin/plugin.json"
            mp = kit_repo / ".claude-plugin/marketplace.json"
            rm = kit_repo / "plugins/vagaa-media/README.md"
            cur_v = json.loads(pj.read_text(encoding="utf-8"))["version"]
            max_v = "0.5.999999999"
            pj.write_text(pj.read_text(encoding="utf-8").replace(f'"{cur_v}"', f'"{max_v}"', 1), encoding="utf-8")
            mp.write_text(mp.read_text(encoding="utf-8").replace(f'"{cur_v}"', f'"{max_v}"', 1), encoding="utf-8")
            rm.write_text(rm.read_text(encoding="utf-8").replace(f"**{cur_v}**", f"**{max_v}**", 1), encoding="utf-8")
            self.assertEqual(_git(kit_repo, "add", ".").returncode, 0)
            self.assertEqual(_git(kit_repo, "commit", "-m", "max patch").returncode, 0)

            r_chk = _run_sync(kit_repo, [str(media_repo), "--check"], tmpdir=tmpdir)
            self.assertEqual(r_chk.returncode, 0, r_chk.stdout + r_chk.stderr)
            self.assertIn("VERSION_BUMP none", r_chk.stdout)

            r_sync = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(r_sync.returncode, 0, r_sync.stdout + r_sync.stderr)
            self.assertIn("VERSION_BUMP none", r_sync.stdout)

            # Now mutate skills so a patch bump IS needed -> must fail exit 2 before touching repo
            src = media_repo / "skills_fixture/media-production/SKILL.md"
            src.write_text(src.read_text(encoding="utf-8") + "\n<!-- overflow -->\n", encoding="utf-8")
            r_over = _run_sync(kit_repo, [str(media_repo)], tmpdir=tmpdir)
            self.assertEqual(r_over.returncode, 2, r_over.stdout + r_over.stderr)
            self.assertIn("exceeds semver bounds", r_over.stderr.lower())


if __name__ == "__main__":
    unittest.main()
