#!/usr/bin/env bash
set -Eeuo pipefail
shopt -s nullglob

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

CHECK_ONLY=false
while (( $# > 0 )); do
  case "$1" in
    --check-only) CHECK_ONLY=true ;;
    -h|--help)
      echo "Use the host ./run_all.sh; do not invoke this file directly."
      exit 0
      ;;
    *) fail "unknown container argument: $1" ;;
  esac
  shift
done

PROJECT_ROOT=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P)
readonly PROJECT_ROOT
readonly BAGS_LIST="${PROJECT_ROOT}/bags_lists.txt"
readonly SOURCE_CONFIG="${PROJECT_ROOT}/segments_upload.yaml"
readonly HELPER="${PROJECT_ROOT}/workflow_helper.py"
readonly RAW_ADAPTER="${PROJECT_ROOT}/raw_multisensor_upload.py"
readonly RAW_GUARD="${PROJECT_ROOT}/raw_dataset_guard.py"
readonly API_KEY_FILE=/run/secrets/segments_ai_api_key
readonly DOCKER_SOCKET=/var/run/docker.sock
readonly DATA_ROOT=/mnt/data
readonly HOST_PROJECT_ROOT="${AUTO_UPLOAD_HOST_PROJECT_ROOT:-}"
readonly HOST_API_KEY_FILE="${AUTO_UPLOAD_HOST_API_KEY_FILE:-}"
readonly REQUESTED_DATASET="${AUTO_UPLOAD_DATASET:-}"
readonly REQUESTED_OUTPUT_ROOT="${AUTO_UPLOAD_OUTPUT_ROOT:-}"
readonly FAST_LIO_IMAGE="${AUTO_UPLOAD_FAST_LIO_IMAGE:-run-all-fast-lio:local}"
readonly SEGMENTS_IMAGE="${AUTO_UPLOAD_SEGMENTS_IMAGE:-run-all-segments-uploader:motion-guard-v1}"
readonly FAST_LIO_CONFIG=/opt/fast_lio_ws/src/FAST_LIO/config/top_autoware_front_imu.yaml
readonly EXPECTED_FAST_CONFIG_SHA=5a8c4421bfda9512ba981e41db75a841a6723566f9a399f10ef346c4e15ace36
readonly EXPECTED_WRAPPER_SHA=60628458bf096d54099a7fbedca325736ddf9f60f175bbaa5699853f8055d104
readonly EXPECTED_CAMERA_MOTION_SHA=8eceb2725efbea0759cef6c89983965b8ffadd5df0ce58a0a1fbc74aca3b8468
readonly EXPECTED_REPAIR_SHA=a1a7315cdea9da37d702611a947c054f0df2a914ac33d13b734da9f2827abf6c
readonly EXPECTED_TRAJECTORY_QUALITY_SHA=d771e1a52b56621d03718491341afb9ee3eaabb455889bd6eff1983ff2324668
readonly EXPECTED_ASSOCIATION_CONFIG_SHA=36a38b89deb7a7d4c080bd4f85c87bca8a535f7ff41880a2223df85f4ba0f762
readonly RUN_INSTANCE="${HOSTNAME:-auto-upload}-$$"

for command_name in bash chmod cp cut date docker find flock id mapfile mkdir \
  mktemp mv python3 realpath rmdir sha256sum stat tee; do
  command -v "${command_name}" >/dev/null 2>&1 || \
    fail "required orchestrator command is unavailable: ${command_name}"
done
python3 -c 'import yaml' >/dev/null 2>&1 || fail "PyYAML is unavailable"
for file in "${BAGS_LIST}" "${SOURCE_CONFIG}" "${HELPER}" "${RAW_ADAPTER}" \
  "${RAW_GUARD}" "${API_KEY_FILE}"; do
  [[ -f "${file}" && -r "${file}" && ! -L "${file}" ]] || \
    fail "required mounted file is unreadable or unsafe: ${file}"
done
[[ "$(stat -c '%a' -- "${API_KEY_FILE}")" == 600 ]] || \
  fail "mounted Segments.ai key must have mode 600"
[[ "${HOST_PROJECT_ROOT}" == "${PROJECT_ROOT}" && "${HOST_PROJECT_ROOT}" == /* ]] || \
  fail "project must be identity-mounted at its absolute host path"
[[ "${HOST_API_KEY_FILE}" == /* && "${HOST_API_KEY_FILE}" != *:* && \
   "${HOST_API_KEY_FILE}" != *,* && "${HOST_API_KEY_FILE}" != *$'\n'* ]] || \
  fail "API-key host path is unsafe"
[[ -n "${REQUESTED_DATASET}" && "${REQUESTED_DATASET}" != *'/'* && \
   "${REQUESTED_DATASET}" != *$'\n'* && "${REQUESTED_DATASET}" != *$'\r'* ]] || \
  fail "requested dataset must be a non-empty name"
[[ "${REQUESTED_OUTPUT_ROOT}" == "${DATA_ROOT}/"* ]] || \
  fail "output root must be strictly below ${DATA_ROOT}"
[[ -d "${DATA_ROOT}" && -r "${DATA_ROOT}" ]] || fail "${DATA_ROOT} is unavailable"
[[ -S "${DOCKER_SOCKET}" && -r "${DOCKER_SOCKET}" && -w "${DOCKER_SOCKET}" ]] || \
  fail "Docker socket is unavailable to the orchestrator"
docker info >/dev/null 2>&1 || fail "Docker daemon is unavailable"

image_id() {
  docker image inspect --format '{{.Id}}' "$1"
}

for image in "${FAST_LIO_IMAGE}" "${SEGMENTS_IMAGE}"; do
  docker image inspect "${image}" >/dev/null 2>&1 || \
    fail "required processing image is missing: ${image}"
  compatibility=$(docker image inspect --format \
    '{{index .Config.Labels "io.assistive-autonomy.run-all.compat"}}' "${image}")
  [[ "${compatibility}" == 1 ]] || fail "processing image is incompatible: ${image}"
done
FAST_LIO_IMAGE_ID=$(image_id "${FAST_LIO_IMAGE}")
readonly FAST_LIO_IMAGE_ID
SEGMENTS_IMAGE_ID=$(image_id "${SEGMENTS_IMAGE}")
readonly SEGMENTS_IMAGE_ID

docker run --rm --pull never --network none --entrypoint /bin/bash \
  "${FAST_LIO_IMAGE_ID}" -lc '
actual=$(sha256sum "$1" | cut -d" " -f1)
[[ "$actual" == "$2" ]]
' bash "${FAST_LIO_CONFIG}" "${EXPECTED_FAST_CONFIG_SHA}" || \
  fail "FAST_LIO image does not contain the expected headless configuration"
docker run --rm --pull never --network none --entrypoint /bin/bash \
  "${SEGMENTS_IMAGE_ID}" -lc '
set -Eeuo pipefail
wrapper=$(sha256sum /opt/segment_ai_wrapper/upload_segments_multisensor.py | cut -d" " -f1)
association=$(sha256sum /opt/segments_ws/install/multi_lidar_cam_association/share/multi_lidar_cam_association/config/association_config.yaml | cut -d" " -f1)
motion=$(sha256sum /opt/segment_ai_wrapper/camera_motion.py | cut -d" " -f1)
repair=$(sha256sum /opt/segment_ai_wrapper/repair_camera_geometry.py | cut -d" " -f1)
quality=$(sha256sum /opt/segment_ai_wrapper/trajectory_quality.py | cut -d" " -f1)
[[ "$wrapper" == "$1" && "$association" == "$2" && "$motion" == "$3" && "$repair" == "$4" && "$quality" == "$5" ]]
' bash "${EXPECTED_WRAPPER_SHA}" "${EXPECTED_ASSOCIATION_CONFIG_SHA}" "${EXPECTED_CAMERA_MOTION_SHA}" "${EXPECTED_REPAIR_SHA}" "${EXPECTED_TRAJECTORY_QUALITY_SHA}" || \
  fail "association/uploader image snapshot is incompatible"

CALLER_UID="${AUTO_UPLOAD_CALLER_UID:-$(id -u)}"
CALLER_GID="${AUTO_UPLOAD_CALLER_GID:-$(id -g)}"
readonly CALLER_UID CALLER_GID
[[ "${CALLER_UID}" =~ ^[0-9]+$ && "${CALLER_GID}" =~ ^[0-9]+$ ]] || \
  fail "caller UID/GID must be numeric"
declare -A SEEN_GROUPS=()
CHILD_GROUP_OPTIONS=()
for group_id in $(id -G); do
  if [[ -z "${SEEN_GROUPS[${group_id}]+present}" ]]; then
    CHILD_GROUP_OPTIONS+=(--group-add "${group_id}")
    SEEN_GROUPS[${group_id}]=1
  fi
done

path_below_data_root() {
  [[ "$1" == "${DATA_ROOT}/"* ]]
}

is_rosbag() {
  local bag=$1
  local mcaps
  [[ -d "${bag}" && ! -L "${bag}" && -f "${bag}/metadata.yaml" ]] || return 1
  mcaps=("${bag}"/*.mcap)
  (( ${#mcaps[@]} == 1 )) && [[ -s "${mcaps[0]}" ]]
}

TEMPORARY_ROOT=""
cleanup() {
  local original_status=$?
  local container_id
  trap - EXIT INT TERM HUP
  set +e
  if [[ -n "${TEMPORARY_ROOT}" && -d "${TEMPORARY_ROOT}" && ! -L "${TEMPORARY_ROOT}" ]]; then
    find "${TEMPORARY_ROOT}" -depth -delete 2>/dev/null || true
  fi
  while IFS= read -r container_id; do
    [[ -n "${container_id}" ]] || continue
    docker rm --force "${container_id}" >/dev/null 2>&1 || true
  done < <(
    docker ps --all --quiet \
      --filter "label=io.assistive-autonomy.auto-upload.instance=${RUN_INSTANCE}" 2>/dev/null
  )
  exit "${original_status}"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

TEMPORARY_ROOT=$(mktemp -d)
readonly TEMPORARY_ROOT
readonly TEMP_MANIFEST="${TEMPORARY_ROOT}/run_manifest.json"
readonly TEMP_CONFIG="${TEMPORARY_ROOT}/segments_upload.effective.yaml"
python3 "${HELPER}" prepare \
  --bags-list "${BAGS_LIST}" \
  --segments-config "${SOURCE_CONFIG}" \
  --dataset "${REQUESTED_DATASET}" \
  --output-root "${REQUESTED_OUTPUT_ROOT}" \
  --effective-config "${TEMP_CONFIG}" \
  --manifest "${TEMP_MANIFEST}"

mapfile -d '' -t FIELDS < <(python3 "${HELPER}" emit-manifest --manifest "${TEMP_MANIFEST}")
(( ${#FIELDS[@]} >= 6 )) || fail "could not decode generated manifest"
OUTPUT_ROOT=${FIELDS[0]}
ORGANIZATION=${FIELDS[1]}
DATASET=${FIELDS[2]}
DATASET_ID=${FIELDS[3]}
DATASET_KEY=${FIELDS[4]}
ITEM_COUNT=${FIELDS[5]}
readonly OUTPUT_ROOT ORGANIZATION DATASET DATASET_ID DATASET_KEY ITEM_COUNT
[[ "${OUTPUT_ROOT}" == "${REQUESTED_OUTPUT_ROOT}" ]] || fail "output-root mismatch"
[[ "${DATASET}" == "${REQUESTED_DATASET}" ]] || fail "dataset mismatch"
[[ "${ITEM_COUNT}" =~ ^[1-9][0-9]*$ ]] || fail "invalid item count"
(( ${#FIELDS[@]} == 6 + ITEM_COUNT * 6 )) || fail "manifest field count mismatch"
path_below_data_root "${OUTPUT_ROOT}" || fail "output root escaped ${DATA_ROOT}"

declare -a INPUT_BAGS=() INPUT_STEMS=() RESULT_DIRECTORIES=()
declare -a ASSOCIATED_BAGS=() SAMPLE_NAMES=() VALIDATION_ERRORS=()
for ((index = 0; index < ITEM_COUNT; index += 1)); do
  offset=$((6 + index * 6))
  input_bag=${FIELDS[offset]}
  validation_error=${FIELDS[offset + 5]}
  path_below_data_root "${input_bag}" || \
    validation_error="input is outside identity-mounted data root ${DATA_ROOT}"
  INPUT_BAGS+=("${input_bag}")
  INPUT_STEMS+=("${FIELDS[offset + 1]}")
  RESULT_DIRECTORIES+=("${FIELDS[offset + 2]}")
  ASSOCIATED_BAGS+=("${FIELDS[offset + 3]}")
  SAMPLE_NAMES+=("${FIELDS[offset + 4]}")
  VALIDATION_ERRORS+=("${validation_error}")
done

readonly LOG_PARENT="${OUTPUT_ROOT}/run_all_logs"
mkdir -p -- "${LOG_PARENT}"
[[ -d "${LOG_PARENT}" && ! -L "${LOG_PARENT}" ]] || fail "unsafe log directory"
RUN_STAMP=$(date -u +%Y%m%dT%H%M%SZ)
LOG_DIR=$(mktemp -d --tmpdir="${LOG_PARENT}" "${RUN_STAMP}.XXXXXXXX")
readonly LOG_DIR
readonly BATCH_LOG="${LOG_DIR}/run_all.log"
readonly SUMMARY_FILE="${LOG_DIR}/summary.tsv"
readonly EXPECTED_NAMES_FILE="${LOG_DIR}/expected_samples.txt"
readonly EFFECTIVE_CONFIG="${LOG_DIR}/segments_upload.effective.yaml"
readonly MANIFEST="${LOG_DIR}/run_manifest.json"
readonly PER_BAG_LOG_DIR="${LOG_DIR}/bags"
mkdir -p -- "${PER_BAG_LOG_DIR}"
cp -p -- "${BAGS_LIST}" "${LOG_DIR}/bags_lists.txt"
cp -p -- "${TEMP_MANIFEST}" "${MANIFEST}"
cp -p -- "${TEMP_CONFIG}" "${EFFECTIVE_CONFIG}"
chmod 600 "${MANIFEST}" "${EFFECTIVE_CONFIG}"
python3 "${HELPER}" write-expected-names \
  --manifest "${MANIFEST}" --output "${EXPECTED_NAMES_FILE}"

readonly DATASET_RUNTIME="${OUTPUT_ROOT}/.auto_upload_state/${DATASET_KEY}"
readonly SEGMENTS_STATE_DIR="${DATASET_RUNTIME}/segments_upload_state"
readonly SEGMENTS_WORK_DIR="${DATASET_RUNTIME}/segments_upload_work"
mkdir -p -- "${SEGMENTS_STATE_DIR}" "${SEGMENTS_WORK_DIR}"
chmod 700 "${OUTPUT_ROOT}/.auto_upload_state" "${DATASET_RUNTIME}" \
  "${SEGMENTS_STATE_DIR}" "${SEGMENTS_WORK_DIR}"
readonly DATASET_LOCK="${DATASET_RUNTIME}/batch.lock"
exec 8>"${DATASET_LOCK}"
flock -n 8 || fail "another process is using ${DATASET_ID} under ${OUTPUT_ROOT}"

touch "${BATCH_LOG}"
exec > >(tee -a "${BATCH_LOG}") 2>&1
printf 'index\tinput_bag\tsample_name\tprocessing\tupload\tdetail\n' > "${SUMMARY_FILE}"

echo "Portable raw upload: image-only mode (no source checkout mounts)"
echo "Items:               ${ITEM_COUNT}"
echo "Output root:         ${OUTPUT_ROOT}"
echo "Segments dataset:    ${DATASET_ID}"
echo "FAST_LIO image:      ${FAST_LIO_IMAGE} (${FAST_LIO_IMAGE_ID})"
echo "Association/upload:  ${SEGMENTS_IMAGE} (${SEGMENTS_IMAGE_ID})"
echo "Batch log:           ${BATCH_LOG}"
echo "Summary:             ${SUMMARY_FILE}"

invalid_count=0
for validation_error in "${VALIDATION_ERRORS[@]}"; do
  [[ -z "${validation_error}" ]] || ((invalid_count += 1))
done
if [[ "${CHECK_ONLY}" == true ]]; then
  echo "Configuration, mounts, permissions, and all three shared images passed."
  if (( invalid_count != 0 )); then
    echo "ERROR: ${invalid_count}/${ITEM_COUNT} listed inputs are invalid:" >&2
    for ((index = 0; index < ITEM_COUNT; index += 1)); do
      [[ -z "${VALIDATION_ERRORS[index]}" ]] || \
        echo "  $((index + 1)): ${INPUT_BAGS[index]}: ${VALIDATION_ERRORS[index]}" >&2
    done
    exit 1
  fi
  exit 0
fi

segment_python() {
  local operation=$1
  shift
  local child_name="auto-upload-segments-${RUN_INSTANCE//[^A-Za-z0-9_.-]/-}-${operation}"
  docker run --rm --pull never --init \
    --name "${child_name:0:120}" \
    --label "io.assistive-autonomy.auto-upload.instance=${RUN_INSTANCE}" \
    --user "${CALLER_UID}:${CALLER_GID}" \
    "${CHILD_GROUP_OPTIONS[@]}" \
    --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
    --security-opt no-new-privileges:true --cap-drop ALL \
    --env HOME=/tmp/segments-home \
    --env PYTHONDONTWRITEBYTECODE=1 --env PYTHONUNBUFFERED=1 \
    --mount "type=bind,source=${DATA_ROOT},target=${DATA_ROOT}" \
    --mount "type=bind,source=${HOST_PROJECT_ROOT},target=${HOST_PROJECT_ROOT},readonly" \
    --mount "type=bind,source=${HOST_API_KEY_FILE},target=${API_KEY_FILE},readonly" \
    --entrypoint /bin/bash "${SEGMENTS_IMAGE_ID}" -lc '
set -Eeuo pipefail
mkdir -p "$HOME"
set +u
source /opt/ros/jazzy/setup.bash
source /opt/segments_ws/install/setup.bash
set -u
exec /opt/segments-venv/bin/python "$@"
' bash "$@"
}

RAW_GUARD_COMMON=(
  --raw-adapter "${RAW_ADAPTER}"
  --wrapper-root /opt/segment_ai_wrapper
  --config "${EFFECTIVE_CONFIG}"
  --manifest "${MANIFEST}"
  --api-key-file "${API_KEY_FILE}"
  --state-dir "${SEGMENTS_STATE_DIR}"
  --work-dir "${SEGMENTS_WORK_DIR}"
)

echo "Checking that the target dataset contains no unrelated samples."
segment_python prepare "${RAW_GUARD}" prepare "${RAW_GUARD_COMMON[@]}"

run_fast_lio() {
  local input_bag=$1 result_directory=$2 fast_bag=$3 marker=$4
  local output_name expected_payload temporary_marker input_identity
  input_identity=$(stat -Lc '%d:%i:%s:%y:%z' -- "${input_bag}")
  expected_payload=$(printf '%s\n' \
    'format=auto_upload_fastlio_completion_v1' \
    "input_mcap=${input_bag}" \
    "input_identity=${input_identity}" \
    "fast_lio_image_id=${FAST_LIO_IMAGE_ID}" \
    "config=${FAST_LIO_CONFIG}" \
    "config_sha256=${EXPECTED_FAST_CONFIG_SHA}")
  if is_rosbag "${fast_bag}"; then
    [[ -f "${marker}" && ! -L "${marker}" && "$(<"${marker}")" == "${expected_payload}" ]] || {
      echo "ERROR: completed FAST_LIO bag lacks a matching success marker: ${fast_bag}" >&2
      echo "Move the existing result folder aside before retrying." >&2
      return 1
    }
    echo "Reusing completed FAST_LIO bag: ${fast_bag}"
    return 0
  fi
  [[ ! -e "${fast_bag}" && ! -L "${fast_bag}" ]] || {
    echo "ERROR: FAST_LIO output exists but is incomplete: ${fast_bag}" >&2
    return 1
  }
  [[ ! -e "${marker}" && ! -L "${marker}" ]] || {
    echo "ERROR: stale FAST_LIO completion marker exists: ${marker}" >&2
    return 1
  }
  output_name=$(basename -- "${fast_bag}")
  docker run --rm --pull never --init \
    --name "auto-upload-fastlio-${RUN_INSTANCE//[^A-Za-z0-9_.-]/-}" \
    --label "io.assistive-autonomy.auto-upload.instance=${RUN_INSTANCE}" \
    --network none --security-opt no-new-privileges:true \
    --user "${CALLER_UID}:${CALLER_GID}" \
    "${CHILD_GROUP_OPTIONS[@]}" \
    --env HOME=/tmp/fast-lio-home --env XDG_RUNTIME_DIR=/tmp/runtime \
    --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
    --mount "type=bind,source=${input_bag},target=/input/bag,readonly" \
    --mount "type=bind,source=${result_directory},target=/output" \
    "${FAST_LIO_IMAGE_ID}" \
    ros2 run fast_lio fastlio_headless \
      --input /input/bag --output "/output/${output_name}" \
      --config "${FAST_LIO_CONFIG}"
  is_rosbag "${fast_bag}" || {
    echo "ERROR: FAST_LIO returned without a complete bag: ${fast_bag}" >&2
    return 1
  }
  temporary_marker=$(mktemp --tmpdir="${result_directory}" .fastlio-complete.XXXXXXXX)
  printf '%s\n' "${expected_payload}" > "${temporary_marker}"
  chmod 600 "${temporary_marker}"
  mv -- "${temporary_marker}" "${marker}"
}

association_command() {
  local fast_bag=$1 result_directory=$2 output_relative=$3 mode=${4:-generate}
  local child_name="auto-upload-association-${RUN_INSTANCE//[^A-Za-z0-9_.-]/-}"
  local mode_argument=()
  [[ "${mode}" != validate ]] || mode_argument=(--validate-only)
  docker run --rm --pull never --init \
    --name "${child_name:0:120}" \
    --label "io.assistive-autonomy.auto-upload.instance=${RUN_INSTANCE}" \
    --network none --read-only --tmpfs /tmp:rw,nosuid,nodev,mode=1777 \
    --security-opt no-new-privileges:true --cap-drop ALL \
    --user "${CALLER_UID}:${CALLER_GID}" \
    "${CHILD_GROUP_OPTIONS[@]}" \
    --env HOME=/tmp/association-home --env ROS_LOG_DIR=/tmp/ros-logs \
    --mount "type=bind,source=${fast_bag},target=/input/bag,readonly" \
    --mount "type=bind,source=${result_directory},target=/output" \
    --entrypoint /bin/bash "${SEGMENTS_IMAGE_ID}" -lc '
set -Eeuo pipefail
mkdir -p "$HOME" "$ROS_LOG_DIR"
set +u
source /opt/ros/jazzy/setup.bash
source /opt/segments_ws/install/setup.bash
set -u
exec ros2 run multi_lidar_cam_association associate_bag "$@"
' bash "${mode_argument[@]}" --input /input/bag --output "/output/${output_relative}"
}

run_association() {
  local fast_bag=$1 result_directory=$2 associated_bag=$3
  local associated_name relative staging staging_name staging_bag quarantine stamp
  associated_name=$(basename -- "${associated_bag}")
  if [[ -e "${associated_bag}" || -L "${associated_bag}" ]]; then
    if is_rosbag "${associated_bag}" && \
       association_command "${fast_bag}" "${result_directory}" "${associated_name}" validate; then
      echo "Reusing validated associated bag: ${associated_bag}"
      return 0
    fi
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    quarantine="${associated_bag}.invalid.${stamp}"
    [[ ! -e "${quarantine}" && ! -L "${quarantine}" ]] || \
      quarantine="${quarantine}.${RANDOM}"
    mv -- "${associated_bag}" "${quarantine}"
    echo "Preserved invalid association output at: ${quarantine}"
  fi
  staging=$(mktemp -d --tmpdir="${result_directory}" ".${associated_name}.generating.XXXXXXXX")
  staging_name=$(basename -- "${staging}")
  relative="${staging_name}/${associated_name}"
  staging_bag="${staging}/${associated_name}"
  if ! association_command "${fast_bag}" "${result_directory}" "${relative}" generate; then
    stamp=$(date -u +%Y%m%dT%H%M%SZ)
    quarantine="${associated_bag}.generation_failed.${stamp}"
    mv -- "${staging}" "${quarantine}" || true
    echo "ERROR: association generation failed; staging preserved at ${quarantine}" >&2
    return 1
  fi
  is_rosbag "${staging_bag}" || {
    echo "ERROR: association returned without a complete bag: ${staging_bag}" >&2
    return 1
  }
  mv -- "${staging_bag}" "${associated_bag}"
  rmdir -- "${staging}"
  association_command "${fast_bag}" "${result_directory}" "${associated_name}" validate
}

processing_successes=0
upload_successes=0
bag_failures=0
for ((index = 0; index < ITEM_COUNT; index += 1)); do
  item_number=$((index + 1))
  input_bag=${INPUT_BAGS[index]}
  input_stem=${INPUT_STEMS[index]}
  result_directory=${RESULT_DIRECTORIES[index]}
  associated_bag=${ASSOCIATED_BAGS[index]}
  sample_name=${SAMPLE_NAMES[index]}
  validation_error=${VALIDATION_ERRORS[index]}
  fast_lio_bag="${result_directory}/${input_stem}_fastlio"
  fast_marker="${result_directory}/.${input_stem}_fastlio.complete"
  item_log="${PER_BAG_LOG_DIR}/bag_$(printf '%04d' "${item_number}").log"
  processing_status=FAILED
  upload_status=NOT_ATTEMPTED
  detail=""

  echo
  echo "================================================================"
  echo "Bag ${item_number}/${ITEM_COUNT}"
  echo "Input:          ${input_bag}"
  echo "Result folder:  ${result_directory}"
  echo "FAST_LIO bag:   ${fast_lio_bag}"
  echo "Associated bag: ${associated_bag}"
  echo "Remote sample:  ${sample_name}"
  echo "================================================================"

  if [[ -n "${validation_error}" ]]; then
    detail="input validation: ${validation_error}"
    echo "ERROR: ${detail}; continuing to the next bag." | tee -a "${item_log}"
    ((bag_failures += 1))
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "${item_number}" "${input_bag}" \
      "${sample_name}" "${processing_status}" "${upload_status}" "${detail}" >> "${SUMMARY_FILE}"
    continue
  fi
  if [[ -L "${result_directory}" ]] || ! mkdir -p -- "${result_directory}" || \
     [[ ! -d "${result_directory}" || ! -w "${result_directory}" ]]; then
    detail="result folder is unsafe or not writable"
    echo "ERROR: ${detail}; continuing to the next bag." | tee -a "${item_log}"
    ((bag_failures += 1))
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "${item_number}" "${input_bag}" \
      "${sample_name}" "${processing_status}" "${upload_status}" "${detail}" >> "${SUMMARY_FILE}"
    continue
  fi

  echo "[1/2] FAST_LIO and sensor association" | tee -a "${item_log}"
  set +e
  (
    set -Eeuo pipefail
    run_fast_lio "${input_bag}" "${result_directory}" "${fast_lio_bag}" "${fast_marker}"
    run_association "${fast_lio_bag}" "${result_directory}" "${associated_bag}"
  ) 2>&1 | tee -a "${item_log}"
  statuses=("${PIPESTATUS[@]}")
  set -e
  (( statuses[1] == 0 )) || fail "could not write per-bag log: ${item_log}"
  processing_code=${statuses[0]}
  if (( processing_code == 130 || processing_code == 143 || processing_code == 129 )); then
    exit "${processing_code}"
  fi
  if (( processing_code != 0 )); then
    detail="SLAM/association exited ${processing_code}"
    echo "ERROR: ${detail}; continuing to the next bag." | tee -a "${item_log}"
    ((bag_failures += 1))
    printf '%s\t%s\t%s\t%s\t%s\t%s\n' "${item_number}" "${input_bag}" \
      "${sample_name}" "${processing_status}" "${upload_status}" "${detail}" >> "${SUMMARY_FILE}"
    continue
  fi
  processing_status=OK
  ((processing_successes += 1))

  echo "[2/2] Immediate Segments.ai raw_data upload" | tee -a "${item_log}"
  set +e
  segment_python "upload-${item_number}" "${RAW_ADAPTER}" \
    --wrapper-root /opt/segment_ai_wrapper \
    --config "${EFFECTIVE_CONFIG}" \
    --bag-dir "${associated_bag}" \
    --dataset "${DATASET}" \
    --api-key-file "${API_KEY_FILE}" \
    --state-dir "${SEGMENTS_STATE_DIR}" \
    --work-dir "${SEGMENTS_WORK_DIR}" 2>&1 | tee -a "${item_log}"
  statuses=("${PIPESTATUS[@]}")
  set -e
  (( statuses[1] == 0 )) || fail "could not write per-bag log: ${item_log}"
  upload_code=${statuses[0]}
  if (( upload_code == 130 || upload_code == 143 || upload_code == 129 )); then
    exit "${upload_code}"
  fi
  if (( upload_code != 0 )); then
    upload_status=FAILED
    detail="Segments upload exited ${upload_code}"
    ((bag_failures += 1))
    echo "ERROR: ${detail}; continuing to the next bag." | tee -a "${item_log}"
  else
    upload_status=OK
    detail="processed and remotely verified as raw_data"
    ((upload_successes += 1))
  fi
  printf '%s\t%s\t%s\t%s\t%s\t%s\n' "${item_number}" "${input_bag}" \
    "${sample_name}" "${processing_status}" "${upload_status}" "${detail}" >> "${SUMMARY_FILE}"
done

echo
echo "Running exact final raw_data dataset verification."
set +e
segment_python verify "${RAW_GUARD}" verify "${RAW_GUARD_COMMON[@]}"
final_verification_status=$?
set -e

echo
echo "Batch complete."
echo "  Processing successes: ${processing_successes}/${ITEM_COUNT}"
echo "  Upload successes:     ${upload_successes}/${ITEM_COUNT}"
echo "  Per-bag failures:     ${bag_failures}"
echo "  Dataset:              ${DATASET_ID}"
echo "  Final verification:   $([[ ${final_verification_status} -eq 0 ]] && echo OK || echo FAILED)"
echo "  Batch log:            ${BATCH_LOG}"
echo "  Summary:              ${SUMMARY_FILE}"

if (( bag_failures != 0 || final_verification_status != 0 )); then
  exit 1
fi
