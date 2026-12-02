# coding=utf-8
"""웹 업그레이드 화면이 읽는 '.upgrade' 표시(0 평상, 1 진행 중, 2 실패)의 낡음 판정.

업그레이드 스크립트는 시작할 때 1 을 쓰고, 끝나면 0, 실패하면 2 를 쓴다. 그런데 스크립트가
강제로 죽거나(SIGKILL·전원 차단) 서버가 꺼지면 1 이 그대로 굳어, 화면이 영원히 '진행 중'
으로 보인다(aot-005, 26.11.2). 표시가 1 인데 업그레이드 프로세스가 없고 표시가 한동안
갱신되지 않았다면 실패(2)로 본다.
"""
import logging
import os
import subprocess
import time

logger = logging.getLogger(__name__)

# 웹 버튼이 스크립트를 띄운 직후에는 프로세스가 아직 안 보일 수 있다.
START_GRACE_SECONDS = 120

_PATTERN = r'upgrade_(download|install|post)\.sh'


def upgrade_process_running():
    """업그레이드 스크립트(또는 그 systemd scope)가 실행 중이면 True."""
    try:
        r = subprocess.run(['pgrep', '-f', _PATTERN],
                           capture_output=True, timeout=5)
        if r.returncode == 0:
            return True
    except FileNotFoundError:
        pass  # pgrep 없음: 아래 scope 확인만으로 판단
    except Exception:
        logger.exception("pgrep failed")
        return True  # 확신이 없으면 진행 중으로 둔다(실패로 오판해 덮어쓰지 않는다)
    try:
        r = subprocess.run(['systemctl', 'list-units', '--no-legend', '--all',
                            'aot-upgrade-*.scope'],
                           capture_output=True, text=True, timeout=5)
        if r.returncode == 0 and 'running' in r.stdout:
            return True
    except Exception:
        pass
    return False


def read_upgrade_flag(path, running=upgrade_process_running,
                      grace=START_GRACE_SECONDS, now=time.time):
    """'.upgrade' 를 읽어 0/1/2 를 돌려준다. 낡은 1 은 2 로 고쳐 쓰고 2 를 돌려준다."""
    with open(path) as f:
        flag = int(f.read(1))
    if flag != 1:
        return flag
    try:
        age = now() - os.path.getmtime(path)
    except OSError:
        return flag
    if age < grace or running():
        return flag
    try:
        with open(path, 'w') as f:
            f.write('2')
    except OSError:
        logger.exception("could not mark stale upgrade flag as failed")
    return 2
