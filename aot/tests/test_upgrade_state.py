# coding=utf-8
"""`.upgrade` 가 1 로 굳었을 때(업그레이드 프로세스 없음) 화면이 실패로 보게 한다."""
import os

from aot.utils.upgrade_state import read_upgrade_flag


def _flag(tmp_path, val, age):
    p = tmp_path / ".upgrade"
    p.write_text(val)
    t = os.path.getmtime(p) - age
    os.utime(p, (t, t))
    return str(p)


def test_running_upgrade_stays_in_progress(tmp_path):
    p = _flag(tmp_path, "1", 3600)
    assert read_upgrade_flag(p, running=lambda: True) == 1
    assert open(p).read() == "1"


def test_stale_flag_becomes_failed(tmp_path):
    p = _flag(tmp_path, "1", 3600)
    assert read_upgrade_flag(p, running=lambda: False) == 2
    assert open(p).read() == "2"


def test_fresh_flag_gets_grace_period(tmp_path):
    p = _flag(tmp_path, "1", 5)
    assert read_upgrade_flag(p, running=lambda: False) == 1


def test_other_values_untouched(tmp_path):
    assert read_upgrade_flag(_flag(tmp_path, "0", 9999), running=lambda: False) == 0
    assert read_upgrade_flag(_flag(tmp_path, "2", 9999), running=lambda: False) == 2
