"""Asking whether a process runs must not disturb it."""
import os
import subprocess
import sys
from pathlib import Path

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


def test_text_files_do_not_depend_on_the_system_encoding(tmp_path):
    """Windows defaults to a code page that has no warning sign or emoji, so writing the flat
    copies after a pull, or the exported digest, failed there. ASCII stands in for it here."""
    code = (
        "import sys, locale\n"
        "from pathlib import Path\n"
        "from datetime import datetime, timezone\n"
        "from memgit.repo import Repository\n"
        "from memgit.models import Mnemonic\n"
        "from memgit.cloud.auto import export_digest\n"
        "t = Path(sys.argv[1]); r = Repository.init(t)\n"
        "r.add(Mnemonic(type_code='cn', slug='s', rule='\\u26a0 caf\\u00e9', priority=3,"
        " timestamp=datetime.now(timezone.utc)))\n"
        "r.commit(message='\\u26a0'); r.write_flat(); r.import_flat(); export_digest(r.path, t / 'd.md')\n"
        "assert '\\u26a0 caf\\u00e9' in (t / 'd.md').read_text(encoding='utf-8')\n"
        "assert r.get('s').rule == '\\u26a0 caf\\u00e9'\n")
    env = {**os.environ, 'PYTHONUTF8': '0', 'PYTHONCOERCECLOCALE': '0', 'LC_ALL': 'C', 'LANG': 'C',
           'PYTHONPATH': str(Path(__file__).resolve().parents[1])}
    p = subprocess.run([sys.executable, '-c', code, str(tmp_path)], env=env, capture_output=True, timeout=60)
    assert p.returncode == 0, p.stderr.decode('utf-8', 'replace')
