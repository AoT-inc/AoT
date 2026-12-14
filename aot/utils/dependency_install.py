"""Install a device module's unmet dependencies (apt / pip / bash-commands).

Moved out of routes_admin so the AI device-setup path (`aot.utils.device_setup`)
and the admin dependency page run the same installer. Runs as root through
aot_wrapper and restarts the daemon and the frontend at the end.
"""
import logging
import subprocess
import os

from aot.config import DEPENDENCY_INIT_FILE, DEPENDENCY_LOG_FILE, INSTALL_DIRECTORY
from aot.utils.service_control import reload_frontend, restart_daemon
from aot.utils.system_pi import cmd_output
from aot.utils.timekit import FARM, to_tz, utc_now

logger = logging.getLogger('aot.dependency_install')


def install_in_progress():
    """True while an install started by this module (or the admin page) runs."""
    try:
        with open(DEPENDENCY_INIT_FILE) as f:
            return f.read(1) == '1'
    except (IOError, OSError):
        return False


def install_dependencies(dependencies):
    now = to_tz(utc_now(), FARM).strftime("%Y-%m-%d %H:%M:%S %Z")
    dependency_list = []
    for each_dependency in dependencies:
        if each_dependency[0] not in dependency_list:
            dependency_list.append(each_dependency[0])
    
    # Check if running in Docker container
    IS_DOCKER = os.environ.get('DOCKER_CONTAINER', '').lower() in ('true', '1', 'yes')
    
    with open(DEPENDENCY_LOG_FILE, 'a+') as f:
        if IS_DOCKER:
            f.write("\n[{time}] Docker environment detected - using pip install only\n\n".format(time=now))
        else:
            f.write("\n[{time}] Dependency installation beginning. Installing: {deps}\n\n".format(
                time=now, deps=", ".join(dependency_list)))

    failures = []

    for each_dep in dependencies:
        if each_dep[2] == 'bash-commands':
            # In Docker, skip bash-commands (Raspberry Pi specific scripts)
            if IS_DOCKER:
                with open(DEPENDENCY_LOG_FILE, 'a+') as f:
                    f.write(f"\n[{now}] SKIPPING bash-commands in Docker: {each_dep[0]}\n")
                continue
            for each_command in each_dep[1]:
                try:
                    now = to_tz(utc_now(), FARM).strftime("[%Y-%m-%d %H:%M:%S %Z]")
                    command = "{cmd} >> {log} 2>&1".format(
                        cmd=each_command,
                        log=DEPENDENCY_LOG_FILE)
                    
                    with open(DEPENDENCY_LOG_FILE, 'a+') as f:
                        f.write(f"\n{now} Executing command: {each_command}\n")

                    cmd_out, cmd_err, cmd_status = cmd_output(
                        command, user='root', timeout=600, cwd="/tmp")

                    with open(DEPENDENCY_LOG_FILE, 'a+') as f:
                        now = to_tz(utc_now(), FARM).strftime("%Y-%m-%d %H:%M:%S %Z")
                        f.write(f"\n[{now}] Command returned: out: {cmd_out}, error: {cmd_err}, status: {cmd_status}\n")

                    if cmd_status != 0:
                        failures.append(each_command)
                except Exception:
                    logger.exception("Executing command")
        else:
            now = to_tz(utc_now(), FARM).strftime("[%Y-%m-%d %H:%M:%S %Z]")
            cmd = "{pth}/aot/scripts/aot_wrapper install_dependency {dep}" \
                  " >> {log} 2>&1".format(
                    pth=INSTALL_DIRECTORY,
                    log=DEPENDENCY_LOG_FILE,
                    dep=each_dep[1])
            with open(DEPENDENCY_LOG_FILE, 'a+') as f:
                f.write(f"\n{now} Installing: {each_dep[1]}\n")
            dep = subprocess.Popen(cmd, shell=True)
            dep.wait()
            if dep.returncode:
                failures.append(each_dep[1])
            now = to_tz(utc_now(), FARM).strftime("%Y-%m-%d %H:%M:%S %Z")
            with open(DEPENDENCY_LOG_FILE, 'a+') as f:
                f.write("\n[{time}] End install of {dep}\n\n".format(
                    time=now, dep=each_dep[0]))

    if failures:
        now = to_tz(utc_now(), FARM).strftime("%Y-%m-%d %H:%M:%S %Z")
        with open(DEPENDENCY_LOG_FILE, 'a+') as f:
            f.write("\n[{time}] #### Dependency install encountered errors. Failed items: {fails}\n\n".format(
                time=now, fails=", ".join(failures)))
        with open(DEPENDENCY_INIT_FILE, 'w') as f:
            f.write('0')
        return

    now = to_tz(utc_now(), FARM).strftime("[%Y-%m-%d %H:%M:%S %Z]")
    
    if IS_DOCKER:
        # In Docker, skip Pi-specific commands (chown, systemctl, etc.)
        with open(DEPENDENCY_LOG_FILE, 'a+') as f:
            f.write(f"\n{now} SKIPPING update_permissions in Docker (not needed)\n")
    else:
        cmd = "{pth}/aot/scripts/aot_wrapper update_permissions" \
              " >> {log}  2>&1".format(
                pth=INSTALL_DIRECTORY,
                log=DEPENDENCY_LOG_FILE)
        with open(DEPENDENCY_LOG_FILE, 'a+') as f:
            f.write(f"\n{now} Updating permissions\n")
        init = subprocess.Popen(cmd, shell=True)
        init.wait()

    now = to_tz(utc_now(), FARM).strftime("[%Y-%m-%d %H:%M:%S %Z]")
    with open(DEPENDENCY_LOG_FILE, 'a+') as f:
        f.write(f"\n{now} #### Dependencies installed. Restarting services...\n")

    with open(DEPENDENCY_INIT_FILE, 'w') as f:
        f.write('0')

    for action_func, label in [(restart_daemon, "Restarting daemon"),
                               (reload_frontend, "Reloading frontend")]:
        now = to_tz(utc_now(), FARM).strftime("[%Y-%m-%d %H:%M:%S %Z]")
        with open(DEPENDENCY_LOG_FILE, 'a+') as f:
            f.write(f"\n{now} {label}\n")
        # Frontend reload is deferred so the dependency-install thread can
        # finish writing its log before the web server goes down.
        action_func(delay_sec=3, logger=logger)

    now = to_tz(utc_now(), FARM).strftime("[%Y-%m-%d %H:%M:%S %Z]")
    with open(DEPENDENCY_LOG_FILE, 'a+') as f:
        f.write(f"\n{now} #### Dependency install complete.\n\n")
