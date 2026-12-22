# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Characterization tests for botex/server/pwa_gate.py HMAC cookie gate."""

from __future__ import annotations

import time

from botex.server import pwa_gate


def test_issue_and_verify_valid_gate_cookie(monkeypatch):
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "test-secret-token")

    cookie = pwa_gate.issue_gate_cookie()
    exp_s, sig = cookie.split(".", 1)
    assert exp_s.isdigit()
    assert len(sig) == 64
    assert int(exp_s) > int(time.time())
    assert pwa_gate.verify_gate_cookie(cookie) is True


def test_verify_gate_cookie_rejects_expired(monkeypatch):
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "test-secret-token")

    now = 1_700_000_000
    monkeypatch.setattr(pwa_gate.time, "time", lambda: now)
    cookie = pwa_gate.issue_gate_cookie()
    assert pwa_gate.verify_gate_cookie(cookie) is True

    monkeypatch.setattr(pwa_gate.time, "time", lambda: now + pwa_gate.GATE_TTL_SECONDS + 1)
    assert pwa_gate.verify_gate_cookie(cookie) is False


def test_verify_gate_cookie_rejects_tampered_and_malformed(monkeypatch):
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "test-secret-token")

    cookie = pwa_gate.issue_gate_cookie()
    exp_s, sig = cookie.split(".", 1)
    bad_sig = ("0" if sig[0] != "0" else "1") + sig[1:]
    extended_exp = f"{int(exp_s) + 3600}.{sig}"

    for value in (None, "", "no-dot", "abc.deadbeef", f"{exp_s}.{bad_sig}", extended_exp, "-5.sig"):
        assert pwa_gate.verify_gate_cookie(value) is False


def test_token_rotation_invalidates_cookie(monkeypatch):
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN_HASH", raising=False)
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "token-v1")
    cookie_v1 = pwa_gate.issue_gate_cookie()
    assert pwa_gate.verify_gate_cookie(cookie_v1) is True

    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "token-v2")
    assert pwa_gate.verify_gate_cookie(cookie_v1) is False

    # BOTEX_ACCESS_TOKEN_HASH takes precedence over BOTEX_ACCESS_TOKEN.
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN_HASH", "sha256-hash-material")
    cookie_hash = pwa_gate.issue_gate_cookie()
    assert pwa_gate.verify_gate_cookie(cookie_hash) is True
    assert pwa_gate.verify_gate_cookie(cookie_v1) is False

    monkeypatch.setenv("BOTEX_ACCESS_TOKEN_HASH", "sha256-hash-rotated")
    assert pwa_gate.verify_gate_cookie(cookie_hash) is False


def test_gate_cookie_from_headers_parses_cookie_header():
    headers = {b"cookie": b"theme=dark; botex_gate=12345.abcdef; other=1=2"}
    assert pwa_gate.gate_cookie_from_headers(headers) == "12345.abcdef"
    assert pwa_gate.gate_cookie_from_headers({b"cookie": b"theme=dark"}) is None
    assert pwa_gate.gate_cookie_from_headers({}) is None
