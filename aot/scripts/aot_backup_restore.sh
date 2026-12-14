#!/bin/bash

exec 2>&1

if [ "$EUID" -ne 0 ] ; then
    printf "Must be run as root.\n"
    exit 1
fi

if [ ! -e "$1" ]; then
    echo "Directory does not exist"
    exit 1
elif [ ! -d "$1" ]; then
    echo "Input not a directory"
    exit 2
fi

INSTALL_DIRECTORY=$( cd -P /var/aot-root/.. && pwd -P )
echo '1' > "${INSTALL_DIRECTORY}"/AoT/.restore

function error_found {
    echo '2' > "${INSTALL_DIRECTORY}"/AoT/.restore
    printf "\n\n"
    date
    printf "#### ERROR ####\n"
    printf "There was an error detected during the restore. Please review the log at /var/log/aot/aotrestore.log"
    exit 1
}

CURRENT_VERSION=$("${INSTALL_DIRECTORY}"/AoT/env/bin/python "${INSTALL_DIRECTORY}"/AoT/aot/utils/github_release_info.py -c 2>&1)
NOW=$(date +"%Y-%m-%d_%H-%M-%S")
BACKUP_DIR="/var/AoT-backups/AoT-backup-${NOW}-${CURRENT_VERSION}"

printf "\n#### Restore of backup %s initiated %s ####\n" "$1" "$NOW"

printf "#### Stopping Daemon and HTTP server ####\n"
service aot stop
sleep 2
apachectl stop

/bin/bash "${INSTALL_DIRECTORY}"/AoT/aot/scripts/upgrade_commands.sh initialize

/bin/bash "${INSTALL_DIRECTORY}"/AoT/aot/scripts/upgrade_commands.sh update-permissions

printf "\nBacking up current AoT from %s/AoT to %s..." "${INSTALL_DIRECTORY}" "${BACKUP_DIR}"
if ! mv "${INSTALL_DIRECTORY}"/AoT "${BACKUP_DIR}" ; then
    printf "Failed: Error while trying to back up current AoT install from %s/AoT to %s.\n" "${INSTALL_DIRECTORY}" "${BACKUP_DIR}"
    error_found
fi
printf "Done.\n"

printf "\nRestoring AoT from %s to %s/AoT..." "$1" "${INSTALL_DIRECTORY}"
if ! mv "$1" "${INSTALL_DIRECTORY}"/AoT ; then
    printf "Failed: Error while trying to restore AoT backup from %s/AoT to %s.\n" "${INSTALL_DIRECTORY}" "${BACKUP_DIR}"
    error_found
fi
printf "Done.\n"

if [ -d "${BACKUP_DIR}"/env ] ; then
    printf "Moving env directory..."
    if ! mv "${BACKUP_DIR}"/env "${INSTALL_DIRECTORY}"/AoT ; then
        printf "Failed: Error while trying to move env directory.\n"
        error_found
    fi
    printf "Done.\n"
fi

if [ -d "${BACKUP_DIR}"/cameras ] ; then
    printf "Moving cameras directory..."
    if ! mv "${BACKUP_DIR}"/cameras "${INSTALL_DIRECTORY}"/AoT/ ; then
        printf "Failed: Error while trying to move cameras directory.\n"
    fi
    printf "Done.\n"
fi

# Backups hold no 3D site model photos: carry them over (rename, per layer) from
# the install just moved aside. A layer the backup already has wins. remote.json
# comes from the backup; keep the current one only if the backup has none.
OLD_SITE_MODEL="${BACKUP_DIR}/aot/databases/site_model"
NEW_SITE_MODEL="${INSTALL_DIRECTORY}/AoT/aot/databases/site_model"
if [ -d "${OLD_SITE_MODEL}" ] ; then
    printf "Moving 3D site model files..."
    mkdir -p -m 700 "${NEW_SITE_MODEL}" "${NEW_SITE_MODEL}/layers"
    for LAYER in "${OLD_SITE_MODEL}"/layers/* ; do
        [ -e "${LAYER}" ] || continue
        [ -e "${NEW_SITE_MODEL}/layers/${LAYER##*/}" ] && continue
        if ! mv "${LAYER}" "${NEW_SITE_MODEL}/layers/" ; then
            printf "Failed: Error while trying to move %s.\n" "${LAYER}"
        fi
    done
    if [ -f "${OLD_SITE_MODEL}/remote.json" ] && [ ! -e "${NEW_SITE_MODEL}/remote.json" ] ; then
        cp -p "${OLD_SITE_MODEL}/remote.json" "${NEW_SITE_MODEL}/"
    fi
    printf "Done.\n"
fi

sleep 10

if ! "${INSTALL_DIRECTORY}"/AoT/aot/scripts/upgrade_commands.sh initialize ; then
  printf "Failed: Error while running initialization.\n"
  error_found
fi

if ! "${INSTALL_DIRECTORY}"/AoT/aot/scripts/upgrade_commands.sh update-permissions ; then
  printf "Failed: Error while setting permissions.\n"
  error_found
fi

printf "\n\nRunning post-restore script...\n"
if ! "${INSTALL_DIRECTORY}"/AoT/aot/scripts/upgrade_post.sh ; then
  printf "Failed: Error while running post-restore script.\n"
  error_found
fi
printf "Done.\n\n"

date
printf "Restore completed successfully without errors.\n"

echo '0' > "${INSTALL_DIRECTORY}"/AoT/.restore
