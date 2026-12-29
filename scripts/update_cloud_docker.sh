#!/usr/bin/env bash
# Update either Docker stack with a checked PostgreSQL backup.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"

SYNC_PORTFOLIO=false
RUN_INGEST=false
MIGRATE_FILES=false
SKIP_PULL=false
LOCAL=false
for arg in "$@"; do
  case "$arg" in
    --sync-portfolio) SYNC_PORTFOLIO=true ;;
    --ingest) RUN_INGEST=true ;;
    --migrate-files) MIGRATE_FILES=true ;;
    --no-pull) SKIP_PULL=true ;;
    --local) LOCAL=true; SKIP_PULL=true ;;
    -h|--help)
      echo "Usage: $0 [--local | --no-pull] [--sync-portfolio] [--ingest] [--migrate-files]"
      exit 0
      ;;
    *)
      echo "Unknown option: $arg" >&2
      exit 1
      ;;
  esac
done

if [[ "$LOCAL" == true ]]; then
  endpoint=$(docker context inspect --format '{{.Endpoints.docker.Host}}')
  case "$endpoint" in
    unix://*|npipe://*|tcp://localhost:*|tcp://127.0.0.1:*|tcp://\[::1\]:*) ;;
    *) echo "Select a local Docker context before running --local." >&2; exit 1 ;;
  esac
  if ! docker info >/dev/null 2>&1; then
    case "$(docker context show)" in
      desktop-linux|desktop-windows) docker desktop start --timeout 60 ;;
      *) echo "Start Docker, then run this command again." >&2; exit 1 ;;
    esac
  fi
  if [[ ! -f .env && ! -f .streamlit/secrets.toml && -z "${POSTGRES_PASSWORD:-}" ]]; then
    export DIVIDENDSCOPE_AUTH_DISABLE="${DIVIDENDSCOPE_AUTH_DISABLE:-1}"
  fi
  APP_URL="${DIVIDENDSCOPE_PUBLIC_URL:-http://localhost:8501}"
else
  APP_URL="${DIVIDENDSCOPE_PUBLIC_URL:-https://pulse-dividend.duckdns.org}"
fi

backup_postgres() {
  local backup_dir="$HOME/dividendscope-backups"
  local partial filename backup
  mkdir -p -m 700 "$backup_dir"
  partial=$(mktemp "$backup_dir/.pre-update-$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")
  filename="${partial##*/}"
  backup="$backup_dir/${filename#.}.dump"

  echo ">>> Back up PostgreSQL"
  if docker compose exec -T postgres sh -ec '
    PGPASSWORD="$POSTGRES_PASSWORD" pg_dump -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc
  ' </dev/null > "$partial" &&
    docker compose exec -T postgres pg_restore --list < "$partial" >/dev/null; then
    mv -- "$partial" "$backup"
    printf 'Saved PostgreSQL backup to %s\n' "$backup"
  else
    rm -- "$partial"
    echo "PostgreSQL backup failed. The app update stopped." >&2
    return 1
  fi
}

verify_migrations() {
  local installed_versions file version
  installed_versions=$(docker compose exec -T postgres sh -ec '
    PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -XAt -v ON_ERROR_STOP=1 \
      -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "SELECT version FROM schema_migrations"
  ' </dev/null)
  for file in migrations/*.sql; do
    version="${file##*/}"
    version="${version%.sql}"
    if ! grep -Fxq -- "$version" <<< "$installed_versions"; then
      echo "Missing PostgreSQL migration $version" >&2
      return 1
    fi
  done
  echo ">>> Verified PostgreSQL migrations through $version"
}

show_failure() {
  local status=$?
  echo "DividendScope update failed. Recent service status and logs follow." >&2
  docker compose ps >&2 || true
  docker compose logs --tail=60 postgres dividendscope >&2 || true
  exit "$status"
}

if [[ "$SKIP_PULL" != true ]]; then
  echo ">>> Git pull"
  git pull --ff-only origin main
  exec bash "$ROOT/scripts/update_cloud_docker.sh" --no-pull "$@"
fi
docker compose config --quiet
trap show_failure ERR

echo ">>> Build the app image"
docker compose build --pull dividendscope
echo ">>> Wait for PostgreSQL"
docker compose up -d --no-recreate --wait --wait-timeout 120 postgres
backup_postgres

echo ">>> Start the app and wait for migrations and health checks"
docker compose up -d --no-deps --wait --wait-timeout 240 dividendscope
verify_migrations
curl -fsS --max-time 10 http://127.0.0.1:8501/_stcore/health >/dev/null

app_exec() { docker compose exec -T dividendscope "$@"; }
ingest() { app_exec python ingest_data.py "$@"; }

if [[ -d data/vectordb && -n "$(ls -A data/vectordb)" ]]; then
  app_exec mkdir -p /data/vectordb
  docker cp data/vectordb/. dividendscope:/data/vectordb/
  if [[ "$MIGRATE_FILES" != true ]]; then
    app_exec python scripts/auto_import_market_library.py || true
  fi
fi

if [[ "$MIGRATE_FILES" == true ]]; then
  app_exec python scripts/migrate_to_cloud_sql.py --data-dir /data --force-market
  ingest --sync-history-tables --sync-history-limit 500
fi

docker compose ps

if [[ "$RUN_INGEST" == true ]]; then
  ingest --ensure-sp500
  ingest --enrich-existing
  ingest --backfill-history --backfill-limit 120
  ingest --sync-history-tables --sync-history-limit 500
fi

if [[ "$SYNC_PORTFOLIO" == true ]]; then
  ingest --sync-portfolio
fi

echo "DividendScope is ready at $APP_URL"
