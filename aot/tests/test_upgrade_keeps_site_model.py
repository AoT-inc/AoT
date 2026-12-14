# coding=utf-8
"""3D 현장 모형 폴더(`aot/databases/site_model/`)가 업그레이드·백업·복원에서 살아남는지.

사진은 수 GB 가 될 수 있어 복사하지 않고 이름만 바꾸며 백업에는 담지 않는다.
원격 서버 키(`remote.json`, 0600)는 설정이 남는 곳이면 함께 남는다.
실제 스크립트를 임시 디렉터리 위에서 돌린다(systemd·root 는 쓰지 않는다).
"""
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

from aot.tests.test_upgrade_rollback import _exe, _run, box  # noqa: F401 - fixture

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "aot" / "scripts"
SM = "aot/databases/site_model"


def _seed(install):
    base = install / SM
    (base / "layers" / "L1").mkdir(parents=True)
    (base / "layers" / "L1" / "a.jpg").write_text("photo")
    (base / "remote.json").write_text('{"api_key": "k"}')
    os.chmod(base, 0o700)
    os.chmod(base / "remote.json", 0o600)
    return base


def _mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def _assert_whole(install):
    base = install / SM
    assert (base / "layers/L1/a.jpg").read_text() == "photo"
    assert (base / "remote.json").is_file()
    assert _mode(base) == 0o700 and _mode(base / "remote.json") == 0o600


def _holds(box):
    return list(box["cur"].parent.glob(".aot-site-model-*"))


def test_upgrade_renames_photos_and_keeps_key_in_backup(box):
    inode = os.stat(_seed(box["cur"]) / "layers/L1/a.jpg").st_ino
    r = _run(box)
    assert r.returncode == 0, r.stdout + r.stderr
    _assert_whole(box["cur"])
    assert os.stat(box["cur"] / SM / "layers/L1/a.jpg").st_ino == inode, "복사가 아니라 이동"
    backup = next(box["bak"].glob("AoT-backup-*"))
    assert not (backup / SM / "layers").exists()
    assert _mode(backup / SM / "remote.json") == 0o600
    assert not _holds(box)


@pytest.mark.parametrize("stage", ["after_stop", "after_env_move", "after_db_copy", "after_swap"])
def test_failed_upgrade_puts_the_folder_back(box, stage):
    _seed(box["cur"])
    r = _run(box, AOT_UPGRADE_INJECT_FAIL=stage)
    assert r.returncode == 97, r.stdout
    _assert_whole(box["cur"])
    assert not _holds(box)


def test_failed_post_script_puts_the_folder_back(box):
    _seed(box["cur"])
    r = _run(box, POST_FAIL="1")
    assert r.returncode != 0
    _assert_whole(box["cur"])
    assert not _holds(box)


def test_failed_swap_puts_the_folder_back(box):
    # 옛 설치를 백업 자리로 옮기는 `mv` 만 실패시킨다(임시 자리에 둔 상태에서 실패).
    _seed(box["cur"])
    real_mv = shutil.which("mv")
    _exe(box["fake"] / "mv", 'case "$2" in */AoT-backup-*) exit 1;; esac\nexec %s "$@"\n' % real_mv)
    r = _run(box)
    assert r.returncode != 0, r.stdout
    _assert_whole(box["cur"])
    assert not _holds(box)


def test_wipe_upgrade_leaves_the_folder_in_the_backup(box):
    _seed(box["cur"])
    r = subprocess.run(["bash", str(box["runner"]), "true"], env=box["env"],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr
    _assert_whole(next(box["bak"].glob("AoT-backup-*")))
    assert not (box["cur"] / SM).exists()


def _boxed_script(tmp_path, name):
    """`name` 을 임시 설치 위에서 돌릴 수 있게 경로와 root 확인만 바꾼다."""
    text = (SCRIPTS / name).read_text(encoding="utf-8")
    text = (text.replace('"$EUID" -ne 0', '0 -ne 0')
            .replace("/var/aot-root", str(tmp_path / "opt/AoT"))
            .replace("/var/AoT-backups", str(tmp_path / "bak"))
            .replace("/var/tmp", str(tmp_path / "tmp")))
    script = tmp_path / name
    script.write_text(text, encoding="utf-8")
    fake = tmp_path / "fakebin"
    fake.mkdir(exist_ok=True)
    for cmd in ("service", "apachectl", "sleep"):
        _exe(fake / cmd, "exit 0\n")
    return script, dict(os.environ, PATH=f"{fake}:{os.environ['PATH']}")


def _fake_install(install):
    (install / "env/bin").mkdir(parents=True)
    (install / "aot/scripts").mkdir(parents=True)
    (install / "aot/databases").mkdir(parents=True)
    _exe(install / "env/bin/python", "echo 26.9.4\n")
    _exe(install / "env/bin/python3", "exit 0\n")
    _exe(install / "aot/scripts/upgrade_commands.sh", "exit 0\n")
    _exe(install / "aot/scripts/upgrade_post.sh", "exit 0\n")


@pytest.mark.skipif(not shutil.which("rsync"), reason="rsync 없음")
def test_native_backup_leaves_photos_out_but_keeps_the_key(tmp_path):
    install = tmp_path / "opt/AoT"
    _fake_install(install)
    _seed(install)
    (tmp_path / "tmp").mkdir()
    script, env = _boxed_script(tmp_path, "aot_backup_create.sh")
    r = subprocess.run(["bash", str(script)], env=env, capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout
    backup = next((tmp_path / "bak").glob("AoT-backup-*"))
    assert not (backup / SM / "layers").exists()
    assert _mode(backup / SM / "remote.json") == 0o600
    assert (install / SM / "layers/L1/a.jpg").exists()


def test_native_restore_carries_photos_over(tmp_path):
    install = tmp_path / "opt/AoT"
    _fake_install(install)
    _seed(install)
    (tmp_path / "bak").mkdir()
    chosen = tmp_path / "bak/AoT-backup-old"
    _fake_install(chosen)
    shutil.rmtree(chosen / "env")
    (chosen / SM).mkdir(parents=True)
    (chosen / SM / "remote.json").write_text("from-backup")
    script, env = _boxed_script(tmp_path, "aot_backup_restore.sh")
    r = subprocess.run(["bash", str(script), str(chosen)], env=env,
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0, r.stdout
    assert (install / SM / "layers/L1/a.jpg").read_text() == "photo", r.stdout
    assert (install / SM / "remote.json").read_text() == "from-backup"


def test_update_permissions_leaves_the_folder_modes(tmp_path):
    install = tmp_path / "AoT"
    _seed(install)
    other = install / "aot/other.txt"
    other.write_text("x")
    os.chmod(other, 0o600)
    text = (SCRIPTS / "upgrade_commands.sh").read_text(encoding="utf-8")
    block = text[text.index("    'update-permissions')"):text.index("chmod 770 /opt/AoT")]
    lines = [ln.strip() for ln in block.splitlines()
             if ln.strip().startswith(("SITE_MODEL_DIR=", "find "))]
    subprocess.run(["bash", "-c", "\n".join(lines)], check=True,
                   env=dict(os.environ, AOT_PATH=str(install)))
    _assert_whole(install)
    assert _mode(other) != 0o600, "나머지 파일은 지금처럼 권한을 넓힌다"


def test_docker_backup_and_restore_carry_the_remote_server_key(tmp_path, monkeypatch):
    from aot.utils import docker_backup
    live = tmp_path / "data/site_model/remote.json"
    live.parent.mkdir(parents=True)
    live.write_text("orig")
    os.chmod(live, 0o600)
    monkeypatch.setattr(docker_backup, "SITE_MODEL_REMOTE", str(live))
    monkeypatch.setattr(docker_backup, "UPLOAD_DIRS", [])
    monkeypatch.setattr(docker_backup, "BACKUP_ONLY_DIRS", [])
    monkeypatch.setattr(docker_backup, "BACKUP_PATH", str(tmp_path / "backups"))
    monkeypatch.setattr(docker_backup, "SQL_DATABASE_AOT", str(tmp_path / "none.db"))
    for name in ("_terminate_daemon_sync", "generate_widget_html", "reload_frontend"):
        monkeypatch.setattr(docker_backup, name, lambda *a, **k: None)

    status, dest = docker_backup.docker_backup_create()
    assert status == 0, dest
    shutil.rmtree(live.parent)  # 새 기기
    assert docker_backup.docker_backup_restore(dest)[0] == 0
    assert live.read_text() == "orig" and _mode(live) == 0o600
