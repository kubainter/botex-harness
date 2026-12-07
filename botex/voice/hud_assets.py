"""Self-contained local-only HTML/CSS/Canvas assets for the Plan 074 JARVIS HUD.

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
    """Return the complete local-only HTML document for the WebView2 JARVIS HUD."""
    safe_badge = html.escape(str(tts_badge or "PIPER").strip().upper()[:16])
    return f"""<!DOCTYPE html>
<html lang="pl">
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy" content="{HUD_CSP}" />
<title>BoteX Assistant HUD</title>
<style>
  :root {{
    --bg: rgba(11, 15, 25, 0.94);
    --surface: rgba(20, 27, 45, 0.88);
    --text: #eef4ff;
    --muted: #8ea0be;
    --accent: #38bdf8;
    --accent-rgb: 56, 189, 248;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: transparent;
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, sans-serif;
    color: var(--text);
    user-select: none;
    -webkit-user-select: none;
  }}
  .hud-shell {{
    width: 100%;
    height: 100%;
    padding: 8px;
    display: flex;
    align-items: center;
    justify-content: center;
  }}
  .hud-card {{
    position: relative;
    width: 100%;
    height: 100%;
    border-radius: 18px;
    background:
      radial-gradient(circle at 14% 50%, rgba(var(--accent-rgb), 0.18), transparent 44%),
      linear-gradient(135deg, rgba(13, 18, 30, 0.96), rgba(18, 24, 40, 0.92));
    border: 1.5px solid rgba(var(--accent-rgb), 0.65);
    box-shadow:
      0 14px 36px rgba(0, 0, 0, 0.55),
      0 0 22px rgba(var(--accent-rgb), 0.24),
      inset 0 1px 0 rgba(255, 255, 255, 0.08);
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    padding: 12px 16px 12px 14px;
    transition: border-color 180ms ease, box-shadow 180ms ease, opacity 160ms ease;
    opacity: 1;
  }}
  .hud-card.hidden {{
    opacity: 0;
    pointer-events: none;
  }}
  .hud-top {{
    display: flex;
    align-items: center;
    gap: 14px;
    min-height: 76px;
  }}
  .orb-wrap {{
    flex: 0 0 74px;
    width: 74px;
    height: 74px;
    position: relative;
  }}
  canvas#orbCanvas {{
    width: 74px;
    height: 74px;
    display: block;
  }}
  .hud-content {{
    flex: 1;
    min-width: 0;
    display: flex;
    flex-direction: column;
    gap: 5px;
  }}
  .hud-header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }}
  .state-group {{
    display: flex;
    align-items: center;
    gap: 7px;
  }}
  .state-dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
    background: var(--accent);
    box-shadow: 0 0 10px var(--accent);
  }}
  .state-pill {{
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.12em;
    text-transform: uppercase;
    color: var(--accent);
  }}
  .badge-row {{
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .badge {{
    font-size: 9.5px;
    font-weight: 700;
    letter-spacing: 0.08em;
    padding: 2px 7px;
    border-radius: 999px;
    background: rgba(var(--accent-rgb), 0.14);
    border: 1px solid rgba(var(--accent-rgb), 0.35);
    color: #dbeafe;
  }}
  .badge-live {{
    background: rgba(34, 197, 94, 0.16);
    border-color: rgba(34, 197, 94, 0.45);
    color: #86efac;
  }}
  .hud-title {{
    font-size: 14px;
    font-weight: 600;
    color: var(--text);
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}
  .hud-body {{
    font-size: 12.5px;
    line-height: 1.38;
    color: #cbd5e1;
    max-height: 54px;
    overflow: hidden;
    display: -webkit-box;
    -webkit-line-clamp: 3;
    -webkit-box-orient: vertical;
  }}
  .hud-footer {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    margin-top: 6px;
    padding-top: 6px;
    border-top: 1px solid rgba(148, 163, 184, 0.14);
  }}
  .meta-line {{
    font-size: 10.5px;
    color: var(--muted);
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
    border: 1px solid rgba(148, 163, 184, 0.3);
    background: rgba(30, 41, 59, 0.9);
    color: #e2e8f0;
    font-size: 11px;
    font-weight: 600;
    padding: 4px 10px;
    border-radius: 8px;
    cursor: pointer;
    transition: background 120ms ease, border-color 120ms ease;
  }}
  .btn:hover {{
    background: rgba(51, 65, 85, 0.95);
  }}
  .btn-primary {{
    background: rgba(var(--accent-rgb), 0.22);
    border-color: rgba(var(--accent-rgb), 0.7);
    color: #f8fafc;
  }}
  .btn-primary:hover {{
    background: rgba(var(--accent-rgb), 0.36);
  }}
  .btn-danger {{
    border-color: rgba(248, 113, 113, 0.55);
    color: #fecaca;
  }}
</style>
</head>
<body>
<div class="hud-shell">
  <div id="hudCard" class="hud-card">
    <div class="hud-top">
      <div class="orb-wrap">
        <canvas id="orbCanvas" width="148" height="148"></canvas>
      </div>
      <div class="hud-content">
        <div class="hud-header">
          <div class="state-group">
            <span id="stateDot" class="state-dot"></span>
            <span id="statePill" class="state-pill">BOTEX ASSISTANT</span>
          </div>
          <div class="badge-row">
            <span id="ttsBadge" class="badge">{safe_badge}</span>
            <span class="badge badge-live">WEBVIEW2</span>
          </div>
        </div>
        <div id="hudTitle" class="hud-title">BoteX Assistant</div>
        <div id="hudBody" class="hud-body">Gotowy do rozmowy.</div>
      </div>
    </div>
    <div class="hud-footer">
      <div id="hudMeta" class="meta-line">botex · local-only</div>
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
    listening:        {{ hex: "#38bdf8", rgb: "56, 189, 248",  label: "SŁUCHAM" }},
    processing:       {{ hex: "#a78bfa", rgb: "167, 139, 250", label: "MYŚLĘ" }},
    contract:         {{ hex: "#fbbf24", rgb: "251, 191, 36",  label: "KONTRAKT" }},
    dispatched:       {{ hex: "#34d399", rgb: "52, 211, 153",  label: "BOTEX" }},
    queued:           {{ hex: "#60a5fa", rgb: "96, 165, 250",  label: "KOLEJKA" }},
    buffered_offline: {{ hex: "#f59e0b", rgb: "245, 158, 11",  label: "OFFLINE" }},
    error:            {{ hex: "#f87171", rgb: "248, 113, 113", label: "BŁĄD" }},
    hidden:           {{ hex: "#64748b", rgb: "100, 116, 139", label: "UKRYTY" }}
  }};

  const cardEl = document.getElementById("hudCard");
  const pillEl = document.getElementById("statePill");
  const titleEl = document.getElementById("hudTitle");
  const bodyEl = document.getElementById("hudBody");
  const metaEl = document.getElementById("hudMeta");
  const actionsEl = document.getElementById("hudActions");
  const canvas = document.getElementById("orbCanvas");
  const ctx = canvas.getContext("2d");

  let activeState = "listening";
  let accentHex = THEMES.listening.hex;
  let accentRgb = THEMES.listening.rgb;
  let targetRms = 0.0;
  let smoothRms = 0.0;
  let phase = 0.0;

  function applyTheme(stateName) {{
    const key = Object.prototype.hasOwnProperty.call(THEMES, stateName) ? stateName : "listening";
    const theme = THEMES[key];
    activeState = key;
    accentHex = theme.hex;
    accentRgb = theme.rgb;
    document.documentElement.style.setProperty("--accent", theme.hex);
    document.documentElement.style.setProperty("--accent-rgb", theme.rgb);
    pillEl.textContent = theme.label;
  }}

  function callApi(method) {{
    try {{
      if (window.pywebview && window.pywebview.api && typeof window.pywebview.api[method] === "function") {{
        window.pywebview.api[method]();
      }}
    }} catch (_err) {{}}
  }}

  document.getElementById("btnConfirm").addEventListener("click", () => callApi("confirm"));
  document.getElementById("btnBacklog").addEventListener("click", () => callApi("backlog"));
  document.getElementById("btnCancel").addEventListener("click", () => callApi("cancel"));

  window.botexHud = {{
    updateCard: function(payload) {{
      const data = typeof payload === "string" ? JSON.parse(payload) : (payload || {{}});
      const st = String(data.state || "listening");
      if (st === "hidden") {{
        cardEl.classList.add("hidden");
        return;
      }}
      cardEl.classList.remove("hidden");
      applyTheme(st);
      titleEl.textContent = String(data.title || "BoteX Assistant");
      bodyEl.textContent = String(data.body || "");
      const parts = [];
      if (data.target_label) parts.push(String(data.target_label));
      if (data.mode_label) parts.push(String(data.mode_label));
      if (data.repo_hint) parts.push(String(data.repo_hint));
      if (data.order_id) parts.push("#" + String(data.order_id));
      metaEl.textContent = parts.length ? parts.join(" · ") : "botex · local-only";
      if (data.show_actions) {{
        actionsEl.classList.add("visible");
      }} else {{
        actionsEl.classList.remove("visible");
      }}
    }},
    setLevel: function(rms) {{
      const val = Number(rms);
      targetRms = Number.isFinite(val) ? Math.max(0, Math.min(1, val)) : 0;
    }},
    hide: function() {{
      cardEl.classList.add("hidden");
      targetRms = 0;
    }}
  }};

  function drawFrame() {{
    const w = canvas.width;
    const h = canvas.height;
    const cx = w / 2;
    const cy = h / 2;
    ctx.clearRect(0, 0, w, h);

    const speed = activeState === "processing" ? 0.095 : (activeState === "listening" ? 0.065 : 0.035);
    phase += speed;
    smoothRms += (targetRms - smoothRms) * 0.24;
    const energy = activeState === "listening"
      ? Math.max(smoothRms, 0.08 + 0.05 * Math.sin(phase * 2.1))
      : (activeState === "processing" ? 0.28 + 0.14 * Math.sin(phase * 2.7) : 0.12);

    // Outer reactive RMS waveform ring
    const baseR = 46 + energy * 14;
    ctx.save();
    ctx.beginPath();
    const pts = 48;
    for (let i = 0; i <= pts; i++) {{
      const a = (i / pts) * Math.PI * 2;
      const wave = Math.sin(a * 6 + phase * 3.0) * (2.5 + energy * 10.5)
                 + Math.cos(a * 3 - phase * 2.0) * (1.5 + energy * 5.0);
      const r = baseR + wave;
      const x = cx + Math.cos(a) * r;
      const y = cy + Math.sin(a) * r;
      if (i === 0) ctx.moveTo(x, y);
      else ctx.lineTo(x, y);
    }}
    ctx.closePath();
    ctx.strokeStyle = "rgba(" + accentRgb + ", " + (0.45 + energy * 0.45).toFixed(2) + ")";
    ctx.lineWidth = 2.4;
    ctx.stroke();
    ctx.restore();

    // Inner rotating segmented arc
    ctx.save();
    ctx.translate(cx, cy);
    ctx.rotate(phase * 0.8);
    ctx.beginPath();
    ctx.arc(0, 0, 35, 0, Math.PI * 1.35);
    ctx.strokeStyle = "rgba(" + accentRgb + ", 0.85)";
    ctx.lineWidth = 2.2;
    ctx.stroke();
    ctx.restore();

    // Core glowing orb
    const coreR = 24 + energy * 6;
    const grad = ctx.createRadialGradient(cx - 5, cy - 6, 4, cx, cy, coreR + 12);
    grad.addColorStop(0, "#ffffff");
    grad.addColorStop(0.32, accentHex);
    grad.addColorStop(1, "rgba(" + accentRgb + ", 0.0)");
    ctx.beginPath();
    ctx.arc(cx, cy, coreR + 12, 0, Math.PI * 2);
    ctx.fillStyle = grad;
    ctx.fill();

    // Mini 5-bar equalizer inside core
    const barCount = 5;
    const barW = 3.2;
    const gap = 3.2;
    const totalW = barCount * barW + (barCount - 1) * gap;
    const startX = cx - totalW / 2;
    ctx.fillStyle = "rgba(11, 15, 25, 0.86)";
    for (let i = 0; i < barCount; i++) {{
      const mult = 0.55 + 0.45 * Math.sin(phase * 3.8 + i * 1.15);
      const barH = Math.max(5, (8 + energy * 22) * mult);
      const bx = startX + i * (barW + gap);
      const by = cy - barH / 2;
      ctx.fillRect(bx, by, barW, barH);
    }}

    window.requestAnimationFrame(drawFrame);
  }}

  applyTheme("listening");
  window.requestAnimationFrame(drawFrame);
}})();
</script>
</body>
</html>
"""


__all__ = ["HUD_CSP", "build_hud_html"]
