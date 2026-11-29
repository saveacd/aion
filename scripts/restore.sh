#!/usr/bin/env bash
# 从 scripts/backup.sh 产出的 dump 文件恢复 AION 数据库。
# 用法：scripts/restore.sh /var/backups/aion/aion-20260101-033000.dump
#
# 这是破坏性操作：会先删除并重建目标库。执行前请确认后端已停止。
# 自动化演练可通过 CONFIRM_RESTORE=RESTORE 传入确认口令，默认仍要求交互输入 RESTORE。

set -euo pipefail

FILE="${1:?用法: restore.sh <dump 文件>}"
DB_NAME="${POSTGRES_DB:-aion}"
DB_USER="${POSTGRES_USER:-aion}"
DB_HOST="${POSTGRES_HOST:-127.0.0.1}"
DB_PORT="${POSTGRES_PORT:-5432}"
CONTAINER="${DB_CONTAINER:-aion-db-1}"
USE_HOST_PG="${USE_HOST_PG:-0}"

[ -f "$FILE" ] || { echo "文件不存在: $FILE" >&2; exit 1; }

if [ "${CONFIRM_RESTORE:-}" = "RESTORE" ]; then
    CONFIRM="RESTORE"
else
    read -r -p "即将覆盖数据库 $DB_NAME，输入 RESTORE 确认: " CONFIRM
fi
[ "$CONFIRM" = "RESTORE" ] || { echo "已取消"; exit 1; }

run_mode="docker"
if [ "$USE_HOST_PG" = "1" ]; then
    run_mode="host"
elif ! command -v docker >/dev/null 2>&1 || ! docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
    if command -v pg_restore >/dev/null 2>&1; then
        run_mode="host"
    else
        echo "找不到容器 $CONTAINER 且宿主机无 pg_restore，恢复中止" >&2
        exit 1
    fi
fi

if [ "$run_mode" = "docker" ]; then
    docker exec -i "$CONTAINER" pg_restore -l < "$FILE" > /dev/null
    docker exec -i "$CONTAINER" psql -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"$DB_NAME\";"
    docker exec -i "$CONTAINER" psql -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"$DB_NAME\" OWNER \"$DB_USER\";"
    docker exec -i "$CONTAINER" pg_restore -U "$DB_USER" -d "$DB_NAME" --no-owner < "$FILE"
else
    export PGPASSWORD="${POSTGRES_PASSWORD:-${PGPASSWORD:-}}"
    pg_restore -l "$FILE" > /dev/null
    psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 -c "DROP DATABASE IF EXISTS \"$DB_NAME\";"
    psql -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE \"$DB_NAME\" OWNER \"$DB_USER\";"
    pg_restore -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$DB_NAME" --no-owner "$FILE"
fi
echo "恢复完成 ($run_mode -> $DB_NAME)。请启动后端并检查 /readyz 与 show-status。"
