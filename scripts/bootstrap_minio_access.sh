#!/usr/bin/env bash
set -euo pipefail

required=(
  MINIO_ROOT_USER MINIO_ROOT_PASSWORD OBJECT_STORE_BUCKET
  MINIO_API_ACCESS_KEY OBJECT_STORE_API_SECRET_KEY
  MINIO_MAINTENANCE_ACCESS_KEY OBJECT_STORE_MAINTENANCE_SECRET_KEY
)
for name in "${required[@]}"; do
  if [[ -z "${!name:-}" ]]; then
    echo "missing required environment variable: ${name}" >&2
    exit 1
  fi
done

if [[ ! "$OBJECT_STORE_BUCKET" =~ ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$ ]]; then
  echo "OBJECT_STORE_BUCKET is not a valid S3 bucket name" >&2
  exit 1
fi

if [[ "${APP_ENV:-development}" != "development" ]]; then
  for name in MINIO_ROOT_PASSWORD OBJECT_STORE_API_SECRET_KEY OBJECT_STORE_MAINTENANCE_SECRET_KEY; do
    if [[ "${!name}" == contextual-dev-* || "${!name}" == miniosecret ]]; then
      echo "${name} uses a development-only credential outside development" >&2
      exit 1
    fi
  done
fi

mc alias set contextual http://minio:9000 "$MINIO_ROOT_USER" "$MINIO_ROOT_PASSWORD" >/dev/null
mc mb --ignore-existing "contextual/${OBJECT_STORE_BUCKET}" >/dev/null

install_policy() {
  local name="$1"
  local file="$2"
  local user="$3"
  local secret="$4"
  local rendered
  local policy_json
  rendered="$(mktemp)"
  policy_json="$(<"$file")"
  printf '%s\n' "${policy_json//__BUCKET__/${OBJECT_STORE_BUCKET}}" >"$rendered"
  mc admin policy create contextual "$name" "$rendered" >/dev/null
  rm -f "$rendered"
  mc admin user add contextual "$user" "$secret" >/dev/null
  mc admin policy attach contextual "$name" --user "$user" >/dev/null
}

install_policy contextual-api-read /bootstrap/minio/api-read.json "$MINIO_API_ACCESS_KEY" "$OBJECT_STORE_API_SECRET_KEY"
install_policy contextual-worker-write /bootstrap/minio/worker-write.json "$MINIO_MAINTENANCE_ACCESS_KEY" "$OBJECT_STORE_MAINTENANCE_SECRET_KEY"

# Retire the pre-wave-6 grants: the worker's delete policy and the unused ingestion account.
mc admin policy detach contextual contextual-maintenance-delete --user "$MINIO_MAINTENANCE_ACCESS_KEY" >/dev/null 2>&1 || true
mc admin policy rm contextual contextual-maintenance-delete >/dev/null 2>&1 || true
mc admin user remove contextual "${MINIO_RETIRED_INGESTION_ACCESS_KEY:-contextual-ingestion}" >/dev/null 2>&1 || true
mc admin policy rm contextual contextual-ingestion-write >/dev/null 2>&1 || true

echo "minio_access_bootstrap_complete"
