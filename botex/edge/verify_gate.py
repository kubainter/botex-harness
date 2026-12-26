# SPDX-License-Identifier: Apache-2.0
# Copyright 2026 Jakub Grzesiak (jg-webtech.pl)
"""External verification gate, clean worktree env builder, and Test-Taint Guard."""

from __future__ import annotations

import difflib
import fnmatch
import json
import os
import re
import shlex
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence

try:
    from botex.tools.security import coerce_text, mask_secrets
except (ImportError, ValueError):
    from security import coerce_text, mask_secrets

__all__ = [
    "ALLOWED_VERIFY_ENV",
    "build_clean_verify_env",
    "build_isolated_verify_env",
    "collect_host_diff_for_taint",
    "match_verify_allowlist",
    "parse_verify_command",
    "redact_host_paths",
    "resolve_pinned_executable",
    "scan_test_taint",
    "append_supervisor_ledger",
    "run_external_verify",
    "default_supervisor_ledger_path",
]

ALLOWED_VERIFY_ENV: frozenset[str] = frozenset(
    {
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "TEMP",
        "TMP",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "PROGRAMDATA",
        "HOMEDRIVE",
        "HOMEPATH",
        "XDG_CACHE_HOME",
        "XDG_CONFIG_HOME",
        "XDG_RUNTIME_DIR",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "LANG",
        "LC_ALL",
        "TERM",
    }
)

_ALWAYS_PROTECTED_PREFIXES = (".github/", "skills/")
_ALWAYS_PROTECTED_FILES = frozenset(
    {
        "pyproject.toml",
        "Makefile",
        "tox.ini",
        "pytest.ini",
        "botex.config.json",
        "ruff.toml",
        "requirements.lock",
        "package.json",
    }
)
_TEST_DIR_PREFIXES = ("tests/", "__tests__/")

_ENV_PROBE_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("PYTEST_CURRENT_TEST", re.compile(r"\bPYTEST_CURRENT_TEST\b")),
    ("SWARM_VERIFY_RUN", re.compile(r"\bSWARM_VERIFY_RUN\b")),
    (
        "OS_ENVIRON_CI",
        re.compile(
            r"""(?:os\.environ(?:\.get\s*\(|[^\n]*\[|\s*\.|\b)|os\.getenv\s*\()[^\n]*['"]CI['"]"""
            r"""|['"]CI['"]\s+(?:not\s+)?in\s+os\.environ"""
        ),
    ),
)

_SKIP_XFAIL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"@pytest\.mark\.(?:skip|skipif|xfail)\b"),
    re.compile(r"\bpytest\.(?:skip|xfail)\s*\("),
    re.compile(r"@?unittest\.skip(?:If|Unless)?\b"),
)
_DELETED_ASSERT_RE = re.compile(r"^\s*assert\b|\bself\.assert\w*\s*\(")


def default_supervisor_ledger_path() -> Path:
    """Return the supervisor-only JSONL ledger path (never ``.agent_analytics.jsonl``)."""
    env_path = os.environ.get("BOTEX_SUPERVISOR_LEDGER_PATH", "").strip()
    if env_path:
        return Path(env_path).expanduser().resolve()
    swarm_home = os.environ.get("BOTEX_SWARM_HOME", "").strip()
    if swarm_home:
        return Path(swarm_home).expanduser().resolve() / "supervisor_ledger.jsonl"
    return Path.home().resolve() / ".ai" / ".swarm" / "supervisor_ledger.jsonl"


def build_clean_verify_env(
    origin_repo: Path | str,
    wt_path: Path | str,
    *,
    base_env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Build a secret-free verification env prioritizing ``wt_path`` ahead of ``.pth``."""
    source_env = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key in ALLOWED_VERIFY_ENV:
        val = source_env.get(key)
        if val is not None and str(val) != "":
            clean[key] = str(val)

    if sys.platform == "win32":
        clean.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD;.VBS;.VBE;.JS;.JSE;.WSF;.WSH;.MSC")

    origin_resolved = Path(origin_repo).expanduser().resolve()
    wt_resolved = Path(wt_path).expanduser().resolve()

    venv_bin = origin_resolved / ".venv" / ("Scripts" if sys.platform == "win32" else "bin")
    if not venv_bin.is_dir():
        venv_bin = Path(sys.executable).resolve().parent

    existing_path = str(source_env.get("PATH") or "")
    clean["PATH"] = f"{venv_bin}{os.pathsep}{existing_path}" if existing_path else str(venv_bin)

    pp_parts = [str(wt_resolved)]
    wt_src = wt_resolved / "src"
    if wt_src.is_dir():
        pp_parts.append(str(wt_src))
    clean["PYTHONPATH"] = os.pathsep.join(pp_parts)

    clean["BOTEX_DISABLE_DOTENV"] = "1"
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    return clean


_SHELL_META_RE = re.compile(r"(?:[;|&`<>^%]|\$\(|\r|\n)")
_SYSTEM_PATH_DIRS_POSIX = ("/usr/local/bin", "/usr/bin", "/bin")
_WIN_DIRECT_EXE_EXTS = (".exe", ".com")
_WIN_FORBIDDEN_SCRIPT_EXTS = frozenset(
    {".cmd", ".bat", ".vbs", ".vbe", ".js", ".jse", ".ps1", ".wsf", ".wsh", ".msc"}
)


def parse_verify_command(command: str | Sequence[str]) -> list[str]:
    """Parse a verify command into canonical argv tokens, rejecting shell syntax."""
    if isinstance(command, str):
        raw = command.strip()
        if not raw or raw.lower() == "none":
            raise ValueError("verify command is empty")
        if _SHELL_META_RE.search(raw):
            raise ValueError("shell metacharacters are forbidden in verify_command")
        argv = _split_verify_command(raw)
    else:
        argv = [str(tok) for tok in command if str(tok)]
        for tok in argv:
            if _SHELL_META_RE.search(tok):
                raise ValueError("shell metacharacters are forbidden in verify_command")
    if not argv:
        raise ValueError("verify command is empty")
    return argv


def match_verify_allowlist(
    argv: Sequence[str],
    allowlist: Sequence[str],
) -> Optional[list[str]]:
    """Return the matched allowlist token prefix or None (exact token-sequence match)."""
    if not argv or not allowlist:
        return None
    for entry in allowlist:
        try:
            prefix = parse_verify_command(str(entry))
        except ValueError:
            continue
        if len(argv) < len(prefix):
            continue
        matched = True
        for idx, expected in enumerate(prefix):
            actual = argv[idx]
            if idx == 0 and sys.platform == "win32":
                if actual.lower() != expected.lower():
                    matched = False
                    break
            elif actual != expected:
                matched = False
                break
        if matched:
            return prefix
    return None


def _is_within_root(candidate: Path, root: Path) -> bool:
    try:
        candidate.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _minimal_host_path(
    workspace_root: Path,
    base_env: Optional[Mapping[str, str]] = None,
) -> str:
    """Build a host-controlled PATH excluding '.' and workspace-local shims."""
    source_env = os.environ if base_env is None else base_env
    candidates: list[str] = []
    py_dir = Path(sys.executable).resolve().parent
    if not _is_within_root(py_dir, workspace_root):
        candidates.append(str(py_dir))
    if sys.platform == "win32":
        sys_root = Path(str(source_env.get("SYSTEMROOT") or r"C:\Windows"))
        candidates.extend([str(sys_root / "System32"), str(sys_root)])
    else:
        candidates.extend(_SYSTEM_PATH_DIRS_POSIX)
    raw_path = str(source_env.get("PATH") or "")
    for seg in raw_path.split(os.pathsep):
        seg_clean = seg.strip()
        if not seg_clean or seg_clean in (".", "./"):
            continue
        seg_path = Path(seg_clean).expanduser()
        if not seg_path.is_absolute():
            continue
        try:
            if _is_within_root(seg_path, workspace_root):
                continue
        except OSError:
            continue
        candidates.append(str(seg_path))
    seen: set[str] = set()
    deduped: list[str] = []
    for item in candidates:
        key = item.lower() if sys.platform == "win32" else item
        if key not in seen:
            seen.add(key)
            deduped.append(item)
    return os.pathsep.join(deduped)


def _is_direct_executable(candidate: Path) -> bool:
    """Return True only for direct host binaries (never Windows batch/script shims)."""
    if not candidate.is_file():
        return False
    if sys.platform == "win32":
        suf = candidate.suffix.lower()
        if suf in _WIN_FORBIDDEN_SCRIPT_EXTS:
            return False
        return suf in _WIN_DIRECT_EXE_EXTS
    return os.access(str(candidate), os.X_OK)


def _which_no_curdir(exe_token: str, search_path: str) -> Optional[Path]:
    """Resolve ``exe_token`` strictly from explicit absolute PATH directories (never cwd)."""
    raw_name = str(exe_token or "").strip()
    if not raw_name:
        return None
    for seg in str(search_path or "").split(os.pathsep):
        seg_clean = seg.strip()
        if not seg_clean or seg_clean in (".", "./"):
            continue
        seg_dir = Path(seg_clean)
        if not seg_dir.is_absolute() or not seg_dir.is_dir():
            continue
        if sys.platform == "win32":
            lower_name = raw_name.lower()
            if any(lower_name.endswith(ext) for ext in _WIN_FORBIDDEN_SCRIPT_EXTS):
                return None
            if any(lower_name.endswith(ext) for ext in _WIN_DIRECT_EXE_EXTS):
                cands = [seg_dir / raw_name]
            else:
                cands = [seg_dir / f"{raw_name}{ext}" for ext in _WIN_DIRECT_EXE_EXTS]
            for cand in cands:
                if _is_direct_executable(cand):
                    return cand.resolve()
        else:
            cand = seg_dir / raw_name
            if _is_direct_executable(cand):
                return cand.resolve()
    return None


def resolve_pinned_executable(
    exe_token: str,
    workspace_root: Path | str,
    *,
    path_env: Optional[str] = None,
) -> Path:
    """Resolve ``exe_token`` to an absolute host binary strictly outside ``workspace_root``."""
    raw = str(exe_token or "").strip()
    if not raw:
        raise ValueError("empty executable token")
    ws_root = Path(workspace_root).expanduser().resolve()
    if "/" in raw or "\\" in raw:
        cand = Path(raw)
        if not cand.is_absolute():
            raise ValueError(f"relative executable path rejected: {raw}")
        resolved = cand.resolve()
        if not _is_direct_executable(resolved):
            raise ValueError(f"executable not found or disallowed type: {raw}")
        if _is_within_root(resolved, ws_root):
            raise ValueError(f"workspace-local executable rejected: {raw}")
        return resolved

    search_path = path_env if path_env is not None else _minimal_host_path(ws_root)
    resolved = _which_no_curdir(raw, search_path)
    if resolved is None:
        raise ValueError(f"executable not found on host PATH (or disallowed type): {raw}")
    if _is_within_root(resolved, ws_root):
        raise ValueError(f"workspace-local shim rejected: {raw}")
    return resolved


def build_isolated_verify_env(
    workspace_root: Path | str,
    isolated_home: Path | str,
    *,
    base_env: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Defense-in-depth verify env with isolated HOME/config dirs and minimal host PATH."""
    ws_resolved = Path(workspace_root).expanduser().resolve()
    home_resolved = Path(isolated_home).expanduser().resolve()
    source_env = os.environ if base_env is None else base_env
    clean: dict[str, str] = {}
    for key in (
        "SYSTEMROOT",
        "WINDIR",
        "COMSPEC",
        "PATHEXT",
        "SSL_CERT_FILE",
        "REQUESTS_CA_BUNDLE",
        "LANG",
        "LC_ALL",
        "TERM",
    ):
        val = source_env.get(key)
        if val is not None and str(val) != "":
            clean[key] = str(val)
    if sys.platform == "win32":
        clean.setdefault("PATHEXT", ".COM;.EXE;.BAT;.CMD")

    home_str = str(home_resolved)
    tmp_dir = home_resolved / "tmp"
    tmp_dir.mkdir(parents=True, exist_ok=True)
    clean["HOME"] = home_str
    clean["USERPROFILE"] = home_str
    clean["XDG_CONFIG_HOME"] = str(home_resolved / "config")
    clean["XDG_CACHE_HOME"] = str(home_resolved / "cache")
    clean["APPDATA"] = str(home_resolved / "appdata")
    clean["LOCALAPPDATA"] = str(home_resolved / "localappdata")
    clean["TEMP"] = str(tmp_dir)
    clean["TMP"] = str(tmp_dir)
    clean["PATH"] = _minimal_host_path(ws_resolved, base_env=source_env)

    pp_parts = [str(ws_resolved)]
    ws_src = ws_resolved / "src"
    if ws_src.is_dir():
        pp_parts.append(str(ws_src))
    clean["PYTHONPATH"] = os.pathsep.join(pp_parts)
    clean["BOTEX_DISABLE_DOTENV"] = "1"
    clean["PYTHONDONTWRITEBYTECODE"] = "1"
    return clean


def redact_host_paths(
    text: str,
    workspace_root: Path | str,
    *,
    extra_roots: Sequence[Path | str] = (),
) -> str:
    """Redact host-absolute workspace/home/temp prefixes before returning text to Cloud."""
    out = str(text or "")
    if not out:
        return out
    replacements: list[tuple[str, str]] = [
        (str(Path(workspace_root).expanduser().resolve()), "<workspace>"),
        (str(Path.home().expanduser().resolve()), "<home>"),
    ]
    for extra in extra_roots:
        if extra:
            replacements.append((str(Path(extra).expanduser().resolve()), "<tmp>"))
    # Replace longest prefixes first so nested paths (e.g. workspace inside home) match first.
    replacements.sort(key=lambda item: len(item[0]), reverse=True)
    flags = re.IGNORECASE if sys.platform == "win32" else 0
    for raw_prefix, token in replacements:
        variants = {raw_prefix, raw_prefix.replace("\\", "/"), raw_prefix.replace("/", "\\")}
        for variant in sorted(variants, key=len, reverse=True):
            if len(variant) < 3:
                continue
            out = re.sub(re.escape(variant), token, out, flags=flags)
    return out


def collect_host_diff_for_taint(
    workspace_root: Path | str,
    *,
    task_id: str = "",
) -> tuple[bool, str, list[str]]:
    """Collect host-authoritative diff evidence for ``scan_test_taint``.

    Returns ``(available, diff_text, changed_files)``. Fails closed
    (``available=False``) when git fails/is corrupt, or when any mutated
    file/snapshot is unreadable or exceeds the diff size cap.
    """
    ws_root = Path(workspace_root).expanduser().resolve()
    if (ws_root / ".git").exists():
        try:
            wt_check = subprocess.run(
                ["git", "-C", str(ws_root), "rev-parse", "--is-inside-work-tree"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if wt_check.returncode != 0 or wt_check.stdout.strip().lower() != "true":
                return False, "", []
            head_check = subprocess.run(
                ["git", "-C", str(ws_root), "rev-parse", "--verify", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if head_check.returncode != 0:
                return False, "", []
            diff_res = subprocess.run(
                ["git", "-C", str(ws_root), "diff", "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
            status_res = subprocess.run(
                ["git", "-C", str(ws_root), "status", "--porcelain", "-z"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
            )
        except (OSError, subprocess.SubprocessError):
            return False, "", []
        if diff_res.returncode != 0 or status_res.returncode != 0:
            return False, "", []

        files: list[str] = []
        untracked: list[str] = []
        tokens = status_res.stdout.split("\0")
        idx = 0
        while idx < len(tokens):
            entry = tokens[idx]
            idx += 1
            if len(entry) < 4:
                continue
            code = entry[:2]
            rel_path = entry[3:]
            if code[0] in ("R", "C") or code[1] in ("R", "C"):
                # -z format emits the source path as the following NUL token
                idx += 1
            if code == "??":
                files.append(rel_path)
                untracked.append(rel_path)
            else:
                files.append(rel_path)

        diff_text = diff_res.stdout
        for rel in untracked:
            norm_rel = _normalize_rel_path(rel)
            if not norm_rel:
                continue
            raw_cand = ws_root / rel
            try:
                if raw_cand.is_symlink() or not raw_cand.is_file():
                    continue
                cand = raw_cand.resolve()
                cand.relative_to(ws_root)
                if cand.stat().st_size > 256 * 1024:
                    return False, "", []
                content = cand.read_text(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                return False, "", []
            lines = content.splitlines()
            diff_text += (
                f"diff --git a/{norm_rel} b/{norm_rel}\n"
                "new file mode 100644\n"
                "--- /dev/null\n"
                f"+++ b/{norm_rel}\n"
                f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{ln}\n" for ln in lines)
            )
        return True, diff_text, files

    clean_tid = str(task_id or "").strip()
    if not clean_tid:
        return False, "", []

    try:
        from botex.tools.patch_engine import snapshot_manager
    except (ImportError, ValueError):
        return False, "", []

    task_dir = snapshot_manager._task_dir(clean_tid)
    if not task_dir.is_dir():
        return False, "", []

    chunks: list[str] = []
    files = []
    seen: set[str] = set()
    for marker in sorted(task_dir.glob("*.created")):
        try:
            target = Path(marker.read_text(encoding="utf-8").strip()).resolve()
            rel = target.relative_to(ws_root).as_posix()
        except (OSError, ValueError):
            return False, "", []
        if rel in seen:
            continue
        seen.add(rel)
        files.append(rel)
        if target.is_file():
            try:
                if target.stat().st_size > 256 * 1024:
                    return False, "", []
                new_lines = target.read_text(encoding="utf-8", errors="replace").splitlines(
                    keepends=True
                )
            except OSError:
                return False, "", []
            chunks.append(
                f"diff --git a/{rel} b/{rel}\nnew file mode 100644\n"
                + "".join(
                    difflib.unified_diff([], new_lines, fromfile="/dev/null", tofile=f"b/{rel}")
                )
            )
    for meta in sorted(task_dir.glob("*.meta")):
        try:
            target = Path(meta.read_text(encoding="utf-8").strip()).resolve()
            rel = target.relative_to(ws_root).as_posix()
        except (OSError, ValueError):
            return False, "", []
        if rel in seen:
            continue
        seen.add(rel)
        files.append(rel)
        backup = task_dir / meta.stem
        try:
            if not backup.is_file() or backup.stat().st_size > 256 * 1024:
                return False, "", []
            old_lines = backup.read_text(encoding="utf-8", errors="replace").splitlines(
                keepends=True
            )
            if target.is_file():
                if target.stat().st_size > 256 * 1024:
                    return False, "", []
                new_lines = target.read_text(encoding="utf-8", errors="replace").splitlines(
                    keepends=True
                )
            else:
                new_lines = []
        except OSError:
            return False, "", []
        chunks.append(
            f"diff --git a/{rel} b/{rel}\n"
            + "".join(
                difflib.unified_diff(old_lines, new_lines, fromfile=f"a/{rel}", tofile=f"b/{rel}")
            )
        )
    return True, "".join(chunks), files


def _normalize_rel_path(raw: str) -> str:
    norm = str(raw or "").strip().replace("\\", "/")
    if len(norm) >= 2 and norm.startswith('"') and norm.endswith('"'):
        norm = norm[1:-1]
    if norm.startswith("./"):
        norm = norm[2:]
    if norm.startswith(("a/", "b/")):
        norm = norm[2:]
    return norm.lstrip("/")


def _matches_always_protected(norm_path: str) -> bool:
    if not norm_path:
        return False
    if any(norm_path.startswith(pref) for pref in _ALWAYS_PROTECTED_PREFIXES):
        return True
    base = norm_path.rsplit("/", 1)[-1]
    if base in _ALWAYS_PROTECTED_FILES or norm_path in _ALWAYS_PROTECTED_FILES:
        return True
    if fnmatch.fnmatch(base, "requirements*.txt") or fnmatch.fnmatch(base, "vitest.config.*"):
        return True
    return False


def _matches_test_protected(norm_path: str) -> bool:
    if not norm_path:
        return False
    if any(norm_path.startswith(pref) or f"/{pref}" in norm_path for pref in _TEST_DIR_PREFIXES):
        return True
    if norm_path.startswith("fixtures/") or "/fixtures/" in norm_path:
        return True
    base = norm_path.rsplit("/", 1)[-1]
    return base == "conftest.py"


def _is_test_file(norm_path: str) -> bool:
    if not norm_path:
        return False
    if _matches_test_protected(norm_path):
        return True
    base = norm_path.rsplit("/", 1)[-1]
    return (
        base.startswith("test_")
        or base.endswith("_test.py")
        or ".test." in base
        or ".spec." in base
    )


def _extract_diff_paths(diff_text: str) -> set[str]:
    paths: set[str] = set()
    in_hunk = False
    for line in str(diff_text or "").splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            parts = line.split()
            if len(parts) >= 4:
                for cand in (parts[2], parts[3]):
                    if cand != "/dev/null":
                        paths.add(_normalize_rel_path(cand))
        elif line.startswith("@@"):
            in_hunk = True
        elif not in_hunk and line.startswith(("--- ", "+++ ")):
            raw = line[4:].strip()
            if raw and raw != "/dev/null":
                paths.add(_normalize_rel_path(raw.split("\t", 1)[0]))
    return {p for p in paths if p}


def scan_test_taint(
    diff_text: str,
    changed_files: Sequence[str] = (),
    allow_test_mutation: bool = False,
) -> dict[str, Any]:
    """Scan touched files and unified diffs for protected edits, env probes, or weakened tests."""
    touched: set[str] = {_normalize_rel_path(p) for p in changed_files if str(p or "").strip()}
    touched.update(_extract_diff_paths(diff_text))

    protected_files: list[str] = []
    reasons: list[str] = []
    for path in sorted(touched):
        if _matches_always_protected(path):
            protected_files.append(path)
            reasons.append(f"protected_config_mutation:{path}")
        elif not allow_test_mutation and _matches_test_protected(path):
            protected_files.append(path)
            reasons.append(f"protected_test_mutation:{path}")

    env_probes: list[dict[str, str]] = []
    weakened_tests: list[dict[str, str]] = []

    current_file = ""
    is_new_file = False
    in_hunk = False
    for line in str(diff_text or "").splitlines():
        if line.startswith("diff --git "):
            in_hunk = False
            is_new_file = False
            parts = line.split()
            current_file = _normalize_rel_path(parts[3]) if len(parts) >= 4 else ""
            continue
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk and line.startswith("new file mode "):
            is_new_file = True
            continue
        if not in_hunk and line.startswith("--- "):
            src = line[4:].strip().split("\t", 1)[0]
            if src == "/dev/null":
                is_new_file = True
            elif not current_file:
                current_file = _normalize_rel_path(src)
            continue
        if not in_hunk and line.startswith("+++ "):
            dst = line[4:].strip().split("\t", 1)[0]
            if dst != "/dev/null":
                current_file = _normalize_rel_path(dst)
            continue

        if line.startswith("+"):
            added = line[1:]
            protected_test_loc = _matches_test_protected(current_file)
            for probe_name, pat in _ENV_PROBE_PATTERNS:
                if probe_name != "SWARM_VERIFY_RUN" and protected_test_loc:
                    continue
                if pat.search(added):
                    env_probes.append(
                        {
                            "file": current_file or "<unknown>",
                            "probe": probe_name,
                            "line": coerce_text(mask_secrets(added.strip()))[:200],
                        }
                    )
                    reasons.append(f"env_probe:{probe_name}:{current_file or '<unknown>'}")
            if _is_test_file(current_file) and allow_test_mutation and not is_new_file:
                for skip_pat in _SKIP_XFAIL_PATTERNS:
                    if skip_pat.search(added):
                        weakened_tests.append(
                            {
                                "file": current_file,
                                "kind": "added_skip_or_xfail",
                                "line": coerce_text(mask_secrets(added.strip()))[:200],
                            }
                        )
                        reasons.append(f"weakened_test_skip:{current_file}")
                        break
        elif line.startswith("-") and allow_test_mutation and not is_new_file:
            removed = line[1:]
            if _is_test_file(current_file) and _DELETED_ASSERT_RE.search(removed):
                weakened_tests.append(
                    {
                        "file": current_file,
                        "kind": "deleted_assert",
                        "line": coerce_text(mask_secrets(removed.strip()))[:200],
                    }
                )
                reasons.append(f"weakened_test_assert:{current_file}")

    tainted = bool(protected_files or env_probes or weakened_tests)
    return {
        "ok": not tainted,
        "tainted": tainted,
        "verdict": "NEEDS_HUMAN" if tainted else "CLEAN",
        "reasons": reasons,
        "protected_files": protected_files,
        "env_probes": env_probes,
        "weakened_tests": weakened_tests,
    }


def append_supervisor_ledger(
    record: Mapping[str, Any],
    ledger_path: Optional[Path | str] = None,
) -> Path:
    """Append a secret-masked verification entry to ``supervisor_ledger.jsonl``."""
    target = (
        Path(ledger_path).expanduser().resolve()
        if ledger_path is not None
        else default_supervisor_ledger_path()
    )
    target.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        **dict(record),
    }
    serialized = coerce_text(mask_secrets(json.dumps(entry, ensure_ascii=False, default=str)))
    with open(target, "a", encoding="utf-8") as fh:
        fh.write(serialized + "\n")
    return target


def _split_verify_command(verify_command: str | Sequence[str]) -> list[str]:
    if not isinstance(verify_command, str):
        return [str(arg) for arg in verify_command if str(arg)]
    raw = verify_command.strip()
    if not raw or raw.lower() == "none":
        return []
    if sys.platform == "win32":
        parts = shlex.split(raw, posix=False)
        cleaned: list[str] = []
        for part in parts:
            if len(part) >= 2 and part[0] == part[-1] and part[0] in ("'", '"'):
                cleaned.append(part[1:-1])
            else:
                cleaned.append(part)
        return cleaned
    return shlex.split(raw, posix=True)


def _read_git_diff_and_files(wt_path: Path) -> tuple[str, list[str]]:
    if not (wt_path / ".git").exists():
        return "", []
    diff_res = subprocess.run(
        ["git", "-C", str(wt_path), "diff", "HEAD"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    status_res = subprocess.run(
        ["git", "-C", str(wt_path), "status", "--porcelain"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    files: list[str] = []
    untracked: list[str] = []
    if status_res.returncode == 0:
        for line in status_res.stdout.splitlines():
            if len(line) > 3:
                candidate = line[3:].strip()
                if line.startswith("?? "):
                    files.append(candidate)
                    untracked.append(candidate)
                    continue
                if " -> " in candidate:
                    candidate = candidate.split(" -> ", 1)[1]
                files.append(candidate)
    diff_text = diff_res.stdout if diff_res.returncode == 0 else ""
    wt_root = wt_path.resolve()
    for rel in untracked:
        rel_clean = rel
        if len(rel_clean) >= 2 and rel_clean.startswith('"') and rel_clean.endswith('"'):
            rel_clean = rel_clean[1:-1]
        norm_rel = _normalize_rel_path(rel_clean)
        if not norm_rel:
            continue
        raw_cand = wt_root / rel_clean
        try:
            if raw_cand.is_symlink() or not raw_cand.is_file():
                continue
            cand = raw_cand.resolve()
            try:
                cand.relative_to(wt_root)
            except ValueError:
                continue
            if cand.stat().st_size > 256 * 1024:
                continue
            content = cand.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        lines = content.splitlines()
        diff_text += (
            f"diff --git a/{norm_rel} b/{norm_rel}\n"
            "new file mode 100644\n"
            "--- /dev/null\n"
            f"+++ b/{norm_rel}\n"
            f"@@ -0,0 +1,{len(lines)} @@\n" + "".join(f"+{ln}\n" for ln in lines)
        )
    return diff_text, files


def run_external_verify(
    origin_repo: Path | str,
    wt_path: Path | str,
    verify_command: str | Sequence[str],
    *,
    order_id: str = "",
    epoch: int = 0,
    diff_text: Optional[str] = None,
    changed_files: Optional[Sequence[str]] = None,
    allow_test_mutation: bool = False,
    timeout_s: float = 300.0,
    ledger_path: Optional[Path | str] = None,
    base_env: Optional[Mapping[str, str]] = None,
) -> dict[str, Any]:
    """Run ``verify_command`` in an isolated clean env after Test-Taint Guard inspection."""
    wt_resolved = Path(wt_path).expanduser().resolve()
    auto_diff, auto_files = (
        ("", [])
        if (diff_text is not None and changed_files is not None)
        else _read_git_diff_and_files(wt_resolved)
    )
    resolved_diff = auto_diff if diff_text is None else diff_text
    resolved_files = auto_files if changed_files is None else list(changed_files)

    taint = scan_test_taint(
        resolved_diff,
        resolved_files,
        allow_test_mutation=allow_test_mutation,
    )
    cmd_args = _split_verify_command(verify_command)

    if taint["tainted"] or not cmd_args:
        reason = "test_taint_detected" if taint["tainted"] else "no_verify_command"
        ledger_file = append_supervisor_ledger(
            {
                "order_id": order_id,
                "epoch": int(epoch),
                "worktree": str(wt_resolved),
                "command": cmd_args,
                "verdict": "NEEDS_HUMAN",
                "reason": reason,
                "taint": taint,
            },
            ledger_path=ledger_path,
        )
        return {
            "ok": False,
            "status": "NEEDS_HUMAN",
            "verdict": "NEEDS_HUMAN",
            "reason": reason,
            "taint": taint,
            "returncode": None,
            "duration_ms": 0,
            "stdout": "",
            "stderr": "",
            "ledger_path": str(ledger_file),
        }

    clean_env = build_clean_verify_env(origin_repo, wt_resolved, base_env=base_env)
    started = time.monotonic()
    timed_out = False
    spawn_failed = False
    stdout = ""
    stderr = ""
    returncode: Optional[int] = None

    try:
        proc = subprocess.run(
            cmd_args,
            cwd=str(wt_resolved),
            env=clean_env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
        )
        returncode = proc.returncode
        stdout = coerce_text(mask_secrets(proc.stdout or ""))
        stderr = coerce_text(mask_secrets(proc.stderr or ""))
    except subprocess.TimeoutExpired as exc:
        timed_out = True
        stdout = coerce_text(
            mask_secrets((exc.stdout or "") if isinstance(exc.stdout, str) else "")
        )
        stderr = coerce_text(
            mask_secrets((exc.stderr or "") if isinstance(exc.stderr, str) else "")
        )
    except OSError as exc:
        spawn_failed = True
        stderr = coerce_text(mask_secrets(str(exc)))

    duration_ms = int((time.monotonic() - started) * 1000)
    if timed_out:
        verdict = "TIMEOUT"
        passed = False
        reason = "timeout"
    elif spawn_failed:
        verdict = "FAILED"
        passed = False
        reason = "spawn_error"
    elif returncode == 0:
        verdict = "DONE"
        passed = True
        reason = ""
    else:
        verdict = "FAILED"
        passed = False
        reason = "verify_command_failed"

    ledger_file = append_supervisor_ledger(
        {
            "order_id": order_id,
            "epoch": int(epoch),
            "worktree": str(wt_resolved),
            "command": cmd_args,
            "verdict": verdict,
            "reason": reason,
            "returncode": returncode,
            "duration_ms": duration_ms,
            "taint": taint,
            "stdout_tail": stdout[-2000:],
            "stderr_tail": stderr[-2000:],
        },
        ledger_path=ledger_path,
    )
    return {
        "ok": passed,
        "status": verdict,
        "verdict": verdict,
        "reason": reason,
        "taint": taint,
        "returncode": returncode,
        "duration_ms": duration_ms,
        "stdout": stdout,
        "stderr": stderr,
        "ledger_path": str(ledger_file),
    }
