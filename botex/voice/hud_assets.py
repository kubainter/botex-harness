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
            <button id="btnPin" class="chrome-btn" type="button" aria-pressed="false" title="Przypnij">Pin</button>
            <button id="btnCopy" class="chrome-btn" type="button" title="Kopiuj">Copy</button>
            <button id="btnDismiss" class="chrome-btn" type="button" aria-label="Zamknij" title="Zamknij">×</button>
          </div>
          <button id="btnListen" class="btn-pill" type="button">Mów</button>
        </div>
      </div>
    </div>
    <div id="hudBody" class="hud-body"></div>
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
  const dismissBtn = document.getElementById("btnDismiss");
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
        window.pywebview.api[method].apply(null, extra);
      }}
    }} catch (_err) {{}}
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
  pinBtn.addEventListener("click", () => callApi("toggle_pin"));
  dismissBtn.addEventListener("click", () => callApi("dismiss"));
  copyBtn.addEventListener("click", () => {{
    callApi("copy_body");
    copyBtn.textContent = "Skopiowano";
    window.setTimeout(() => {{ copyBtn.textContent = "Copy"; }}, 1400);
  }});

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
      const showChrome = showActions || isSticky || isDismissible || isPinned;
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
    hide: function() {{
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
