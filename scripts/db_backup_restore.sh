#!/usr/bin/env bash
# Safe PostgreSQL backup and restore helper for llm-proxy (Step 4 / DR runbook).
# Usage:
#   ./scripts/db_backup_restore.sh backup  backups/llm_proxy_$(date +%Y%m%d_%H%M%S).sql.gz
#   ./scripts/db_backup_restore.sh restore backups/llm_proxy_20261218.sql.gz

set -euo pipefail

CONTAINER="${LLM_PROXY_DB_CONTAINER:-llm-proxy-db}"
DB_USER="${POSTGRES_USER:-llm_proxy}"
DB_NAME="${POSTGRES_DB:-llm_proxy}"

if [[ $# -ne 2 ]]; then
  echo "Usage: $0 {backup|restore} <file.sql.gz>" >&2
  exit 2
fi

ACTION="$1"
TARGET="$2"

case "$ACTION" in
  backup)
    mkdir -p "$(dirname "$TARGET")"
    echo "Backing up ${DB_NAME} from ${CONTAINER} -> ${TARGET}..."
    docker exec -i "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" --no-owner --clean --if-exists \
      | gzip -9 > "$TARGET"
    echo "Backup complete ($(du -h "$TARGET" | cut -f1))."
    ;;
  restore)
    if [[ ! -f "$TARGET" ]]; then
      echo "Backup file not found: $TARGET" >&2
      exit 1
    fi
    echo "Restoring ${TARGET} into ${CONTAINER}/${DB_NAME}..."
    gunzip -c "$TARGET" | docker exec -i "$CONTAINER" psql -U "$DB_USER" -d "$DB_NAME" -v ON_ERROR_STOP=1
    echo "Restore complete."
    ;;
  *)
    echo "Unknown action: $ACTION (expected backup or restore)" >&2
    exit 2
    ;;
esac
