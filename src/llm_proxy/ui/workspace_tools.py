"""Workspace-jailed file, patch, preview, and env-scrubbed terminal tools."""

import asyncio
import fnmatch
import os
import re
from pathlib import Path
from typing import Any

from llm_proxy.models import is_forbidden_stdio_env_key
from llm_proxy.ui.patch_engine import (
    _build_unified_diff,
    _format_fallback_diff,
    _resolve_multi_text_patch,
)

_MAX_READ_LINES = 400
_MAX_OUTPUT_CHARS = 24_000
_IGNORED_DIRS = frozenset(
    {".git", ".venv", "__pycache__", "node_modules", ".pytest_cache"}
)
_PROTECTED_FILENAMES = frozenset({".env", "id_rsa", "id_ed25519", "authorized_keys"})
_PROTECTED_EXTS = frozenset({".pem", ".key", ".p12", ".pfx"})


def _require_workspace_root(workspace_root: str) -> Path:
    cleaned = workspace_root.strip()
    if not cleaned:
        raise ValueError("AGENT_WORKSPACE_ROOT is not configured")
    root = Path(cleaned).resolve()
    if not root.is_dir():
        raise ValueError("Configured workspace root does not exist")
    return root


def _is_protected_path(rel_path: Path) -> bool:
    for part in rel_path.parts:
        low = part.lower()
        if low in _PROTECTED_FILENAMES or low.startswith(".env.") or low == ".ssh":
            return True
    if rel_path.suffix.lower() in _PROTECTED_EXTS:
        return True
    return rel_path.parts[-2:] == (".git", "config")


def resolve_workspace_path(workspace_root: str, raw_path: str) -> Path:
    """Resolve a user/LLM-supplied path inside the workspace jail, blocking escapes and secrets."""
    root = _require_workspace_root(workspace_root)
    cleaned = (raw_path or ".").strip()
    if "\x00" in cleaned:
        raise ValueError("Invalid path: null byte")
    candidate = Path(cleaned)
    target = (candidate if candidate.is_absolute() else (root / candidate)).resolve(
        strict=False
    )
    if target != root and not target.is_relative_to(root):
        raise ValueError("Path resolves outside workspace root")
    rel = target.relative_to(root)
    if rel.parts and _is_protected_path(rel):
        raise ValueError("Access to protected credential or environment file is denied")
    return target


def list_files(
    workspace_root: str,
    path: str = ".",
    *,
    glob_pattern: str = "*",
    limit: int = 200,
) -> str:
    """List files inside the workspace jail, skipping ignored build/VCS directories."""
    root = _require_workspace_root(workspace_root)
    target = resolve_workspace_path(workspace_root, path)
    if not target.exists():
        raise ValueError(f"Path not found: {path}")
    if target.is_file():
        return str(target.relative_to(root))

    results: list[str] = []
    safe_limit = max(1, min(500, limit))
    for cur_dir, dirnames, filenames in os.walk(target):
        dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
        cur_path = Path(cur_dir)
        for fname in sorted(filenames):
            full = cur_path / fname
            if full.is_symlink():
                try:
                    resolved = full.resolve()
                except OSError:
                    continue
                if not resolved.is_relative_to(root):
                    continue
            rel = full.relative_to(root)
            if _is_protected_path(rel):
                continue
            rel_str = rel.as_posix()
            if (
                glob_pattern in {"*", ""}
                or fnmatch.fnmatch(rel_str, glob_pattern)
                or fnmatch.fnmatch(fname, glob_pattern)
            ):
                results.append(rel_str)
                if len(results) >= safe_limit:
                    return (
                        "\n".join(results) + f"\n... (truncated at {safe_limit} files)"
                    )
    return "\n".join(results) if results else "(no matching files)"


def grep_search(
    workspace_root: str,
    pattern: str,
    path: str = ".",
    *,
    limit: int = 100,
) -> str:
    """Search UTF-8 text files inside the workspace for a regex pattern."""
    if not pattern.strip():
        raise ValueError("Search pattern cannot be empty")
    try:
        regex = re.compile(pattern)
    except re.error as exc:
        raise ValueError(f"Invalid regex pattern: {exc}") from exc

    root = _require_workspace_root(workspace_root)
    target = resolve_workspace_path(workspace_root, path)
    if not target.exists():
        raise ValueError(f"Path not found: {path}")

    files_to_scan: list[Path] = []
    if target.is_file():
        files_to_scan = [target]
    else:
        for cur_dir, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d not in _IGNORED_DIRS)
            for fname in sorted(filenames):
                full = Path(cur_dir) / fname
                try:
                    rel = full.resolve().relative_to(root)
                except (OSError, ValueError):
                    continue
                if not _is_protected_path(rel):
                    files_to_scan.append(full)

    matches: list[str] = []
    safe_limit = max(1, min(200, limit))
    for file_path in files_to_scan:
        try:
            if file_path.stat().st_size > 1024 * 1024:
                continue
            text = file_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            continue
        rel_str = file_path.resolve().relative_to(root).as_posix()
        for line_no, line in enumerate(text.splitlines(), start=1):
            if regex.search(line):
                matches.append(f"{rel_str}:{line_no}: {line[:200]}")
                if len(matches) >= safe_limit:
                    return "\n".join(matches)[:_MAX_OUTPUT_CHARS]
    return "\n".join(matches)[:_MAX_OUTPUT_CHARS] if matches else "(no matches)"


def read_file(
    workspace_root: str,
    path: str,
    *,
    start_line: int = 1,
    end_line: int = 250,
) -> str:
    """Read bounded line ranges from a workspace file with line numbers."""
    target = resolve_workspace_path(workspace_root, path)
    if not target.is_file():
        raise ValueError(f"File not found: {path}")
    lines = target.read_text(encoding="utf-8").splitlines()
    start = max(1, start_line)
    end = min(len(lines), max(start, min(end_line, start + _MAX_READ_LINES - 1)))
    numbered = [f"{idx}: {lines[idx - 1]}" for idx in range(start, end + 1)]
    out = "\n".join(numbered)
    if len(out) > _MAX_OUTPUT_CHARS:
        return out[:_MAX_OUTPUT_CHARS] + "\n... (truncated)"
    return out


def write_file(workspace_root: str, path: str, content: str) -> str:
    """Write or overwrite a UTF-8 text file inside the workspace jail."""
    root = _require_workspace_root(workspace_root)
    target = resolve_workspace_path(workspace_root, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    rel = target.relative_to(root).as_posix()
    return f"Wrote {len(content)} chars to {rel}"


def patch_file(
    workspace_root: str,
    path: str,
    old_text: str = "",
    new_text: str = "",
    *,
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> str:
    """Apply a full, line-range, tolerant, or batched text patch to a workspace file."""
    root = _require_workspace_root(workspace_root)
    target = resolve_workspace_path(workspace_root, path)
    if not target.is_file():
        raise ValueError(f"File not found: {path}")
    original = target.read_text(encoding="utf-8")
    updated, _strategy = _resolve_multi_text_patch(
        original,
        edits=edits,
        old_text=old_text,
        new_text=new_text,
        start_line=start_line,
        end_line=end_line,
        replace_all=replace_all,
    )
    target.write_text(updated, encoding="utf-8")
    rel = target.relative_to(root).as_posix()
    return f"Patched {rel} ({len(original)} -> {len(updated)} chars)"


def prepare_file_patch(
    workspace_root: str,
    path: str,
    *,
    old_text: str = "",
    new_text: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> tuple[str | None, str]:
    """Validate and preview a workspace file patch in one file read, returning (error, preview)."""
    fallback_header = f"--- a/{path}\n+++ b/{path}"
    try:
        root = _require_workspace_root(workspace_root)
        target = resolve_workspace_path(workspace_root, path)
    except (ValueError, OSError):
        return None, _format_fallback_diff(
            fallback_header, old_text=old_text, new_text=new_text, edits=edits
        )

    rel = target.relative_to(root).as_posix()
    rel_header = f"--- a/{rel}\n+++ b/{rel}"
    if not target.is_file():
        return f"File not found: {path}", _format_fallback_diff(
            rel_header, old_text=old_text, new_text=new_text, edits=edits
        )
    try:
        original = target.read_text(encoding="utf-8")
        updated, _ = _resolve_multi_text_patch(
            original,
            edits=edits,
            old_text=old_text,
            new_text=new_text,
            start_line=start_line,
            end_line=end_line,
            replace_all=replace_all,
        )
        diff_txt = _build_unified_diff(
            original, updated, fromfile=f"a/{rel}", tofile=f"b/{rel}"
        )
        return None, diff_txt or f"{rel} (no changes)"
    except (ValueError, TypeError) as exc:
        return str(exc), _format_fallback_diff(
            rel_header, old_text=old_text, new_text=new_text, edits=edits
        )
    except OSError:
        return None, _format_fallback_diff(
            rel_header, old_text=old_text, new_text=new_text, edits=edits
        )


def preview_file_patch(
    workspace_root: str,
    path: str,
    *,
    old_text: str = "",
    new_text: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> str:
    """Build a complete unified diff preview for a single, full-replace, or batched workspace patch."""
    _err, preview = prepare_file_patch(
        workspace_root,
        path,
        old_text=old_text,
        new_text=new_text,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    )
    return preview


def prevalidate_file_patch(
    workspace_root: str,
    path: str,
    *,
    old_text: str = "",
    new_text: str = "",
    start_line: int | None = None,
    end_line: int | None = None,
    edits: list[dict[str, Any]] | None = None,
    replace_all: bool = False,
) -> str | None:
    """Validate a workspace file patch before asking the user for approval."""
    err, _preview = prepare_file_patch(
        workspace_root,
        path,
        old_text=old_text,
        new_text=new_text,
        start_line=start_line,
        end_line=end_line,
        edits=edits,
        replace_all=replace_all,
    )
    return err


def preview_file_write(
    workspace_root: str,
    path: str,
    *,
    content: str,
) -> str:
    """Build a complete diff preview for a proposed workspace file write or overwrite."""
    fallback_header = f"--- /dev/null\n+++ b/{path}"
    try:
        root = _require_workspace_root(workspace_root)
        target = resolve_workspace_path(workspace_root, path)
    except (ValueError, OSError):
        return _format_fallback_diff(fallback_header, old_text="", new_text=content)

    rel = target.relative_to(root).as_posix()
    if target.is_file():
        try:
            original = target.read_text(encoding="utf-8")
        except (ValueError, OSError):
            return _format_fallback_diff(
                f"--- a/{rel}\n+++ b/{rel}", old_text="", new_text=content
            )
        diff_txt = _build_unified_diff(
            original, content, fromfile=f"a/{rel}", tofile=f"b/{rel}"
        )
        return diff_txt or f"{rel} (no changes)"
    new_header = f"--- /dev/null\n+++ b/{rel}"
    if not content:
        return f"{new_header}\n(empty file)"
    return _format_fallback_diff(new_header, old_text="", new_text=content)


async def run_terminal_command(
    workspace_root: str,
    command: str,
    *,
    timeout_seconds: float = 30.0,
) -> str:
    """Execute a shell command inside the workspace jail with scrubbed environment variables."""
    cleaned_cmd = command.strip()
    if not cleaned_cmd:
        raise ValueError("Command cannot be empty")
    root = _require_workspace_root(workspace_root)
    clean_env = {
        k: v
        for k, v in os.environ.items()
        if not is_forbidden_stdio_env_key(k) and k in {"PATH", "LANG", "LC_ALL", "TERM"}
    }
    clean_env["HOME"] = "/tmp"
    clean_env.setdefault("PATH", "/usr/local/bin:/usr/bin:/bin")

    proc = await asyncio.create_subprocess_exec(
        "/bin/sh",
        "-c",
        cleaned_cmd,
        cwd=str(root),
        env=clean_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(), timeout=timeout_seconds
        )
    except TimeoutError as exc:
        proc.kill()
        await proc.wait()
        raise TimeoutError(f"Command timed out after {timeout_seconds}s") from exc

    stdout_txt = stdout_b.decode("utf-8", errors="replace")
    stderr_txt = stderr_b.decode("utf-8", errors="replace")
    combined = f"exit_code={proc.returncode}\n"
    if stdout_txt:
        combined += f"STDOUT:\n{stdout_txt}\n"
    if stderr_txt:
        combined += f"STDERR:\n{stderr_txt}\n"
    if len(combined) > _MAX_OUTPUT_CHARS:
        return combined[:_MAX_OUTPUT_CHARS] + "\n... (output truncated)"
    return combined.strip()
