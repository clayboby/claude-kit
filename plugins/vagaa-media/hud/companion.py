"""Option A+B Fusion Local Desktop Companion HUD (127.0.0.1 only, zero external deps).

Serves a real-time Quiet Cinema Telemetry x Swiss Precision floating HUD over SSE:
- Warm Darkroom (#080807 / #10100E) default + Silver-Halide Light (#F6F5F1) toggle
- 4 modes (Off / Micro / Ribbon / Drawer) + Auto-Reveal + H / Esc / 1-4 shortcuts
- Micro-pulse capsule + hover quick-peek + 4-shot storyboard seam_ssim rail
- Live Sema 1.0.174 MOD_UI 8-element JSON inspector
- Strict loopback security: binds 127.0.0.1, verifies Host header, requires per-launch
  random X-HUD-Token for POST mutations, zero external CDN/fonts/scripts.
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import fcntl
import hashlib
import hmac
import http.server
import json
import os
from pathlib import Path
import secrets
import signal
import socket
import socketserver
import subprocess
import threading
import time
from typing import Any, Iterator
from urllib.parse import parse_qs, urlparse

from . import model, render

DEFAULT_PORT = 18791
DEFAULT_DEMO_PORT = 18792

COMPANION_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN" data-theme="dark">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>vagaa-media · 暗房监视器 HUD</title>
<style>
:root {
  --bg: #080807;
  --surface: #11110f;
  --surface-2: #181815;
  --border: rgba(238, 235, 228, 0.11);
  --border-strong: rgba(238, 235, 228, 0.22);
  --ink: #eeebe4;
  --muted: #98948c;
  --amber: #e5a93c;
  --emerald: #3dbe8b;
  --coral: #e25c52;
  --champagne: #cbb389;
  --shadow: 0 18px 48px rgba(0, 0, 0, 0.52);
  --font-sans: -apple-system, BlinkMacSystemFont, "SF Pro Text", "PingFang SC", "Helvetica Neue", sans-serif;
  --font-mono: ui-monospace, "SF Mono", Menlo, Monaco, Consolas, monospace;
}
html[data-theme="light"] {
  --bg: #f6f5f1;
  --surface: #ffffff;
  --surface-2: #f0eee8;
  --border: rgba(22, 22, 20, 0.10);
  --border-strong: rgba(22, 22, 20, 0.20);
  --ink: #171715;
  --muted: #66635c;
  --amber: #b87c14;
  --emerald: #1c8a5e;
  --coral: #c43d34;
  --champagne: #8a6e3e;
  --shadow: 0 14px 36px rgba(20, 20, 18, 0.12);
}
* { box-sizing: border-box; }
html, body {
  margin: 0; padding: 0; min-height: 100%;
  background: var(--bg); color: var(--ink);
  font-family: var(--font-sans); font-size: 13px; line-height: 1.45;
  font-variant-numeric: tabular-nums;
  -webkit-font-smoothing: antialiased;
}
.shell {
  max-width: 560px; margin: 0 auto; padding: 12px;
  display: flex; flex-direction: column; gap: 10px;
}
.topbar {
  display: flex; align-items: center; justify-content: space-between; gap: 8px;
  padding: 8px 10px; border-radius: 12px;
  background: var(--surface); border: 1px solid var(--border);
  min-width: 0;
}
.brand { display: flex; align-items: center; gap: 8px; min-width: 0; flex: 1 1 auto; overflow: hidden; }
.brand-info { min-width: 0; flex: 1 1 auto; overflow: hidden; }
.pulse-dot {
  width: 8px; height: 8px; border-radius: 50%; flex: 0 0 auto;
  background: var(--muted); transition: background 0.2s ease;
}
.pulse-dot.running { background: var(--amber); box-shadow: 0 0 10px var(--amber); animation: breath 1.8s ease-in-out infinite; }
.pulse-dot.done { background: var(--emerald); }
.pulse-dot.failed { background: var(--coral); box-shadow: 0 0 10px var(--coral); }
@keyframes breath { 0%,100% { opacity: 0.45; transform: scale(0.92); } 50% { opacity: 1; transform: scale(1.12); } }
.brand-title { font-weight: 600; font-size: 13px; letter-spacing: 0.01em; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.brand-sub { color: var(--muted); font-size: 11px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.controls { display: flex; align-items: center; gap: 4px; flex-wrap: nowrap; flex: 0 0 auto; flex-shrink: 0; }
.btn {
  appearance: none; border: 1px solid var(--border); background: var(--surface-2);
  color: var(--ink); border-radius: 7px; padding: 4px 8px; font-size: 11px; line-height: 1.3;
  white-space: nowrap; flex-shrink: 0; text-decoration: none; display: inline-flex; align-items: center; justify-content: center; gap: 4px;
  cursor: pointer; font-family: inherit; transition: border-color 0.15s, background 0.15s;
}
.btn:hover { border-color: var(--border-strong); }
.btn.active { border-color: var(--amber); color: var(--amber); background: rgba(229, 169, 60, 0.10); }
.btn.icon { padding: 4px 7px; }
.btn.link-accent { border-color: rgba(229, 169, 60, 0.35); color: var(--amber); background: rgba(229, 169, 60, 0.08); }
.btn.link-accent:hover { border-color: var(--amber); background: rgba(229, 169, 60, 0.16); }
.btn.muted-pill { color: var(--muted); cursor: default; opacity: 0.85; }
.mode-panel {
  display: flex; flex-direction: column; gap: 6px; padding: 8px 10px; border-radius: 11px;
  background: var(--surface); border: 1px solid var(--border);
}
.mode-head {
  display: flex; align-items: center; justify-content: space-between; gap: 8px; min-width: 0;
}
.mode-label {
  font-size: 11px; color: var(--muted); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
}
.mode-label b { color: var(--ink); font-weight: 600; }
.seg {
  display: flex; gap: 4px; padding: 3px; border-radius: 9px;
  background: var(--bg); border: 1px solid var(--border);
}
.seg .btn { flex: 1; border: 1px solid transparent; background: transparent; text-align: center; }
.seg .btn.active { background: var(--surface-2); border-color: var(--border-strong); color: var(--ink); }

.capsule-wrap {
  position: relative; display: flex; align-items: center; justify-content: space-between;
  padding: 9px 12px; border-radius: 999px;
  background: var(--surface); border: 1px solid var(--border); box-shadow: var(--shadow);
  cursor: pointer;
}
.capsule-left { display: flex; align-items: center; gap: 9px; min-width: 0; }
.ring {
  width: 18px; height: 18px; flex: 0 0 auto; transform: rotate(-90deg);
}
.ring circle { fill: none; stroke-width: 2.2; }
.ring .bg { stroke: var(--border-strong); }
.ring .fg { stroke: var(--amber); stroke-linecap: round; transition: stroke-dashoffset 0.35s ease; }
.ring.done .fg { stroke: var(--emerald); }
.ring.failed .fg { stroke: var(--coral); }
.capsule-text { font-family: var(--font-mono); font-size: 12px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.capsule-meta { font-size: 11px; color: var(--muted); white-space: nowrap; }

.ribbon {
  padding: 9px 12px; border-radius: 10px;
  background: var(--surface); border: 1px solid var(--border);
  display: flex; flex-direction: column; gap: 6px;
  cursor: pointer; transition: border-color 0.15s;
}
.ribbon:hover { border-color: var(--border-strong); }
.ribbon-head { display: flex; justify-content: space-between; align-items: center; gap: 8px; font-family: var(--font-mono); font-size: 12px; }
.ribbon-foot { display: flex; justify-content: space-between; align-items: center; font-size: 11px; color: var(--muted); }
.track { height: 3px; width: 100%; border-radius: 999px; background: var(--surface-2); overflow: hidden; }
.track > i { display: block; height: 100%; border-radius: 999px; background: var(--amber); transition: width 0.35s ease; }
.track > i.done { background: var(--emerald); }
.track > i.failed { background: var(--coral); }
.track > i.indet { width: 32%; animation: slide 1.4s ease-in-out infinite; }
@keyframes slide { 0% { transform: translateX(-100%); } 100% { transform: translateX(350%); } }

.stats {
  display: grid; grid-template-columns: repeat(4, 1fr); gap: 6px;
}
.stat {
  padding: 7px 8px; border-radius: 9px; background: var(--surface); border: 1px solid var(--border);
  display: flex; flex-direction: column; gap: 1px;
}
.stat .k { font-size: 10px; color: var(--muted); }
.stat .v { font-family: var(--font-mono); font-size: 15px; font-weight: 600; }
.v.amber { color: var(--amber); } .v.champ { color: var(--champagne); } .v.emerald { color: var(--emerald); } .v.coral { color: var(--coral); }

.list { display: flex; flex-direction: column; gap: 8px; }
.card {
  padding: 10px 11px; border-radius: 10px; background: var(--surface); border: 1px solid var(--border);
  display: flex; flex-direction: column; gap: 6px; min-width: 0; overflow: hidden;
}
.card-top { display: flex; justify-content: space-between; align-items: center; gap: 8px; min-width: 0; flex-wrap: wrap; }
.card-id { font-family: var(--font-mono); font-weight: 600; display: flex; align-items: center; gap: 6px; min-width: 0; flex-wrap: wrap; max-width: 100%; overflow-wrap: anywhere; }
.badge {
  font-size: 10px; padding: 1px 6px; border-radius: 999px; border: 1px solid var(--border);
  color: var(--muted); font-family: var(--font-mono);
  max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap;
}
.badge.priv { color: var(--champagne); border-color: rgba(203, 179, 137, 0.38); }
.badge.running { color: var(--amber); border-color: rgba(229, 169, 60, 0.38); }
.badge.done { color: var(--emerald); border-color: rgba(61, 190, 139, 0.38); }
.badge.failed { color: var(--coral); border-color: rgba(226, 92, 82, 0.38); }
.card-sub { display: flex; justify-content: space-between; gap: 6px; font-size: 11px; color: var(--muted); font-family: var(--font-mono); min-width: 0; }
.card-sub > span:first-child { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.shots { display: grid; grid-template-columns: repeat(2, 1fr); gap: 5px; margin-top: 2px; }
.shot {
  padding: 5px 7px; border-radius: 7px; background: var(--surface-2); border: 1px solid var(--border);
  font-family: var(--font-mono); font-size: 11px; display: flex; justify-content: space-between; gap: 6px; min-width: 0;
}
.card-foot { display: flex; justify-content: space-between; align-items: center; gap: 6px; font-size: 11px; flex-wrap: wrap; min-width: 0; max-width: 100%; }
.card-foot > span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.card-actions { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; min-width: 0; max-width: 100%; }
.copy-btn { max-width: 100%; overflow: hidden; text-overflow: ellipsis; }
.err-line { color: var(--coral); font-family: var(--font-mono); font-size: 11px; }
.empty {
  padding: 18px 12px; border-radius: 10px; text-align: center;
  background: var(--surface); border: 1px dashed var(--border); color: var(--muted);
}
.modui-box {
  padding: 9px 10px; border-radius: 10px; background: var(--surface); border: 1px solid var(--border);
}
.modui-box pre {
  margin: 6px 0 0; max-height: 220px; overflow: auto;
  font-family: var(--font-mono); font-size: 11px; color: var(--muted); white-space: pre-wrap; word-break: break-all;
}
.foot {
  display: flex; justify-content: space-between; align-items: center;
  font-size: 11px; color: var(--muted); padding: 2px 4px;
}
.hidden { display: none !important; }
@media (prefers-reduced-motion: reduce) {
  .pulse-dot.running, .track > i.indet { animation: none; }
  .ring .fg, .track > i { transition: none; }
}
</style>
</head>
<body>
<div class="shell">
  <div class="topbar">
    <div class="brand">
      <span id="dot" class="pulse-dot"></span>
      <div class="brand-info">
        <div class="brand-title">vagaa-media 暗房监视器</div>
        <div id="conn" class="brand-sub">连接本机快照…</div>
      </div>
    </div>
    <div class="controls">
      <button id="btnAuto" class="btn" title="有在途/异常任务自动现身，空闲自动隐身">自动显隐</button>
      <button id="btnModui" class="btn" title="查看实时 Sema 1.0.174 MOD_UI 声明式树">MOD_UI</button>
      <button id="btnTheme" class="btn icon" title="切换暗房 / 银盐浅色">◐</button>
    </div>
  </div>

  <div class="mode-panel">
    <div class="mode-head">
      <span class="mode-label"><b>终端底栏档位</b> · 实时同步 CC / Sema</span>
      <a id="btnAdmin" class="btn link-accent hidden" href="#" target="_blank" rel="noopener noreferrer" title="打开媒体库后台与作品画廊">打开媒体库后台 ↗</a>
      <span id="btnAdminHint" class="btn muted-pill" title="配置网关后可一键直达媒体库 /admin">媒体库后台</span>
    </div>
    <div class="seg" role="tablist" aria-label="终端底栏档位">
      <button class="btn" data-mode="off">Off</button>
      <button class="btn" data-mode="mini">Micro</button>
      <button class="btn" data-mode="ribbon">Ribbon</button>
      <button class="btn" data-mode="drawer">Drawer</button>
    </div>
  </div>

  <div id="viewOff" class="empty hidden">
    <div>终端底栏已静默（Off）· CLI 底栏占 0 行 · 按 <kbd>H</kbd> 或点上方档位恢复</div>
    <div style="margin-top:8px;display:flex;justify-content:center;gap:6px;">
      <button id="btnRestoreRibbon" class="btn">恢复底栏 (Ribbon)</button>
      <button id="btnRestoreDrawer" class="btn link-accent">展开暗房卡片</button>
    </div>
  </div>

  <div id="viewAutoHidden" class="empty hidden">当前无在途或异常任务 · 自动显隐已退居幕后（点 <b>Drawer</b> 或关「自动显隐」可常驻查看）</div>

  <div id="viewCapsule" class="capsule-wrap hidden" title="点击展开完整任务卡片">
    <div class="capsule-left">
      <svg id="capRing" class="ring" viewBox="0 0 20 20">
        <circle class="bg" cx="10" cy="10" r="8"></circle>
        <circle id="capArc" class="fg" cx="10" cy="10" r="8" stroke-dasharray="50.26" stroke-dashoffset="50.26"></circle>
      </svg>
      <span id="capText" class="capsule-text">—</span>
    </div>
    <span id="capMeta" class="capsule-meta">点击展开</span>
  </div>

  <div id="viewRibbon" class="ribbon hidden" title="点击展开完整任务卡片">
    <div class="ribbon-head">
      <span id="ribLeft">—</span>
      <span id="ribRight" style="color:var(--muted)">—</span>
    </div>
    <div class="track"><i id="ribBar" style="width:0%"></i></div>
    <div class="ribbon-foot">
      <span>单行进度条预览</span>
      <span>点击展开完整卡片 ▾</span>
    </div>
  </div>

  <div id="viewDrawer" class="hidden" style="display:flex;flex-direction:column;gap:8px;">
    <div class="stats">
      <div class="stat"><span class="k">运行</span><span id="stRun" class="v amber">0</span></div>
      <div class="stat"><span class="k">排队</span><span id="stQue" class="v champ">0</span></div>
      <div class="stat"><span class="k">就绪</span><span id="stDone" class="v emerald">0</span></div>
      <div class="stat"><span class="k">异常</span><span id="stFail" class="v coral">0</span></div>
    </div>
    <div id="jobList" class="list"></div>
  </div>

  <div id="viewModui" class="modui-box hidden">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <span style="font-weight:600;font-size:12px;">Sema 1.0.174 MOD_UI 实时树</span>
      <div style="display:flex;gap:4px;">
        <button id="mSurfTerm" class="btn active">terminal</button>
        <button id="mSurfDesk" class="btn">desktop</button>
      </div>
    </div>
    <pre id="moduiPre">[]</pre>
  </div>

  <div class="foot">
    <span>快捷键：<kbd>H</kbd> 切档 · <kbd>Esc</kbd> 收起</span>
    <span id="updatedAt">—</span>
  </div>
</div>

<script>
const HUD_TOKEN = (function () {
  try { return sessionStorage.getItem("vagaa_hud_tok") || ""; } catch (_) { return ""; }
})();
const MODES = ["off", "mini", "ribbon", "drawer"];
const HEALTH_ERRORS = ["no_credentials", "auth_failed", "forbidden", "offline"];
const STICKY_TTL_S = 300;
let state = { mode: "ribbon", auto_reveal: false, theme: "dark", snapshot: null, modui: { terminal: [], desktop: [] }, gateway_base_url: "", admin_url: "" };
let webExpanded = true;
let showModui = false;
let moduiSurface = "terminal";
let authError = "";
let lastReceiptVisible = false;

function fmtEta(s) {
  if (s === null || s === undefined) return "待估";
  if (s <= 0) return "00:00";
  const m = Math.floor(s / 60), r = Math.floor(s % 60);
  return String(m).padStart(2, "0") + ":" + String(r).padStart(2, "0");
}

function escapeHtml(str) {
  return String(str || "").replace(/[&<>"']/g, c => ({ "&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;" }[c]));
}

function shortAssetLabel(id) {
  const s = String(id || "");
  return s.length > 24 ? (s.slice(0, 24) + "…") : s;
}

async function postControl(patch) {
  try {
    const r = await fetch("/api/mode", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-HUD-Token": HUD_TOKEN },
      body: JSON.stringify(patch),
    });
    if (r.ok) {
      const data = await r.json();
      applyPayload(data);
    }
  } catch (_) {}
}

function pickPrimary(snap) {
  if (!snap || !Array.isArray(snap.items)) return null;
  for (const st of ["running", "failed", "lost", "queued", "queued_local", "completed"]) {
    const hit = snap.items.find(x => x.status === st);
    if (hit) return hit;
  }
  return snap.items[0] || null;
}

function applyPayload(p) {
  if (!p) return;
  if (p.mode_cfg) {
    state.mode = p.mode_cfg.mode || "mini";
    state.auto_reveal = Boolean(p.mode_cfg.auto_reveal);
    state.theme = p.mode_cfg.theme || "dark";
  }
  if ("snapshot" in p) state.snapshot = p.snapshot;
  if (p.modui) state.modui = p.modui;
  if (typeof p.gateway_base_url === "string") state.gateway_base_url = p.gateway_base_url;
  if (typeof p.admin_url === "string") state.admin_url = p.admin_url;
  renderAll();
}

function healthText(h) {
  if (h === "no_credentials") return "◌ 未配凭据";
  if (h === "auth_failed") return "✖ 鉴权失败";
  if (h === "forbidden") return "✖ 权限不足";
  if (h === "offline") return "◌ 网关离线";
  if (h === "waiting") return "○ 等待连接";
  return "";
}

function isHealthError(snap) {
  return Boolean(snap && HEALTH_ERRORS.includes(snap.health));
}

function getReceipt(snap) {
  return (snap && (snap.upload_receipt || snap.receipt)) || null;
}

function isFreshReceipt(snap, nowSec) {
  const rec = getReceipt(snap);
  if (!rec || !rec.asset_id) return false;
  const rTs = Number(rec.updated_at || 0);
  if (!Number.isFinite(rTs) || rTs <= 0) return false;
  return (nowSec - rTs) <= STICKY_TTL_S;
}

function updateClockLabels() {
  const connEl = document.getElementById("conn");
  const updEl = document.getElementById("updatedAt");
  const snap = state.snapshot;
  const nowSec = Date.now() / 1000;
  // L2: Always expire stale upload receipt locally even when authError is active!
  if (lastReceiptVisible && !isFreshReceipt(snap, nowSec)) {
    renderAll();
    return;
  }
  if (authError) {
    connEl.textContent = authError;
    return;
  }
  if (!snap) {
    connEl.textContent = "○ media 就绪 · 等待本机任务快照";
    updEl.textContent = "未同步";
    return;
  }
  const syncTs = Number(snap.last_sync_at || snap.updated_at || 0);
  const ageS = syncTs > 0 ? Math.max(0, Math.round(nowSec - syncTs)) : null;
  const hLabel = healthText(snap.health);
  if (hLabel) {
    connEl.textContent = hLabel + (ageS !== null ? (" · " + ageS + "s 前") : "");
  } else if (snap.gateway_ok === false) {
    connEl.textContent = "来源: " + (snap.source || "local") + " · 网关离线";
  } else if (ageS !== null && ageS > 60) {
    connEl.textContent = "来源: " + (snap.source || "local") + " · 同步休眠";
  } else if (ageS !== null && ageS > 15) {
    connEl.textContent = "来源: " + (snap.source || "local") + " · 上次状态";
  } else {
    connEl.textContent = "来源: " + (snap.source || "local") + " · 实时";
  }
  updEl.textContent = ageS !== null ? (ageS + "s 前同步") : "未同步";
}

function renderAll() {
  document.documentElement.setAttribute("data-theme", state.theme);
  document.querySelectorAll(".seg .btn").forEach(b => b.classList.toggle("active", b.dataset.mode === state.mode));
  document.getElementById("btnAuto").classList.toggle("active", state.auto_reveal);
  document.getElementById("btnModui").classList.toggle("active", showModui);

  const nowSec = Date.now() / 1000;
  const snap = state.snapshot;
  const counts = (snap && snap.counts) || { running: 0, queued: 0, completed: 0, failed: 0 };
  const inFlight = (counts.running || 0) + (counts.queued || 0);
  const failed = counts.failed || 0;
  const healthErr = isHealthError(snap);
  const freshRec = isFreshReceipt(snap, nowSec);
  lastReceiptVisible = freshRec;

  const dot = document.getElementById("dot");
  dot.className = "pulse-dot" + (healthErr ? " failed" : (counts.running > 0 ? " running" : (failed > 0 ? " failed" : (counts.completed > 0 || freshRec ? " done" : ""))));

  updateClockLabels();

  const adminLink = document.getElementById("btnAdmin");
  const adminHint = document.getElementById("btnAdminHint");
  const hasAdmin = typeof state.admin_url === "string" && /^https?:\/\//i.test(state.admin_url);
  if (hasAdmin) {
    adminLink.href = state.admin_url;
    adminLink.classList.remove("hidden");
    adminHint.classList.add("hidden");
  } else {
    adminLink.removeAttribute("href");
    adminLink.classList.add("hidden");
    adminHint.classList.remove("hidden");
  }

  const vOff = document.getElementById("viewOff");
  const vAuto = document.getElementById("viewAutoHidden");
  const vCap = document.getElementById("viewCapsule");
  const vRib = document.getElementById("viewRibbon");
  const vDrw = document.getElementById("viewDrawer");
  [vOff, vAuto, vCap, vRib, vDrw].forEach(el => el.classList.add("hidden"));

  const autoHidden = state.auto_reveal && state.mode !== "drawer" && !webExpanded && !healthErr && inFlight === 0 && failed === 0;
  const effectiveView = (state.mode === "drawer" || (webExpanded && state.mode !== "off")) ? "drawer" : state.mode;
  const safeBase = (typeof state.gateway_base_url === "string" && /^https?:\/\//i.test(state.gateway_base_url)) ? state.gateway_base_url.replace(/\/+$/, "") : "";
  if (state.mode === "off") {
    vOff.classList.remove("hidden");
  } else if (autoHidden) {
    vAuto.classList.remove("hidden");
  } else {
    const primary = pickPrimary(snap);
    const pct = primary && typeof primary.progress === "number" ? primary.progress : null;
    if (effectiveView === "mini") {
      vCap.classList.remove("hidden");
      const ring = document.getElementById("capRing");
      ring.className = "ring" + (healthErr || (counts.running === 0 && failed > 0) ? " failed" : (inFlight === 0 && counts.completed > 0 ? " done" : ""));
      const C = 50.26;
      const offset = healthErr ? 0 : (pct !== null ? C * (1 - pct / 100) : (inFlight > 0 ? C * 0.65 : 0));
      document.getElementById("capArc").setAttribute("stroke-dashoffset", offset.toFixed(2));
      const label = healthErr
        ? (healthText(snap.health) + (inFlight > 0 ? " · 旧快照" : ""))
        : (inFlight > 0
          ? (counts.running + " 运行 · " + counts.queued + " 排队" + (primary ? " │ " + primary.short_id + (pct !== null ? " " + pct + "%" : "") : ""))
          : (failed > 0 ? ("▲ " + failed + " 异常") : ("● " + counts.completed + " 就绪")));
      document.getElementById("capText").textContent = label + (!healthErr && primary && primary.private ? " 🔒" : "");
      document.getElementById("capMeta").textContent = (!healthErr && primary && inFlight > 0) ? fmtEta(primary.eta_s) : "展开";
    } else if (effectiveView === "ribbon") {
      vRib.classList.remove("hidden");
      const left = healthErr
        ? (healthText(snap.health) + (inFlight > 0 ? " · 旧快照" : ""))
        : (primary ? ((primary.short_id || "JOB") + (primary.preset ? " · " + primary.preset : "") + (primary.private ? " 🔒" : "")) : "media 待命");
      const right = healthErr ? "—" : (primary ? ((pct !== null ? pct + "%" : "处理中") + " · " + fmtEta(primary.eta_s)) : "—");
      document.getElementById("ribLeft").textContent = left;
      document.getElementById("ribRight").textContent = right;
      const bar = document.getElementById("ribBar");
      bar.className = (healthErr || (failed > 0 && inFlight === 0)) ? "failed" : (inFlight === 0 && counts.completed > 0 ? "done" : (pct === null && inFlight > 0 ? "indet" : ""));
      bar.style.width = healthErr ? "100%" : (pct !== null ? pct + "%" : (inFlight === 0 && counts.completed > 0 ? "100%" : "32%"));
    } else if (effectiveView === "drawer") {
      vDrw.classList.remove("hidden");
      document.getElementById("stRun").textContent = counts.running || 0;
      document.getElementById("stQue").textContent = counts.queued || 0;
      document.getElementById("stDone").textContent = counts.completed || 0;
      document.getElementById("stFail").textContent = counts.failed || 0;
      const list = document.getElementById("jobList");
      const items = (snap && snap.items) || [];
      const receipt = freshRec ? getReceipt(snap) : null;
      const recLink = (receipt && receipt.asset_id && safeBase)
        ? '<a class="btn link-accent" href="' + escapeHtml(safeBase + "/assets/" + encodeURIComponent(receipt.asset_id)) + '" target="_blank" rel="noopener noreferrer">查看作品 ↗</a>'
        : "";
      const receiptCard = receipt && receipt.asset_id
        ? '<div class="card"><div class="card-top"><div class="card-id">● 已上传 <span class="badge done" title="' + escapeHtml(receipt.asset_id) + '">' + escapeHtml(shortAssetLabel(receipt.asset_id)) + '</span>' + (receipt.private ? ' <span class="badge priv">🔒 本地私密</span>' : '') + '</div><span style="font-family:var(--font-mono);font-size:11px;">' + escapeHtml((receipt.width && receipt.height) ? (receipt.width + "×" + receipt.height) : (receipt.filename || "")) + '</span></div><div class="card-foot"><span>' + escapeHtml(receipt.filename || "本地直传") + '</span><div class="card-actions">' + recLink + '<button class="btn copy-btn" data-copy="' + escapeHtml(receipt.asset_id) + '" title="' + escapeHtml(receipt.asset_id) + '">复制 ' + escapeHtml(shortAssetLabel(receipt.asset_id)) + '</button></div></div></div>'
        : "";
      if (!items.length && !receiptCard) {
        list.innerHTML = '<div class="empty">○ media 就绪 · 当前无在途或近期媒体任务</div>';
      } else {
        list.innerHTML = receiptCard + items.map(it => {
          const stCls = it.status === "running" ? "running" : (it.status === "completed" ? "done" : (["failed","lost","cancelled"].includes(it.status) ? "failed" : ""));
          const pVal = typeof it.progress === "number" ? it.progress : null;
          const metric = it.shots_total ? (it.shots_done + "/" + it.shots_total + " 镜") : (pVal !== null ? pVal + "%" : it.status);
          const shotsHtml = (it.shots && it.shots.length)
            ? '<div class="shots">' + it.shots.map(sh => {
                const g = sh.status === "completed" || sh.status === "done" ? "✓" : (sh.status === "running" ? "▸" : "○");
                const rv = typeof sh.review_overall === "number" ? (" " + sh.review_overall.toFixed(1)) : "";
                const ss = typeof sh.seam_ssim === "number" ? (" ssim " + sh.seam_ssim.toFixed(2)) : "";
                return '<div class="shot"><span>S' + String(sh.idx).padStart(2, "0") + " " + g + '</span><span>' + escapeHtml(rv + ss || sh.status) + '</span></div>';
              }).join("") + '</div>'
            : "";
          const viewLink = (it.asset_id && safeBase)
            ? '<a class="btn link-accent" href="' + escapeHtml(safeBase + "/assets/" + encodeURIComponent(it.asset_id)) + '" target="_blank" rel="noopener noreferrer">查看作品 ↗</a>'
            : "";
          const assetBtn = it.asset_id
            ? '<button class="btn copy-btn" data-copy="' + escapeHtml(it.asset_id) + '" title="' + escapeHtml(it.asset_id) + '">复制 ' + escapeHtml(shortAssetLabel(it.asset_id)) + '</button>'
            : "";
          const errHtml = it.error_short ? '<div class="err-line">▲ ' + escapeHtml(it.error_short) + '</div>' : "";
          const barW = pVal !== null ? pVal + "%" : (it.status === "completed" ? "100%" : "28%");
          const barCls = stCls === "done" ? "done" : (stCls === "failed" ? "failed" : (pVal === null && stCls === "running" ? "indet" : ""));
          const etaLabel = healthErr ? "旧快照" : ("ETA " + fmtEta(it.eta_s));
          return '<div class="card">'
            + '<div class="card-top"><div class="card-id">' + escapeHtml(it.short_id) + ' <span class="badge ' + stCls + '">' + escapeHtml(it.status) + '</span>' + (it.private ? ' <span class="badge priv">🔒 本地私密</span>' : '') + '</div><span style="font-family:var(--font-mono);font-size:12px;">' + escapeHtml(metric) + '</span></div>'
            + '<div class="track"><i class="' + barCls + '" style="width:' + barW + '"></i></div>'
            + '<div class="card-sub"><span>' + escapeHtml([it.service, it.preset, it.node].filter(Boolean).join(" · ")) + '</span><span>' + escapeHtml(etaLabel) + '</span></div>'
            + shotsHtml + errHtml
            + (assetBtn ? '<div class="card-foot"><span>已入资产库</span><div class="card-actions">' + viewLink + assetBtn + '</div></div>' : '')
            + '</div>';
        }).join("");
        list.querySelectorAll(".copy-btn").forEach(btn => {
          btn.addEventListener("click", () => {
            if (navigator.clipboard) navigator.clipboard.writeText(btn.dataset.copy).catch(() => {});
            const prev = btn.textContent;
            btn.textContent = "已复制";
            setTimeout(() => { btn.textContent = prev; }, 1000);
          });
        });
      }
    }
  }

  const mBox = document.getElementById("viewModui");
  mBox.classList.toggle("hidden", !showModui);
  if (showModui) {
    document.getElementById("mSurfTerm").classList.toggle("active", moduiSurface === "terminal");
    document.getElementById("mSurfDesk").classList.toggle("active", moduiSurface === "desktop");
    document.getElementById("moduiPre").textContent = JSON.stringify((state.modui && state.modui[moduiSurface]) || [], null, 2);
  }
}

document.querySelectorAll(".seg .btn").forEach(b => b.addEventListener("click", () => {
  webExpanded = (b.dataset.mode === "drawer");
  postControl({ mode: b.dataset.mode });
}));
document.getElementById("viewCapsule").addEventListener("click", () => { webExpanded = true; postControl({ mode: "drawer" }); });
document.getElementById("viewRibbon").addEventListener("click", () => { webExpanded = true; postControl({ mode: "drawer" }); });
document.getElementById("btnRestoreRibbon").addEventListener("click", () => { webExpanded = true; postControl({ mode: "ribbon" }); });
document.getElementById("btnRestoreDrawer").addEventListener("click", () => { webExpanded = true; postControl({ mode: "drawer" }); });
document.getElementById("btnAuto").addEventListener("click", () => postControl({ auto_reveal: !state.auto_reveal }));
document.getElementById("btnTheme").addEventListener("click", () => postControl({ theme: state.theme === "dark" ? "light" : "dark" }));
document.getElementById("btnModui").addEventListener("click", () => { showModui = !showModui; renderAll(); });
document.getElementById("mSurfTerm").addEventListener("click", () => { moduiSurface = "terminal"; renderAll(); });
document.getElementById("mSurfDesk").addEventListener("click", () => { moduiSurface = "desktop"; renderAll(); });

document.addEventListener("keydown", (e) => {
  if (e.isComposing || ["INPUT", "TEXTAREA", "SELECT"].includes((e.target && e.target.tagName) || "")) return;
  if (e.key === "h" || e.key === "H") {
    const next = MODES[(MODES.indexOf(state.mode) + 1) % MODES.length];
    webExpanded = (next === "drawer");
    postControl({ mode: next });
  } else if (e.key === "Escape") {
    webExpanded = false;
    postControl({ mode: "mini" });
  } else if (["1", "2", "3", "4"].includes(e.key)) {
    const next = MODES[Number(e.key) - 1];
    webExpanded = (next === "drawer");
    postControl({ mode: next });
  }
});

async function bootstrap() {
  if (!HUD_TOKEN) {
    authError = "未认证会话 · 请执行 vagaa-hud web 启动";
    updateClockLabels();
    return;
  }
  try {
    const r = await fetch("/api/state", { headers: { "X-HUD-Token": HUD_TOKEN } });
    if (r.status === 401) {
      authError = "会话已过期 · 请执行 vagaa-hud web 重开";
      updateClockLabels();
      return;
    }
    if (r.ok) {
      authError = "";
      applyPayload(await r.json());
    }
  } catch (_) {}
  // Stream SSE via authenticated fetch() ReadableStream (zero cookies, port-isolated via sessionStorage!)
  (async function streamEvents() {
    while (true) {
      try {
        const res = await fetch("/events", { headers: { "X-HUD-Token": HUD_TOKEN, "Accept": "text/event-stream" } });
        if (res.status === 401) {
          authError = "会话已过期 · 请执行 vagaa-hud web 重开";
          updateClockLabels();
          break;
        }
        if (!res.ok || !res.body) break;
        authError = "";
        const reader = res.body.getReader();
        const dec = new TextDecoder();
        let buf = "";
        while (true) {
          const { value, done } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          const frames = buf.split("\n\n");
          buf = frames.pop() || "";
          for (const frame of frames) {
            const dataLines = frame.split("\n").filter(l => l.startsWith("data:")).map(l => l.slice(5).trimStart());
            if (dataLines.length) {
              try { applyPayload(JSON.parse(dataLines.join("\n"))); } catch (_) {}
            }
          }
        }
      } catch (_) {}
      await new Promise(r => setTimeout(r, 1500));
    }
  })();
}
setInterval(updateClockLabels, 1000);
bootstrap();
</script>
</body>
</html>
"""


def _registry_path(cache_dir: Path, scope_override: str | None = None) -> Path:
    if scope_override:
        sc = model.validate_scope_id(scope_override)
        if not sc:
            raise ValueError(f"Invalid scope_override: {scope_override!r}")
        return cache_dir / f"companion-{sc}.json"
    return cache_dir / "companion.json"


def _launcher_prefix(scope_override: str | None = None) -> str:
    if scope_override:
        sc = model.validate_scope_id(scope_override)
        if not sc:
            raise ValueError(f"Invalid scope_override: {scope_override!r}")
        return f"launch-companion-{sc}-"
    return "launch-companion-live-"


def _lifecycle_lock_path(cache_dir: Path, scope_override: str | None = None) -> Path:
    if scope_override:
        sc = model.validate_scope_id(scope_override)
        if not sc:
            raise ValueError(f"Invalid scope_override: {scope_override!r}")
        return cache_dir / f"companion-{sc}.lifecycle.lock"
    return cache_dir / "companion-live.lifecycle.lock"


def _legacy_probe_cache_path(cache_dir: Path, scope_override: str | None = None) -> Path:
    if scope_override:
        sc = model.validate_scope_id(scope_override)
        if not sc:
            raise ValueError(f"Invalid scope_override: {scope_override!r}")
        return cache_dir / f"companion-{sc}.legacy-ok.json"
    return cache_dir / "companion-live.legacy-ok.json"


def _control_secret_sha16(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8")).hexdigest()[:16]


def _load_legacy_probe_ok(
    cache_dir: Path,
    scope_override: str | None,
    *,
    pid: int,
    port: int,
    control_secret: str,
    status_code: int,
) -> bool:
    """Return True if `(pid, port, sha16(control_secret), status_code)` was already verified as a live legacy server."""
    raw = model.read_regular_file(_legacy_probe_cache_path(cache_dir, scope_override), max_bytes=1024)
    if not raw:
        return False
    try:
        doc = json.loads(raw)
    except ValueError:
        return False
    if not isinstance(doc, dict):
        return False
    return (
        doc.get("scope_override") == scope_override
        and doc.get("pid") == pid
        and not isinstance(doc.get("pid"), bool)
        and doc.get("port") == port
        and not isinstance(doc.get("port"), bool)
        and doc.get("status_code") == status_code
        and doc.get("control_token_sha16") == _control_secret_sha16(control_secret)
    )


_HELD_LIFECYCLE_LOCKS = threading.local()
_LEGACY_PROBE_MEM_LOCK = threading.Lock()
_LEGACY_PROBE_MEM_OK: set[tuple[str, str | None, int, int, str, int]] = set()
_LEGACY_CACHE_UNWRITABLE_SCOPES: set[tuple[str, str | None]] = set()


def _legacy_probe_mem_key(
    cache_dir: Path,
    scope_override: str | None,
    *,
    pid: int,
    port: int,
    control_secret: str,
    status_code: int,
) -> tuple[str, str | None, int, int, str, int]:
    return (
        str(cache_dir.expanduser().resolve()),
        scope_override,
        pid,
        port,
        _control_secret_sha16(control_secret),
        status_code,
    )


def _is_legacy_probe_mem_ok(
    cache_dir: Path,
    scope_override: str | None,
    *,
    pid: int,
    port: int,
    control_secret: str,
    status_code: int,
) -> bool:
    key = _legacy_probe_mem_key(
        cache_dir,
        scope_override,
        pid=pid,
        port=port,
        control_secret=control_secret,
        status_code=status_code,
    )
    with _LEGACY_PROBE_MEM_LOCK:
        return key in _LEGACY_PROBE_MEM_OK


def _is_legacy_cache_unwritable(cache_dir: Path, scope_override: str | None) -> bool:
    scope_key = (str(cache_dir.expanduser().resolve()), scope_override)
    with _LEGACY_PROBE_MEM_LOCK:
        return scope_key in _LEGACY_CACHE_UNWRITABLE_SCOPES


def _mark_legacy_cache_unwritable(
    cache_dir: Path,
    scope_override: str | None,
    *,
    verified_identities: tuple[tuple[int, int, str, int], ...] = (),
) -> None:
    cdir_key = str(cache_dir.expanduser().resolve())
    with _LEGACY_PROBE_MEM_LOCK:
        _LEGACY_CACHE_UNWRITABLE_SCOPES.add((cdir_key, scope_override))
        for pid, port, secret, status_code in verified_identities:
            _LEGACY_PROBE_MEM_OK.add(
                (cdir_key, scope_override, pid, port, _control_secret_sha16(secret), status_code)
            )


def _save_legacy_probe_ok(
    cache_dir: Path,
    scope_override: str | None,
    *,
    pid: int,
    port: int,
    control_secret: str,
    status_code: int,
) -> bool:
    payload = {
        "pid": pid,
        "port": port,
        "control_token_sha16": _control_secret_sha16(control_secret),
        "scope_override": scope_override,
        "status_code": status_code,
    }
    try:
        model.atomic_write_text(
            _legacy_probe_cache_path(cache_dir, scope_override),
            json.dumps(payload) + "\n",
            mode=0o600,
        )
        return True
    except OSError:
        return False


def _clear_legacy_probe_ok(cache_dir: Path, scope_override: str | None) -> None:
    cdir_key = str(cache_dir.expanduser().resolve())
    with _LEGACY_PROBE_MEM_LOCK:
        _LEGACY_CACHE_UNWRITABLE_SCOPES.discard((cdir_key, scope_override))
        stale = [k for k in _LEGACY_PROBE_MEM_OK if k[0] == cdir_key and k[1] == scope_override]
        for k in stale:
            _LEGACY_PROBE_MEM_OK.discard(k)
    try:
        p = _legacy_probe_cache_path(cache_dir, scope_override)
        if p.exists() and not p.is_symlink():
            p.unlink()
    except (OSError, ValueError):
        pass


def current_lifecycle_lock_fd(cache_dir: Path | None = None, scope_override: str | None = None) -> int | None:
    """Return the currently held lifecycle lock FD for `(cache_dir, scope_override)` on this thread, if any."""
    cdir = (cache_dir or model.default_cache_dir()).expanduser().resolve()
    lock_key = str(_lifecycle_lock_path(cdir, scope_override).resolve())
    held: dict[str, int] | None = getattr(_HELD_LIFECYCLE_LOCKS, "fds", None)
    if not held:
        return None
    return held.get(lock_key)


@contextmanager
def companion_lifecycle_lock(cache_dir: Path | None = None, scope_override: str | None = None) -> Iterator[Path]:
    """Per-scope exclusive flock serializing discover -> start -> wait_ready -> stop transitions.

    Releases the lock solely by `os.close(fd)` (WITHOUT `LOCK_UN`) so a spawned companion child
    that inherited `fd` via `pass_fds` retains the exact same `flock` until its registry is committed.
    """
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    lock_path = _lifecycle_lock_path(cdir, scope_override)
    lock_key = str(lock_path.resolve())
    held: dict[str, int] | None = getattr(_HELD_LIFECYCLE_LOCKS, "fds", None)
    if held is None:
        held = {}
        _HELD_LIFECYCLE_LOCKS.fds = held
    if lock_key in held:
        yield lock_path
        return
    fd = model.open_lock_fd(lock_path)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        held[lock_key] = fd
        yield lock_path
    finally:
        held.pop(lock_key, None)
        os.close(fd)


def _safe_gateway_urls(
    cache_dir: Path | None = None,
    snap: dict[str, Any] | None = None,
    scope_override: str | None = None,
) -> tuple[str, str]:
    """Return strictly scope-bound non-sensitive (gateway_base_url, admin_url); empty when demo or unverified."""
    if scope_override == "demo" or cache_dir is None:
        return ("", "")
    active_sc = model.validate_scope_id(scope_override) if scope_override else model.load_active_scope_id(cache_dir)
    if not active_sc or active_sc == "demo":
        return ("", "")
    base = ""
    if isinstance(snap, dict):
        snap_sc = model.validate_scope_id(snap.get("scope"))
        if snap_sc and snap_sc != active_sc:
            return ("", "")
        base = model.validate_gateway_origin(snap.get("gateway_origin"))
    if not base:
        base = model.load_scope_gateway_origin(cache_dir, active_sc)
    if not base:
        return ("", "")
    return (base, base.rstrip("/") + "/admin")


def build_state_payload(cache_dir: Path, *, scope_override: str | None = None) -> dict[str, Any]:
    mcfg = model.load_mode(cache_dir, scope=scope_override)
    snap = model.load_snapshot(cache_dir, scope=scope_override)
    modui = {
        "terminal": render.render_modui_bundle(snap, surface="terminal", mode=mcfg["mode"], auto_reveal=mcfg["auto_reveal"]),
        "desktop": render.render_modui_bundle(snap, surface="desktop", mode=mcfg["mode"], auto_reveal=mcfg["auto_reveal"]),
    }
    gw_base, admin_url = _safe_gateway_urls(cache_dir, snap, scope_override=scope_override)
    return {
        "mode_cfg": mcfg,
        "snapshot": snap,
        "modui": modui,
        "gateway_base_url": gw_base,
        "admin_url": admin_url,
    }


class _ThreadingHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


LAUNCH_TOKEN_TTL_S = 60.0


def create_server(
    *,
    cache_dir: Path | None = None,
    port: int = DEFAULT_PORT,
    token: str | None = None,
    launch_ttl_s: float = LAUNCH_TOKEN_TTL_S,
    scope_override: str | None = None,
) -> tuple[_ThreadingHTTPServer, str]:
    """Create loopback HUD server: POST-only launch token + sessionStorage JS token + /api/relaunch."""
    cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
    control_secret = secrets.token_urlsafe(24)
    session_token = secrets.token_urlsafe(24)
    launch_lock = threading.Lock()
    initial_tok = token or secrets.token_urlsafe(24)
    # Track up to 8 concurrent short-lived single-use launch tokens so concurrent relaunches never clobber each other
    launch_tokens: dict[str, float] = {initial_tok: time.monotonic() + float(launch_ttl_s)}
    owned_launchers: set[Path] = set()
    shell_html_bytes = COMPANION_HTML.encode("utf-8")
    bootstrap_html_bytes = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>vagaa-media HUD</title></head><body>"
        f"<script>try{{sessionStorage.setItem('vagaa_hud_tok',{json.dumps(session_token)});}}catch(_){{}}location.replace('/');</script>"
        "</body></html>\n"
    ).encode("utf-8")

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _server_port(self) -> int:
            return int(self.server.server_address[1])

        def _valid_loopback_host(self) -> bool:
            host_hdr = (self.headers.get("Host") or "").strip().lower()
            p = self._server_port()
            return host_hdr in (f"127.0.0.1:{p}", f"localhost:{p}")

        def _valid_origin(self) -> bool:
            origin = (self.headers.get("Origin") or "").strip().lower()
            p = self._server_port()
            if origin:
                return origin in (f"http://127.0.0.1:{p}", f"http://localhost:{p}")
            sec_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            return sec_site in ("", "same-origin", "none")

        def _has_valid_session_header(self) -> bool:
            hdr_tok = (self.headers.get("X-HUD-Token") or "").strip()
            return bool(hdr_tok and hmac.compare_digest(hdr_tok, session_token))

        def _has_valid_control_header(self) -> bool:
            hdr = (self.headers.get("X-HUD-Control") or "").strip()
            return bool(hdr and hmac.compare_digest(hdr, control_secret))

        def _redeem_launch_token(self, cand: str) -> bool:
            if not cand:
                return False
            now = time.monotonic()
            with launch_lock:
                # Prune expired tokens
                for k in [tk for tk, exp in launch_tokens.items() if now > exp]:
                    launch_tokens.pop(k, None)
                matched = next((tk for tk in launch_tokens if hmac.compare_digest(cand, tk)), None)
                if matched is None:
                    return False
                launch_tokens.pop(matched, None)
                return True

        def _mint_launch_token(self) -> str:
            fresh = secrets.token_urlsafe(24)
            now = time.monotonic()
            with launch_lock:
                for k in [tk for tk, exp in launch_tokens.items() if now > exp]:
                    launch_tokens.pop(k, None)
                while len(launch_tokens) >= 8:
                    oldest = min(launch_tokens.items(), key=lambda kv: kv[1])[0]
                    launch_tokens.pop(oldest, None)
                launch_tokens[fresh] = now + float(launch_ttl_s)
            return fresh

        def _send_security_headers(self) -> None:
            self.send_header("X-Frame-Options", "DENY")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")

        def _send_json(self, code: int, obj: dict[str, Any]) -> None:
            raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _serve_html(self, body: bytes) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.send_header(
                "Content-Security-Policy",
                "default-src 'none'; frame-ancestors 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; connect-src 'self';",
            )
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self) -> None:
            if not self._valid_loopback_host():
                self.send_error(403, "Loopback host only")
                return
            parsed = urlparse(self.path)
            path = parsed.path
            # GET / serves ONLY the static secret-free shell (supports F5 refresh via sessionStorage;
            # rejects any ?token= query exchange — launch tokens are POST /launch ONLY!).
            if path in ("/", "/index.html"):
                if parsed.query:
                    self.send_error(400, "Query token exchange is disabled; use POST /launch")
                    return
                self._serve_html(shell_html_bytes)
                return
            if path == "/api/state":
                if not self._has_valid_session_header():
                    self.send_error(401, "Session token header required")
                    return
                self._send_json(200, build_state_payload(cdir, scope_override=scope_override))
                return
            if path == "/events":
                if not self._has_valid_session_header():
                    self.send_error(401, "Session token header required")
                    return
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream; charset=utf-8")
                self.send_header("Cache-Control", "no-cache")
                self._send_security_headers()
                self.send_header("Connection", "keep-alive")
                self.end_headers()
                last_sig = ""
                try:
                    while True:
                        payload = build_state_payload(cdir, scope_override=scope_override)
                        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                        if raw != last_sig:
                            self.wfile.write(f"data: {raw}\n\n".encode("utf-8"))
                            self.wfile.flush()
                            last_sig = raw
                        else:
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                        time.sleep(0.6)
                except (BrokenPipeError, ConnectionResetError, OSError):
                    return
            self.send_error(404)

        def do_POST(self) -> None:
            if not self._valid_loopback_host():
                self.send_error(403, "Loopback host only")
                return
            parsed = urlparse(self.path)
            path = parsed.path
            # 1. Single-use POST /launch stores session_token into port-isolated sessionStorage & redirects to /
            if path == "/launch":
                try:
                    length = int(self.headers.get("Content-Length") or "0")
                except ValueError:
                    self.send_error(400)
                    return
                if length <= 0 or length > 2048:
                    self.send_error(400)
                    return
                form = parse_qs(self.rfile.read(length).decode("utf-8", errors="replace"))
                cand = (form.get("token") or [""])[0]
                if not self._redeem_launch_token(cand):
                    self.send_error(401, "Launch token invalid, expired, or already used")
                    return
                self._serve_html(bootstrap_html_bytes)
                return
            # 2. Local-user-only POST /api/relaunch (authenticated by 0600 companion.json control_secret)
            # mints a fresh 60s single-use launch token so `vagaa-hud desktop --open` can reopen an existing window!
            if path == "/api/relaunch":
                if not self._has_valid_control_header():
                    self.send_error(403, "Control secret required")
                    return
                req_scope = self.headers.get("X-HUD-Scope")
                if req_scope is not None:
                    norm_req = req_scope.strip() or None
                    if norm_req != scope_override:
                        self.send_error(409, "Companion scope mismatch")
                        return
                fresh = self._mint_launch_token()
                launcher = write_launcher_html(cdir, self._server_port(), fresh, scope_override=scope_override)
                with launch_lock:
                    owned_launchers.add(launcher)
                self._send_json(
                    200,
                    {
                        "launcher": str(launcher),
                        "file_url": launcher.resolve().as_uri(),
                        "scope_override": scope_override,
                        "port": self._server_port(),
                        "pid": os.getpid(),
                    },
                )
                return
            # 2b. Local-user-only POST /api/ping & /api/shutdown (authenticated by 0600 control_secret)
            if path in ("/api/ping", "/api/shutdown"):
                if not self._has_valid_control_header():
                    self.send_error(403, "Control secret required")
                    return
                req_scope = self.headers.get("X-HUD-Scope")
                if req_scope is not None:
                    norm_req = req_scope.strip() or None
                    if norm_req != scope_override:
                        self.send_error(409, "Companion scope mismatch")
                        return
                if path == "/api/ping":
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "pid": os.getpid(),
                            "port": self._server_port(),
                            "scope_override": scope_override,
                        },
                    )
                    return
                def _delayed_shutdown(srv_ref: Any) -> None:
                    time.sleep(0.02)
                    srv_ref.shutdown()

                threading.Thread(target=_delayed_shutdown, args=(self.server,), daemon=True).start()
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "stopping": True,
                        "pid": os.getpid(),
                        "port": self._server_port(),
                        "scope_override": scope_override,
                    },
                )
                return
            if not self._valid_origin():
                self.send_error(403, "Cross-origin refused")
                return
            if not self._has_valid_session_header():
                self.send_error(403, "Invalid HUD session token")
                return
            if path != "/api/mode":
                self.send_error(404)
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                self.send_error(400)
                return
            if length <= 0 or length > 4096:
                self.send_error(400)
                return
            try:
                body = json.loads(self.rfile.read(length).decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self.send_error(400)
                return
            if not isinstance(body, dict):
                self.send_error(400)
                return
            lock_dir = model.scope_dir(cdir, scope_override, create=True) if scope_override else cdir
            with model.publish_lock(lock_dir):
                try:
                    new_cfg = model.save_mode(
                        mode=body.get("mode"),
                        auto_reveal=body.get("auto_reveal"),
                        theme=body.get("theme"),
                        cache_dir=cdir,
                        scope=scope_override,
                    )
                except ValueError as exc:
                    self._send_json(400, {"error": str(exc)})
                    return
                sc = scope_override or model.load_active_scope_id(cdir)
                if sc:
                    sdir = model.scope_dir(cdir, sc, create=True)
                    if sdir == lock_dir:
                        render.write_rendered_artifacts(
                            model.load_snapshot(cdir, scope=sc),
                            cache_dir=cdir,
                            scope=sc,
                            mode_cfg=new_cfg,
                            rerender=True,
                        )
                    else:
                        with model.publish_lock(sdir):
                            render.write_rendered_artifacts(
                                model.load_snapshot(cdir, scope=sc),
                                cache_dir=cdir,
                                scope=sc,
                                mode_cfg=new_cfg,
                                rerender=True,
                            )
                else:
                    render.write_idle_bootstrap_artifacts(cdir, mode_cfg=new_cfg)
            self._send_json(200, build_state_payload(cdir, scope_override=scope_override))

    srv = _ThreadingHTTPServer(("127.0.0.1", port), Handler)
    srv.control_secret = control_secret  # type: ignore[attr-defined]
    srv.owned_launchers = owned_launchers  # type: ignore[attr-defined]
    srv.launch_lock = launch_lock  # type: ignore[attr-defined]
    return (srv, initial_tok)


def write_launcher_html(
    cache_dir: Path,
    port: int,
    launch_token: str,
    *,
    scope_override: str | None = None,
) -> Path:
    """Write a unique scope-isolated 0600 local auto-POST HTML file so instances never delete each other's launchers."""
    prefix = _launcher_prefix(scope_override)
    # Prune old launcher files (> 120s) ONLY within this scope's prefix
    now = time.time()
    for old in cache_dir.glob(f"{prefix}*.html"):
        try:
            if now - old.stat().st_mtime > 120:
                old.unlink()
        except OSError:
            pass
    launcher = cache_dir / f"{prefix}{secrets.token_hex(6)}.html"
    doc = (
        "<!DOCTYPE html><html><head><meta charset='utf-8'><title>Opening vagaa-media HUD…</title></head>"
        f"<body><form id='f' method='POST' action='http://127.0.0.1:{port}/launch'>"
        f"<input type='hidden' name='token' value='{launch_token}'/></form>"
        "<script>document.getElementById('f').submit();</script></body></html>\n"
    )
    model.atomic_write_text(launcher, doc, mode=0o600)
    return launcher


STATE_ABSENT = "ABSENT"
STATE_DEAD_STALE = "DEAD_STALE"
STATE_ALIVE = "ALIVE"
STATE_UNKNOWN_BUSY = "UNKNOWN_BUSY"


def _validate_registry_pid(raw_pid: Any) -> int | None:
    if isinstance(raw_pid, bool) or not isinstance(raw_pid, int) or raw_pid <= 1:
        return None
    return raw_pid


def _validate_registry_port(raw_port: Any) -> int | None:
    if isinstance(raw_port, bool) or not isinstance(raw_port, int) or raw_port <= 0 or raw_port > 65535:
        return None
    return raw_port


def _read_registry_state(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
) -> tuple[str, Path, dict[str, Any] | None]:
    """Classify scope registry file as `('absent'|'invalid'|'valid', resolved_cdir, doc_or_None)`."""
    cdir = (cache_dir or model.default_cache_dir()).expanduser().resolve()
    reg_path = _registry_path(cdir, scope_override)
    try:
        os.lstat(reg_path)
    except FileNotFoundError:
        return ("absent", cdir, None)
    except OSError:
        return ("invalid", cdir, None)
    raw = model.read_regular_file(reg_path, max_bytes=4096)
    if not raw:
        return ("invalid", cdir, None)
    try:
        doc = json.loads(raw)
        if not isinstance(doc, dict):
            return ("invalid", cdir, None)
        if doc.get("scope_override") != scope_override:
            return ("invalid", cdir, None)
        pid = _validate_registry_pid(doc.get("pid"))
        port = _validate_registry_port(doc.get("port"))
        secret = doc.get("control_secret")
        if pid is None or port is None or not isinstance(secret, str) or not secret:
            return ("invalid", cdir, None)
        return ("valid", cdir, doc)
    except (ValueError, KeyError, TypeError):
        return ("invalid", cdir, None)


def _read_registry_doc(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
) -> tuple[Path, dict[str, Any] | None]:
    state, cdir, doc = _read_registry_state(cache_dir, scope_override=scope_override)
    return (cdir, doc if state == "valid" else None)


def _validate_launcher_path(
    cdir: Path,
    raw_launcher: Any,
    *,
    scope_override: str | None = None,
) -> Path | None:
    if not isinstance(raw_launcher, str) or not raw_launcher:
        return None
    raw_lp = Path(raw_launcher)
    if raw_lp.is_symlink():
        return None
    try:
        lp = raw_lp.resolve()
    except OSError:
        return None
    if lp.parent == cdir and lp.name.startswith(_launcher_prefix(scope_override)) and lp.is_file():
        return lp
    return None


def _is_pid_alive(pid: int) -> bool:
    """Check whether a local PID is still alive (excluding exited Z/X zombies) without sending signals."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 1:
        return False
    proc_root = Path("/proc")
    if proc_root.is_dir():
        pdir = proc_root / str(pid)
        if not pdir.exists():
            return False
        try:
            stat_txt = (pdir / "stat").read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen != -1:
                fields = stat_txt[rparen + 1 :].split()
                if fields and fields[0] in ("Z", "X", "x"):
                    return False
        except OSError:
            return pdir.exists()
        return True
    try:
        res = subprocess.run(
            ["ps", "-p", str(pid), "-o", "pid=,stat="],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=1.5,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    if res.returncode != 0:
        return False
    for line in res.stdout.splitlines():
        parts = line.split()
        if parts and parts[0] == str(pid):
            st = parts[1] if len(parts) >= 2 else ""
            if st and st[0] in ("Z", "X"):
                return False
            return True
    return False


def _record_pid_alive(reg_pid: int) -> bool:
    return (not isinstance(reg_pid, bool)) and isinstance(reg_pid, int) and reg_pid > 1 and reg_pid != os.getpid() and _is_pid_alive(reg_pid)


def _control_post(
    port: int,
    secret: str,
    endpoint: str,
    *,
    scope_override: str | None = None,
    timeout_s: float = 2.0,
) -> tuple[dict[str, Any] | None, int | None, str]:
    """POST a loopback control endpoint and return structured `(doc, status_code, error_kind)`.

    `error_kind` distinguishes:
      - `""`: HTTP 200 with valid JSON matching `scope_override`
      - `"404_legacy"`: HTTP 404 (older companion missing `/api/shutdown` or `/api/ping`)
      - `"http_error"`: other non-200 HTTP response (including 0b05f6f's 403 on unknown POST paths)
      - `"connection_refused"`: loopback port is not accepting connections
      - `"timeout"`: request timed out
      - `"scope_mismatch"` / `"invalid_response"` / `"network_error"`: other failures
    """
    import urllib.error
    import urllib.request

    class _NoRedir(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
            return None

    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedir())
    req = urllib.request.Request(
        f"http://127.0.0.1:{port}{endpoint}",
        data=b"{}",
        headers={
            "X-HUD-Control": secret,
            "X-HUD-Scope": scope_override or "",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    try:
        with opener.open(req, timeout=timeout_s) as resp:
            code = getattr(resp, "status", 200)
            if code != 200:
                return (None, int(code), "404_legacy" if int(code) == 404 else "http_error")
            out = json.loads(resp.read(4096).decode("utf-8"))
            if not isinstance(out, dict):
                return (None, 200, "invalid_response")
            if ("scope_override" not in out) or (out.get("scope_override") != scope_override):
                return (None, 200, "scope_mismatch")
            return (out, 200, "")
    except urllib.error.HTTPError as exc:
        code = int(exc.code)
        try:
            exc.close()
        except Exception:
            pass
        return (None, code, "404_legacy" if code == 404 else "http_error")
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, ConnectionRefusedError) or getattr(reason, "errno", None) == errno.ECONNREFUSED:
            return (None, None, "connection_refused")
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            return (None, None, "timeout")
        return (None, None, "network_error")
    except ConnectionRefusedError:
        return (None, None, "connection_refused")
    except (TimeoutError, socket.timeout):
        return (None, None, "timeout")
    except OSError as exc:
        if exc.errno == errno.ECONNREFUSED:
            return (None, None, "connection_refused")
        return (None, None, "network_error")
    except ValueError:
        return (None, None, "invalid_response")


def relaunch_companion_record(
    cache_dir: Path,
    doc: dict[str, Any],
    *,
    scope_override: str | None = None,
    timeout_s: float = 2.0,
) -> tuple[dict[str, Any] | None, int | None, str]:
    """Mint a fresh one-time launcher via authenticated POST /api/relaunch against a specific registry record."""
    cdir = cache_dir.expanduser().resolve()
    port = int(doc["port"])
    secret = str(doc["control_secret"])
    out, status_code, err_kind = _control_post(
        port, secret, "/api/relaunch", scope_override=scope_override, timeout_s=timeout_s
    )
    if not out:
        return (None, status_code, err_kind or "relaunch_failed")
    lp = _validate_launcher_path(cdir, out.get("launcher"), scope_override=scope_override)
    if lp is None:
        return (None, status_code, "invalid_launcher")
    return (
        {
            "file_url": lp.as_uri(),
            "launcher": str(lp),
            "port": int(out.get("port") or port),
            "pid": int(out.get("pid") or doc.get("pid") or 0),
            "scope_override": scope_override,
        },
        status_code,
        "",
    )


def inspect_existing_companion(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
    demo: bool = False,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Explicit 4-state discovery state machine: ABSENT / DEAD_STALE / ALIVE / UNKNOWN_BUSY.

    - `ABSENT`: no registry file exists for this scope.
    - `DEAD_STALE`: registry exists, `/api/ping` returns `connection_refused` AND registered PID is confirmed dead.
    - `ALIVE`: `/api/ping` returns 200 OK, OR legacy server (e.g. 0b05f6f returning 403/404 on `/api/ping`)
      succeeds authenticated `/api/relaunch` (`legacy=True`).
    - `UNKNOWN_BUSY`: registry exists and original instance CANNOT be proven exited (live PID, timeout,
      auth failure, scope mismatch, invalid/corrupt registry, etc.). Callers MUST NOT spawn a new instance
      or overwrite/delete the registry when `state == STATE_UNKNOWN_BUSY`.
    """
    eff_scope = "demo" if (demo and scope_override is None) else scope_override
    reg_state, cdir, doc = _read_registry_state(cache_dir, scope_override=eff_scope)
    if reg_state == "absent":
        return {
            "state": STATE_ABSENT,
            "running": False,
            "legacy": False,
            "scope_override": eff_scope,
            "reason": "absent",
        }
    if reg_state != "valid" or doc is None:
        return {
            "state": STATE_UNKNOWN_BUSY,
            "running": False,
            "legacy": False,
            "scope_override": eff_scope,
            "reason": "invalid_registry",
        }

    port = _validate_registry_port(doc.get("port"))
    reg_pid = _validate_registry_pid(doc.get("pid"))
    secret = doc.get("control_secret")
    if port is None or reg_pid is None or not isinstance(secret, str) or not secret:
        return {
            "state": STATE_UNKNOWN_BUSY,
            "running": False,
            "legacy": False,
            "scope_override": eff_scope,
            "reason": "invalid_registry",
        }
    out, status_code, err_kind = _control_post(
        port, secret, "/api/ping", scope_override=eff_scope, timeout_s=timeout_s
    )
    if out is not None and out.get("ok"):
        out_pid = _validate_registry_pid(out.get("pid")) or reg_pid
        out_port = _validate_registry_port(out.get("port")) or port
        return {
            "state": STATE_ALIVE,
            "running": True,
            "legacy": False,
            "pid": out_pid,
            "port": out_port,
            "launcher": str(doc.get("launcher") or ""),
            "scope_override": eff_scope,
            "registry": doc,
            "reason": "ping_ok",
        }

    if err_kind == "connection_refused":
        if not _record_pid_alive(reg_pid):
            return {
                "state": STATE_DEAD_STALE,
                "running": False,
                "legacy": False,
                "pid": reg_pid,
                "port": port,
                "scope_override": eff_scope,
                "registry": doc,
                "reason": "connection_refused_dead_pid",
            }
        return {
            "state": STATE_UNKNOWN_BUSY,
            "running": False,
            "legacy": False,
            "pid": reg_pid,
            "port": port,
            "scope_override": eff_scope,
            "registry": doc,
            "reason": "process_alive_connection_refused",
        }

    # Baseline 0b05f6f POST handler checks X-HUD-Token before unknown-path 404, so /api/ping returns 403
    # (while other older builds may return 404). Serialize cold probes under `companion_lifecycle_lock` and
    # re-read registry + `legacy-ok.json` inside the lock so concurrent `--status` polls NEVER exhaust the
    # legacy server's 8-token launch queue!
    if status_code in (403, 404):
        def _cached_legacy_hit(c_pid: int, c_port: int, c_sec: str, c_code: int) -> dict[str, Any] | None:
            hit_disk = _load_legacy_probe_ok(
                cdir,
                eff_scope,
                pid=c_pid,
                port=c_port,
                control_secret=c_sec,
                status_code=c_code,
            )
            hit_mem = (not hit_disk) and _is_legacy_probe_mem_ok(
                cdir,
                eff_scope,
                pid=c_pid,
                port=c_port,
                control_secret=c_sec,
                status_code=c_code,
            )
            if (hit_disk or hit_mem) and _is_pid_alive(c_pid):
                res_hit: dict[str, Any] = {
                    "state": STATE_ALIVE,
                    "running": True,
                    "legacy": True,
                    "pid": c_pid,
                    "port": c_port,
                    "launcher": str(doc.get("launcher") or ""),
                    "scope_override": eff_scope,
                    "registry": doc,
                    "reason": f"legacy_cached_ok_http_{c_code}",
                    "status_code": c_code,
                }
                if hit_mem:
                    res_hit["legacy_cache_unwritable"] = True
                return res_hit
            return None

        fast_hit = _cached_legacy_hit(reg_pid, port, secret, int(status_code))
        if fast_hit is not None:
            return fast_hit

        try:
            lock_cm = companion_lifecycle_lock(cdir, eff_scope)
            lock_cm.__enter__()
        except OSError:
            _mark_legacy_cache_unwritable(cdir, eff_scope)
            return {
                "state": STATE_UNKNOWN_BUSY,
                "running": False,
                "legacy": False,
                "pid": reg_pid,
                "port": port,
                "scope_override": eff_scope,
                "registry": doc,
                "reason": "legacy_probe_cache_unwritable",
                "status_code": status_code,
            }
        try:
            # Re-read registry + cache AFTER acquiring per-scope lifecycle lock
            cur_reg_state, cur_cdir, cur_doc = _read_registry_state(cdir, scope_override=eff_scope)
            if cur_reg_state == "absent":
                return {
                    "state": STATE_ABSENT,
                    "running": False,
                    "legacy": False,
                    "scope_override": eff_scope,
                    "reason": "absent",
                }
            if cur_reg_state != "valid" or cur_doc is None:
                return {
                    "state": STATE_UNKNOWN_BUSY,
                    "running": False,
                    "legacy": False,
                    "scope_override": eff_scope,
                    "reason": "invalid_registry",
                }
            cdir = cur_cdir
            doc = cur_doc
            cur_port = _validate_registry_port(doc.get("port"))
            cur_pid = _validate_registry_pid(doc.get("pid"))
            cur_secret = doc.get("control_secret")
            if cur_port is None or cur_pid is None or not isinstance(cur_secret, str) or not cur_secret:
                return {
                    "state": STATE_UNKNOWN_BUSY,
                    "running": False,
                    "legacy": False,
                    "scope_override": eff_scope,
                    "reason": "invalid_registry",
                }
            eff_code = int(status_code)
            if (cur_pid, cur_port, cur_secret) != (reg_pid, port, secret):
                reg_pid, port, secret = cur_pid, cur_port, cur_secret
                re_out, re_pcode, re_perr = _control_post(
                    port, secret, "/api/ping", scope_override=eff_scope, timeout_s=timeout_s
                )
                if re_out is not None and re_out.get("ok") is True:
                    out_pid = _validate_registry_pid(re_out.get("pid")) or reg_pid
                    out_port = _validate_registry_port(re_out.get("port")) or port
                    return {
                        "state": STATE_ALIVE,
                        "running": True,
                        "legacy": False,
                        "pid": out_pid,
                        "port": out_port,
                        "launcher": str(doc.get("launcher") or ""),
                        "scope_override": eff_scope,
                        "registry": doc,
                        "reason": "ping_ok",
                    }
                if re_perr == "connection_refused":
                    if not _record_pid_alive(reg_pid):
                        return {
                            "state": STATE_DEAD_STALE,
                            "running": False,
                            "legacy": False,
                            "pid": reg_pid,
                            "port": port,
                            "scope_override": eff_scope,
                            "registry": doc,
                            "reason": "connection_refused_dead_pid",
                        }
                    return {
                        "state": STATE_UNKNOWN_BUSY,
                        "running": False,
                        "legacy": False,
                        "pid": reg_pid,
                        "port": port,
                        "scope_override": eff_scope,
                        "registry": doc,
                        "reason": "process_alive_connection_refused",
                    }
                if re_pcode not in (403, 404):
                    return {
                        "state": STATE_UNKNOWN_BUSY,
                        "running": False,
                        "legacy": False,
                        "pid": reg_pid,
                        "port": port,
                        "scope_override": eff_scope,
                        "registry": doc,
                        "reason": re_perr or "unknown_error",
                        "status_code": re_pcode,
                    }
                eff_code = int(re_pcode)

            locked_hit = _cached_legacy_hit(reg_pid, port, secret, eff_code)
            if locked_hit is not None:
                return locked_hit

            if _is_legacy_cache_unwritable(cdir, eff_scope):
                return {
                    "state": STATE_UNKNOWN_BUSY,
                    "running": False,
                    "legacy": False,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": eff_scope,
                    "registry": doc,
                    "reason": "legacy_probe_cache_unwritable",
                    "status_code": eff_code,
                }

            re_info, re_status, re_err = relaunch_companion_record(
                cdir, doc, scope_override=eff_scope, timeout_s=timeout_s
            )
            if re_info is not None:
                re_pid = _validate_registry_pid(re_info.get("pid")) or reg_pid
                re_port = _validate_registry_port(re_info.get("port")) or port
                wrote = _save_legacy_probe_ok(
                    cdir,
                    eff_scope,
                    pid=re_pid,
                    port=re_port,
                    control_secret=secret,
                    status_code=eff_code,
                )
                if not wrote:
                    _mark_legacy_cache_unwritable(
                        cdir,
                        eff_scope,
                        verified_identities=(
                            (re_pid, re_port, secret, eff_code),
                            (reg_pid, port, secret, eff_code),
                        ),
                    )
                out_alive: dict[str, Any] = {
                    "state": STATE_ALIVE,
                    "running": True,
                    "legacy": True,
                    "pid": re_pid,
                    "port": re_port,
                    "launcher": str(re_info["launcher"]),
                    "file_url": str(re_info["file_url"]),
                    "scope_override": eff_scope,
                    "registry": doc,
                    "reason": f"legacy_relaunch_ok_http_{eff_code}",
                    "status_code": eff_code,
                }
                if not wrote:
                    out_alive["legacy_cache_unwritable"] = True
                return out_alive
            if re_err == "connection_refused":
                if not _record_pid_alive(reg_pid):
                    return {
                        "state": STATE_DEAD_STALE,
                        "running": False,
                        "legacy": False,
                        "pid": reg_pid,
                        "port": port,
                        "scope_override": eff_scope,
                        "registry": doc,
                        "reason": "connection_refused_dead_pid",
                    }
                return {
                    "state": STATE_UNKNOWN_BUSY,
                    "running": False,
                    "legacy": False,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": eff_scope,
                    "registry": doc,
                    "reason": "process_alive_connection_refused",
                }
            if re_status == 403:
                return {
                    "state": STATE_UNKNOWN_BUSY,
                    "running": False,
                    "legacy": False,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": eff_scope,
                    "registry": doc,
                    "reason": "auth_failed",
                    "status_code": 403,
                }
            return {
                "state": STATE_UNKNOWN_BUSY,
                "running": False,
                "legacy": False,
                "pid": reg_pid,
                "port": port,
                "scope_override": eff_scope,
                "registry": doc,
                "reason": re_err or f"http_{eff_code}",
                "status_code": re_status if re_status is not None else eff_code,
            }
        finally:
            lock_cm.__exit__(None, None, None)

    return {
        "state": STATE_UNKNOWN_BUSY,
        "running": False,
        "legacy": False,
        "pid": reg_pid,
        "port": port,
        "scope_override": eff_scope,
        "registry": doc,
        "reason": err_kind or "unknown_error",
        "status_code": status_code,
    }


def ping_companion(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
) -> dict[str, Any] | None:
    """Verify whether a companion matching `scope_override` is alive (supports both current & legacy 0b05f6f servers)."""
    insp = inspect_existing_companion(cache_dir, scope_override=scope_override)
    if insp.get("state") != STATE_ALIVE:
        return None
    return {
        "running": True,
        "pid": int(insp.get("pid") or 0),
        "port": int(insp.get("port") or 0),
        "launcher": str(insp.get("launcher") or ""),
        "scope_override": scope_override,
        "legacy": bool(insp.get("legacy")),
    }


def stop_companion_record(
    cache_dir: Path,
    doc: dict[str, Any],
    *,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
) -> dict[str, Any]:
    """Gracefully stop a specific registered companion record (caller must hold `companion_lifecycle_lock`)."""
    cdir = cache_dir.expanduser().resolve()
    port = _validate_registry_port(doc.get("port") if isinstance(doc, dict) else None)
    reg_pid = _validate_registry_pid(doc.get("pid") if isinstance(doc, dict) else None)
    secret = doc.get("control_secret") if isinstance(doc, dict) else None
    if port is None or reg_pid is None or not isinstance(secret, str) or not secret:
        return {
            "stopped": False,
            "was_running": True,
            "shutdown_accepted": False,
            "pid": reg_pid or 0,
            "port": port or 0,
            "scope_override": scope_override,
            "error": "invalid_registry",
        }
    out, status_code, err_kind = _control_post(port, secret, "/api/shutdown", scope_override=scope_override)
    if out is None:
        if err_kind == "connection_refused":
            if not _record_pid_alive(reg_pid):
                _cleanup_companion_registry_if_owner(cdir, secret, scope_override=scope_override)
                return {
                    "stopped": False,
                    "was_running": False,
                    "shutdown_accepted": False,
                    "cleaned_stale": True,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": scope_override,
                }
            return {
                "stopped": False,
                "was_running": True,
                "shutdown_accepted": False,
                "pid": reg_pid,
                "port": port,
                "scope_override": scope_override,
                "error": "process_alive_connection_refused",
            }
        # Baseline 0b05f6f returns 403 on /api/shutdown (session header checked before path match);
        # other older builds return 404. Reuse verified legacy cache or probe /api/relaunch to classify accurately!
        if status_code in (403, 404):
            cached_leg = (
                _load_legacy_probe_ok(
                    cdir,
                    scope_override,
                    pid=reg_pid,
                    port=port,
                    control_secret=secret,
                    status_code=int(status_code),
                )
                or _is_legacy_probe_mem_ok(
                    cdir,
                    scope_override,
                    pid=reg_pid,
                    port=port,
                    control_secret=secret,
                    status_code=int(status_code),
                )
            )
            if cached_leg and _is_pid_alive(reg_pid):
                return {
                    "stopped": False,
                    "was_running": True,
                    "shutdown_accepted": False,
                    "legacy": True,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": scope_override,
                    "error": "legacy_unsupported_shutdown",
                    "status_code": status_code,
                }
            if _is_legacy_cache_unwritable(cdir, scope_override):
                return {
                    "stopped": False,
                    "was_running": True,
                    "shutdown_accepted": False,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": scope_override,
                    "error": "legacy_probe_cache_unwritable",
                    "status_code": status_code,
                }
            re_info, re_status, re_err = relaunch_companion_record(cdir, doc, scope_override=scope_override)
            if re_info is not None:
                re_pid = _validate_registry_pid(re_info.get("pid")) or reg_pid
                re_port = _validate_registry_port(re_info.get("port")) or port
                wrote = _save_legacy_probe_ok(
                    cdir,
                    scope_override,
                    pid=re_pid,
                    port=re_port,
                    control_secret=secret,
                    status_code=int(status_code),
                )
                if not wrote:
                    _mark_legacy_cache_unwritable(
                        cdir,
                        scope_override,
                        verified_identities=(
                            (re_pid, re_port, secret, int(status_code)),
                            (reg_pid, port, secret, int(status_code)),
                        ),
                    )
                return {
                    "stopped": False,
                    "was_running": True,
                    "shutdown_accepted": False,
                    "legacy": True,
                    "pid": re_pid,
                    "port": re_port,
                    "scope_override": scope_override,
                    "error": "legacy_unsupported_shutdown",
                    "status_code": status_code,
                }
            if re_err == "connection_refused" and not _record_pid_alive(reg_pid):
                _cleanup_companion_registry_if_owner(cdir, secret, scope_override=scope_override)
                return {
                    "stopped": False,
                    "was_running": False,
                    "shutdown_accepted": False,
                    "cleaned_stale": True,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": scope_override,
                }
            if re_status == 403:
                return {
                    "stopped": False,
                    "was_running": True,
                    "shutdown_accepted": False,
                    "pid": reg_pid,
                    "port": port,
                    "scope_override": scope_override,
                    "error": "auth_failed",
                    "status_code": 403,
                }
            return {
                "stopped": False,
                "was_running": True,
                "shutdown_accepted": False,
                "pid": reg_pid,
                "port": port,
                "scope_override": scope_override,
                "error": re_err or "http_error",
                "status_code": re_status if re_status is not None else status_code,
            }
        # Preserve registry on timeout, http_error, scope_mismatch, or network_error!
        return {
            "stopped": False,
            "was_running": True,
            "shutdown_accepted": False,
            "pid": reg_pid,
            "port": port,
            "scope_override": scope_override,
            "error": err_kind or "shutdown_failed",
            "status_code": status_code,
        }

    resp_ok = out.get("ok") is True
    resp_stopping = out.get("stopping") is True
    resp_pid = _validate_registry_pid(out.get("pid"))
    resp_port = _validate_registry_port(out.get("port"))
    resp_scope_valid = ("scope_override" in out) and (out.get("scope_override") == scope_override)
    if (
        not resp_ok
        or not resp_stopping
        or resp_pid != reg_pid
        or resp_port != port
        or not resp_scope_valid
    ):
        return {
            "stopped": False,
            "was_running": True,
            "shutdown_accepted": False,
            "pid": reg_pid,
            "port": port,
            "scope_override": scope_override,
            "error": "invalid_shutdown_response",
            "status_code": status_code,
        }

    pid = resp_pid
    reg_path = _registry_path(cdir, scope_override)
    in_same_process = pid == os.getpid()
    deadline = time.monotonic() + max(0.5, float(timeout_s))
    while time.monotonic() < deadline:
        reg_gone = not reg_path.exists()
        ping_out, _p_code, ping_err = _control_post(port, secret, "/api/ping", scope_override=scope_override, timeout_s=0.25)
        pid_exited = (not in_same_process) and (pid <= 1 or not _is_pid_alive(pid))
        if ping_out is None and ping_err == "connection_refused":
            if (in_same_process and reg_gone) or pid_exited:
                if not reg_gone:
                    _cleanup_companion_registry_if_owner(cdir, secret, scope_override=scope_override)
                return {
                    "stopped": True,
                    "was_running": True,
                    "shutdown_accepted": True,
                    "pid": pid,
                    "port": port,
                    "scope_override": scope_override,
                }
        time.sleep(0.05)

    ping_out, _p_code, ping_err = _control_post(port, secret, "/api/ping", scope_override=scope_override, timeout_s=0.25)
    reg_gone = not reg_path.exists()
    pid_exited = (not in_same_process) and (pid <= 1 or not _is_pid_alive(pid))
    if ping_out is None and ping_err == "connection_refused" and ((in_same_process and reg_gone) or pid_exited):
        if not reg_gone:
            _cleanup_companion_registry_if_owner(cdir, secret, scope_override=scope_override)
        return {
            "stopped": True,
            "was_running": True,
            "shutdown_accepted": True,
            "pid": pid,
            "port": port,
            "scope_override": scope_override,
        }
    still_serving = bool(ping_out is not None and ping_out.get("ok") is True)
    return {
        "stopped": False,
        "was_running": True,
        "shutdown_accepted": not still_serving,
        "pid": pid,
        "port": port,
        "scope_override": scope_override,
        "error": "shutdown_timeout",
    }


def stop_companion(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
    timeout_s: float = 3.5,
    _locked: bool = False,
) -> dict[str, Any]:
    """Cleanly stop the running companion for `scope_override` without deleting live-process registries."""
    cdir_base = (cache_dir or model.default_cache_dir()).expanduser()

    def _do_stop() -> dict[str, Any]:
        reg_state, cdir, doc = _read_registry_state(cdir_base, scope_override=scope_override)
        if reg_state == "absent":
            return {"stopped": False, "was_running": False, "scope_override": scope_override}
        if reg_state != "valid" or doc is None:
            return {
                "stopped": False,
                "was_running": True,
                "scope_override": scope_override,
                "error": "invalid_registry",
            }
        return stop_companion_record(cdir, doc, scope_override=scope_override, timeout_s=timeout_s)

    if _locked:
        return _do_stop()
    with companion_lifecycle_lock(cdir_base, scope_override):
        return _do_stop()


def try_relaunch_existing_info(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
) -> dict[str, Any] | None:
    """Relaunch existing loopback companion ONLY if its registered scope_override matches; return metadata."""
    cdir, doc = _read_registry_doc(cache_dir, scope_override=scope_override)
    if not doc:
        return None
    info, _status, _err = relaunch_companion_record(cdir, doc, scope_override=scope_override)
    return info


def try_relaunch_existing(
    cache_dir: Path | None = None,
    *,
    scope_override: str | None = None,
) -> str | None:
    """Relaunch existing loopback companion ONLY if its registered scope_override matches."""
    info = try_relaunch_existing_info(cache_dir, scope_override=scope_override)
    return str(info["file_url"]) if info else None


def _registry_lock_dir(cache_dir: Path, scope_override: str | None = None) -> Path:
    if scope_override:
        sc = model.validate_scope_id(scope_override)
        if not sc:
            raise ValueError(f"Invalid scope_override: {scope_override!r}")
        return model.scope_dir(cache_dir, sc, create=True)
    return model.ensure_secure_dir(cache_dir)


def _write_companion_registry(
    cache_dir: Path,
    payload: dict[str, Any],
    *,
    scope_override: str | None = None,
) -> Path:
    reg_path = _registry_path(cache_dir, scope_override)
    lock_dir = _registry_lock_dir(cache_dir, scope_override)
    with model.publish_lock(lock_dir):
        model.atomic_write_text(reg_path, json.dumps(payload) + "\n", mode=0o600)
        _clear_legacy_probe_ok(cache_dir, scope_override)
    return reg_path


def _cleanup_companion_registry_if_owner(
    cache_dir: Path,
    control_secret: str,
    *,
    scope_override: str | None = None,
) -> bool:
    """Atomically read + compare control_secret + unlink under the SAME scope lock used for writes."""
    reg_path = _registry_path(cache_dir, scope_override)
    lock_dir = _registry_lock_dir(cache_dir, scope_override)
    try:
        with model.publish_lock(lock_dir):
            cur_reg_raw = model.read_regular_file(reg_path, max_bytes=4096)
            cur_reg = json.loads(cur_reg_raw) if cur_reg_raw else None
            if isinstance(cur_reg, dict) and cur_reg.get("control_secret") == control_secret:
                os.unlink(reg_path)
                _clear_legacy_probe_ok(cache_dir, scope_override)
                return True
    except (OSError, ValueError):
        pass
    return False


def shutdown_bound_server(srv: _ThreadingHTTPServer, serve_thread: threading.Thread | None = None) -> None:
    """Cleanly stop a bound companion HTTP server, close its socket, and unlink all owned launcher files."""
    try:
        if serve_thread is not None and serve_thread.is_alive():
            srv.shutdown()
            serve_thread.join(timeout=2.0)
    except Exception:
        pass
    try:
        srv.server_close()
    except Exception:
        pass
    launch_lock = getattr(srv, "launch_lock", None)
    owned = getattr(srv, "owned_launchers", None)
    if launch_lock is not None and owned is not None:
        with launch_lock:
            to_remove = list(owned)
        for lf in to_remove:
            try:
                if lf.exists() and not lf.is_symlink():
                    lf.unlink()
            except OSError:
                pass


def start_bound_server_ready(
    *,
    cache_dir: Path | None = None,
    port: int = DEFAULT_PORT,
    scope_override: str | None = None,
) -> tuple[_ThreadingHTTPServer, threading.Thread, dict[str, Any], str]:
    """Bind server, mint initial launcher, start daemon serve thread, and verify loopback `/api/ping` is live."""
    srv, launch_token = create_server(cache_dir=cache_dir, port=port, scope_override=scope_override)
    serve_thread: threading.Thread | None = None
    try:
        actual_port = int(srv.server_address[1])
        control_secret = str(getattr(srv, "control_secret", ""))
        cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
        launcher = write_launcher_html(cdir, actual_port, launch_token, scope_override=scope_override)
        with srv.launch_lock:  # type: ignore[attr-defined]
            srv.owned_launchers.add(launcher)  # type: ignore[attr-defined]
        file_url = launcher.resolve().as_uri()
        record: dict[str, Any] = {
            "pid": os.getpid(),
            "port": actual_port,
            "launcher": str(launcher),
            "control_secret": control_secret,
            "scope_override": scope_override,
        }
        serve_thread = threading.Thread(
            target=srv.serve_forever,
            kwargs={"poll_interval": 0.15},
            daemon=True,
        )
        serve_thread.start()
        ping_out, _code, _err = _control_post(
            actual_port, control_secret, "/api/ping", scope_override=scope_override, timeout_s=1.5
        )
        if not ping_out or not ping_out.get("ok"):
            raise RuntimeError(f"伴生暗房服务未能在 127.0.0.1:{actual_port} 响应就绪探针")
        return (srv, serve_thread, record, file_url)
    except BaseException:
        shutdown_bound_server(srv, serve_thread)
        raise


def wait_and_cleanup_server(
    srv: _ThreadingHTTPServer,
    serve_thread: threading.Thread,
    cache_dir: Path,
    control_secret: str,
    *,
    scope_override: str | None = None,
    on_ready: Any = None,
    file_url: str = "",
) -> int:
    """Wait for an already-live server thread until SIGINT/SIGTERM/shutdown, then clean up safely."""
    cdir = model.ensure_secure_dir(cache_dir)
    prev_sigterm = None
    if threading.current_thread() is threading.main_thread():
        def _handle_sigterm(_signum: int, _frame: Any) -> None:
            threading.Thread(target=srv.shutdown, daemon=True).start()
        prev_sigterm = signal.signal(signal.SIGTERM, _handle_sigterm)
    if callable(on_ready) and file_url:
        on_ready(file_url)
    try:
        while serve_thread.is_alive():
            serve_thread.join(timeout=0.2)
    except KeyboardInterrupt:
        srv.shutdown()
        serve_thread.join(timeout=2.0)
    finally:
        if prev_sigterm is not None and threading.current_thread() is threading.main_thread():
            try:
                signal.signal(signal.SIGTERM, prev_sigterm)
            except (OSError, ValueError):
                pass
        if serve_thread.is_alive():
            srv.shutdown()
            serve_thread.join(timeout=2.0)
        srv.server_close()
        # Hold the exact same scope publish_lock across read + identity compare + conditional unlink
        # so an exiting older or rolled-back instance can NEVER delete another instance's registration!
        _cleanup_companion_registry_if_owner(cdir, control_secret, scope_override=scope_override)
        with srv.launch_lock:  # type: ignore[attr-defined]
            to_remove = list(srv.owned_launchers)  # type: ignore[attr-defined]
        for lf in to_remove:
            try:
                if lf.exists() and not lf.is_symlink():
                    lf.unlink()
            except OSError:
                pass
    return 0


def serve_forever(
    *,
    cache_dir: Path | None = None,
    port: int = DEFAULT_PORT,
    on_ready: Any = None,
    scope_override: str | None = None,
    hold_lock_fd: int | None = None,
) -> int:
    lock_fd_open = (
        hold_lock_fd
        if (isinstance(hold_lock_fd, int) and not isinstance(hold_lock_fd, bool) and hold_lock_fd >= 0)
        else None
    )

    def _release_inherited_lock_fd() -> None:
        nonlocal lock_fd_open
        if lock_fd_open is not None:
            fd_to_close = lock_fd_open
            lock_fd_open = None
            try:
                os.close(fd_to_close)
            except OSError:
                pass

    try:
        cdir = model.ensure_secure_dir(cache_dir or model.default_cache_dir())
        srv, serve_thread, record, file_url = start_bound_server_ready(
            cache_dir=cdir, port=port, scope_override=scope_override
        )
        actual_port = int(record["port"])
        control_secret = str(record["control_secret"])
        launcher = Path(str(record["launcher"]))
        try:
            _write_companion_registry(cdir, record, scope_override=scope_override)
            print(
                f"vagaa-media 伴生暗房浮窗已就绪：127.0.0.1:{actual_port}（一次性启动页 {launcher}，0600 仅本用户可读）",
                flush=True,
            )
        except BaseException:
            shutdown_bound_server(srv, serve_thread)
            _cleanup_companion_registry_if_owner(cdir, control_secret, scope_override=scope_override)
            raise
    finally:
        _release_inherited_lock_fd()

    return wait_and_cleanup_server(
        srv,
        serve_thread,
        cdir,
        control_secret,
        scope_override=scope_override,
        on_ready=on_ready,
        file_url=file_url,
    )
