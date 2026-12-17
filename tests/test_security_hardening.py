# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Regression tests for the pre-release security hardening (bind host, event masking,
child env sanitization, node inline-eval policy)."""

import json
from pathlib import Path

import pytest

import server as botex_server
from botex import exec_tools
from botex.config import DEFAULTS
from botex.events import TaskEventEmitter, _mask_data
from botex.tools.security import mask_secrets

SECRET = "sk-or-v1-" + "a1b2c3d4e5f6a7b8c9d0e1f2a3b4c5d6e7f8a9b0c1d2e3f4"


def test_mask_secrets_quoted_key_value_pairs():
    # JSON object and dict-repr forms: quote between key name and separator
    masked = mask_secrets('{"api_key": "plainsecretvalue"}')
    assert "plainsecretvalue" not in masked
    assert "[REDACTED]" in masked

    masked = mask_secrets("{'token': 'abc1234567'}")
    assert "abc1234567" not in masked
    assert "[REDACTED]" in masked

    # YAML-ish single-quoted value
    masked = mask_secrets("api_key: 'val123456'")
    assert "val123456" not in masked

    # Compact JSON: the following pair must not be swallowed
    masked = mask_secrets('{"token":"abc123","next":1}')
    assert "abc123" not in masked
    assert '"next":1' in masked

    # Existing bare forms keep masking (regression)
    assert "[REDACTED]" in mask_secrets("token: ghp_xxxx")
    assert "[REDACTED]" in mask_secrets("api_key=val12345678")
    assert "[REDACTED]" in mask_secrets('token = "abc123"')

    # Identifier words ending in a key name are not secrets
    for text in ("token_ring", "tokenizer", "mytokenize"):
        assert mask_secrets(text) == text

    # Min-length guard still applies inside quotes
    assert mask_secrets('"token": "short"') == '"token": "short"'


def test_mask_secrets_google_oauth2_access_token():
    token = "ya29.a0AfH6SMBxExampleToken1234567890"
    masked = mask_secrets(f"access token: {token}")
    assert token not in masked
    assert "[REDACTED]" in masked


def test_cloud_cli_refuses_public_bind_without_token(monkeypatch):
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    with pytest.raises(SystemExit) as exc:
        botex_server._cli_cloud(["--host", "0.0.0.0"])
    assert exc.value.code == 2


def test_cloud_cli_default_host_is_loopback(monkeypatch):
    import uvicorn

    captured = {}
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update(kw))
    botex_server._cli_cloud([])
    assert captured["host"] == "127.0.0.1"


def test_cloud_cli_allows_public_bind_with_token(monkeypatch):
    import uvicorn

    captured = {}
    monkeypatch.setenv("BOTEX_ACCESS_TOKEN", "tok-123")
    monkeypatch.setattr(uvicorn, "run", lambda app, **kw: captured.update(kw))
    botex_server._cli_cloud(["--host", "0.0.0.0"])
    assert captured["host"] == "0.0.0.0"


def test_event_masking_is_recursive_and_bounded():
    data = {
        "tool": {"args": {"auth": f"Bearer {SECRET}"}, "list": [f"KEY={SECRET}"]},
        "plain": "ok",
    }
    masked = _mask_data(data)
    assert SECRET not in repr(masked)
    assert masked["plain"] == "ok"

    cyc: dict = {"a": 1}
    cyc["self"] = cyc
    assert "[CIRCULAR]" in repr(_mask_data({"x": cyc}))

    deep: dict = {}
    cur = deep
    for _ in range(20):
        cur["n"] = {}
        cur = cur["n"]
    assert "[TRUNCATED_NESTING]" in repr(_mask_data({"x": deep}))


def test_emitter_masks_nested_payload():
    em = TaskEventEmitter("t-sec")
    em.emit("tool_call", payload={"headers": {"x": f"Bearer {SECRET}"}})
    assert SECRET not in repr(em._buf)


@pytest.mark.parametrize(
    "name,secret",
    [
        ("OPENAI_KEY", True),
        ("ANTHROPIC_KEY", True),
        ("AWS_ACCESS_KEY_ID", True),
        ("PRIVATE_KEY", True),
        ("KEY_FILE", True),
        ("OPENROUTER_API_KEY", True),
        ("GITHUB_TOKEN", True),
        ("KEYBOARD", False),
        ("MONKEYPATCH_DIR", False),
        ("PATH", False),
        ("HOME", False),
    ],
)
def test_secret_env_regex(name, secret):
    assert bool(exec_tools._SECRET_ENV_RE.search(name)) is secret


@pytest.mark.parametrize(
    "cmd",
    [
        "node -e 1",
        "node --eval 1",
        "node -p 1",
        "node --print 1",
        "node -pe 1",
        "node --eval=1",
        "node --no-warnings -e 1",
    ],
)
def test_node_inline_eval_denied(cmd):
    err = exec_tools.command_policy_error(cmd, allowlist=["node"], deny_args=[])
    assert "denied" in err


def test_node_script_with_script_args_allowed():
    err = exec_tools.command_policy_error(
        "node build.js -e production", allowlist=["node"], deny_args=[]
    )
    assert err == ""


_EXEC_POLICY = {
    "allowlist": [*DEFAULTS["exec"]["allowlist"], "cd", "ls", "dir"],
    "deny_args": DEFAULTS["exec"]["deny_args"],
}


@pytest.mark.parametrize(
    "cmd",
    [
        "git -C /tmp status",
        "git -C /tmp commit -m x",
        "git -C/tmp status",
        "git --no-pager -C/tmp status",
        "git --no-pager -C /tmp status",
        "git -C../x status",
        "git --git-dir /x status",
        "git --git-dir=/x/.git status",
        "git --work-tree /x status",
        "git --work-tree=/x status",
        "git worktree add /tmp/wt",
        "git checkout-index -a --prefix=/tmp/x/",
        "git archive HEAD -o /tmp/x.zip",
        "git show HEAD:file",
        "git remote -v",
        "git remote add upstream https://example.org/x.git",
        "npm install express",
        "npm i express",
        "npm --silent i express",
        "npm ci",
        "pip wheel requests",
        "cd ..",
        "ls ..",
        "ls ../etc",
        "ls foo/../bar",
        "pytest ../../tests",
    ],
)
def test_exec_deny_args_block_path_redirects_and_installs(cmd):
    err = exec_tools.command_policy_error(cmd, **_EXEC_POLICY)
    assert "denied" in err


def test_exec_deny_args_block_windows_backslash_traversal(monkeypatch):
    monkeypatch.setattr(exec_tools.os, "name", "nt")
    err = exec_tools.command_policy_error(r"ls ..\etc", **_EXEC_POLICY)
    assert "denied" in err


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git log",
        "git diff",
        "git log main..feature",
        "git diff main...feature",
        "ls",
        "dir",
        "ls foo..bar",
        "pytest tests/",
        "npm run test",
        "npm init",
        "npm info",
    ],
)
def test_exec_deny_args_allow_readonly_and_dotdot_lookalikes(cmd):
    err = exec_tools.command_policy_error(cmd, **_EXEC_POLICY)
    assert err == ""


def test_committed_configs_mirror_default_deny_args():
    root = Path(__file__).resolve().parent.parent
    for name in ("botex.config.json", "botex.config.example.json"):
        data = json.loads((root / name).read_text(encoding="utf-8-sig"))
        assert data["exec"]["deny_args"] == DEFAULTS["exec"]["deny_args"], name


def test_wikilink_redos_resilience():
    import time

    from botex.memory import extract_wikilinks

    payload = "`" * 100_000 + "a\n[[valid_link]]"
    t0 = time.monotonic()
    links = extract_wikilinks(payload)
    elapsed = time.monotonic() - t0
    assert elapsed < 0.25
    assert links == ["valid_link"]


def test_sanitize_error_text_strips_urls_and_secrets():
    from botex.tools.security import sanitize_error_text

    secret = "mycustomsecret123456"
    # Bare ?key= query params and userinfo survive mask_secrets alone — the
    # whole URL must go.
    out = sanitize_error_text(
        f"GET https://api.example.test/v1/models?key={secret} via https://user:{secret}@proxy.example.test failed"
    )
    assert secret not in out
    assert "api.example.test" not in out
    assert "proxy.example.test" not in out
    assert "[URL]" in out

    # Non-URL secrets still masked residually — local non-standard secret
    # shape, so only the regex (not mask_secrets key formats) can catch it.
    out2 = sanitize_error_text(f"api_key={secret} exploded")
    assert secret not in out2

    # Length cap and None tolerance.
    assert len(sanitize_error_text("x" * 500)) <= 200
    assert sanitize_error_text(None) == ""


def test_sanitize_error_text_bare_key_and_schemeless():
    from botex.tools.security import sanitize_error_text

    secret = "mycustomsecret123456"
    # Bare key= outside any URL — Google-style credential form.
    out = sanitize_error_text(f"GET /models?key={secret} failed")
    assert secret not in out
    # Scheme-less/protocol-relative URL forms.
    out2 = sanitize_error_text(f"GET //api.example.test/v1/models?key={secret}")
    assert secret not in out2
    assert "api.example.test" not in out2
    # Non-URL authorization header fragments.
    out3 = sanitize_error_text(f"Authorization: {secret} rejected")
    assert secret not in out3
    # Ordinary text without secrets survives.
    out4 = sanitize_error_text("connection reset by peer")
    assert out4 == "connection reset by peer"


def test_sanitize_error_text_redacts_bearer_token():
    from botex.tools.security import sanitize_error_text

    token = "dummy_secret_token_999"
    out = sanitize_error_text(f"HTTP 401 Authorization: Bearer {token}")
    assert token not in out
    assert "Bearer" not in out or "[REDACTED]" in out


def test_sanitize_error_text_redacts_secret_crossing_max_len_boundary():
    from botex.tools.security import sanitize_error_text

    secret = "boundarysecret987654321"
    # Secret starts near the 200-char cap: redaction must run before the final
    # trim so no unredacted secret prefix leaks at the output boundary.
    padding = "x" * 190
    out = sanitize_error_text(f"{padding} api_key={secret} tail", max_len=200)
    assert secret not in out
    assert secret[:8] not in out
    assert len(out) <= 200


# --- git_read capability: read-only git surface for review tasks ---

_GIT_READ_POLICY = {
    "allowlist": ["git"],
    "deny_args": [
        d
        for d in DEFAULTS["exec"]["deny_args"]
        if d.strip().lower() not in ("git fetch", "git show", "git remote", "git tag")
    ],
    "git_read": True,
}


@pytest.mark.parametrize(
    "cmd",
    [
        "git status",
        "git status -sb",
        "git log --oneline -5",
        "git log --all --graph",
        "git diff main...origin/feat/x",
        "git show origin/feat/x:botex/engine.py",
        "git blame botex/engine.py",
        "git fetch origin",
        "git fetch origin feat/x --depth=5",
        "git remote -v",
        "git remote show origin",
        "git remote get-url origin",
        "git branch -a",
        "git branch --show-current",
        "git tag --list",
        "git ls-remote origin",
        "git rev-parse HEAD",
        "git rev-parse --verify HEAD",
        "git rev-parse --short HEAD",
        "git ls-tree HEAD botex/",
        "git cat-file -p HEAD:server.py",
        "git cat-file -t HEAD",
        "git cat-file -s HEAD",
        "git grep -n pattern",
        "git describe --tags",
        "git shortlog -sn",
        "git ls-files",
        "git show --stat HEAD",
        "git log -p -3",
        "git reflog -5",
        "git reflog",
        "git reflog show",
        "git reflog exists HEAD",
        "git remote",
        "git tag --list v1.*",
        "git branch --list feat/*",
        "git branch --contains HEAD",
        "git tag --points-at HEAD",
        "git grep -F literal.pattern",
        "git blame -L 1,10 file",
        "git fetch -v origin",
        "git ls-remote origin refs/heads/*",
    ],
)
def test_git_read_allows_read_only_verbs(cmd):
    assert exec_tools.command_policy_error(cmd, **_GIT_READ_POLICY) == ""


@pytest.mark.parametrize(
    "cmd",
    [
        "git fetch https://evil.example/x.git",
        "git fetch git@evil.example:x/y.git",
        "git fetch ssh://evil.example/x",
        "git fetch file:///etc/repo",
        "git fetch ~/other-repo",
        "git fetch /opt/other-repo",
        "git fetch ../other-repo",
        "git fetch --upload-pack=/bin/sh",
        "git fetch -u rm",
        "git --exec-path=/tmp log",
        "git push origin main",
        "git commit -m x",
        "git checkout main",
        "git switch main",
        "git reset --hard HEAD",
        "git merge x",
        "git rebase x",
        "git clean -fd",
        "git stash",
        "git apply x.patch",
        "git worktree add /tmp/wt",
        "git config --list",
        "git branch new-branch",
        "git branch -d x",
        "git tag v1.0",
        "git tag -d v1.0",
        "git remote add upstream https://example.org/x.git",
        "git remote remove origin",
        "git -c core.sshCommand=/bin/x fetch",
        "git -c core.pager=cat log",
        "git -c core.externalDiff=cat diff",
        "git -c credential.helper=!cat fetch origin",
        "git -c alias.x=!id log",
        "git --config core.pager=cat log",
        "git --git-dir=/etc/.git status",
        "git --git-dir ../other/.git log",
        "git --work-tree=/etc status",
        "git --namespace=evil log",
        "git -C /etc status",
        "git --bare status",
        "git --no-pager log",
        "git --literal-pathspecs log",
        "git fetch ext::sh -c id",
        "git fetch fd::7/abc",
        "git fetch evil.com:repo",
        "git fetch origin main:refs/heads/x",
        "git fetch origin +main:refs/heads/x",
        "git fetch --upload-pack x",
        "git fetch --prune",
        "git fetch --prune-tags",
        "git fetch --force",
        "git fetch -f",
        "git fetch --tags",
        "git fetch --refmap=refs/heads/*",
        "git fetch --unshallow",
        "git fetch subdir/repo",
        "git fetch ./repo",
        "git ls-remote https://evil.example/x.git",
        "git ls-remote ext::x",
        "git ls-remote evil.com:repo",
        "git ls-remote /opt/other-repo",
        "git ls-remote ../other-repo",
        "git reflog expire --expire=now --all",
        "git reflog delete HEAD@{0}",
        "git log --output=/tmp/out",
        "git diff --output=/tmp/out HEAD",
        "git show --output=x HEAD",
        "git grep --output=x pattern",
        "git blame --contents=/etc/passwd -- file",
        "git diff --no-index /etc/passwd /etc/hosts",
        "git log -c",
        "git show --config=core.pager=x HEAD",
        "git rev-parse --git-common-dir",
        "git rev-parse --git-path objects",
        "git rev-parse --show-prefix",
        "git rev-parse --show-cdup",
        "git remote show ../other-repo",
        "git branch new-branch --list-extra",
        "git branch --edit-description",
        "git grep -f /etc/patterns x",
        "git grep --open-files-in-pager",
        "git blame -S /tmp/revs file",
        "git blame --revs-file=/tmp/revs file",
        "git blame --ignore-revs-file /etc/revs file",
        "git diff --ext-diff",
        "git log --ext-diff HEAD",
        "git diff --textconv",
        "git fetch --update-head-ok",
        "git cat-file --batch",
        "git cat-file --batch-check",
        "git rev-parse --git-dir",
        "git rev-parse --show-toplevel",
        "git rev-parse --absolute-git-dir",
        "git rev-parse --resolve-git-dir /etc/x",
        "git gc",
        "git submodule update --init",
        "git remote show https://evil.example/x.git",
        # Fuzzy base deny `git -C`/`git -c` also eats verb-scoped flags — a
        # deliberate over-deny; the gate need not re-admit them.
        "git grep -c pattern",
        "git diff -C main",
        "pytest -q",
        "git",
    ],
)
def test_git_read_denies_mutations_and_escapes(cmd):
    err = exec_tools.command_policy_error(cmd, **_GIT_READ_POLICY)
    assert "denied" in err or "not in the exec allowlist" in err


def test_git_read_capability_resolution():
    from botex.core.capabilities import (
        CAP_GIT_READ,
        resolve_capabilities,
        tool_allowed,
    )

    caps = resolve_capabilities("readonly", allow_git_read=True)
    assert CAP_GIT_READ in caps
    assert tool_allowed("run_command", caps) is True

    caps_edit = resolve_capabilities("edit", allow_git_read=True)
    assert CAP_GIT_READ in caps_edit


def test_readonly_still_rejects_full_exec():
    import pytest as _pt

    from botex.core.capabilities import resolve_capabilities

    with _pt.raises(ValueError):
        resolve_capabilities("readonly", allow_exec=True)


def test_git_only_allowlist_keeps_only_git_entries():
    from botex.tools.exec_tools import _binary_name, git_only_allowlist

    entries = ["git", "python", "git.exe", "npm"]
    expected = [e for e in entries if _binary_name(e) == "git"]
    assert git_only_allowlist(entries) == expected
    assert "git" in expected and "python" not in expected
    assert git_only_allowlist(["python", "npm"]) == []


def test_git_read_lifted_deny_args_shape():
    from botex.tools.exec_tools import GIT_READ_LIFTED_DENY_ARGS

    assert GIT_READ_LIFTED_DENY_ARGS == {"git fetch", "git show", "git remote", "git tag"}
