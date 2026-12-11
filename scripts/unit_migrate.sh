#!/usr/bin/env bash
# unit_migrate.sh — install / roll back / retire the repo-managed units of
# ADR-0065 one at a time (deploy/RUNBOOK.md "Shared services on the release
# generation"). Run as root. It never restarts anything: the runbook restarts
# and health-checks each service after `install`.
#
#   unit_migrate.sh install  UNIT...   back up the installed unit and every
#                                      drop-in (*.pre-130.bak), then install
#                                      the repo unit and its repo drop-in
#   unit_migrate.sh rollback UNIT...   remove what install added and put the
#                                      backups back (a unit that did not exist
#                                      before is disabled and removed)
#   unit_migrate.sh retire   UNIT...   disable --now, then move the unit and
#                                      its drop-ins to *.pre-130.bak
#   unit_migrate.sh restore  UNIT...   undo retire (does not re-enable)
#
# The repo units come from the deployed release by default, so what gets
# installed is exactly what unit_drift_check.py compares against.
# Backups keep a .bak suffix: systemd ignores them, and the end-state check
# `grep -rl /home/ubuntu/discord-bot/ /etc/systemd/system` may list only
# .bak files.
set -euo pipefail

UNIT_DIR="${UNIT_MIGRATE_UNIT_DIR:-/etc/systemd/system}"
SRC_DIR="${UNIT_MIGRATE_SRC_DIR:-/var/lib/discord-bot-releases/prod/current/src/infra/systemd}"
SYSTEMCTL="${UNIT_MIGRATE_SYSTEMCTL:-systemctl}"
OWNER="${UNIT_MIGRATE_OWNER:-root:root}"
TAG=".pre-130.bak"

log() { echo "[unit-migrate] $*"; }
die() { echo "[unit-migrate] ERROR: $*" >&2; exit 1; }

valid_unit() {
    [[ "$1" =~ ^[A-Za-z0-9@_.-]+\.(service|timer)$ ]] || die "not a unit name: $1"
}

install_file() {
    local src="$1" dest="$2"
    install -m 0644 "${src}" "${dest}"
    chown "${OWNER}" "${dest}" 2>/dev/null || true
}

backup() {
    local path="$1"
    if [[ -e "${path}${TAG}" ]]; then
        log "keep existing backup ${path}${TAG}"
        rm -f -- "${path}"
    else
        mv -- "${path}" "${path}${TAG}"
        log "backed up ${path} -> ${path}${TAG}"
    fi
}

do_install() {
    local unit="$1" conf
    [[ -f "${SRC_DIR}/${unit}" ]] || die "${SRC_DIR}/${unit} not found (is the release new enough?)"
    if [[ -e "${UNIT_DIR}/${unit}.new-130" ]]; then
        :  # installed by an earlier run; nothing older to keep
    elif [[ -f "${UNIT_DIR}/${unit}" ]]; then
        if [[ ! -e "${UNIT_DIR}/${unit}${TAG}" ]]; then
            cp -p -- "${UNIT_DIR}/${unit}" "${UNIT_DIR}/${unit}${TAG}"
            log "backed up ${unit} -> ${unit}${TAG}"
        fi
    else
        touch "${UNIT_DIR}/${unit}.new-130"
    fi
    if [[ -d "${UNIT_DIR}/${unit}.d" ]]; then
        for conf in "${UNIT_DIR}/${unit}.d"/*.conf; do
            [[ -e "${conf}" ]] || continue
            # A repo drop-in from an earlier install is not an old drop-in.
            if cmp -s -- "${conf}" "${SRC_DIR}/${unit}.d/$(basename "${conf}")"; then
                continue
            fi
            backup "${conf}"
        done
    fi
    install_file "${SRC_DIR}/${unit}" "${UNIT_DIR}/${unit}"
    if [[ -d "${SRC_DIR}/${unit}.d" ]]; then
        install -d -m 0755 "${UNIT_DIR}/${unit}.d"
        for conf in "${SRC_DIR}/${unit}.d"/*.conf; do
            [[ -e "${conf}" ]] || continue
            install_file "${conf}" "${UNIT_DIR}/${unit}.d/$(basename "${conf}")"
        done
    fi
    log "installed ${unit}"
}

do_rollback() {
    local unit="$1" conf
    if [[ -d "${SRC_DIR}/${unit}.d" ]]; then
        for conf in "${SRC_DIR}/${unit}.d"/*.conf; do
            [[ -e "${conf}" ]] || continue
            rm -f -- "${UNIT_DIR}/${unit}.d/$(basename "${conf}")"
        done
    fi
    if [[ -d "${UNIT_DIR}/${unit}.d" ]]; then
        for conf in "${UNIT_DIR}/${unit}.d"/*.conf"${TAG}"; do
            [[ -e "${conf}" ]] || continue
            mv -- "${conf}" "${conf%"${TAG}"}"
        done
        rmdir --ignore-fail-on-non-empty "${UNIT_DIR}/${unit}.d"
    fi
    if [[ -e "${UNIT_DIR}/${unit}${TAG}" ]]; then
        mv -- "${UNIT_DIR}/${unit}${TAG}" "${UNIT_DIR}/${unit}"
        log "restored ${unit} from backup"
    elif [[ -e "${UNIT_DIR}/${unit}.new-130" ]]; then
        "${SYSTEMCTL}" disable --now "${unit}" || true
        rm -f -- "${UNIT_DIR}/${unit}"
        log "removed ${unit} (it did not exist before the migration)"
    else
        die "no backup for ${unit}; refusing to guess"
    fi
    rm -f -- "${UNIT_DIR}/${unit}.new-130"
}

do_retire() {
    local unit="$1" conf
    [[ -e "${UNIT_DIR}/${unit}" ]] || { log "${unit} is not installed"; return 0; }
    "${SYSTEMCTL}" disable --now "${unit}" || true
    backup "${UNIT_DIR}/${unit}"
    if [[ -d "${UNIT_DIR}/${unit}.d" ]]; then
        for conf in "${UNIT_DIR}/${unit}.d"/*.conf; do
            [[ -e "${conf}" ]] || continue
            backup "${conf}"
        done
    fi
    log "retired ${unit}"
}

do_restore() {
    local unit="$1" conf
    [[ -e "${UNIT_DIR}/${unit}${TAG}" ]] || die "no backup for ${unit}"
    mv -- "${UNIT_DIR}/${unit}${TAG}" "${UNIT_DIR}/${unit}"
    if [[ -d "${UNIT_DIR}/${unit}.d" ]]; then
        for conf in "${UNIT_DIR}/${unit}.d"/*.conf"${TAG}"; do
            [[ -e "${conf}" ]] || continue
            mv -- "${conf}" "${conf%"${TAG}"}"
        done
    fi
    log "restored ${unit} (not enabled; enable it by hand if needed)"
}

main() {
    local action="${1:-}" unit
    shift || true
    [[ $# -gt 0 ]] || die "usage: $0 install|rollback|retire|restore UNIT..."
    for unit in "$@"; do valid_unit "${unit}"; done
    for unit in "$@"; do
        case "${action}" in
            install) do_install "${unit}" ;;
            rollback) do_rollback "${unit}" ;;
            retire) do_retire "${unit}" ;;
            restore) do_restore "${unit}" ;;
            *) die "unknown action: ${action}" ;;
        esac
    done
    "${SYSTEMCTL}" daemon-reload
    log "daemon-reload done"
}

main "$@"
