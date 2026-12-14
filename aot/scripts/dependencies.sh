#!/bin/bash
#
#  dependencies.sh - Commands to install dependencies
#

exec 2>&1

if [ "$EUID" -ne 0 ] ; then
  printf "Must be run as root.\n"
  exit 1
fi

INSTALL_DIRECTORY=$( cd "$( dirname "${BASH_SOURCE[0]}" )/../../" && pwd -P )
INSTALL_CMD="/bin/bash ${INSTALL_DIRECTORY}/aot/scripts/upgrade_commands.sh"
cd "${INSTALL_DIRECTORY}" || return

printf "\n#### Installing/updating %s (%s)\n" "${2}" "${1}"

case "${1}" in
    'apt')
        apt-get install -y "${2}"
    ;;
    'pip-pypi')
        if [ "${DOCKER_CONTAINER}" = "TRUE" ] && [ -n "${AOT_LOCAL_DIR}" ]; then
            # Docker: there is no ${INSTALL_DIRECTORY}/env -- the app runs the
            # image's python. Install for that python into a --user base on the
            # shared aot_data volume (aot/config adds it to sys.path), so the
            # app, daemon and MCP containers all see it and it survives an image
            # upgrade. --user keeps packages the image already has.
            PYTHONUSERBASE="${AOT_LOCAL_DIR}/python" python3 -m pip install --user --upgrade "${2}"
            exit $?
        fi
        if [ ! -e "${INSTALL_DIRECTORY}"/env/bin/python3 ]; then
            printf "\n## Error: Virtualenv doesn't exist. Creating...\n"
            /bin/bash "${INSTALL_DIRECTORY}"/aot/scripts/upgrade_commands.sh setup-virtualenv
        fi
        "${INSTALL_DIRECTORY}"/env/bin/python -m pip install --upgrade "${2}"
    ;;
    'internal')
        case "${2}" in
            'pigpio')
                ${INSTALL_CMD} install-pigpiod
            ;;
            'bcm2835')
                ${INSTALL_CMD} install-bcm2835
            ;;
            *)
                printf "\nUnrecognized internal dependency: %s" "${2}"
            ;;
        esac
        ;;
    *)
        printf "\nUnrecognized dependency: %s" "${1}"
    ;;
esac
