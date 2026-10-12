#!/usr/bin/env bash
set -Eeuo pipefail

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

usage() {
  cat <<'EOF'
Usage: ./setup.sh

One-time setup for the current user. It checks Docker and the three shared
pipeline images, then creates or reuses $HOME/segments_ai_api_key with mode 600.

It never builds, rebuilds, pulls, or downloads an image.
EOF
}

while (( $# > 0 )); do
  case "$1" in
    -h|--help) usage; exit 0 ;;
    *) usage >&2; fail "setup.sh accepts no parameters: $1" ;;
  esac
done

for command_name in chmod docker id mktemp mv rm sha256sum stat; do
  command -v "${command_name}" >/dev/null 2>&1 || \
    fail "required command is unavailable: ${command_name}"
done

readonly USER_HOME="${HOME:-}"
CURRENT_USER=$(id -un)
readonly CURRENT_USER
CURRENT_UID=$(id -u)
readonly CURRENT_UID
readonly KEY_FILE="${USER_HOME}/segments_ai_api_key"
readonly ORCHESTRATOR_IMAGE="${AUTO_UPLOAD_ORCHESTRATOR_IMAGE:-run-all-orchestrator:local}"
readonly FAST_LIO_IMAGE="${AUTO_UPLOAD_FAST_LIO_IMAGE:-run-all-fast-lio:local}"
readonly SEGMENTS_IMAGE="${AUTO_UPLOAD_SEGMENTS_IMAGE:-run-all-segments-uploader:motion-guard-v1}"
readonly EXPECTED_FAST_CONFIG_SHA=5a8c4421bfda9512ba981e41db75a841a6723566f9a399f10ef346c4e15ace36
readonly EXPECTED_WRAPPER_SHA=60628458bf096d54099a7fbedca325736ddf9f60f175bbaa5699853f8055d104
readonly EXPECTED_CAMERA_MOTION_SHA=8eceb2725efbea0759cef6c89983965b8ffadd5df0ce58a0a1fbc74aca3b8468
readonly EXPECTED_REPAIR_SHA=a1a7315cdea9da37d702611a947c054f0df2a914ac33d13b734da9f2827abf6c
readonly EXPECTED_TRAJECTORY_QUALITY_SHA=d771e1a52b56621d03718491341afb9ee3eaabb455889bd6eff1983ff2324668
readonly EXPECTED_ASSOCIATION_CONFIG_SHA=36a38b89deb7a7d4c080bd4f85c87bca8a535f7ff41880a2223df85f4ba0f762

[[ -n "${USER_HOME}" && "${USER_HOME}" == /* && -d "${USER_HOME}" ]] || \
  fail "HOME must identify an existing absolute directory"
if ! docker info >/dev/null 2>&1; then
  cat >&2 <<EOF
ERROR: the current login cannot access Docker.
Ask an administrator to run:
  sudo usermod -aG docker "${CURRENT_USER}"
Then log out, log back in, and rerun ./setup.sh.
EOF
  exit 1
fi

for image in "${ORCHESTRATOR_IMAGE}" "${FAST_LIO_IMAGE}" "${SEGMENTS_IMAGE}"; do
  docker image inspect "${image}" >/dev/null 2>&1 || \
    fail "shared image is missing: ${image}; contact the maintainer"
  compatibility=$(docker image inspect --format \
    '{{index .Config.Labels "io.assistive-autonomy.run-all.compat"}}' "${image}")
  [[ "${compatibility}" == 1 ]] || fail "shared image is incompatible: ${image}"
done

docker run --rm --pull never --network none \
  --entrypoint /bin/bash "${FAST_LIO_IMAGE}" -lc '
actual=$(sha256sum "$1" | cut -d" " -f1)
[[ "$actual" == "$2" ]]
' bash /opt/fast_lio_ws/src/FAST_LIO/config/top_autoware_front_imu.yaml \
  "${EXPECTED_FAST_CONFIG_SHA}" || \
  fail "FAST_LIO image lacks the required headless configuration"

docker run --rm --pull never --network none --entrypoint /bin/bash \
  "${SEGMENTS_IMAGE}" -lc '
set -Eeuo pipefail
wrapper_sha=$(sha256sum /opt/segment_ai_wrapper/upload_segments_multisensor.py | cut -d" " -f1)
association_sha=$(sha256sum /opt/segments_ws/install/multi_lidar_cam_association/share/multi_lidar_cam_association/config/association_config.yaml | cut -d" " -f1)
motion_sha=$(sha256sum /opt/segment_ai_wrapper/camera_motion.py | cut -d" " -f1)
repair_sha=$(sha256sum /opt/segment_ai_wrapper/repair_camera_geometry.py | cut -d" " -f1)
quality_sha=$(sha256sum /opt/segment_ai_wrapper/trajectory_quality.py | cut -d" " -f1)
[[ "$wrapper_sha" == "$1" && "$association_sha" == "$2" && "$motion_sha" == "$3" && "$repair_sha" == "$4" && "$quality_sha" == "$5" ]]
set +u
source /opt/ros/jazzy/setup.bash
source /opt/segments_ws/install/setup.bash
set -u
ros2 pkg executables multi_lidar_cam_association | grep -q "associate_bag"
/opt/segments-venv/bin/python -c "import segments, yaml, numpy, pydantic"
' bash "${EXPECTED_WRAPPER_SHA}" "${EXPECTED_ASSOCIATION_CONFIG_SHA}" "${EXPECTED_CAMERA_MOTION_SHA}" "${EXPECTED_REPAIR_SHA}" "${EXPECTED_TRAJECTORY_QUALITY_SHA}" || \
  fail "Segments image lacks the required association/raw-upload snapshot"

docker run --rm --pull never --network none --entrypoint /bin/sh \
  "${ORCHESTRATOR_IMAGE}" -c \
  'command -v bash >/dev/null && command -v docker >/dev/null && command -v flock >/dev/null && python3 -c "import yaml"' || \
  fail "orchestrator image lacks a required runtime tool"

TEMPORARY_KEY=""
cleanup() {
  if [[ -n "${TEMPORARY_KEY}" && -f "${TEMPORARY_KEY}" && ! -L "${TEMPORARY_KEY}" ]]; then
    rm -f -- "${TEMPORARY_KEY}"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP

if [[ -e "${KEY_FILE}" || -L "${KEY_FILE}" ]]; then
  [[ -f "${KEY_FILE}" && ! -L "${KEY_FILE}" ]] || \
    fail "API key must be a regular non-symbolic-link file: ${KEY_FILE}"
  [[ "$(stat -c '%u' -- "${KEY_FILE}")" == "${CURRENT_UID}" ]] || \
    fail "API key must be owned by ${CURRENT_USER}: ${KEY_FILE}"
  [[ -s "${KEY_FILE}" ]] || fail "API key file is empty: ${KEY_FILE}"
  chmod 600 -- "${KEY_FILE}"
  echo "Reusing ${KEY_FILE}"
else
  [[ -t 0 ]] || fail "API key is missing; rerun ./setup.sh in a terminal"
  api_key=""
  while [[ -z "${api_key}" ]]; do
    IFS= read -r -s -p "Segments.ai API key: " api_key || fail "could not read API key"
    echo
  done
  TEMPORARY_KEY=$(mktemp --tmpdir="${USER_HOME}" .segments_ai_api_key.XXXXXXXX)
  chmod 600 -- "${TEMPORARY_KEY}"
  printf '%s\n' "${api_key}" > "${TEMPORARY_KEY}"
  unset api_key
  mv -- "${TEMPORARY_KEY}" "${KEY_FILE}"
  TEMPORARY_KEY=""
fi

[[ "$(stat -c '%a' -- "${KEY_FILE}")" == 600 ]] || \
  fail "API key must have mode 600: ${KEY_FILE}"

echo "One-time setup complete. No Docker images were changed."
