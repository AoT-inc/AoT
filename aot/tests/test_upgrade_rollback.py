# coding=utf-8
"""upgrade_install.sh 가 어디서 실패하든 옛 버전으로 되돌리는지 지키는 시험.

26.11.2 업그레이드(aot-005)는 중간에 죽어 서비스는 꺼지고 env 는 /tmp 에 남고 `.upgrade`=1 로
굳었다. 여기서는 실제 스크립트를 임시 디렉터리 위에서(가짜 service·systemctl·python3) 돌려
성공 경로와 단계별 고장 주입 경로를 확인한다. systemd 위의 진짜 시험은
aot/scripts/dev/upgrade_vm/ 하네스가 맡는다.
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "aot" / "scripts" / "upgrade_install.sh"
TEXT = SCRIPT.read_text(encoding="utf-8")


# ---- 구조(내용) 검사 ---------------------------------------------------------

def test_services_are_stopped_before_env_is_moved():
    start = TEXT.index("SVC_STOPPED=1\n")
    stop_daemon = TEXT.index("service aot stop", start)
    stop_web = TEXT.index("systemctl stop aotflask aotmcp", start)
    env_move = TEXT.index("Moving env directory", start)
    db_copy = TEXT.index("Copying databases", start)
    assert stop_daemon < stop_web < env_move < db_copy


def test_exit_trap_rolls_back_and_never_leaves_flag_at_one():
    assert "trap on_exit EXIT" in TEXT
    assert "rollback_upgrade" in TEXT
    body = TEXT[TEXT.index("function on_exit"):TEXT.index("trap on_exit EXIT")]
    assert "echo '2'" in body and "rollback_upgrade" in body


def test_env_move_checks_filesystem_and_falls_back_to_copy():
    assert "fs_id" in TEXT and "cp -a" in TEXT


def test_detach_fallback_is_explicit_and_logged():
    assert "setsid" in TEXT
    assert "detach path: systemd-run scope" in TEXT
    assert "detach path: setsid nohup" in TEXT
    # 서비스 cgroup 안에서 분리 수단이 없으면 아무것도 바꾸기 전에 중단한다
    assert "/proc/self/cgroup" in TEXT


# ---- 기능 시험 -----------------------------------------------------------------

def _exe(path, body):
    path.write_text("#!/bin/bash\n" + body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)


@pytest.fixture
def box(tmp_path):
    root = tmp_path
    opt, bak, tmpd, fake = root / "opt", root / "bak", root / "tmp", root / "fakebin"
    for d in (opt, bak, tmpd, fake, root / "var"):
        d.mkdir()
    cur = opt / "AoT"
    (cur / "aot/scripts").mkdir(parents=True)
    (cur / "aot/utils").mkdir(parents=True)
    (cur / "aot/databases").mkdir(parents=True)
    (cur / "env/bin").mkdir(parents=True)
    (cur / "cameras").mkdir()
    (cur / "cameras/cam.txt").write_text("c")
    (cur / "aot/databases/aot.db").write_text("olddb")
    (cur / "aot/databases/flask_secret_key").write_text("k")
    (cur / "aot/aot_flask/ssl_certs").mkdir(parents=True)
    (cur / ".upgrade").write_text("1")
    (cur / "aot/scripts/upgrade_check.py").write_text("import sys; sys.exit(0)\n")
    (cur / "aot/utils/github_release_info.py").write_text("")
    _exe(cur / "env/bin/python3", 'case "$*" in *github_release_info*) echo "${FAKE_VERSION:-26.9.4}";; esac\nexit 0\n')
    (cur / "aot/config/").mkdir(parents=True)
    (cur / "aot/config/__init__.py").write_text("")
    os.symlink(cur, root / "var" / "aot-root")

    new = tmpd / "AoT-new"
    (new / "aot/scripts").mkdir(parents=True)
    (new / "aot/utils").mkdir(parents=True)
    (new / "aot/functions/custom_functions").mkdir(parents=True)
    (new / "aot/utils/github_release_info.py").write_text("")
    runner = new / "aot/scripts/upgrade_install.sh"
    # 시험에서는 root 확인만 우회한다(나머지는 그대로).
    runner.write_text(SCRIPT.read_text(encoding="utf-8").replace('"$EUID" -ne 0', '0 -ne 0'),
                      encoding="utf-8")
    _exe(new / "aot/scripts/upgrade_post.sh", 'echo post-ran >> "$CALLS"\n[ -n "$POST_FAIL" ] && exit 1\nexit 0\n')

    calls = root / "calls.log"
    for name in ("service", "systemctl"):
        _exe(fake / name, 'echo "%s $*" >> "$CALLS"\nexit 0\n' % name)
    env = dict(os.environ,
               PATH=f"{fake}:{os.environ['PATH']}",
               CALLS=str(calls),
               AOT_UPGRADE_DETACHED="1",
               AOT_ROOT_LINK=str(root / "var" / "aot-root"),
               AOT_OPT_DIR=str(opt),
               AOT_BACKUP_ROOT=str(bak),
               AOT_UPGRADE_SETTLE_SECS="0")
    return dict(root=root, cur=cur, new=new, runner=runner, env=env, calls=calls, bak=bak, fake=fake)


def _run(box, **extra):
    env = dict(box["env"], **extra)
    r = subprocess.run(["bash", str(box["runner"])], env=env, capture_output=True, text=True, timeout=120)
    return r


def _calls(box):
    return box["calls"].read_text() if box["calls"].exists() else ""


def _assert_restored(box, r):
    cur = box["cur"]
    assert cur.is_dir()
    assert (cur / "env/bin/python3").exists(), r.stdout
    assert (cur / "cameras/cam.txt").exists(), r.stdout
    assert (cur / "aot/databases/aot.db").read_text() == "olddb"
    assert (cur / ".upgrade").read_text().strip() == "2"
    assert "systemctl start aotflask aotmcp" in _calls(box)
    assert "service aot start" in _calls(box)
    assert "restored to version 26.9.4" in r.stdout


def test_success_path(box):
    r = _run(box)
    assert r.returncode == 0, r.stdout + r.stderr
    new = box["cur"]  # 새 설치가 같은 자리로 들어간다
    assert (new / ".upgrade").read_text().strip() == "0"
    assert (new / "env/bin/python3").exists()
    assert (new / "aot/scripts/upgrade_post.sh").exists()
    backups = list(box["bak"].glob("AoT-backup-*-26.9.4"))
    assert len(backups) == 1 and (backups[0] / "aot/databases/aot.db").exists()
    assert "post-ran" in _calls(box)
    # 서비스는 데몬 → 웹·MCP 순으로 멈추고, 그 뒤에야 복원 호출이 없다
    c = _calls(box)
    assert c.index("service aot stop") < c.index("systemctl stop aotflask aotmcp")
    assert "service aot start" not in c


@pytest.mark.parametrize("stage", ["after_stop", "after_env_move", "after_db_copy", "after_swap"])
def test_injected_failure_restores_old_install(box, stage):
    r = _run(box, AOT_UPGRADE_INJECT_FAIL=stage)
    assert r.returncode == 97, r.stdout
    _assert_restored(box, r)
    assert not list(box["bak"].glob("AoT-backup-*")), "백업 자리가 비워져야 한다(옛 설치가 제자리로)"


def test_post_script_failure_restores_old_install(box):
    r = _run(box, POST_FAIL="1")
    assert r.returncode != 0
    _assert_restored(box, r)
    assert list(box["bak"].glob("AoT-failed-*")), "실패한 새 설치는 진단용으로 남긴다"


def test_cross_filesystem_env_is_copied_and_original_kept(box):
    # 파일시스템 번호를 'env 와 그 밖' 으로 다르게 보이게 하는 가짜 stat
    _exe(box["fake"] / "stat", 'for a; do p="$a"; done\ncase "$p" in */env) echo 1;; *) echo 2;; esac\n')
    r = _run(box, AOT_UPGRADE_INJECT_FAIL="after_env_move")
    assert "Copying env directory" in r.stdout
    assert (box["new"] / "env/bin/python3").exists()  # 복사본이 새 쪽에 있고
    _assert_restored(box, r)                           # 원본은 그대로


def test_sigterm_also_rolls_back(box):
    # 신호로 끝나도 되돌린다 — 느린 가짜 post 중에 TERM
    _exe(box["new"] / "aot/scripts/upgrade_post.sh", 'sleep 4\n')
    p = subprocess.Popen(["bash", str(box["runner"])], env=box["env"], stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    import time
    deadline = time.time() + 20
    while time.time() < deadline and not list(box["bak"].glob("AoT-backup-*")):
        time.sleep(0.1)
    time.sleep(0.5)
    # 스크립트 프로세스에 TERM(bash 는 자식이 끝난 뒤 트랩을 실행한다)
    p.terminate()
    out, _ = p.communicate(timeout=60)
    _assert_restored(box, subprocess.CompletedProcess([], 143, out, ""))
