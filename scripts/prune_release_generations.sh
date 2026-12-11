#!/usr/bin/env bash
# Apply the release-generation retention policy (ADR-0062) outside a deploy,
# e.g. to clear a backlog that predates it. Deploys run the same policy on
# success; this takes the same deploy flock so it never races one.
#
# Usage: sudo scripts/prune_release_generations.sh prod|dev [--dry-run]
#   PRUNE_RETAIN_GENERATIONS=N  generations to keep (default 2)
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/release_artifact_lib.sh
source "${SCRIPT_DIR}/release_artifact_lib.sh"

ENV="${1:-}"
if [[ "${ENV}" != "prod" && "${ENV}" != "dev" ]] \
    || [[ "$#" -gt 2 ]] || [[ "$#" -eq 2 && "$2" != "--dry-run" ]]; then
    echo "usage: $0 prod|dev [--dry-run]" >&2
    exit 2
fi
RELEASE_PRUNE_DRY_RUN=0
[[ "${2:-}" == "--dry-run" ]] && RELEASE_PRUNE_DRY_RUN=1
RELEASE_RETAIN_GENERATIONS="${PRUNE_RETAIN_GENERATIONS:-2}"
BOT_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
RELEASE_ROOT="${RELEASE_ROOT:-/var/lib/discord-bot-releases/${ENV}}"
DEPLOY_STATE_DIR="${DEPLOY_STATE_DIR:-/var/lib/discord-bot-deploy/${ENV}}"
RELEASE_PUBLISHER="${RELEASE_PUBLISHER:-/usr/local/libexec/discord-bot-release-publisher}"
RELEASE_PUBLISHER_USE_SUDO="${RELEASE_PUBLISHER_USE_SUDO:-1}"
RELEASE_GENERATION_OWNER_UID="${RELEASE_GENERATION_OWNER_UID:-0}"

exec 9>"${DEPLOY_STATE_DIR}/deploy.lock"
if ! flock -n 9; then
    echo "[prune] a deploy or rollback owns the ${ENV} lock; try again later" >&2
    exit 1
fi
if [[ -e "${DEPLOY_STATE_DIR}/activation.json" ]]; then
    echo "[prune] an activation transaction is incomplete; refusing" >&2
    exit 1
fi
protect=()
if [[ -s "${DEPLOY_STATE_DIR}/rollback.pin" ]]; then
    pinned_sha="$(sed -n 's/^target_sha=\([0-9a-f]\{40\}\)$/\1/p' \
        "${DEPLOY_STATE_DIR}/rollback.pin")"
    [[ -n "${pinned_sha}" ]] || {
        echo "[prune] rollback pin is unreadable; refusing" >&2
        exit 1
    }
    protect+=("${pinned_sha}")
fi
validate_release_publisher
prune_release_generations "${protect[@]}"
