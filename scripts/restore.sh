#!/usr/bin/env bash
# 从 scripts/backup.sh 产出的 dump 文件安全恢复 AION 数据库。
# 用法：RESTORE_MODE=docker|host scripts/restore.sh /var/backups/aion/aion-20260101-033000.dump
#
# 安全恢复流程（A04）：
# 1. 必须显式指定恢复模式（docker 或 host），禁止容器不可用时静默回退宿主机。
# 2. 先恢复到独立临时库（*_restore_staging_*）并用 --exit-on-error 完整校验表与 alembic_version。
# 3. 仅在临时库完整恢复并核验通过后，才原子切换目标库；任何前置失败均自动清理临时库，原库毫发无损。

set -euo pipefail

FILE="${1:?用法: restore.sh <dump 文件>}"
DB_NAME="${POSTGRES_DB:-aion}"
DB_USER="${POSTGRES_USER:-aion}"
DB_HOST="${POSTGRES_HOST:-127.0.0.1}"
DB_PORT="${POSTGRES_PORT:-5432}"
CONTAINER="${DB_CONTAINER:-aion-db-1}"
KEEP_PRE_RESTORE_DB="${KEEP_PRE_RESTORE_DB:-1}"
EXPECTED_REVISION="${AION_RESTORE_EXPECTED_REVISION:-}"

# 显式模式选择：兼容 USE_HOST_PG=1，但绝不静默降级
if [ -n "${RESTORE_MODE:-}" ]; then
    RUN_MODE="$RESTORE_MODE"
elif [ "${USE_HOST_PG:-0}" = "1" ]; then
    RUN_MODE="host"
else
    RUN_MODE="docker"
fi

case "$RUN_MODE" in
    docker|host) ;;
    *) echo "无效的 RESTORE_MODE: $RUN_MODE（仅支持 docker 或 host）" >&2; exit 1 ;;
esac

[ -f "$FILE" ] || { echo "文件不存在: $FILE" >&2; exit 1; }
[ -s "$FILE" ] || { echo "备份文件为空: $FILE" >&2; exit 1; }
if [[ ! "$DB_NAME" =~ ^[a-zA-Z_][a-zA-Z_0-9]*$ || ! "$DB_USER" =~ ^[a-zA-Z_][a-zA-Z_0-9]*$ ]]; then
    echo "数据库和用户标识仅支持字母、数字或下划线，且不能以数字开头。" >&2
    exit 1
fi

if [ "${CONFIRM_RESTORE:-}" = "RESTORE" ]; then
    CONFIRM="RESTORE"
else
    read -r -p "即将恢复数据库 $DB_NAME (模式=$RUN_MODE)，输入 RESTORE 确认: " CONFIRM
fi
[ "$CONFIRM" = "RESTORE" ] || { echo "已取消"; exit 1; }

if [ "$RUN_MODE" = "docker" ]; then
    if ! command -v docker >/dev/null 2>&1 || ! docker ps --format '{{.Names}}' 2>/dev/null | grep -qx "$CONTAINER"; then
        echo "错误: 容器 $CONTAINER 不可用。已禁止自动回退到宿主机，如需宿主机恢复请显式设置 RESTORE_MODE=host。" >&2
        exit 1
    fi
else
    if ! command -v pg_restore >/dev/null 2>&1 || ! command -v psql >/dev/null 2>&1; then
        echo "错误: 宿主机缺少 pg_restore 或 psql，恢复中止。" >&2
        exit 1
    fi
    export PGPASSWORD="${POSTGRES_PASSWORD:-${PGPASSWORD:-}}"
fi

STAGING_DB="${DB_NAME}_restore_staging_$$"
BACKUP_OLD_DB="${DB_NAME}_pre_restore_$$"
STAGING_CREATED=0
if [ "${#STAGING_DB}" -gt 63 ]; then
    echo "目标数据库名过长，无法创建安全的演练库名称。" >&2
    exit 1
fi

run_psql() {
    local target_db="$1"
    local sql="$2"
    if [ "$RUN_MODE" = "docker" ]; then
        docker exec -i "$CONTAINER" psql -X -U "$DB_USER" -d "$target_db" -v ON_ERROR_STOP=1 -tAc "$sql"
    else
        psql -X -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$target_db" -v ON_ERROR_STOP=1 -tAc "$sql"
    fi
}

cleanup() {
    local rc=$?
    if [ "$rc" -ne 0 ] && [ "$STAGING_CREATED" -eq 1 ]; then
        echo "恢复失败，正在清理临时库 $STAGING_DB（原库 $DB_NAME 保持完整未改动）..." >&2
        run_psql postgres "DROP DATABASE IF EXISTS \"$STAGING_DB\";" >/dev/null 2>&1 || true
    fi
    exit "$rc"
}
trap cleanup EXIT

# 1. 基础归档清单预检
if [ "$RUN_MODE" = "docker" ]; then
    docker exec -i "$CONTAINER" pg_restore -l < "$FILE" > /dev/null
else
    pg_restore -l "$FILE" > /dev/null
fi

# 2. 创建独立临时库并完整恢复（遇到任意错误立即失败，绝不触碰原库）
run_psql postgres "CREATE DATABASE \"$STAGING_DB\" OWNER \"$DB_USER\";" > /dev/null
STAGING_CREATED=1

if [ "$RUN_MODE" = "docker" ]; then
    docker exec -i "$CONTAINER" pg_restore -U "$DB_USER" -d "$STAGING_DB" --no-owner --exit-on-error < "$FILE"
else
    pg_restore -h "$DB_HOST" -p "$DB_PORT" -U "$DB_USER" -d "$STAGING_DB" --no-owner --exit-on-error "$FILE"
fi

# 3. 核验临时库结构与 Alembic 版本完整性
TABLE_COUNT="$(run_psql "$STAGING_DB" "SELECT count(*) FROM information_schema.tables WHERE table_schema = 'public';")"
if [ -z "$TABLE_COUNT" ] || [ "$TABLE_COUNT" -lt 1 ]; then
    echo "错误: 临时库 $STAGING_DB 未恢复出任何业务表，中止切换。" >&2
    exit 1
fi

SCHEMA_OK="$(run_psql "$STAGING_DB" "SELECT to_regclass('public.alembic_version') IS NOT NULL AND to_regclass('public.users') IS NOT NULL AND to_regclass('public.orders') IS NOT NULL AND to_regclass('public.trade_intents') IS NOT NULL;")"
if [ "$SCHEMA_OK" != "t" ]; then
    echo "错误: 临时库缺少 AION 必要的业务表或迁移记录，切换中止。" >&2
    exit 1
fi
ALEMBIC_REV="$(run_psql "$STAGING_DB" "SELECT version_num FROM public.alembic_version;")"
if [[ ! "$ALEMBIC_REV" =~ ^[a-zA-Z0-9_]+$ ]] || { [ -n "$EXPECTED_REVISION" ] && [ "$ALEMBIC_REV" != "$EXPECTED_REVISION" ]; }; then
    echo "错误: 临时库 Alembic 迁移记录无效或与预期不符，切换中止。" >&2
    exit 1
fi

# 一次事务内切换两个名字。连接未排空时 PostgreSQL 会回滚切换。
TARGET_EXISTS="$(run_psql postgres "SELECT 1 FROM pg_database WHERE datname = '$DB_NAME';")"
if [ "$TARGET_EXISTS" = "1" ]; then
    run_psql postgres "BEGIN; ALTER DATABASE \"$DB_NAME\" RENAME TO \"$BACKUP_OLD_DB\"; ALTER DATABASE \"$STAGING_DB\" RENAME TO \"$DB_NAME\"; COMMIT;" > /dev/null
else
    run_psql postgres "ALTER DATABASE \"$STAGING_DB\" RENAME TO \"$DB_NAME\";" > /dev/null
fi
STAGING_CREATED=0

if [ "$TARGET_EXISTS" = "1" ] && [ "$KEEP_PRE_RESTORE_DB" != "1" ]; then
    run_psql postgres "DROP DATABASE IF EXISTS \"$BACKUP_OLD_DB\";" > /dev/null || true
fi

if [ "$TARGET_EXISTS" = "1" ] && [ "$KEEP_PRE_RESTORE_DB" = "1" ]; then
    echo "旧库保留为 $BACKUP_OLD_DB，可在验收完成后归档。"
fi
echo "恢复完成 ($RUN_MODE -> $DB_NAME, 迁移=$ALEMBIC_REV, 表数量=$TABLE_COUNT)。请启动后端并检查 /readyz 与 show-status。"
