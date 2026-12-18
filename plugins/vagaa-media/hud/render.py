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


def _service_label(item: dict[str, Any] | None) -> str:
    if not isinstance(item, dict):
        return ""
    preset = str(item.get("preset") or "").lower()
    svc = str(item.get("service") or "").lower()
    if "upscale" in preset:
        return "超分"
    if "edit" in preset:
        return "改图"
    mapping = {
        "image": "生图",
        "video": "视频",
        "music": "音乐",
        "storyboard": "分镜",
        "director": "导演",
        "workflow": "改图" if "edit" in preset else "流程",
        "tts": "配音",
        "asset": "素材",
    }
    return mapping.get(svc, "")


def _health_label(health: str) -> tuple[str, str]:
    """Return (text, ansi_color) for non-ready gateway/credential health states."""
    if health == model.HEALTH_NO_CREDENTIALS:
        return ("◌ media 未配凭据", FG_CHAMPAGNE)
    if health == model.HEALTH_AUTH_FAILED:
        return ("✖ media 鉴权失败", FG_CORAL)
    if health == model.HEALTH_FORBIDDEN:
        return ("✖ media 权限不足", FG_CORAL)
    if health == model.HEALTH_OFFLINE:
        return ("◌ media 网关离线", FG_CORAL)
    if health == model.HEALTH_WAITING:
        return ("○ media 就绪 · 等待连接", FG_MUTED)
    return ("○ media 就绪", FG_MUTED)


def _snapshot_health(snapshot: dict[str, Any] | None) -> str:
    if not isinstance(snapshot, dict):
        return model.HEALTH_READY
    h = snapshot.get("health")
    if isinstance(h, str) and h in model.VALID_HEALTH_STATES:
        return h
    if snapshot.get("gateway_ok") is False:
        return model.HEALTH_OFFLINE
    return model.HEALTH_READY


def _fresh_receipt(snapshot: dict[str, Any] | None, *, now: float | None = None) -> dict[str, Any] | None:
    if not isinstance(snapshot, dict):
        return None
    r = snapshot.get("upload_receipt") or snapshot.get("receipt")
    if not isinstance(r, dict) or not r.get("asset_id"):
        return None
    ref_ts = float(snapshot.get("updated_at") or time.time()) if now is None else float(now)
    r_ts = float(r.get("updated_at") or ref_ts)
    if ref_ts - r_ts <= model.UPLOAD_RECEIPT_TTL_S:
        return r
    return None


def _should_hide(snapshot: dict[str, Any] | None, *, mode: str, auto_reveal: bool) -> bool:
    if mode == "off":
        return True
    if not snapshot:
        return bool(auto_reveal)
    health = _snapshot_health(snapshot)
    if health not in (model.HEALTH_READY, model.HEALTH_WAITING):
        return False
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


def render_idle_statusline(
    snapshot: dict[str, Any] | None = None,
    *,
    health: str | None = None,
    max_cols: int = 72,
    color: bool = True,
) -> str:
    """Render persistent non-expiring idle/health capsule (never disappears on 60s silence)."""
    eff_health = health if (health in model.VALID_HEALTH_STATES) else _snapshot_health(snapshot)
    txt, col = _health_label(eff_health)
    if eff_health == model.HEALTH_READY:
        completed = int((snapshot.get("counts") or {}).get("completed", 0)) if isinstance(snapshot, dict) else 0
        if completed > 0:
            wide = f"○ media 就绪 · {completed}完成 · /vagaa-media:hud"
            mid = f"○ media 就绪 · {completed}完成"
            if display_width(wide) <= max_cols:
                txt = wide
            elif display_width(mid) <= max_cols:
                txt = mid
            else:
                txt = "○ media 就绪"
        else:
            wide = "○ media 就绪 · /vagaa-media:hud"
            txt = wide if display_width(wide) <= max_cols else "○ media 就绪"
    plain = truncate_display(txt, max_cols)
    return f"{col}{plain}{RST}" if color else plain


def render_statusline(
    snapshot: dict[str, Any] | None,
    *,
    mode: str = model.DEFAULT_MODE,
    auto_reveal: bool = model.DEFAULT_AUTO_REVEAL,
    max_cols: int = 72,
    stale: bool = False,
    color: bool = True,
    now: float | None = None,
) -> str:
    """Render a single-line Quiet Cinema statusLine <= max_cols display columns."""
    if _should_hide(snapshot, mode=mode, auto_reveal=auto_reveal):
        return ""

    def c(code: str, txt: str) -> str:
        return f"{code}{txt}{RST}" if color else txt

    if snapshot is None:
        return render_idle_statusline(None, health=model.HEALTH_READY, max_cols=max_cols, color=color)

    counts = snapshot.get("counts") or {}
    running = int(counts.get("running", 0))
    queued = int(counts.get("queued", 0))
    completed = int(counts.get("completed", 0))
    failed = int(counts.get("failed", 0))
    primary = _pick_primary(snapshot)
    health = _snapshot_health(snapshot)
    ref_ts = float(snapshot.get("updated_at") or time.time()) if now is None else float(now)

    # M5: Health errors (no_credentials / auth_failed / forbidden / offline) take strict priority
    # over any lingering stale running/queued rows — clearly mark old snapshot & hide stale ETA!
    if health in model.HEALTH_ERROR_STATES:
        htxt, hcol = _health_label(health)
        if running > 0 or queued > 0:
            htxt = f"{htxt} · 旧快照({running + queued})"
        return c(hcol, truncate_display(htxt, max_cols))

    # Explicit non-ready health state (e.g. waiting) when no active jobs
    if running == 0 and queued == 0 and failed == 0 and health != model.HEALTH_READY:
        return render_idle_statusline(snapshot, health=health, max_cols=max_cols, color=color)

    # Idle / Sticky completion / Short-lived upload receipt
    if running == 0 and queued == 0 and failed == 0:
        receipt = _fresh_receipt(snapshot, now=ref_ts)
        primary_done_ts = (
            float(primary.get("updated_at") or primary.get("observed_at") or 0.0)
            if (primary and primary.get("status") in model.DONE_STATUSES)
            else 0.0
        )
        primary_done_fresh = bool(
            primary
            and primary.get("status") in model.DONE_STATUSES
            and primary_done_ts > 0.0
            and (ref_ts - primary_done_ts) <= model.COMPLETED_STICKY_S
        )
        # Prefer upload receipt if newer than latest completed job (or no completed job)
        if receipt is not None and (not primary_done_fresh or float(receipt.get("updated_at") or 0.0) >= primary_done_ts):
            priv = " 🔒" if receipt.get("private") else ""
            dim_s = f" ({receipt['width']}×{receipt['height']})" if (receipt.get("width") and receipt.get("height")) else ""
            plain = f"● 已上传 → {receipt['asset_id']}{dim_s}{priv}"
            if display_width(plain) > max_cols:
                plain = f"● 已上传 → {receipt['asset_id']}{priv}"
            return c(FG_EMERALD, truncate_display(plain, max_cols))

        if completed > 0:
            if mode == "mini":
                if primary_done_fresh and primary and primary.get("asset_id"):
                    plain = f"● {completed} 就绪 · {primary['asset_id']}"
                else:
                    wide_mini = f"● {completed} 就绪 · /vagaa-media:hud"
                    plain = wide_mini if display_width(wide_mini) <= max_cols else f"● {completed} 就绪 · media"
                return c(FG_EMERALD, truncate_display(plain, max_cols))
            if primary_done_fresh and primary is not None:
                lbl = _service_label(primary) or "任务"
                sid = primary.get("short_id") or ""
                aid = primary.get("asset_id") or ""
                if aid:
                    plain = f"● {lbl}完成 {sid} → {aid}"
                else:
                    plain = f"● {lbl}完成 {sid} · {completed} 就绪"
                return c(FG_EMERALD, truncate_display(plain, max_cols))
            wide_done = f"○ media 就绪 · {completed}完成 · /vagaa-media:hud"
            mid_done = f"○ media 就绪 · {completed}完成"
            if display_width(wide_done) <= max_cols:
                plain = wide_done
            elif display_width(mid_done) <= max_cols:
                plain = mid_done
            else:
                plain = truncate_display("○ media 就绪", max_cols)
            return c(FG_MUTED, plain)
        wide_idle = "○ media 就绪 · /vagaa-media:hud"
        plain_idle = wide_idle if display_width(wide_idle) <= max_cols else truncate_display("○ media 就绪", max_cols)
        return c(FG_MUTED, plain_idle)

    if failed > 0 and running == 0 and queued == 0:
        err_tag = ""
        if primary:
            lbl = _service_label(primary)
            err_tag = f" {lbl}" if lbl else ""
            if primary.get("short_id"):
                err_tag += f" {primary['short_id']}"
            if primary.get("error_short"):
                err_tag += f" · {primary['error_short']}"
        stale_sfx = " · 上次状态" if stale else ""
        plain = f"✖ {failed} 异常{err_tag}{stale_sfx}"
        return c(FG_CORAL, truncate_display(plain, max_cols))

    # Active in-flight (running or queued)
    lead_glyph = "◐" if running > 0 else "◇"
    lead_color = FG_AMBER if running > 0 else FG_CHAMPAGNE

    if mode in ("ribbon", "drawer") and primary is not None:
        sid = primary.get("short_id") or "JOB"
        lbl = _service_label(primary)
        pct = primary.get("progress")
        if primary.get("shots_total"):
            metric = f"{primary.get('shots_done', 0)}/{primary['shots_total']}"
        elif pct is not None:
            metric = f"{pct}%"
        else:
            metric = "排队" if primary.get("status") in model.QUEUED_STATUSES else "处理中"
        eta_str = "" if stale else (f" {format_eta(primary.get('eta_s'))}" if primary.get("eta_s") is not None else "")
        bar_w = 8 if max_cols >= 62 else 6
        bar = progress_bar(pct, width=bar_w)

        head = f"{lead_glyph} {lbl} {sid}" if lbl else f"{lead_glyph} {sid}"
        tail_bits: list[str] = []
        extra_in_flight = max(0, running + queued - 1)
        if extra_in_flight > 0:
            tail_bits.append(f"+{extra_in_flight}")
        if failed > 0:
            tail_bits.append(f"✖{failed}")
        if primary.get("node"):
            tail_bits.append(str(primary["node"]))
        if primary.get("private"):
            tail_bits.append("🔒")
        if stale:
            tail_bits.append("上次状态")

        # Progressive column shedding (with bar + node -> without node -> without bar)
        cand_plain = f"{head} {bar} {metric}{eta_str}" + (f" │ {' · '.join(tail_bits)}" if tail_bits else "")
        if display_width(cand_plain) <= max_cols:
            out = f"{c(lead_color, head)} {c(lead_color, bar)} {c(FG_INK, metric)}{c(FG_MUTED, eta_str)}"
            if tail_bits:
                out += c(FG_MUTED, " │ ") + c(FG_CHAMPAGNE, " · ".join(tail_bits))
            return out

        short_tail = [b for b in tail_bits if b != str(primary.get("node") or "")]
        cand2_plain = f"{head} {bar} {metric}{eta_str}" + (f" │ {' · '.join(short_tail)}" if short_tail else "")
        if display_width(cand2_plain) <= max_cols:
            out = f"{c(lead_color, head)} {c(lead_color, bar)} {c(FG_INK, metric)}{c(FG_MUTED, eta_str)}"
            if short_tail:
                out += c(FG_MUTED, " │ ") + c(FG_CHAMPAGNE, " · ".join(short_tail))
            return out

        # Narrow fallback without progress bar
        narrow_plain = f"{lead_glyph} {sid} {metric}{eta_str}" + (f" {' '.join(short_tail)}" if short_tail else "")
        return c(lead_color, truncate_display(narrow_plain, max_cols))

    # Default `mini` (Micro / Whisper)
    summary_bits: list[str] = []
    if running > 0:
        summary_bits.append(f"{running} 运行")
    if queued > 0:
        summary_bits.append(f"{queued} 排队")
    if failed > 0:
        summary_bits.append(f"✖{failed}")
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
    mode = mode_cfg.get("mode", model.DEFAULT_MODE)
    auto_r = "开" if mode_cfg.get("auto_reveal", model.DEFAULT_AUTO_REVEAL) else "关"
    hdr = f"◆ vagaa-media 暗房监视器  [{mode} · 自动显隐:{auto_r}]"
    lines.append(c(BOLD + FG_INK, hdr))
    lines.append(c(FG_MUTED, "─" * 64))

    if not snapshot:
        lines.append(c(FG_MUTED, "○ media 就绪 — 尚无本地任务快照（可运行 /vagaa-media:hud web 开网页，或 `vagaa-hud demo` 预览）。"))
        lines.append(c(FG_MUTED, "─" * 64))
        lines.append(c(FG_MUTED, "/vagaa-media:hud web（开网页）· /vagaa-media:hud off|mini|ribbon"))
        return "\n".join(lines)

    health = _snapshot_health(snapshot)
    health_err = health in model.HEALTH_ERROR_STATES
    if health != model.HEALTH_READY:
        htxt, hcol = _health_label(health)
        extra_note = "（以下为旧快照）" if health_err and (snapshot.get("items") or []) else ""
        lines.append(c(hcol, f"  状态：{htxt}{extra_note}"))
    receipt = _fresh_receipt(snapshot, now=time.time())
    if receipt is not None:
        r_dim = f" {receipt['width']}×{receipt['height']}" if (receipt.get("width") and receipt.get("height")) else ""
        r_priv = " 🔒" if receipt.get("private") else ""
        r_name = f" ({receipt['filename']})" if receipt.get("filename") else ""
        lines.append(c(FG_EMERALD, f"  ● 最近上传：{receipt['asset_id']}{r_dim}{r_name}{r_priv}"))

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

        eta = ("旧快照" if health_err else format_eta(it.get("eta_s"))) if st in model.ACTIVE_STATUSES else "  —  "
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
    lines.append(c(FG_MUTED, "/vagaa-media:hud web（开网页）· /vagaa-media:hud off|mini|ribbon"))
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
    mode: str = model.DEFAULT_MODE,
    auto_reveal: bool = model.DEFAULT_AUTO_REVEAL,
) -> list[dict[str, Any]]:
    """Produce validated Sema 1.0.174 MOD_UI `{surface, site, tree}` entries.

    Respects verified Sema 1.0.174 MOD_UI_SURFACE_TABLE:
    - `terminal`: AbovePrompt, Pane, ToolProgress
    - `desktop`:  Placed, Pane (NO ToolProgress — absent from desktop surface table!)
    """
    if surface not in ("terminal", "desktop"):
        raise ValueError(f"Unsupported MOD_UI surface: {surface!r}")
    if _should_hide(snapshot, mode=mode, auto_reveal=auto_reveal) or snapshot is None:
        return []

    counts = snapshot.get("counts") or {}
    running = int(counts.get("running", 0))
    queued = int(counts.get("queued", 0))
    completed = int(counts.get("completed", 0))
    failed = int(counts.get("failed", 0))
    in_flight = running + queued
    primary = _pick_primary(snapshot)
    health = _snapshot_health(snapshot)
    health_err = health in model.HEALTH_ERROR_STATES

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
        # Suppress stale active progress/ETA when gateway health is in an error state
        if primary is not None and primary.get("status") in model.ACTIVE_STATUSES and not health_err:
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
        # M5: Health errors take priority over stale active counts!
        if health_err:
            err_badges = {
                model.HEALTH_NO_CREDENTIALS: "◌ 未配凭据",
                model.HEALTH_AUTH_FAILED: "✖ 鉴权失败",
                model.HEALTH_FORBIDDEN: "✖ 权限不足",
                model.HEALTH_OFFLINE: "◌ 离线",
            }
            pill_label = cap_utf16(err_badges.get(health, "✖ 异常"), MOD_UI_PLACED_MAX_UTF16)
        else:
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
        # M5: Under health error, lead with health status and hide stale active counts & ETA!
        if health_err:
            htxt, _ = _health_label(health)
            header_txt = f"{htxt} · 旧快照（就绪 {completed} · 异常 {failed}）"
        else:
            header_txt = f"运行 {running} · 排队 {queued} · 就绪 {completed} · 异常 {failed}"
        children: list[dict[str, Any]] = [
            {
                "type": "Text",
                "props": {"tabular": True},
                "children": [header_txt],
            }
        ]
        used_chars = utf16_len(header_txt)
        for it in (snapshot.get("items") or [])[: model.MAX_ITEMS]:
            pct = f"{it['progress']}%" if it.get("progress") is not None else "—"
            priv = " 🔒" if it.get("private") else ""
            if health_err and it.get("status") in model.ACTIVE_STATUSES:
                row_src = f"{it.get('short_id', '—'):<6} {'旧快照':<8} {pct:<4} —{priv}"
            elif health_err:
                row_src = f"{it.get('short_id', '—'):<6} {it.get('status', ''):<10} {pct:<4} —{priv}"
            else:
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


def _classify_statusline_state(snapshot: dict[str, Any] | None, *, now: float | None = None) -> str:
    if not isinstance(snapshot, dict):
        return "idle"
    health = _snapshot_health(snapshot)
    # M5: Health errors ALWAYS override lingering stale running/queued rows
    if health in model.HEALTH_ERROR_STATES:
        return "error"
    counts = snapshot.get("counts") or {}
    in_flight = int(counts.get("running", 0)) + int(counts.get("queued", 0))
    failed = int(counts.get("failed", 0))
    completed = int(counts.get("completed", 0))
    if in_flight > 0:
        return "active"
    if failed > 0:
        return "failed"
    if health != model.HEALTH_READY:
        return "error"
    ref_ts = float(now) if now is not None else float(snapshot.get("updated_at") or time.time())
    if _fresh_receipt(snapshot, now=ref_ts) is not None:
        return "done"
    if completed > 0:
        primary = _pick_primary(snapshot)
        primary_done_ts = (
            float(primary.get("updated_at") or primary.get("observed_at") or 0.0)
            if (primary and primary.get("status") in model.DONE_STATUSES)
            else 0.0
        )
        if primary_done_ts > 0.0 and (ref_ts - primary_done_ts) <= model.COMPLETED_STICKY_S:
            return "done"
    return "idle"


def _format_statusline_meta(snapshot: dict[str, Any] | None, state_tag: str) -> str:
    """Serialize persisted absolute timestamps for POSIX hot-path reader (zero mtime extension)."""
    if not isinstance(snapshot, dict):
        return (
            f"STATE={state_tag}\n"
            "UPDATED_AT=0\n"
            "LAST_SYNC_AT=0\n"
            "EVENT_AT=0\n"
            "ACTIVE_STALE_AT=0\n"
            "ACTIVE_EXPIRE_AT=0\n"
            "STICKY_EXPIRE_AT=0\n"
        )
    upd = int(snapshot.get("updated_at") or 0)
    last_sync = int(snapshot.get("last_sync_at") or upd)
    evt = int(snapshot.get("event_at") or upd)
    stale_at = int(snapshot.get("active_stale_at") or snapshot.get("stale_at") or (last_sync + int(model.STALE_AFTER_S) if last_sync else 0))
    exp_at = int(snapshot.get("active_expire_at") or snapshot.get("expires_at") or (last_sync + int(model.EXPIRE_AFTER_S) if last_sync else 0))
    sticky_exp = int(snapshot.get("sticky_expire_at") or (evt + int(model.COMPLETED_STICKY_S) if evt else 0))
    return (
        f"STATE={state_tag}\n"
        f"UPDATED_AT={upd}\n"
        f"LAST_SYNC_AT={last_sync}\n"
        f"EVENT_AT={evt}\n"
        f"ACTIVE_STALE_AT={stale_at}\n"
        f"ACTIVE_EXPIRE_AT={exp_at}\n"
        f"STICKY_EXPIRE_AT={sticky_exp}\n"
    )


def write_idle_bootstrap_artifacts(
    cache_dir: Path | None = None,
    *,
    health: str = model.HEALTH_READY,
    scope: str | None = None,
    mode_cfg: dict[str, Any] | None = None,
) -> dict[str, str]:
    """Immediately render and persist initial `statusline-idle.ansi` so HUD is visible within 1s of install."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    mcfg = mode_cfg if mode_cfg is not None else model.load_mode(cdir)
    mode = mcfg.get("mode", model.DEFAULT_MODE)
    auto_reveal = bool(mcfg.get("auto_reveal", model.DEFAULT_AUTO_REVEAL))
    if mode == "off" or (auto_reveal and health in (model.HEALTH_READY, model.HEALTH_WAITING)):
        idle_ansi = ""
    else:
        idle_ansi = render_idle_statusline(None, health=health, max_cols=72, color=True)
    sc = model.validate_scope_id(scope or model.load_active_scope_id(cdir))
    if scope != "demo":
        model.atomic_write_text(cdir / "statusline-idle.ansi", (idle_ansi + "\n") if idle_ansi else "", mode=0o600)
    if sc:
        sdir = model.scope_dir(cdir, sc, create=True)
        model.atomic_write_text(sdir / "statusline-idle.ansi", (idle_ansi + "\n") if idle_ansi else "", mode=0o600)
    return {"idle": idle_ansi}


def write_rendered_artifacts(
    snapshot: dict[str, Any] | None,
    *,
    cache_dir: Path | None = None,
    scope: str | None = None,
    mode_cfg: dict[str, Any] | None = None,
    rerender: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Atomically write hud-snapshot.json, pre-rendered ANSI statusLines, and persisted absolute TTL metadata."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    mcfg = mode_cfg if mode_cfg is not None else model.load_mode(cdir)
    auto_reveal = bool(mcfg.get("auto_reveal", model.DEFAULT_AUTO_REVEAL))
    mode = mcfg.get("mode", model.DEFAULT_MODE)
    sc = model.validate_scope_id(scope or (snapshot or {}).get("scope") or model.load_active_scope_id(cdir))
    if not sc:
        boot = write_idle_bootstrap_artifacts(cdir, mode_cfg=mcfg)
        return {"mini": "", "ribbon": "", "stale": "", "idle": boot["idle"], "modui_bundle": {"schema_version": model.SCHEMA_VERSION, "terminal": [], "desktop": []}}
    sdir = model.scope_dir(cdir, sc, create=True)

    if snapshot is not None and not rerender:
        model.atomic_write_text(
            sdir / "hud-snapshot.json",
            json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")) + "\n",
            mode=0o600,
        )

    eval_now = (
        float(now)
        if now is not None
        else (time.time() if rerender else float((snapshot or {}).get("updated_at") or time.time()))
    )
    mini_ansi = render_statusline(snapshot, mode="mini", auto_reveal=auto_reveal, max_cols=72, stale=False, color=True, now=eval_now)
    ribbon_ansi = render_statusline(snapshot, mode="ribbon", auto_reveal=auto_reveal, max_cols=72, stale=False, color=True, now=eval_now)
    stale_ansi = render_statusline(snapshot, mode="mini", auto_reveal=auto_reveal, max_cols=72, stale=True, color=True, now=eval_now)
    health = _snapshot_health(snapshot)
    if mode == "off" or (auto_reveal and health in (model.HEALTH_READY, model.HEALTH_WAITING)):
        idle_ansi = ""
    else:
        idle_ansi = render_idle_statusline(snapshot, health=health, max_cols=72, color=True)
    state_tag = _classify_statusline_state(snapshot, now=eval_now)

    model.atomic_write_text(sdir / "statusline-mini.ansi", (mini_ansi + "\n") if mini_ansi else "", mode=0o600)
    model.atomic_write_text(sdir / "statusline-ribbon.ansi", (ribbon_ansi + "\n") if ribbon_ansi else "", mode=0o600)
    model.atomic_write_text(sdir / "statusline-stale.ansi", (stale_ansi + "\n") if stale_ansi else "", mode=0o600)
    model.atomic_write_text(sdir / "statusline-idle.ansi", (idle_ansi + "\n") if idle_ansi else "", mode=0o600)
    model.atomic_write_text(sdir / "statusline-state", state_tag + "\n", mode=0o600)
    model.atomic_write_text(sdir / "statusline-meta.env", _format_statusline_meta(snapshot, state_tag), mode=0o600)

    active_sc = model.load_active_scope_id(cdir)
    # M6: Isolated demo scope NEVER overwrites the root statusline-idle.ansi!
    if sc != "demo" and (not active_sc or active_sc == sc):
        model.atomic_write_text(cdir / "statusline-idle.ansi", (idle_ansi + "\n") if idle_ansi else "", mode=0o600)

    bundle = {
        "schema_version": model.SCHEMA_VERSION,
        "terminal": render_modui_bundle(snapshot, surface="terminal", mode=mode, auto_reveal=auto_reveal),
        "desktop": render_modui_bundle(snapshot, surface="desktop", mode=mode, auto_reveal=auto_reveal),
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
        "idle": idle_ansi,
        "state": state_tag,
        "modui_bundle": bundle,
    }
