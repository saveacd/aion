#!/usr/bin/env bash
# AION 数据库备份脚本。建议放进 cron：每天 03:30 执行。
#   30 3 * * * /opt/aion/scripts/backup.sh >> /var/log/aion-backup.log 2>&1
#
# 产物：$BACKUP_DIR/aion-YYYYmmdd-HHMM.dump（pg_dump 自定义格式，需 pg_restore 还原）
# 保留：默认 14 天，可用 KEEP_DAYS 覆盖。
# 支持容器模式（默认 DB_CONTAINER=aion-db-1）与宿主机直连模式（USE_HOST_PG=1 或无容器时自动回退）。
# 恢复：scripts/restore.sh <文件>

set -euo pipefail

BACKUP_DIR="${BACKUP_DIR:-/var/backups/aion}"
KEEP_DAYS="${KEEP_DAYS:-14}"
DB_NAME="${POSTGRES_DB:-aion}"
DB_USER="${POSTGRES_USER:-aion}"
DB_HOST="${POSTGRES_HOST:-127.0.0.1}"
DB_PORT="${POSTGRES_PORT:-5432}"
CONTAINER="${DB_CONTAINER:-aion-db-1}"
USE_HOST_PG="${USE_HOST_PG:-0}"

mkdir -p "$BACKUP_DIR"
STAMP="$(date +%Y%m%d-%H%M%S)"
TARGET="$BACKUP_DIR/aion-$STAMP-$$.dump"
STAGING="$(mktemp "$BACKUP_DIR/.aion-$STAMP.XXXXXX")"
trap 'if [ -e "$STAGING" ]; then unlink "$STAGING"; fi' EXIT

run_mode="docker"
if [ "$USE_HOST_PG" = "1" ]; then
    run_mode="host"
elif ! command -v docker >/dev/null 2>&1 || ! docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
    if command -v pg_dump >/dev/null 2>&1; then
        run_mode="host"
    else
        echo "[$(date -Is)] 找不到容器 $CONTAINER 且宿主机无 pg_dump，备份中止" >&2
        exit 1
    fi
fi

# 自定义格式是二进制，容器备份不能分配伪终端。
if [ "$run_mode" = "docker" ]; then
    docker exec "$CONTAINER" pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc > "$STAGING"
    docker exec -i "$CONTAINER" pg_restore -l < "$STAGING" > /dev/null
else
    PGPASSWORD="${POSTGRES_PASSWORD:-${PGPASSWORD:-}}" pg_dump -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" -Fc > "$STAGING"
    pg_restore -l "$STAGING" > /dev/null
fi
mv "$STAGING" "$TARGET"

SIZE="$(du -h "$TARGET" | cut -f1)"
echo "[$(date -Is)] 备份完成并通过归档目录校验 ($run_mode) $TARGET ($SIZE)"
find "$BACKUP_DIR" -name 'aion-*.dump' -type f -mtime "+$KEEP_DAYS" -print -delete
