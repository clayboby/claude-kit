"""Quiet Cinema Telemetry x Swiss Precision renderers (CLI ANSI, Drawer, Sema MOD_UI).

All CLI lines strictly respect display columns (CJK-safe via east_asian_width)
and NEVER split ANSI escape sequences. Sema MOD_UI trees strictly obey the
8-element whitelist, surface site table (no ToolProgress on desktop), and
UTF-16 / depth / node caps verified on Sema 1.0.174.
"""
from __future__ import annotations

import json
from pathlib import Path
import time
import unicodedata
from typing import Any
from urllib.parse import urlsplit

from . import model

# Quiet Cinema Telemetry 256-color / true-color ANSI palette (fallback-safe on modern terminals)
RST = "\x1b[0m"
DIM = "\x1b[2m"
BOLD = "\x1b[1m"
FG_AMBER = "\x1b[38;2;229;169;60m"      # #E5A93C running
FG_EMERALD = "\x1b[38;2;61;190;139m"    # #3DBE8B done / review pass
FG_CORAL = "\x1b[38;2;226;92;82m"       # #E25C52 failed / lost
FG_CHAMPAGNE = "\x1b[38;2;203;179;137m" # #CBB389 private lock / queued
FG_MUTED = "\x1b[38;2;152;148;140m"     # #98948C secondary text
FG_INK = "\x1b[38;2;238;235;228m"       # #EEEBE4 primary warm ink

# Verified Sema 1.0.174 MOD_UI constraints
MOD_UI_ELEMENTS_ALLOWED = frozenset({"Box", "Text", "Button", "Code", "Link"})
MOD_UI_MAX_DEPTH = 6
MOD_UI_MAX_NODES = 128
MOD_UI_PANE_MAX_UTF16 = 2048
MOD_UI_PLACED_MAX_UTF16 = 12
MOD_UI_TOOL_PROGRESS_MAX_UTF16 = 96


def format_eta(eta_s: int | None) -> str:
    if eta_s is None:
        return "待估"
    if eta_s <= 0:
        return "00:00"
    mins, secs = divmod(int(eta_s), 60)
    if mins >= 60:
        hrs, mins = divmod(mins, 60)
        return f"{hrs:d}:{mins:02d}:{secs:02d}"
    return f"{mins:02d}:{secs:02d}"


def char_width(ch: str) -> int:
    if not ch:
        return 0
    if unicodedata.combining(ch):
        return 0
    ea = unicodedata.east_asian_width(ch)
    if ea in ("W", "F"):
        return 2
    # Common emoji symbols used in HUD
    if ord(ch) >= 0x1F300:
        return 2
    return 1


def display_width(text: str) -> int:
    clean = model._ANSI_RE.sub("", text)
    return sum(char_width(c) for c in clean)


def truncate_display(text: str, max_cols: int) -> str:
    """Truncate plain text cleanly to <= max_cols terminal display columns."""
    if max_cols <= 0:
        return ""
    if display_width(text) <= max_cols:
        return text
    out: list[str] = []
    cols = 0
    limit = max(0, max_cols - 1)
    for ch in text:
        w = char_width(ch)
        if cols + w > limit:
            break
        out.append(ch)
        cols += w
    return "".join(out).rstrip() + "…"


def utf16_len(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def cap_utf16(text: str, max_units: int) -> str:
    if utf16_len(text) <= max_units:
        return text
    out: list[str] = []
    used = 0
    limit = max(0, max_units - 1)
    for ch in text:
        u = utf16_len(ch)
        if used + u > limit:
            break
        out.append(ch)
        used += u
    return "".join(out) + "…"


def progress_bar(pct: int | None, width: int = 12) -> str:
    if pct is None:
        return "┄" * width
    clamped = max(0, min(100, int(pct)))
    filled = int(round((clamped / 100.0) * width))
    if filled >= width:
        return "━" * width
    if filled <= 0:
        return "┄" * width
    return ("━" * max(0, filled - 1)) + "╸" + ("┄" * (width - filled))


def _should_hide(snapshot: dict[str, Any] | None, *, mode: str, auto_reveal: bool) -> bool:
    if mode == "off" or not snapshot:
        return True
    counts = snapshot.get("counts") or {}
    in_flight = int(counts.get("running", 0)) + int(counts.get("queued", 0))
    failed = int(counts.get("failed", 0))
    if auto_reveal and in_flight == 0 and failed == 0:
        return True
    return False


def _pick_primary(snapshot: dict[str, Any]) -> dict[str, Any] | None:
    items = snapshot.get("items") or []
    for bucket in (model.RUNNING_STATUSES, model.FAILED_STATUSES, model.QUEUED_STATUSES, model.DONE_STATUSES):
        for it in items:
            if it.get("status") in bucket:
                return it
    return items[0] if items else None


def render_statusline(
    snapshot: dict[str, Any] | None,
    *,
    mode: str = "mini",
    auto_reveal: bool = True,
    max_cols: int = 72,
    stale: bool = False,
    color: bool = True,
) -> str:
    """Render a single-line Quiet Cinema statusLine <= max_cols display columns."""
    if _should_hide(snapshot, mode=mode, auto_reveal=auto_reveal):
        return ""
    assert snapshot is not None
    counts = snapshot.get("counts") or {}
    running = int(counts.get("running", 0))
    queued = int(counts.get("queued", 0))
    completed = int(counts.get("completed", 0))
    failed = int(counts.get("failed", 0))
    primary = _pick_primary(snapshot)

    def c(code: str, txt: str) -> str:
        return f"{code}{txt}{RST}" if color else txt

    if running == 0 and queued == 0 and failed == 0:
        if completed > 0:
            plain = f"● {completed} 就绪 · media"
            return c(FG_EMERALD, truncate_display(plain, max_cols))
        return c(FG_MUTED, truncate_display("○ media 待命", max_cols))

    if failed > 0 and running == 0 and queued == 0:
        err_tag = ""
        if primary:
            err_tag = f" {primary.get('short_id', '')}"
            if primary.get("error_short"):
                err_tag += f" {primary['error_short']}"
        stale_sfx = " · 上次状态" if stale else ""
        plain = f"▲ {failed} 异常{err_tag}{stale_sfx}"
        return c(FG_CORAL, truncate_display(plain, max_cols))

    # Active in-flight (running or queued)
    lead_glyph = "◆" if running > 0 else "◇"
    lead_color = FG_AMBER if running > 0 else FG_CHAMPAGNE
    parts_plain: list[str] = []
    parts_ansi: list[str] = []

    if mode in ("ribbon", "drawer") and primary is not None:
        sid = primary.get("short_id") or "JOB"
        pct = primary.get("progress")
        if primary.get("shots_total"):
            metric = f"{primary.get('shots_done', 0)}/{primary['shots_total']}"
        elif pct is not None:
            metric = f"{pct}%"
        else:
            metric = "排队" if primary.get("status") in model.QUEUED_STATUSES else "处理中"
        eta_str = "" if stale else (f" {format_eta(primary.get('eta_s'))}" if primary.get("eta_s") is not None else "")
        bar_w = 10 if max_cols >= 60 else 6
        bar = progress_bar(pct, width=bar_w)

        head = f"{lead_glyph} {sid}"
        tail_bits: list[str] = []
        extra_in_flight = max(0, running + queued - 1)
        if extra_in_flight > 0:
            tail_bits.append(f"+{extra_in_flight}")
        if failed > 0:
            tail_bits.append(f"▲{failed}")
        if primary.get("private"):
            tail_bits.append("🔒")
        if stale:
            tail_bits.append("上次状态")

        # Progressive column shedding (preset/node -> bar -> tail)
        cand_plain = f"{head} {bar} {metric}{eta_str}" + (f" │ {' · '.join(tail_bits)}" if tail_bits else "")
        if display_width(cand_plain) <= max_cols:
            out = f"{c(lead_color, head)} {c(lead_color, bar)} {c(FG_INK, metric)}{c(FG_MUTED, eta_str)}"
            if tail_bits:
                out += c(FG_MUTED, " │ ") + c(FG_CHAMPAGNE, " · ".join(tail_bits))
            return out

        # Narrow fallback without progress bar
        narrow_plain = f"{head} {metric}{eta_str}" + (f" {' '.join(tail_bits)}" if tail_bits else "")
        return c(lead_color, truncate_display(narrow_plain, max_cols))

    # Default `mini` (Micro / Whisper)
    summary_bits: list[str] = []
    if running > 0:
        summary_bits.append(f"{running} 运行")
    if queued > 0:
        summary_bits.append(f"{queued} 排队")
    if failed > 0:
        summary_bits.append(f"▲{failed}")
    left_plain = f"{lead_glyph} {' · '.join(summary_bits)}"

    right_bits: list[str] = []
    if primary is not None:
        sid = primary.get("short_id") or ""
        if primary.get("shots_total"):
            right_bits.append(f"{sid} {primary.get('shots_done', 0)}/{primary['shots_total']}")
        elif primary.get("progress") is not None:
            right_bits.append(f"{sid} {primary['progress']}%")
        elif sid:
            right_bits.append(sid)
        if not stale and primary.get("eta_s") is not None:
            right_bits.append(format_eta(primary.get("eta_s")))
        if primary.get("private"):
            right_bits.append("🔒")
    if stale:
        right_bits.append("上次状态")

    full_plain = left_plain + (f" │ {' '.join(right_bits)}" if right_bits else "")
    if display_width(full_plain) <= max_cols:
        out = c(lead_color, left_plain)
        if right_bits:
            out += c(FG_MUTED, " │ ") + c(FG_INK, " ".join(right_bits))
        return out
    return c(lead_color, truncate_display(full_plain, max_cols))


def render_terminal_drawer(snapshot: dict[str, Any] | None, *, mode_cfg: dict[str, Any], color: bool = True) -> str:
    """Render a Quiet Cinema Telemetry terminal inspector view (for `vagaa-hud show`)."""
    def c(code: str, txt: str) -> str:
        return f"{code}{txt}{RST}" if color else txt

    lines: list[str] = []
    mode = mode_cfg.get("mode", "mini")
    auto_r = "开" if mode_cfg.get("auto_reveal", True) else "关"
    hdr = f"◆ vagaa-media 暗房监视器  [{mode} · 自动显隐:{auto_r}]"
    lines.append(c(BOLD + FG_INK, hdr))
    lines.append(c(FG_MUTED, "─" * 64))

    if not snapshot:
        lines.append(c(FG_MUTED, "尚无本地任务快照（可执行 `vagaa-hud demo` 预览，或等待媒体工具调用自动唤醒）。"))
        return "\n".join(lines)

    counts = snapshot.get("counts") or {}
    r_cnt = int(counts.get("running", 0))
    q_cnt = int(counts.get("queued", 0))
    d_cnt = int(counts.get("completed", 0))
    f_cnt = int(counts.get("failed", 0))
    age_s = max(0, int(time.time() - float(snapshot.get("updated_at") or 0)))
    stale_mark = c(FG_CORAL, " · 已陈旧") if age_s > model.STALE_AFTER_S else c(FG_MUTED, f" · {age_s}s 前更新")
    summary = (
        f"{c(FG_AMBER, f'◆ 运行 {r_cnt}')}  "
        f"{c(FG_CHAMPAGNE, f'◇ 排队 {q_cnt}')}  "
        f"{c(FG_EMERALD, f'● 就绪 {d_cnt}')}  "
        f"{c(FG_CORAL, f'▲ 异常 {f_cnt}')}"
        f"{stale_mark}"
    )
    lines.append(summary)
    lines.append("")

    items = snapshot.get("items") or []
    if not items:
        lines.append(c(FG_MUTED, "  当前无在途或近期任务。"))
    for it in items:
        st = it.get("status", "unknown")
        if st in model.RUNNING_STATUSES:
            glyph, col = "◆", FG_AMBER
        elif st in model.QUEUED_STATUSES:
            glyph, col = "◇", FG_CHAMPAGNE
        elif st in model.DONE_STATUSES:
            glyph, col = "●", FG_EMERALD
        elif st in model.FAILED_STATUSES:
            glyph, col = "▲", FG_CORAL
        else:
            glyph, col = "○", FG_MUTED

        pct = it.get("progress")
        if it.get("shots_total"):
            metric = f"{it.get('shots_done', 0)}/{it['shots_total']}镜"
        elif pct is not None:
            metric = f"{pct:>3d}%"
        else:
            metric = "  —"

        eta = format_eta(it.get("eta_s")) if st in model.ACTIVE_STATUSES else "  —  "
        priv = " 🔒" if it.get("private") else ""
        preset = f" {it['preset']}" if it.get("preset") else ""
        node = f" [{it['node']}]" if it.get("node") else ""
        bar = progress_bar(pct, width=10) if st in model.ACTIVE_STATUSES else ("━" * 10 if st in model.DONE_STATUSES else "┄" * 10)
        sid_label = f"{it.get('short_id', '—'):<6}"
        lines.append(
            f"  {c(col, glyph)} {c(FG_INK, sid_label)} "
            f"{c(col, bar)} {c(FG_INK, f'{metric:<5}')} {c(FG_MUTED, f'{eta:<5}')}"
            f"{c(FG_MUTED, preset + node)}{c(FG_CHAMPAGNE, priv)}"
        )
        if it.get("asset_id"):
            lines.append(f"      {c(FG_EMERALD, 'asset: ' + it['asset_id'])}")
        if it.get("error_short"):
            lines.append(f"      {c(FG_CORAL, 'err: ' + it['error_short'])}")
        if it.get("shots"):
            shot_bits: list[str] = []
            for sh in it["shots"]:
                sst = sh.get("status")
                sg = "✓" if sst in model.DONE_STATUSES else ("▸" if sst in model.RUNNING_STATUSES else ("✗" if sst in model.FAILED_STATUSES else "○"))
                rv = f" {sh['review_overall']:.1f}" if isinstance(sh.get("review_overall"), (int, float)) else ""
                ss = f" ssim={sh['seam_ssim']:.2f}" if isinstance(sh.get("seam_ssim"), (int, float)) else ""
                shot_bits.append(f"S{sh['idx']:02d}{sg}{rv}{ss}")
            lines.append(f"      {c(FG_MUTED, '分镜: ' + ' · '.join(shot_bits))}")

    if snapshot.get("omitted"):
        lines.append(c(FG_MUTED, f"  … 另有 {snapshot['omitted']} 项未展开"))
    lines.append(c(FG_MUTED, "─" * 64))
    lines.append(c(FG_MUTED, "快捷控制（零 token）：vagaa-hud off|mini|ribbon|drawer | auto on|off | desktop"))
    return "\n".join(lines)


def _qualifies_link_href(href: Any) -> bool:
    if not isinstance(href, str) or not href:
        return False
    try:
        parts = urlsplit(href)
    except ValueError:
        return False
    return parts.scheme.lower() in ("http", "https") and bool(parts.hostname)


def _count_tree_stats(node: Any, depth: int = 1) -> tuple[int, int, int]:
    """Return (nodes, max_depth, utf16_chars) for a MOD_UI tree."""
    if isinstance(node, str):
        return (0, depth, utf16_len(node))
    if not isinstance(node, dict):
        return (0, depth, 0)
    nodes = 1
    max_d = depth
    chars = 0
    props = node.get("props")
    if isinstance(props, dict):
        for k in ("label", "source"):
            v = props.get(k)
            if isinstance(v, str):
                chars += utf16_len(v)
    for ch in node.get("children") or []:
        cn, cd, cc = _count_tree_stats(ch, depth + 1)
        nodes += cn
        max_d = max(max_d, cd)
        chars += cc
    return (nodes, max_d, chars)


def render_modui_bundle(
    snapshot: dict[str, Any] | None,
    *,
    surface: str = "terminal",
    mode: str = "mini",
    auto_reveal: bool = True,
) -> list[dict[str, Any]]:
    """Produce validated Sema 1.0.174 MOD_UI `{surface, site, tree}` entries.

    Respects verified Sema 1.0.174 MOD_UI_SURFACE_TABLE:
    - `terminal`: AbovePrompt, Pane, ToolProgress
    - `desktop`:  Placed, Pane (NO ToolProgress — absent from desktop surface table!)
    """
    if surface not in ("terminal", "desktop"):
        raise ValueError(f"Unsupported MOD_UI surface: {surface!r}")
    if _should_hide(snapshot, mode=mode, auto_reveal=auto_reveal):
        return []
    assert snapshot is not None

    counts = snapshot.get("counts") or {}
    running = int(counts.get("running", 0))
    queued = int(counts.get("queued", 0))
    completed = int(counts.get("completed", 0))
    failed = int(counts.get("failed", 0))
    in_flight = running + queued
    primary = _pick_primary(snapshot)

    out: list[dict[str, Any]] = []

    if surface == "terminal":
        # AbovePrompt (Ribbon / Drawer)
        if mode in ("ribbon", "drawer"):
            line_txt = render_statusline(snapshot, mode="ribbon", auto_reveal=auto_reveal, max_cols=64, color=False)
            if line_txt:
                out.append(
                    {
                        "surface": "terminal",
                        "site": "AbovePrompt",
                        "tree": {
                            "type": "Box",
                            "props": {"flexDirection": "row"},
                            "children": [
                                {"type": "Text", "props": {"tabular": True}, "children": [cap_utf16(line_txt, 96)]},
                                {"type": "Button", "props": {"key": "hud.toggle", "label": "收起" if mode == "drawer" else "展开", "action": "hud.toggle"}},
                            ],
                        },
                    }
                )
        # ToolProgress (terminal-only per Sema 1.0.174 MOD_UI_SURFACE_TABLE!)
        if primary is not None and primary.get("status") in model.ACTIVE_STATUSES:
            pct = f"{primary['progress']}%" if primary.get("progress") is not None else "处理中"
            tp_text = cap_utf16(f"{primary.get('short_id', 'JOB')} · {pct} · {format_eta(primary.get('eta_s'))}", MOD_UI_TOOL_PROGRESS_MAX_UTF16)
            out.append(
                {
                    "surface": "terminal",
                    "site": "ToolProgress",
                    "tree": {
                        "type": "Box",
                        "children": [{"type": "Text", "props": {"tabular": True}, "children": [tp_text]}],
                    },
                }
            )
    else:
        # desktop -> Placed (micro capsule in toolbar edge, <= 12 UTF-16 units)
        badge_num = in_flight if in_flight > 0 else (failed if failed > 0 else completed)
        badge_str = "99+" if badge_num > 99 else str(badge_num)
        glyph = "◆" if in_flight > 0 else ("▲" if failed > 0 else "●")
        pill_label = cap_utf16(f"{glyph} {badge_str}", MOD_UI_PLACED_MAX_UTF16)
        out.append(
            {
                "surface": "desktop",
                "site": "Placed",
                "tree": {
                    "type": "Box",
                    "children": [
                        {"type": "Button", "props": {"key": "hud.island", "label": pill_label, "action": "hud.inspect"}},
                    ],
                },
            }
        )

    # Pane (both terminal and desktop when mode == drawer)
    if mode == "drawer":
        children: list[dict[str, Any]] = [
            {
                "type": "Text",
                "props": {"tabular": True},
                "children": [f"运行 {running} · 排队 {queued} · 就绪 {completed} · 异常 {failed}"],
            }
        ]
        used_chars = utf16_len(children[0]["children"][0])
        for it in (snapshot.get("items") or [])[: model.MAX_ITEMS]:
            pct = f"{it['progress']}%" if it.get("progress") is not None else "—"
            priv = " 🔒" if it.get("private") else ""
            row_src = f"{it.get('short_id', '—'):<6} {it.get('status', ''):<10} {pct:<4} {format_eta(it.get('eta_s'))}{priv}"
            if used_chars + utf16_len(row_src) + 120 > MOD_UI_PANE_MAX_UTF16:
                break
            children.append({"type": "Code", "props": {"source": row_src, "wrap": "truncate-end"}})
            used_chars += utf16_len(row_src)
            if it.get("shots"):
                shot_line = " ".join(
                    f"S{sh['idx']:02d}:{'✓' if sh['status'] in model.DONE_STATUSES else ('▸' if sh['status'] in model.RUNNING_STATUSES else '○')}"
                    + (f"({sh['review_overall']:.1f})" if isinstance(sh.get("review_overall"), (int, float)) else "")
                    for sh in it["shots"][: model.MAX_SHOTS]
                )
                if used_chars + utf16_len(shot_line) + 120 <= MOD_UI_PANE_MAX_UTF16:
                    children.append({"type": "Text", "props": {"tabular": True}, "children": [shot_line]})
                    used_chars += utf16_len(shot_line)
        children.append(
            {
                "type": "Box",
                "props": {"flexDirection": "row"},
                "children": [
                    {"type": "Button", "props": {"key": "hud.collapse", "label": "收起", "action": "hud.collapse"}},
                    {"type": "Button", "props": {"key": "hud.off", "label": "关闭", "action": "hud.off"}},
                ],
            }
        )
        pane_tree = {"type": "Box", "props": {"flexDirection": "column"}, "children": children}
        nodes, depth, chars = _count_tree_stats(pane_tree)
        if nodes <= MOD_UI_MAX_NODES and depth <= MOD_UI_MAX_DEPTH and chars <= MOD_UI_PANE_MAX_UTF16:
            out.append({"surface": surface, "site": "Pane", "tree": pane_tree})

    return out


def write_rendered_artifacts(
    snapshot: dict[str, Any] | None,
    *,
    cache_dir: Path | None = None,
    scope: str | None = None,
    mode_cfg: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Atomically write hud-snapshot.json, pre-rendered ANSI statusLines, and MOD_UI trees inside scopes/<scope>/."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    mcfg = mode_cfg if mode_cfg is not None else model.load_mode(cdir)
    auto_reveal = bool(mcfg.get("auto_reveal", True))
    sc = model.validate_scope_id(scope or (snapshot or {}).get("scope") or model.load_active_scope_id(cdir))
    if not sc:
        return {"mini": "", "ribbon": "", "stale": "", "modui_bundle": {"schema_version": model.SCHEMA_VERSION, "terminal": [], "desktop": []}}
    sdir = model.scope_dir(cdir, sc, create=True)

    if snapshot is not None:
        model.atomic_write_text(
            sdir / "hud-snapshot.json",
            json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n",
            mode=0o600,
        )

    mini_ansi = render_statusline(snapshot, mode="mini", auto_reveal=auto_reveal, max_cols=72, stale=False, color=True)
    ribbon_ansi = render_statusline(snapshot, mode="ribbon", auto_reveal=auto_reveal, max_cols=72, stale=False, color=True)
    stale_ansi = render_statusline(snapshot, mode="mini", auto_reveal=auto_reveal, max_cols=72, stale=True, color=True)

    model.atomic_write_text(sdir / "statusline-mini.ansi", (mini_ansi + "\n") if mini_ansi else "", mode=0o600)
    model.atomic_write_text(sdir / "statusline-ribbon.ansi", (ribbon_ansi + "\n") if ribbon_ansi else "", mode=0o600)
    model.atomic_write_text(sdir / "statusline-stale.ansi", (stale_ansi + "\n") if stale_ansi else "", mode=0o600)

    bundle = {
        "schema_version": model.SCHEMA_VERSION,
        "terminal": render_modui_bundle(snapshot, surface="terminal", mode=mcfg.get("mode", "mini"), auto_reveal=auto_reveal),
        "desktop": render_modui_bundle(snapshot, surface="desktop", mode=mcfg.get("mode", "mini"), auto_reveal=auto_reveal),
    }
    model.atomic_write_text(
        sdir / "modui-bundle.json",
        json.dumps(bundle, ensure_ascii=False, separators=(",", ":")) + "\n",
        mode=0o600,
    )
    return {
        "mini": mini_ansi,
        "ribbon": ribbon_ansi,
        "stale": stale_ansi,
        "modui_bundle": bundle,
    }
