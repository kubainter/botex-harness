"""Self-contained local-only HTML/CSS/JS assets for the Plan 136 Quick Settings popover.

Security & UX invariants:
* Zero external network/CDN/font requests — enforced by strict CSP matching
  ``botex/voice/hud_assets.py``:
  ``default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'``.
* All dynamic labels, device names, and status values are rendered exclusively
  via ``textContent`` (never ``innerHTML``) to prevent DOM XSS.
* Reuses the incumbent BoteX Assistant HUD dark tokens and Segoe UI Variable
  system font stack in Operate mode (precision, restraint, zero noise).
"""

from __future__ import annotations

QUICK_SETTINGS_CSP = "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
QUICK_SETTINGS_WIDTH_PX = 340
QUICK_SETTINGS_HEIGHT_PX = 504


def build_quick_settings_html() -> str:
    """Return the complete local-only HTML document for the WebView2 Quick Settings popover."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta http-equiv="Content-Security-Policy" content="{QUICK_SETTINGS_CSP}" />
<title>BoteX Ears Quick Settings</title>
<style>
  :root {{
    --surface: #0b1120;
    --surface-elevated: #0f172a;
    --surface-hover: #172033;
    --border: rgba(148, 163, 184, 0.22);
    --border-strong: rgba(148, 163, 184, 0.36);
    --ink: #f8fafc;
    --ink-body: #cbd5e1;
    --ink-muted: #94a3b8;
    --accent: #38bdf8;
    --accent-soft: rgba(56, 189, 248, 0.14);
    --ok: #34d399;
    --warn: #f59e0b;
    --warn-soft: rgba(245, 158, 11, 0.12);
    --danger: #f87171;
    --danger-soft: rgba(248, 113, 113, 0.12);
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  html, body {{
    width: 100%;
    height: 100%;
    overflow: hidden;
    background: var(--surface);
    color: var(--ink);
    font-family: "Segoe UI Variable", "Segoe UI", system-ui, sans-serif;
    font-size: 12.5px;
    line-height: 1.4;
    user-select: none;
    -webkit-user-select: none;
  }}
  button, select {{
    font: inherit;
    color: inherit;
  }}
  :focus-visible {{
    outline: 2px solid var(--accent);
    outline-offset: 2px;
  }}
  .qs-shell {{
    width: 100%;
    height: 100%;
    display: flex;
    flex-direction: column;
    background: var(--surface);
    border: 1px solid var(--border);
    border-radius: 10px;
    padding: 14px;
    gap: 12px;
    opacity: 1;
    transform: translateY(0);
    transition: opacity 160ms cubic-bezier(0.16, 1, 0.3, 1),
                transform 160ms cubic-bezier(0.16, 1, 0.3, 1);
  }}
  .qs-header {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
    padding-bottom: 10px;
    border-bottom: 1px solid var(--border);
  }}
  .qs-brand {{
    display: flex;
    align-items: center;
    gap: 8px;
    min-width: 0;
  }}
  .qs-title {{
    font-size: 13.5px;
    font-weight: 600;
    color: var(--ink);
    letter-spacing: -0.01em;
    white-space: nowrap;
  }}
  .daemon-pill {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    padding: 3px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 500;
    background: var(--surface-elevated);
    border: 1px solid var(--border);
    color: var(--ink-body);
    white-space: nowrap;
  }}
  .dot {{
    width: 7px;
    height: 7px;
    border-radius: 50%;
    background: var(--warn);
    flex-shrink: 0;
  }}
  .dot.ok {{ background: var(--ok); }}
  .dot.warn {{ background: var(--warn); }}
  .qs-section {{
    display: flex;
    flex-direction: column;
    gap: 8px;
  }}
  .field-group {{
    display: flex;
    flex-direction: column;
    gap: 5px;
  }}
  .field-label-row {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }}
  .field-label {{
    display: inline-flex;
    align-items: center;
    gap: 6px;
    font-size: 11.5px;
    font-weight: 600;
    color: var(--ink-body);
  }}
  .field-label svg {{
    width: 14px;
    height: 14px;
    color: var(--ink-muted);
    flex-shrink: 0;
  }}
  .select-row {{
    display: flex;
    align-items: center;
    gap: 6px;
  }}
  .qs-select {{
    width: 100%;
    height: 32px;
    padding: 0 26px 0 9px;
    background: var(--surface-elevated);
    border: 1px solid var(--border);
    border-radius: 7px;
    color: var(--ink);
    font-size: 12px;
    text-overflow: ellipsis;
    cursor: pointer;
    transition: border-color 150ms ease, background 150ms ease;
  }}
  .qs-select:hover {{
    border-color: var(--border-strong);
    background: var(--surface-hover);
  }}
  .qs-select option {{
    background: var(--surface-elevated);
    color: var(--ink);
  }}
  .btn-test {{
    flex: 0 0 auto;
    height: 32px;
    padding: 0 11px;
    border-radius: 7px;
    border: 1px solid var(--border);
    background: var(--surface-elevated);
    color: var(--ink-body);
    font-size: 11.5px;
    font-weight: 500;
    cursor: pointer;
    transition: border-color 150ms ease, background 150ms ease, color 150ms ease;
  }}
  .btn-test:hover {{
    border-color: var(--accent);
    background: var(--accent-soft);
    color: var(--ink);
  }}
  .meter-wrap {{
    display: flex;
    flex-direction: column;
    gap: 4px;
    padding: 7px 9px;
    border-radius: 7px;
    background: var(--surface-elevated);
    border: 1px solid var(--border);
  }}
  .meter-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 11px;
    color: var(--ink-muted);
  }}
  .meter-pct {{
    font-variant-numeric: tabular-nums;
    color: var(--ink-body);
  }}
  .meter-track {{
    position: relative;
    width: 100%;
    height: 6px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.16);
    overflow: hidden;
  }}
  .meter-fill {{
    width: 0%;
    height: 100%;
    border-radius: 999px;
    background: var(--accent);
    transition: width 60ms ease-out, background 120ms ease;
  }}
  .meter-fill.clip {{
    background: var(--warn);
  }}
  .meter-peak {{
    position: absolute;
    top: 0;
    bottom: 0;
    width: 2px;
    left: 0%;
    background: rgba(248, 250, 252, 0.72);
    opacity: 0;
    transition: left 120ms ease-out, opacity 180ms ease;
  }}
  .hint-line {{
    font-size: 11px;
    color: var(--ink-muted);
  }}
  .warn-line {{
    display: none;
    padding: 5px 8px;
    border-radius: 6px;
    background: var(--warn-soft);
    border: 1px solid rgba(245, 158, 11, 0.32);
    color: #fcd34d;
    font-size: 11px;
  }}
  .warn-line.visible {{
    display: block;
  }}
  .segmented {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 3px;
    padding: 3px;
    border-radius: 8px;
    background: var(--surface-elevated);
    border: 1px solid var(--border);
  }}
  .seg-btn {{
    height: 28px;
    border: none;
    border-radius: 6px;
    background: transparent;
    color: var(--ink-muted);
    font-size: 12px;
    font-weight: 500;
    cursor: pointer;
    transition: background 150ms ease, color 150ms ease;
  }}
  .seg-btn:hover {{
    color: var(--ink);
  }}
  .seg-btn.active {{
    background: var(--accent-soft);
    color: var(--ink);
    box-shadow: inset 0 0 0 1px rgba(56, 189, 248, 0.42);
  }}
  .switch-list {{
    display: flex;
    flex-direction: column;
    border-radius: 8px;
    background: var(--surface-elevated);
    border: 1px solid var(--border);
    overflow: hidden;
  }}
  .switch-row {{
    width: 100%;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding: 8px 10px;
    border: none;
    border-bottom: 1px solid rgba(148, 163, 184, 0.12);
    background: transparent;
    color: var(--ink-body);
    font-size: 12px;
    text-align: left;
    cursor: pointer;
    transition: background 140ms ease, color 140ms ease;
  }}
  .switch-row:last-child {{
    border-bottom: none;
  }}
  .switch-row:hover {{
    background: var(--surface-hover);
    color: var(--ink);
  }}
  .switch-pill {{
    position: relative;
    width: 32px;
    height: 18px;
    border-radius: 999px;
    background: rgba(148, 163, 184, 0.28);
    flex-shrink: 0;
    transition: background 160ms cubic-bezier(0.16, 1, 0.3, 1);
  }}
  .switch-thumb {{
    position: absolute;
    top: 2px;
    left: 2px;
    width: 14px;
    height: 14px;
    border-radius: 50%;
    background: #e2e8f0;
    transition: transform 160ms cubic-bezier(0.16, 1, 0.3, 1), background 160ms ease;
  }}
  .switch-row[aria-checked="true"] .switch-pill {{
    background: var(--accent);
  }}
  .switch-row[aria-checked="true"] .switch-thumb {{
    transform: translateX(14px);
    background: #0b1120;
  }}
  .qs-footer {{
    margin-top: auto;
    display: flex;
    align-items: center;
    justify-content: space-between;
    padding-top: 8px;
    border-top: 1px solid var(--border);
  }}
  .btn-quit {{
    height: 28px;
    padding: 0 10px;
    border-radius: 6px;
    border: 1px solid transparent;
    background: transparent;
    color: var(--ink-muted);
    font-size: 11.5px;
    font-weight: 500;
    cursor: pointer;
    transition: background 140ms ease, color 140ms ease, border-color 140ms ease;
  }}
  .btn-quit:hover {{
    background: var(--danger-soft);
    border-color: rgba(248, 113, 113, 0.35);
    color: var(--danger);
  }}
  @media (prefers-reduced-motion: reduce) {{
    .qs-shell, .qs-select, .btn-test, .meter-fill, .meter-peak,
    .seg-btn, .switch-row, .switch-pill, .switch-thumb, .btn-quit {{
      transition: none !important;
    }}
  }}
</style>
</head>
<body>
<div class="qs-shell" role="dialog" aria-label="BoteX Ears Quick Settings">
  <div class="qs-header">
    <div class="qs-brand">
      <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="#38bdf8" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
        <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
        <line x1="12" x2="12" y1="19" y2="22" />
      </svg>
      <span class="qs-title">BoteX Ears</span>
    </div>
    <div class="daemon-pill" id="daemonPill">
      <span class="dot warn" id="daemonDot"></span>
      <span id="daemonLabel">Offline</span>
    </div>
  </div>

  <div class="qs-section">
    <div class="field-group">
      <div class="field-label-row">
        <label class="field-label" for="inputSelect">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M12 2a3 3 0 0 0-3 3v7a3 3 0 0 0 6 0V5a3 3 0 0 0-3-3Z" />
            <path d="M19 10v2a7 7 0 0 1-14 0v-2" />
          </svg>
          Input microphone
        </label>
      </div>
      <select class="qs-select" id="inputSelect"></select>
      <div class="warn-line" id="inputWarning"></div>
      <div class="meter-wrap">
        <div class="meter-head">
          <span id="meterHint">Speak to test input level</span>
          <span class="meter-pct" id="meterPct">0%</span>
        </div>
        <div class="meter-track" role="meter" aria-label="Microphone level" aria-valuemin="0" aria-valuemax="100" aria-valuenow="0" id="meterTrack">
          <div class="meter-fill" id="meterFill"></div>
          <div class="meter-peak" id="meterPeak"></div>
        </div>
      </div>
    </div>

    <div class="field-group">
      <div class="field-label-row">
        <label class="field-label" for="outputSelect">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" />
            <path d="M15.54 8.46a5 5 0 0 1 0 7.07" />
          </svg>
          Output audio
        </label>
      </div>
      <div class="select-row">
        <select class="qs-select" id="outputSelect"></select>
        <button class="btn-test" type="button" id="testOutputBtn">Test</button>
      </div>
      <div class="warn-line" id="outputWarning"></div>
      <div class="hint-line">SAPI5 fallback uses Windows default.</div>
    </div>
  </div>

  <div class="qs-section">
    <div class="segmented" role="group" aria-label="Activation mode">
      <button class="seg-btn active" type="button" id="modePttBtn" data-mode="ptt">Push-To-Talk</button>
      <button class="seg-btn" type="button" id="modeMutedBtn" data-mode="muted">Muted</button>
    </div>

    <div class="field-group">
      <div class="field-label-row">
        <span class="field-label">Memory context egress</span>
      </div>
      <div class="segmented" role="group" aria-label="Memory context egress">
        <button class="seg-btn" type="button" data-egress="off">Off</button>
        <button class="seg-btn active" type="button" data-egress="local_only">Local</button>
        <button class="seg-btn" type="button" data-egress="cloud_allowed">Cloud</button>
      </div>
    </div>

    <div class="switch-list">
      <button class="switch-row" type="button" role="switch" aria-checked="false" data-toggle="multi_turn">
        <span>Multi-turn follow-up</span>
        <span class="switch-pill"><span class="switch-thumb"></span></span>
      </button>
      <button class="switch-row" type="button" role="switch" aria-checked="false" data-toggle="dnd">
        <span>Do not disturb</span>
        <span class="switch-pill"><span class="switch-thumb"></span></span>
      </button>
      <button class="switch-row" type="button" role="switch" aria-checked="false" data-toggle="privacy">
        <span>Bystander privacy</span>
        <span class="switch-pill"><span class="switch-thumb"></span></span>
      </button>
      <button class="switch-row" type="button" role="switch" aria-checked="false" data-toggle="headphone">
        <span>Headphone mode</span>
        <span class="switch-pill"><span class="switch-thumb"></span></span>
      </button>
    </div>
  </div>

  <div class="qs-footer">
    <span class="hint-line">Esc to close</span>
    <button class="btn-quit" type="button" id="quitBtn">Quit BoteX Ears</button>
  </div>
</div>

<script>
(function () {{
  const inputSelect = document.getElementById("inputSelect");
  const outputSelect = document.getElementById("outputSelect");
  const inputWarning = document.getElementById("inputWarning");
  const outputWarning = document.getElementById("outputWarning");
  const daemonDot = document.getElementById("daemonDot");
  const daemonLabel = document.getElementById("daemonLabel");
  const meterFill = document.getElementById("meterFill");
  const meterPeak = document.getElementById("meterPeak");
  const meterPct = document.getElementById("meterPct");
  const meterHint = document.getElementById("meterHint");
  const meterTrack = document.getElementById("meterTrack");
  const modePttBtn = document.getElementById("modePttBtn");
  const modeMutedBtn = document.getElementById("modeMutedBtn");
  const testOutputBtn = document.getElementById("testOutputBtn");
  const quitBtn = document.getElementById("quitBtn");
  const switchRows = Array.from(document.querySelectorAll(".switch-row"));
  const egressBtns = Array.from(document.querySelectorAll("[data-egress]"));

  let peakLevel = 0;

  function api() {{
    return (window.pywebview && window.pywebview.api) ? window.pywebview.api : null;
  }}

  function populateSelect(selectEl, devices, selectedKey) {{
    while (selectEl.firstChild) {{
      selectEl.removeChild(selectEl.firstChild);
    }}
    const defaultOpt = document.createElement("option");
    defaultOpt.value = "";
    defaultOpt.textContent = "System default";
    selectEl.appendChild(defaultOpt);

    let matched = !selectedKey;
    for (const dev of (devices || [])) {{
      const opt = document.createElement("option");
      opt.value = String(dev.key || "");
      const base = String(dev.label || dev.key || "Unknown");
      opt.textContent = dev.is_default ? (base + " (default)") : base;
      opt.title = opt.textContent;
      if (selectedKey && opt.value === selectedKey) {{
        matched = true;
      }}
      selectEl.appendChild(opt);
    }}
    selectEl.value = matched ? (selectedKey || "") : "";
  }}

  function setWarning(el, text) {{
    const msg = String(text || "").trim();
    el.textContent = msg;
    if (msg) {{
      el.classList.add("visible");
    }} else {{
      el.classList.remove("visible");
    }}
  }}

  window.__botexApplyState = function (state) {{
    if (!state || typeof state !== "object") return;
    populateSelect(inputSelect, state.inputs || [], state.input_device || "");
    populateSelect(outputSelect, state.outputs || [], state.output_device || "");
    setWarning(inputWarning, state.input_warning || "");
    setWarning(outputWarning, state.output_warning || "");

    const connected = Boolean(state.daemon_connected);
    daemonDot.className = "dot " + (connected ? "ok" : "warn");
    daemonLabel.textContent = connected ? "Connected" : "Offline";

    const mode = String(state.mode || "ptt");
    modePttBtn.classList.toggle("active", mode !== "muted");
    modeMutedBtn.classList.toggle("active", mode === "muted");

    const toggles = state.toggles || {{}};
    for (const row of switchRows) {{
      const key = row.getAttribute("data-toggle");
      const val = Boolean(toggles[key]);
      row.setAttribute("aria-checked", val ? "true" : "false");
    }}

    const egress = String(state.egress_policy || "local_only");
    for (const btn of egressBtns) {{
      btn.classList.toggle("active", btn.getAttribute("data-egress") === egress);
    }}
  }};

  window.__botexSetLevel = function (rms, hint) {{
    const clamped = Math.max(0, Math.min(1, Number(rms) || 0));
    // Boost quiet speech visually while preserving clip visibility at >= 0.85.
    const visual = Math.min(1, Math.pow(clamped, 0.55));
    const pct = Math.round(visual * 100);
    if (visual > peakLevel) {{
      peakLevel = visual;
    }} else {{
      peakLevel = Math.max(visual, peakLevel - 0.03);
    }}
    meterFill.style.width = pct + "%";
    meterFill.classList.toggle("clip", clamped >= 0.85);
    meterPeak.style.left = Math.round(peakLevel * 100) + "%";
    meterPeak.style.opacity = peakLevel > 0.03 ? "1" : "0";
    meterPct.textContent = pct + "%";
    meterTrack.setAttribute("aria-valuenow", String(pct));
    if (typeof hint === "string" && hint) {{
      meterHint.textContent = hint;
    }} else if (clamped >= 0.85) {{
      meterHint.textContent = "Signal high — lower gain";
    }} else if (clamped > 0.03) {{
      meterHint.textContent = "Receiving audio";
    }} else {{
      meterHint.textContent = "Speak to test input level";
    }}
  }};

  inputSelect.addEventListener("change", function () {{
    const bridge = api();
    peakLevel = 0;
    if (bridge && bridge.set_input) bridge.set_input(inputSelect.value || "");
  }});

  outputSelect.addEventListener("change", function () {{
    const bridge = api();
    if (bridge && bridge.set_output) bridge.set_output(outputSelect.value || "");
  }});

  testOutputBtn.addEventListener("click", function () {{
    const bridge = api();
    if (bridge && bridge.test_output) bridge.test_output();
  }});

  modePttBtn.addEventListener("click", function () {{
    const bridge = api();
    if (bridge && bridge.set_mode) bridge.set_mode("ptt");
  }});

  modeMutedBtn.addEventListener("click", function () {{
    const bridge = api();
    if (bridge && bridge.set_mode) bridge.set_mode("muted");
  }});

  for (const row of switchRows) {{
    row.addEventListener("click", function () {{
      const key = row.getAttribute("data-toggle");
      const next = row.getAttribute("aria-checked") !== "true";
      row.setAttribute("aria-checked", next ? "true" : "false");
      const bridge = api();
      if (bridge && bridge.set_toggle) bridge.set_toggle(key, next);
    }});
  }}

  for (const btn of egressBtns) {{
    btn.addEventListener("click", function () {{
      const policy = btn.getAttribute("data-egress") || "local_only";
      for (const b of egressBtns) {{
        b.classList.toggle("active", b === btn);
      }}
      const bridge = api();
      if (bridge && bridge.set_egress_policy) bridge.set_egress_policy(policy);
    }});
  }}

  quitBtn.addEventListener("click", function () {{
    const bridge = api();
    if (bridge && bridge.quit_app) bridge.quit_app();
  }});

  document.addEventListener("keydown", function (ev) {{
    if (ev.key === "Escape") {{
      const bridge = api();
      if (bridge && bridge.dismiss) bridge.dismiss();
    }}
  }});

  window.addEventListener("blur", function () {{
    const bridge = api();
    if (bridge && bridge.dismiss) bridge.dismiss();
  }});
}})();
</script>
</body>
</html>
"""


__all__ = [
    "QUICK_SETTINGS_CSP",
    "QUICK_SETTINGS_HEIGHT_PX",
    "QUICK_SETTINGS_WIDTH_PX",
    "build_quick_settings_html",
]
