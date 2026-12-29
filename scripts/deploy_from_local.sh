#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CALLER_DIR="$PWD"
cd "$ROOT"

method=""
update_args=(--no-pull)
include_vectordb=false
patch_file=""
while [[ "$#" -gt 0 ]]; do
  case "$1" in
    --local|--git|--rsync) method="${1#--}" ;;
    --sync-portfolio|--ingest|--migrate-files) update_args+=("$1") ;;
    --include-vectordb) include_vectordb=true ;;
    --patch)
      if [[ "$#" -lt 2 || "$2" == --* ]]; then
        echo "Pass a patch file after --patch." >&2
        exit 1
      fi
      method=patch
      patch_file="$2"
      [[ "$patch_file" == /* ]] || patch_file="$CALLER_DIR/$patch_file"
      shift
      ;;
    -h|--help)
      echo "Usage: $0 [--local | --git | --rsync | --patch FILE]"
      echo "Default: local Docker. Configure deploy.env for a remote target."
      echo "Options: --sync-portfolio --ingest --migrate-files --include-vectordb (rsync only)"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 1 ;;
  esac
  shift
done

if [[ "$method" != local && -f deploy.env ]]; then
  source ./deploy.env
fi
method="${method:-${DEPLOY_METHOD:-}}"
if [[ -z "$method" ]]; then
  method=local
  if [[ -n "${SSH_HOST:-}${GCP_INSTANCE:-}${GCP_ZONE:-}${GCP_PROJECT:-}" ]]; then
    method=rsync
  fi
fi

case "$method" in
  local)
    update_args[0]=--local
    exec bash scripts/update_cloud_docker.sh "${update_args[@]}"
    ;;
  patch)
    if [[ ! -s "$patch_file" ]]; then
      echo "Provide a nonempty patch with --patch FILE." >&2
      exit 1
    fi
    ;;
  git|rsync) ;;
  *) echo "Unknown deploy method: $method" >&2; exit 1 ;;
esac

if [[ -n "${SSH_HOST:-}" ]]; then
  target="$SSH_HOST"
  remote_shell=ssh
else
  if ! command -v gcloud >/dev/null ||
    [[ -z "${GCP_INSTANCE:-}" || -z "${GCP_ZONE:-}" || -z "${GCP_PROJECT:-}" ]]; then
    echo "Set SSH_HOST in deploy.env, or install gcloud and set GCP_INSTANCE, GCP_ZONE and GCP_PROJECT." >&2
    exit 1
  fi
  target="${GCP_SSH_USER:+${GCP_SSH_USER}@}${GCP_INSTANCE}"
  printf -v remote_shell 'gcloud compute ssh --zone=%q --project=%q' "$GCP_ZONE" "$GCP_PROJECT"
fi

remote_exec() {
  if [[ -n "${SSH_HOST:-}" ]]; then
    ssh -T -o BatchMode=yes "$target" "bash -lc $(printf '%q' "$1")"
  else
    gcloud compute ssh "$target" --zone="$GCP_ZONE" --project="$GCP_PROJECT" --command="$1"
  fi
}

echo "Deploy method: $method"
app_dir="${REMOTE_APP_FULL_PATH:-}"
if [[ -z "$app_dir" ]]; then
  relative_dir="${REMOTE_APP_DIR:-dividend-healthcheck}"
  relative_dir="${relative_dir#\~/}"
  relative_dir="${relative_dir#/}"
  if ! app_dir=$(remote_exec "
    for dir in \"\$HOME\"/$(printf '%q' "$relative_dir") \"\$HOME/dividend-healthcheck\" /home/blidiselalin/dividend-healthcheck; do
      if [[ -f \"\$dir/docker-compose.yml\" ]]; then
        printf '%s\n' \"\$dir\"
        exit 0
      fi
    done
    exit 1
  ") || [[ -z "$app_dir" ]]; then
    echo "Could not locate the VM checkout. Check SSH access and REMOTE_APP_FULL_PATH in deploy.env." >&2
    exit 1
  fi
fi

printf -v remote_cd 'cd %q' "$app_dir"
printf -v update_flags ' %q' "${update_args[@]}"
update="bash scripts/update_cloud_docker.sh${update_flags}"

case "$method" in
  git)
    remote_exec "$remote_cd && git pull --ff-only origin main && $update"
    ;;
  rsync)
    if [[ "$app_dir" == / ]]; then
      echo "Set REMOTE_APP_FULL_PATH to the project checkout before using rsync." >&2
      exit 1
    fi
    excludes=(.venv/ venv/ venv3.12/ __pycache__/ .git .cursor/ data/downloads/
      data/portfolio.db 'data/*.db' .env deploy.env '/.streamlit/secrets*.toml' reports/ .DS_Store)
    [[ "$include_vectordb" == true ]] || excludes+=(data/vectordb/)
    rsync_args=()
    for path in "${excludes[@]}"; do
      rsync_args+=(--exclude "$path")
    done
    rsync -avz --delete "${rsync_args[@]}" -e "$remote_shell" "$ROOT/" "$target:$app_dir/"
    remote_exec "$remote_cd && $update"
    ;;
  patch)
    remote_exec "set -euo pipefail
      $remote_cd
      patch_file=\$(mktemp)
      trap 'rm -- \"\$patch_file\"' EXIT
      cat > \"\$patch_file\"
      if git apply --check -- \"\$patch_file\" 2>/dev/null; then
        git apply -- \"\$patch_file\"
      elif git apply --reverse --check -- \"\$patch_file\" 2>/dev/null; then
        echo '>>> Source patch already applied'
      else
        git apply --check -- \"\$patch_file\"
        exit 1
      fi
      $update" < "$patch_file"
    ;;
esac

echo "Deploy finished."
