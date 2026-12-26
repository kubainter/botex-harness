"""Self-contained local-only HTML/CSS/Canvas assets for the Plan 105 BoteX Voice OSD.

Security invariants:
* Zero external network/CDN/font requests — enforced by strict CSP
  (`default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'`).
* All dynamic card fields are rendered via `textContent` (never `innerHTML`)
  to eliminate DOM XSS even on untrusted voice transcripts.
"""

from __future__ import annotations

import html

HUD_CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"


def build_hud_html(*, tts_badge: str = "PIPER") -> str:
    """Return the complete local-only HTML document for the WebView2 Voice OSD."""
    safe_badge = html.escape(str(tts_badge or "PIPER").strip().upper()[:16])
    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy" content="{HUD_CSP}" />
<title>BoteX Assistant HUD</title>
<style>
  :root {{
    --surface: #0b1120;
    --surface-elevated: #0f172a;
    --border: rgba(148, 163, 184, 0.24);
    --border-strong: rgba(51, 65, 85, 0.85);
    --ink: #f8fafc;
    --ink-muted: #94a3b8;
    --ink-body: #cbd5e1;
    --accent: #38bdf8;
    --accent-rgb: 56, 189, 248;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: var(--surface);
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, sans-serif;
    color: var(--ink);
    user-select: none;
    -webkit-user-select: none;
  }}
  .hud-shell {{
    width: 100%;
    height: 100%;
    background: var(--surface);
    display: flex;
    align-items: flex-start;
    justify-content: center;
  }}
  .hud-surface {{
    position: relative;
    width: 100%;
    height: auto;
    background: var(--surface);
    border: none;
    box-shadow: none;
    color: var(--ink);
    overflow: hidden;
    opacity: 1;
    transform: translateY(0) scale(1);
    pointer-events: auto;
    transition:
      opacity 220ms cubic-bezier(0.16, 1, 0.3, 1),
      transform 220ms cubic-bezier(0.16, 1, 0.3, 1),
      border-radius 220ms cubic-bezier(0.16, 1, 0.3, 1),
      padding 220ms cubic-bezier(0.16, 1, 0.3, 1);
  }}
  .hud-surface.hidden {{
    opacity: 0;
    transform: translateY(-10px) scale(0.96);
    pointer-events: none;
    transition:
      opacity 140ms ease-in,
      transform 140ms ease-in;
  }}
  .hud-surface[data-mode="pill"] {{
    border-radius: 8px;
    padding: 8px 14px 8px 10px;
  }}
  .hud-surface[data-mode="card"] {{
    border-radius: 8px;
    padding: 12px 16px;
  }}
  .hud-surface[data-mode="drawer"] {{
    border-radius: 8px;
    padding: 12px 16px;
  }}
  .history-drawer {{
    display: none;
    margin-top: 10px;
    border-top: 1px solid var(--border);
    padding-top: 8px;
    max-height: 320px;
    flex-direction: column;
    gap: 8px;
  }}
  .history-drawer.open {{
    display: flex;
  }}
  .history-list {{
    overflow-y: auto;
    max-height: 220px;
    display: flex;
    flex-direction: column;
    gap: 6px;
    user-select: text;
    -webkit-user-select: text;
  }}
  .history-item {{
    background: var(--surface-elevated);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 6px 8px;
    font-size: 12px;
    line-height: 1.4;
    color: var(--ink-body);
  }}
  .history-item.user {{
    border-color: rgba(56, 189, 248, 0.35);
    color: var(--ink);
  }}
  .history-item pre {{
    background: #020617;
    padding: 6px;
    border-radius: 4px;
    overflow-x: auto;
    margin: 4px 0;
  }}
  .history-item code {{
    font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    font-size: 11px;
  }}
  .followup-row {{
    display: flex;
    gap: 6px;
    align-items: center;
  }}
  .followup-input {{
    flex: 1;
    min-width: 0;
    background: #020617;
    color: var(--ink);
    border: 1px solid var(--border-strong);
    border-radius: 6px;
    padding: 6px 8px;
    font-size: 12px;
    outline: none;
  }}
  .followup-input:focus {{
    border-color: var(--accent);
  }}
  .hud-row {{
    display: flex;
    align-items: center;
    gap: 10px;
    min-width: 0;
  }}
  .orb-wrap {{
    flex: 0 0 32px;
    width: 32px;
    height: 32px;
    display: flex;
    align-items: center;
    justify-content: center;
  }}
  canvas#orbCanvas {{
    width: 32px;
    height: 32px;
    display: block;
  }}
  .hud-head {{
    flex: 1;
    min-width: 0;
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }}
  .hud-title {{
    font-size: 13px;
    font-weight: 600;
    color: var(--ink);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .hud-right {{
    display: flex;
    align-items: center;
    flex-shrink: 0;
  }}
  .state-chip {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 11px;
    font-weight: 500;
    color: var(--ink-muted);
    white-space: nowrap;
  }}
  .state-dot {{
    width: 6px;
    height: 6px;
    border-radius: 50%;
    background: var(--accent);
  }}
  .hud-body {{
    display: none;
    margin-top: 8px;
    padding-left: 42px;
    padding-right: 4px;
    font-size: 12.5px;
    line-height: 1.45;
    color: var(--ink-body);
    max-height: 260px;
    overflow-y: auto;
    white-space: pre-wrap;
    word-break: break-word;
  }}
  .hud-body.visible {{
    display: block;
  }}
  .chrome-btns {{
    display: none;
    align-items: center;
    gap: 4px;
    margin-left: 6px;
  }}
  .chrome-btns.visible {{
    display: inline-flex;
  }}
  .chrome-btn {{
    display: inline-flex;
    align-items: center;
    justify-content: center;
    height: 22px;
    padding: 0 6px;
    border-radius: 5px;
    border: 1px solid rgba(148, 163, 184, 0.24);
    background: rgba(15, 23, 42, 0.85);
    color: var(--ink-muted);
    font-size: 10.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 140ms ease, color 140ms ease, border-color 140ms ease;
  }}
  .chrome-btn[hidden] {{
    display: none;
  }}
  .chrome-btn:hover {{
    background: rgba(56, 189, 248, 0.14);
    border-color: rgba(56, 189, 248, 0.45);
    color: var(--ink);
  }}
  .chrome-btn.active {{
    background: rgba(56, 189, 248, 0.2);
    border-color: rgba(56, 189, 248, 0.6);
    color: var(--ink);
  }}
  .chrome-btn.rate-up.active {{
    background: rgba(110, 231, 183, 0.2);
    border-color: rgba(110, 231, 183, 0.65);
    color: #6ee7b7;
  }}
  .chrome-btn.rate-down.active {{
    background: rgba(253, 164, 175, 0.2);
    border-color: rgba(253, 164, 175, 0.65);
    color: #fda4af;
  }}
  .chrome-btn:disabled {{
    opacity: 0.5;
    cursor: default;
  }}
  .chrome-btn.active:disabled {{
    opacity: 1;
  }}
  .hud-footer {{
    display: none;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-top: 10px;
    padding-top: 9px;
    padding-left: 42px;
    border-top: 1px solid rgba(255, 255, 255, 0.07);
  }}
  .hud-footer.visible {{
    display: flex;
  }}
  .meta-line {{
    font-family: "JetBrains Mono", "Cascadia Mono", Consolas, monospace;
    font-size: 11px;
    color: var(--ink-muted);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .actions {{
    display: none;
    align-items: center;
    gap: 6px;
    flex-shrink: 0;
  }}
  .actions.visible {{
    display: flex;
  }}
  .btn {{
    border: 1px solid var(--border-strong);
    background: #1e293b;
    color: var(--ink);
    font-size: 11.5px;
    font-weight: 500;
    padding: 5px 11px;
    border-radius: 8px;
    cursor: pointer;
    transition: background 150ms ease, border-color 150ms ease, transform 120ms ease;
  }}
  .btn:hover {{
    background: #293548;
    border-color: #475569;
  }}
  .btn:active {{
    transform: scale(0.98);
  }}
  .btn:focus-visible {{
    outline: 2px solid #38bdf8;
    outline-offset: 1px;
  }}
  .btn-primary {{
    background: rgba(var(--accent-rgb), 0.18);
    border-color: rgba(var(--accent-rgb), 0.55);
    color: var(--ink);
  }}
  .btn-primary:hover {{
    background: rgba(var(--accent-rgb), 0.28);
  }}
  .btn-danger {{
    background: transparent;
    border-color: rgba(253, 164, 175, 0.35);
    color: #fda4af;
  }}
  .btn-danger:hover {{
    background: rgba(253, 164, 175, 0.10);
  }}
  .btn-pill {{
    display: none;
    font-size: 11.5px;
    font-weight: 600;
    padding: 4px 10px;
    border-radius: 999px;
    border: 1px solid rgba(56, 189, 248, 0.45);
    background: rgba(56, 189, 248, 0.16);
    color: #e0f2fe;
    cursor: pointer;
    transition: background 150ms ease, transform 120ms ease;
  }}
  .btn-pill.visible {{
    display: inline-flex;
    align-items: center;
  }}
  .btn-pill:hover {{
    background: rgba(56, 189, 248, 0.28);
  }}
  .btn-pill:active {{
    transform: scale(0.97);
  }}
  .btn-pill:focus-visible {{
    outline: 2px solid #38bdf8;
    outline-offset: 1px;
  }}
  @media (prefers-reduced-motion: reduce) {{
    .hud-surface,
    .hud-surface.hidden,
    .btn,
    .btn-pill {{
      transition: none;
      transform: none;
    }}
  }}
</style>
</head>
<body>
<div class="hud-shell">
  <div id="hudSurface" class="hud-surface hidden" data-mode="pill" data-tts-badge="{safe_badge}">
    <div class="hud-row">
      <div class="orb-wrap">
        <canvas id="orbCanvas" width="64" height="64"></canvas>
      </div>
      <div class="hud-head">
        <div id="hudTitle" class="hud-title">BoteX Assistant</div>
        <div class="hud-right">
          <span id="stateChip" class="state-chip">
            <span id="stateDot" class="state-dot"></span>
            <span id="statePill">Słucham</span>
          </span>
          <div id="chromeBtns" class="chrome-btns">
            <button id="btnHistory" class="chrome-btn" type="button" aria-expanded="false" title="Historia">Historia</button>
            <button id="btnPin" class="chrome-btn" type="button" aria-pressed="false" title="Przypnij">Pin</button>
            <button id="btnCopy" class="chrome-btn" type="button" title="Kopiuj">Copy</button>
            <button id="btnUp" class="chrome-btn rate-up" type="button" aria-pressed="false" aria-label="Dobra odpowiedź" title="Dobra odpowiedź" hidden><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 10v12"/><path d="M15 5.88 14 10h5.83a2 2 0 0 1 1.92 2.56l-2.33 8A2 2 0 0 1 17.5 22H4a2 2 0 0 1-2-2v-8a2 2 0 0 1 2-2h2.76a2 2 0 0 0 1.79-1.11L12 2a3.13 3.13 0 0 1 3 3.88Z"/></svg></button>
            <button id="btnDown" class="chrome-btn rate-down" type="button" aria-pressed="false" aria-label="Słaba odpowiedź" title="Słaba odpowiedź" hidden><svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 14V2"/><path d="M9 18.12 10 14H4.17a2 2 0 0 1-1.92-2.56l2.33-8A2 2 0 0 1 6.5 2H20a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2h-2.76a2 2 0 0 0-1.79 1.11L12 22a3.13 3.13 0 0 1-3-3.88Z"/></svg></button>
            <button id="btnDismiss" class="chrome-btn" type="button" aria-label="Zamknij" title="Zamknij">×</button>
          </div>
          <button id="btnListen" class="btn-pill" type="button">Mów</button>
        </div>
      </div>
    </div>
    <div id="hudBody" class="hud-body"></div>
    <div id="historyDrawer" class="history-drawer" aria-hidden="true">
      <div id="historyList" class="history-list"></div>
      <div class="followup-row">
        <input id="followUpInput" class="followup-input" type="text" placeholder="Napisz follow-up..." />
        <button id="btnSendText" class="btn btn-primary" type="button">Wyślij</button>
        <button id="btnOpenPwa" class="btn" type="button">Otwórz w PWA</button>
      </div>
    </div>
    <div id="hudFooter" class="hud-footer">
      <div id="hudMeta" class="meta-line"></div>
      <div id="hudActions" class="actions">
        <button id="btnConfirm" class="btn btn-primary" type="button">Zatwierdź</button>
        <button id="btnBacklog" class="btn" type="button">Backlog</button>
        <button id="btnCancel" class="btn btn-danger" type="button">Anuluj</button>
      </div>
    </div>
  </div>
</div>
<script>
(function() {{
  const THEMES = {{
    listening:        {{ hex: "#38bdf8", rgb: "56, 189, 248",  label: "Słucham",  viz: "wave" }},
    processing:       {{ hex: "#a78bfa", rgb: "167, 139, 250", label: "Myślę",    viz: "arc"  }},
    speaking:         {{ hex: "#22d3ee", rgb: "34, 211, 238",  label: "Mówię",    viz: "speak" }},
    contract:         {{ hex: "#fcd34d", rgb: "252, 211, 77",  label: "Kontrakt", viz: "core" }},
    dispatched:       {{ hex: "#6ee7b7", rgb: "110, 231, 183", label: "Gotowe",   viz: "core" }},
    queued:           {{ hex: "#7dd3fc", rgb: "125, 211, 252", label: "Kolejka",  viz: "core" }},
    buffered_offline: {{ hex: "#fcd34d", rgb: "252, 211, 77",  label: "Offline",  viz: "core" }},
    error:            {{ hex: "#fda4af", rgb: "253, 164, 175", label: "Błąd",     viz: "core" }},
    peek:             {{ hex: "#6ee7b7", rgb: "110, 231, 183", label: "Gotowy",   viz: "core" }},
    hidden:           {{ hex: "#64748b", rgb: "100, 116, 139", label: "",         viz: "core" }}
  }};

  const surfaceEl = document.getElementById("hudSurface");
  const chipEl = document.getElementById("stateChip");
  const pillEl = document.getElementById("statePill");
  const titleEl = document.getElementById("hudTitle");
  const bodyEl = document.getElementById("hudBody");
  const footerEl = document.getElementById("hudFooter");
  const metaEl = document.getElementById("hudMeta");
  const actionsEl = document.getElementById("hudActions");
  const listenBtn = document.getElementById("btnListen");
  const chromeBtnsEl = document.getElementById("chromeBtns");
  const pinBtn = document.getElementById("btnPin");
  const copyBtn = document.getElementById("btnCopy");
  const upBtn = document.getElementById("btnUp");
  const downBtn = document.getElementById("btnDown");
  const dismissBtn = document.getElementById("btnDismiss");
  const historyBtn = document.getElementById("btnHistory");
  const drawerEl = document.getElementById("historyDrawer");
  const historyListEl = document.getElementById("historyList");
  const followUpInput = document.getElementById("followUpInput");
  const sendTextBtn = document.getElementById("btnSendText");
  const openPwaBtn = document.getElementById("btnOpenPwa");
  const canvas = document.getElementById("orbCanvas");
  const ctx = canvas.getContext("2d");

  const reduceMotionQuery = window.matchMedia
    ? window.matchMedia("(prefers-reduced-motion: reduce)")
    : null;

  let activeState = "listening";
  let isSpeaking = false;
  let accentHex = THEMES.listening.hex;
  let accentRgb = THEMES.listening.rgb;
  let activeViz = THEMES.listening.viz;
  let targetRms = 0.0;
  let smoothRms = 0.0;
  let phase = 0.0;

  function applyVisualTheme(themeKey) {{
    const key = Object.prototype.hasOwnProperty.call(THEMES, themeKey) ? themeKey : "listening";
    const theme = THEMES[key];
    accentHex = theme.hex;
    accentRgb = theme.rgb;
    activeViz = theme.viz;
    document.documentElement.style.setProperty("--accent", theme.hex);
    document.documentElement.style.setProperty("--accent-rgb", theme.rgb);
    pillEl.textContent = theme.label;
  }}

  function callApi(method) {{
    var extra = Array.prototype.slice.call(arguments, 1);
    try {{
      if (window.pywebview && window.pywebview.api && typeof window.pywebview.api[method] === "function") {{
        return window.pywebview.api[method].apply(null, extra);
      }}
    }} catch (_err) {{}}
    return undefined;
  }}

  let lastReportedMode = "";
  let lastReportedHeight = 0;
  function reportSurface() {{
    const h = Math.round(surfaceEl.offsetHeight);
    const mode = surfaceEl.getAttribute("data-mode") || "pill";
    if (h > 0 && (h !== lastReportedHeight || mode !== lastReportedMode)) {{
      lastReportedHeight = h;
      lastReportedMode = mode;
      // pywebview exposes js_api methods under their raw Python names.
      callApi("post_surface_resize", mode, String(h));
    }}
  }}
  if (window.ResizeObserver) {{
    new window.ResizeObserver(reportSurface).observe(surfaceEl);
  }}

  document.getElementById("btnConfirm").addEventListener("click", () => callApi("confirm"));
  document.getElementById("btnBacklog").addEventListener("click", () => callApi("backlog"));
  document.getElementById("btnCancel").addEventListener("click", () => callApi("cancel"));
  listenBtn.addEventListener("click", () => callApi("listen"));
  function appendInlineMarkdown(parent, text) {{
    // Pure DOM node construction: safe against DOM XSS on untrusted output.
    const tokenRe = /(`[^`\\n]+`|\\*\\*[^\\*\\n]+\\*\\*)/g;
    let lastIdx = 0;
    let match;
    while ((match = tokenRe.exec(text)) !== null) {{
      if (match.index > lastIdx) {{
        parent.appendChild(document.createTextNode(text.slice(lastIdx, match.index)));
      }}
      const tok = match[0];
      if (tok.startsWith("`") && tok.endsWith("`")) {{
        const codeEl = document.createElement("code");
        codeEl.textContent = tok.slice(1, -1);
        parent.appendChild(codeEl);
      }} else if (tok.startsWith("**") && tok.endsWith("**")) {{
        const strongEl = document.createElement("strong");
        strongEl.textContent = tok.slice(2, -2);
        parent.appendChild(strongEl);
      }}
      lastIdx = tokenRe.lastIndex;
    }}
    if (lastIdx < text.length) {{
      parent.appendChild(document.createTextNode(text.slice(lastIdx)));
    }}
  }}

  function renderSafeMarkdown(container, rawText) {{
    // Uses pure DOM nodes and textContent for DOM XSS safety.
    const raw = String(rawText || "");
    const fenceRe = /```([\\s\\S]*?)```/g;
    let lastIdx = 0;
    let match;
    while ((match = fenceRe.exec(raw)) !== null) {{
      if (match.index > lastIdx) {{
        appendPlainLines(container, raw.slice(lastIdx, match.index));
      }}
      const pre = document.createElement("pre");
      const code = document.createElement("code");
      code.textContent = match[1].replace(/^\\n/, "");
      pre.appendChild(code);
      container.appendChild(pre);
      lastIdx = fenceRe.lastIndex;
    }}
    if (lastIdx < raw.length) {{
      appendPlainLines(container, raw.slice(lastIdx));
    }}
  }}

  function appendPlainLines(container, chunk) {{
    const lines = chunk.split("\\n");
    for (let i = 0; i < lines.length; i++) {{
      if (i > 0) container.appendChild(document.createElement("br"));
      const line = lines[i].startsWith("- ") ? "• " + lines[i].slice(2) : lines[i];
      appendInlineMarkdown(container, line);
    }}
  }}

  function renderHistoryItems(items) {{
    historyListEl.textContent = "";
    const list = Array.isArray(items) ? items : [];
    for (const item of list) {{
      const row = document.createElement("div");
      row.className = "history-item " + (item && item.role === "user" ? "user" : "assistant");
      const content = document.createElement("div");
      renderSafeMarkdown(content, item && item.text ? item.text : "");
      row.appendChild(content);
      historyListEl.appendChild(row);
    }}
    historyListEl.scrollTop = historyListEl.scrollHeight;
  }}

  function submitFollowUp() {{
    const val = (followUpInput.value || "").trim();
    if (!val) return;
    followUpInput.value = "";
    callApi("request_input_focus", false);
    callApi("submit_text", val);
  }}

  pinBtn.addEventListener("click", () => callApi("toggle_pin"));
  dismissBtn.addEventListener("click", () => {{
    callApi("request_input_focus", false);
    callApi("dismiss");
  }});
  historyBtn.addEventListener("click", () => callApi("toggle_drawer"));
  followUpInput.addEventListener("focus", () => callApi("request_input_focus", true));
  followUpInput.addEventListener("click", () => callApi("request_input_focus", true));
  followUpInput.addEventListener("blur", () => callApi("request_input_focus", false));
  followUpInput.addEventListener("keydown", (ev) => {{
    if (ev.key === "Enter") {{
      ev.preventDefault();
      submitFollowUp();
    }}
  }});
  sendTextBtn.addEventListener("click", submitFollowUp);
  openPwaBtn.addEventListener("click", () => callApi("open_pwa"));
  copyBtn.addEventListener("click", () => {{
    callApi("copy_body");
    copyBtn.textContent = "Skopiowano";
    window.setTimeout(() => {{ copyBtn.textContent = "Copy"; }}, 1400);
  }});
  function revertRating() {{
    upBtn.disabled = false;
    downBtn.disabled = false;
    upBtn.classList.remove("active");
    downBtn.classList.remove("active");
    upBtn.setAttribute("aria-pressed", "false");
    downBtn.setAttribute("aria-pressed", "false");
  }}
  function submitRating(val) {{
    if (upBtn.disabled || downBtn.disabled) return;
    upBtn.disabled = true;
    downBtn.disabled = true;
    upBtn.classList.toggle("active", val === "up");
    downBtn.classList.toggle("active", val === "down");
    upBtn.setAttribute("aria-pressed", val === "up" ? "true" : "false");
    downBtn.setAttribute("aria-pressed", val === "down" ? "true" : "false");
    const res = callApi("rate_reply", val);
    if (res === false) {{
      revertRating();
    }} else if (res && typeof res.then === "function") {{
      res.then((ok) => {{
        if (ok === false) revertRating();
      }}).catch(() => {{ revertRating(); }});
    }}
  }}
  upBtn.addEventListener("click", () => submitRating("up"));
  downBtn.addEventListener("click", () => submitRating("down"));

  function shouldExpandCard(st, bodyText, showActions) {{
    if (showActions) return true;
    const trimmed = bodyText.trim();
    if (!trimmed) return false;
    if (st === "listening" || st === "processing") {{
      return trimmed.length > 42 || trimmed.indexOf("\\n") !== -1;
    }}
    return true;
  }}

  window.botexHud = {{
    updateCard: function(payload) {{
      const data = typeof payload === "string" ? JSON.parse(payload) : (payload || {{}});
      const st = String(data.state || "listening");
      if (st === "hidden") {{
        surfaceEl.classList.add("hidden");
        isSpeaking = false;
        return;
      }}
      activeState = st;
      applyVisualTheme(isSpeaking ? "speaking" : st);
      chipEl.style.display = "inline-flex";
      listenBtn.classList.remove("visible");

      const titleText = String(data.title || "BoteX Assistant");
      const bodyText = String(data.body || "");
      const showActions = Boolean(data.show_actions);
      const isSticky = Boolean(data.sticky);
      const isStreaming = Boolean(data.streaming);
      const isDismissible = Boolean(data.dismissible);
      const isPinned = Boolean(data.pinned);
      const isRatable = Boolean(data.ratable);
      const ratedVal = String(data.rated || "");
      const showChrome = showActions || isSticky || isDismissible || isPinned || isRatable;
      const expand = shouldExpandCard(st, bodyText, showActions || isStreaming || isSticky);

      surfaceEl.setAttribute("data-mode", expand ? "card" : "pill");
      titleEl.textContent = titleText;

      if (showChrome) {{
        chromeBtnsEl.classList.add("visible");
        pinBtn.classList.toggle("active", isPinned);
        pinBtn.setAttribute("aria-pressed", isPinned ? "true" : "false");
      }} else {{
        chromeBtnsEl.classList.remove("visible");
      }}

      upBtn.hidden = !isRatable;
      downBtn.hidden = !isRatable;
      const hasRated = ratedVal === "up" || ratedVal === "down";
      upBtn.disabled = hasRated;
      downBtn.disabled = hasRated;
      upBtn.classList.toggle("active", ratedVal === "up");
      downBtn.classList.toggle("active", ratedVal === "down");
      upBtn.setAttribute("aria-pressed", ratedVal === "up" ? "true" : "false");
      downBtn.setAttribute("aria-pressed", ratedVal === "down" ? "true" : "false");

      if (expand && bodyText.trim()) {{
        const nearBottom = (bodyEl.scrollHeight - bodyEl.scrollTop - bodyEl.clientHeight) < 28;
        bodyEl.textContent = bodyText;
        bodyEl.classList.add("visible");
        if (isStreaming && nearBottom) {{
          bodyEl.scrollTop = bodyEl.scrollHeight;
        }}
      }} else {{
        bodyEl.textContent = "";
        bodyEl.classList.remove("visible");
      }}

      const parts = [];
      if (data.target_label && data.target_label !== "botex") parts.push(String(data.target_label));
      if (data.mode_label) parts.push(String(data.mode_label));
      if (data.repo_hint) parts.push(String(data.repo_hint));
      if (data.order_id) parts.push("#" + String(data.order_id));

      if (expand && (showActions || parts.length > 0)) {{
        metaEl.textContent = parts.join(" · ");
        footerEl.classList.add("visible");
      }} else {{
        metaEl.textContent = "";
        footerEl.classList.remove("visible");
      }}

      if (showActions) {{
        actionsEl.classList.add("visible");
      }} else {{
        actionsEl.classList.remove("visible");
      }}

      surfaceEl.classList.remove("hidden");
      reportSurface();
    }},
    setSpeaking: function(active) {{
      isSpeaking = Boolean(active);
      if (surfaceEl.classList.contains("hidden")) {{
        return;
      }}
      applyVisualTheme(isSpeaking ? "speaking" : activeState);
    }},
    showPeek: function(payload) {{
      const data = typeof payload === "string" ? JSON.parse(payload) : (payload || {{}});
      activeState = "peek";
      isSpeaking = false;
      applyVisualTheme("peek");
      surfaceEl.setAttribute("data-mode", "pill");
      titleEl.textContent = String(data.title || "BoteX · Gotowy");
      bodyEl.textContent = "";
      bodyEl.classList.remove("visible");
      metaEl.textContent = "";
      footerEl.classList.remove("visible");
      actionsEl.classList.remove("visible");
      chipEl.style.display = "none";
      chromeBtnsEl.classList.remove("visible");
      listenBtn.classList.add("visible");
      surfaceEl.classList.remove("hidden");
      reportSurface();
    }},
    setLevel: function(rms) {{
      const val = Number(rms);
      targetRms = Number.isFinite(val) ? Math.max(0, Math.min(1, val)) : 0;
    }},
    setDrawerOpen: function(open, items) {{
      const isOpen = Boolean(open);
      drawerEl.classList.toggle("open", isOpen);
      drawerEl.setAttribute("aria-hidden", isOpen ? "false" : "true");
      historyBtn.setAttribute("aria-expanded", isOpen ? "true" : "false");
      if (isOpen) {{
        surfaceEl.setAttribute("data-mode", "drawer");
        chromeBtnsEl.classList.add("visible");
        surfaceEl.classList.remove("hidden");
        renderHistoryItems(items || []);
      }} else {{
        callApi("request_input_focus", false);
        surfaceEl.setAttribute("data-mode", "card");
      }}
      reportSurface();
    }},
    setHistory: function(items) {{
      renderHistoryItems(items || []);
    }},
    hide: function() {{
      drawerEl.classList.remove("open");
      drawerEl.setAttribute("aria-hidden", "true");
      historyBtn.setAttribute("aria-expanded", "false");
      callApi("request_input_focus", false);
      surfaceEl.classList.add("hidden");
      targetRms = 0;
      isSpeaking = false;
      lastReportedMode = "";
      lastReportedHeight = 0;
    }}
  }};

  function drawRoundedBar(x, y, w, h, r) {{
    const radius = Math.min(r, w / 2, h / 2);
    ctx.beginPath();
    ctx.moveTo(x + radius, y);
    ctx.lineTo(x + w - radius, y);
    ctx.quadraticCurveTo(x + w, y, x + w, y + radius);
    ctx.lineTo(x + w, y + h - radius);
    ctx.quadraticCurveTo(x + w, y + h, x + w - radius, y + h);
    ctx.lineTo(x + radius, y + h);
    ctx.quadraticCurveTo(x, y + h, x, y + h - radius);
    ctx.lineTo(x, y + radius);
    ctx.quadraticCurveTo(x, y, x + radius, y);
    ctx.closePath();
    ctx.fill();
  }}

  function drawFrame() {{
    const reduced = Boolean(reduceMotionQuery && reduceMotionQuery.matches);
    ctx.clearRect(0, 0, 64, 64);

    if (!reduced) {{
      phase += activeViz === "arc" ? 0.09 : 0.06;
    }}
    smoothRms += (targetRms - smoothRms) * 0.24;

    // Subtle circular backing disc
    ctx.beginPath();
    ctx.arc(32, 32, 28, 0, Math.PI * 2);
    ctx.fillStyle = "rgba(" + accentRgb + ", 0.12)";
    ctx.fill();

    if (activeViz === "wave" || activeViz === "speak") {{
      const count = 5;
      const barW = 4.5;
      const gap = 4.0;
      const totalW = count * barW + (count - 1) * gap;
      const startX = 32 - totalW / 2;
      const energy = activeViz === "speak"
        ? (reduced ? 0.45 : 0.45 + 0.40 * Math.abs(Math.sin(phase * 2.2)))
        : Math.max(smoothRms, reduced ? 0.25 : 0.18 + 0.10 * Math.sin(phase * 2.0));
      ctx.fillStyle = accentHex;
      for (let i = 0; i < count; i++) {{
        const centerBias = 1 - Math.abs(i - 2) * 0.22;
        const speed = activeViz === "speak" ? 2.4 : 3.2;
        const wave = reduced ? 0.65 : (0.45 + 0.55 * Math.abs(Math.sin(phase * speed + i * 0.85)));
        const h = Math.max(7, (9 + 26 * energy * wave) * centerBias);
        drawRoundedBar(startX + i * (barW + gap), 32 - h / 2, barW, h, 3);
      }}
    }} else if (activeViz === "arc") {{
      ctx.beginPath();
      ctx.arc(32, 32, 16, 0, Math.PI * 2);
      ctx.strokeStyle = "rgba(" + accentRgb + ", 0.22)";
      ctx.lineWidth = 3.5;
      ctx.stroke();

      ctx.save();
      ctx.translate(32, 32);
      ctx.rotate(reduced ? 0.6 : phase * 1.15);
      ctx.beginPath();
      ctx.arc(0, 0, 16, 0, Math.PI * 1.15);
      ctx.strokeStyle = accentHex;
      ctx.lineWidth = 3.5;
      ctx.lineCap = "round";
      ctx.stroke();
      ctx.restore();
    }} else {{
      const pulse = reduced ? 0.5 : (0.5 + 0.5 * Math.sin(phase * 1.4));
      ctx.beginPath();
      ctx.arc(32, 32, 13 + pulse * 4, 0, Math.PI * 2);
      ctx.fillStyle = "rgba(" + accentRgb + ", " + (0.16 + pulse * 0.12).toFixed(2) + ")";
      ctx.fill();

      ctx.beginPath();
      ctx.arc(32, 32, 8.5, 0, Math.PI * 2);
      ctx.fillStyle = accentHex;
      ctx.fill();
    }}

    window.requestAnimationFrame(drawFrame);
  }}

  applyVisualTheme("listening");
  window.requestAnimationFrame(drawFrame);
}})();
</script>
</body>
</html>
"""


__all__ = ["HUD_CSP", "build_hud_html"]
