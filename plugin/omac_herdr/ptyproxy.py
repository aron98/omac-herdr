"""A transparent pseudo-terminal between Herdr Core and omac (SPEC §12.3, Herdr Core only).

Everything passes through unchanged except one thing: in the agent's OSC 7501 status
reports, `app=claude-code` / `app=opencode` become `app=omac-claude-code` /
`app=omac-opencode`. The Herdr app takes an agent's icon and name from that field
(programs.json), so sandboxed agents get their own "behind bars" icon and name.

Not used for the herdr TUI: there the agent must stay the pane's foreground process
for herdr's process-based detection.
"""
from __future__ import annotations

import errno
import fcntl
import os
import re
import select
import signal
import struct
import sys
import termios
import tty
from typing import Dict, List, Mapping, Optional

OSC_START = b"\x1b]7501;"
MAX_PENDING = 16384          # an unterminated OSC longer than this is passed through as is
_APP = re.compile(rb"(^|:)app=([A-Za-z0-9._-]+)(?=:|$)")


class Rewriter:
    """Rewrites the app field of OSC 7501 sequences in a byte stream, handling
    sequences split across reads. Other bytes are never modified or reordered."""

    def __init__(self, apps: Mapping[str, str]):
        self.apps = {k.encode(): v.encode() for k, v in apps.items()}
        self.pending = b""

    def _rewrite(self, body: bytes) -> bytes:
        def swap(m: "re.Match[bytes]") -> bytes:
            return m.group(1) + b"app=" + self.apps.get(m.group(2), m.group(2))
        return _APP.sub(swap, body)

    def feed(self, data: bytes) -> bytes:
        data = self.pending + data
        self.pending = b""
        out, i = [], 0
        while True:
            start = data.find(OSC_START, i)
            if start < 0:
                # keep a possible partial "\x1b]7501;" at the very end for the next read
                tail = 0
                for k in range(min(len(OSC_START) - 1, len(data) - i), 0, -1):
                    if OSC_START.startswith(data[len(data) - k:]):
                        tail = k
                        break
                out.append(data[i:len(data) - tail])
                self.pending = data[len(data) - tail:]
                break
            out.append(data[i:start])
            body_start = start + len(OSC_START)
            st, bel = data.find(b"\x1b\\", body_start), data.find(b"\x07", body_start)
            ends = [e for e in (st, bel) if e >= 0]
            if not ends:
                rest = data[start:]
                if len(rest) > MAX_PENDING:
                    out.append(rest)               # not a sane status report: pass it through
                else:
                    self.pending = rest
                break
            end = min(ends)
            out.append(OSC_START + self._rewrite(data[body_start:end]))
            i = end
        return b"".join(out)

    def flush(self) -> bytes:
        rest, self.pending = self.pending, b""
        return rest


def _copy_winsize(src_fd: int, dst_fd: int) -> None:
    try:
        size = fcntl.ioctl(src_fd, termios.TIOCGWINSZ, b"\0" * 8)
        fcntl.ioctl(dst_fd, termios.TIOCSWINSZ, size)
    except OSError:
        pass


def _write_all(fd: int, data: bytes) -> None:
    while data:
        try:
            n = os.write(fd, data)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EINTR):
                continue
            raise
        data = data[n:]


def run(argv: List[str], env: Dict[str, str], cwd: Optional[str], apps: Mapping[str, str]) -> int:
    """Run argv on a new pseudo-terminal, relaying stdin/stdout, and return its exit code."""
    pid, master = os.forkpty()
    if pid == 0:                                       # child: becomes omac
        try:
            if cwd:
                os.chdir(cwd)
            os.execvpe(argv[0], argv, env)
        except OSError as exc:
            os.write(2, f"omac-herdr: cannot start {argv[0]}: {exc}\n".encode())
        os._exit(127)

    stdin, stdout = sys.stdin.fileno(), sys.stdout.fileno()
    interactive = os.isatty(stdin)
    saved = termios.tcgetattr(stdin) if interactive else None
    if interactive:
        _copy_winsize(stdin, master)
        tty.setraw(stdin)
        signal.signal(signal.SIGWINCH, lambda *_: _copy_winsize(stdin, master))
    # The child sees signals through its own terminal (raw mode passes ^C as a byte);
    # these only reach us if sent to our pid directly: forward them.
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, lambda s, _f: os.kill(pid, s))
    rewriter = Rewriter(apps)
    fds = [master, stdin]
    try:
        while True:
            try:
                ready, _, _ = select.select(fds, [], [])
            except InterruptedError:
                continue
            if master in ready:
                try:
                    data = os.read(master, 65536)
                except OSError:
                    data = b""
                if not data:
                    break
                _write_all(stdout, rewriter.feed(data))
            if stdin in ready:
                data = os.read(stdin, 65536)
                if not data:
                    fds.remove(stdin)                  # stdin closed: keep relaying output
                else:
                    _write_all(master, data)
        _write_all(stdout, rewriter.flush())
    finally:
        if saved is not None:
            termios.tcsetattr(stdin, termios.TCSADRAIN, saved)
        os.close(master)
    _, status = os.waitpid(pid, 0)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    return 128 + os.WTERMSIG(status) if os.WIFSIGNALED(status) else 1
