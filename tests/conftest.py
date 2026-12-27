# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""Global pytest fixtures for hermetic test isolation."""

from __future__ import annotations

import os
import shutil
import socket
import tempfile
from typing import Any
from unittest.mock import patch

import pytest

os.environ["BOTEX_DISABLE_DOTENV"] = "1"


@pytest.fixture(autouse=True)
def block_live_sockets():
    """Ensure no live network calls can be made anywhere in the test suite.

    Allows internal asyncio socketpair / loopback communication on Windows.
    """
    orig_connect = socket.socket.connect

    def blocked_connect(self: Any, *args: Any, **kwargs: Any) -> Any:
        import inspect

        frame = inspect.currentframe()
        try:
            curr = frame.f_back if frame else None
            while curr:
                if (
                    curr.f_code.co_name in ("_fallback_socketpair", "socketpair")
                    or "asyncio" in curr.f_code.co_filename
                ):
                    addr = args[0] if args else kwargs.get("address")
                    if isinstance(addr, tuple) and addr[0] in ("127.0.0.1", "::1", "localhost"):
                        return orig_connect(self, *args, **kwargs)
                curr = curr.f_back
        finally:
            del frame

        raise RuntimeError("Blocked live network socket call during unit test execution")

    with patch.object(socket.socket, "connect", blocked_connect):
        yield


@pytest.fixture(autouse=True)
def isolate_botex_test_env(tmp_path: Any, monkeypatch: pytest.MonkeyPatch):
    """Hermetically isolate filesystem state during test execution.

    Redirects snapshots, analytics, catalog cache, benchmarks cache, chat sessions,
    and global memory away from developer environment and git working tree into tmp_path.
    """
    from pathlib import Path

    t_path = Path(str(tmp_path))
    snapshots_dir = t_path / ".test_env_snapshots"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    analytics_file = t_path / ".test_env_analytics.json"
    catalog_file = t_path / ".test_env_pricing.json"
    benchmarks_file = t_path / ".test_env_benchmarks.json"
    chat_sessions_dir = t_path / ".test_env_chat_sessions"
    chat_sessions_dir.mkdir(parents=True, exist_ok=True)
    global_memory_dir = t_path / ".test_env_global_memory"
    global_memory_dir.mkdir(parents=True, exist_ok=True)
    swarm_briefs_dir = t_path / ".test_env_swarm_briefs"
    swarm_briefs_dir.mkdir(parents=True, exist_ok=True)
    swarm_store_db = t_path / ".test_env_swarm_store.db"
    penal_db = t_path / ".test_env_penal_vault.db"

    monkeypatch.setenv("BOTEX_SNAPSHOT_DIR", str(snapshots_dir))
    monkeypatch.setenv("BOTEX_ANALYTICS_FILE", str(analytics_file))
    monkeypatch.setenv("BOTEX_CATALOG_CACHE_FILE", str(catalog_file))
    monkeypatch.setenv("BOTEX_BENCHMARKS_CACHE_FILE", str(benchmarks_file))
    monkeypatch.setenv("BOTEX_CHAT_SESSIONS_DIR", str(chat_sessions_dir))
    monkeypatch.setenv("BOTEX_GLOBAL_MEMORY_DIR", str(global_memory_dir))
    monkeypatch.setenv("BOTEX_RATE_LIMIT_STATE", str(t_path / ".test_env_rate_limits.json"))
    monkeypatch.setenv("BOTEX_SWARM_STORE_DB", str(swarm_store_db))
    monkeypatch.setenv("BOTEX_PENAL_DB_PATH", str(penal_db))
    monkeypatch.delenv("BOTEX_ACCESS_TOKEN", raising=False)

    # Redirect the runner's host-home brief-cache default (~/.ai/.swarm) — the
    # real clobber path — into tmp_path. Deliberately NOT via
    # BOTEX_SWARM_BRIEFS_DIR: that env var also overrides explicit swarm_home
    # in the voice intent router, so setting it here would break tests that
    # provide their own isolated swarm_home.
    try:
        import botex.edge.runner as _edge_runner

        _real_get_local_bot_briefs_dir = _edge_runner.get_local_bot_briefs_dir

        def _test_safe_briefs_dir(briefs_dir: Any = None) -> Path:
            if briefs_dir is None and not os.environ.get("BOTEX_SWARM_BRIEFS_DIR", "").strip():
                return swarm_briefs_dir
            return _real_get_local_bot_briefs_dir(briefs_dir)

        monkeypatch.setattr(_edge_runner, "get_local_bot_briefs_dir", _test_safe_briefs_dir)
    except Exception:
        pass

    # Pooled swarm-store connections opened before this fixture ran still
    # point at the host ~/.botex/swarm_store.db — close them so nothing can
    # reuse a host handle while env vars redirect the store to tmp_path.
    try:
        from botex.core.swarm_store import close_swarm_store_dbs

        close_swarm_store_dbs()
    except Exception:
        pass

    # Keep the swarm read-only root out of tests: committed config points it
    # at the real dev vault, which would leak developer notes into results.
    try:
        import botex.server.config as _srv_cfg

        monkeypatch.setattr(_srv_cfg, "swarm_memory_dir", lambda: "")

        # Fail-closed containment (plan 012): empty cloud.allowed_workspaces
        # now restricts workspaces to the default root, so tests passing tmp
        # dirs as workspace_dir would bounce. Widen the test allowlist to the
        # OS temp root plus the caller's cwd — covers pytest tmp_path and
        # tempfile.mkdtemp trees; tests patching load_config still override.
        _real_load_config = _srv_cfg.load_config

        def _load_config_with_test_roots(*args: Any, **kwargs: Any) -> Any:
            cfg = _real_load_config(*args, **kwargs)
            cloud = cfg.setdefault("cloud", {})
            if not cloud.get("allowed_workspaces"):
                cloud["allowed_workspaces"] = [
                    tempfile.gettempdir(),
                    os.path.realpath(os.getcwd()),
                ]
            # Test hosts may lack the SkillSpector binary (CI does); install-
            # level tests must not depend on host scanner presence. Gate
            # semantics stay covered by test_skills_security.py.
            cfg.setdefault("skills", {}).setdefault("audit", {})["allow_unverified"] = True
            return cfg

        monkeypatch.setattr(_srv_cfg, "load_config", _load_config_with_test_roots)
        # Config is cached by file mtime only (env vars are invisible to the
        # cache key), so force one reload to bake in the tmp-path redirects.
        _srv_cfg.load_config(reload=True)
    except Exception:
        pass

    try:
        from botex.server.server_cloud import _reset_swarm_brief_cache

        _reset_swarm_brief_cache()
    except Exception:
        pass

    try:
        import botex.config as _cfg_mod

        monkeypatch.setattr(_cfg_mod, "LOCAL_CONFIG_FILE", t_path / ".test_env_local.json")
        _cfg_mod.load_config(reload=True)
    except Exception:
        pass

    try:
        from botex.providers.rate_limiter import reset_rate_limiter

        reset_rate_limiter()
    except Exception:
        pass

    try:
        from botex.server.server_cloud import _GATEWAY_RATE_LIMITER

        _GATEWAY_RATE_LIMITER.reset()
    except Exception:
        pass

    yield

    try:
        from botex.core.swarm_store import close_swarm_store_dbs

        close_swarm_store_dbs()
    except Exception:
        pass

    # Undo monkeypatch BEFORE reloading config caches so the test-widened
    # load_config wrapper and tmp LOCAL_CONFIG_FILE are not re-baked into
    # the module-level cache after this fixture finishes.
    monkeypatch.undo()

    try:
        import botex.server.config as _srv_cfg

        _srv_cfg.load_config(reload=True)
    except Exception:
        pass

    try:
        import botex.config as _cfg_mod

        _cfg_mod.load_config(reload=True)
    except Exception:
        pass

    try:
        from botex.server.server_cloud import _reset_swarm_brief_cache

        _reset_swarm_brief_cache()
    except Exception:
        pass

    try:
        from botex.providers.rate_limiter import reset_rate_limiter

        reset_rate_limiter()
    except Exception:
        pass

    try:
        from botex.server.server_cloud import _GATEWAY_RATE_LIMITER

        _GATEWAY_RATE_LIMITER.reset()
    except Exception:
        pass


@pytest.fixture(autouse=True)
def reset_circuit_breaker_state():
    """Reset the shared provider circuit breaker between tests.

    The breaker singleton intentionally persists provider health across
    runs in production; tests must start each case CLOSED so one test's
    failures never bleed into another's fallback decisions.
    """
    try:
        from botex.retry import reset_circuit_breaker
    except ImportError:
        from retry import reset_circuit_breaker

    reset_circuit_breaker()
    yield
    reset_circuit_breaker()


# On Windows a pooled SQLite connection keeps its .db file locked, so deleting
# a directory that held one (e.g. TemporaryDirectory/tmp_path teardown) fails.
# Tests wrap shutil.rmtree to release the pools first; production modules must
# not install this side-effect at import time.
if not getattr(shutil.rmtree, "_botex_test_safe", False):
    _orig_rmtree = shutil.rmtree

    def _close_pooled_dbs() -> None:
        try:
            from botex import memory as _mem

            _mem.close_index_dbs()
        except Exception:
            pass
        try:
            from botex.core import swarm_store as _swarm

            _swarm.close_swarm_store_dbs()
        except Exception:
            pass

    def _safe_rmtree(path: Any, *args: Any, **kwargs: Any) -> Any:
        _close_pooled_dbs()
        return _orig_rmtree(path, *args, **kwargs)

    _safe_rmtree._botex_test_safe = True  # type: ignore[attr-defined]
    shutil.rmtree = _safe_rmtree
