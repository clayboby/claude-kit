"""Zero-token CLI controller for vagaa-media HUD (mode, drawer, MOD_UI, desktop, install)."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys
import time
from typing import Any

from . import companion, model, render, syncd


def _plugin_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _hud_line_script() -> Path:
    return _plugin_root() / "scripts" / "vagaa-hud-line"


def _settings_path(client: str) -> Path:
    if client == "claude":
        return Path.home() / ".claude" / "settings.json"
    if client == "sema":
        return Path.home() / ".sema" / "settings.json"
    raise ValueError(f"Unknown client: {client}")


def _compose_statusline_command(existing_cmd: str | None, hud_line_path: str) -> str:
    quoted = shlex.quote(hud_line_path)
    if not existing_cmd or hud_line_path in existing_cmd or "vagaa-hud-line" in existing_cmd:
        return quoted
    return f"VAGAA_HUD_WRAP_CMD={shlex.quote(existing_cmd)} {quoted}"


def install_statusline(
    *,
    clients: list[str],
    apply: bool = False,
    settings_override: dict[str, Path] | None = None,
) -> list[dict[str, Any]]:
    """Wire statusLine in CC/Sema settings.json safely (dry-run by default; preserves existing statusLine)."""
    line_script = str(_hud_line_script())
    report: list[dict[str, Any]] = []
    for cl in clients:
        sp = (settings_override or {}).get(cl) or _settings_path(cl)
        exists = sp.exists()
        data: dict[str, Any] = {}
        if exists:
            data = json.loads(sp.read_text(encoding="utf-8"))
        prev_sl = data.get("statusLine")
        prev_cmd = prev_sl.get("command") if isinstance(prev_sl, dict) else None
        new_cmd = _compose_statusline_command(prev_cmd, line_script)
        new_sl = {"type": "command", "command": new_cmd, "padding": 1}
        entry: dict[str, Any] = {
            "client": cl,
            "path": str(sp),
            "applied": False,
            "previous": prev_sl,
            "proposed": new_sl,
        }
        if apply:
            sp.parent.mkdir(parents=True, exist_ok=True)
            if exists:
                bak = sp.with_name(f"{sp.name}.vagaa-hud.bak")
                if not bak.exists():
                    shutil.copy2(sp, bak)
                entry["backup"] = str(bak)
            data["statusLine"] = new_sl
            model.atomic_write_text(sp, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)
            entry["applied"] = True
        report.append(entry)
    return report


def uninstall_statusline(
    *,
    clients: list[str],
    apply: bool = False,
    settings_override: dict[str, Path] | None = None,
) -> list[dict[str, Any]]:
    """Cleanly remove vagaa-hud-line wrapper from settings.json, restoring wrapped command if any."""
    report: list[dict[str, Any]] = []
    for cl in clients:
        sp = (settings_override or {}).get(cl) or _settings_path(cl)
        if not sp.exists():
            report.append({"client": cl, "path": str(sp), "status": "missing", "applied": False})
            continue
        data = json.loads(sp.read_text(encoding="utf-8"))
        prev_sl = data.get("statusLine")
        prev_cmd = prev_sl.get("command") if isinstance(prev_sl, dict) else ""
        if "vagaa-hud-line" not in str(prev_cmd):
            report.append({"client": cl, "path": str(sp), "status": "unchanged", "applied": False})
            continue
        restored: dict[str, Any] | None = None
        if prev_cmd.startswith("VAGAA_HUD_WRAP_CMD="):
            try:
                toks = shlex.split(prev_cmd)
                for t in toks:
                    if t.startswith("VAGAA_HUD_WRAP_CMD="):
                        orig = t.split("=", 1)[1]
                        if orig:
                            restored = {"type": "command", "command": orig}
                        break
            except ValueError:
                restored = None
        entry = {"client": cl, "path": str(sp), "previous": prev_sl, "restored": restored, "applied": False}
        if apply:
            if restored is not None:
                data["statusLine"] = restored
            else:
                data.pop("statusLine", None)
            model.atomic_write_text(sp, json.dumps(data, ensure_ascii=False, indent=2) + "\n", mode=0o600)
            entry["applied"] = True
        report.append(entry)
    return report


def _open_browser_app(url: str) -> None:
    """Open companion HUD in minimal browser window if on macOS/Linux (best effort)."""
    if sys.platform == "darwin":
        chrome = Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        if chrome.exists():
            subprocess.Popen(
                [str(chrome), f"--app={url}", "--window-size=440,640"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            return
        subprocess.Popen(["open", url], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="vagaa-hud", description="vagaa-media CLI + Desktop real-time status HUD")
    parser.add_argument("--cache-dir", default=None, help="Override HUD cache dir")
    sub = parser.add_subparsers(dest="cmd")

    for mode_name in ("off", "mini", "ribbon", "drawer"):
        sub.add_parser(mode_name, help=f"Switch HUD mode to {mode_name} (zero LLM tokens)")

    p_auto = sub.add_parser("auto", help="Toggle Auto-Reveal (hide when idle)")
    p_auto.add_argument("state", choices=("on", "off"))

    p_theme = sub.add_parser("theme", help="Switch companion theme (dark / light)")
    p_theme.add_argument("name", choices=("dark", "light"))

    p_show = sub.add_parser("show", help="Render Quiet Cinema terminal drawer snapshot")
    p_show.add_argument("--no-color", action="store_true")

    sub.add_parser("status", help="Show current HUD mode, cache freshness, and statusLine preview")

    p_demo = sub.add_parser("demo", help="Seed an offline multi-job + 4-shot storyboard demo snapshot")
    p_demo.add_argument("--mode", default=None, choices=model.VALID_MODES)

    p_modui = sub.add_parser("modui", help="Emit validated Sema 1.0.174 MOD_UI JSON trees")
    p_modui.add_argument("--surface", default="both", choices=("terminal", "desktop", "both"))

    p_desk = sub.add_parser("desktop", help="Start local 127.0.0.1 companion floating HUD")
    p_desk.add_argument("--port", type=int, default=companion.DEFAULT_PORT)
    p_desk.add_argument("--open", action="store_true", help="Open browser / app window automatically")
    p_desk.add_argument("--demo", action="store_true", help="Seed demo snapshot before serving")

    p_inst = sub.add_parser("install", help="Configure CC / Sema statusLine (dry-run unless --apply)")
    p_inst.add_argument("--client", default="both", choices=("claude", "sema", "both"))
    p_inst.add_argument("--apply", action="store_true", help="Actually write settings.json (with .bak backup)")

    p_uninst = sub.add_parser("uninstall", help="Remove vagaa-hud-line from CC / Sema settings.json")
    p_uninst.add_argument("--client", default="both", choices=("claude", "sema", "both"))
    p_uninst.add_argument("--apply", action="store_true")

    p_sync = sub.add_parser("sync", help="Poll media-mcp once or run syncd (reads token from --token-file or stdin)")
    p_sync.add_argument("--url", default=os.environ.get("MEDIA_MCP_URL", ""))
    p_sync.add_argument("--token-file", default="")
    p_sync.add_argument("--once", action="store_true")

    args = parser.parse_args(argv)
    cdir = Path(args.cache_dir).expanduser() if args.cache_dir else model.default_cache_dir()

    if args.cmd in ("off", "mini", "ribbon", "drawer"):
        cfg = model.save_mode(mode=args.cmd, cache_dir=cdir)
        render.write_rendered_artifacts(model.load_snapshot(cdir), cache_dir=cdir, mode_cfg=cfg)
        print(f"[vagaa-hud] 档位已切换为 {cfg['mode']}（自动显隐={'开' if cfg['auto_reveal'] else '关'}，0 LLM token）")
        return 0

    if args.cmd == "auto":
        cfg = model.save_mode(auto_reveal=(args.state == "on"), cache_dir=cdir)
        render.write_rendered_artifacts(model.load_snapshot(cdir), cache_dir=cdir, mode_cfg=cfg)
        print(f"[vagaa-hud] 自动显隐已{'开启' if cfg['auto_reveal'] else '关闭'}（当前档位={cfg['mode']}）")
        return 0

    if args.cmd == "theme":
        cfg = model.save_mode(theme=args.name, cache_dir=cdir)
        print(f"[vagaa-hud] 桌面伴生主题已切换为 {cfg['theme']}")
        return 0

    if args.cmd == "demo":
        if args.mode:
            cfg = model.save_mode(mode=args.mode, cache_dir=cdir)
        else:
            cfg = model.load_mode(cdir)
            if cfg["mode"] == "off":
                cfg = model.save_mode(mode="mini", cache_dir=cdir)
        snap = model.demo_snapshot()
        art = render.write_rendered_artifacts(snap, cache_dir=cdir, mode_cfg=cfg)
        print(f"[vagaa-hud] 已写入离线演示快照（4 任务含 4 镜分镜 + 本地私密 🔒）")
        print(f"  mini   : {art['mini']}")
        print(f"  ribbon : {art['ribbon']}")
        return 0

    if args.cmd == "show" or args.cmd is None:
        cfg = model.load_mode(cdir)
        snap = model.load_snapshot(cdir)
        print(render.render_terminal_drawer(snap, mode_cfg=cfg, color=not getattr(args, "no_color", False)))
        return 0

    if args.cmd == "status":
        cfg = model.load_mode(cdir)
        snap = model.load_snapshot(cdir)
        age = round(time.time() - snap["updated_at"], 1) if snap and snap.get("updated_at") else None
        preview = render.render_statusline(snap, mode=cfg["mode"], auto_reveal=cfg["auto_reveal"], color=True)
        print(json.dumps({"mode_cfg": cfg, "cache_dir": str(cdir), "snapshot_age_s": age, "counts": (snap or {}).get("counts")}, ensure_ascii=False, indent=2))
        if preview:
            print(f"preview: {preview}")
        return 0

    if args.cmd == "modui":
        cfg = model.load_mode(cdir)
        snap = model.load_snapshot(cdir)
        if args.surface == "both":
            out = {
                "terminal": render.render_modui_bundle(snap, surface="terminal", mode=cfg["mode"], auto_reveal=cfg["auto_reveal"]),
                "desktop": render.render_modui_bundle(snap, surface="desktop", mode=cfg["mode"], auto_reveal=cfg["auto_reveal"]),
            }
        else:
            out = render.render_modui_bundle(snap, surface=args.surface, mode=cfg["mode"], auto_reveal=cfg["auto_reveal"])
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "desktop":
        if args.demo:
            cfg = model.load_mode(cdir)
            if cfg["mode"] == "off":
                cfg = model.save_mode(mode="drawer", cache_dir=cdir)
            render.write_rendered_artifacts(model.demo_snapshot(), cache_dir=cdir, mode_cfg=cfg)
        if args.open:
            _open_browser_app(f"http://127.0.0.1:{args.port}/")
        return companion.serve_forever(cache_dir=cdir, port=args.port)

    if args.cmd == "install":
        clients = ["claude", "sema"] if args.client == "both" else [args.client]
        rep = install_statusline(clients=clients, apply=args.apply)
        print(json.dumps({"dry_run": not args.apply, "results": rep}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "uninstall":
        clients = ["claude", "sema"] if args.client == "both" else [args.client]
        rep = uninstall_statusline(clients=clients, apply=args.apply)
        print(json.dumps({"dry_run": not args.apply, "results": rep}, ensure_ascii=False, indent=2))
        return 0

    if args.cmd == "sync":
        url = args.url.strip()
        token = ""
        if args.token_file:
            raw_tok = model.read_regular_file(Path(args.token_file).expanduser(), max_bytes=4096)
            token = (raw_tok or "").strip()
        elif not sys.stdin.isatty():
            token = sys.stdin.read(4096).strip()
        if not url or not token:
            print("[vagaa-hud] 需要 --url 与 --token-file（或经 stdin 传入令牌）", file=sys.stderr)
            return 2
        return syncd.run_syncd(url=url, token=token, cache_dir=cdir, once=args.once)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
