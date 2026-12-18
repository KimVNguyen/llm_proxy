"""Lightweight diagnostics / LSP bridge running ruff (and optional pyright) in the workspace (S4.3)."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True)
class DiagnosticItem:
    """Normalized code diagnostic compatible with Monaco markers and Problems panel."""

    path: str
    line: int
    col: int
    severity: str
    code: str
    message: str
    source: str = "ruff"


def _find_ruff_binary() -> str | None:
    venv_ruff = Path(sys.executable).parent / "ruff"
    if venv_ruff.is_file():
        return str(venv_ruff)
    return shutil.which("ruff")


async def collect_diagnostics(
    workspace_root: Path,
    *,
    paths: list[str] | None = None,
    timeout_seconds: float = 20.0,
) -> list[DiagnosticItem]:
    """Run ``ruff check --output-format json`` on workspace paths and return structured diagnostics."""
    root = workspace_root.resolve()
    ruff_bin = _find_ruff_binary()
    if ruff_bin is None:
        return []

    targets = [p for p in (paths or ["."]) if p.strip()]
    proc = await asyncio.create_subprocess_exec(
        ruff_bin,
        "check",
        "--output-format",
        "json",
        *targets,
        cwd=str(root),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout_seconds)
    except TimeoutError:
        proc.kill()
        await proc.communicate()
        return []

    raw_text = stdout_b.decode("utf-8", errors="replace").strip()
    if not raw_text:
        return []
    try:
        entries = json.loads(raw_text)
    except ValueError:
        return []
    if not isinstance(entries, list):
        return []

    out: list[DiagnosticItem] = []
    for item in entries[:200]:
        if not isinstance(item, dict):
            continue
        filename = str(item.get("filename") or "")
        try:
            rel_path = Path(filename).resolve().relative_to(root).as_posix()
        except ValueError:
            rel_path = filename
        loc = item.get("location") if isinstance(item.get("location"), dict) else {}
        out.append(
            DiagnosticItem(
                path=rel_path,
                line=int(loc.get("row") or 1),
                col=int(loc.get("column") or 1),
                severity="error",
                code=str(item.get("code") or ""),
                message=str(item.get("message") or ""),
                source="ruff",
            )
        )
    return out
