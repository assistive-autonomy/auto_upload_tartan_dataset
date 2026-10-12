#!/usr/bin/env bash
set -Eeuo pipefail

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: ./run_all.sh [--check] [--dataset NAME] [--output-root PATH]

Process every MCAP in bags_lists.txt through FAST_LIO and sensor association,
then immediately upload the associated bag to Segments.ai as raw_data.

  --check              Validate configuration, inputs, permissions, and images only
  --dataset NAME       Segments.ai dataset; _raw_data is added exactly once
  --output-root PATH   Batch output directory strictly below /mnt/data

Dataset and output directory are prompted when omitted. Images are never built,
rebuilt, pulled, or downloaded.
EOF
}

CHECK_ONLY=false
DATASET_INPUT=""
OUTPUT_INPUT=""
while (( $# > 0 )); do
  case "$1" in
    --check) CHECK_ONLY=true ;;
    --dataset)
      (( $# >= 2 )) || fail "--dataset requires a value"
      DATASET_INPUT=$2
      shift
      ;;
    --output-root)
      (( $# >= 2 )) || fail "--output-root requires a value"
      OUTPUT_INPUT=$2
      shift
      ;;
    -h|--help) usage; exit 0 ;;
    *) usage >&2; fail "unknown argument: $1" ;;
  esac
  shift
done

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)
readonly SCRIPT_DIR
readonly BAGS_LIST="${SCRIPT_DIR}/bags_lists.txt"
readonly SEGMENTS_CONFIG="${SCRIPT_DIR}/segments_upload.yaml"
readonly CONTAINER_SCRIPT="${SCRIPT_DIR}/docker/run_container.sh"
readonly WORKFLOW_HELPER="${SCRIPT_DIR}/workflow_helper.py"
readonly RAW_ADAPTER="${SCRIPT_DIR}/raw_multisensor_upload.py"
readonly RAW_GUARD="${SCRIPT_DIR}/raw_dataset_guard.py"
readonly ORCHESTRATOR_IMAGE="${AUTO_UPLOAD_ORCHESTRATOR_IMAGE:-run-all-orchestrator:local}"
readonly FAST_LIO_IMAGE="${AUTO_UPLOAD_FAST_LIO_IMAGE:-run-all-fast-lio:local}"
readonly SEGMENTS_IMAGE="${AUTO_UPLOAD_SEGMENTS_IMAGE:-run-all-segments-uploader:motion-guard-v1}"

for file in "${BAGS_LIST}" "${SEGMENTS_CONFIG}" "${CONTAINER_SCRIPT}" \
  "${WORKFLOW_HELPER}" "${RAW_ADAPTER}" "${RAW_GUARD}"; do
  [[ -f "${file}" && -r "${file}" && ! -L "${file}" ]] || \
    fail "required project file is unreadable or unsafe: ${file}"
done
for command_name in date docker id mkdir realpath stat; do
  command -v "${command_name}" >/dev/null 2>&1 || \
    fail "required command is unavailable: ${command_name}"
done

readonly DOCKER_SOCKET=/var/run/docker.sock
[[ -S "${DOCKER_SOCKET}" && -r "${DOCKER_SOCKET}" && -w "${DOCKER_SOCKET}" ]] || \
  fail "Docker-group access to ${DOCKER_SOCKET} is required"
docker info >/dev/null 2>&1 || fail "Docker daemon is unavailable"

[[ -n "${HOME:-}" && "${HOME}" == /* ]] || fail "HOME must be an absolute path"
API_KEY_FILE=$(realpath -e -- "${HOME}/segments_ai_api_key" 2>/dev/null) || \
  fail "Segments.ai API key is missing; run ./setup.sh once"
readonly API_KEY_FILE
[[ -f "${API_KEY_FILE}" && ! -L "${API_KEY_FILE}" && -r "${API_KEY_FILE}" ]] || \
  fail "Segments.ai API key must be a readable regular file"
[[ "$(stat -c '%a' -- "${API_KEY_FILE}")" == 600 ]] || \
  fail "API key must have mode 600: chmod 600 '${API_KEY_FILE}'"
[[ "$(stat -c '%u' -- "${API_KEY_FILE}")" == "$(id -u)" ]] || \
  fail "API key must be owned by the current user: ${API_KEY_FILE}"

DATA_ROOT=$(realpath -e -- /mnt/data 2>/dev/null) || \
  fail "required data root does not exist: /mnt/data"
readonly DATA_ROOT
[[ "${DATA_ROOT}" == /mnt/data && -d "${DATA_ROOT}" && -r "${DATA_ROOT}" ]] || \
  fail "/mnt/data must be a readable, non-symbolic-link directory"

for path in "${SCRIPT_DIR}" "${BAGS_LIST}" "${SEGMENTS_CONFIG}" \
  "${API_KEY_FILE}" "${DATA_ROOT}"; do
  [[ "${path}" != *:* && "${path}" != *,* && "${path}" != *$'\n'* ]] || \
    fail "Docker bind path contains an unsupported character: ${path}"
done

for image in "${ORCHESTRATOR_IMAGE}" "${FAST_LIO_IMAGE}" "${SEGMENTS_IMAGE}"; do
  docker image inspect "${image}" >/dev/null 2>&1 || \
    fail "required shared image is missing: ${image}; run ./setup.sh for details"
  compatibility=$(docker image inspect --format \
    '{{index .Config.Labels "io.assistive-autonomy.run-all.compat"}}' "${image}")
  [[ "${compatibility}" == 1 ]] || fail "required image is incompatible: ${image}"
done

trim() {
  local value=$1
  value=${value#"${value%%[![:space:]]*}"}
  value=${value%"${value##*[![:space:]]}"}
  printf '%s' "${value}"
}

strip_wrapping() {
  local value
  value=$(trim "$1")
  if (( ${#value} >= 2 )); then
    case "${value:0:1}${value: -1}" in
      "''"|'""'|'``') value=${value:1:${#value}-2} ;;
    esac
  fi
  trim "${value}"
}

prompt_required() {
  local label=$1
  local value=""
  [[ -t 0 ]] || fail "${label} is required; use the corresponding option"
  while [[ -z "${value}" ]]; do
    IFS= read -r -p "${label}: " value || fail "could not read ${label}"
    value=$(strip_wrapping "${value}")
  done
  printf '%s' "${value}"
}

DATASET_INPUT=$(strip_wrapping "${DATASET_INPUT}")
[[ -n "${DATASET_INPUT}" ]] || DATASET_INPUT=$(prompt_required "Segments.ai dataset")
[[ "${DATASET_INPUT}" != *'/'* && "${DATASET_INPUT}" != *$'\n'* && \
   "${DATASET_INPUT}" != *$'\r'* ]] || fail "dataset must be a name, not owner/name"
while [[ "${DATASET_INPUT}" == *"_raw_data" ]]; do
  DATASET_INPUT=${DATASET_INPUT%_raw_data}
done
[[ -n "${DATASET_INPUT}" ]] || fail "dataset needs a name before _raw_data"
readonly DATASET="${DATASET_INPUT}_raw_data"

OUTPUT_INPUT=$(strip_wrapping "${OUTPUT_INPUT}")
[[ -n "${OUTPUT_INPUT}" ]] || OUTPUT_INPUT=$(prompt_required "Output directory")
[[ "${OUTPUT_INPUT}" == /* ]] || fail "output directory must be absolute"
[[ "${OUTPUT_INPUT}" != *:* && "${OUTPUT_INPUT}" != *,* && \
   "${OUTPUT_INPUT}" != *$'\n'* && "${OUTPUT_INPUT}" != *$'\r'* ]] || \
  fail "output directory contains an unsupported character"
[[ ! -L "${OUTPUT_INPUT}" ]] || fail "output directory must not be a symbolic link"
OUTPUT_ROOT=$(realpath -m -- "${OUTPUT_INPUT}")
readonly OUTPUT_ROOT
[[ "${OUTPUT_ROOT}" == "${DATA_ROOT}/"* ]] || \
  fail "output directory must be strictly below ${DATA_ROOT}: ${OUTPUT_ROOT}"

CALLER_UID=$(id -u)
readonly CALLER_UID
CALLER_GID=$(id -g)
readonly CALLER_GID
if [[ -e "${OUTPUT_ROOT}" || -L "${OUTPUT_ROOT}" ]]; then
  [[ -d "${OUTPUT_ROOT}" && ! -L "${OUTPUT_ROOT}" ]] || \
    fail "output path is not a regular directory: ${OUTPUT_ROOT}"
else
  if ! mkdir -p -m 0700 -- "${OUTPUT_ROOT}" 2>/dev/null; then
    echo "Creating the user-owned output directory through Docker."
    docker run --rm --pull never --network none --read-only \
      --security-opt no-new-privileges:true --cap-drop ALL \
      --cap-add CHOWN --cap-add DAC_OVERRIDE --cap-add FOWNER \
      --user 0:0 --mount "type=bind,source=${DATA_ROOT},target=${DATA_ROOT}" \
      --entrypoint /usr/bin/install "${ORCHESTRATOR_IMAGE}" \
      -d -o "${CALLER_UID}" -g "${CALLER_GID}" -m 0700 -- "${OUTPUT_ROOT}"
  fi
fi
[[ -d "${OUTPUT_ROOT}" && ! -L "${OUTPUT_ROOT}" && -w "${OUTPUT_ROOT}" ]] || \
  fail "output directory is not writable by UID ${CALLER_UID}: ${OUTPUT_ROOT}"

SOCKET_GID=$(stat -c '%g' -- "${DOCKER_SOCKET}")
readonly SOCKET_GID
declare -A SEEN_GROUPS=()
GROUP_OPTIONS=()
for group_id in $(id -G) "${SOCKET_GID}"; do
  if [[ -z "${SEEN_GROUPS[${group_id}]+present}" ]]; then
    GROUP_OPTIONS+=(--group-add "${group_id}")
    SEEN_GROUPS[${group_id}]=1
  fi
done

RUN_ID="$(date -u +%Y%m%dT%H%M%SZ)-${CALLER_UID}-${RANDOM}${RANDOM}"
CONTAINER_NAME="auto-upload-${RUN_ID,,}"
readonly RUN_ID CONTAINER_NAME
TTY_OPTIONS=()
[[ -t 0 && -t 1 ]] && TTY_OPTIONS=(--interactive --tty)
COMMAND_OPTIONS=()
[[ "${CHECK_ONLY}" == false ]] || COMMAND_OPTIONS=(--check-only)

echo "Mode:                 FAST_LIO -> association -> Segments.ai raw_data"
echo "Orchestrator image:   ${ORCHESTRATOR_IMAGE}"
echo "FAST_LIO image:       ${FAST_LIO_IMAGE}"
echo "Association/uploader: ${SEGMENTS_IMAGE}"
echo "Segments dataset:     UniversityofEdinburgh/${DATASET}"
echo "Output directory:     ${OUTPUT_ROOT}"
echo "API key:              ${API_KEY_FILE} (mode 600; mounted read-only)"

exec docker run --rm --pull never --init \
  "${TTY_OPTIONS[@]}" \
  --name "${CONTAINER_NAME}" \
  --label "io.assistive-autonomy.auto-upload.run-id=${RUN_ID}" \
  --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
  --security-opt no-new-privileges:true --cap-drop ALL \
  --user "${CALLER_UID}:${CALLER_GID}" \
  "${GROUP_OPTIONS[@]}" \
  --env HOME=/tmp/auto-upload-home \
  --env PYTHONDONTWRITEBYTECODE=1 \
  --env PYTHONUNBUFFERED=1 \
  --env "AUTO_UPLOAD_CALLER_UID=${CALLER_UID}" \
  --env "AUTO_UPLOAD_CALLER_GID=${CALLER_GID}" \
  --env "AUTO_UPLOAD_HOST_PROJECT_ROOT=${SCRIPT_DIR}" \
  --env "AUTO_UPLOAD_HOST_API_KEY_FILE=${API_KEY_FILE}" \
  --env "AUTO_UPLOAD_DATASET=${DATASET}" \
  --env "AUTO_UPLOAD_OUTPUT_ROOT=${OUTPUT_ROOT}" \
  --env "AUTO_UPLOAD_FAST_LIO_IMAGE=${FAST_LIO_IMAGE}" \
  --env "AUTO_UPLOAD_SEGMENTS_IMAGE=${SEGMENTS_IMAGE}" \
  --mount "type=bind,source=${SCRIPT_DIR},target=${SCRIPT_DIR},readonly" \
  --mount "type=bind,source=${API_KEY_FILE},target=/run/secrets/segments_ai_api_key,readonly" \
  --mount "type=bind,source=${DATA_ROOT},target=${DATA_ROOT}" \
  --mount "type=bind,source=${DOCKER_SOCKET},target=${DOCKER_SOCKET}" \
  --workdir "${SCRIPT_DIR}" \
  --entrypoint /bin/bash \
  "${ORCHESTRATOR_IMAGE}" \
  "${CONTAINER_SCRIPT}" "${COMMAND_OPTIONS[@]}"
