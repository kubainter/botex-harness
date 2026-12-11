"""Signed-cookie gate for the public PWA static surface.

Anonymous requests for non-/api, non-/mcp paths are redirected to /gate;
the gate page exchanges a Bearer token for an HttpOnly botex_gate cookie.
The cookie is a stateless HMAC over an expiry timestamp, keyed by the
configured access-token material, so token rotation invalidates it.
"""

import hashlib
import hmac
import os
import time
from typing import Optional

GATE_COOKIE = "botex_gate"
GATE_PATH = "/gate"
GATE_TTL_SECONDS = 30 * 24 * 3600

GATE_PAGE_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Access Required</title>
<style>
  :root { color-scheme: dark; }
  * { box-sizing: border-box; }
  body {
    margin: 0; min-height: 100vh; display: grid; place-items: center;
    background: #0b1120; color: #e2e8f0;
    font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
  }
  main {
    width: min(92vw, 380px); padding: 28px; border-radius: 14px;
    background: #111827; border: 1px solid #1f2937;
    box-shadow: 0 20px 45px rgba(0, 0, 0, .45);
  }
  h1 { margin: 0 0 8px; font-size: 18px; font-weight: 600; }
  p { margin: 0 0 18px; font-size: 13px; color: #94a3b8; }
  label { display: block; font-size: 12px; color: #cbd5e1; margin-bottom: 6px; }
  input {
    width: 100%; padding: 10px 12px; border-radius: 8px;
    border: 1px solid #334155; background: #0f172a; color: #f8fafc;
    font-size: 14px; outline: none;
  }
  input:focus { border-color: #38bdf8; }
  button {
    width: 100%; margin-top: 14px; padding: 10px 14px; border-radius: 8px;
    border: 0; background: #0284c7; color: #f8fafc;
    font-size: 14px; font-weight: 600; cursor: pointer;
  }
  button:disabled { opacity: .6; cursor: wait; }
  #gate-error {
    margin-top: 12px; min-height: 18px; font-size: 12px; color: #fb7185;
  }
</style>
</head>
<body>
<main>
  <h1>Access Required</h1>
  <p>Enter your access token to continue.</p>
  <form id="gate-form" autocomplete="off">
    <label for="gate-token">Access token</label>
    <input id="gate-token" name="token" type="password" required autofocus placeholder="Token">
    <button id="gate-submit" type="submit">Unlock</button>
    <div id="gate-error" role="alert"></div>
  </form>
</main>
<script>
(function () {
  var form = document.getElementById('gate-form');
  var input = document.getElementById('gate-token');
  var btn = document.getElementById('gate-submit');
  var err = document.getElementById('gate-error');
  form.addEventListener('submit', function (ev) {
    ev.preventDefault();
    var token = (input.value || '').trim();
    if (!token) return;
    btn.disabled = true;
    err.textContent = '';
    fetch('/api/auth/gate', {
      method: 'POST',
      headers: { 'Authorization': 'Bearer ' + token },
      credentials: 'same-origin'
    }).then(function (res) {
      if (res.ok) {
        try { localStorage.setItem('botex_access_token', token); } catch (_) {}
        var target = location.hash ? '/' + location.hash : '/';
        location.replace(target);
        return;
      }
      err.textContent = res.status === 401 || res.status === 403
        ? 'Invalid access token.'
        : 'Authentication failed (' + res.status + ').';
      btn.disabled = false;
    }).catch(function () {
      err.textContent = 'Network error. Please try again.';
      btn.disabled = false;
    });
  });
})();
</script>
</body>
</html>
"""


def _gate_key() -> bytes:
    token_hash = os.environ.get("BOTEX_ACCESS_TOKEN_HASH", "").strip().strip('"').strip("'")
    if token_hash:
        return hashlib.sha256(f"gate:{token_hash}".encode()).digest()
    token = os.environ.get("BOTEX_ACCESS_TOKEN", "").strip().strip('"').strip("'")
    return hashlib.sha256(f"gate:{token}".encode()).digest()


def issue_gate_cookie() -> str:
    exp = int(time.time()) + GATE_TTL_SECONDS
    sig = hmac.new(_gate_key(), str(exp).encode(), hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"


def verify_gate_cookie(value: Optional[str]) -> bool:
    if not value or "." not in value:
        return False
    exp_s, sig = value.rsplit(".", 1)
    if not exp_s.isdigit() or int(exp_s) < int(time.time()):
        return False
    expected = hmac.new(_gate_key(), exp_s.encode(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def gate_cookie_from_headers(headers: dict) -> Optional[str]:
    raw = headers.get(b"cookie", b"").decode("latin1", errors="ignore")
    for part in raw.split(";"):
        name, _, val = part.strip().partition("=")
        if name == GATE_COOKIE:
            return val
    return None
