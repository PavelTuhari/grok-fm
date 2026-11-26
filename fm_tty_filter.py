#!/usr/bin/env python3
"""Run the Grok binary and show its command name as grok-fm.

The binary prints `grok --resume` when a session ends. This filter changes
that chrome to `grok-fm` without delaying the TUI: it holds a byte back only
when a chunk ends in the middle of one of those phrases.
"""

from __future__ import annotations

import os
import pty
import select
import signal
import subprocess
import sys
import termios
import tty

REPLACEMENTS = (
    ("grok --minimal --resume", "grok-fm --minimal --resume"),
    ("grok --resume", "grok-fm --resume"),
    ("grok --continue", "grok-fm --continue"),
    ("Usage: grok", "Usage: grok-fm"),
    ("Run `grok ", "Run `grok-fm "),
    ("run `grok ", "run `grok-fm "),
)
HOLD = max(len(old) for old, _ in REPLACEMENTS) - 1


def rewrite(text):
    for old, new in REPLACEMENTS:
        text = text.replace(old, new)
    return text


def split_hold(text):
    hold = 0
    limit = min(HOLD, len(text))
    for size in range(1, limit + 1):
        tail = text[-size:]
        if any(old.startswith(tail) for old, _ in REPLACEMENTS):
            hold = size
    if hold:
        return text[:-hold], text[-hold:]
    return text, ""


def copy_winsize(fd):
    if not sys.stdin.isatty():
        return
    packed = fcntl_ioctl_winsize(sys.stdin.fileno())
    import fcntl

    fcntl.ioctl(fd, termios.TIOCSWINSZ, packed)


def fcntl_ioctl_winsize(fd):
    import fcntl

    return fcntl.ioctl(fd, termios.TIOCGWINSZ, b"\0" * 8)


def pipe_mode(binary, args):
    proc = subprocess.Popen([binary, *args], stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    assert proc.stdout is not None
    pending = ""
    while True:
        chunk = proc.stdout.read(4096)
        if not chunk:
            break
        pending += chunk.decode("utf-8", "surrogateescape")
        ready, pending = split_hold(pending)
        if ready and not emit(rewrite(ready)):
            proc.kill()
            return 0
    if pending:
        emit(rewrite(pending))
    return proc.wait()


def emit(text):
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        try:
            sys.stdout.close()
        except OSError:
            pass
        return False
    return True


def tty_mode(binary, args):
    pid, fd = pty.fork()
    if pid == 0:
        os.execv(binary, [binary, *args])
    old = termios.tcgetattr(sys.stdin)

    def on_winch(_signum, _frame):
        try:
            copy_winsize(fd)
        except OSError:
            pass

    signal.signal(signal.SIGWINCH, on_winch)
    tty.setraw(sys.stdin)
    try:
        copy_winsize(fd)
    except OSError:
        pass
    pending = ""
    try:
        while True:
            try:
                readable, _, _ = select.select([sys.stdin, fd], [], [])
            except InterruptedError:
                continue
            if sys.stdin in readable:
                try:
                    typed = os.read(sys.stdin.fileno(), 4096)
                except OSError:
                    typed = b""
                if not typed:
                    break
                os.write(fd, typed)
            if fd in readable:
                try:
                    data = os.read(fd, 4096)
                except OSError:
                    data = b""
                if not data:
                    break
                pending += data.decode("utf-8", "surrogateescape")
                ready, pending = split_hold(pending)
                if ready:
                    os.write(sys.stdout.fileno(), rewrite(ready).encode("utf-8", "surrogateescape"))
    finally:
        if pending:
            try:
                os.write(sys.stdout.fileno(), rewrite(pending).encode("utf-8", "surrogateescape"))
            except OSError:
                pass
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, old)
    _, status = os.waitpid(pid, 0)
    if os.WIFEXITED(status):
        return os.WEXITSTATUS(status)
    return 1


def self_test():
    sample = "Resume this session with:\n  grok --resume 01a21734\nUsage: grok [OPTIONS]\n"
    out = rewrite(sample)
    assert "grok-fm --resume 01a21734" in out, out
    assert "Usage: grok-fm " in out, out
    assert "grok-fm-fm" not in rewrite("grok-fm --resume 1\n"), rewrite("grok-fm --resume 1")
    ready, held = split_hold("prefix grok --res")
    assert held == "grok --res", held
    assert ready == "prefix ", ready
    print("fm_tty_filter self-test passed")
    return 0


def main(argv):
    if argv[:1] == ["--self-test"]:
        return self_test()
    if len(argv) < 1:
        print("usage: fm_tty_filter.py BINARY [args...]", file=sys.stderr)
        return 2
    binary, args = argv[0], argv[1:]
    if sys.stdin.isatty() and sys.stdout.isatty():
        return tty_mode(binary, args)
    return pipe_mode(binary, args)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
