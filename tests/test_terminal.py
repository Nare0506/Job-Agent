import os
import subprocess
import sys
from pathlib import Path

import pytest

pty = pytest.importorskip("pty")
ROOT = Path(__file__).resolve().parent.parent


def test_keys_pressed_before_the_question_do_not_spoil_the_answer():
    code = "import time; print('busy', flush=True); time.sleep(1.5); from terminal import ask; print('GOT', repr(ask('ok? ')))"
    parent, child = pty.openpty()
    proc = subprocess.Popen([sys.executable, "-c", code], cwd=ROOT, stdin=child, stdout=subprocess.PIPE)
    try:
        assert proc.stdout.readline().strip() == b"busy"
        os.write(parent, b"\x1b[A\x1b[D\x1b[D")
        assert proc.stdout.read(4) == b"ok? "
        os.write(parent, b"y\n")
        assert b"GOT 'y'" in proc.communicate(timeout=10)[0]
    finally:
        proc.kill()
        os.close(parent)
        os.close(child)
