"""Workspace approval policy engine, command risk classifier, and secret redactor (S2.6).

Unifies approval decisions across file reads, file mutations, shell execution, and browser
navigation with 4-way scopes (``once``, ``session``, ``always_pattern``, ``deny``),
Workspace Trust Presets (``strict``, ``balanced``, ``autonomous``), and taint escalation.
"""

from __future__ import annotations

import fnmatch
import re
from dataclasses import dataclass
from typing import Any, Literal

CommandRisk = Literal["safe", "caution", "destructive"]
TrustPreset = Literal["strict", "balanced", "autonomous"]
ApprovalScope = Literal["once", "session", "always_pattern", "deny"]

_READ_TOOLS = frozenset({"read_file", "list_files", "grep_search", "search_codebase"})
_MUTATE_TOOLS = frozenset(
    {
        "write_file",
        "patch_file",
        "delete_file",
        "move_file",
        "patch_notebook_source",
        "save_notebook_source",
    }
)
_EXEC_TOOLS = frozenset({"run_command", "manage_background_task"})
_BROWSER_TOOLS = frozenset({"browser_navigate", "browser_extract", "browser_click"})

_DESTRUCTIVE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-[a-z]*f[a-z]*r\b", re.IGNORECASE),
    re.compile(r"\brm\s+-rf\b|\brm\s+-fr\b", re.IGNORECASE),
    re.compile(r"\bgit\s+push\s+.*(--force|-f)\b", re.IGNORECASE),
    re.compile(r"\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[a-z]*f", re.IGNORECASE),
    re.compile(r"\b(curl|wget)\b.*\|\s*(sh|bash|zsh|python)\b", re.IGNORECASE),
    re.compile(r"\bsudo\b|\bsu\s+-", re.IGNORECASE),
    re.compile(r"\bchmod\s+(777|a\+rwx)\b|\bchown\s+-R\b", re.IGNORECASE),
    re.compile(r"\bmkfs\b|\bdd\s+if=|\bshutdown\b|\breboot\b", re.IGNORECASE),
    re.compile(r"\bdrop\s+(table|database)\b|\btruncate\s+table\b", re.IGNORECASE),
)

_SAFE_COMMAND_PREFIXES: tuple[str, ...] = (
    "pytest",
    ".venv/bin/pytest",
    "ruff",
    ".venv/bin/ruff",
    "mypy",
    "pyright",
    "git status",
    "git diff",
    "git log",
    "git branch",
    "ls",
    "pwd",
    "cat ",
    "head ",
    "tail ",
    "wc ",
    "rg ",
    "grep ",
    "find ",
    "node --check",
    "npm test",
    "echo ",
)

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
    (
        re.compile(r"\bBearer\s+[A-Za-z0-9._\-]{16,}\b", re.IGNORECASE),
        "Bearer [REDACTED_TOKEN]",
    ),
    (
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_\-]{16,}\b"),
        "[REDACTED_API_KEY]",
    ),
    (
        re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b"),
        "[REDACTED_GITHUB_TOKEN]",
    ),
    (
        re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
        "[REDACTED_AWS_KEY]",
    ),
)


def classify_command_risk(command: str) -> CommandRisk:
    """Classify a shell command into ``safe``, ``caution``, or ``destructive``."""
    cleaned = command.strip()
    if not cleaned:
        return "caution"
    for pattern in _DESTRUCTIVE_PATTERNS:
        if pattern.search(cleaned):
            return "destructive"
    # Shell chaining with pipes/redirects to unknown commands defaults to caution unless clearly safe.
    if any(op in cleaned for op in ("&&", "||", ";", "|", ">", "`", "$(")):
        return "caution"
    lower = cleaned.lower()
    if any(
        lower == prefix.strip() or lower.startswith(prefix)
        for prefix in _SAFE_COMMAND_PREFIXES
    ):
        return "safe"
    return "caution"


_SHELL_CHAIN_OPERATORS: tuple[str, ...] = ("&&", "||", ";", "|", ">", "`", "$(")


def normalize_whitelist_pattern(pattern: str) -> str:
    """Validate and normalize a command whitelist pattern, rejecting wildcards or destructive patterns."""
    cleaned = " ".join(pattern.strip().split())
    if not cleaned:
        raise ValueError("Whitelist command pattern cannot be empty.")
    if len(cleaned) > 200:
        raise ValueError("Whitelist command pattern exceeds 200 characters.")
    if cleaned in {"*", "**", "* *"} or cleaned.lstrip("*? ") == "":
        raise ValueError("Bare wildcard patterns are not allowed in command whitelist.")
    if classify_command_risk(cleaned) == "destructive":
        raise ValueError("Destructive commands cannot be added to the whitelist.")
    return cleaned


def _split_and_chain(command: str) -> list[str] | None:
    """Split a command on unquoted ``&&`` if no other chaining/redirection operators exist."""
    parts: list[str] = []
    buf: list[str] = []
    in_single = False
    in_double = False
    escaped = False
    i = 0
    n = len(command)
    while i < n:
        ch = command[i]
        if escaped:
            buf.append(ch)
            escaped = False
            i += 1
            continue
        if ch == "\\" and not in_single:
            buf.append(ch)
            escaped = True
            i += 1
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
            buf.append(ch)
            i += 1
            continue
        if ch == '"' and not in_single:
            in_double = not in_double
            buf.append(ch)
            i += 1
            continue
        if not in_single and not in_double:
            if command.startswith("&&", i):
                seg = " ".join("".join(buf).strip().split())
                if not seg:
                    return None
                parts.append(seg)
                buf.clear()
                i += 2
                continue
            if ch in (";", "|", ">", "`") or command.startswith("$(", i):
                return None
        buf.append(ch)
        i += 1
    if in_single or in_double:
        return None
    tail = " ".join("".join(buf).strip().split())
    if not tail:
        return None
    parts.append(tail)
    return parts if len(parts) > 1 else None


def is_command_whitelisted(command: str, patterns: list[str] | tuple[str, ...]) -> bool:
    """Return True if a non-destructive command matches any user-configured whitelist pattern."""
    cleaned = " ".join(command.strip().split())
    if not cleaned or not patterns:
        return False
    if classify_command_risk(cleaned) == "destructive":
        return False
    has_chain = any(op in cleaned for op in _SHELL_CHAIN_OPERATORS)
    for raw in patterns:
        pat = " ".join(str(raw).strip().split())
        if not pat or pat in {"*", "**"}:
            continue
        if cleaned == pat:
            return True
        # Never allow a simple prefix/glob rule to auto-approve a chained shell command.
        if has_chain and not any(op in pat for op in _SHELL_CHAIN_OPERATORS):
            continue
        if any(ch in pat for ch in ("*", "?", "[")):
            if fnmatch.fnmatch(cleaned, pat):
                return True
        elif cleaned.startswith(pat + " "):
            return True
    if has_chain:
        and_parts = _split_and_chain(cleaned)
        if and_parts is not None:
            return all(
                is_command_whitelisted(part, patterns)
                or classify_command_risk(part) == "safe"
                for part in and_parts
            )
    return False


def redact_secrets(text: str) -> str:
    """Scrub common API keys, Bearer tokens, and PEM private keys from text."""
    if not text:
        return ""
    scrubbed = text
    for pattern, replacement in _SECRET_PATTERNS:
        scrubbed = pattern.sub(replacement, scrubbed)
    return scrubbed


@dataclass(frozen=True)
class AllowRule:
    """A persisted or session-scoped approval rule."""

    tool_name: str
    scope: Literal["session", "always_pattern"]
    pattern: str = "*"


class ApprovalPolicyEngine:
    """Evaluates whether a tool call requires human approval under active trust and taint state."""

    def __init__(
        self,
        *,
        trust_preset: TrustPreset = "balanced",
        require_read_approval: bool = True,
    ) -> None:
        self.trust_preset: TrustPreset = trust_preset
        self.require_read_approval = require_read_approval
        self._rules: list[AllowRule] = []

    @staticmethod
    def _extract_target(tool_name: str, args: dict[str, Any]) -> str:
        if tool_name in _READ_TOOLS or tool_name in _MUTATE_TOOLS:
            return str(args.get("path") or args.get("src_path") or args.get("subdir") or "")
        if tool_name in _EXEC_TOOLS:
            return str(args.get("command") or "")
        if tool_name in _BROWSER_TOOLS:
            return str(args.get("url") or "")
        return ""

    def record_decision(
        self,
        *,
        tool_name: str,
        args: dict[str, Any],
        scope: ApprovalScope,
        pattern: str | None = None,
    ) -> None:
        """Record a user approval decision for session or pattern reuse."""
        if scope == "session":
            self._rules.append(AllowRule(tool_name=tool_name, scope="session", pattern="*"))
        elif scope == "always_pattern":
            target_pattern = (pattern or self._extract_target(tool_name, args) or "*").strip()
            self._rules.append(
                AllowRule(
                    tool_name=tool_name,
                    scope="always_pattern",
                    pattern=target_pattern,
                )
            )

    def _matches_rule(self, tool_name: str, target: str) -> bool:
        for rule in self._rules:
            if rule.tool_name != tool_name:
                continue
            if rule.scope == "session":
                return True
            if rule.scope == "always_pattern" and fnmatch.fnmatch(target, rule.pattern):
                return True
        return False

    def requires_approval(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        session_tainted: bool = False,
    ) -> bool:
        """Return True if the tool invocation must pause for human approval."""
        target = self._extract_target(tool_name, args)

        # Destructive commands ALWAYS require explicit approval regardless of preset or rules.
        if tool_name in _EXEC_TOOLS and classify_command_risk(target) == "destructive":
            return True

        # Prompt-injection taint escalation: force approval on mutations, exec, and browser nav.
        if session_tainted and tool_name in (_MUTATE_TOOLS | _EXEC_TOOLS | _BROWSER_TOOLS):
            return True

        # Check explicit user allow rules first (for non-destructive, untainted calls).
        if self._matches_rule(tool_name, target):
            return False

        if tool_name in _READ_TOOLS:
            if self.trust_preset == "autonomous":
                return False
            return self.require_read_approval or self.trust_preset == "strict"

        if tool_name in _EXEC_TOOLS:
            risk = classify_command_risk(target)
            if self.trust_preset == "strict":
                return True
            if self.trust_preset == "balanced":
                return risk != "safe"
            # autonomous allows safe & caution, never destructive (handled above)
            return False

        if tool_name in _MUTATE_TOOLS:
            return self.trust_preset != "autonomous"

        if tool_name in _BROWSER_TOOLS:
            return self.trust_preset != "autonomous"

        return False
