"""Git shadow-ref checkpoints with non-git snapshot fallback (S4.2).

Snapshots working-tree state into isolated ``refs/llm_proxy/checkpoints/<ts>-<id>`` refs
using a temporary index file so the user's Git branch, HEAD, and staging area are never touched.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

_SHADOW_PREFIX = "refs/llm_proxy/checkpoints/"
_SNAPSHOT_DIR = ".llm_proxy_checkpoints"
_SKIP_SNAPSHOT_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__", _SNAPSHOT_DIR})


@dataclass(frozen=True)
class CheckpointInfo:
    """Metadata describing one workspace checkpoint."""

    ref: str
    label: str
    kind: Literal["git_shadow", "snapshot"]
    created_at_epoch: int


def _is_git_repo(root: Path) -> bool:
    return (root / ".git").exists()


def _run_git(
    root: Path, args: list[str], *, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(root),
        env=env,
        capture_output=True,
        text=True,
        check=True,
        timeout=30,
    )


def create_checkpoint(root: Path, *, label: str = "auto") -> CheckpointInfo:
    """Create a working-tree checkpoint using Git shadow refs (or file snapshot fallback)."""
    resolved = root.resolve()
    now_ns = time.time_ns()
    now_epoch = int(now_ns // 1_000_000_000)
    short_id = f"{now_ns:020d}-{uuid.uuid4().hex[:8]}"
    safe_label = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in label)[:48] or "auto"

    if _is_git_repo(resolved):
        ref = f"{_SHADOW_PREFIX}{short_id}"
        with tempfile.TemporaryDirectory(prefix="llm_proxy_idx_") as tmpdir:
            idx_path = Path(tmpdir) / "index"
            env = {**os.environ, "GIT_INDEX_FILE": str(idx_path)}
            _run_git(resolved, ["add", "-A"], env=env)
            tree_sha = _run_git(resolved, ["write-tree"], env=env).stdout.strip()
            commit_sha = _run_git(
                resolved,
                [
                    "commit-tree",
                    tree_sha,
                    "-m",
                    f"llm_proxy checkpoint: {safe_label}",
                ],
                env={
                    **env,
                    "GIT_AUTHOR_NAME": "llm-proxy",
                    "GIT_AUTHOR_EMAIL": "llm-proxy@local",
                    "GIT_COMMITTER_NAME": "llm-proxy",
                    "GIT_COMMITTER_EMAIL": "llm-proxy@local",
                },
            ).stdout.strip()
            _run_git(resolved, ["update-ref", ref, commit_sha])
        return CheckpointInfo(
            ref=ref, label=safe_label, kind="git_shadow", created_at_epoch=now_epoch
        )

    # Non-git fallback: copy tracked text/small files under .llm_proxy_checkpoints/<id>
    snap_ref = f"snapshot:{short_id}"
    snap_dir = resolved / _SNAPSHOT_DIR / short_id
    snap_dir.mkdir(parents=True, exist_ok=True)
    for dirpath, dirnames, filenames in os.walk(resolved):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_SNAPSHOT_DIRS]
        for fname in filenames:
            src = Path(dirpath) / fname
            if src.stat().st_size > 1_048_576:
                continue
            rel = src.relative_to(resolved)
            dst = snap_dir / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
    return CheckpointInfo(
        ref=snap_ref, label=safe_label, kind="snapshot", created_at_epoch=now_epoch
    )


def list_checkpoints(root: Path) -> list[CheckpointInfo]:
    """List checkpoints ordered newest-first."""
    resolved = root.resolve()
    items: list[CheckpointInfo] = []
    if _is_git_repo(resolved):
        res = _run_git(
            resolved,
            [
                "for-each-ref",
                "--sort=-refname",
                "--format=%(refname)\t%(subject)",
                _SHADOW_PREFIX,
            ],
        )
        for line in res.stdout.splitlines():
            if not line.strip():
                continue
            parts = line.split("\t", 1)
            ref = parts[0].strip()
            subj = parts[1].strip() if len(parts) > 1 else ""
            tail = ref.removeprefix(_SHADOW_PREFIX)
            ts_str = tail.split("-", 1)[0]
            ts = int(ts_str) if ts_str.isdigit() else 0
            label = subj.removeprefix("llm_proxy checkpoint: ").strip() or "auto"
            items.append(
                CheckpointInfo(
                    ref=ref, label=label, kind="git_shadow", created_at_epoch=ts
                )
            )
        return items

    base = resolved / _SNAPSHOT_DIR
    if not base.is_dir():
        return []
    for entry in sorted(base.iterdir(), reverse=True):
        if not entry.is_dir():
            continue
        ts_str = entry.name.split("-", 1)[0]
        ts = int(ts_str) if ts_str.isdigit() else 0
        items.append(
            CheckpointInfo(
                ref=f"snapshot:{entry.name}",
                label="snapshot",
                kind="snapshot",
                created_at_epoch=ts,
            )
        )
    return items


def restore_checkpoint(root: Path, ref: str) -> None:
    """Restore workspace files from a Git shadow ref or snapshot."""
    resolved = root.resolve()
    if ref.startswith(_SHADOW_PREFIX):
        if not _is_git_repo(resolved):
            raise ValueError("Cannot restore Git shadow ref in a non-Git workspace.")
        with tempfile.TemporaryDirectory(prefix="llm_proxy_restore_") as tmpdir:
            idx_path = Path(tmpdir) / "index"
            env = {**os.environ, "GIT_INDEX_FILE": str(idx_path)}
            _run_git(resolved, ["read-tree", ref], env=env)
            _run_git(resolved, ["checkout-index", "-a", "-f"], env=env)
        return

    if ref.startswith("snapshot:"):
        snap_id = ref.removeprefix("snapshot:")
        if "/" in snap_id or ".." in snap_id:
            raise ValueError("Invalid snapshot reference.")
        snap_dir = resolved / _SNAPSHOT_DIR / snap_id
        if not snap_dir.is_dir():
            raise FileNotFoundError(f"Snapshot not found: {ref}")
        for dirpath, _dirnames, filenames in os.walk(snap_dir):
            for fname in filenames:
                src = Path(dirpath) / fname
                rel = src.relative_to(snap_dir)
                dst = resolved / rel
                dst.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(src, dst)
        return

    raise ValueError(f"Unsupported checkpoint reference: {ref}")


def prune_checkpoints(root: Path, *, keep_last: int = 50) -> int:
    """Remove oldest checkpoints beyond ``keep_last`` and return count deleted."""
    resolved = root.resolve()
    all_cps = list_checkpoints(resolved)
    stale = all_cps[max(0, keep_last) :]
    deleted = 0
    for cp in stale:
        if cp.kind == "git_shadow":
            _run_git(resolved, ["update-ref", "-d", cp.ref])
            deleted += 1
        elif cp.kind == "snapshot":
            snap_id = cp.ref.removeprefix("snapshot:")
            snap_dir = resolved / _SNAPSHOT_DIR / snap_id
            if snap_dir.is_dir():
                shutil.rmtree(snap_dir)
                deleted += 1
    return deleted


def delete_checkpoint(root: Path, ref: str) -> bool:
    """Delete a specific Git shadow ref or snapshot directory."""
    resolved = root.resolve()
    if ref.startswith(_SHADOW_PREFIX):
        if not _is_git_repo(resolved):
            return False
        try:
            _run_git(resolved, ["show-ref", "--verify", "--quiet", ref])
            _run_git(resolved, ["update-ref", "-d", ref])
            return True
        except subprocess.CalledProcessError:
            return False
    if ref.startswith("snapshot:"):
        snap_id = ref.removeprefix("snapshot:")
        if not snap_id or "/" in snap_id or ".." in snap_id:
            return False
        snap_dir = (resolved / _SNAPSHOT_DIR / snap_id).resolve()
        base_dir = (resolved / _SNAPSHOT_DIR).resolve()
        try:
            snap_dir.relative_to(base_dir)
        except ValueError:
            return False
        if snap_dir.is_dir():
            shutil.rmtree(snap_dir)
            return True
        return False
    return False
