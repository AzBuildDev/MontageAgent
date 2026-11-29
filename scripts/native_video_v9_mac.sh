#!/bin/zsh

set -euo pipefail

PROJECT_ROOT="${0:A:h:h}"
DATABASE_ROOT="${PROJECT_ROOT}/semantic_databases"
ACTIVE_CONFIG="${DATABASE_ROOT}/native-video-v9-active.json"
FALLBACK_DATABASE="${PROJECT_ROOT}/semantic_databases/native-video-v9-r2-dji_001/semantic-index-v9-r2-editing.sqlite"
FALLBACK_SHA256="f5bce9447c0d7c0eaaba5f265b54f73bb84e310ccd89e2a1e54f31f1b520642d"
WORK_DIR="${NATIVE_VIDEO_V9_WORK_DIR:-${PROJECT_ROOT}/work/native-video-v9-r2}"
READONLY_TOOL="${PROJECT_ROOT}/scripts/native_video_v9_readonly.py"
PLAN_TOOL="${PROJECT_ROOT}/scripts/native_video_v9_editing_plan.py"
IMPORT_TOOL="${PROJECT_ROOT}/scripts/native_video_v9_import.py"

usage() {
  cat <<'EOF'
Usage:
  ./scripts/native_video_v9_mac.sh import /path/to/delivery.zip
  ./scripts/native_video_v9_mac.sh verify
  ./scripts/native_video_v9_mac.sh summary
  ./scripts/native_video_v9_mac.sh export
  ./scripts/native_video_v9_mac.sh plan /path/to/editing-brief.json

Environment overrides:
  NATIVE_VIDEO_V9_DATABASE
  NATIVE_VIDEO_V9_EXPECTED_SHA256
  NATIVE_VIDEO_V9_WORK_DIR
EOF
}

command_name="${1:-}"
if [[ "${command_name}" == "-h" || "${command_name}" == "--help" || "${command_name}" == "help" || -z "${command_name}" ]]; then
  usage
  exit 0
fi

if [[ "${command_name}" == "import" ]]; then
  delivery="${2:-}"
  if [[ -z "${delivery}" ]]; then
    usage
    exit 2
  fi
  mkdir -p "${WORK_DIR}"
  python3 "${IMPORT_TOOL}" \
    "${delivery}" \
    --database-root "${DATABASE_ROOT}" \
    --active-config "${ACTIVE_CONFIG}" \
    --activate \
    --receipt "${WORK_DIR}/latest-import.json"
  exit 0
fi

DATABASE="${NATIVE_VIDEO_V9_DATABASE:-}"
EXPECTED_SHA256="${NATIVE_VIDEO_V9_EXPECTED_SHA256:-}"
if [[ -z "${DATABASE}" && -f "${ACTIVE_CONFIG}" ]]; then
  active_values=("${(@f)$(python3 -c \
    'import json,sys; p=json.load(open(sys.argv[1], encoding="utf-8")); print(p["database_path"]); print(p["database_sha256"])' \
    "${ACTIVE_CONFIG}")}")
  DATABASE="${active_values[1]}"
  EXPECTED_SHA256="${EXPECTED_SHA256:-${active_values[2]}}"
fi
DATABASE="${DATABASE:-${FALLBACK_DATABASE}}"
EXPECTED_SHA256="${EXPECTED_SHA256:-${FALLBACK_SHA256}}"

if [[ ! -f "${DATABASE}" ]]; then
  print -u2 "Missing v9 database: ${DATABASE}"
  exit 1
fi

case "${command_name}" in
  verify|summary)
    mkdir -p "${WORK_DIR}"
    python3 "${READONLY_TOOL}" summary \
      "${DATABASE}" \
      --expected-sha256 "${EXPECTED_SHA256}" \
      --output "${WORK_DIR}/summary.json"
    ;;
  export)
    mkdir -p "${WORK_DIR}"
    python3 "${READONLY_TOOL}" export-index \
      "${DATABASE}" \
      --output "${WORK_DIR}/editing-index.json"
    ;;
  plan)
    brief="${2:-}"
    if [[ -z "${brief}" ]]; then
      usage
      exit 2
    fi
    python3 "${PLAN_TOOL}" \
      --database "${DATABASE}" \
      --expected-sha256 "${EXPECTED_SHA256}" \
      --brief "${brief}" \
      --output-directory "${WORK_DIR}"
    ;;
  *)
    print -u2 "Unknown command: ${command_name}"
    usage
    exit 2
    ;;
esac
