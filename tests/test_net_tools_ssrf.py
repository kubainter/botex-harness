# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Characterization tests for botex/tools/net_tools.py SSRF and URL guards."""

from __future__ import annotations

import socket
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from botex.tools import net_tools


def _addrinfo(ip: str, family: int | None = None):
    if family is None:
        family = socket.AF_INET6 if ":" in ip else socket.AF_INET
    return (
        family,
        socket.SOCK_STREAM,
        6,
        "",
        (ip, 443, 0, 0) if family == socket.AF_INET6 else (ip, 443),
    )


# ---------------------------------------------------------------------------
# _normalize_host / _host_allowed
# ---------------------------------------------------------------------------


def test_normalize_host_idna_and_trailing_dot():
    assert net_tools._normalize_host("Example.COM.") == "example.com"
    assert net_tools._normalize_host("bücher.example.") == "xn--bcher-kva.example"
    assert net_tools._normalize_host("::1") == "::1"
    assert net_tools._normalize_host("") == ""


def test_host_allowed_exact_and_subdomain_boundaries():
    assert net_tools._host_allowed("example.com", ["example.com"]) is True
    assert net_tools._host_allowed("docs.example.com", ["example.com"]) is True
    assert net_tools._host_allowed("docs.example.com", ["*.example.com"]) is True
    # Suffix confusion must NOT match.
    assert net_tools._host_allowed("notexample.com", ["example.com"]) is False
    assert net_tools._host_allowed("evil-example.com", ["*.example.com"]) is False
    # IDNA canonicalization across rule and target.
    assert net_tools._host_allowed("bücher.example", ["xn--bcher-kva.example"]) is True
    assert net_tools._host_allowed("sub.bücher.example", ["xn--bcher-kva.example"]) is True


# ---------------------------------------------------------------------------
# _parse_url / _url_allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "file:///etc/passwd",
        "ftp://example.com/a",
        "javascript:alert(1)",
        "/relative/path",
        "https://user:pass@example.com/",
        "https://example.com:8443/",
        "http://example.com:8080/",
        "https://example.com/\r\nX-Injected: 1",
        "https://example.com/" + "a" * 2048,
    ],
)
def test_parse_url_rejects_unsafe_shapes(bad_url: str):
    with pytest.raises(ValueError):
        net_tools._parse_url(bad_url)


def test_parse_url_accepts_default_ports():
    assert net_tools._effective_port(net_tools._parse_url("http://example.com:80/a")) == 80
    assert net_tools._effective_port(net_tools._parse_url("https://example.com:443/a")) == 443
    assert net_tools._effective_port(net_tools._parse_url("https://example.com/a")) == 443


def test_url_allowed_scheme_port_path_and_query_boundaries():
    https_api = net_tools._parse_url("https://api.example.com/v1/items")
    http_api = net_tools._parse_url("http://api.example.com/v1/items")

    # Scheme boundary
    assert net_tools._url_allowed(https_api, ["https://api.example.com/v1/"]) is True
    assert net_tools._url_allowed(http_api, ["https://api.example.com/v1/"]) is False

    # Trailing slash enables prefix matching; without trailing slash exact match only.
    assert net_tools._url_allowed(https_api, ["https://api.example.com/v1"]) is False
    exact = net_tools._parse_url("https://api.example.com/v1")
    assert net_tools._url_allowed(exact, ["https://api.example.com/v1"]) is True

    # Explicit query must match verbatim.
    q_ok = net_tools._parse_url("https://api.example.com/search?q=botex")
    q_other = net_tools._parse_url("https://api.example.com/search?q=other")
    assert net_tools._url_allowed(q_ok, ["https://api.example.com/search?q=botex"]) is True
    assert net_tools._url_allowed(q_other, ["https://api.example.com/search?q=botex"]) is False

    # Default port equivalence (:443 == implicit https).
    explicit_port = net_tools._parse_url("https://api.example.com:443/v1/items")
    assert net_tools._url_allowed(explicit_port, ["https://api.example.com/v1/"]) is True

    # Root rule allows any path under same host/scheme.
    assert net_tools._url_allowed(https_api, ["https://api.example.com"]) is True
    # Invalid rule entries are safely ignored.
    assert net_tools._url_allowed(https_api, ["not-a-url", "ftp://api.example.com/"]) is False


# ---------------------------------------------------------------------------
# _public_ips (SSRF blocking)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "blocked_ip",
    [
        "127.0.0.1",
        "10.0.0.1",
        "172.16.0.5",
        "192.168.1.1",
        "169.254.169.254",
        "0.0.0.0",
        "::1",
        "fc00::1",
        "fe80::1",
    ],
)
def test_public_ips_rejects_non_public_addresses(blocked_ip: str):
    with patch.object(socket, "getaddrinfo", return_value=[_addrinfo(blocked_ip)]):
        with pytest.raises(ValueError, match="non-public"):
            net_tools._public_ips("example.com", "https")


def test_public_ips_rejects_mixed_public_and_private_dns_response():
    infos = [_addrinfo("93.184.216.34"), _addrinfo("127.0.0.1")]
    with patch.object(socket, "getaddrinfo", return_value=infos):
        with pytest.raises(ValueError, match="non-public"):
            net_tools._public_ips("example.com", "https")


def test_public_ips_returns_sorted_global_addresses():
    infos = [_addrinfo("93.184.216.35"), _addrinfo("93.184.216.34")]
    with patch.object(socket, "getaddrinfo", return_value=infos):
        assert net_tools._public_ips("Example.COM.", "https") == [
            "93.184.216.34",
            "93.184.216.35",
        ]


def test_public_ips_handles_gaierror_and_empty():
    with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("fail")):
        with pytest.raises(ValueError, match="could not be resolved"):
            net_tools._public_ips("missing.example", "https")
    with patch.object(socket, "getaddrinfo", return_value=[]):
        with pytest.raises(ValueError, match="could not be resolved"):
            net_tools._public_ips("empty.example", "https")


# ---------------------------------------------------------------------------
# Redirect revalidation in _read_url_sync
# ---------------------------------------------------------------------------


class _FakeConn:
    def __init__(self, response):
        self._response = response
        self.closed = False

    def request(self, method, path, headers=None):
        self.last = (method, path, headers)

    def getresponse(self):
        return self._response

    def close(self):
        self.closed = True


def _fake_response(status: int, headers: dict[str, str], body: bytes = b""):
    return SimpleNamespace(
        status=status,
        getheader=lambda key, default=None: headers.get(key, default),
        read=lambda n=-1: body if n < 0 else body[:n],
    )


def test_read_url_sync_revalidates_redirect_target_against_allowlist_and_ssrf():
    hop1 = _fake_response(302, {"Location": "http://127.0.0.1/secret"})
    with (
        patch.object(net_tools, "_public_ips", return_value=["93.184.216.34"]),
        patch.object(net_tools, "_connection", return_value=_FakeConn(hop1)),
    ):
        res = net_tools._read_url_sync(
            "https://example.com/start",
            allowed_hosts=["example.com"],
            allowed_urls=[],
            policy="allowlist",
            timeout_s=5,
            max_bytes=1024,
            max_redirects=3,
        )
    assert res["ok"] is False
    assert "not authorized" in res["error"]

    # Even in public policy, redirecting to a loopback IP must fail SSRF check.
    def _fake_dns(host, scheme="https"):
        if host == "127.0.0.1":
            raise ValueError("Host resolves to a non-public address: 127.0.0.1")
        return ["93.184.216.34"]

    hop_public = _fake_response(301, {"Location": "http://127.0.0.1/meta"})
    with (
        patch.object(net_tools, "_public_ips", side_effect=_fake_dns),
        patch.object(net_tools, "_connection", return_value=_FakeConn(hop_public)),
    ):
        res_ssrf = net_tools._read_url_sync(
            "https://example.com/start",
            allowed_hosts=[],
            allowed_urls=[],
            policy="public",
            timeout_s=5,
            max_bytes=1024,
            max_redirects=3,
        )
    assert res_ssrf["ok"] is False
    assert "non-public" in res_ssrf["error"]


def test_read_url_sync_blocks_excess_redirects_and_missing_location():
    missing_loc = _fake_response(302, {})
    with (
        patch.object(net_tools, "_public_ips", return_value=["93.184.216.34"]),
        patch.object(net_tools, "_connection", return_value=_FakeConn(missing_loc)),
    ):
        res = net_tools._read_url_sync(
            "https://example.com/a",
            allowed_hosts=["example.com"],
            allowed_urls=[],
            policy="allowlist",
            timeout_s=5,
            max_bytes=1024,
            max_redirects=2,
        )
    assert res == {"ok": False, "error": "Redirect without Location."}

    loop_resp = _fake_response(302, {"Location": "https://example.com/next"})
    with (
        patch.object(net_tools, "_public_ips", return_value=["93.184.216.34"]),
        patch.object(net_tools, "_connection", side_effect=lambda *a: _FakeConn(loop_resp)),
    ):
        res_loop = net_tools._read_url_sync(
            "https://example.com/next",
            allowed_hosts=["example.com"],
            allowed_urls=[],
            policy="allowlist",
            timeout_s=5,
            max_bytes=1024,
            max_redirects=1,
        )
    assert res_loop["ok"] is False
    assert "Too many redirects" in res_loop["error"]


def test_read_url_sync_wraps_text_and_rejects_binary_content_type():
    binary = _fake_response(200, {"Content-Type": "application/octet-stream"}, b"\x00\x01")
    with (
        patch.object(net_tools, "_public_ips", return_value=["93.184.216.34"]),
        patch.object(net_tools, "_connection", return_value=_FakeConn(binary)),
    ):
        res_bin = net_tools._read_url_sync(
            "https://example.com/file.bin",
            allowed_hosts=["example.com"],
            allowed_urls=[],
            policy="allowlist",
            timeout_s=5,
            max_bytes=1024,
            max_redirects=1,
        )
    assert res_bin["ok"] is False
    assert "Unsupported content type" in res_bin["error"]

    ok_resp = _fake_response(200, {"Content-Type": "text/plain; charset=utf-8"}, b"hello world")
    with (
        patch.object(net_tools, "_public_ips", return_value=["93.184.216.34"]),
        patch.object(net_tools, "_connection", return_value=_FakeConn(ok_resp)),
    ):
        res_ok = net_tools._read_url_sync(
            "https://example.com/hi.txt",
            allowed_hosts=["example.com"],
            allowed_urls=[],
            policy="allowlist",
            timeout_s=5,
            max_bytes=5,
            max_redirects=1,
        )
    assert res_ok["ok"] is True
    assert res_ok["truncated"] is True
    assert "untrusted_web_content" in res_ok["content"]
    assert "hello" in res_ok["content"]
