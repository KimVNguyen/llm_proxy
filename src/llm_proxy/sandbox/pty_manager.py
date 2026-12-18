"""Bounded PTY session manager for interactive sandbox terminals (S2.4)."""

from __future__ import annotations

import fcntl
import os
import pty
import select
import signal
import struct
import termios
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class _PtySession:
    session_id: str
    pid: int
    master_fd: int
    created_at: float = field(default_factory=time.monotonic)
    last_activity_at: float = field(default_factory=time.monotonic)


class PtySessionManager:
    """Manages a bounded pool of isolated bash PTY sessions confined to a workspace root."""

    def __init__(
        self,
        *,
        workspace_root: Path,
        max_sessions: int = 8,
        idle_timeout_seconds: float = 1800.0,
    ) -> None:
        self._workspace_root = workspace_root.resolve()
        self._max_sessions = max(1, max_sessions)
        self._idle_timeout_seconds = max(30.0, idle_timeout_seconds)
        self._sessions: dict[str, _PtySession] = {}

    def list_sessions(self) -> list[str]:
        """Return active PTY session IDs."""
        return list(self._sessions.keys())

    def create_session(self, *, cols: int = 120, rows: int = 32) -> str:
        """Spawn a new PTY shell in the workspace directory."""
        self.cleanup_idle()
        if len(self._sessions) >= self._max_sessions:
            raise RuntimeError(
                f"Maximum PTY sessions ({self._max_sessions}) reached."
            )
        pid, master_fd = pty.fork()
        if pid == 0:  # pragma: no cover - child process
            os.chdir(str(self._workspace_root))
            env = {
                "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
                "HOME": str(self._workspace_root),
                "TERM": "xterm-256color",
                "LANG": "C.UTF-8",
            }
            shell = "/bin/bash" if os.path.exists("/bin/bash") else "/bin/sh"
            os.execve(shell, [shell, "-i"], env)

        # Configure non-blocking reads and initial window size on parent master_fd.
        flags = fcntl.fcntl(master_fd, fcntl.F_GETFL)
        fcntl.fcntl(master_fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        self._set_winsize(master_fd, cols=cols, rows=rows)
        sid = uuid.uuid4().hex[:16]
        self._sessions[sid] = _PtySession(
            session_id=sid, pid=pid, master_fd=master_fd
        )
        return sid

    @staticmethod
    def _set_winsize(fd: int, *, cols: int, rows: int) -> None:
        winsize = struct.pack("HHHH", max(1, rows), max(1, cols), 0, 0)
        try:
            fcntl.ioctl(fd, termios.TIOCSWINSZ, winsize)
        except OSError:
            pass

    def resize(self, session_id: str, *, cols: int, rows: int) -> None:
        """Resize an active PTY window."""
        sess = self._sessions.get(session_id)
        if sess is None:
            raise KeyError(f"Unknown PTY session: {session_id}")
        sess.last_activity_at = time.monotonic()
        self._set_winsize(sess.master_fd, cols=cols, rows=rows)

    def write(self, session_id: str, data: bytes) -> None:
        """Write input bytes to a PTY session."""
        sess = self._sessions.get(session_id)
        if sess is None:
            raise KeyError(f"Unknown PTY session: {session_id}")
        sess.last_activity_at = time.monotonic()
        os.write(sess.master_fd, data)

    def read_available(self, session_id: str, *, max_bytes: int = 8192) -> bytes:
        """Read any currently available output bytes without blocking."""
        sess = self._sessions.get(session_id)
        if sess is None:
            raise KeyError(f"Unknown PTY session: {session_id}")
        readable, _, _ = select.select([sess.master_fd], [], [], 0.0)
        if not readable:
            return b""
        try:
            chunk = os.read(sess.master_fd, max_bytes)
            if chunk:
                sess.last_activity_at = time.monotonic()
            return chunk
        except OSError:
            return b""

    def close_session(self, session_id: str) -> None:
        """Terminate and reap a PTY session."""
        sess = self._sessions.pop(session_id, None)
        if sess is None:
            return
        try:
            os.close(sess.master_fd)
        except OSError:
            pass
        try:
            os.kill(sess.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
        try:
            os.waitpid(sess.pid, os.WNOHANG)
        except ChildProcessError:
            pass

    def cleanup_idle(self) -> int:
        """Close sessions that exceeded the idle timeout and return count closed."""
        now = time.monotonic()
        stale = [
            sid
            for sid, sess in self._sessions.items()
            if (now - sess.last_activity_at) > self._idle_timeout_seconds
        ]
        for sid in stale:
            self.close_session(sid)
        return len(stale)

    def close_all(self) -> None:
        """Terminate all active PTY sessions (used on shutdown)."""
        for sid in list(self._sessions.keys()):
            self.close_session(sid)
