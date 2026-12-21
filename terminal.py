"""terminal.py - Ask a question in the terminal."""

from __future__ import annotations

import sys


def ask(prompt: str) -> str:
    """input(), but keys pressed before the question appeared (e.g. arrow keys while waiting) don't count."""
    try:
        import termios
        if sys.stdin.isatty():
            termios.tcflush(sys.stdin, termios.TCIFLUSH)
    except Exception:   # Windows, or stdin isn't a real terminal (the dashboard uses a pipe)
        pass
    return input(prompt).strip()
