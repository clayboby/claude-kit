"""Shared offline version-metadata and skills-export bump checks for claude-kit.

Used by both tests/run-offline-tests.sh and tests/test_hook_manifests.py so
there is a single source of truth for:
  1. Uniqueness of plugin names in .claude-plugin/marketplace.json and three-way
     version consistency across plugin.json, marketplace.json, and plugin README.
  2. Ensuring vagaa-dgx carries its manual-config bundle warning and, when
     present in EXPORTED-FROM, skills_rev matches the normalized skills digest.
  3. Ensuring plugins/vagaa-media/skills/ changes relative to KIT_BASE_REF
     (default: origin/main, local git objects only, no network) are accompanied
     by a strictly higher vagaa-media plugin.json version, with a visible
     stderr WARNING when the base ref is unavailable locally.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

SEMVER_RE = re.compile(r"^(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\.(0|[1-9][0-9]{0,8})\Z")
README_VER_RE = re.compile(
    r"^\|\s*Plugin version\s*\|\s*\*\*([0-9]+\.[0-9]+\.[0-9]+)\*\*\s*\|$",
    re.MULTILINE,
)
SKILLS_REV_FIELD_RE = re.compile(r"\bskills_rev=([^\s|]*)")
SKILLS_REV_HEX_RE = re.compile(r"^[0-9a-f]{12}\Z")


def parse_semver(version: object) -> tuple[int, int, int] | None:
    if not isinstance(version, str):
        return None
    m = SEMVER_RE.match(version)
    if not m:
        return None
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)))


def compute_skills_rev(skills_dir: Path) -> str:
    """Compute canonical 12-hex sha256 digest of skills_dir excluding EXPORTED-FROM."""
    entries: list[tuple[str, str]] = []
    if skills_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(skills_dir, followlinks=False):
            dirnames.sort()
            filenames.sort()
            for fname in filenames:
                full = Path(dirpath) / fname
                rel = full.relative_to(skills_dir).as_posix()
                if rel == "EXPORTED-FROM":
                    continue
                fh = hashlib.sha256()
                if full.is_symlink():
                    fh.update(b"symlink:" + os.readlink(full).encode("utf-8", "surrogateescape"))
                else:
                    with full.open("rb") as f:
                        while True:
                            chunk = f.read(65536)
                            if not chunk:
                                break
                            fh.update(chunk)
                entries.append((rel, fh.hexdigest()))
    h = hashlib.sha256()
    for rel, digest in sorted(entries):
        h.update(f"{rel}\0{digest}\n".encode("utf-8"))
    return h.hexdigest()[:12]


def check_three_way_consistency(repo_root: Path) -> list[str]:
    """Validate marketplace uniqueness, three-way versions, vagaa-dgx notice, and optional skills_rev."""
    errors: list[str] = []
    marketplace_path = repo_root / ".claude-plugin/marketplace.json"
    marketplace = json.loads(marketplace_path.read_text(encoding="utf-8"))
    raw_plugins = marketplace.get("plugins")
    if not isinstance(raw_plugins, list):
        return ["marketplace.json: 'plugins' must be a list"]

    counts: dict[str, int] = {}
    market: dict[str, object] = {}
    market_entries: dict[str, dict] = {}
    for idx, entry in enumerate(raw_plugins):
        if not isinstance(entry, dict):
            errors.append(f"marketplace.json: plugins[{idx}] is not an object")
            continue
        name = entry.get("name")
        if not isinstance(name, str) or not name:
            errors.append(f"marketplace.json: plugins[{idx}] missing valid 'name'")
            continue
        counts[name] = counts.get(name, 0) + 1
        if name not in market:
            market[name] = entry.get("version")
            market_entries[name] = entry

    dups = sorted(name for name, cnt in counts.items() if cnt != 1)
    if dups:
        errors.append(
            "marketplace.json: duplicate plugin entries: "
            + ", ".join(f"{n} (x{counts[n]})" for n in dups)
        )

    plugins_dir = repo_root / "plugins"
    dirs = sorted(p.name for p in plugins_dir.iterdir() if p.is_dir()) if plugins_dir.is_dir() else []
    if set(market) != set(dirs):
        errors.append(f"plugin set mismatch: marketplace={sorted(market)} dirs={dirs}")

    for name in dirs:
        p_json_path = plugins_dir / name / ".claude-plugin/plugin.json"
        readme_path = plugins_dir / name / "README.md"
        p_doc = json.loads(p_json_path.read_text(encoding="utf-8"))
        p_ver = p_doc.get("version")
        m_ver = market.get(name)
        r_matches = README_VER_RE.findall(readme_path.read_text(encoding="utf-8"))
        if parse_semver(p_ver) is None:
            errors.append(f"{name}: plugin.json version {p_ver!r} is not X.Y.Z semver")
        if len(r_matches) != 1:
            errors.append(f"{name}/README.md: expected 1 Plugin version row, found {len(r_matches)}")
            continue
        r_ver = r_matches[0]
        if not (p_ver == m_ver == r_ver):
            errors.append(f"{name}: plugin.json={p_ver} marketplace={m_ver} README={r_ver}")

        if name == "vagaa-dgx":
            m_entry = market_entries.get(name, {})
            m_disp = str(m_entry.get("displayName", ""))
            p_disp = str(p_doc.get("displayName", ""))
            m_desc = str(m_entry.get("description", ""))
            p_desc = str(p_doc.get("description", ""))
            dgx_readme = readme_path.read_text(encoding="utf-8")

            if "Manual Config" not in m_disp:
                errors.append(f"vagaa-dgx: marketplace.json displayName must indicate Manual Config, got {m_disp!r}")
            if "Manual Config" not in p_disp:
                errors.append(f"vagaa-dgx: plugin.json displayName must indicate Manual Config, got {p_disp!r}")

            def _has_no_prompt_warning(text: str) -> bool:
                lower = text.lower()
                return (
                    "不自动弹配置窗" in text
                    or "不会自动弹出配置窗口" in text
                    or "without prompting for options" in lower
                    or "does not prompt" in lower
                    or "does not auto-prompt" in lower
                )

            def _has_single_plugin_guidance(text: str) -> bool:
                lower = text.lower()
                return (
                    "vagaa-media" in text
                    and "vagaa-web-evidence" in text
                    and (
                        "单独安装" in text
                        or "individually" in lower
                        or "on its own" in lower
                        or "install vagaa-media" in lower
                    )
                )

            if not _has_no_prompt_warning(m_desc) or not _has_single_plugin_guidance(m_desc):
                errors.append(
                    "vagaa-dgx: marketplace.json description must warn that CC does not auto-prompt for options and recommend installing vagaa-media / vagaa-web-evidence individually"
                )
            if not _has_no_prompt_warning(p_desc) or not _has_single_plugin_guidance(p_desc):
                errors.append(
                    "vagaa-dgx: plugin.json description must warn that CC does not auto-prompt for options and recommend installing vagaa-media / vagaa-web-evidence individually"
                )
            if not _has_no_prompt_warning(dgx_readme) or not _has_single_plugin_guidance(dgx_readme):
                errors.append(
                    "vagaa-dgx: plugins/vagaa-dgx/README.md must warn that CC does not auto-prompt for options and recommend installing vagaa-media / vagaa-web-evidence individually"
                )

            root_readme_path = repo_root / "README.md"
            if root_readme_path.is_file():
                root_readme = root_readme_path.read_text(encoding="utf-8")
                if not _has_no_prompt_warning(root_readme) or not _has_single_plugin_guidance(root_readme):
                    errors.append(
                        "vagaa-dgx: root README.md must warn that bundle install does not prompt for options and recommend installing vagaa-media / vagaa-web-evidence individually"
                    )

    exported_from = plugins_dir / "vagaa-media/skills/EXPORTED-FROM"
    if exported_from.is_file():
        exp_text = exported_from.read_text(encoding="utf-8")
        rev_matches = SKILLS_REV_FIELD_RE.findall(exp_text)
        if rev_matches:
            expected = compute_skills_rev(plugins_dir / "vagaa-media/skills")
            for raw_val in rev_matches:
                if not SKILLS_REV_HEX_RE.match(raw_val):
                    errors.append(
                        f"vagaa-media: EXPORTED-FROM has invalid skills_rev={raw_val!r} (expected 12 lowercase hex chars)"
                    )
                elif raw_val != expected:
                    errors.append(
                        f"vagaa-media: EXPORTED-FROM skills_rev={raw_val} does not match tree digest {expected}"
                    )

    return errors


def _git_offline(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_TRACE"))
    }
    env["GIT_ALLOW_PROTOCOL"] = ""
    env["GIT_NO_LAZY_FETCH"] = "1"
    return subprocess.run(
        ["git", "-C", str(repo_root), "-c", "protocol.allow=never", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
    )


def check_skills_bump_against_base(repo_root: Path, base_ref: str | None = None) -> tuple[str, str]:
    """Check that vagaa-media skills changes vs base_ref also bump plugin.json version.

    Returns (status, detail) where status is 'ok', 'skip', or 'fail'.
    Only inspects local git objects; never fetches.
    """
    ref = (base_ref if base_ref is not None else os.environ.get("KIT_BASE_REF", "")).strip() or "origin/main"

    rev = _git_offline(repo_root, "rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
    if rev.returncode != 0:
        return ("skip", f"base ref {ref!r} not available locally (no fetch performed)")

    diff = _git_offline(repo_root, "diff", "--quiet", ref, "--", "plugins/vagaa-media/skills")
    untracked = _git_offline(
        repo_root, "ls-files", "--others", "--exclude-standard", "--", "plugins/vagaa-media/skills"
    )
    if diff.returncode not in (0, 1) or untracked.returncode != 0:
        return ("fail", f"git diff failed against {ref!r}: {(diff.stderr or untracked.stderr).strip()}")

    skills_changed = (diff.returncode == 1) or bool(untracked.stdout.strip())
    if not skills_changed:
        return ("ok", f"plugins/vagaa-media/skills/ unchanged vs {ref}")

    base_pj = _git_offline(repo_root, "show", f"{ref}:plugins/vagaa-media/.claude-plugin/plugin.json")
    if base_pj.returncode != 0:
        return ("skip", f"vagaa-media plugin.json absent at base ref {ref!r}")
    try:
        base_ver = json.loads(base_pj.stdout).get("version")
        cur_ver = json.loads(
            (repo_root / "plugins/vagaa-media/.claude-plugin/plugin.json").read_text(encoding="utf-8")
        ).get("version")
    except (ValueError, OSError) as exc:
        return ("fail", f"failed reading plugin.json version: {exc}")

    base_tuple = parse_semver(base_ver)
    cur_tuple = parse_semver(cur_ver)
    if base_tuple is None or cur_tuple is None:
        return ("fail", f"non-semver vagaa-media version (base={base_ver!r}, current={cur_ver!r})")
    if cur_tuple <= base_tuple:
        return (
            "fail",
            f"plugins/vagaa-media/skills/ changed vs {ref} but vagaa-media version did not increase ({base_ver} -> {cur_ver})",
        )
    return ("ok", f"skills changed vs {ref} and vagaa-media version bumped {base_ver} -> {cur_ver}")


def main(argv: list[str]) -> int:
    mode = argv[1] if len(argv) > 1 else "all"
    repo_root = Path(argv[2]).resolve() if len(argv) > 2 else Path(__file__).resolve().parents[1]
    base_ref = argv[3] if len(argv) > 3 else None

    if mode in ("consistency", "all"):
        errs = check_three_way_consistency(repo_root)
        if errs:
            print("; ".join(errs))
            return 1
        if mode == "consistency":
            print("clean")
            return 0

    if mode in ("skills-bump", "all"):
        status, detail = check_skills_bump_against_base(repo_root, base_ref=base_ref)
        print(f"{status}: {detail}")
        if status == "skip":
            print(f"WARNING: skills-bump check skipped — {detail}", file=sys.stderr)
        if status == "fail":
            return 1
        return 0

    print(f"unknown mode: {mode}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
