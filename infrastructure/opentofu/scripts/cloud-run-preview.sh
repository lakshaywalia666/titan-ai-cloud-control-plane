#!/usr/bin/env bash
set -euo pipefail

action=${1:?usage: cloud-run-preview.sh check|deploy|verify|delete}
[[ ${TITAN_PREVIEW_CONFIRMATION:-} == DEPLOY_AND_DELETE_PREVIEW ]]
[[ ${GCP_PROJECT_ID:-} =~ ^[a-z][a-z0-9-]{4,28}[a-z0-9]$ ]]
[[ ${GCP_REGION:-} =~ ^[a-z]+-[a-z]+[0-9]+$ ]]
[[ ${GITHUB_RUN_ID:-} =~ ^[0-9]{1,20}$ && ${GITHUB_RUN_ATTEMPT:-} =~ ^[0-9]{1,5}$ ]]
[[ ${TITAN_PREVIEW_IMAGE_PREFIX:-} =~ ^ghcr\.io/[a-z0-9][a-z0-9._-]*/$ ]]
[[ ${TITAN_PREVIEW_IMAGE:-} =~ ^ghcr\.io/[a-z0-9._/-]+@sha256:[a-f0-9]{64}$ ]]
[[ $TITAN_PREVIEW_IMAGE == "$TITAN_PREVIEW_IMAGE_PREFIX"* ]]
[[ ${TITAN_PREVIEW_PORT:-} =~ ^[1-9][0-9]{0,4}$ && $TITAN_PREVIEW_PORT -le 65535 ]]
[[ ${TITAN_PREVIEW_HEALTH_PATH:-} =~ ^/[a-zA-Z0-9_./-]{0,127}$ && $TITAN_PREVIEW_HEALTH_PATH != //* ]]
[[ ${GCP_PREVIEW_RUNTIME_ACCOUNT:-} =~ ^[a-z][a-z0-9-]+@[a-z][a-z0-9-]+\.iam\.gserviceaccount\.com$ ]]

service="titan-preview-${GITHUB_RUN_ID}-${GITHUB_RUN_ATTEMPT}"
run=(gcloud --quiet --project "$GCP_PROJECT_ID" run)
region=(--region "$GCP_REGION")

find_service() {
  "${run[@]}" services list "${region[@]}" --filter="metadata.name=$service" --format='value(metadata.name)'
}

case "$action" in
  check)
    existing=$(find_service)
    [[ -z $existing ]] || { echo "Preview name is already in use: $service" >&2; exit 1; }
    ;;
  deploy)
    "${run[@]}" deploy "$service" "${region[@]}" --image "$TITAN_PREVIEW_IMAGE" \
      --port "$TITAN_PREVIEW_PORT" --no-allow-unauthenticated --service-account "$GCP_PREVIEW_RUNTIME_ACCOUNT" \
      --min-instances 0 --max-instances 1 --cpu 1 --memory 512Mi --timeout 30s --no-cpu-boost \
      --labels "managed-by=titan-preview,github-run=${GITHUB_RUN_ID}"
    url=$("${run[@]}" services describe "$service" "${region[@]}" --format='value(status.url)')
    [[ $url =~ ^https://[a-z0-9.-]+\.run\.app$ ]]
    printf 'url=%s\n' "$url" >> "${GITHUB_OUTPUT:?missing GitHub output file}"
    ;;
  verify)
    [[ ${TITAN_PREVIEW_URL:-} =~ ^https://[a-z0-9.-]+\.run\.app$ ]]
    [[ ${TITAN_PREVIEW_ID_TOKEN:-} =~ ^[A-Za-z0-9_.-]+$ ]]
    status=$(printf 'header = "Authorization: Bearer %s"\n' "$TITAN_PREVIEW_ID_TOKEN" |
      curl --config - --fail --silent --show-error --retry 4 --retry-all-errors --max-time 15 \
        --output /dev/null --write-out '%{http_code}' -- "$TITAN_PREVIEW_URL$TITAN_PREVIEW_HEALTH_PATH")
    [[ $status =~ ^2[0-9]{2}$ ]]
    echo "Cloud Run preview returned a successful HTTP response."
    ;;
  delete)
    existing=$(find_service)
    if [[ $existing == "$service" ]]; then
      owner=$("${run[@]}" services describe "$service" "${region[@]}" --format='value(metadata.labels.managed-by)')
      [[ $owner == titan-preview ]]
      "${run[@]}" services delete "$service" "${region[@]}"
    fi
    existing=$(find_service)
    [[ -z $existing ]]
    echo "Verified removal of $service."
    ;;
  *) echo "Unknown preview action" >&2; exit 2 ;;
esac
