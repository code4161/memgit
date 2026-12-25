"""Asking whether a process runs must not disturb it."""
import subprocess
import sys

from memgit.proc import pid_alive


def test_a_running_process_is_seen_and_left_alone():
    p = subprocess.Popen([sys.executable, '-c', 'input()'], stdin=subprocess.PIPE)
    try:
        for _ in range(20):
            assert pid_alive(p.pid)
        assert p.poll() is None
    finally:
        p.communicate(b'\n', timeout=30)
    assert p.returncode == 0
    assert not pid_alive(p.pid)


def test_ids_that_name_no_process():
    assert not pid_alive(0) and not pid_alive(-1)
    assert not pid_alive(2 ** 22 + 1)          # above the largest id macOS and Linux give out
